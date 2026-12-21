"""
AGC 自动增益控制模块 (多频段 + 峰值限制 + 攻击/释放时间)

特性:
  1. **全频段 AGC**: 统一对全频做 RMS 增益调整, 简单稳定
  2. **多频段 AGC**: 将频谱分成 3 段 (低/中/高), 每段独立增益
     - 低频 (>80Hz, <300Hz): 说话人气息/隆隆声, 增益适中
     - 中频 (300~3000Hz): 语音主能量, 高精度控制
     - 高频 (3k~8kHz): 气息/齿音, 增益保守避免过提升
  3. **峰值限制器**: 硬 + 软限幅组合 (软限幅用 tanh, 硬限幅兜底)
  4. **攻击/释放时间常量**: 攻击短 (快速响应突发音量), 释放长 (避免泵浦效应)
  5. **低电平门控**: 低于阈值不提升 (避免放大底噪)

4麦阵列场景:
  - 波束成形输出 → 单通道 AGC
  - 或每通道独立 AGC 后再合成
"""

from __future__ import annotations

import numpy as np
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class AgcConfig:
    """AGC 配置"""
    fs: int = 48000

    # 模式
    mode: str = "multiband"        # "fullband" | "multiband"

    # 目标电平
    target_rms: float = 0.12       # 目标 RMS (~-18dBFS), float 幅度
    max_gain_db: float = 30.0      # 最大增益 (提升远端声音)
    min_gain_db: float = -12.0     # 最大衰减 (削强音)

    # 低电平门控: RMS 低于此值 → 不提升 (防噪声)
    noise_floor_rms: float = 0.002  # ~-54dBFS

    # 攻击 / 释放时间 (秒)
    attack_time: float = 0.01      # 快速: 遇到突发大声立即衰减
    release_time: float = 0.15     # 慢速: 大声消失后缓慢恢复

    # 多频段配置
    bands: list = field(default_factory=lambda: [
        (80.0, 300.0, 1.0),       # 低频: 全增益
        (300.0, 3000.0, 1.0),     # 中频: 全增益
        (3000.0, 8000.0, 0.7),    # 高频: 保守 70%
    ])

    # 峰值限制
    peak_limit: float = 0.95       # 峰值硬限幅度
    soft_clip_threshold: float = 0.85  # 软限幅开始点
    soft_clip_steepness: float = 8.0   # softclip() 陡度


class AutomaticGainControl:
    """自动增益控制器

    用法:
        agc = AutomaticGainControl(AgcConfig(target_rms=0.12))
        out = agc.process(audio_chunk)   # 每次喂一帧 (可任意长度)
    """

    def __init__(self, config: Optional[AgcConfig] = None, **kwargs):
        self.cfg = config or AgcConfig(**kwargs)
        self._init_state()

    def _init_state(self) -> None:
        self.fs = self.cfg.fs
        # 攻击/释放系数 (按 10ms 计算, 对应 ~8 帧 @48kHz)
        frame_ms = 10.0
        self._attack_coef = float(
            1 - np.exp(-frame_ms / 1000.0 / max(self.cfg.attack_time, 0.001)))
        self._release_coef = float(
            1 - np.exp(-frame_ms / 1000.0 / max(self.cfg.release_time, 0.001)))

        self._max_gain = 10 ** (self.cfg.max_gain_db / 20.0)
        self._min_gain = 10 ** (self.cfg.min_gain_db / 20.0)

        # 当前增益 (全频段 or 多频段每段)
        self._current_gain = 1.0
        self._band_gains = np.ones(len(self.cfg.bands), dtype=np.float32)

        self._frames = 0
        self._last_rms_db = -90.0
        self._last_peak_db = -90.0

    def reset(self) -> None:
        self._current_gain = 1.0
        self._band_gains.fill(1.0)
        self._frames = 0
        self._last_rms_db = -90.0
        self._last_peak_db = -90.0

    def set_fs(self, fs: int) -> None:
        self.fs = int(fs)

    def process(self, audio: np.ndarray) -> np.ndarray:
        """处理一段音频

        Args:
            audio: 一维 float32 数组 (单通道)

        Returns:
            同形状 float32 AGC 后音频
        """
        x = np.ascontiguousarray(audio, dtype=np.float32)
        if x.size == 0:
            return x

        if self.cfg.mode == "multiband":
            return self._process_multiband(x)
        else:
            return self._process_fullband(x)

    # ----------------------------------------------------------------
    # 全频段 AGC
    # ----------------------------------------------------------------
    def _process_fullband(self, x: np.ndarray) -> np.ndarray:
        """单增益全频段处理"""
        # 分块 10ms (480 samples @48kHz)
        chunk_size = max(1, int(self.fs * 0.01))
        out = np.empty_like(x)

        n_chunks = (x.size + chunk_size - 1) // chunk_size
        pos = 0
        for _ in range(n_chunks):
            end = min(pos + chunk_size, x.size)
            seg = x[pos:end]

            rms = float(np.sqrt(np.mean(seg ** 2) + 1e-12))
            self._last_rms_db = float(20 * np.log10(rms + 1e-9))

            # 低电平门控: RMS 低于 noise_floor → 不提升 (防止放大底噪)
            if rms < self.cfg.noise_floor_rms:
                target_gain = 1.0
            else:
                target_gain = self.cfg.target_rms / (rms + 1e-9)
                target_gain = float(np.clip(target_gain, self._min_gain, self._max_gain))

            # 攻击/释放时间控制
            if target_gain < self._current_gain:
                # 增益要下降 (处理大声) → 快速攻击
                self._current_gain = (self._attack_coef * target_gain
                                      + (1 - self._attack_coef) * self._current_gain)
            else:
                # 增益要上升 (处理小声) → 慢速释放 (平稳)
                self._current_gain = (self._release_coef * target_gain
                                      + (1 - self._release_coef) * self._current_gain)

            out[pos:end] = seg * float(self._current_gain)
            pos = end

        # 峰值限制
        out = self._apply_peak_limit(out)
        self._frames += 1
        return out

    # ----------------------------------------------------------------
    # 多频段 AGC
    # ----------------------------------------------------------------
    def _process_multiband(self, x: np.ndarray) -> np.ndarray:
        """频域分频段增益控制 (FFT → 分段 → IFFT)"""
        nfft = 1
        while nfft < max(x.size * 2, 512):
            nfft *= 2

        X = np.fft.rfft(x, n=nfft)
        freqs = np.fft.rfftfreq(nfft, d=1.0 / self.fs)
        P = np.abs(X) ** 2 + 1e-12

        # 全频段 RMS 做低电平门控
        full_rms = float(np.sqrt(np.mean(x ** 2) + 1e-12))
        gate_open = full_rms >= self.cfg.noise_floor_rms

        for i, (f_lo, f_hi, _) in enumerate(self.cfg.bands):
            band_mask = (freqs >= f_lo) & (freqs <= f_hi)
            if not np.any(band_mask):
                continue
            band_p = P[band_mask]
            band_rms = float(np.sqrt(np.mean(band_p)) + 1e-9)

            if gate_open and band_rms >= self.cfg.noise_floor_rms * 0.5:
                target_gain = self.cfg.target_rms / (band_rms + 1e-9)
                target_gain = float(np.clip(target_gain, self._min_gain, self._max_gain))
            else:
                target_gain = 1.0

            # 攻击/释放
            cur = float(self._band_gains[i])
            if target_gain < cur:
                cur = self._attack_coef * target_gain + (1 - self._attack_coef) * cur
            else:
                cur = self._release_coef * target_gain + (1 - self._release_coef) * cur
            self._band_gains[i] = cur

            # 应用频带增益
            band_gain_val = float(cur)
            X[band_mask] *= band_gain_val

        # IFFT + 截断
        y = np.fft.irfft(X, n=nfft)[:x.size].astype(np.float32)

        # 峰值限制
        y = self._apply_peak_limit(y)
        self._current_gain = float(np.mean(self._band_gains))
        self._frames += 1
        return y

    # ----------------------------------------------------------------
    # 峰值限制
    # ----------------------------------------------------------------
    def _apply_peak_limit(self, x: np.ndarray) -> np.ndarray:
        """软 + 硬峰值限制

        软限幅 (tanh): 超过 soft_clip_threshold 的部分非线性压缩
        硬限幅: 超过 peak_limit 的直接截断 (兜底)
        """
        peak = float(np.max(np.abs(x)) + 1e-9)
        self._last_peak_db = float(20 * np.log10(peak))

        thresh = self.cfg.soft_clip_threshold
        if peak > thresh:
            # 软限幅区: y = sign(x) * peak_limit * tanh(|x| / peak_limit * steepness) / tanh(steepness)
            s = self.cfg.soft_clip_steepness
            denom = np.tanh(s) + 1e-9
            y = (np.sign(x) * self.cfg.peak_limit
                 * np.tanh(np.abs(x) / self.cfg.peak_limit * s) / denom)
        else:
            y = x

        # 硬限幅兜底
        y = np.clip(y, -self.cfg.peak_limit, self.cfg.peak_limit).astype(np.float32)
        return y

    # ----------------------------------------------------------------
    # 查询
    # ----------------------------------------------------------------
    @property
    def current_gain_db(self) -> float:
        return float(20 * np.log10(self._current_gain + 1e-12))

    def status(self) -> dict:
        band_info = [
            {"f_lo": b[0], "f_hi": b[1], "gain_db": round(20 * np.log10(g + 1e-9), 1)}
            for b, g in zip(self.cfg.bands, self._band_gains)
        ]
        return {
            "mode": self.cfg.mode,
            "frames_processed": self._frames,
            "current_gain_db": round(self.current_gain_db, 1),
            "rms_db": round(self._last_rms_db, 1),
            "peak_db": round(self._last_peak_db, 1),
            "target_rms": self.cfg.target_rms,
            "bands": band_info,
        }
