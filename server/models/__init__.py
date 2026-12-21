"""
models: 深度学习模型封装 (惰性加载, 后台线程推理)

- noise_suppressor    DFSMN 语音降噪
- audio_classifier    AudioMAE/SHU 音频事件分类
- bird_detector       BirdNET 鸟叫检测
- speaker_recognizer  CAM++ 说话人身份识别
- asr_recognizer      Qwen3-ASR 实时/离线语音转写
- voice_vad           Silero VAD 人声检测
"""

from .noise_suppressor import NoiseSuppressor
from .audio_classifier import AudioClassifier
from .bird_detector import BirdDetector
from .speaker_recognizer import SpeakerRecognizer
from .voice_vad import VoiceVAD

__all__ = [
    "NoiseSuppressor",
    "AudioClassifier",
    "BirdDetector",
    "SpeakerRecognizer",
    "VoiceVAD",
]
