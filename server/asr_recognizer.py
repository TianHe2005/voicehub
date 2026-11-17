#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语音识别 (ASR) 模块 - 基于本地 Qwen3-ASR-0.6B

职责:
  1. 惰性加载 Qwen3-ASR-0.6B 模型 (自动探测 CUDA / CPU)
  2. 实时流: 接收 4 麦克风下混后的单声道音频, 环形缓冲, 按秒数窗口转写
  3. 离线文件: 对 WAV/MP3/FLAC 等文件做完整转写

风格与 audio_classifier.py / speaker_recognizer.py 保持一致:
  - 模型懒加载 (首次调用才 from_pretrained, 不阻塞启动)
  - 环形缓冲 deque + 锁, 线程安全
  - ingest_frame() 由 TCP 接收线程/降噪回调线程调用, 只做极轻量的入队
  - 推理交给后台线程 (见 manager.py), 绝不在接收线程同步跑

模型 API (qwen-asr 官方包):
  from qwen_asr import Qwen3ASRModel
  model = Qwen3ASRModel.from_pretrained(<model_dir>, dtype=..., device=...)
  res = model.transcribe(audio=(np_float32_1d, sample_rate), language=...)
  text = res[0].text ; lang = res[0].language
"""
from __future__ import annotations

import collections
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np

# 兼容 `python main.py` 与 `python -m server.main` 两种启动方式
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 模型目录: server/model/Qwen3-ASR-0.6B
MODEL_DIR = Path(__file__).resolve().parent / "model" / "Qwen3-ASR-0.6B"

# 采样率约定
STREAM_SR = 48000     # 上位机麦克风阵列流采样率 (帧级下混)
ASR_SR = 16000        # Qwen3-ASR 原生采样率
BUFFER_SECONDS = 12   # 实时环形缓冲最大秒数
MAX_WINDOW = 8        # 单次实时转写最大窗口秒数


def normalize_language(lang) -> str | None:
    """把前端传来的语言值归一化为模型需要的字符串; 空/auto 返回 None (自动检测)"""
    if not lang:
        return None
    l = str(lang).strip().lower()
    if l in ("", "auto", "none", "null", "自动", "自动检测"):
        return None
    if l in ("zh", "中文", "chinese", "zh-cn", "zh_cn", "cn", "普通话"):
        return "Chinese"
    if l in ("en", "英文", "english", "en-us", "en_us", "en-gb", "英语"):
        return "English"
    # 其它语言原样透传 (如 "Japanese" / "Cantonese" 等)
    return lang


class AsrRecognizer:
    """Qwen3-ASR 语音识别器: 实时流 + 离线文件双模式"""

    def __init__(self):
        self._model = None
        self._model_ready = False
        self._load_error = ""
        self._lock = threading.Lock()

        # 实时环形缓冲 (48kHz 单声道 float32)
        self._buf: collections.deque = collections.deque(
            maxlen=STREAM_SR * BUFFER_SECONDS)
        self._ingest_lock = threading.Lock()

    # -------------------- 模型加载 --------------------
    @property
    def model_ready(self) -> bool:
        return self._model_ready

    @property
    def load_error(self) -> str:
        return self._load_error

    def _ensure_model(self) -> bool:
        """惰性加载模型 (线程安全, 只加载一次)"""
        if self._model is not None:
            return True
        with self._lock:
            if self._model is not None:
                return True
            if not MODEL_DIR.exists():
                self._load_error = f"ASR 模型目录不存在: {MODEL_DIR}"
                self._model_ready = False
                return False
            try:
                from qwen_asr import Qwen3ASRModel
                import torch
                device = "cuda" if torch.cuda.is_available() else "cpu"
                dtype = "float16" if device == "cuda" else "float32"
                # 注意: transformers 的 from_pretrained 只认 device_map, 传 device
                # 会抛 TypeError; 且本项目的 qwen_asr 会把 kwargs 原样转发,
                # 绝不能静默回退成裸加载 (那样会变成 fp32 + CPU, 慢一个量级)
                if device == "cuda":
                    try:
                        self._model = Qwen3ASRModel.from_pretrained(
                            str(MODEL_DIR), dtype=dtype, device_map="cuda")
                    except Exception:
                        # device_map 需要 accelerate; 缺失时先 CPU 加载再整体搬上 GPU
                        self._model = Qwen3ASRModel.from_pretrained(
                            str(MODEL_DIR), dtype=dtype)
                        self._model.model = self._model.model.to(device)
                else:
                    self._model = Qwen3ASRModel.from_pretrained(
                        str(MODEL_DIR), dtype=dtype)
                self._model_ready = True
                self._load_error = ""
                return True
            except Exception as e:
                self._load_error = f"ASR 模型加载失败: {e}"
                self._model = None
                self._model_ready = False
                return False

    # -------------------- 实时缓冲 --------------------
    def ingest_frame(self, per_channel) -> None:
        """把一帧并入缓冲 (极轻量, 接收线程安全)

        输入支持 (4, N) float32 (内部下混) 或 (N,) 单声道 float32 (直接用)。
        manager 会预先下混好传单声道, 避免重复 mean。
        """
        arr = np.asarray(per_channel, dtype=np.float32)
        mono = arr.mean(axis=0) if arr.ndim == 2 else arr
        with self._ingest_lock:
            self._buf.extend(mono.tolist())

    def snapshot_seconds(self, seconds: float) -> np.ndarray:
        """取缓冲中最近 `seconds` 秒的单声道音频 (48kHz float32); 不足则全取"""
        n = int(STREAM_SR * seconds)
        with self._ingest_lock:
            arr = np.asarray(list(self._buf), dtype=np.float32)
        if arr.size == 0:
            return arr
        if arr.size > n:
            arr = arr[-n:]
        return arr

    def buffer_duration_seconds(self) -> float:
        with self._ingest_lock:
            return len(self._buf) / STREAM_SR

    def clear_buffer(self) -> None:
        with self._ingest_lock:
            self._buf.clear()

    # -------------------- 推理 --------------------
    def transcribe(self, audio, sample_rate: int, language=None) -> dict:
        """通用转写: 输入任意采样率单声道音频, 返回 dict 结果

        结果字段:
          ok / msg / text / language / duration(s) / infer_ms
        """
        if not self._ensure_model():
            return {"ok": False, "msg": self._load_error,
                    "text": "", "language": "",
                    "duration": 0.0, "infer_ms": 0.0}
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            return {"ok": True, "msg": "", "text": "", "language": "",
                    "duration": 0.0, "infer_ms": 0.0}
        # 统一到 16kHz (Qwen3-ASR 原生)
        if sample_rate != ASR_SR:
            try:
                from scipy.signal import resample_poly
                from math import gcd
                g = gcd(int(sample_rate), int(ASR_SR))
                up, down = ASR_SR // g, sample_rate // g
                audio = resample_poly(
                    np.asarray(audio, dtype=np.float32), up=up, down=down)
            except Exception:
                pass
            sample_rate = ASR_SR

        t0 = time.perf_counter()
        try:
            res_list = self._model.transcribe(
                audio=(audio, sample_rate),
                language=language or None,
            )
            res = res_list[0]
            text = (res.text or "").strip()
            lang = res.language or ""
            infer_ms = (time.perf_counter() - t0) * 1000
            return {
                "ok": True, "msg": "",
                "text": text, "language": lang,
                "duration": round(len(audio) / sample_rate, 2),
                "infer_ms": round(infer_ms, 1),
            }
        except Exception as e:
            return {"ok": False, "msg": f"ASR 推理失败: {e}",
                    "text": "", "language": "",
                    "duration": round(len(audio) / sample_rate, 2),
                    "infer_ms": round((time.perf_counter() - t0) * 1000, 1)}

    def transcribe_audio(self, audio_48k: np.ndarray,
                         language=None) -> dict:
        """离线分析: 直接转写 48kHz 单声道数组 (manager.analyze_file 用)"""
        return self.transcribe(audio_48k, STREAM_SR, language)

    def transcribe_file(self, wav_path, language=None) -> dict:
        """离线文件转写: 读取 WAV/MP3/FLAC/M4A/OGG → 16kHz 单声道 → 转写"""
        try:
            import soundfile as sf
            from scipy.signal import resample_poly
            from math import gcd
            audio, sr = sf.read(wav_path, dtype="float32")
            if audio.ndim > 1:
                audio = audio.mean(axis=1)
            if sr != ASR_SR:
                g = gcd(int(sr), int(ASR_SR))
                up, down = ASR_SR // g, sr // g
                audio = resample_poly(
                    np.asarray(audio, dtype=np.float32), up=up, down=down)
                sr = ASR_SR
            r = self.transcribe(audio, sr, language)
            r["file"] = os.path.basename(wav_path)
            return r
        except Exception as e:
            return {"ok": False, "msg": f"读取/转写失败: {e}",
                    "text": "", "language": "",
                    "duration": 0.0, "infer_ms": 0.0}

    def real_time_transcribe(self, window_seconds: float,
                             language=None,
                             prev_text: str = "") -> dict:
        """实时转写: 取缓冲最近 `window_seconds` 秒, 转写并计算增量文本

        增量策略 (避免重叠窗口重复输出):
          - 若新文本以旧文本开头 → 只输出"新增尾巴"
          - 若与旧文本完全不同 (新一轮发言) → 输出整句
          - 与旧文本相同 → new_text 为空 (无新增)
        """
        audio_48k = self.snapshot_seconds(
            min(window_seconds, MAX_WINDOW))
        if audio_48k.size == 0:
            return {"ok": True, "msg": "", "text": "", "new_text": "",
                    "language": "", "duration": 0.0, "infer_ms": 0.0}
        r = self.transcribe(audio_48k, STREAM_SR, language)
        text = r.get("text", "")
        new_text = ""
        if text:
            prev = (prev_text or "").strip()
            if text.startswith(prev) and len(text) > len(prev):
                new_text = text[len(prev):].lstrip(" ，。,.、;；:：!！?？")
            elif text != prev:
                new_text = text
        r["new_text"] = new_text
        return r
