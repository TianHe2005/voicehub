#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
媒体格式工具: 音频/视频扩展名识别 + ffmpeg 音轨提取

用途:
  - 判断上传文件是纯音频还是视频容器 (mp4/mov/mkv...)
  - 用 ffmpeg 把任意音视频解码为 PCM wav, 供 ASR / 离线分析管线使用

依赖: ffmpeg (需在 PATH 中), soundfile 可读格式见 SOUNDFILE_EXTS。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

# soundfile / libsndfile 能直接读取的格式 (无需 ffmpeg)
SOUNDFILE_EXTS = {
    ".wav", ".flac", ".ogg", ".oga",
    ".aiff", ".aif", ".au", ".caf",
}

# 其它纯音频格式 (soundfile 读不了, 需要 ffmpeg 解码)
EXTRA_AUDIO_EXTS = {
    ".mp3", ".m4a", ".aac", ".opus", ".wma", ".amr", ".ape",
    ".alac", ".wv", ".mp2", ".ac3", ".dts", ".ra", ".mp1",
}

# 视频容器 (必须用 ffmpeg 提取音轨)
VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv", ".ts", ".m4v",
    ".3gp", ".3g2", ".wmv", ".mpeg", ".mpg", ".rmvb", ".rm", ".vob",
    ".mts", ".m2ts", ".asf", ".f4v", ".ogv", ".dv", ".y4m",
}

AUDIO_EXTS = SOUNDFILE_EXTS | EXTRA_AUDIO_EXTS
ALL_MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS


def is_video_ext(ext: str) -> bool:
    """是否为视频容器扩展名"""
    return (ext or "").lower() in VIDEO_EXTS


def is_audio_ext(ext: str) -> bool:
    """是否为音频扩展名"""
    return (ext or "").lower() in AUDIO_EXTS


def is_media_ext(ext: str) -> bool:
    """是否为支持的音频/视频扩展名"""
    return (ext or "").lower() in ALL_MEDIA_EXTS


def has_ffmpeg() -> bool:
    """ffmpeg 是否可用"""
    return shutil.which("ffmpeg") is not None


def ffmpeg_to_wav(src: str, dst: str | None = None,
                  sample_rate: int = 16000, channels: int = 1) -> str:
    """用 ffmpeg 把任意音频/视频解码为 PCM wav (默认 16kHz 单声道)

    参数:
      src: 源文件路径 (音频或视频)
      dst: 输出路径; None 时创建临时文件, 由调用方负责删除
    返回:
      输出 wav 路径
    异常:
      RuntimeError - ffmpeg 不存在 / 解码失败 / 输出为空 (无音轨)
    """
    if dst is None:
        fd, dst = tempfile.mkstemp(suffix=".wav", prefix="ffmpeg_")
        os.close(fd)
    if not has_ffmpeg():
        raise RuntimeError("未找到 ffmpeg, 无法处理该格式 (请安装 ffmpeg 并加入 PATH)")
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(src),
        "-vn",                       # 丢弃视频流, 只取音轨
        "-ac", str(channels),
        "-ar", str(sample_rate),
        "-c:a", "pcm_s16le",
        str(dst),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ffmpeg 处理超时: {os.path.basename(src)}")
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg 提取音轨失败: {(proc.stderr or '').strip()[:300]}")
    if not os.path.exists(dst) or os.path.getsize(dst) == 0:
        raise RuntimeError("ffmpeg 输出为空 (文件可能没有音轨)")
    return dst


def extract_audio_to_wav(src: str, sample_rate: int = 16000,
                         channels: int = 1) -> tuple[str, bool]:
    """按扩展名选择读取路径, 返回 (音频路径, 是否需要清理)

    - 视频容器 / soundfile 读不了的格式 → ffmpeg 解码出临时 wav
      (返回 converted=True, 调用方用完需删除临时文件)
    - wav/flac/ogg 等 soundfile 可读格式 → 原样返回 (converted=False)
    """
    ext = os.path.splitext(src)[1].lower()
    if is_video_ext(ext) or ext not in SOUNDFILE_EXTS:
        wav = ffmpeg_to_wav(src, sample_rate=sample_rate, channels=channels)
        return wav, True
    return src, False
