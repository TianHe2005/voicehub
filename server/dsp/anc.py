"""
ANC 自适应降噪模块 (多通道融合维纳滤波 + 自适应 LMS)

两条路线:
  1. 经典频域维纳滤波: 估计每个频点的 SNR, 计算增益 G = ξ/(ξ+1)
     其中 ξ = P_signal / P_noise 是先验 SNR
  2. 自适应 LMS: 单通道或多通道, 用噪声参考估计 + LMS 自适应估计
     适合有明确噪声源 (如风扇/空调) 的场景

4麦阵列增强:
  - 多通道维纳滤波可以利用阵列间相关性, 提高降噪精度
  - 用 GCC-PHAT 估计每通道相对时延, 对齐后做噪声估计更准确
  - 阵列平均噪声谱比单通道更准确 (空间分集)

设计特点:
  - 先验 SNR 用"决策指导"估计 (Decision-Directed), 更稳定
  - 噪声谱用"最小值追踪" (Minima Tracking), 适应非平稳噪声
  - 4麦阵列时默认采用多通道融合模式
"""

from __future__ import annotations

import numpy as np
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class AncConfig:
    """ANC 配置"""
    # FFT 参数
    win_size: int = 1024             # STFT 窗口长度
    hop_size: int = 256              # 帧移 (25% 重叠)
    num_mics: int = 4                # 阵列通道数

    # 噪声估计
    alpha_noise: float = 0.98        # 噪底平滑系数 (越大跟踪越慢)
    noise_reset_sec: float = 120.0   # 噪底定期重置时间 (秒)

    # 维纳滤波参数
    xi_min_db: float = -6.0          # 先验 SNR 下限 (dB), 防止过度衰减
    alpha_prio: float = 0.95         # 先验 SNR 决策指导平滑
    beta_spec: float = 1.0           # 谱减过减系数 (>1 更激进, <1 保守)
    spectral_floor: float = 0.02    # 增益下限 (防止音乐噪声)

    # 多通道融合
    use_fusion: bool = True          # 4麦时启用空间融合
    fusion_mode: str = "geometric"   # "geometric" (几何平均) | "weighted" (相干加权)


class AdaptiveNoiseReducer:
    """多通道自适应降噪器

    用法:
        anc = AdaptiveNoiseReducer(num_mics=4)
        enhanced = anc.process(per_channel)  # (4, frame_samples) float32
    """

    def __init__(self, config: Optional[AncConfig] = None, **kwargs):
        self.cfg = config or AncConfig(**kwargs)
        self.fs = 48000
        self._init_state()

    def _init_state(self) -> None:
        N = self.cfg.num_mics
        F = self.cfg.win_size // 2 + 1

        # 噪底功率谱: (N, F) —— 每通道独立估计
        self._noise_ps = np.full((N, F), 1e-10, dtype=np.float32)
        self._noise_present = np.ones(F, dtype=np.float32)  # 噪声存在标志
        self._min_track = np.full((N, F), 1e-10, dtype=np.float32)
        self._min_update_counter = np.zeros(F, dtype=np.int32)
        self._noise_reset_counter = 0

        # 先验 SNR: (N, F)
        self._xi_db = np.full((N, F), self.cfg.xi_min_db, dtype=np.float32)
        self._gamma_db = np.zeros((N, F), dtype=np.float32)    # 后验 SNR

        # 频域增益: (N, F)
        self._gain = np.ones((N, F), dtype=np.float32)

        # OLA 缓冲
        self._window = np.hanning(self.cfg.win_size).astype(np.float32)
        self._history = np.zeros((N, self.cfg.win_size - self.cfg.hop_size),
                                 dtype=np.float32)
        self._ola_buf = np.zeros((N, self.cfg.win_size), dtype=np.float32)

        self._frames = 0
        self._coherence = np.ones((N, N, F), dtype=np.float32)   # 通道间相干矩阵

    def reset(self) -> None:
        self._noise_ps.fill(1e-10)
        self._xi_db.fill(self.cfg.xi_min_db)
        self._gamma_db.fill(0.0)
        self._gain.fill(1.0)
        self._min_track.fill(1e-10)
        self._min_update_counter.fill(0)
        self._noise_reset_counter = 0
        self._ola_buf.fill(0)
        self._coherence.fill(1.0)
        self._frames = 0

    def set_fs(self, fs: int) -> None:
        self.fs = int(fs)

    # ================================================================
    # 核心处理
    # ================================================================
    def process(self, per_channel: np.ndarray) -> np.ndarray:
        """处理一帧

        Args:
            per_channel: (N_mics, frame_len) float32 —— 帧长度 = hop_size 或更长

        Returns:
            (N_mics, hop_size) float32 —— 降噪后的帧
        """
        x = np.asarray(per_channel, dtype=np.float32)
        N = self.cfg.num_mics
        if x.ndim == 1:
            x = x.reshape(1, -1)
        n_mics_in = x.shape[0]
        if n_mics_in < N:
            pad = np.zeros((N - n_mics_in, x.shape[1]), dtype=np.float32)
            x = np.concatenate([x, pad], axis=0)
        elif n_mics_in > N:
            x = x[:N]

        # 拼接历史 → win_size
        blk = np.concatenate([self._history, x[:, :self.cfg.hop_size]], axis=1)
        # 加窗 + FFT
        X = np.fft.rfft(blk * self._window[None, :], axis=1).astype(np.complex64)  # (N, F)
        P = np.abs(X) ** 2  # 功率谱 (N, F)

        # ---- 1. 估计噪底 ----
        self._update_noise_ps(P)

        # ---- 2. 后验 SNR ----
        xi_min_lin = 10 ** (self.cfg.xi_min_db / 10.0)
        noise_safe = np.maximum(self._noise_ps, 1e-12)
        self._gamma_db = 10 * np.log10(P / noise_safe + 1e-12)
        gamma_lin = np.maximum(P / noise_safe, xi_min_lin)

        # ---- 3. 决策指导先验 SNR ----
        alpha_prio = self.cfg.alpha_prio
        xi_prev_lin = 10 ** (self._xi_db / 10.0)
        # 先验估计: α * |E[X̂]|²/σ² + (1-α) * max(γ-1, ξ_min)
        # 简化版: ξ_new = α * (G_prev² * γ_prev) + (1-α) * max(γ - 1, ξ_min)
        expected_speech_pow = self._gain ** 2 * P   # 上帧增益下估计的信号功率
        xi_new_lin = (alpha_prio * expected_speech_pow / noise_safe
                      + (1 - alpha_prio) * np.maximum(gamma_lin - 1.0, xi_min_lin))
        xi_new_lin = np.maximum(xi_new_lin, xi_min_lin)
        self._xi_db = 10 * np.log10(xi_new_lin + 1e-12)

        # ---- 4. 计算维纳增益 (过减保护) ----
        beta = self.cfg.beta_spec
        # 改进的维纳: G = ξ / (ξ + β)
        gain = xi_new_lin / (xi_new_lin + beta)
        gain = np.clip(gain, self.cfg.spectral_floor, 1.0).astype(np.float32)

        # ---- 5. 多通道融合 (4麦阵列时增强) ----
        if self.cfg.use_fusion and N >= 2:
            gain = self._apply_mca_gain(gain, X)

        # ---- 6. 应用增益 ----
        Y = X * gain[:, None, :] if False else X * gain   # (N, F) * (N, F)

        # IFFT + OLA
        y_t = np.fft.irfft(Y, n=self.cfg.win_size, axis=1).astype(np.float32)
        self._ola_buf += y_t
        out = self._ola_buf[:, self.cfg.win_size // 2:] / 0.75  # hann 50% 归一

        # OLA 左移
        self._ola_buf[:, :self.cfg.win_size // 2] = self._ola_buf[:, self.cfg.win_size // 2:]
        self._ola_buf[:, self.cfg.win_size // 2:] = 0.0

        # 更新历史 (用于下一帧拼接)
        self._history = blk[:, self.cfg.hop_size:].astype(np.float32)
        self._gain = gain
        self._frames += 1

        return out.astype(np.float32)[:, :self.cfg.hop_size]

    # ================================================================
    # 辅助函数
    # ================================================================
    def _update_noise_ps(self, P: np.ndarray) -> None:
        """最小值追踪 (Minima Tracking) + 平滑噪底估计"""
        alpha = self.cfg.alpha_noise
        N, F = P.shape

        # 慢更新: 正常情况下噪底不会突然升高
        self._noise_ps = np.where(
            P < self._noise_ps,
            0.7 * self._noise_ps + 0.3 * P,       # 快速向下追踪
            alpha * self._noise_ps + (1 - alpha) * P,  # 慢速向上
        )

        # 最小值追踪窗口 (每 400ms)
        self._min_update_counter += 1
        update_interval = max(1, int(0.4 * self.fs / self.cfg.hop_size))
        update_mask = (self._min_update_counter >= update_interval)
        if np.any(update_mask):
            f_idx = np.where(update_mask)[0]
            self._min_track[:, f_idx] = np.minimum(
                self._min_track[:, f_idx], self._noise_ps[:, f_idx])
            self._min_update_counter[update_mask] = 0

        # 定期重置 (兜底: 防止长期运行噪底只升不降)
        self._noise_reset_counter += 1
        reset_interval = int(self.cfg.noise_reset_sec * self.fs / self.cfg.hop_size)
        if self._noise_reset_counter >= reset_interval:
            self._noise_ps = self._min_track.copy()
            self._min_track = np.maximum(self._min_track * 0.5, 1e-10)
            self._noise_reset_counter = 0

    def _apply_mca_gain(self, gain: np.ndarray, X: np.ndarray) -> np.ndarray:
        """多通道相干自适应 (MCA) —— 利用阵列相干性增强降噪

        思路: 高相干频点 (多麦同时有信号) → 语音可能性大, 少衰减
              低相干频点 (各麦独立噪声) → 噪声可能性大, 多衰减
        """
        N, F = X.shape
        # 相干矩阵: C[i,j,f] = |X[i,f]*conj(X[j,f])| / sqrt(P[i,f]*P[j,f])
        # 简化: 计算两两平均相干度 per frequency
        if N == 1:
            return gain
        # 选 ch0 作为参考, 计算与其他通道的相干度
        ref = X[0]
        ref_p = np.abs(ref) ** 2 + 1e-12
        coherence_sum = np.zeros(F, dtype=np.float32)
        for i in range(1, N):
            cross = np.abs(ref * np.conj(X[i])) ** 2
            p_i = np.abs(X[i]) ** 2 + 1e-12
            coherence_sum += (cross / (ref_p * p_i)).astype(np.float32)
        coherence = coherence_sum / (N - 1)   # (F,) 0~1

        # 相干权重: 高相干 (语音) → 保持增益; 低相干 (噪声) → 多衰减 20%
        coherence_weight = 0.3 + 0.7 * coherence   # 0.3~1.0
        mca_gain = gain * coherence_weight[None, :]
        return np.clip(mca_gain, self.cfg.spectral_floor, 1.0).astype(np.float32)

    # ================================================================
    # 状态查询
    # ================================================================
    def status(self) -> dict:
        # 估计整体 SNR
        noise_total = float(np.mean(self._noise_ps)) + 1e-12
        # 近似信号功率 (增益×原始谱上帧)
        return {
            "frames_processed": self._frames,
            "num_mics": self.cfg.num_mics,
            "win_size": self.cfg.win_size,
            "hop_size": self.cfg.hop_size,
            "noise_floor_db": float(10 * np.log10(noise_total)),
            "avg_gain_db": float(10 * np.log10(np.mean(self._gain) + 1e-12)),
        }

    def denoise_mono_wav(self, audio: np.ndarray, fs: int) -> np.ndarray:
        """离线单通道 WAV 降噪 (同步处理)"""
        self.reset()
        self.set_fs(fs)
        self.cfg.num_mics = 1
        N = len(audio)
        h = self.cfg.hop_size
        out_chunks = []
        for i in range(0, N, h):
            chunk = audio[i:i + h]
            if len(chunk) < h:
                chunk = np.concatenate([chunk, np.zeros(h - len(chunk))])
            enhanced = self.process(chunk.reshape(1, -1)).reshape(-1)
            out_chunks.append(enhanced)
        denoised = np.concatenate(out_chunks)[:N]
        return denoised.astype(np.float32)
