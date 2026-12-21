#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BirdNET v2.4 鸟叫检测器 (TFLite, 用于声源定位门控)

职责:
  1. 惰性加载 BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite + 标签
  2. 维护 3 秒 48kHz 单声道环形缓冲 (模型输入固定 144000 样本)
  3. classify() 对最新 3 秒做推理, 返回鸟叫最高分 + Top 物种
  4. 非鸟类标签 (Dog/Engine/Noise/人声等) 不参与鸟叫得分

模型输入是原始波形 (1, 144000) float32, 输出 6522 个类别的 logits,
因此需要自行做 sigmoid 得到概率。推理约 30ms (CPU, LiteRT)。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np

# 兼容 `python main.py` 与 `python -m server.main` 两种启动方式
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MODEL_DIR = Path(__file__).resolve().parent / "model" / "BirdNET"
MODEL_FILE = MODEL_DIR / "BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite"
LABELS_FILE = MODEL_DIR / "BirdNET_GLOBAL_6K_V2.4_Labels.txt"

SAMPLE_RATE = 48000
WINDOW_SAMPLES = 3 * SAMPLE_RATE      # BirdNET 固定 3 秒窗口
DEFAULT_TOP_K = 5


def _load_interpreter():
    """按优先级加载 TFLite 运行时, 返回 Interpreter 类

    1. ai-edge-litert (LiteRT, Windows 有官方 wheel, 导入快)
    2. tflite_runtime (Linux/树莓派常见)
    3. tensorflow.lite (兜底, 体积大且导入慢)
    """
    try:
        from ai_edge_litert.interpreter import Interpreter
        return Interpreter, "ai-edge-litert"
    except Exception:
        pass
    try:
        from tflite_runtime.interpreter import Interpreter
        return Interpreter, "tflite-runtime"
    except Exception:
        pass
    try:
        from tensorflow.lite import Interpreter
        return Interpreter, "tensorflow"
    except Exception:
        pass
    raise RuntimeError(
        "未找到 TFLite 运行时, 请安装 ai-edge-litert: "
        "pip install ai-edge-litert")


class BirdDetector:
    """BirdNET 鸟叫检测器 (惰性加载模型, 线程安全)"""

    def __init__(self, model_dir: Path = MODEL_DIR,
                 top_k: int = DEFAULT_TOP_K):
        self.model_dir = Path(model_dir)
        self.model_file = self.model_dir / MODEL_FILE.name
        self.labels_file = self.model_dir / LABELS_FILE.name
        self.top_k = int(top_k)

        # 环形缓冲: 只保留最新 3 秒
        self._buf = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
        self._filled = 0
        self._buf_lock = threading.Lock()

        # 模型 (惰性加载)
        self._interp = None
        self._input_index = 0
        self._output_index = 0
        self._labels: List[str] = []
        self._bird_mask: Optional[np.ndarray] = None
        self._branch_names: List[str] = []
        self._runtime = ""
        self._load_err: Optional[str] = None
        self._load_lock = threading.Lock()
        self._infer_lock = threading.Lock()

    # -------------------- 模型加载 --------------------
    @property
    def model_ready(self) -> bool:
        return self._interp is not None

    @property
    def load_error(self) -> Optional[str]:
        return self._load_err

    @property
    def runtime(self) -> str:
        return self._runtime

    def _ensure_model(self) -> bool:
        if self._interp is not None:
            return True
        if self._load_err is not None:
            return False
        with self._load_lock:
            if self._interp is not None:
                return True
            if self._load_err is not None:
                return False
            try:
                if not self.model_file.exists():
                    raise FileNotFoundError(f"模型文件不存在: {self.model_file}")
                if not self.labels_file.exists():
                    raise FileNotFoundError(f"标签文件不存在: {self.labels_file}")

                Interpreter, runtime = _load_interpreter()
                interp = Interpreter(
                    model_path=str(self.model_file),
                    num_threads=max(1, min(4, os.cpu_count() or 1)),
                )
                interp.allocate_tensors()
                in_detail = interp.get_input_details()[0]
                out_detail = interp.get_output_details()[0]
                if int(in_detail["shape"][-1]) != WINDOW_SAMPLES:
                    raise ValueError(
                        f"模型输入长度异常: {in_detail['shape']}")

                with open(self.labels_file, "r", encoding="utf-8") as f:
                    labels = [line.strip() for line in f if line.strip()]
                if len(labels) != int(out_detail["shape"][-1]):
                    raise ValueError(
                        f"标签数 {len(labels)} 与模型输出 "
                        f"{out_detail['shape'][-1]} 不一致")

                # 非鸟类类别在 v2.4 标签里形如 "Dog_Dog" (学名==俗名),
                # 鸟类均为 "学名_俗名"。
                bird_mask = np.array(
                    [lb.split("_", 1)[0] != lb.split("_", 1)[-1]
                     for lb in labels], dtype=bool)
                # 形如 "Gryllus assimilis_Gryllus assimilis" 的蟋蟀类学名俗名一致,
                # 也按非鸟处理; 无俗名段 (无下划线) 的条目按鸟类处理。
                bird_mask |= np.array(
                    ["_" not in lb for lb in labels], dtype=bool)

                self._interp = interp
                self._input_index = int(in_detail["index"])
                self._output_index = int(out_detail["index"])
                self._labels = labels
                self._bird_mask = bird_mask
                self._branch_names = [
                    lb.split("_", 1)[0] for lb in labels]
                self._runtime = runtime
                return True
            except Exception as e:
                self._load_err = f"BirdNET 加载失败: {e}"
                print(f"[BirdDetector] {self._load_err}", file=sys.stderr)
                return False

    def preload(self) -> bool:
        """预加载模型 (开启门控时调用, 避免等音频到位才加载)"""
        return self._ensure_model()

    # -------------------- 缓冲写入 (TCP 线程调用) --------------------
    def ingest_frame(self, mono: np.ndarray) -> None:
        """把一帧单声道 48kHz float32 写入环形缓冲"""
        if mono is None:
            return
        arr = np.asarray(mono, dtype=np.float32).reshape(-1)
        n = arr.size
        if n == 0:
            return
        if n >= WINDOW_SAMPLES:
            with self._buf_lock:
                self._buf[:] = arr[-WINDOW_SAMPLES:]
                self._filled = WINDOW_SAMPLES
            return
        with self._buf_lock:
            self._buf[:-n] = self._buf[n:]
            self._buf[-n:] = arr
            self._filled = min(WINDOW_SAMPLES, self._filled + n)

    def clear_buffer(self) -> None:
        with self._buf_lock:
            self._buf.fill(0.0)
            self._filled = 0

    @property
    def filled_samples(self) -> int:
        with self._buf_lock:
            return self._filled

    def buffer_duration_seconds(self) -> float:
        return self.filled_samples / SAMPLE_RATE

    @property
    def ready(self) -> bool:
        """缓冲是否已足够 3 秒 (不足时补零会拉低分数, 不做判定)"""
        return self.filled_samples >= WINDOW_SAMPLES

    def _snapshot(self) -> np.ndarray:
        with self._buf_lock:
            return self._buf.copy()

    # -------------------- 推理 --------------------
    def classify(self) -> dict:
        """对最新 3 秒推理, 返回鸟叫最高分与 Top 物种"""
        ts = time.time()
        if not self._ensure_model():
            return {
                "ok": False, "msg": self._load_err or "模型未就绪",
                "bird_score": 0.0, "species": "", "scientific": "",
                "top": [], "infer_ms": 0.0, "duration": 0.0, "ts": ts,
            }
        if not self.ready:
            return {
                "ok": False, "msg": "缓冲音频不足 3 秒, 等待更多数据",
                "bird_score": 0.0, "species": "", "scientific": "",
                "top": [], "infer_ms": 0.0,
                "duration": round(self.buffer_duration_seconds(), 2),
                "ts": ts,
            }

        audio = self._snapshot()[None, :]
        t0 = time.perf_counter()
        try:
            with self._infer_lock:
                self._interp.set_tensor(self._input_index, audio)
                self._interp.invoke()
                logits = self._interp.get_tensor(
                    self._output_index)[0].astype(np.float32)
        except Exception as e:
            return {
                "ok": False, "msg": f"推理异常: {e}",
                "bird_score": 0.0, "species": "", "scientific": "",
                "top": [], "infer_ms": (time.perf_counter() - t0) * 1000,
                "duration": WINDOW_SAMPLES / SAMPLE_RATE, "ts": ts,
            }
        infer_ms = (time.perf_counter() - t0) * 1000

        # logits -> 概率 (BirdNET 默认 sensitivity=1.0)
        probs = 1.0 / (1.0 + np.exp(-logits))
        bird_probs = np.where(self._bird_mask, probs, -1.0)

        k = min(self.top_k, int(bird_probs.size))
        idx = np.argpartition(-bird_probs, k - 1)[:k]
        idx = idx[np.argsort(-bird_probs[idx])]

        top = []
        for i in idx:
            label = self._labels[int(i)]
            scientific, _, common = label.partition("_")
            top.append({
                "species": common or scientific,
                "scientific": scientific,
                "label": label,
                "score": round(float(bird_probs[int(i)]), 4),
            })

        best = top[0] if top else None
        return {
            "ok": True, "msg": "",
            "bird_score": best["score"] if best else 0.0,
            "species": best["species"] if best else "",
            "scientific": best["scientific"] if best else "",
            "top": top,
            "infer_ms": round(infer_ms, 1),
            "duration": round(WINDOW_SAMPLES / SAMPLE_RATE, 2),
            "ts": ts,
        }

    # -------------------- 离线检测 (整段音频) --------------------
    def detect_audio(self, audio: np.ndarray,
                     sr: int = SAMPLE_RATE) -> Tuple[float, List[dict]]:
        """对任意长度单声道音频逐 3 秒滑窗检测, 返回 (最高分, Top 物种)

        用于离线分析页/自测; 滑窗步长 1.5 秒。
        """
        if not self._ensure_model():
            return 0.0, []
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if sr != SAMPLE_RATE:
            raise ValueError(f"仅支持 {SAMPLE_RATE}Hz 音频, 当前 {sr}Hz")
        if arr.size < WINDOW_SAMPLES:
            arr = np.pad(arr, (WINDOW_SAMPLES - arr.size, 0))

        step = WINDOW_SAMPLES // 2
        best_score = 0.0
        best_top: List[dict] = []
        for start in range(0, arr.size - WINDOW_SAMPLES + 1, step):
            frame = arr[start:start + WINDOW_SAMPLES][None, :]
            with self._infer_lock:
                self._interp.set_tensor(self._input_index, frame)
                self._interp.invoke()
                logits = self._interp.get_tensor(
                    self._output_index)[0].astype(np.float32)
            probs = 1.0 / (1.0 + np.exp(-logits))
            bird_probs = np.where(self._bird_mask, probs, -1.0)
            score = float(bird_probs.max())
            if score > best_score:
                best_score = score
                k = min(self.top_k, int(bird_probs.size))
                idx = np.argpartition(-bird_probs, k - 1)[:k]
                idx = idx[np.argsort(-bird_probs[idx])]
                best_top = []
                for i in idx:
                    label = self._labels[int(i)]
                    scientific, _, common = label.partition("_")
                    best_top.append({
                        "species": common or scientific,
                        "scientific": scientific,
                        "label": label,
                        "score": round(float(bird_probs[int(i)]), 4),
                    })
        return round(best_score, 4), best_top


# ------------------------------------------------------------
# 快速自测:  python bird_detector.py <wav_path>
# ------------------------------------------------------------
if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1:
        import soundfile as sf
        det = BirdDetector()
        data, sr = sf.read(_sys.argv[1], dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        if sr != SAMPLE_RATE:
            import scipy.signal as sig
            data = sig.resample(
                data, int(data.size * SAMPLE_RATE / sr)).astype(np.float32)
        score, top = det.detect_audio(data)
        print(f"bird_score={score:.4f}")
        for r in top:
            print(f"  {r['species']:32s} {r['scientific']:32s} {r['score']:.4f}")
    else:
        print("用法: python bird_detector.py <wav_path>")
