"""
DSP 处理链 Pipeline 编排器

将 AEC → ANC → AGC → 波形约束 按需要组合成处理链。

设计思路:
  - 支持 1~N 麦输入 (每通道独立串联, 或多通道融合处理)
  - 每级可单独开关 / 替换实现 / 配置参数
  - 帧级流式处理, 不阻塞主线程
  - 输出统计指标 (SNR 提升、电平变化、谐波情况)

典型处理链 (4麦):
  Mic PCM (4, 1024)
    → [AEC 回声消除]      —— 如果有扬声器参考信号
    → [ANC 自适应降噪]    —— 4麦融合维纳滤波
    → [波束成形 DSB/MVDR] —— 阵列合成单通道
    → [AGC 自动增益]      —— 多频段
    → [波形约束]          —— 峰值/频谱/THD
    → 输出增强单通道

也可以直接在多麦通道上逐通道处理 (不做波束成形):
  Mic PCM (4, 1024)
    → 每通道串联 AEC→ANC→AGC→约束
    → 4 路增强输出
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from .aec import EchoCanceller, AecConfig
from .anc import AdaptiveNoiseReducer, AncConfig
from .agc import AutomaticGainControl, AgcConfig
from .waveform_constraint import WaveformConstraint, ConstraintConfig


@dataclass
class PipelineConfig:
    """Pipeline 配置 (每级可独立开关)"""
    num_mics: int = 4
    fs: int = 48000
    frame_size: int = 1024

    # 每级开关
    enable_aec: bool = False          # AEC 需要扬声器参考信号
    enable_anc: bool = True
    enable_agc: bool = True
    enable_constraint: bool = True
    enable_beamform: bool = False     # 需要阵列几何

    # 子模块配置
    aec: AecConfig = field(default_factory=AecConfig)
    anc: AncConfig = field(default_factory=AncConfig)
    agc: AgcConfig = field(default_factory=AgcConfig)
    constraint: ConstraintConfig = field(default_factory=ConstraintConfig)

    # 波束成形简易配置 (4麦方形阵列)
    beamform_algo: str = "dsb"        # "dsb" | "mvdr"


class DspPipeline:
    """可配置 DSP 处理链

    用法:
        pipe = DspPipeline(num_mics=4, enable_anc=True, enable_agc=True)
        enhanced = pipe.process(mic_frames, ref=speaker_out)
    """

    def __init__(self, config: Optional[PipelineConfig] = None, **kwargs):
        self.cfg = config or PipelineConfig(**kwargs)
        self._init_modules()

    def _init_modules(self) -> None:
        self.fs = self.cfg.fs
        N = self.cfg.num_mics

        if self.cfg.enable_aec:
            self.cfg.aec.num_mics = N
            self.aec = EchoCanceller(self.cfg.aec)
            self.aec.set_fs(self.fs)
        else:
            self.aec = None

        if self.cfg.enable_anc:
            self.cfg.anc.num_mics = N
            self.anc = AdaptiveNoiseReducer(self.cfg.anc)
            self.anc.set_fs(self.fs)
        else:
            self.anc = None

        if self.cfg.enable_agc:
            self.cfg.agc.fs = self.fs
            self.agc = AutomaticGainControl(self.cfg.agc)
            self.agc.set_fs(self.fs)
        else:
            self.agc = None

        if self.cfg.enable_constraint:
            self.constraint = WaveformConstraint(self.cfg.constraint)
            self.constraint.set_fs(self.fs)
        else:
            self.constraint = None

        if self.cfg.enable_beamform:
            from core.square4 import Square4Processor
            self.beamform = Square4Processor(fs=self.fs)
        else:
            self.beamform = None

        # 统计
        self._frames = 0
        self._input_rms_db = -90.0
        self._output_rms_db = -90.0
        self._last_snr_db = 0.0

    def reset(self) -> None:
        for m in (self.aec, self.anc, self.agc, self.constraint, self.beamform):
            if m is not None and hasattr(m, "reset"):
                try:
                    m.reset()
                except Exception:
                    pass
        self._frames = 0
        self._input_rms_db = -90.0
        self._output_rms_db = -90.0
        self._last_snr_db = 0.0

    def process(self, mic_frames: np.ndarray,
                ref: Optional[np.ndarray] = None) -> np.ndarray:
        """处理一帧

        Args:
            mic_frames: (N, frame_size) float32 或 一维单通道
            ref: (frame_size,) float32 扬声器参考信号 (仅 AEC 需要)

        Returns:
            与 mic_frames 同形状的 float32
        """
        x = np.ascontiguousarray(mic_frames, dtype=np.float32)
        if x.ndim == 1:
            x = x.reshape(1, -1)

        # 输入电平统计
        self._input_rms_db = float(20 * np.log10(
            np.sqrt(np.mean(x ** 2) + 1e-12) + 1e-9))

        # Stage 1: AEC (回声消除)
        if self.aec is not None and ref is not None:
            x = self.aec.process(x, ref.astype(np.float32))

        # Stage 2: ANC (自适应降噪)
        if self.anc is not None:
            x = self.anc.process(x)

        # Stage 3: 波束成形 (可选, 多麦→单麦)
        if self.beamform is not None:
            # Square4Processor 返回的是每帧增强输出
            mono_out = self.beamform.ingest_frame(x)
            if mono_out.size > 0 and self.agc is None and self.constraint is None:
                # 直接输出单通道
                self._frames += 1
                self._output_rms_db = float(20 * np.log10(
                    np.sqrt(np.mean(mono_out ** 2) + 1e-12) + 1e-9))
                return mono_out
            elif mono_out.size > 0:
                x = mono_out.reshape(1, -1)

        # 如果当前是 1 通道波束成形输出, 走单通道后处理链
        if self.agc is not None:
            if x.ndim == 2 and x.shape[0] == 1:
                agc_out = self.agc.process(x[0])
                x = agc_out.reshape(1, -1)
            elif x.ndim == 2 and x.shape[0] > 1:
                # 多通道 AGC 独立处理
                for c in range(x.shape[0]):
                    x[c] = self.agc.process(x[c])
            else:
                x = self.agc.process(x).reshape(1, -1)

        if self.constraint is not None:
            if x.ndim == 2 and x.shape[0] >= 1:
                for c in range(x.shape[0]):
                    x[c] = self.constraint.process(x[c])
            else:
                x = self.constraint.process(x).reshape(1, -1)

        self._frames += 1
        self._output_rms_db = float(20 * np.log10(
            np.sqrt(np.mean(x ** 2) + 1e-12) + 1e-9))

        return x

    def process_mono(self, audio: np.ndarray,
                     ref: Optional[np.ndarray] = None) -> np.ndarray:
        """单通道便捷入口 (用于离线文件)"""
        x = np.ascontiguousarray(audio, dtype=np.float32)
        h = self.cfg.frame_size
        N = len(x)
        out_chunks = []

        # 需要 ref 的话, 对齐长度
        ref_seg = None
        if ref is not None:
            ref_full = np.ascontiguousarray(ref, dtype=np.float32)

        for i in range(0, N, h):
            chunk = x[i:i + h]
            if len(chunk) < h:
                chunk = np.concatenate([chunk, np.zeros(h - len(chunk))])
            if ref is not None:
                ri = i
                if ri + h <= len(ref_full):
                    ref_seg = ref_full[ri:ri + h]
                else:
                    ref_seg = np.zeros(h, dtype=np.float32)
            else:
                ref_seg = None
            out = self.process(chunk.reshape(1, -1), ref=ref_seg).reshape(-1)
            out_chunks.append(out)

        result = np.concatenate(out_chunks)[:N].astype(np.float32)
        return result

    def status(self) -> dict:
        stages = {
            "aec": self.aec.status() if self.aec else None,
            "anc": self.anc.status() if self.anc else None,
            "agc": self.agc.status() if self.agc else None,
            "constraint": self.constraint.status() if self.constraint else None,
            "beamform": self.beamform.snapshot() if self.beamform else None,
        }
        return {
            "frames_processed": self._frames,
            "num_mics": self.cfg.num_mics,
            "fs": self.fs,
            "input_rms_db": round(self._input_rms_db, 1),
            "output_rms_db": round(self._output_rms_db, 1),
            "level_delta_db": round(self._output_rms_db - self._input_rms_db, 1),
            "stages": stages,
        }
