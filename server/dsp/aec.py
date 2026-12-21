"""
AEC 回声消除模块 (NLMS 自适应滤波)

原理:
  扬声器播放的参考信号 r(n) 通过声学路径 h (房间脉冲响应) 到达麦克风,
  形成回声 d(n) = h * r(n)。NLMS 自适应滤波器估计 h, 输出 y(n) = w * r(n),
  从麦克风信号 e(n) 中减去 y(n) 得到近端语音 s(n) = e(n) - y(n)。

  NLMS 更新公式:
    μ(n) = μ0 / (‖r(n)‖² + δ)           —— 归一化步长
    w(n+1) = w(n) + μ(n) * e(n) * r(n)*   —— 共轭 (实数即直接乘)

频域块处理 (块长 B=256):
  - 输入/参考均做 50% 重叠
  - FFT → 频域自适应 → IFFT → OLA 合成
  - 复杂度从 O(L*N) 降到 O(L*log N), L 是滤波器长度

适用于 4 麦阵列:
  - 每路麦克风独立一套 NLMS (共享参考)
  - 或用波束成形后的单通道做 AEC (更省算力)
"""

from __future__ import annotations

import numpy as np
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class AecConfig:
    """AEC 配置"""
    filter_len: int = 2048          # 自适应滤波器长度 (抽头数), 覆盖 ~42ms @ 48kHz
    block_size: int = 256           # 频域块大小
    step_size: float = 0.25         # NLMS 步长 μ0, 0.1~0.5
    epsilon: float = 1e-6           # 归一化分母正则
    leakage: float = 0.0001         # 泄漏因子 (防止发散)
    min_ref_power: float = 1e-8     # 参考信号功率低于此值暂停更新
    num_mics: int = 4               # 并行处理的麦克风数


class EchoCanceller:
    """频域块 NLMS 回声消除器

    用法:
        aec = EchoCanceller(filter_len=2048, num_mics=4)
        # 每帧调用 (mic_samples: (4, B) float32, ref_samples: (B,) float32)
        clean = aec.process(mic_samples, ref_samples)
    """

    def __init__(self, config: Optional[AecConfig] = None, **kwargs):
        self.cfg = config or AecConfig(**kwargs)
        self.fs = 48000
        self._init_state()

    def _init_state(self) -> None:
        L = self.cfg.filter_len
        B = self.cfg.block_size
        nfft = 1
        while nfft < B * 2:
            nfft *= 2
        self.nfft = nfft
        self.B = B

        N = self.cfg.num_mics
        # 频域滤波器权重: (N, nfft) complex64 —— 每个频点一个复数增益
        self.W = np.zeros((N, nfft), dtype=np.complex64)
        # 参考信号 FFT 缓存 (环形, 用于计算功率谱)
        self._ref_buf = np.zeros(nfft, dtype=np.float32)
        # 麦克风历史缓冲 (OLA)
        self._mic_history = np.zeros((N, nfft - B), dtype=np.float32)
        self._ref_history = np.zeros(nfft - B, dtype=np.float32)
        # 输出合成缓冲
        self._out_ola = np.zeros((N, nfft), dtype=np.float32)

        self._window = np.hanning(nfft).astype(np.float32)
        self._frames = 0

    def reset(self) -> None:
        self.W.fill(0)
        self._ref_buf.fill(0)
        self._mic_history.fill(0)
        self._ref_history.fill(0)
        self._out_ola.fill(0)
        self._frames = 0

    def set_fs(self, fs: int) -> None:
        self.fs = int(fs)

    def process(self, mic_samples: np.ndarray, ref_samples: np.ndarray) -> np.ndarray:
        """处理一帧

        Args:
            mic_samples: (N_mics, B) float32 —— 当前帧麦克风采样
            ref_samples: (B,) float32 —— 当前帧扬声器参考信号

        Returns:
            (N_mics, B) float32 —— 回声消除后的近端语音
        """
        x = np.asarray(mic_samples, dtype=np.float32)
        r = np.asarray(ref_samples, dtype=np.float32)

        N = self.cfg.num_mics
        B = self.B
        nfft = self.nfft

        if x.ndim == 1:
            x = x.reshape(1, -1)
        n_mics_in = x.shape[0]
        if n_mics_in < N:
            pad = np.zeros((N - n_mics_in, x.shape[1]), dtype=np.float32)
            x = np.concatenate([x, pad], axis=0)
        elif n_mics_in > N:
            x = x[:N]

        # 拼接历史 + 当前帧
        mic_blk = np.concatenate([self._mic_history, x[:, :B]], axis=1)   # (N, nfft)
        ref_blk = np.concatenate([self._ref_history, r[:B]], axis=0)     # (nfft,)

        # 加窗 + FFT
        X = np.fft.rfft(mic_blk * self._window[None, :], axis=1)   # (N, nfft//2+1) complex64
        R = np.fft.rfft(ref_blk * self._window)                     # (nfft//2+1,) complex64

        # ---- 频域自适应 ----
        # 回声估计: Y = W * R (逐频点乘)
        Y = self.W * R[None, :]                      # (N, F) complex64
        # 近端语音 (复谱): E = X - Y
        E = X - Y
        # IFFT + 去窗 → 时域近端语音
        e_t = np.fft.irfft(E, n=nfft, axis=1).astype(np.float32)

        # ---- NLMS 更新 ----
        # 参考信号功率谱 (频域): P = |R|^2
        P = (np.abs(R) ** 2).astype(np.float32)
        # 门控: 参考功率太低时不更新 (近端只有噪声, 更新会发散)
        ref_total_power = float(np.sum(P)) / nfft
        if ref_total_power > self.cfg.min_ref_power:
            mu = self.cfg.step_size / (P + self.cfg.epsilon)   # (F,) 频变步长
            # W_new = (1-λ) * W + μ * conj(R) * E
            self.W = ((1 - self.cfg.leakage) * self.W
                      + mu[None, :] * np.conj(R)[None, :] * E).astype(np.complex64)

        # ---- OLA 合成 (取后半段作为本帧输出) ----
        # e_t 前 nfft-B 与 _out_ola 重叠, 加 hann^2 补偿
        self._out_ola += e_t
        out = self._out_ola[:, B:] / 0.75   # hann 50% 重叠后补偿 0.75
        out = out.astype(np.float32)

        # 左移准备下一帧
        self._out_ola[:, :B] = self._out_ola[:, B:]
        self._out_ola[:, B:] = 0.0

        # 更新历史缓冲 (用于下一帧拼接)
        self._mic_history = mic_blk[:, B:].astype(np.float32)
        self._ref_history = ref_blk[B:].astype(np.float32)

        self._frames += 1
        return out[:, :B]

    def process_scalar(self, mic_scalar: np.ndarray, ref_scalar: np.ndarray) -> np.ndarray:
        """单通道便捷入口"""
        return self.process(mic_scalar.reshape(1, -1), ref_scalar).reshape(-1)

    @property
    def wavfile_filter_impulse(self) -> np.ndarray:
        """导出当前自适应滤波器时域脉冲响应 (用于分析)"""
        h = np.fft.irfft(self.W[0], n=self.nfft).astype(np.float32)
        return h[:self.cfg.filter_len]

    def status(self) -> dict:
        return {
            "filter_len": self.cfg.filter_len,
            "block_size": self.B,
            "step_size": self.cfg.step_size,
            "leakage": self.cfg.leakage,
            "frames_processed": self._frames,
            "filter_power_db": float(10 * np.log10(
                np.mean(np.abs(self.W) ** 2) + 1e-12)),
        }
