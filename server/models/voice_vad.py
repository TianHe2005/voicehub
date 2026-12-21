#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
人声 VAD 模块 (基于 Silero VAD) — 异步后台推理版

性能设计 (针对实时定位不卡顿):
  1. TCP 接收线程只调用 submit_frame(): 下混 + 入有界队列, O(1) 立即返回,
     绝不做重采样/推理 (那会拖慢帧接收 -> 丢帧 -> GCC-PHAT 角度错乱)。
  2. 独立 daemon worker 线程完成: 模型加载 + 48k->16k 重采样 + Silero 推理,
     结果写入 voice_prob (一个 float), localizer 每帧直接读。
  3. 重采样用一次性设计的抗混叠 FIR + 3:1 抽取 (scipy lfilter 流式),
     不再每帧调用 librosa.resample (实测其在本机首次调用会卡死)。
  4. 设备自适应: cuda 可用时对 CPU/GPU 各做一次稳态 benchmark, 自动选快者。
     Silero 是 ~1.8M 参数小 LSTM, GPU 的 launch/H2D 开销未必划算, 故实测决定,
     也可用 device='cpu'/'cuda' 强制。

模型加载三路径 (惰性, 在 worker 内, 不阻塞启动):
  本地 model/silero_vad/silero_vad.jit -> silero_vad 包 -> torch.hub 在线下载
加载失败时 _load_err 记录, localizer 自动退化为能量 VAD, 不影响定位。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MIC_SR = 48000          # 麦克风阵列采样率
TARGET_SR = 16000       # Silero VAD 要求 16kHz
SILERO_CHUNK = 512      # Silero 最小推理块 (16kHz, 32ms), 需为 512/1024/1536

DEFAULT_THRESHOLD = 0.5     # 人声判定阈值 (Silero v5 推荐 0.5)

# 48k->16k 抗混叠 FIR 参数 (截止 7.5kHz, 留过渡带至 8kHz)
_FIR_TAPS = 63
_FIR_CUTOFF = 7500.0

# 队列最多缓存 48k 帧数 (~1.0s); worker 跟不上时丢最旧, 只关心最新人声状态
QUEUE_MAX_FRAMES = 50

# 可选本地模型目录: server/model/silero_vad/silero_vad.jit
MODEL_DIR = Path(__file__).resolve().parent / "model" / "silero_vad"


class VoiceVAD:
    """Silero 人声 VAD (后台线程异步推理, TCP 线程零阻塞)"""

    def __init__(self,
                 model_dir: Path = MODEL_DIR,
                 threshold: float = DEFAULT_THRESHOLD,
                 device: str = "auto",
                 mic_sr: int = MIC_SR):
        self.model_dir = Path(model_dir)
        self.threshold = float(threshold)
        self.device_pref = str(device).lower()   # 'auto'/'cpu'/'cuda'
        # 输入采样率 (随固件/桥接芯片配置变化, 如 CH340 16kHz / CH343 48kHz)
        self.mic_sr = int(mic_sr) if mic_sr and mic_sr > 0 else MIC_SR
        self.ratio = max(1, int(round(self.mic_sr / TARGET_SR)))

        # 48k 单声道帧队列 (TCP 线程 append, worker drain)
        self._q: deque = deque(maxlen=QUEUE_MAX_FRAMES)
        self._q_lock = threading.Lock()

        # worker
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._wake = threading.Event()

        # 模型
        self._model = None
        self.device = "none"
        self._load_err: Optional[str] = None
        self._infer_lock = threading.Lock()

        # 流式重采样状态
        self._fir = None          # FIR 系数 (worker 内初始化)
        self._zi = None           # lfilter 状态
        self._lfilter = None
        self._resampler_ready = False  # 重采样器是否已按当前 mic_sr 初始化
        self._p16: list = []      # 16k 样本缓冲 (list, 用切片删除比 popleft 循环快)

        # 最新结果 (worker 写 / localizer 读; GIL 下 float/bool 赋值原子)
        self.voice_prob: float = 0.0
        self.is_speech: bool = False

    # ==================== 生命周期 ====================
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.clear()
        self._thread = threading.Thread(
            target=self._worker, name="VoiceVAD", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self._thread = None

    @property
    def model_ready(self) -> bool:
        return self._model is not None

    @property
    def load_error(self) -> Optional[str]:
        return self._load_err

    # ==================== 配置 ====================
    def set_threshold(self, threshold: float) -> None:
        self.threshold = max(0.0, min(1.0, float(threshold)))

    def set_input_sr(self, sr: int) -> None:
        """更新输入采样率 (首帧帧头带来实际采样率时调用)

        mic_sr=16000 时无需重采样, 直接送 Silero; 48k/32k 时按整数比抽取到 16k。
        不更新会导致按错误倍数抽取, Silero 判不出人声, 定位门控失效。
        """
        sr = int(sr)
        if sr <= 0 or sr == self.mic_sr:
            return
        self.mic_sr = sr
        self.ratio = max(1, int(round(sr / TARGET_SR)))
        self._resampler_ready = False   # 下次处理时按新比率重建
        self._zi = None
        self._p16.clear()

    def reset_states(self) -> None:
        """重置 Silero LSTM 状态与缓冲 (断线重连调用)"""
        if self._model is not None:
            try:
                with self._infer_lock:
                    self._model.reset_states()
            except Exception:
                pass
        with self._q_lock:
            self._q.clear()
        self._p16.clear()
        self._zi = None
        self.voice_prob = 0.0
        self.is_speech = False

    # ==================== TCP 线程入口 (极轻量) ====================
    def submit_frame(self, per_channel: np.ndarray) -> None:
        """接收一帧 (4, 1024) float32, 仅下混入队后立即返回

        不做重采样、不做推理, 保证不阻塞 TCP 接收线程。
        """
        if self._model is None and self._load_err is not None:
            # 模型已确定加载失败 -> 直接丢, 零开销 (localizer 退化能量 VAD)
            return
        try:
            mono = per_channel.mean(axis=0, dtype=np.float32)
        except Exception:
            return
        with self._q_lock:
            self._q.append(mono)
        self._wake.set()

    # 兼容旧名 (内部等价为 submit + 读当前结果)
    def ingest_frame(self, per_channel: np.ndarray) -> tuple[float, bool]:
        self.submit_frame(per_channel)
        return self.voice_prob, self.is_speech

    # ==================== worker ====================
    def _worker(self) -> None:
        # 1) 加载模型 (worker 内, 不阻塞任何实时线程)
        if not self._load_model():
            return
        # 2) 初始化抗混叠 FIR
        self._init_resampler()
        # 3) 主循环
        while not self._stop.is_set():
            self._wake.clear()
            blocks = self._drain_queue()
            if blocks:
                for blk in blocks:
                    self._process_frame(blk)
            else:
                # 无数据: 等待唤醒, 最多 20ms 自检一次退出标志
                self._wake.wait(0.02)

    def _drain_queue(self) -> list:
        with self._q_lock:
            if not self._q:
                return []
            blocks = [self._q.popleft() for _ in range(len(self._q))]
        return blocks

    # -------------------- 模型加载 --------------------
    def _load_model(self) -> bool:
        try:
            import torch  # noqa: F401
        except Exception as e:
            self._load_err = f"未安装 torch: {e}"
            print(f"[VoiceVAD] {self._load_err}", file=sys.stderr)
            return False
        try:
            model = None
            local_jit = self.model_dir / "silero_vad.jit"
            if local_jit.exists():
                import torch
                model = torch.jit.load(str(local_jit), map_location="cpu")
            else:
                try:
                    from silero_vad import load_silero_vad
                    model = load_silero_vad()
                except ImportError:
                    import torch
                    model, _ = torch.hub.load(
                        "snakers4/silero-vad", "silero_vad",
                        trust_repo=True, source="github")
            try:
                model.eval()
            except Exception:
                pass
            self._model = model
            # 设备选择 (auto 时实测 CPU/GPU 择优)
            self.device = self._select_device(model)
            try:
                model.reset_states()
            except Exception:
                pass
            print(f"[VoiceVAD] Silero 就绪, 推理设备: {self.device}",
                  file=sys.stderr)
            return True
        except Exception as e:
            self._load_err = f"Silero VAD 加载失败: {e}"
            print(f"[VoiceVAD] {self._load_err}", file=sys.stderr)
            return False

    def _select_device(self, model) -> str:
        """返回最终设备; auto 时对 CPU/GPU 稳态 benchmark 取快者"""
        import torch
        pref = self.device_pref
        if pref == "cpu":
            model.to("cpu")
            return "cpu"
        if pref == "cuda":
            if torch.cuda.is_available():
                model.to("cuda")
                return "cuda"
            model.to("cpu")
            return "cpu"

        # auto
        if not torch.cuda.is_available():
            model.to("cpu")
            return "cpu"
        try:
            cpu_ms = self._bench(model, "cpu")
            gpu_ms = self._bench(model, "cuda")
            winner = "cuda" if gpu_ms < cpu_ms else "cpu"
            model.to(winner)
            print(f"[VoiceVAD] benchmark  CPU={cpu_ms:.3f}ms  "
                  f"GPU={gpu_ms:.3f}ms -> 选 {winner}", file=sys.stderr)
            return winner
        except Exception as e:
            print(f"[VoiceVAD] benchmark 失败, 回退 CPU: {e}",
                  file=sys.stderr)
            model.to("cpu")
            return "cpu"

    @staticmethod
    def _bench(model, device: str, warmup: int = 5, runs: int = 40) -> float:
        """单次 512 块推理平均耗时 (ms)"""
        import torch
        model.to(device)
        try:
            model.reset_states()
        except Exception:
            pass
        x = torch.zeros(SILERO_CHUNK, device=device)
        with torch.inference_mode():
            for _ in range(warmup):
                model(x, TARGET_SR)
            if device == "cuda":
                torch.cuda.synchronize()
            t0 = time.perf_counter()
            for _ in range(runs):
                model(x, TARGET_SR)
            if device == "cuda":
                torch.cuda.synchronize()
        return (time.perf_counter() - t0) / runs * 1000.0

    # -------------------- 轻量整数比重采样 --------------------
    def _init_resampler(self) -> None:
        """按当前 mic_sr 初始化抗混叠 FIR; ratio==1 (输入已是 16k) 不需滤波"""
        if self.ratio <= 1:
            self._fir = None
            self._zi = None
        else:
            from scipy.signal import firwin, lfilter
            self._lfilter = lfilter
            self._fir = firwin(_FIR_TAPS, _FIR_CUTOFF, fs=self.mic_sr).astype(np.float32)
            self._zi = np.zeros(_FIR_TAPS - 1, dtype=np.float32)
        self._resampler_ready = True

    def _process_frame(self, mono: np.ndarray) -> None:
        """一段连续单声道: 若 mic_sr!=16k 则 FIR 抗混叠 -> 整数比抽取 -> 凑块推理"""
        if not self._resampler_ready:
            self._init_resampler()
        x = np.asarray(mono, dtype=np.float32)
        if x.size == 0:
            return
        if self.ratio <= 1:
            x16 = x
        else:
            # 流式低通 (维持 zi 保证跨帧连续)
            yf, self._zi = self._lfilter(self._fir, 1.0, x, zi=self._zi)
            # 整数比抽取 -> 16k
            x16 = yf[::self.ratio].astype(np.float32)
        self._p16.extend(x16.tolist())
        # 凑够 512 就推理; 一次性切片+del (C 层实现), 比 512 次 popleft 快
        while len(self._p16) >= SILERO_CHUNK:
            block = np.array(self._p16[:SILERO_CHUNK], dtype=np.float32)
            del self._p16[:SILERO_CHUNK]
            self._infer(block)

    # -------------------- 推理 --------------------
    def _infer(self, block16: np.ndarray) -> None:
        import torch
        try:
            with self._infer_lock:
                t = torch.from_numpy(block16)
                if self.device == "cuda":
                    t = t.to("cuda", non_blocking=True)
                with torch.inference_mode():
                    try:
                        prob = float(self._model(t, TARGET_SR).item())
                    except TypeError:
                        prob = float(self._model(t).item())
            self.voice_prob = max(0.0, min(1.0, prob))
        except Exception as e:
            print(f"[VoiceVAD] 推理异常: {e}", file=sys.stderr)
        # 阈值判定放在锁外 (threshold 可能被实时调整)
        self.is_speech = self.voice_prob >= self.threshold


# -------------------- 自测 --------------------
if __name__ == "__main__":
    vad = VoiceVAD()
    vad.start()
    try:
        # 等模型加载
        for _ in range(100):
            if vad.model_ready or vad.load_error:
                break
            time.sleep(0.1)
        if vad.load_error and not vad.model_ready:
            print("加载失败:", vad.load_error)
            sys.exit(1)
        t = np.linspace(0, 1, MIC_SR, endpoint=False)
        sig = 0.3 * np.sin(2 * np.pi * 150 * t) + 0.05 * np.random.randn(len(t))
        ch4 = np.stack([sig, sig, sig, sig]).astype(np.float32)
        t0 = time.perf_counter()
        for i in range(0, len(t), 1024):
            frame = ch4[:, i:i + 1024]
            if frame.shape[1] < 1024:
                break
            vad.submit_frame(frame)
        # 等 worker 消费
        time.sleep(0.3)
        print(f"设备={vad.device} 人声概率={vad.voice_prob:.3f} "
              f"is_speech={vad.is_speech}")
        # 测 submit_frame 单帧开销 (应为微秒级)
        n = 1000
        t0 = time.perf_counter()
        for _ in range(n):
            vad.submit_frame(ch4[:, :1024])
        print(f"submit_frame 平均 {(time.perf_counter()-t0)/n*1e6:.1f} 微秒/帧")
    finally:
        vad.stop()
