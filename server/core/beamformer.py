#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
6+1 圆阵频域波束成形模块 (纯算法, 零 IO 依赖)

阵列几何 (与 localizer7.py / 固件一致):
  ch0~5: 环形 6 麦, 方位角 0/60/120/180/240/300°, 半径 R 米
  ch6:   圆心参考麦
  ch7:   恒 0, 忽略

支持三种算法:
  - mvdr   MVDR/Capon 自适应: w = R^{-1} a / (a^H R^{-1} a)
            理论最优 (目标方向增益 1, 其他方向噪声最小), 对协方差矩阵 R 估计敏感
            适合远场宽带 (鸟叫 / 语音), 但需要 N>=10 帧累积才能稳定
  - dsb    延时求和 (DSB): 频域延迟补偿后直接叠加
            最稳健, 无矩阵运算, 适合近场或 MVDR 协方差不够的情况
  - bartlett Bartlett: 频域版 DSB, 等效但计算上走 steer vector 共轭加权
            可作为 sanity check

空间混叠频率警告:
  环形相邻麦间距 = R, 空间奈奎斯特频率 f_Nyq = c / (2R)
  R=0.042m → f_Nyq ≈ 4083Hz。超过此频率 MVDR 协方差矩阵会病态,
  本模块自动: f < f_Nyq 用 MVDR, f >= f_Nyq 退化为 DSB steer vector。
  鸟叫 2~8kHz, 前半段 MVDR 后半段 DSB → 宽带效果最优。

用法:
    bf = Beamformer7(radius_m=0.042, fs=48000)
    bf.ingest_frame(pcm_8ch_1024)           # (8, 1024) float32
    mono = bf.beamform(az_deg=90.0)         # 指定角度输出增强单声道
    spectrum = bf.scan_spectrum(n_az=60)    # 扫角热力图, 声源处峰最高
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

# ===================== 阵列几何 =====================
DEFAULT_RADIUS = 0.042           # m (正六边形, 相邻麦直线间距 = 半径)
DEFAULT_FS = 48000               # Hz
C_SOUND = 343.0                  # m/s

# 6 环形麦角度 (与 localizer7.py / 固件 remap 一致)
RING_ANGLES_DEG = np.array([0.0, 60.0, 120.0, 180.0, 240.0, 300.0])


def _mic_positions(radius: float) -> np.ndarray:
    """返回 (7, 2) 数组: 每行是麦克风在 xy 平面的坐标 (单位 m)
    顺序: ch0~5 环形, ch6 圆心 (0,0)"""
    angles = np.deg2rad(RING_ANGLES_DEG)
    pos = np.stack([radius * np.cos(angles), radius * np.sin(angles)], axis=1)  # (6, 2)
    center = np.array([[0.0, 0.0]], dtype=np.float64)                         # (1, 2)
    return np.concatenate([pos, center], axis=0)                               # (7, 2)


def _steer_vector(az_deg: float, freqs: np.ndarray, pos: np.ndarray,
                  fs: float, c: float = C_SOUND) -> np.ndarray:
    """计算远场 steer vector a(f, θ), shape (len(freqs), 7) complex

    对每个频点 f, a(f, θ) = exp(-j 2πf/c * p_i · u)
    其中 u = (cosθ, sinθ) 是声源方向单位向量, p_i 是第 i 麦位置

    az_deg: 0~360°, 逆时针
    freqs: 一维 float Hz 数组 (FFT 正频率 bin)
    pos: (7, 2) 麦坐标
    """
    az = np.deg2rad(az_deg)
    u = np.array([math.cos(az), math.sin(az)])           # (2,)
    # shape: (7, 2) @ (2,) → (7,) → (freqs, 7) 通过广播
    delays = pos @ u / c                                  # (7,) 秒
    phase = 2 * np.pi * np.outer(freqs, delays)          # (freqs, 7) rad
    return np.exp(-1j * phase)                            # (freqs, 7) complex


@dataclass
class BeamformResult:
    """单次波束成形输出"""
    mono: np.ndarray                 # (n_samples,) float32 增强单声道时域
    spectrum_db: np.ndarray          # (n_freqs,) float32 该方向增强后频谱 dBFS
    steer_angle_deg: float
    algorithm: str                   # 'mvdr' | 'dsb' | 'bartlett'


class Beamformer7:
    """6+1 圆阵频域自适应波束成形器

    用法:
        bf = Beamformer7(radius_m=0.042)
        # 持续喂帧 (可独立或与 localizer7 并行)
        for frame in stream:
            bf.ingest_frame(frame)
        # 随时可查
        mono = bf.beamform(az_deg=bf.scan_spectrum().argmax() * 6)
    """

    N_CH = 7      # 参与波束成形的麦数 (ch0~ch5 环 + ch6 圆心; ch7 跳过)
    CH_MASK = (0, 1, 2, 3, 4, 5, 6)

    def __init__(self, radius_m: float = DEFAULT_RADIUS, fs: int = DEFAULT_FS,
                 win_frames: int = 2, hop_frames: int = 1,
                 algo: str = "mvdr", covariance_frames: int = 32):
        self.radius = float(radius_m)
        self.fs = int(fs)
        self.pos = _mic_positions(self.radius)          # (7, 2)
        self.f_Nyq = C_SOUND / (2.0 * self.radius)       # 空间奈奎斯特 Hz

        self.win_frames = max(1, win_frames)
        self.hop_frames = max(1, hop_frames)
        self.algo = algo                                 # 'mvdr' | 'dsb' | 'bartlett'
        self.cov_frames = max(4, covariance_frames)      # MVDR 协方差累积帧数

        # 帧参数
        self.frame_samples = 1024
        self.fft_size = self.frame_samples * self.win_frames   # 2048 (50% 重叠时 hop=1024)
        self.hop_samples = self.frame_samples * self.hop_frames

        # 环形缓冲: (7, fft_size) float32 —— 攒够 win_frames 才处理
        self.buf = np.zeros((self.N_CH, self.fft_size), dtype=np.float32)
        self._write_idx = 0
        self._buf_filled = 0

        # Hann 窗: 50% 重叠相加 (OLA) 时, 总窗 = 1
        self.window = np.hanning(self.fft_size).astype(np.float64)
        self._ola_scale = float(np.mean(self.window ** 2))   # 重叠后能量补偿

        # MVDR 协方差矩阵 R: (n_freqs, 7, 7) complex64
        self.n_freqs = self.fft_size // 2 + 1
        self.R = np.zeros((self.n_freqs, self.N_CH, self.N_CH), dtype=np.complex64)
        self._cov_count = 0                               # 已累积的协方差帧数

        # 频点掩码 (MVDR 有效)
        self._mvdr_mask = np.zeros(self.n_freqs, dtype=bool)
        self._freqs = np.fft.rfftfreq(self.fft_size, d=1.0 / self.fs)
        self._mvdr_mask = self._freqs < self.f_Nyq

        self._frames_ingested = 0

    # ---------- 数据入口 ----------
    def ingest_frame(self, per_channel: np.ndarray) -> None:
        """喂进一帧 (8, frame_samples) float32, 自动攒窗 + 更新协方差

        每 hop_frames 帧触发一次 FFT + MVDR R 更新
        """
        if per_channel.shape[1] != self.frame_samples:
            # 不同长度直接 return (兼容异常帧)
            return
        # 取有效 7 麦通道
        x = per_channel[list(self.CH_MASK)].astype(np.float32)  # (7, 1024)

        idx = self._write_idx
        end = idx + self.frame_samples
        if end <= self.fft_size:
            self.buf[:, idx:end] = x
        else:
            first = self.fft_size - idx
            self.buf[:, idx:self.fft_size] = x[:, :first]
            self.buf[:, :self.frame_samples - first] = x[:, first:]
        self._write_idx = end % self.fft_size
        self._buf_filled = min(self._buf_filled + self.frame_samples, self.fft_size)
        self._frames_ingested += 1

        # 每 hop_frames 帧, 攒够整窗时更新 MVDR R
        if (self._frames_ingested % self.hop_frames == 0
                and self._buf_filled >= self.fft_size):
            self._update_covariance()

    def _dewrap_window(self) -> np.ndarray:
        """从环形缓冲解绕出按时间顺序排列的 (7, fft_size)"""
        if self._write_idx == 0:
            return self.buf
        return np.concatenate(
            [self.buf[:, self._write_idx:], self.buf[:, :self._write_idx]], axis=1)

    def _update_covariance(self) -> None:
        """攒够窗口后, FFT 并更新 MVDR 协方差矩阵 R (指数滑动)"""
        x = self._dewrap_window().astype(np.float64)   # (7, 2048)
        xw = x * self.window[None, :]
        X = np.fft.rfft(xw, axis=1)                   # (7, n_freqs) complex128

        # 频域协方差: 对每个频点, 外积 X @ X^H
        # X shape (7, F); want R[f] = X[:, f:f+1] @ X[:, f:f+1]^H → (7, 7)
        # 向量化: (7, 1, F) * (1, 7, F).conj() → (7, 7, F), 再 permute
        X3 = X[:, None, :]                            # (7, 1, F)
        Xc3 = np.conj(X[None, :, :])                  # (1, 7, F)
        outer = (X3 * Xc3).astype(np.complex64)        # (7, 7, F)
        # permute 到 (F, 7, 7)
        outer = np.transpose(outer, (2, 0, 1))        # (F, 7, 7)

        # 用能量归一化 (防止 R 被帧能量尺度影响)
        trace = np.real(np.einsum("fii->f", outer))    # (F,)
        trace = np.maximum(trace, 1e-12)
        outer /= trace[:, None, None]

        # 指数滑动更新 (β=0.95, 等效 20 帧平均)
        beta = 0.95
        if self._cov_count > 0:
            self.R = (beta * self.R + (1 - beta) * outer).astype(np.complex64)
        else:
            self.R = outer.astype(np.complex64)
        self._cov_count += 1

    @property
    def covariance_ready(self) -> bool:
        return self._cov_count >= 4

    # ---------- 核心波束成形 ----------
    def beamform(self, az_deg: float, algo: str | None = None
                 ) -> BeamformResult:
        """指定方位角, 输出该方向的增强单声道 + 频谱"""
        algo = algo or self.algo

        # 必须有足够数据
        if self._buf_filled < self.fft_size:
            raise RuntimeError(
                f"缓冲未满, 需 {self.win_frames} 帧 ({self.fft_size // self.fs * 1000:.0f}ms)")

        x = self._dewrap_window().astype(np.float64)   # (7, fft_size)
        xw = x * self.window[None, :]
        X = np.fft.rfft(xw, axis=1)                    # (7, F) complex128

        pos = self.pos[:self.N_CH]
        a = _steer_vector(az_deg, self._freqs, pos, self.fs)   # (F, 7) complex128

        if algo == "mvdr":
            w, _ = self._mvdr_weights(a)
        elif algo == "bartlett":
            w, _ = self._bartlett_weights(a)
        else:  # dsb
            w, _ = self._dsb_weights(a)

        # 频域加权 + 叠加: y(f) = w(f)^H @ X(f) → (F,)
        # w shape (F, 7); 想逐频点做 w(f) · X(f) → np.einsum
        # w 是 complex64, X 是 complex128 — 统一到 complex128
        w128 = w.astype(np.complex128)
        Y = np.einsum("fC,CF->F", np.conj(w128), X)    # (F,) complex128

        # IFFT → 时域单声道
        y = np.fft.irfft(Y, n=self.fft_size).astype(np.float32)
        # 归一到 [-1, 1]: irfft 默认能量守恒, 除以 sqrt(N)
        n_samples = float(self.fft_size)
        y = y / n_samples

        # 频谱 dBFS (参考满幅 1.0)
        mag = np.abs(Y) / n_samples
        spectrum_db = (20 * np.log10(mag + 1e-12)).astype(np.float32)

        return BeamformResult(
            mono=y, spectrum_db=spectrum_db,
            steer_angle_deg=float(az_deg), algorithm=algo,
        )

    def _dsb_weights(self, a: np.ndarray) -> tuple[np.ndarray, str]:
        """DSB: w(f) = a(f) / N (相位补偿后直接平均)"""
        w = a / self.N_CH                             # (F, 7)
        return w.astype(np.complex64), "dsb"

    def _bartlett_weights(self, a: np.ndarray) -> tuple[np.ndarray, str]:
        """Bartlett: w(f) = a(f) / sqrt(a^H a)  — 频域能量归一"""
        norm = np.sqrt(np.sum(np.abs(a) ** 2, axis=1))  # (F,)
        w = a / norm[:, None]                           # (F, 7)
        return w.astype(np.complex64), "bartlett"

    def _mvdr_weights(self, a: np.ndarray) -> tuple[np.ndarray, str]:
        """MVDR/Capon: w = R^{-1} a / (a^H R^{-1} a), 对未满秩频点退化为 DSB

        R: (F, 7, 7) complex64 (covariance)
        a: (F, 7) complex128 (steer vector)
        返回 w: (F, 7) complex64
        """
        # 正则: λ * I, 经验值 1e-6 (R 已被能量归一化, 量级 ~1)
        lam = 1e-6 + 1e-4 / max(1, self._cov_count)

        R128 = self.R.astype(np.complex128)           # (F, 7, 7)
        F = R128.shape[0]
        I = np.eye(self.N_CH, dtype=np.complex128)    # (7, 7)

        w = np.zeros_like(a, dtype=np.complex128)     # (F, 7)

        # 只有空间奈奎斯特以下频点 MVDR, 以上用 DSB steer vector (防混叠病态)
        mvdr_idx = np.where(self._mvdr_mask)[0]
        dsb_idx = np.where(~self._mvdr_mask)[0]

        # DSB 区域直接用 steer vector / N
        if len(dsb_idx):
            w[dsb_idx] = a[dsb_idx] / self.N_CH

        # MVDR 区域: 对每个有效频点解线性方程组
        for fi in mvdr_idx:
            Rf = R128[fi] + lam * I                 # (7, 7)
            af = a[fi]                              # (7,)
            try:
                # 解 Rf @ x = af  →  x = Rf^{-1} @ af
                x = np.linalg.solve(Rf, af)         # (7,)
                denom = np.conj(af) @ x              # 标量 a^H R^{-1} a
                if abs(denom) < 1e-10:
                    w[fi] = af / self.N_CH           # 退化
                else:
                    w[fi] = x / denom                # MVDR 归一化
            except np.linalg.LinAlgError:
                w[fi] = af / self.N_CH

        return w.astype(np.complex64), "mvdr"

    # ---------- 扫角: 找能量最高方向 (实时 DOA 兜底) ----------
    def scan_spectrum(self, n_az: int = 60, algo: str | None = None
                      ) -> tuple[np.ndarray, float]:
        """在全角 0~360° 扫一圈, 返回 (能量_按角度, 最强角度)

        能量来自 MVDR 权重的输出功率, 不额外做 IFFT —— 纯频域计算:
          P(θ) = a(θ)^H R^{-1} a(θ)  (Capon 扫描)
        比逐角跑 beamform 快 N 倍, 是 MVDR 的原生 DOA 扫描方式
        """
        algo = algo or self.algo
        if self._buf_filled < self.fft_size:
            return np.zeros(n_az, dtype=np.float32), 0.0

        azs = np.linspace(0, 360.0, n_az, endpoint=False)
        pos = self.pos[:self.N_CH]

        # 一次算所有角度的 steer vector —— shape (n_az, F, 7)
        all_a = np.zeros((n_az, self.n_freqs, self.N_CH), dtype=np.complex128)
        for i, az in enumerate(azs):
            all_a[i] = _steer_vector(az, self._freqs, pos, self.fs)

        if algo == "mvdr" and self.covariance_ready:
            P = np.zeros(n_az, dtype=np.float64)
            # 只对 f < f_Nyq 算 (混叠区能量不可靠)
            mvdr_idx = np.where(self._mvdr_mask)[0]
            R128 = self.R[mvdr_idx].astype(np.complex128)   # (Fmv, 7, 7)
            lam = 1e-6
            I = np.eye(self.N_CH, dtype=np.complex128)
            # 预求所有有效频点的 R^{-1}
            Rinv = np.linalg.solve(
                R128 + lam * I,
                np.broadcast_to(I, (len(mvdr_idx), self.N_CH, self.N_CH)).copy()
            )  # (Fmv, 7, 7)

            for i in range(n_az):
                a_i = all_a[i][mvdr_idx]                 # (Fmv, 7)
                # P(θ) = Σ_f 1 / (a^H R^{-1} a)  — Capon: 波束输出功率
                # 这里用 1/(a^H R^{-1} a), 值越大说明该方向有能量
                # 用 einsum: a^H @ Rinv @ a → (Fmv,) 然后求和
                quad = np.einsum("fc,fcd,fd->f",
                                 np.conj(a_i), Rinv, a_i)   # (Fmv,)
                P[i] = np.sum(1.0 / (np.real(quad) + 1e-12))
            energy = P
        else:
            # Bartlett/Dsb: P(θ) = Σ_f |a^H X|^2  —— 需要再算一次 FFT
            x = self._dewrap_window().astype(np.float64)
            xw = x * self.window[None, :]
            X = np.fft.rfft(xw, axis=1).astype(np.complex128)   # (7, F)
            energy = np.zeros(n_az, dtype=np.float64)
            for i in range(n_az):
                a_i = all_a[i]                             # (F, 7)
                Y_f = np.einsum("fC,CF->F", np.conj(a_i) / self.N_CH, X)
                energy[i] = np.sum(np.abs(Y_f) ** 2)

        peak_idx = int(np.argmax(energy))
        peak_az = float(azs[peak_idx]) if n_az > 1 else 0.0
        return energy.astype(np.float32), peak_az


if __name__ == "__main__":
    # ---------- 离线 demo: 读一段多麦 WAV, 扫角 + 输出增强音频 ----------
    print("Beamformer7 demo —— import 后可用; 此脚本仅 smoke-test")
    print(f"阵列半径 R={DEFAULT_RADIUS}m, f_Nyq={C_SOUND / (2 * DEFAULT_RADIUS):.0f}Hz")
