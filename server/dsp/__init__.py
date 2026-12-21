"""
DSP 处理链模块: AEC / ANC / AGC / 波形约束 / Pipeline

统一入口:
    from dsp import (
        EchoCanceller,      # AEC 回声消除
        AdaptiveNoiseReducer, # ANC 自适应降噪
        AutomaticGainControl, # AGC 自动增益
        WaveformConstraint,  # 波形约束
        DspPipeline,         # 处理链编排器
    )
"""

from .aec import EchoCanceller
from .anc import AdaptiveNoiseReducer
from .agc import AutomaticGainControl
from .waveform_constraint import WaveformConstraint
from .pipeline import DspPipeline

__all__ = [
    "EchoCanceller",
    "AdaptiveNoiseReducer",
    "AutomaticGainControl",
    "WaveformConstraint",
    "DspPipeline",
]
