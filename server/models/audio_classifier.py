#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
零样本音频分类器 (基于 CLAP / launch.shot-audio-classification)

职责:
  1. 加载本地 CLAP 模型 (zero-shot-audio-classification pipeline)
  2. 维护一个环形缓冲区, 持续接收 4ch 麦克风 PCM, 下混成单声道 48kHz
  3. 按需对最新一段音频执行零样本分类, 返回 [{label, score}] 列表
  4. 线程安全: 写入 (TCP 线程) 与推理 (后台线程) 用锁保护

与 test/test.py 保持一致的推理流程:
  librosa.load(, sr=48000) -> audio_classifier(audio_array, candidate_labels=...)
由于本模块直接从 PCM float32 环缓冲取数, 无需重新解码 WAV, 可省掉磁盘 IO。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import List, Optional

import numpy as np

# 兼容两种启动方式
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MODEL_DIR = Path(__file__).resolve().parent / "model" / "shot-audio-classification"

# 每帧 PCM 样本数 (与 localizer / tcp_client 一致)
FRAME_SAMPLES = 1024
# 模型输入采样率 (CLAP 要求)
TARGET_SR = 48000
# 环形缓冲秒数 (默认 3 秒, 推理时取最新 2 秒即可覆盖 2s 轮询间隔)
BUFFER_SECONDS = 3.0
# 推理窗口秒数 (每次推理从缓冲取这段最新音频)
INFERENCE_SECONDS = 2.0

# 默认候选标签 (与 test.py 相同; 可通过 REST API 修改)
DEFAULT_LABELS: List[str] = [
    "dog barking",      # 狗叫
    "cat meowing",      # 猫叫
    "human speech",     # 人说话
    "people arguing",   # 吵架
    "people shouting",  # 大喊
    "background noise", # 背景噪音
    "music",            # 音乐
    "silence",          # 静音
]

# 标签 -> CLAP 文本提示词
# CLAP 的文本编码器对自然语言短语比单词敏感得多; 单词标签语义太窄,
# 容易被 silence / background noise 抢走分数 (实测 "music" 0.838 时
# 换成 "music playing, a song with instruments" 可达 0.996)。
# 仅影响送入模型的文本, 对外返回的 label 仍是上面的短标签。
PROMPT_MAP = {
    "dog barking": "a dog barking",
    "cat meowing": "a cat meowing",
    "human speech": "a person speaking",
    "people arguing": "people arguing loudly",
    "people shouting": "someone shouting loudly",
    "background noise": "ambient background noise",
    "music": "music playing, a song with musical instruments",
    "silence": "silence, quiet room",
}


class AudioClassifier:
    """零样本音频分类器 (惰性加载模型)"""

    def __init__(self,
                 model_dir: Path = MODEL_DIR,
                 buffer_seconds: float = BUFFER_SECONDS,
                 inference_seconds: float = INFERENCE_SECONDS,
                 device: int = 0):
        self.model_dir = Path(model_dir)
        self.buffer_seconds = float(buffer_seconds)
        self.inference_seconds = float(inference_seconds)
        self.device = int(device)

        # 缓冲: 单声道 float32, 样本数约 = 48000 * buffer_seconds
        buf_len = int(TARGET_SR * self.buffer_seconds)
        self._buf: deque = deque(maxlen=buf_len)

        # 候选标签 (可动态修改)
        self._labels: List[str] = list(DEFAULT_LABELS)

        # 锁: 缓冲写入 (TCP 线程) 与推理读取 (后台线程) 互斥
        self._buf_lock = threading.Lock()
        # 锁: 推理串行化 (避免重复进入)
        self._infer_lock = threading.Lock()
        # 锁: 标签读写
        self._labels_lock = threading.Lock()

        # pipeline (惰性加载)
        self._pipeline = None
        self._load_err: Optional[str] = None
        self._load_lock = threading.Lock()

    # -------------------- 模型加载 --------------------
    def _ensure_model(self) -> bool:
        """惰性加载 pipeline; 加载失败记录错误, 后续直接返回 False"""
        if self._pipeline is not None:
            return True
        if self._load_err is not None:
            return False
        with self._load_lock:
            if self._pipeline is not None:
                return True
            if self._load_err is not None:
                return False
            try:
                from transformers import pipeline  # 延迟 import, 加速启动
                if not self.model_dir.exists():
                    raise FileNotFoundError(f"模型目录不存在: {self.model_dir}")
                self._pipeline = pipeline(
                    task="zero-shot-audio-classification",
                    model=str(self.model_dir),
                    device=self.device,
                    local_files_only=True,
                )
                return True
            except Exception as e:
                self._load_err = f"模型加载失败: {e}"
                # 打印到 stderr 便于排查 (不中断主流程)
                print(f"[AudioClassifier] {self._load_err}", file=sys.stderr)
                return False

    @property
    def load_error(self) -> Optional[str]:
        return self._load_err

    @property
    def model_ready(self) -> bool:
        return self._pipeline is not None

    # -------------------- 缓冲写入 (TCP 线程调用) --------------------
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
        """当前缓冲实际可用秒数"""
        with self._buf_lock:
            return len(self._buf) / TARGET_SR

    def clear_buffer(self) -> None:
        """清空缓冲 (断线重连/停止推理时调用)"""
        with self._buf_lock:
            self._buf.clear()

    # -------------------- 标签管理 --------------------
    def set_labels(self, labels: List[str]) -> List[str]:
        """更新候选标签, 返回规范化后的列表

        - 去重
        - 去空串
        - 至少保留 2 个标签 (防止推理报错)
        """
        cleaned: List[str] = []
        seen = set()
        for lb in (labels or []):
            s = str(lb).strip()
            if not s or s in seen:
                continue
            seen.add(s)
            cleaned.append(s)
        if len(cleaned) < 2:
            # 不足 2 个, 回退默认
            cleaned = list(DEFAULT_LABELS)
        with self._labels_lock:
            self._labels = cleaned
        return list(self._labels)

    def get_labels(self) -> List[str]:
        with self._labels_lock:
            return list(self._labels)

    # -------------------- 推理 --------------------
    def _zero_shot(self, audio: np.ndarray, labels: List[str]) -> List[dict]:
        """对一段音频做零样本分类, 返回 [{label(短标签), score}] 降序

        送入模型的是 PROMPT_MAP 中的描述性提示词, 返回给调用方的是原始短标签,
        这样既提升 CLAP 判别力, 又不改变前端展示与标签配置。
        """
        prompts: List[str] = []
        back: dict = {}
        for lb in labels:
            pr = PROMPT_MAP.get(lb, lb)
            if pr in back:      # 多个标签映射到同一提示词时只送一次
                continue
            back[pr] = lb
            prompts.append(pr)
        raw = self._pipeline(audio, candidate_labels=prompts)
        return [
            {"label": back.get(str(item["label"]), str(item["label"])),
             "score": round(float(item["score"]), 4)}
            for item in raw
        ]

    def classify(self, max_results: Optional[int] = None) -> dict:
        """对最新一段音频执行零样本分类

        返回:
          {
            "ok": bool,
            "msg": str,               # 错误或说明
            "results": [{label, score}],  # 按 score 降序
            "duration": float,        # 推理音频秒数
            "infer_ms": float,        # 推理耗时 ms
            "ts": float,              # 推理时间戳 (unix seconds)
          }
        """
        ts = time.time()
        if not self._ensure_model():
            return {
                "ok": False,
                "msg": self._load_err or "模型未就绪",
                "results": [],
                "duration": 0.0,
                "infer_ms": 0.0,
                "ts": ts,
            }

        # 取最新 inference_seconds 秒音频
        need = int(TARGET_SR * self.inference_seconds)
        with self._buf_lock:
            have = len(self._buf)
            if have < need:
                # 缓冲不足, 用全部可用数据 (推理结果可信度会降低, 但保证可用)
                audio = np.array(list(self._buf), dtype=np.float32)
            else:
                # 从尾部切片: deque 不支持直接切片, 先 list 再取
                audio = np.array(list(self._buf)[-need:], dtype=np.float32)

        if audio.size < 1000:
            return {
                "ok": False,
                "msg": "缓冲音频太短, 等待更多数据",
                "results": [],
                "duration": audio.size / TARGET_SR,
                "infer_ms": 0.0,
                "ts": ts,
            }

        labels = self.get_labels()
        t0 = time.perf_counter()
        try:
            with self._infer_lock:
                results = self._zero_shot(audio, labels)
        except Exception as e:
            return {
                "ok": False,
                "msg": f"推理异常: {e}",
                "results": [],
                "duration": audio.size / TARGET_SR,
                "infer_ms": (time.perf_counter() - t0) * 1000,
                "ts": ts,
            }
        infer_ms = (time.perf_counter() - t0) * 1000

        # _zero_shot 已按 score 降序返回
        if max_results and max_results > 0:
            results = results[:int(max_results)]

        return {
            "ok": True,
            "msg": "",
            "results": results,
            "duration": round(audio.size / TARGET_SR, 3),
            "infer_ms": round(infer_ms, 1),
            "ts": ts,
        }

    # -------------------- 离线分类 (整段音频, 不走环形缓冲) --------------------
    def classify_audio(self, audio: np.ndarray,
                       labels: Optional[List[str]] = None,
                       max_results: Optional[int] = None) -> dict:
        """对一段 48kHz float32 单声道数组直接做零样本分类 (离线)

        用于上传录音文件分析, 不依赖 ingest_frame / 环形缓冲。
        """
        ts = time.time()
        if not self._ensure_model():
            return {
                "ok": False,
                "msg": self._load_err or "模型未就绪",
                "results": [],
                "duration": 0.0,
                "infer_ms": 0.0,
                "ts": ts,
            }
        if audio is None or audio.size < 1000:
            return {
                "ok": False,
                "msg": "音频太短, 无法分类",
                "results": [],
                "duration": (audio.size / TARGET_SR) if audio is not None else 0.0,
                "infer_ms": 0.0,
                "ts": ts,
            }
        use_labels = labels if labels else self.get_labels()
        t0 = time.perf_counter()
        try:
            with self._infer_lock:
                results = self._zero_shot(audio, use_labels)
        except Exception as e:
            return {
                "ok": False,
                "msg": f"推理异常: {e}",
                "results": [],
                "duration": round(audio.size / TARGET_SR, 3),
                "infer_ms": (time.perf_counter() - t0) * 1000,
                "ts": ts,
            }
        infer_ms = (time.perf_counter() - t0) * 1000
        if max_results and max_results > 0:
            results = results[:int(max_results)]
        return {
            "ok": True,
            "msg": "",
            "results": results,
            "duration": round(audio.size / TARGET_SR, 3),
            "infer_ms": round(infer_ms, 1),
            "ts": ts,
        }


# ------------------------------------------------------------
# 快速自测脚本:  python audio_classifier.py  <path_to_wav>
# ------------------------------------------------------------
if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1:
        import librosa as _lr
        cls = AudioClassifier()
        arr, _ = _lr.load(_sys.argv[1], sr=TARGET_SR)
        # 手动塞到缓冲里 (模拟 ingest_frame)
        chunk_size = FRAME_SAMPLES
        for i in range(0, len(arr), chunk_size):
            chunk = arr[i:i + chunk_size]
            if len(chunk) < chunk_size:
                pad = np.zeros(chunk_size - len(chunk), dtype=np.float32)
                chunk = np.concatenate([chunk, pad])
            fake_4ch = np.stack([chunk, chunk, chunk, chunk]).astype(np.float32)
            cls.ingest_frame(fake_4ch)
        print("缓冲秒数:", cls.buffer_duration_seconds())
        res = cls.classify()
        if res["ok"]:
            print(f"推理耗时 {res['infer_ms']:.0f}ms, 音频 {res['duration']}s")
            for r in res["results"]:
                print(f"  {r['label']:22s}  {r['score']:.4f}")
        else:
            print("失败:", res["msg"])
    else:
        print("用法: python audio_classifier.py <wav_path>")
