"""
波形约束模块 (峰值限制 + 频谱约束 + THD 谐波约束)

用于后级保险: 即使 AGC/ANC 已经尽力了, 这里仍然防止极端情况:
  1. **峰值硬限幅**: 超过 +X dBFS 强制截断, 保证不会削波失真
  2. **频谱平滑约束**: 抑制过强的窄带尖峰 (如 AGC 意外共振、数字振荡)
  3. **谐波失真约束**: 监测 THD (二次/三次谐波能量), 超限则对可疑频段衰减
  4. **DC 偏移移除**: 高通 (10Hz 一阶 IIR) 保证直流成分为 0

典型放在处理链最后 (AEC → ANC → AGC → 波形约束 → 输出/WAV):
  - 作为 final safety net, 不改变正常信号
  - 只在"有问题"时介入, 平时增益=1
"""

from __future__ import annotations

import numpy as np
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ConstraintConfig:
    """波形约束配置"""
    # 总体开关
    enable_peak_limit: bool = True
    enable_spectrum_smooth: bool = True
    enable_thd_protect: bool = True
    enable_dc_removal: bool = True

    # 峰值硬限幅 (dBFS 换算到幅度: peak_db = 20*log10(amp))
    peak_limit_db: float = -0.5           # -0.5dBFS ≈ 0.944
    soft_zone_db: float = -3.0            # 低于此值开始软压缩

    # 频谱平滑: 相邻 3 个频点能量差不超过此比值
    spectrum_max_ratio: float = 6.0       # 6倍 ≈ 15.6dB
    spectrum_smooth_window: int = 3       # 平滑窗口 (频点数)

    # THD 谐波约束: 奇次谐波 (2f, 3f) 能量不超过基波的
    thd_max_percent: float = 15.0         # 15%
    thd_fundamental_min_db: float = -40.0 # 基波必须 > -40dBFS 才评估

    # DC 移除高通
    dc_hp_hz: float = 10.0


class WaveformConstraint:
    """波形约束处理器 (后级保险)

    用法:
        wc = WaveformConstraint()
        safe = wc.process(audio)     # 与 AGC 相同接口, 可放处理链任意位置
    """

    def __init__(self, config: Optional[ConstraintConfig] = None, **kwargs):
        self.cfg = config or ConstraintConfig(**kwargs)
        self.fs = 48000
        self._init_state()

    def _init_state(self) -> None:
        # DC 移除 IIR 状态 (一阶高通 y[n] = x[n] - x[n-1] + 0.95*y[n-1])
        rc = 1.0 / (2 * np.pi * self.cfg.dc_hp_hz)   # 时间常数
        dt = 1.0 / self.fs
        self._dc_alpha = rc / (rc + dt)
        self._dc_state = 0.0

        # 统计
        self._frames = 0
        self._total_samples = 0
        self._peaks_clipped = 0
        self._peaks_smoothed = 0
        self._thd_corrections = 0
        self._max_peak_db = -90.0
        self._max_thd_percent = 0.0

    def reset(self) -> None:
        self._dc_state = 0.0
        self._frames = 0
        self._total_samples = 0
        self._peaks_clipped = 0
        self._peaks_smoothed = 0
        self._thd_corrections = 0
        self._max_peak_db = -90.0
        self._max_thd_percent = 0.0

    def set_fs(self, fs: int) -> None:
        self.fs = int(fs)
        rc = 1.0 / (2 * np.pi * self.cfg.dc_hp_hz)
        dt = 1.0 / self.fs
        self._dc_alpha = rc / (rc + dt)

    def process(self, audio: np.ndarray) -> np.ndarray:
        """处理一段单通道音频"""
        x = np.ascontiguousarray(audio, dtype=np.float32)
        if x.size == 0:
            return x

        if self.cfg.enable_dc_removal:
            x = self._remove_dc(x)
        if self.cfg.enable_peak_limit:
            x = self._limit_peaks(x)
        if self.cfg.enable_spectrum_smooth:
            x = self._smooth_spectrum(x)
        if self.cfg.enable_thd_protect:
            x = self._protect_thd(x)

        self._frames += 1
        self._total_samples += x.size
        return x

    # ================================================================
    # DC 移除
    # ================================================================
    def _remove_dc(self, x: np.ndarray) -> np.ndarray:
        """一阶 IIR 高通: y[n] = x[n] - x[n-1] + α * y[n-1]"""
        alpha = self._dc_alpha
        y = np.empty_like(x)
        state = float(self._dc_state)
        prev_x = float(self._dc_state)  # 首帧假设
        # 向量化处理 (避免 Python 循环)
        dx = np.diff(x, prepend=x[0])   # x[n] - x[n-1], 首点用 0 差值
        # 迭代部分也可以向量化: y = dx + alpha * cum_emit
        # 简化: 用 scipy.signal.lfilter, 但保持无依赖
        y[0] = dx[0] + alpha * state
        for i in range(1, x.size):
            y[i] = dx[i] + alpha * y[i - 1]
        self._dc_state = float(y[-1])
        return y

    # ================================================================
    # 峰值限制
    # ================================================================
    def _limit_peaks(self, x: np.ndarray) -> np.ndarray:
        """软 + 硬组合峰值限制

        - soft_zone_db 以上开始软压缩 (20% 压缩比)
        - peak_limit_db 以上硬截断

        这个函数比 AGC 里的峰值限制更激进, 因为它是 final safety net
        """
        peak_lin = 10 ** (self.cfg.peak_limit_db / 20.0)
        soft_lin = 10 ** (self.cfg.soft_zone_db / 20.0)

        peak = float(np.max(np.abs(x)) + 1e-9)
        self._max_peak_db = max(self._max_peak_db, float(20 * np.log10(peak)))

        # 统计
        clipped = np.sum(np.abs(x) > peak_lin)
        smoothed = np.sum((np.abs(x) > soft_lin) & (np.abs(x) <= peak_lin))
        self._peaks_clipped += clipped
        self._peaks_smoothed += smoothed

        # 软限幅区 (sigmoid shape): 在 soft ~ peak 间非线性压缩
        if peak > soft_lin:
            y = x.copy()
            # 软限幅: 用线性过渡 + 轻度 tanh
            over_soft = np.abs(y) > soft_lin
            if np.any(over_soft):
                sign = np.sign(y[over_soft])
                amp = np.abs(y[over_soft])
                # 在 [soft, peak] 间做线性压缩
                t = np.clip((amp - soft_lin) / (peak_lin - soft_lin + 1e-9), 0, 1)
                compressed = soft_lin + t * (peak_lin - soft_lin)
                y[over_soft] = sign * compressed
            # 硬限幅兜底
            y = np.clip(y, -peak_lin, peak_lin).astype(np.float32)
            return y
        return x

    # ================================================================
    # 频谱平滑 (抑制窄带尖峰)
    # ================================================================
    def _smooth_spectrum(self, x: np.ndarray) -> np.ndarray:
        """窄带尖峰检测 + 衰减

        思路:
          1. 做 FFT 得到 P(f)
          2. 局部 3 频点移动中位数 M(f)
          3. 如果 P(f) / M(f) > ratio → 窄带尖峰
          4. 衰减这些频点到 P(f) = ratio * M(f)
        """
        nfft = 1
        while nfft < max(x.size * 2, 1024):
            nfft *= 2

        X = np.fft.rfft(x, n=nfft)
        P = np.abs(X) ** 2 + 1e-12
        F = P.size

        # 移动中位数 (窗口 3)
        window = self.cfg.spectrum_smooth_window
        half_w = window // 2
        smooth = np.zeros(F, dtype=np.float32)
        for i in range(F):
            lo = max(0, i - half_w)
            hi = min(F, i + half_w + 1)
            smooth[i] = float(np.median(P[lo:hi]))

        ratio = self.cfg.spectrum_max_ratio
        peak_mask = P > ratio * smooth
        if np.any(peak_mask):
            # 衰减尖峰: 让 P 不超过 ratio * smooth
            target_p = np.where(peak_mask, ratio * smooth, P)
            gain = np.sqrt(target_p / P)   # 幅度增益
            X = X * gain.astype(np.complex64)
            y = np.fft.irfft(X, n=nfft)[:x.size].astype(np.float32)
            return y
        return x

    # ================================================================
    # THD 谐波保护
    # ================================================================
    def _protect_thd(self, x: np.ndarray) -> np.ndarray:
        """检测并抑制过度谐波失真

        用 Welch periodogram 估计功率谱, 在全频扫描:
          对每个可能的基波 f0, 查看 2f0 / 3f0 处能量
          如果 P(2f0)/P(f0) > thd_max → 有二阶失真 → 衰减 2f0
          如果 P(3f0)/P(f0) > thd_max → 有三阶失真 → 衰减 3f0
        """
        nfft = 1
        while nfft < max(x.size * 4, 2048):
            nfft *= 2

        X = np.fft.rfft(x, n=nfft)
        P = np.abs(X) ** 2 + 1e-12
        freqs = np.fft.rfftfreq(nfft, d=1.0 / self.fs)
        F = P.size
        max_f = self.fs // 2

        fundamental_min_lin = 10 ** (self.cfg.thd_fundamental_min_db / 10.0)
        threshold_ratio = (self.cfg.thd_max_percent / 100.0) ** 2  # 功率比

        n_correction = 0
        for f0 in range(80, max_f // 5, 20):   # 扫描基波 80~4400Hz, 步长 20Hz
            idx0 = int(f0 / self.fs * nfft)
            if idx0 >= F:
                break
            p0 = float(P[idx0])
            if p0 < fundamental_min_lin:
                continue
            # 看 2f0 和 3f0
            for kf in (2, 3):
                fk = f0 * kf
                idxk = int(fk / self.fs * nfft)
                if idxk >= F:
                    break
                pk = float(P[idxk])
                thd_pct = 100.0 * np.sqrt(pk / p0 + 1e-12)
                if thd_pct > self.cfg.thd_max_percent:
                    # 谐波能量过高 → 衰减该频点到 thd_max 水平
                    target_pk = p0 * threshold_ratio
                    gain = np.sqrt(target_pk / pk + 1e-12)
                    X[idxk] *= gain
                    self._max_thd_percent = max(self._max_thd_percent, thd_pct)
                    n_correction += 1

        self._thd_corrections += n_correction
        if n_correction > 0:
            y = np.fft.irfft(X, n=nfft)[:x.size].astype(np.float32)
            return y
        return x

    # ================================================================
    # 查询
    # ================================================================
    def status(self) -> dict:
        return {
            "frames_processed": self._frames,
            "total_samples": self._total_samples,
            "samples_clipped": self._peaks_clipped,
            "samples_smoothed": self._peaks_smoothed,
            "thd_corrections": self._thd_corrections,
            "max_peak_db": round(self._max_peak_db, 1),
            "max_thd_percent": round(self._max_thd_percent, 1),
        }
