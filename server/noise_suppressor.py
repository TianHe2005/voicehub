#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DFSMN 语音降噪模块 (model/Noise_Cancelling)

基于 modelscope pipeline 的 acoustic_noise_suppression:
  - 输入: 48kHz 单声道 float32
  - 输出: 48kHz 单声道 float32 (降噪后)
  - 流式处理: 逐帧入队 → 后台 worker 线程消费 → 降噪输出 (回调 / 输出缓冲)

工作流模式 (由 manager 控制):
  sequential (先降噪): raw → denoise(异步) → 回调喂 [classifier, recognizer]
  parallel   (并行):   raw → [classifier, recognizer] + denoise(异步) → 录制/输出
  off        (关闭):   不降噪

流式处理说明:
  DFSMN pipeline 流式模式要求每次输入 ≥ 3840 bytes (PCM16),
  即 1920 samples = 40ms (48kHz)。
  上位机每帧 1024 samples ≈ 21ms, worker 累积够 block 才推理一次。

关键设计:
  ingest_samples() 仅入队, 绝不阻塞 TCP 接收线程;
  模型推理全部在后台 worker 线程执行, 避免拖垮声源定位。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 同 speaker_recognizer.py: torchaudio >= 2.11 移除了 sox_effects,
# modelscope 的 pipeline 会用到, 这里补兼容层
try:
    import torchaudio
    if not hasattr(torchaudio, "sox_effects"):
        import types as _types

        def _apply_effects_tensor(data, sample_rate, effects, channels_first=True):
            sr = sample_rate
            for eff in effects:
                if eff and eff[0] == "rate":
                    target_sr = int(eff[1])
                    if sr != target_sr:
                        data = torchaudio.functional.resample(
                            data, orig_freq=sr, new_freq=target_sr)
                        sr = target_sr
            return data, sr

        _mock = _types.SimpleNamespace(apply_effects_tensor=_apply_effects_tensor)
        torchaudio.sox_effects = _mock
except Exception:
    pass

MODEL_DIR = Path(__file__).resolve().parent / "model" / "Noise_Cancelling"

# 流式处理的最小 block_size (bytes, PCM16)
# 3840 bytes = 1920 samples (int16) = 40ms @ 48kHz
STREAM_BLOCK_BYTES = 3840
STREAM_BLOCK_SAMPLES = STREAM_BLOCK_BYTES // 2  # int16 → 1920 samples
MIC_SR = 48000


class NoiseSuppressor:
    """DFSMN 语音降噪器 (流式异步, 惰性加载)"""

    def __init__(self, model_dir: Path = MODEL_DIR):
        self.model_dir = Path(model_dir)

        # 输入队列: 待推理的 float32 单声道片段 (TCP 线程入队, worker 消费)
        self._in_queue: deque = deque(maxlen=STREAM_BLOCK_SAMPLES * 16)
        self._in_lock = threading.Lock()
        # 累积缓冲: worker 把队列片段拼到这里, 够 block 才推理
        self._in_buf: deque = deque(maxlen=STREAM_BLOCK_SAMPLES * 4)
        # 输出缓冲: 降噪后的 float32 样本
        self._out_buf: deque = deque(maxlen=STREAM_BLOCK_SAMPLES * 8)
        self._out_lock = threading.Lock()

        self._proc_lock = threading.Lock()

        # modelscope pipeline
        self._pipeline = None
        self._load_err: Optional[str] = None
        self._load_lock = threading.Lock()

        # 后台 worker 线程
        self._worker_thread: Optional[threading.Thread] = None
        self._worker_stop = threading.Event()
        self._worker_wake = threading.Event()  # 入队后唤醒 worker
        self._worker_started = False

        # 降噪输出回调 (供 sequential 模式桥接给分类器/识别器)
        # 签名: cb(denoised_mono: np.ndarray) -> None
        self._on_denoised: Optional[Callable[[np.ndarray], None]] = None
        self._cb_lock = threading.Lock()

        # 统计
        self._processed_blocks = 0
        self._total_in_samples = 0
        self._total_out_samples = 0

    # -------------------- 模型加载 --------------------
    def _ensure_model(self) -> bool:
        if self._pipeline is not None:
            return True
        if self._load_err is not None:
            return False
        with self._load_lock:
            if self._pipeline is not None:
                return True
            try:
                from modelscope.pipelines import pipeline as ms_pipeline
                from modelscope.utils.constant import Tasks
                if not self.model_dir.exists():
                    raise FileNotFoundError(f"模型目录不存在: {self.model_dir}")
                self._pipeline = ms_pipeline(
                    Tasks.acoustic_noise_suppression,
                    model=str(self.model_dir),
                    stream_mode=True,
                )
                return True
            except Exception as e:
                self._load_err = f"降噪模型加载失败: {e}"
                print(f"[NoiseSuppressor] {self._load_err}", file=sys.stderr)
                return False

    @property
    def load_error(self) -> Optional[str]:
        return self._load_err

    @property
    def model_ready(self) -> bool:
        return self._pipeline is not None

    # -------------------- 回调设置 --------------------
    def set_on_denoised(self, cb: Optional[Callable[[np.ndarray], None]]) -> None:
        """设置降噪输出回调 (供 sequential 模式把降噪音频桥接给分类器/识别器)"""
        with self._cb_lock:
            self._on_denoised = cb

    # -------------------- 后台 worker 线程 --------------------
    def start_worker(self) -> None:
        """启动后台降噪 worker 线程 (惰性加载模型也在 worker 内做)"""
        if self._worker_started:
            return
        self._worker_started = True
        self._worker_stop.clear()
        self._worker_wake.clear()
        t = threading.Thread(target=self._worker_loop,
                             name="NoiseSuppressor", daemon=True)
        self._worker_thread = t
        t.start()

    def stop_worker(self) -> None:
        """停止 worker 线程"""
        self._worker_stop.set()
        self._worker_wake.set()
        t = self._worker_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.5)
        self._worker_thread = None
        self._worker_started = False
        with self._in_lock:
            self._in_queue.clear()
            self._in_buf.clear()
        with self._out_lock:
            self._out_buf.clear()

    def _worker_loop(self) -> None:
        """后台线程: 消费输入队列 → 累积 → 凑够 block 推理 → 输出"""
        # 先惰性加载模型 (在 worker 线程内, 不阻塞 TCP 线程)
        if not self._ensure_model():
            # 模型不可用, worker 退出 (manager 端会透传原始音频)
            return
        while not self._worker_stop.is_set():
            # 取走队列里所有片段
            chunks = []
            with self._in_lock:
                while self._in_queue:
                    chunks.append(self._in_queue.popleft())
            if not chunks:
                # 没数据, 等待唤醒 (最多 0.2s 醒一次以响应 stop)
                self._worker_wake.clear()
                self._worker_wake.wait(timeout=0.2)
                continue

            # 累积到 _in_buf
            for c in chunks:
                self._in_buf.extend(c.tolist())
                self._total_in_samples += c.size

            # 尽可能处理完整 block
            output_chunks = []
            with self._proc_lock:
                while True:
                    if len(self._in_buf) < STREAM_BLOCK_SAMPLES:
                        break
                    block = np.array(
                        list(self._in_buf)[:STREAM_BLOCK_SAMPLES],
                        dtype=np.float32)
                    for _ in range(STREAM_BLOCK_SAMPLES):
                        self._in_buf.popleft()

                    block_int16 = np.clip(
                        block * 32767, -32768, 32767).astype(np.int16)
                    pcm_bytes = block_int16.tobytes()
                    try:
                        from modelscope.outputs import OutputKeys
                        result = self._pipeline(pcm_bytes)
                        out_pcm = result.get(OutputKeys.OUTPUT_PCM)
                        if out_pcm and len(out_pcm) > 0:
                            out_int16 = np.frombuffer(
                                out_pcm, dtype=np.int16
                            ).astype(np.float32) / 32767.0
                            output_chunks.append(out_int16)
                            self._processed_blocks += 1
                            self._total_out_samples += len(out_int16)
                        else:
                            output_chunks.append(block)
                    except Exception as e:
                        print(f"[NoiseSuppressor] process error: {e}",
                              file=sys.stderr)
                        output_chunks.append(block)

            if not output_chunks:
                continue

            denoised = np.concatenate(output_chunks)
            # 写入输出缓冲
            with self._out_lock:
                self._out_buf.extend(denoised.tolist())
            # 回调 (sequential 模式把降噪音频喂给分类器/识别器)
            cb = self._on_denoised
            if cb is not None:
                try:
                    with self._cb_lock:
                        cb(denoised)
                except Exception as e:
                    print(f"[NoiseSuppressor] callback error: {e}",
                          file=sys.stderr)

    # -------------------- 流式入队 (TCP 线程调用, 非阻塞) --------------------
    def ingest_samples(self, audio_f32: np.ndarray) -> None:
        """非阻塞入队: 把一段 float32 单声道音频塞给后台 worker

        设计: 绝不在 TCP 接收线程跑模型推理, 只做轻量入队 + 唤醒。
        """
        if audio_f32 is None or audio_f32.size == 0:
            return
        # 如果 worker 没起来或模型不可用, 直接丢弃 (manager 端会透传原始音频给后续模块)
        if not self._worker_started:
            return
        a = np.ascontiguousarray(audio_f32, dtype=np.float32)
        with self._in_lock:
            self._in_queue.append(a)
        self._worker_wake.set()

    def get_denoised(self, n_samples: int) -> np.ndarray:
        """从输出缓冲取 n_samples 个降噪样本"""
        with self._out_lock:
            have = len(self._out_buf)
            if have < n_samples:
                return np.array([], dtype=np.float32)
            return np.array(list(self._out_buf)[:n_samples], dtype=np.float32)

    def clear_buffers(self) -> None:
        with self._in_lock:
            self._in_queue.clear()
            self._in_buf.clear()
        with self._out_lock:
            self._out_buf.clear()
        self._processed_blocks = 0
        self._total_in_samples = 0
        self._total_out_samples = 0

    def status(self) -> dict:
        return {
            "model_ready": self.model_ready,
            "load_error": self.load_error or "",
            "processed_blocks": self._processed_blocks,
            "in_buffer_samples": len(self._in_buf) + len(self._in_queue),
            "out_buffer_samples": len(self._out_buf),
            "worker_running": self._worker_started,
        }

    # -------------------- 批量降噪 (用于 WAV 文件, 同步) --------------------
    def _process_block_sync(self, block: np.ndarray) -> np.ndarray:
        """同步推理一个 block (仅 denoise_wav 离线场景使用)"""
        if not self._ensure_model():
            return block.astype(np.float32)
        block_int16 = np.clip(
            block * 32767, -32768, 32767).astype(np.int16)
        pcm_bytes = block_int16.tobytes()
        try:
            from modelscope.outputs import OutputKeys
            result = self._pipeline(pcm_bytes)
            out_pcm = result.get(OutputKeys.OUTPUT_PCM)
            if out_pcm and len(out_pcm) > 0:
                return np.frombuffer(
                    out_pcm, dtype=np.int16).astype(np.float32) / 32767.0
        except Exception as e:
            print(f"[NoiseSuppressor] sync process error: {e}",
                  file=sys.stderr)
        return block.astype(np.float32)

    def denoise_wav(self, wav_path: str, output_path: str = None) -> str:
        """降噪整个 WAV 文件 (非流式, 同步)

        返回输出文件路径
        """
        if not self._ensure_model():
            # 模型未加载 → 直接拷贝
            if output_path:
                import shutil
                shutil.copy(wav_path, output_path)
                return output_path
            return wav_path

        try:
            import soundfile as sf
            audio, sr = sf.read(wav_path, dtype="float32")
            if audio.ndim > 1:
                audio = audio.mean(axis=1)  # 混单声道
            if sr != MIC_SR:
                from scipy.signal import resample_poly
                from math import gcd
                g = gcd(int(sr), int(MIC_SR))
                audio = resample_poly(
                    np.asarray(audio, dtype=np.float32),
                    up=MIC_SR // g, down=sr // g)

            # 逐 block 同步处理
            denoised_chunks = []
            for i in range(0, len(audio), STREAM_BLOCK_SAMPLES):
                chunk = audio[i:i + STREAM_BLOCK_SAMPLES]
                if len(chunk) < STREAM_BLOCK_SAMPLES:
                    pad = np.zeros(STREAM_BLOCK_SAMPLES - len(chunk),
                                   dtype=np.float32)
                    chunk = np.concatenate([chunk, pad])
                out = self._process_block_sync(chunk)
                denoised_chunks.append(out)
            denoised = np.concatenate(denoised_chunks)[:len(audio)]

            if not output_path:
                import tempfile
                fd, output_path = tempfile.mkstemp(suffix=".wav", prefix="dn_")
                os.close(fd)
            sf.write(output_path, denoised, MIC_SR, subtype="FLOAT")
            return output_path
        except Exception as e:
            print(f"[NoiseSuppressor] denoise_wav: {e}", file=sys.stderr)
            return wav_path


# -------------------- 自测 --------------------
if __name__ == "__main__":
    import sys as _sys
    ns = NoiseSuppressor()
    print("model_ready:", ns.model_ready)
    if ns.load_error:
        print("load_error:", ns.load_error)
    # 测试异步流式入队
    ns.start_worker()
    time.sleep(0.5)  # 给 worker 加载模型
    received = []
    ns.set_on_denoised(lambda d: received.append(d.size))
    test = np.random.uniform(-0.1, 0.1, STREAM_BLOCK_SAMPLES * 3).astype(np.float32)
    ns.ingest_samples(test)
    time.sleep(1.0)
    print("blocks processed:", ns._processed_blocks)
    print("callback received chunks:", len(received))
    print("status:", ns.status())
    ns.stop_worker()
