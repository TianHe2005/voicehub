#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
说话人识别模块 (CAM++ / speech_campplus)

基于 modelscope pipeline 的 zero-shot 说话人确认:
  1. 提取 192 维 speaker embedding
  2. 与已注册说话人 embedding 做余弦相似度比对
  3. 相似度 > 阈值 → 判定为该说话人

音频流:
  ESP32 48kHz 4ch PCM → 下混单声道 → 48kHz 环形缓冲
  → 推理时取最新 N 秒 → resample 16kHz → 临时 WAV → pipeline 提取 embedding
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import List, Optional

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ------------------------------------------------------------------
# Monkey-patch: torchaudio >= 2.11 已移除 sox_effects, 但 modelscope
# 内部的 speaker_verification pipeline 还在用它做重采样 (rate effect)。
# 这里补一个最小兼容层, 用 torchaudio.functional.resample 替代。
# ------------------------------------------------------------------
try:
    import torchaudio
    if not hasattr(torchaudio, "sox_effects"):
        import torch
        import types as _types

        def _apply_effects_tensor(data, sample_rate, effects, channels_first=True):
            """最小兼容实现: 仅处理 modelscope 用到的 'rate' 重采样 effect"""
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
except Exception as _e:
    print(f"[SpeakerRecognizer] sox_effects patch skipped: {_e}", file=sys.stderr)

MODEL_DIR = Path(__file__).resolve().parent / "model" / "speech_campplus"

# 麦克风采样率 / 模型采样率
MIC_SR = 48000
TARGET_SR = 16000

# 环形缓冲 (默认 3 秒, 推理取最新 2 秒)
BUFFER_SECONDS = 3.0
INFERENCE_SECONDS = 2.0

# 默认判定阈值 (余弦相似度, 模型推荐 0.31)
DEFAULT_THRESHOLD = 0.31

# 最低音频能量 (dBFS), 低于此值视为静音不识别
SILENCE_DBFS = -50.0


class SpeakerRecognizer:
    """CAM++ 说话人识别器 (惰性加载模型)"""

    def __init__(self,
                 model_dir: Path = MODEL_DIR,
                 buffer_seconds: float = BUFFER_SECONDS,
                 inference_seconds: float = INFERENCE_SECONDS,
                 threshold: float = DEFAULT_THRESHOLD):
        self.model_dir = Path(model_dir)
        self.buffer_seconds = float(buffer_seconds)
        self.inference_seconds = float(inference_seconds)
        self.threshold = float(threshold)

        # 单声道 48kHz 环形缓冲
        buf_len = int(MIC_SR * self.buffer_seconds)
        self._buf: deque = deque(maxlen=buf_len)

        self._buf_lock = threading.Lock()
        self._infer_lock = threading.Lock()

        # modelscope pipeline (惰性加载)
        self._pipeline = None
        self._load_err: Optional[str] = None
        self._load_lock = threading.Lock()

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
                if not self.model_dir.exists():
                    raise FileNotFoundError(f"模型目录不存在: {self.model_dir}")
                self._pipeline = ms_pipeline(
                    task="speaker-verification",
                    model=str(self.model_dir),
                )
                return True
            except Exception as e:
                self._load_err = f"说话人模型加载失败: {e}"
                print(f"[SpeakerRecognizer] {self._load_err}", file=sys.stderr)
                return False

    @property
    def load_error(self) -> Optional[str]:
        return self._load_err

    @property
    def model_ready(self) -> bool:
        return self._pipeline is not None

    # -------------------- 缓冲管理 --------------------
    def ingest_frame(self, per_channel: np.ndarray) -> None:
        """接收一帧并入缓冲

        输入支持 (4, N) float32 (内部下混) 或 (N,) 单声道 float32 (直接用)。
        manager 会预先下混好传单声道, 避免重复 mean。
        """
        if per_channel is None:
            return
        try:
            arr = np.asarray(per_channel, dtype=np.float32)
            mono = arr.mean(axis=0) if arr.ndim == 2 else arr
        except Exception:
            return
        with self._buf_lock:
            self._buf.extend(mono.tolist())

    def buffer_duration_seconds(self) -> float:
        with self._buf_lock:
            return len(self._buf) / MIC_SR

    def clear_buffer(self) -> None:
        with self._buf_lock:
            self._buf.clear()

    # -------------------- 音频处理 --------------------
    def _get_inference_audio(self) -> np.ndarray:
        """从缓冲取最新 inference_seconds 秒音频 (48kHz → 16kHz)"""
        need = int(MIC_SR * self.inference_seconds)
        with self._buf_lock:
            have = len(self._buf)
            if have < need:
                audio_48k = np.array(list(self._buf), dtype=np.float32)
            else:
                audio_48k = np.array(
                    list(self._buf)[-need:], dtype=np.float32)
        if audio_48k.size < MIC_SR * 0.5:  # < 0.5s 不够
            return np.array([], dtype=np.float32)
        # 重采样 48k → 16k (整数比 3:1, 用 resample_poly 极快且不卡死)
        try:
            from scipy.signal import resample_poly
            audio_16k = resample_poly(
                audio_48k.astype(np.float32), up=1, down=3).astype(np.float32)
        except Exception:
            # 退化: 直接 3:1 抽取
            audio_16k = audio_48k[::3].astype(np.float32)
        return audio_16k

    @staticmethod
    def _save_temp_wav(audio: np.ndarray, sr: int = TARGET_SR) -> str:
        """保存到临时 WAV 文件, 返回路径"""
        import soundfile as sf
        fd, path = tempfile.mkstemp(suffix=".wav", prefix="sr_")
        os.close(fd)
        sf.write(path, audio, sr, subtype="FLOAT")
        return path

    @staticmethod
    def _energy_dbfs(audio: np.ndarray) -> float:
        if audio.size == 0:
            return -120.0
        return float(10 * np.log10(np.mean(audio ** 2) + 1e-12))

    # -------------------- Embedding 提取 --------------------
    def extract_embedding(self, wav_path: str) -> np.ndarray:
        """从 WAV 文件提取 192 维 embedding

        方法: sv([wav, wav], output_emb=True) → embs[0]
        用自比较调用确保返回该 wav 的纯 embedding
        """
        if not self._ensure_model():
            return np.array([])
        try:
            with self._infer_lock:
                r = self._pipeline(
                    [wav_path, wav_path],
                    output_emb=True,
                    thr=self.threshold,
                )
            embs = np.asarray(r["embs"])
            return embs[0].flatten().astype(np.float32)
        except Exception as e:
            print(f"[SpeakerRecognizer] extract_embedding: {e}", file=sys.stderr)
            return np.array([])

    def extract_embedding_from_array(self, audio_16k: np.ndarray) -> np.ndarray:
        """从 numpy 数组提取 embedding (通过临时 WAV)"""
        if audio_16k.size < TARGET_SR * 0.3:  # < 0.3s
            return np.array([])
        tmp_path = None
        try:
            tmp_path = self._save_temp_wav(audio_16k, TARGET_SR)
            return self.extract_embedding(tmp_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    # -------------------- 说话人识别 --------------------
    def recognize(self, registered: list) -> dict:
        """对最新一段音频执行说话人识别

        Args:
            registered: [{id, name, embedding(np.ndarray)}, ...]
        Returns:
          {
            ok: bool, msg: str,
            speaker_id: int|None, speaker_name: str,
            score: float,            # 最佳余弦相似度
            all_scores: [{id, name, score}],
            infer_ms: float,
            duration: float,         # 音频时长
            ts: float,                # 时间戳
            is_silence: bool,         # 是否静音
          }
        """
        ts = time.time()
        if not self._ensure_model():
            return self._fail(self._load_err or "模型未就绪", ts)

        audio_16k = self._get_inference_audio()
        if audio_16k.size < TARGET_SR * 0.5:
            return self._fail("缓冲音频太短", ts, duration=audio_16k.size / TARGET_SR)

        # 静音检测: 能量太低直接跳过
        energy = self._energy_dbfs(audio_16k)
        if energy < SILENCE_DBFS:
            return {
                "ok": True, "msg": "静音", "is_silence": True,
                "speaker_id": None, "speaker_name": "静音",
                "score": 0.0, "all_scores": [],
                "infer_ms": 0.0, "duration": audio_16k.size / TARGET_SR,
                "ts": ts, "energy_db": round(energy, 1),
            }

        # 提取 embedding
        t0 = time.perf_counter()
        emb = self.extract_embedding_from_array(audio_16k)
        infer_ms = (time.perf_counter() - t0) * 1000

        if emb.size == 0:
            return self._fail("embedding 提取失败", ts,
                              duration=audio_16k.size / TARGET_SR,
                              infer_ms=infer_ms)

        # 与已注册说话人比对 (余弦相似度)
        all_scores = []
        best_id = None
        best_name = "未知"
        best_score = -1.0

        for spk in registered:
            spk_emb = spk.get("embedding")
            if spk_emb is None or np.asarray(spk_emb).size == 0:
                continue
            spk_emb = np.asarray(spk_emb, dtype=np.float32).flatten()
            score = float(
                np.dot(emb, spk_emb) /
                (np.linalg.norm(emb) * np.linalg.norm(spk_emb) + 1e-12)
            )
            all_scores.append({
                "id": spk["id"], "name": spk["name"],
                "score": round(score, 4),
            })
            if score > best_score:
                best_score = score
                best_id = spk["id"]
                best_name = spk["name"]

        all_scores.sort(key=lambda x: x["score"], reverse=True)
        is_match = best_score >= self.threshold and best_id is not None

        return {
            "ok": True, "msg": "", "is_silence": False,
            "speaker_id": best_id if is_match else None,
            "speaker_name": best_name if is_match else "未知说话人",
            "score": round(best_score, 4),
            "is_match": is_match,
            "all_scores": all_scores,
            "infer_ms": round(infer_ms, 1),
            "duration": round(audio_16k.size / TARGET_SR, 2),
            "ts": ts, "energy_db": round(energy, 1),
        }

    def _fail(self, msg: str, ts: float,
              duration: float = 0, infer_ms: float = 0) -> dict:
        return {
            "ok": False, "msg": msg, "is_silence": False,
            "speaker_id": None, "speaker_name": "",
            "score": 0.0, "all_scores": [],
            "infer_ms": infer_ms, "duration": duration,
            "ts": ts, "energy_db": 0,
        }

    # -------------------- 配置 --------------------
    def set_threshold(self, threshold: float) -> None:
        self.threshold = max(0.0, min(1.0, float(threshold)))


# -------------------- 自测 --------------------
if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1:
        wav = _sys.argv[1]
    else:
        wav = str(MODEL_DIR / "examples" / "speaker1_a_cn_16k.wav")
    print(f"测试 WAV: {wav}")
    sr = SpeakerRecognizer()
    emb = sr.extract_embedding(wav)
    if emb.size > 0:
        print(f"embedding shape: {emb.shape}, norm: {np.linalg.norm(emb):.4f}")
        print(f"前 5 维: {emb[:5]}")
    else:
        print("提取失败:", sr.load_error)
