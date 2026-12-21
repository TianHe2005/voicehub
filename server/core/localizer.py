#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GCC-PHAT 声源定位纯算法模块 (无 IO 依赖)

由 i2s_es7210_tdm/tools/sound_localizer.py 重构而来, 保留已验证的定位逻辑:
  1. 滑动窗口累积样本 -> GCC-PHAT 互相关 -> TDOA
  2. 圆形 4 麦阵列 DOA: 两对对置麦 (MIC1-MIC3=x轴, MIC2-MIC4=y轴)
     cos(θ) ∝ TDOA_x, sin(θ) ∝ TDOA_y, θ = atan2(sin, cos)
  3. VAD 静音抑制 + 主峰/次峰置信度

阵列几何 (与固件 sound_localizer.c 一致):
  MIC1=0°, MIC2=90°, MIC3=180°, MIC4=270°, 半径 R=0.040m, 声速 c=343m/s
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

# ===================== 阵列几何 (与固件一致) =====================
FS = 48000
R = 0.044          # 阵列半径 m
C = 343.0          # 声速 m/s
MIC_ANGLES = [0, 90, 180, 270]
MAX_LAG = int(2 * R / C * FS) + 4     # 物理最大时延样本数, +4 余量
K = C / (FS * 2 * R)                   # lag -> cos/sin 换算系数

# 对置对 (用于 DOA): (idx_a, idx_b), 轴
PAIR_X = (0, 2)   # MIC1 - MIC3, x 轴对置
PAIR_Y = (1, 3)   # MIC2 - MIC4, y 轴对置

# ===================== VAD / 置信度 =====================
VAD_THRESHOLD_DB = 4.0   # 帧能量比噪底高 4dB 视为有声源
VAD_HANGOVER = 15        # 静音 hangover 帧 (21ms*15≈320ms)
CALIB_FRAMES = 20        # 开机前 N 帧估噪底
MIN_PROMINENCE = 1.3     # 主峰/次峰 < 此值视为不清晰, 降置信度


@dataclass
class DoaResult:
    """单次定位结果"""
    az_deg: float = 0.0          # 方位角 0~360
    confidence: float = 0.0      # 置信度 0~1
    snr_db: float = 0.0          # 信噪比 dB
    vad_active: bool = False     # 是否有声源 (含 hangover)
    tdoa_x: int = 0              # MIC1-MIC3 时延 (样本)
    tdoa_y: int = 0              # MIC2-MIC4 时延 (样本)
    cos_est: float = 0.0
    sin_est: float = 0.0
    levels_db: list = field(default_factory=list)  # 4 路麦克风电平 dBFS
    frames: int = 0              # 累计帧数
    window_ready: bool = False   # 滑动窗口是否已填满
    # VAD 详细数据 (供前端能量曲线可视化)
    vad_energy_db: float = -90.0   # 当前帧能量 dBFS
    vad_noise_db: float = -90.0     # 估计噪底 dBFS
    vad_hangover: int = 0           # 剩余 hangover 帧数
    vad_threshold_db: float = VAD_THRESHOLD_DB  # 当前 VAD 阈值
    # 人声 VAD (Silero, 替代能量阈值作为定位门控)
    voice_prob: float = 0.0        # 人声概率 [0,1]
    is_speech: bool = False        # 是否为人声 (人声 VAD 判定)
    energy_vad: bool = False       # 能量预筛结果 (供调试/退化)
    voice_vad_ready: bool = False  # 人声 VAD 模型是否就绪


def gcc_phat(x1: np.ndarray, x2: np.ndarray, max_lag: int,
             window: np.ndarray) -> tuple[int, float]:
    """GCC-PHAT 互相关, 返回 (lag, prominence)

    lag>0 = x1 比 x2 晚到 lag 个样本 (与固件 GCC-PHAT 同符号约定)
    prominence = 主峰幅度 / 次峰幅度 (越大峰值越尖锐, 置信度越高)
    """
    x1w = x1 * window
    x2w = x2 * window
    nfft = 1
    while nfft < 2 * len(x1w):
        nfft *= 2
    X1 = np.fft.rfft(x1w, n=nfft)
    X2 = np.fft.rfft(x2w, n=nfft)
    G = X1 * np.conj(X2)
    G_phat = G / (np.abs(G) + 1e-12)          # PHAT 加权: 只保留相位
    cc = np.fft.irfft(G_phat, n=nfft)
    # cc[k] = sum_n x1[n]·x2[n-k], 峰在 k=d>0 表示 x1=x2 延迟 d (x1 晚到)
    half = max_lag + 1
    mags = np.abs(np.concatenate((cc[:half],
                                  cc[-max_lag:] if max_lag > 0 else [])))
    lags = np.concatenate((np.arange(half),
                           np.arange(-max_lag, 0) if max_lag > 0 else []))
    p = int(np.argmax(mags))
    lag = int(lags[p])
    peak = mags[p]
    # 次峰: 排除主峰邻域 ±1
    mask = np.ones_like(mags, dtype=bool)
    lo, hi = max(0, p - 1), min(len(mags), p + 2)
    mask[lo:hi] = False
    second = float(mags[mask].max()) if mask.any() else 0.0
    prominence = peak / (second + 1e-12)
    return lag, float(prominence)


def compute_doa(tdoa_x: int, tdoa_y: int, invert: bool = False,
                k: float = K) -> tuple[float, float, float]:
    """由两对对置麦 TDOA 估计方位角 (度, 0~360)

    物理推导 (声源方位角 φ, lag>0 = c1 比 c2 晚到):
      pair(MIC1,MIC3): cosφ = -K·lag_x
      pair(MIC2,MIC4): sinφ = -K·lag_y
    默认 sign=-1 (物理正确); invert=True 翻为 +1 用于现场校准 (整体偏 180°)
    """
    sign = 1.0 if invert else -1.0
    cos_est = float(np.clip(sign * k * tdoa_x, -1.0, 1.0))
    sin_est = float(np.clip(sign * k * tdoa_y, -1.0, 1.0))
    az = float(np.degrees(np.arctan2(sin_est, cos_est)) % 360.0)
    return az, cos_est, sin_est


class SoundLocalizer:
    """4 麦阵列声源定位器

    用法:
        loc = SoundLocalizer(win_frames=4)
        result = loc.ingest_frame(pcm_int16_4ch_1024)  # shape (4, 1024)
    """

    def __init__(self, win_frames: int = 4, vad_db: float = VAD_THRESHOLD_DB,
                 invert: bool = False, use_voice_vad: bool = True,
                 voice_threshold: float = 0.5, voice_device: str = "auto",
                 fs: int = FS):
        self.win_n = max(2, win_frames)
        self.win_samples = self.win_n * 1024
        # 采样率相关: 首帧帧头带来实际采样率时会调用 set_fs() 重算
        self.fs = int(fs) if fs and fs > 0 else FS
        self.max_lag = int(2 * R / C * self.fs) + 4
        self.k = C / (self.fs * 2 * R)
        self.vad_db = vad_db
        self.invert = invert
        self.use_voice_vad = use_voice_vad
        # 运行时开关: 关闭后人声 VAD 不参与门控, 退化为能量 VAD (响声即定位)
        self.voice_vad_enabled = use_voice_vad

        # 每通道滑动窗口: numpy 环形缓冲 (替代 deque+tolist, 避免每帧 Python 层转换)
        self.ring = np.zeros((4, self.win_samples), dtype=np.float32)
        self._write_idx = 0                    # 写入位置指针
        self._ring_filled = 0                  # 已写入样本数 (用于 window_ready 判断)
        self.window = np.hanning(self.win_samples)
        self.hann_ok = False

        # VAD 状态
        self.noise_db = -90.0
        self.calib = CALIB_FRAMES
        self.hangover = 0
        self.last_az = 0.0

        # 人声 VAD (Silero), 后台 worker 异步推理; 加载失败退化为能量 VAD
        # start() 只启动线程, 模型在 worker 内惰性加载, 不阻塞连接
        self.voice_vad = None
        if use_voice_vad:
            try:
                from voice_vad import VoiceVAD
                self.voice_vad = VoiceVAD(
                    threshold=voice_threshold, device=voice_device,
                    mic_sr=self.fs)
                self.voice_vad.start()
            except Exception as e:
                print(f"[SoundLocalizer] 人声 VAD 初始化失败, "
                      f"退化为能量 VAD: {e}", file=sys.stderr)
                self.voice_vad = None

        self.frames = 0

    def stop(self) -> None:
        """停止后台 VAD worker (断开连接时调用, 防止线程泄漏)"""
        if self.voice_vad is not None:
            try:
                self.voice_vad.stop()
            except Exception:
                pass

    def reset(self) -> None:
        """重置内部状态 (断线重连后调用)"""
        self.ring.fill(0.0)
        self._write_idx = 0
        self._ring_filled = 0
        self.noise_db = -90.0
        self.calib = CALIB_FRAMES
        self.hangover = 0
        self.last_az = 0.0
        self.frames = 0
        self.hann_ok = False
        if self.voice_vad is not None:
            self.voice_vad.reset_states()

    def set_fs(self, fs: int) -> None:
        """更新采样率 (首帧帧头带来实际采样率时调用), 重算时延换算系数

        固件可能按桥接芯片带宽配置不同采样率 (CH340 用 16kHz, CH343 用 48kHz),
        若不跟随, GCC-PHAT 的 lag->cos/sin 系数会按错误采样率换算, 角度偏差约 3 倍。
        """
        fs = int(fs)
        if fs <= 0 or fs == self.fs:
            return
        self.fs = fs
        self.max_lag = int(2 * R / C * fs) + 4
        self.k = C / (fs * 2 * R)
        if self.voice_vad is not None:
            try:
                self.voice_vad.set_input_sr(fs)
            except Exception:
                pass

    def set_vad_db(self, db: float) -> None:
        """实时调整 VAD 阈值 (前端滑块调用)"""
        self.vad_db = float(db)

    def set_voice_threshold(self, threshold: float) -> None:
        """实时调整人声 VAD 概率阈值"""
        if self.voice_vad is not None:
            self.voice_vad.set_threshold(threshold)

    def set_voice_vad_enabled(self, enabled: bool) -> None:
        """运行时开关人声 VAD

        关闭后: 不再提交帧给 Silero worker, is_speech/voice_prob 不再更新,
        定位门控退化为能量 VAD (响声即定位)。VoiceVAD worker 线程保留不杀,
        便于随时重新开启。
        """
        self.voice_vad_enabled = bool(enabled)

    def ingest_frame(self, per_channel: np.ndarray) -> DoaResult:
        """处理一帧 PCM (4, 1024) float32, 返回定位结果

        per_channel: shape (4, 1024), 已解交错的 float32 单通道样本
        """
        # 累积到 numpy 环形缓冲 (一次写入 4 通道, 处理 wrap)
        n = per_channel.shape[1]
        w = self.win_samples
        idx = self._write_idx
        end = idx + n
        if end <= w:
            self.ring[:, idx:end] = per_channel
        else:
            first = w - idx
            self.ring[:, idx:w] = per_channel[:, :first]
            self.ring[:, :n - first] = per_channel[:, first:]
        self._write_idx = end % w
        self._ring_filled = min(self._ring_filled + n, w)
        self.frames += 1

        # 各通道电平 dBFS
        levels_db = [float(10 * np.log10(np.mean(per_channel[c] ** 2) + 1e-12))
                     for c in range(4)]
        # 帧整体能量 dBFS (VAD 曲线显示用, 窗口未满时用单帧能量)
        frame_energy_db = float(10 * np.log10(np.mean(per_channel ** 2) + 1e-12))

        # ---- 人声 VAD: 异步提交 (仅入队, 微秒级), 读 worker 最新结果 ----
        # 重采样/推理都在 VoiceVAD 后台线程, 绝不阻塞 TCP 接收 -> 不丢帧不卡
        # 运行时开关关闭时不提交帧, voice_vad_ready=False -> 定位退化为能量 VAD
        voice_prob = 0.0
        is_speech = False
        voice_vad_ready = False
        if self.voice_vad is not None and self.voice_vad_enabled:
            self.voice_vad.submit_frame(per_channel)
            voice_vad_ready = self.voice_vad.model_ready
            voice_prob = self.voice_vad.voice_prob
            is_speech = self.voice_vad.is_speech

        window_ready = self._ring_filled >= w
        if not window_ready:
            return DoaResult(
                az_deg=self.last_az, levels_db=levels_db,
                frames=self.frames, window_ready=False,
                vad_energy_db=frame_energy_db,
                vad_noise_db=self.noise_db,
                vad_hangover=self.hangover,
                vad_threshold_db=self.vad_db,
                voice_prob=voice_prob, is_speech=is_speech,
                energy_vad=False, voice_vad_ready=voice_vad_ready,
            )

        if not self.hann_ok:
            self.window = np.hanning(w)
            self.hann_ok = True

        # 从环形缓冲解绕出按时间顺序排列的 (4, win_samples)
        idx = self._write_idx
        if idx == 0:
            x = self.ring
        else:
            # [idx:] 是最旧的部分, [:idx] 是最新的部分
            x = np.concatenate([self.ring[:, idx:], self.ring[:, :idx]], axis=1)

        # ---- 能量 VAD (预筛 + 噪底估计, 不再作为定位最终门控) ----
        e = float(np.mean(x * x))
        frame_db = 10 * np.log10(e + 1e-12)
        # 窗口就绪后, VAD 曲线用窗口能量 (与判定一致)
        frame_energy_db = frame_db
        if self.calib > 0:
            self.calib -= 1
            self.noise_db = (self.noise_db if self.noise_db < -50
                             else 0.9 * self.noise_db + 0.1 * frame_db)
            snr = 0.0
            energy_vad_flag = False
        else:
            snr = frame_db - self.noise_db
            energy_vad_flag = (snr > self.vad_db)
            if not energy_vad_flag and self.noise_db < frame_db:
                self.noise_db = 0.9 * self.noise_db + 0.1 * frame_db

        # ---- 定位门控: 人声 VAD 优先, 不可用时退化为能量 VAD ----
        # 人声 VAD 就绪 -> 仅人声定位 (拍手/键盘/音乐不触发);
        # 人声 VAD 未就绪 -> 退回能量门控, 保证系统可用。
        if voice_vad_ready:
            vad = 1 if is_speech else 0
        else:
            vad = 1 if energy_vad_flag else 0

        if vad:
            self.hangover = VAD_HANGOVER
        elif self.hangover > 0:
            self.hangover -= 1
        vad_active = (self.hangover > 0)

        # ---- GCC-PHAT + DOA ----
        if vad_active:
            lag_x, prom_x = gcc_phat(x[PAIR_X[0]], x[PAIR_X[1]], self.max_lag, self.window)
            lag_y, prom_y = gcc_phat(x[PAIR_Y[0]], x[PAIR_Y[1]], self.max_lag, self.window)
            az, cos_est, sin_est = compute_doa(lag_x, lag_y, self.invert, self.k)
            self.last_az = az
            prom = min(prom_x, prom_y)
            conf = min(1.0, (prom - 1.0) / 2.0) if prom > MIN_PROMINENCE else 0.0
        else:
            lag_x = lag_y = 0
            az, conf = self.last_az, 0.0
            cos_est = sin_est = 0.0

        return DoaResult(
            az_deg=az, confidence=conf, snr_db=snr,
            vad_active=vad_active, tdoa_x=lag_x, tdoa_y=lag_y,
            cos_est=cos_est, sin_est=sin_est, levels_db=levels_db,
            frames=self.frames, window_ready=True,
            vad_energy_db=frame_energy_db,
            vad_noise_db=self.noise_db,
            vad_hangover=self.hangover,
            vad_threshold_db=self.vad_db,
            voice_prob=voice_prob, is_speech=is_speech,
            energy_vad=energy_vad_flag, voice_vad_ready=voice_vad_ready,
        )
