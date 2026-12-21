#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
6+1 圆阵 (7MIC) GCC-PHAT 声源定位纯算法模块 (无 IO 依赖)

参考 localizer.py 的 4 麦实现风格:
  1. 滑动窗口累积样本 -> GCC-PHAT 互相关 -> TDOA
  2. 圆形 6 麦阵列 DOA: 三对对置麦 (0-180, 60-240, 120-300)
     各对给出轴向投影, 最小二乘解平面方向向量, atan2 得方位角
  3. ch6 圆心参考麦用于 VAD / 能量参考; ch7 恒 0 忽略
  4. 能量 VAD (噪底自适应 + hangover) + 主峰/次峰置信度

阵列几何 (与固件约定一致):
  ch0=0°, ch1=60°, ch2=120°, ch3=180°, ch4=240°, ch5=300°,
  半径 R=0.045m, ch6=圆心参考麦, 声速 c=343m/s, 采样率 48000Hz
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

# ===================== 阵列几何 (与固件一致) =====================
FS7 = 48000
R7 = 0.042           # 阵列半径 m (正六边形: 相邻麦直线间距 = 半径 = 42mm)
C7 = 343.0           # 声速 m/s
MIC_ANGLES7 = [0, 60, 120, 180, 240, 300]
MAX_LAG7 = int(2 * R7 / C7 * FS7) + 4   # 物理最大时延样本数, +4 余量
K7 = C7 / (FS7 * 2 * R7)                 # lag -> 轴向投影 换算系数
CENTER_CH = 6        # 圆心参考麦通道
NUM_RING = 6         # 圆周麦数

# 对置对 (用于 DOA): (idx_a, idx_b), 对应轴向角 = 前者方位角
PAIRS7 = [(0, 3), (1, 4), (2, 5)]        # 0-180, 60-240, 120-300
AXIS_ANGLES7 = [0.0, 60.0, 120.0]        # 三对轴的方向角 (度)
# 最小二乘设计矩阵 A: 每行是轴单位向量 (cosθ, sinθ), 预计算
_A7 = np.array([[math.cos(math.radians(a)), math.sin(math.radians(a))]
                for a in AXIS_ANGLES7], dtype=np.float64)

# ===================== VAD / 置信度 =====================
VAD_THRESHOLD_DB7 = 2.0   # 帧能量比噪底高 2dB 视为有声源 (远距离鸟叫 SNR 低, 门限放宽)
VAD_HANGOVER7 = 15        # 静音 hangover 帧 (21ms*15≈320ms)
CALIB_FRAMES7 = 20        # 开机前 N 帧估噪底
MIN_PROMINENCE7 = 1.05    # 主峰/次峰 < 此值视为不清晰, 降置信度
                          # (远距离鸟叫 GCC 峰值天然偏钝, 门限从 1.15 降到 1.05)

# ===================== 频带掩码 (鸟叫 2-8kHz) =====================
BANDPASS_LOW_HZ = 2000
BANDPASS_HIGH_HZ = 8000


@dataclass
class DoaResult7:
    """单次 7 麦定位结果"""
    az_deg: float = 0.0          # 方位角 0~360
    confidence: float = 0.0      # 置信度 0~1
    snr_db: float = 0.0          # 信噪比 dB (圆心麦能量 vs 噪底)
    vad_active: bool = False     # 是否有声源 (含 hangover)
    is_speech: bool = False      # 是否语音段 (能量 VAD 判定, 与 vad_active 同步)
    tdoas: list = field(default_factory=list)  # 三对对置轴时延 (样本)
    cos_est: float = 0.0
    sin_est: float = 0.0
    residual: float = 0.0        # 最小二乘残差 (越小三轴越一致)
    center_db: float = -90.0     # 圆心参考麦电平 dBFS
    levels_db: list = field(default_factory=list)  # 7 路电平 dBFS (ch0~ch6)
    frames: int = 0              # 累计帧数
    window_ready: bool = False   # 滑动窗口是否已填满


def gcc_phat(x1: np.ndarray, x2: np.ndarray, max_lag: int,
             window: np.ndarray) -> tuple[float, float]:
    """GCC-PHAT 互相关, 返回 (lag, prominence) (lag 为亚样本浮点)

    lag>0 = x1 比 x2 晚到 lag 个样本
    prominence = 主峰幅度 / 次峰幅度

    亚样本抛物线插值: 42mm 小阵列 @48kHz 最大 lag 仅 ~11.8 样本,
    整样本量化误差约 7.6°, 必须插值到亚样本精度。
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
    half = max_lag + 1
    mags = np.abs(np.concatenate((cc[:half],
                                  cc[-max_lag:] if max_lag > 0 else [])))
    lags = np.concatenate((np.arange(half),
                           np.arange(-max_lag, 0) if max_lag > 0 else []))
    p = int(np.argmax(mags))
    lag = float(lags[p])
    peak = mags[p]
    # ---- 抛物线亚样本插值: 峰点左右三点拟合 y = a(x-d)^2 + c ----
    # 跳过环绕边界 (p == half-1 处左右邻居 lag 不连续: +max_lag 与 -max_lag 相邻)
    if 0 < p < len(mags) - 1 and p != half - 1:
        y0, y1, y2 = float(mags[p - 1]), float(peak), float(mags[p + 1])
        denom = y0 - 2.0 * y1 + y2
        if abs(denom) > 1e-12:
            lag += float(np.clip(0.5 * (y0 - y2) / denom, -1.0, 1.0))
    mask = np.ones_like(mags, dtype=bool)
    lo, hi = max(0, p - 1), min(len(mags), p + 2)
    mask[lo:hi] = False
    second = float(mags[mask].max()) if mask.any() else 0.0
    prominence = peak / (second + 1e-12)
    return lag, float(prominence)


def gcc_phat_int(x1: np.ndarray, x2: np.ndarray, max_lag: int,
                 window: np.ndarray, bandpass_mask: np.ndarray | None = None
                 ) -> tuple[int, float]:
    """GCC-PHAT 互相关, 返回 (lag_int, prominence) —— 整样本版本

    lag>0 = x1 比 x2 晚到 lag 个样本。
    prominence = 主峰幅度 / 次峰幅度 (越大峰值越尖锐)。

    bandpass_mask: (nfft//2+1,) bool 数组, True = 保留该频率 bin。
      传 None = 全频段 (默认); 传掩码 = 抑制低频风噪/高频混叠,
      远距离鸟叫场景只保留 2-8kHz 可显著提升 prominence。
    """
    x1w = x1 * window
    x2w = x2 * window
    nfft = 1
    while nfft < 2 * len(x1w):
        nfft *= 2
    X1 = np.fft.rfft(x1w, n=nfft)
    X2 = np.fft.rfft(x2w, n=nfft)
    G = X1 * np.conj(X2)
    if bandpass_mask is not None:
        G = G * bandpass_mask
    G_phat = G / (np.abs(G) + 1e-12)
    cc = np.fft.irfft(G_phat, n=nfft)
    half = max_lag + 1
    mags = np.abs(np.concatenate((cc[:half],
                                  cc[-max_lag:] if max_lag > 0 else [])))
    lags = np.concatenate((np.arange(half),
                           np.arange(-max_lag, 0) if max_lag > 0 else []))
    p = int(np.argmax(mags))
    lag = int(lags[p])
    peak = mags[p]
    mask = np.ones_like(mags, dtype=bool)
    lo, hi = max(0, p - 1), min(len(mags), p + 2)
    mask[lo:hi] = False
    second = float(mags[mask].max()) if mask.any() else 0.0
    prominence = peak / (second + 1e-12)
    return lag, float(prominence)


def compute_doa7(lags: list[float], invert: bool = False
                 ) -> tuple[float, float, float, float]:
    """由三对对置麦 TDOA 最小二乘估计方位角 (度, 0~360)

    物理推导 (声源方位角 φ, lag>0 = 前者比后者晚到):
      对置轴 i (方向 a_i): a_i·u = -K7·lag_i  (u=声源单位向量)
    三条方程最小二乘解 u, az = atan2(u_y, u_x)
    invert=True 整体翻 180° (现场校准用)

    返回 (az, cos_est, sin_est, residual)
    """
    sign = 1.0 if invert else -1.0
    v = np.array([sign * K7 * lag for lag in lags], dtype=np.float64)
    u, res, _, _ = np.linalg.lstsq(_A7, v, rcond=None)
    # 残差范数: 三轴 TDOA 不一致程度 (0 = 完美平面波)
    if res.size:
        residual = float(math.sqrt(max(res[0], 0.0)))
    else:
        r = _A7 @ u - v
        residual = float(math.sqrt(float(r @ r)))
    cos_est = float(np.clip(u[0], -1.0, 1.0))
    sin_est = float(np.clip(u[1], -1.0, 1.0))
    az = float(math.degrees(math.atan2(sin_est, cos_est)) % 360.0)
    return az, cos_est, sin_est, residual


def compute_doa7_plain(lags: list[float], invert: bool = False
                       ) -> tuple[float, float, float]:
    """三对对置麦 TDOA → 方位角, 不返回残差 (对齐 4麦 compute_doa 风格)

    轴对称 A^T A = (3/2)·I → 逆 = (2/3)·I, 不用 lstsq 直接:
      u_x = (2/3) * Σ(cosθ_i * v_i)
      u_y = (2/3) * Σ(sinθ_i * v_i)
    其中 v_i = sign * K7 * lag_i
    """
    sign = 1.0 if invert else -1.0
    sx = 0.0
    sy = 0.0
    for i, (a, b) in enumerate(PAIRS7):
        ang_rad = math.radians(AXIS_ANGLES7[i])
        v_i = sign * K7 * lags[i]
        sx += math.cos(ang_rad) * v_i
        sy += math.sin(ang_rad) * v_i
    sx *= 2.0 / 3.0
    sy *= 2.0 / 3.0
    az = float(math.degrees(math.atan2(sy, sx)) % 360.0)
    return az, sx, sy


def _estimate_b_offset(a_sig: np.ndarray, b_sig: np.ndarray,
                       max_lag: int = 2048) -> int:
    """大窗互相关测 B 片相对 A 片的样本偏移 (>0 = B 晚到 lag 样本)

    两片 ES7210 共享 BCK/WS, 采样时刻锁定; 但 I2S0/I2S1 两个 DMA 通道
    启动不同时 -> B 片数据流恒定落后 ~170 样本, RX underrun 时跳变。
    声学 TDOA 最大仅 ±11.8 样本, 远小于 DMA 偏移, 故互相关主峰即 DMA 偏移。
    """
    a = a_sig.astype(np.float64) - float(np.mean(a_sig))
    b = b_sig.astype(np.float64) - float(np.mean(b_sig))
    n = min(len(a), len(b))
    nfft = 1
    while nfft < 2 * n:
        nfft *= 2
    A = np.fft.rfft(a[:n], nfft)
    B = np.fft.rfft(b[:n], nfft)
    cc = np.fft.irfft(B * np.conj(A), nfft)   # 峰在 +lag = b 比 a 晚 lag
    half = min(max_lag, n // 2)
    mags = np.abs(np.concatenate((cc[:half], cc[-half:])))
    lags = np.concatenate((np.arange(half), np.arange(-half, 0)))
    return int(lags[int(np.argmax(mags))])


class SoundLocalizer7:
    """6+1 圆阵声源定位器

    用法:
        loc = SoundLocalizer7(win_frames=2)
        result = loc.ingest_frame(pcm_8ch_1024)  # shape (8, 1024) float32
    """

    def __init__(self, win_frames: int = 6, vad_db: float = VAD_THRESHOLD_DB7,
                 invert: bool = False):
        self.win_n = max(4, win_frames)   # 至少 4 帧 (85ms), 默认 6 帧 (128ms)
        self.win_samples = self.win_n * 1024
        self.vad_db = vad_db
        self.invert = invert
        # 鸟叫频带掩码: 在 GCC-PHAT 中只保留 2-8kHz, 抑制低频风噪/HVAC
        # nfft 后续在 ingest_frame 里根据实际 window 长度重建
        self._bp_mask: np.ndarray | None = None

        # 圆周 6 麦滑动窗口 (ch7 恒 0 不入窗)
        self.ring = np.zeros((NUM_RING, self.win_samples), dtype=np.float32)
        self._write_idx = 0
        self._ring_filled = 0
        self.window = np.hanning(self.win_samples)
        self.hann_ok = False

        # VAD 状态 (基于圆心参考麦 ch6)
        self.noise_db = -90.0
        self.calib = CALIB_FRAMES7
        self.hangover = 0
        self.last_az = 0.0

        # DOA 每帧都算 (用户机器 CPU 富余, 要实时; 保留字段便于日后降频)
        self.doa_every = 1
        self._doa_phase = 0
        self.last_lags = [0.0, 0.0, 0.0]
        self.last_conf = 0.0
        self.last_cos = 0.0
        self.last_sin = 0.0
        self.last_residual = 0.0

        # ---- 跨片 DMA 对齐 (B 片 ch4/5/6 比 A 片晚 ~170 样本, 慢漂) ----
        self.b_offset = 0             # 测得的 B 片落后样本数
        self.aligned = False          # 是否已完成初始对齐
        self._align_buf = []          # 校准期攒 (ch0, ch6) 数据
        self._b_prev = None           # 上一帧 B 片原始 (3,1024), 用于移位拼接
        self._retrack = 0             # 距下次漂移重测的帧数
        self._offset_logged = False   # 只在首次校准时打印一次 b_offset

        # ---- cos/sin EMA 角度平滑 (解决抖动) ----
        # 直接 EMA 角度会在 0°/360° 处绕回断裂, 故平滑 cos/sin 分量
        self._cos_smooth = 0.0
        self._sin_smooth = 0.0
        self._ema_alpha = 0.35        # 新值权重: 0.35→响应快, 0.65→更稳
        self._ema_init = False        # 首帧定位时初始化

        self.frames = 0

    def stop(self) -> None:
        """与 SoundLocalizer 接口对齐 (无后台线程, 空实现)"""

    def reset(self) -> None:
        """重置内部状态 (断线重连后调用)"""
        self.ring.fill(0.0)
        self._write_idx = 0
        self._ring_filled = 0
        self.noise_db = -90.0
        self.calib = CALIB_FRAMES7
        self.hangover = 0
        self.last_az = 0.0
        self._doa_phase = 0
        self.last_lags = [0.0, 0.0, 0.0]
        self.last_conf = 0.0
        self.last_cos = 0.0
        self.last_sin = 0.0
        self.last_residual = 0.0
        self.b_offset = 0
        self.aligned = False
        self._align_buf = []
        self._b_prev = None
        self._retrack = 0
        self._offset_logged = False
        self._cos_smooth = 0.0
        self._sin_smooth = 0.0
        self._ema_init = False
        self.frames = 0
        self.hann_ok = False

    def set_vad_db(self, db: float) -> None:
        """实时调整 VAD 阈值 (前端滑块调用)"""
        self.vad_db = float(db)

    # B 片有效通道 (ch4=240°, ch5=300°, ch6=圆心), 参考对 ch2(A,120°)/ch5(B,300°)
    _B_CHS = (4, 5, 6)
    # DMA 对齐参考对: A 片边缘麦 (0°) + B 片圆心麦 (ch6)
    # 圆心到任何边缘麦距离恒为 R=42mm, 声学延迟仅 ±6 样本,
    # 远小于 DMA 启动时差 ~170 样本 → 互相关主峰清晰无歧义
    _ALIGN_REF_A = 0   # A 片 0° 麦
    _ALIGN_REF_B = 6   # B 片圆心麦
    _ALIGN_CAL_FRAMES = 64       # 初始校准攒帧数 (~1.4s)
    _ALIGN_RETRACK_FRAMES = 1024  # 每 ~22s 重测一次漂移 (降低到 22s, 更稳)

    def _align_ab(self, per_channel: np.ndarray) -> np.ndarray | None:
        """把 B 片通道前移 b_offset 样本与 A 片做样本级对齐

        返回对齐后的 (8,1024); 校准期返回 None (数据被攒下不外发)。
        """
        if per_channel.shape[0] < 8:
            return per_channel

        if not self.aligned:
            self._align_buf.append(per_channel.copy())
            self.frames += 1
            if len(self._align_buf) < self._ALIGN_CAL_FRAMES:
                return None
            # 初始校准: ch2(A) vs ch5(B) 大窗互相关
            # _estimate_b_offset 返回 "B 比 A 晚多少"; 实测 B 早 ~170 (返回负值),
            # 移位需要 "B 回退量" = 其相反数, 恒为正才执行回退拼接
            a = np.concatenate([f[self._ALIGN_REF_A] for f in self._align_buf])
            b = np.concatenate([f[self._ALIGN_REF_B] for f in self._align_buf])
            self.b_offset = max(0, -_estimate_b_offset(a, b))
            self.aligned = True
            if not self._offset_logged:
                print(f"[SoundLocalizer7] DMA 对齐完成: b_offset={self.b_offset} 样本 "
                      f"(参考对 A=ch0(0°), B=ch6(圆心))", flush=True)
                self._offset_logged = True
            # 校准期最后一帧作为"上一帧"历史, 本帧才开始输出
            self._b_prev = self._align_buf[-1][list(self._B_CHS)].copy()
            self._align_buf = []
            self._retrack = self._ALIGN_RETRACK_FRAMES
            return None

        # ---- 正常路径: B 片前移 b_offset 样本 ----
        cur_b = per_channel[list(self._B_CHS)]
        off = self.b_offset
        if off > 0 and self._b_prev is not None:
            cat = np.concatenate([self._b_prev, cur_b], axis=1)  # (3, 2048)
            nb = cat.shape[1]
            aligned_b = cat[:, nb - 1024 - off: nb - off]
        else:
            aligned_b = cur_b
        self._b_prev = cur_b.copy()

        out = per_channel.copy()
        for i, c in enumerate(self._B_CHS):
            out[c] = aligned_b[i]

        # ---- 慢漂追踪: 周期性重测, 跳变 >1 样本则更新 ----
        self._retrack -= 1
        if self._retrack <= 0:
            self._retrack = self._ALIGN_RETRACK_FRAMES
            # 用已对齐后的 ch2/ch5 测残余偏移 (小窗): res<0 = B 仍偏早 |res|
            # 回退量应增加 |res| -> b_offset -= res
            res = _estimate_b_offset(out[self._ALIGN_REF_A],
                                     out[self._ALIGN_REF_B], max_lag=64)
            if abs(res) > 1:
                self.b_offset = max(0, self.b_offset - int(res))
        return out

    def ingest_frame(self, per_channel: np.ndarray) -> DoaResult7:
        """处理一帧 PCM (8, 1024) float32, 返回定位结果

        per_channel: 已解交错的 float32; ch0~5 圆周麦, ch6 圆心参考, ch7 忽略

        算法骨架完全对齐 localizer.py (4麦, 工作正确),
        只改了阵列几何 (R, PAIRS, K) 和通道数 (6环麦 vs 4环麦)。

        保留 DMA 对齐 (B 片相对 A 片固定偏移 ~170 样本):
          对置对 (0,3) 全在 A 片, 没 DMA 延迟 → 天然准
          对置对 (1,4)(2,5) 跨 A/B 片, 必须对齐 → 否则 DOA 指向对面 180°
        """
        per_channel = self._align_ab(per_channel)
        if per_channel is None:
            # 校准期: 攒 64 帧测 B 片偏移, 暂不输出定位
            self.frames += 1
            return DoaResult7(frames=self.frames, window_ready=False)

        ring_in = per_channel[:NUM_RING]
        center = per_channel[CENTER_CH] if per_channel.shape[0] > CENTER_CH \
            else np.zeros(per_channel.shape[1], dtype=np.float32)

        # 累积到 numpy 环形缓冲
        n = ring_in.shape[1]
        w = self.win_samples
        idx = self._write_idx
        end = idx + n
        if end <= w:
            self.ring[:, idx:end] = ring_in
        else:
            first = w - idx
            self.ring[:, idx:w] = ring_in[:, :first]
            self.ring[:, :n - first] = ring_in[:, first:]
        self._write_idx = end % w
        self._ring_filled = min(self._ring_filled + n, w)
        self.frames += 1

        # 电平 dBFS
        levels_db = [float(10 * np.log10(np.mean(per_channel[c] ** 2) + 1e-12))
                     for c in range(min(7, per_channel.shape[0]))]
        center_db = float(10 * np.log10(np.mean(center ** 2) + 1e-12))

        window_ready = self._ring_filled >= w
        if not window_ready:
            return DoaResult7(
                az_deg=self.last_az, tdoas=[0, 0, 0],
                center_db=center_db, levels_db=levels_db,
                frames=self.frames, window_ready=False,
            )

        if not self.hann_ok:
            self.window = np.hanning(w)
            self.hann_ok = True
            # 构建 2-8kHz bandpass mask (和 gcc_phat_int 的 nfft 对齐)
            nfft = 1
            while nfft < 2 * w:
                nfft *= 2
            freqs = np.fft.rfftfreq(nfft, d=1.0 / FS7)
            self._bp_mask = ((freqs >= BANDPASS_LOW_HZ) & (freqs <= BANDPASS_HIGH_HZ)
                             ).astype(np.float32)
            print(f"[SoundLocalizer7] 频带掩码: {BANDPASS_LOW_HZ}-{BANDPASS_HIGH_HZ}Hz, "
                  f"win_samples={w}, nfft={nfft}", flush=True)

        # 从环形缓冲解绕出按时间顺序排列的 (6, win_samples)
        idx = self._write_idx
        if idx == 0:
            x = self.ring
        else:
            x = np.concatenate([self.ring[:, idx:], self.ring[:, :idx]], axis=1)

        # ---- 能量 VAD (完全对齐 localizer.py) ----
        # 用所有环麦的平均能量, 不用 center 麦
        e = float(np.mean(x * x))
        frame_db = 10 * np.log10(e + 1e-12)
        if self.calib > 0:
            self.calib -= 1
            self.noise_db = (self.noise_db if self.noise_db < -50
                             else 0.9 * self.noise_db + 0.1 * frame_db)
            snr = 0.0
            vad_flag = False
        else:
            snr = frame_db - self.noise_db
            vad_flag = (snr > self.vad_db)
            if not vad_flag and self.noise_db < frame_db:
                self.noise_db = 0.9 * self.noise_db + 0.1 * frame_db

        # ---- hangover ----
        if vad_flag:
            self.hangover = VAD_HANGOVER7
        elif self.hangover > 0:
            self.hangover -= 1
        vad_active = (self.hangover > 0)

        # ---- GCC-PHAT (3 对对置环麦, 完全对齐 localizer.py) ----
        if vad_active:
            lags = []
            proms = []
            for a, b in PAIRS7:
                lag, prom = gcc_phat_int(x[a], x[b], MAX_LAG7, self.window,
                                         bandpass_mask=self._bp_mask)
                lags.append(float(lag))
                proms.append(float(prom))
            az_raw, cos_raw, sin_raw = compute_doa7_plain(lags, self.invert)
            prom = min(proms)
            conf = min(1.0, (prom - 1.0) / 2.0) if prom > MIN_PROMINENCE7 else 0.0

            # ---- cos/sin EMA 平滑 (解决三轴矛盾导致的角度抖动) ----
            # 只有置信度够才更新, 低置信度时保持上次平滑值 (稳)
            if conf > 0.08:
                if not self._ema_init:
                    self._cos_smooth = cos_raw
                    self._sin_smooth = sin_raw
                    self._ema_init = True
                else:
                    a = self._ema_alpha
                    self._cos_smooth = a * cos_raw + (1 - a) * self._cos_smooth
                    self._sin_smooth = a * sin_raw + (1 - a) * self._sin_smooth
            cos_est = self._cos_smooth
            sin_est = self._sin_smooth
            az = float(math.degrees(math.atan2(sin_est, cos_est)) % 360.0)
            self.last_az = az
        else:
            lags = [0.0, 0.0, 0.0]
            az, conf = self.last_az, 0.0
            cos_est = sin_est = 0.0

        return DoaResult7(
            az_deg=az, confidence=conf, snr_db=snr,
            vad_active=vad_active, is_speech=vad_active,
            tdoas=lags, cos_est=cos_est, sin_est=sin_est,
            residual=0.0, center_db=center_db,
            levels_db=levels_db, frames=self.frames, window_ready=True,
        )
