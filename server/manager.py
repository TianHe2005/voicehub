#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
会话编排器: 协调 TCP 客户端 + 声源定位 + WebSocket 广播

职责:
  1. 管理 ESP32 连接生命周期 (连接/断开/重连)
  2. 每收到一帧 PCM -> 喂给 SoundLocalizer -> 得到 DOA 结果
  3. 把结果 (限频 ~20Hz) 广播给所有已连接的 WebSocket 前端
  4. 维护连接状态、统计信息供 REST 查询
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import threading
import wave
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Optional

# 兼容 `python main.py` 与 `python -m server.main` 两种启动方式
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np
from core.localizer import SoundLocalizer, DoaResult
import core.localizer7 as localizer7
from core.localizer7 import SoundLocalizer7, DoaResult7
from core.beamformer import Beamformer7
from core.square4 import Square4Processor
from comm.tcp_client import MicTcpClient, FrameMeta, StreamInfo, scan_devices, DEFAULT_PORT
from models.audio_classifier import AudioClassifier
from models.bird_detector import BirdDetector
from models.speaker_recognizer import SpeakerRecognizer
from models.noise_suppressor import NoiseSuppressor
from models.asr_recognizer import AsrRecognizer, normalize_language
from db.speaker_db import SpeakerDB
from tracker.speaker_tracker import SpeakerTracker

# 新 DSP 处理链 (AEC/ANC/AGC/波形约束) —— 可选, 默认关闭
try:
    from dsp import (DspPipeline, PipelineConfig, AecConfig, AncConfig,
                     AgcConfig, ConstraintConfig)
    _DSP_AVAILABLE = True
except Exception:
    _DSP_AVAILABLE = False

# 录制文件目录
RECORDINGS_DIR = Path(__file__).resolve().parent / "recordings"


class SessionManager:
    """单例会话管理器 (FastAPI app.state 共享)"""

    def __init__(self):
        self._client: Optional[MicTcpClient] = None
        self._localizer: Optional[SoundLocalizer] = None
        self._lock = threading.Lock()

        # 连接参数
        self.host = ""
        self.port = DEFAULT_PORT
        self.transport = "tcp"      # "tcp" | "usb"
        self.serial_port = ""       # usb 模式下的 COM 口, 如 COM5
        self.win_frames = 4
        self.vad_db = 4.0
        self.invert = False
        self.voice_vad_enabled = True   # 人声 VAD 运行时开关 (缓存, connect 时同步给 localizer)

        # 状态
        self.state = "idle"        # idle|connecting|connected|streaming|error|closed
        self.status_msg = ""
        self.stream_info: Optional[StreamInfo] = None

        # 统计
        self.frames = 0
        self.lost = 0
        self.bytes_pcm = 0
        self.t0 = 0.0
        self._last_result: Optional[DoaResult] = None
        self._last_ts = 0.0

        # ---- 下行定位角度推给 ESP32 步进电机 (节流) ----
        self._last_az_push = 999.0        # 上次推送的角度 (初始化用哨兵值)
        self._last_az_push_ts = 0.0       # 上次推送时间
        self.az_push_min_delta = 2.0      # 角度变化小于此值不推
        self.az_push_min_interval = 0.2   # 推送最小间隔秒

        # -------------------- 7麦定位 (6+1 圆阵, 与 4 麦路径完全独立) --------------------
        self._client7: Optional[MicTcpClient] = None
        self._localizer7: Optional[SoundLocalizer7] = None
        self._beamformer7: Optional[Beamformer7] = None   # 波束成形器 (DOA 扫描 + 指定角度增强)
        self._lock7 = threading.Lock()
        self.host7 = ""
        self.port7 = DEFAULT_PORT
        self.transport7 = "tcp"     # "tcp" | "usb"
        self.serial_port7 = ""      # usb 模式下的 COM 口
        self.win_frames7 = 6
        self.vad_db7 = 2.0
        self.invert7 = False
        self.state7 = "idle"     # idle|connecting|connected|streaming|error|closed
        self.status_msg7 = ""
        self.stream_info7: Optional[StreamInfo] = None
        self.frames7 = 0
        self.lost7 = 0
        self.bytes_pcm7 = 0
        self.t07 = 0.0
        self._last_result7: Optional[DoaResult7] = None
        self._last_ts7 = 0.0

        # -------------------- 方形 4 麦阵列 (40mm 间距 / 50mm 板, 竖直贴墙) --------------------
        # 复用 4 麦 TCP 流: 波束约束 + 人声增强 + 谱减降噪 + 远场 AGC
        # 默认关闭, 未打开该页面时不产生额外 CPU 开销
        self._sq4: Square4Processor = Square4Processor(fs=48000)
        self.sq4_enabled = False
        self._last_sq4_ts = 0.0

        # 录制状态
        self.recording = False
        self._rec_lock = threading.Lock()
        self._rec_wav = None          # wave.Wave_write
        self._rec_filename = ""       # 当前录制文件名
        self._rec_start = 0.0
        self._rec_bytes = 0           # 已写入字节数

        # 4 麦独立录制状态 (4 个单声道 WAV, 帧级同步, 不做下混)
        self.multi_recording = False
        self._multi_lock = threading.Lock()
        self._multi_wavs: list = []        # [wave.Wave_write] x4
        self._multi_filenames: list = []   # [str] x4
        self._multi_start = 0.0
        self._multi_bytes = [0, 0, 0, 0]   # 每路已写入字节数
        self._multi_prefix = ""            # 公共前缀 (rec4_<时间戳>)

        # 录制落盘缓冲: TCP 线程只做 numpy 转换+入缓冲, 由独立线程定期写盘。
        # 避免磁盘 I/O (杀软扫描持续增长的 wav 等) 卡住 TCP 接收线程,
        # 进而导致定位雷达停帧、录制计时从 7s 直接跳到 12s。
        self._rec_pending = bytearray()
        self._multi_pending: list = []
        self._rec_writer_wake = threading.Event()
        self._rec_io_lock = threading.Lock()      # 串行化 wav 写/关
        self._multi_io_lock = threading.Lock()
        self._rec_writer_thread = threading.Thread(
            target=self._rec_writer_loop, name="rec-writer", daemon=True)
        self._rec_writer_thread.start()

        # WebSocket 客户端集合 (asyncio Queue 或直接 send)
        self._ws_clients: set = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # -------------------- 音频分类器 --------------------
        self.classifier = AudioClassifier()
        self.classifier_enabled = False
        self.classifier_interval = 2.0
        self._classifier_thread: Optional[threading.Thread] = None
        self._classifier_stop = threading.Event()
        self._last_classify: dict = {
            "ok": False, "msg": "未开始推理", "results": [],
            "duration": 0.0, "infer_ms": 0.0, "ts": 0.0,
        }

        # -------------------- 鸟叫检测门控 (BirdNET) --------------------
        # 开启后只有检测到鸟叫才输出方位 (前端雷达/电机), 其余声音一律屏蔽
        self.bird_detector = BirdDetector()
        self.bird_enabled = False
        self.bird_threshold = 0.25          # 鸟叫置信度阈值
        self.bird_interval = 1.0            # 检测间隔 (秒)
        self.bird_hangover = 4.0            # 命中后保持定位门控的秒数
        self._bird_thread: Optional[threading.Thread] = None
        self._bird_stop = threading.Event()
        self._bird_gate_active = False      # 当前是否允许输出定位
        self._bird_last_hit_ts = 0.0        # 上次命中鸟叫的时间
        self._last_bird: dict = {
            "ok": False, "msg": "未开始检测", "bird_score": 0.0,
            "species": "", "scientific": "", "top": [],
            "infer_ms": 0.0, "duration": 0.0, "ts": 0.0,
        }

        # -------------------- 说话人识别 --------------------
        self.recognizer = SpeakerRecognizer()
        self.speaker_enabled = False           # 是否启用说话人识别
        self.speaker_interval = 2.0            # 轮询间隔
        self.speaker_threshold = 0.31          # 判定阈值
        self._speaker_thread: Optional[threading.Thread] = None
        self._speaker_stop = threading.Event()
        self._last_recognize: dict = {
            "ok": False, "msg": "未开始", "speaker_id": None,
            "speaker_name": "", "score": 0.0,
            "all_scores": [], "infer_ms": 0,
            "duration": 0, "ts": 0,
        }

        # -------------------- MySQL 数据库 --------------------
        self.db = SpeakerDB()
        self._db_connected = False
        self._db_err = ""

        # -------------------- 会话管理 --------------------
        self.session_id: Optional[str] = None
        self.session_start: float = 0.0

        # -------------------- 语音识别 (ASR) --------------------
        self.asr = AsrRecognizer()
        self.asr_enabled = False           # 是否启用实时转写
        self.asr_interval = 3.0            # 实时转写轮询间隔
        self.asr_language = ""             # ""=自动 / "Chinese" / "English"
        self._asr_thread: Optional[threading.Thread] = None
        self._asr_stop = threading.Event()
        self._asr_prev_text = ""           # 用于增量文本去重
        self._last_asr: dict = {
            "ok": False, "msg": "未开始", "text": "", "new_text": "",
            "language": "", "duration": 0.0, "infer_ms": 0.0, "ts": 0.0,
        }

        # -------------------- 降噪 / 工作流 --------------------
        self.suppressor = NoiseSuppressor()
        # 工作流模式: 'off' / 'sequential' (先降噪) / 'parallel' (并行)
        self.denoise_mode = "off"
        self.denoise_enabled = False        # 降噪是否开启 (mode != 'off')
        # sequential 模式下, 降噪输出回调把降噪音频喂给分类器/识别器
        self.suppressor.set_on_denoised(self._on_denoised)

        # -------------------- 多说话人跟踪器 (增强定位) --------------------
        # 方位聚类成槽位 + CAM++ 声纹身份映射; modelscope 不可用时退化为纯方位
        self.tracker = SpeakerTracker(self.recognizer, self.db)
        self.tracker._on_calib_done = self._on_calib_done

        # -------------------- DSP 处理链 (AEC / ANC / AGC / 波形约束) --------------------
        # 默认关闭, 不影响现有功能; 通过 configure_dsp() 动态开启
        self.dsp_available = _DSP_AVAILABLE
        self._dsp_pipeline = None
        self.dsp_enabled = False
        self.dsp_cfg = {
            "enable_aec": False, "enable_anc": False,
            "enable_agc": False, "enable_constraint": False,
            "enable_beamform": False,
        }

    # -------------------- DSP 处理链管理 --------------------
    def configure_dsp(self, enabled: Optional[bool] = None,
                      **stage_cfg) -> dict:
        """配置 DSP 处理链

        enabled: 总开关 (None = 保持当前)
        stage_cfg: 可选, 各阶段开关如 enable_aec=True, enable_agc=True 等
        """
        if not self.dsp_available:
            return {"ok": False, "msg": "DSP 模块不可用 (需 numpy)",
                    "dsp_available": False}

        if enabled is not None:
            self.dsp_enabled = bool(enabled)
        for k, v in stage_cfg.items():
            if k in self.dsp_cfg and v is not None:
                self.dsp_cfg[k] = bool(v)

        if self.dsp_enabled:
            num_mics = 4
            stream_fs = 48000
            if self.stream_info is not None and self.stream_info.sample_rate:
                stream_fs = self.stream_info.sample_rate
            pcfg = PipelineConfig(
                num_mics=num_mics,
                fs=stream_fs,
                frame_size=1024,
                enable_aec=self.dsp_cfg["enable_aec"],
                enable_anc=self.dsp_cfg["enable_anc"],
                enable_agc=self.dsp_cfg["enable_agc"],
                enable_constraint=self.dsp_cfg["enable_constraint"],
                enable_beamform=self.dsp_cfg["enable_beamform"],
            )
            self._dsp_pipeline = DspPipeline(pcfg)
        else:
            if self._dsp_pipeline is not None:
                try:
                    self._dsp_pipeline.reset()
                except Exception:
                    pass
            self._dsp_pipeline = None

        return {
            "ok": True, "dsp_available": self.dsp_available,
            "enabled": self.dsp_enabled, "config": dict(self.dsp_cfg),
        }

    def dsp_status(self) -> dict:
        if self._dsp_pipeline is not None:
            return self._dsp_pipeline.status()
        return {"enabled": False, "dsp_available": self.dsp_available}

    # -------------------- WebSocket 管理 --------------------
    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def add_ws(self, ws) -> None:
        self._ws_clients.add(ws)

    def remove_ws(self, ws) -> None:
        self._ws_clients.discard(ws)

    # -------------------- 连接控制 --------------------
    def connect(self, host: str, port: int = DEFAULT_PORT,
                win_frames: int = 4, vad_db: float = 4.0,
                invert: bool = False,
                transport: str = "tcp", serial_port: str = "",
                baudrate: int = 115200) -> dict:
        with self._lock:
            if self._client and self._client.running:
                return {"ok": False, "msg": "已有活跃连接, 请先断开"}
            if transport in ("usb", "serial") and not serial_port:
                return {"ok": False, "msg": "串口模式需要指定串口 (如 COM5)"}
            self.host = host
            self.port = port
            self.transport = transport
            self.serial_port = serial_port
            self.win_frames = win_frames
            self.vad_db = vad_db
            self.invert = invert

            self._localizer = SoundLocalizer(
                win_frames=win_frames, vad_db=vad_db, invert=invert)
            # 同步缓存的人声 VAD 开关到新 localizer
            self._localizer.set_voice_vad_enabled(self.voice_vad_enabled)
            # 鸟叫门控在重连后继续生效: 清空旧音频并重启检测线程
            self._bird_gate_active = False
            if self.bird_enabled:
                self.bird_detector.clear_buffer()
                self._start_bird_thread()
            if transport in ("usb", "serial"):
                # 串口: ESP32 原生 USB 虚拟串口 (固件 usb_mic4.c) 或
                # 外接 USB 转串口桥 CH340/CH343/CH350 (固件 mic_stream_uart.c)
                from usb_serial_client import MicUsbSerialClient
                self._client = MicUsbSerialClient(
                    port=serial_port, baudrate=baudrate,
                    on_frame=self._on_frame,
                    on_status=self._on_status,
                )
            else:
                self._client = MicTcpClient(
                    host=host, port=port,
                    on_frame=self._on_frame,
                    on_status=self._on_status,
                )
            self.stream_info = None
            self.frames = 0
            self.lost = 0
            self.bytes_pcm = 0
            self.t0 = time.time()
            self._last_result = None
            self._client.start()
            if transport in ("usb", "serial"):
                return {"ok": True, "msg": f"正在打开串口 {serial_port} @ {baudrate}"}
            return {"ok": True, "msg": f"正在连接 {host}:{port}"}

    def disconnect(self) -> dict:
        with self._lock:
            # 断开前停止分类器和说话人识别线程
            try:
                self._stop_classifier_thread()
                self.classifier.clear_buffer()
                self.classifier_enabled = False
            except Exception:
                pass
            try:
                self._stop_speaker_thread()
                self.recognizer.clear_buffer()
                self.speaker_enabled = False
            except Exception:
                pass
            try:
                self._stop_bird_thread()
                self.bird_detector.clear_buffer()
                self._bird_gate_active = False
            except Exception:
                pass
            try:
                self._stop_asr_thread()
                self.asr.clear_buffer()
                self.asr_enabled = False
                self._asr_prev_text = ""
            except Exception:
                pass
            try:
                self.suppressor.stop_worker()
                self.denoise_enabled = False
                self.denoise_mode = "off"
            except Exception:
                pass
            try:
                self.tracker.stop()
            except Exception:
                pass
            # 断开前停止录制, 防止 WAV 文件损坏
            if self.recording:
                self.stop_recording()
            if self.multi_recording:
                self.stop_multi_recording()
            if self._client:
                self._client.stop()
                self._client = None
            self.state = "idle"
            self.status_msg = "已断开"
            return {"ok": True, "msg": "已断开"}

    def rescan(self, port: int = DEFAULT_PORT) -> dict:
        """同步扫描设备 (阻塞, 前端应异步调用)"""
        hits = scan_devices(port=port)
        return {"ok": True, "devices": hits, "port": port}

    def set_vad_db(self, db: float) -> dict:
        """实时调整 VAD 阈值 (连接后也可调)"""
        self.vad_db = float(db)
        if self._localizer:
            self._localizer.set_vad_db(float(db))
        return {"ok": True, "vad_db": self.vad_db}

    def set_voice_vad_enabled(self, enabled: bool) -> dict:
        """运行时开关人声 VAD (Silero)

        关闭后定位门控退化为能量 VAD: 任何响声(拍手/键盘/电视/人声)都会触发定位。
        开启后仅人声触发定位 (用于降噪/识别前置门控时推荐开启)。
        """
        en = bool(enabled)
        self.voice_vad_enabled = en    # 缓存, 未连接时也能记住, 连接时同步给 localizer
        if self._localizer:
            self._localizer.set_voice_vad_enabled(en)
        return {"ok": True, "voice_vad_enabled": en}

    # -------------------- 7麦定位连接控制 (与 4 麦路径互不影响) --------------------
    def connect7(self, host: str, port: int = DEFAULT_PORT,
                 win_frames: int = 6, vad_db: float = 2.0,
                 invert: bool = False,
                 transport: str = "tcp", serial_port: str = "",
                 baudrate: int = 115200) -> dict:
        """连接 6+1 圆阵 7 麦设备 (8ch/48kHz/16bit/每帧1024样本)

        transport="tcp": WiFi/TCP (s3_7mic_wifi)
        transport="usb": ESP32-S3 原生 USB 虚拟串口 (s3_7mic_usb), 波特率忽略
        """
        with self._lock7:
            if self._client7 and self._client7.running:
                return {"ok": False, "msg": "7麦定位已有活跃连接, 请先断开"}
            if transport in ("usb", "serial") and not serial_port:
                return {"ok": False, "msg": "USB 模式需要指定串口 (如 COM5)"}
            self.host7 = host
            self.port7 = port
            self.transport7 = transport
            self.serial_port7 = serial_port
            self.win_frames7 = win_frames
            self.vad_db7 = vad_db
            self.invert7 = invert

            self._localizer7 = SoundLocalizer7(
                win_frames=win_frames, vad_db=vad_db, invert=invert)
            # 波束成形器: 默认频点半径 = localizer7.R7 = 0.042m, 默认 MVDR
            self._beamformer7 = Beamformer7(
                radius_m=localizer7.R7, fs=localizer7.FS7,
                win_frames=2, hop_frames=1, algo="mvdr",
            )
            if transport in ("usb", "serial"):
                # 原生 USB 虚拟串口: 与 WiFi 版帧协议一致, 仅传输层不同
                from usb_serial_client import MicUsbSerialClient
                self._client7 = MicUsbSerialClient(
                    port=serial_port, baudrate=baudrate,
                    on_frame=self._on_frame7,
                    on_status=self._on_status7,
                    channels=8, frame_samples=1024,
                    bits=0,   # 自适应: 接受固件声明的 bits (本 USB 固件为 16)
                )
            else:
                self._client7 = MicTcpClient(
                    host=host, port=port,
                    on_frame=self._on_frame7,
                    on_status=self._on_status7,
                    channels=8, frame_samples=1024,
                    bits=0,   # 自适应: 接受固件声明的 bits (16 或 24)
                )
            self.stream_info7 = None
            self.frames7 = 0
            self.lost7 = 0
            self.bytes_pcm7 = 0
            self.t07 = time.time()
            self._last_result7 = None
            self._client7.start()
            if transport in ("usb", "serial"):
                return {"ok": True, "msg": f"正在打开 7麦 USB 串口 {serial_port}"}
            return {"ok": True, "msg": f"正在连接 7麦设备 {host}:{port}"}

    def disconnect7(self) -> dict:
        with self._lock7:
            if self._localizer7:
                try:
                    self._localizer7.stop()
                except Exception:
                    pass
            self._beamformer7 = None
            if self._client7:
                self._client7.stop()
                self._client7 = None
            self.state7 = "idle"
            self.status_msg7 = "已断开"
            return {"ok": True, "msg": "7麦定位已断开"}

    def set_vad_db7(self, db: float) -> dict:
        """实时调整 7 麦 VAD 阈值"""
        self.vad_db7 = float(db)
        if self._localizer7:
            self._localizer7.set_vad_db(float(db))
        return {"ok": True, "vad_db": self.vad_db7}

    # -------------------- 7麦波束成形接口 --------------------
    def beamform7(self, az_deg: float, algo: str = "mvdr") -> dict:
        """指定角度做波束成形, 返回增强音频时域样本 + 频谱 + 统计"""
        bf = self._beamformer7
        if bf is None:
            return {"ok": False, "msg": "7麦波束成形未初始化"}
        if self.state7 not in ("streaming", "connected"):
            return {"ok": False, "msg": "未连接 7麦设备"}
        try:
            r = bf.beamform(az_deg=float(az_deg), algo=algo)
            # 基础统计
            peak = float(np.max(np.abs(r.mono))) if r.mono.size else 0.0
            rms = float(np.sqrt(np.mean(r.mono ** 2))) if r.mono.size else 0.0
            return {
                "ok": True,
                "az_deg": r.steer_angle_deg,
                "algorithm": r.algorithm,
                "peak": round(peak, 4),
                "rms": round(rms, 5),
                "cov_ready": bf.covariance_ready,
                "samples": int(r.mono.size),
                "n_freqs": int(r.spectrum_db.size),
                "mono": r.mono,              # float32 array, 调用方可写 WAV
                "spectrum_db": r.spectrum_db,  # float32
            }
        except Exception as e:
            return {"ok": False, "msg": f"波束成形失败: {e}"}

    def scan7(self, n_az: int = 60, algo: str = "mvdr") -> dict:
        """全角 0~360° 扫一圈, 返回各角度能量 + 最强角度

        用于实时 DOA 兜底 (比 GCC-PHAT 对宽带目标更鲁棒),
        也能画出角度-能量热力图。
        """
        bf = self._beamformer7
        if bf is None:
            return {"ok": False, "msg": "7麦波束成形未初始化"}
        if self.state7 not in ("streaming", "connected"):
            return {"ok": False, "msg": "未连接 7麦设备"}
        try:
            energy, peak_az = bf.scan_spectrum(n_az=n_az, algo=algo)
            # 归一化到 dB
            e_db = 20 * np.log10(energy / (np.max(energy) + 1e-12) + 1e-6)
            azs = np.linspace(0, 360.0, n_az, endpoint=False)
            peak_idx = int(np.argmax(energy))
            return {
                "ok": True,
                "peak_az_deg": float(peak_az),
                "peak_idx": peak_idx,
                "peak_db": float(e_db[peak_idx]),
                "energy_norm_db": e_db,    # shape (n_az,)
                "angles": azs.astype(np.float32),
                "algo": algo,
                "cov_ready": bf.covariance_ready,
            }
        except Exception as e:
            return {"ok": False, "msg": f"扫角失败: {e}"}

    def save_beamform_wav7(self, az_deg: float, algo: str = "mvdr",
                           prefix: str = "bf7") -> dict:
        """把指定角度的增强音频写成 WAV 返回文件名 (recordings/ 目录)"""
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        r = self.beamform7(az_deg=az_deg, algo=algo)
        if not r.get("ok"):
            return r
        try:
            import wave
            name = f"{prefix}_{int(az_deg)}deg_{algo}_" + \
                   datetime.now().strftime("%Y%m%d_%H%M%S") + ".wav"
            path = RECORDINGS_DIR / name
            w = wave.open(str(path), "wb")
            w.setnchannels(1)
            w.setsampwidth(2)              # int16
            w.setframerate(localizer7.FS7)
            mono = np.clip(r["mono"], -1.0, 1.0)
            pcm = (mono * 32767.0).astype("<i2").tobytes()
            w.writeframes(pcm)
            w.close()
            return {
                "ok": True,
                "filename": name,
                "path": str(path),
                "duration_s": round(len(mono) / localizer7.FS7, 3),
                "az_deg": az_deg,
                "algo": algo,
            }
        except Exception as e:
            return {"ok": False, "msg": f"写 WAV 失败: {e}"}

    def status7(self) -> dict:
        """7麦定位独立状态 (REST 查询)"""
        bf = self._beamformer7
        return _clean_numpy({
            "state": self.state7,
            "msg": self.status_msg7,
            "host": self.host7,
            "port": self.port7,
            "transport": self.transport7,
            "serial_port": self.serial_port7,
            "stream": ({"sample_rate": self.stream_info7.sample_rate,
                        "channels": self.stream_info7.channels,
                        "bits": self.stream_info7.bits}
                       if self.stream_info7 else None),
            "frames": self.frames7,
            "lost": self.lost7,
            "mb": round(self.bytes_pcm7 / 1e6, 2),
            "uptime": round(time.time() - self.t07, 1) if self.t07 else 0,
            "config": {
                "win_frames": self.win_frames7,
                "vad_db": self.vad_db7,
                "invert": self.invert7,
            },
            "beamformer": {
                "ok": bf is not None,
                "radius_m": bf.radius if bf else 0,
                "f_Nyq_hz": round(bf.f_Nyq, 0) if bf else 0,
                "cov_ready": bf.covariance_ready if bf else False,
                "cov_count": bf._cov_count if bf else 0,
            },
            "last": (asdict(self._last_result7)
                     if self._last_result7 else None),
        })

    # -------------------- 方形 4 麦阵列 (40mm 间距 / 50mm 板) --------------------
    def _ensure_sq4(self) -> Square4Processor:
        """保证处理器采样率与推流一致 (重建时保留用户配置)"""
        fs = int(self.stream_info.sample_rate) if self.stream_info else 48000
        if fs <= 0:
            fs = 48000
        if self._sq4 is None or self._sq4.fs != fs:
            cfg = dict(self._sq4.cfg) if self._sq4 is not None else {}
            self._sq4 = Square4Processor(fs=fs)
            if cfg:
                self._sq4.configure(**cfg)
        return self._sq4

    def configure_square4(self, enabled: Optional[bool] = None, **kw) -> dict:
        """启停 / 调整方形阵列处理参数 (az_deg, el_deg, algo, denoise, agc, hp_hz)"""
        if enabled is not None:
            self.sq4_enabled = bool(enabled)
            if self.sq4_enabled:
                self._last_sq4_ts = 0.0
        p = self._ensure_sq4()
        cfg = p.configure(**{k: v for k, v in kw.items() if v is not None})
        return {"ok": True, "enabled": self.sq4_enabled, "config": cfg}

    def square4_status(self) -> dict:
        """方形阵列状态 + 最近快照 (页面初始化用)"""
        p = self._ensure_sq4()
        return _clean_numpy({
            "enabled": self.sq4_enabled,
            "state": self.state,
            "msg": self.status_msg,
            "host": self.host,
            "port": self.port,
            **p.snapshot(),
        })

    def save_square4_wav(self, sec: float = 5.0) -> dict:
        """把最近 sec 秒的增强音频写成单声道 WAV (recordings/)"""
        p = self._ensure_sq4()
        data = p.last_seconds(sec)
        if data.size == 0:
            return {"ok": False, "msg": "还没有增强音频, 请先连接设备并启用"}
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        name = "sq4_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".wav"
        path = RECORDINGS_DIR / name
        try:
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(p.fs)
                pcm = np.clip(data, -1.0, 1.0) * 32767.0
                w.writeframes(pcm.astype("<i2").tobytes())
        except Exception as e:
            return {"ok": False, "msg": f"写 WAV 失败: {e}"}
        return {"ok": True, "filename": name, "path": str(path),
                "duration_s": round(data.size / p.fs, 2),
                "url": f"/api/recording/download/{name}"}

    # -------------------- 7麦回调 (TCP 线程) --------------------
    def _on_status7(self, state: str, msg: str) -> None:
        self.state7 = state
        self.status_msg7 = msg
        self._broadcast({
            "type": "status7",
            "state": state,
            "msg": msg,
            "host": self.host7,
            "port": self.port7,
        })

    def _on_frame7(self, per_channel, meta: FrameMeta,
                   stream_info: StreamInfo) -> None:
        if self.stream_info7 is None:
            self.stream_info7 = stream_info
        if self._client7:
            self.frames7 = self._client7.frames
            self.lost7 = self._client7.lost
            self.bytes_pcm7 = self._client7.bytes_pcm

        # 同时喂给 localizer7 (GCC-PHAT DOA) 和 beamformer7 (MVDR 协方差)
        if self._localizer7 is None:
            return
        try:
            result = self._localizer7.ingest_frame(per_channel)
        except Exception:
            return

        # beamformer 与 localizer 并行, 失败不影响定位
        if self._beamformer7 is not None:
            try:
                self._beamformer7.ingest_frame(per_channel)
            except Exception:
                pass

        self._last_result7 = result

        # 限频广播 (~10Hz): 每 100ms 至多一次
        now = time.time()
        if now - self._last_ts7 < 0.1:
            return
        self._last_ts7 = now

        payload = {
            "type": "frame7",
            "t": round(now - self.t07, 2),
            "az": round(result.az_deg, 1),
            "confidence": round(result.confidence, 3),
            "snr": round(result.snr_db, 1),
            "vad": int(result.vad_active),
            "is_speech": bool(result.is_speech),
            "tdoas": [round(float(v), 2) for v in result.tdoas],
            "cos_est": round(result.cos_est, 3),
            "sin_est": round(result.sin_est, 3),
            "residual": round(result.residual, 4),
            "center_db": round(result.center_db, 1),
            "noise_db": round(self._localizer7.noise_db, 1),
            "levels": [round(l, 1) for l in result.levels_db],
            "frames": self.frames7,
            "lost": self.lost7,
            "mb": round(self.bytes_pcm7 / 1e6, 2),
            "window_ready": result.window_ready,
        }
        self._broadcast(payload)

    # -------------------- 音频分类器控制 --------------------
    def configure_classifier(self, enabled: Optional[bool] = None,
                             interval: Optional[float] = None,
                             labels: Optional[list] = None) -> dict:
        """配置分类器: 启停 / 间隔 / 标签; 自动管理后台线程"""
        if enabled is not None:
            self.classifier_enabled = bool(enabled)
        if interval is not None:
            self.classifier_interval = max(0.5, min(30.0, float(interval)))
        if labels is not None:
            new_labels = self.classifier.set_labels(labels)
        else:
            new_labels = self.classifier.get_labels()

        if self.classifier_enabled:
            # 清空历史缓冲, 避免旧数据影响首次推理
            self.classifier.clear_buffer()
            self._start_classifier_thread()
        else:
            self._stop_classifier_thread()

        return {
            "ok": True,
            "enabled": self.classifier_enabled,
            "interval": self.classifier_interval,
            "labels": new_labels,
            "model_ready": self.classifier.model_ready,
            "load_error": self.classifier.load_error or "",
        }

    def classifier_status(self) -> dict:
        return {
            "enabled": self.classifier_enabled,
            "interval": self.classifier_interval,
            "labels": self.classifier.get_labels(),
            "model_ready": self.classifier.model_ready,
            "load_error": self.classifier.load_error or "",
            "buffer_seconds": round(self.classifier.buffer_duration_seconds(), 2),
            "last": self._last_classify if self._last_classify.get("ts") else None,
        }

    def _start_classifier_thread(self) -> None:
        if (self._classifier_thread is not None
                and self._classifier_thread.is_alive()):
            return
        self._classifier_stop.clear()
        t = threading.Thread(target=self._classifier_loop,
                             name="AudioClassifier", daemon=True)
        self._classifier_thread = t
        t.start()

    def _stop_classifier_thread(self) -> None:
        self._classifier_stop.set()
        t = self._classifier_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._classifier_thread = None

    def _classifier_loop(self) -> None:
        """后台线程: 每隔 `classifier_interval` 秒跑一次分类并广播"""
        # 先等待一小段, 让缓冲累积一些音频
        self._classifier_stop.wait(min(1.0, self.classifier_interval))
        while not self._classifier_stop.is_set():
            t0 = time.perf_counter()
            try:
                res = self.classifier.classify()
                self._last_classify = res
                # 广播给前端 (即便 ok=False 也发, 让前端显示原因)
                payload = {
                    "type": "audio_classification",
                    "ok": res["ok"],
                    "msg": res.get("msg", ""),
                    "results": res.get("results", []),
                    "duration": res.get("duration", 0),
                    "infer_ms": res.get("infer_ms", 0),
                    "ts": res.get("ts", time.time()),
                    "interval": self.classifier_interval,
                    "labels": self.classifier.get_labels(),
                }
                self._broadcast(payload)
            except Exception as e:
                # 不要让线程死掉, 打印错误并继续
                err_msg = f"分类器线程异常: {e}"
                print(f"[SessionManager] {err_msg}", file=sys.stderr)
            elapsed = time.perf_counter() - t0
            # 扣除推理耗时, 保证实际间隔 ~interval 秒
            sleep_for = max(0.05, self.classifier_interval - elapsed)
            self._classifier_stop.wait(sleep_for)

    # -------------------- 鸟叫检测门控控制 --------------------
    def configure_bird(self, enabled: Optional[bool] = None,
                       threshold: Optional[float] = None,
                       interval: Optional[float] = None,
                       hangover: Optional[float] = None) -> dict:
        """配置鸟叫门控: 启停 / 置信度阈值 / 检测间隔 / 保持时长"""
        was_enabled = self.bird_enabled
        if enabled is not None:
            self.bird_enabled = bool(enabled)
        if threshold is not None:
            self.bird_threshold = max(0.01, min(0.99, float(threshold)))
        if interval is not None:
            self.bird_interval = max(0.3, min(10.0, float(interval)))
        if hangover is not None:
            self.bird_hangover = max(0.0, min(30.0, float(hangover)))

        if self.bird_enabled:
            # 仅在首次开启时清空旧音频; 调阈值/间隔不打断检测
            if not was_enabled:
                self.bird_detector.clear_buffer()
                self._bird_gate_active = False
            self.bird_detector.preload()
            self._start_bird_thread()
        else:
            self._stop_bird_thread()
            self._bird_gate_active = False

        return {"ok": True, **self.bird_status()}

    def bird_status(self) -> dict:
        return {
            "enabled": self.bird_enabled,
            "threshold": self.bird_threshold,
            "interval": self.bird_interval,
            "hangover": self.bird_hangover,
            "active": bool(self._bird_gate_active),
            "model_ready": self.bird_detector.model_ready,
            "load_error": self.bird_detector.load_error or "",
            "runtime": self.bird_detector.runtime,
            "buffer_seconds": round(
                self.bird_detector.buffer_duration_seconds(), 2),
            "last": (self._last_bird if self._last_bird.get("ts") else None),
        }

    def _start_bird_thread(self) -> None:
        if self._bird_thread is not None and self._bird_thread.is_alive():
            return
        self._bird_stop.clear()
        t = threading.Thread(target=self._bird_loop,
                             name="BirdDetector", daemon=True)
        self._bird_thread = t
        t.start()

    def _stop_bird_thread(self) -> None:
        self._bird_stop.set()
        t = self._bird_thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._bird_thread = None

    def _bird_loop(self) -> None:
        """后台线程: 每隔 `bird_interval` 秒对最新 3 秒跑一次 BirdNET"""
        self._bird_stop.wait(min(0.3, self.bird_interval))
        while not self._bird_stop.is_set():
            t0 = time.perf_counter()
            try:
                self.bird_detector.preload()
                if self.bird_detector.ready:
                    res = self.bird_detector.classify()
                    self._last_bird = res
                    now = time.time()
                    if (res.get("ok")
                            and float(res.get("bird_score") or 0)
                            >= self.bird_threshold):
                        self._bird_last_hit_ts = now
                    self._bird_gate_active = (
                        now - self._bird_last_hit_ts) < self.bird_hangover
                    self._broadcast({
                        "type": "bird_detection",
                        "ok": res["ok"],
                        "msg": res.get("msg", ""),
                        "bird_score": res.get("bird_score", 0.0),
                        "species": res.get("species", ""),
                        "scientific": res.get("scientific", ""),
                        "top": res.get("top", []),
                        "active": self._bird_gate_active,
                        "threshold": self.bird_threshold,
                        "infer_ms": res.get("infer_ms", 0.0),
                        "ts": res.get("ts", now),
                    })
                else:
                    # 缓冲未满 3 秒: 不允许定位, 避免补零导致误判
                    self._bird_gate_active = False
            except Exception as e:
                print(f"[SessionManager] 鸟叫检测线程异常: {e}",
                      file=sys.stderr)
            elapsed = time.perf_counter() - t0
            self._bird_stop.wait(max(0.05, self.bird_interval - elapsed))

    # -------------------- 说话人识别控制 --------------------
    def configure_speaker(self, enabled: Optional[bool] = None,
                          interval: Optional[float] = None,
                          threshold: Optional[float] = None) -> dict:
        """配置说话人识别: 启停 / 间隔 / 阈值"""
        if enabled is not None:
            self.speaker_enabled = bool(enabled)
        if interval is not None:
            self.speaker_interval = max(1.0, min(30.0, float(interval)))
        if threshold is not None:
            self.speaker_threshold = max(0.0, min(1.0, float(threshold)))
            self.recognizer.set_threshold(self.speaker_threshold)

        if self.speaker_enabled:
            self.recognizer.clear_buffer()
            self._start_speaker_thread()
        else:
            self._stop_speaker_thread()

        return {
            "ok": True,
            "enabled": self.speaker_enabled,
            "interval": self.speaker_interval,
            "threshold": self.speaker_threshold,
            "model_ready": self.recognizer.model_ready,
            "load_error": self.recognizer.load_error or "",
            "db_connected": self._db_connected,
            "db_error": self._db_err,
            "session_id": self.session_id or "",
        }

    def speaker_status(self) -> dict:
        return {
            "enabled": self.speaker_enabled,
            "interval": self.speaker_interval,
            "threshold": self.speaker_threshold,
            "model_ready": self.recognizer.model_ready,
            "load_error": self.recognizer.load_error or "",
            "buffer_seconds": round(self.recognizer.buffer_duration_seconds(), 2),
            "db_connected": self._db_connected,
            "db_error": self._db_err,
            "session_id": self.session_id or "",
            "speaker_count": len(self.db.get_speakers()) if self._db_connected else 0,
            "last": (self._last_recognize if self._last_recognize.get("ts") else None),
        }

    def _start_speaker_thread(self) -> None:
        if (self._speaker_thread is not None
                and self._speaker_thread.is_alive()):
            return
        self._speaker_stop.clear()
        t = threading.Thread(target=self._speaker_loop,
                             name="SpeakerRecognizer", daemon=True)
        self._speaker_thread = t
        t.start()

    def _stop_speaker_thread(self) -> None:
        self._speaker_stop.set()
        t = self._speaker_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._speaker_thread = None

    def _speaker_loop(self) -> None:
        """后台线程: 每隔 `speaker_interval` 秒识别一次说话人"""
        self._speaker_stop.wait(min(1.0, self.speaker_interval))
        while not self._speaker_stop.is_set():
            t0 = time.perf_counter()
            try:
                # 获取已注册说话人 embedding 列表
                registered = self.db.get_speaker_embeddings() if self._db_connected else []
                # 识别
                res = self.recognizer.recognize(registered)
                self._last_recognize = res

                # 获取当前 DOA (时间同步: 同一音频段)
                az = -1.0
                vad = False
                if self._last_result:
                    az = round(self._last_result.az_deg, 1)
                    vad = self._last_result.vad_active

                # 写入数据库 (时间同步: 用识别时间戳)
                if self._db_connected and self.session_id and res.get("ok"):
                    is_unknown = (res.get("speaker_id") is None
                                   and not res.get("is_silence", False))
                    speaker_name = res.get("speaker_name", "")
                    # 静音或无匹配 → 记录但标记
                    try:
                        from datetime import datetime as _dt
                        log_time = _dt.fromtimestamp(res.get("ts", time.time()))
                        self.db.add_conversation_log(
                            session_id=self.session_id,
                            speaker_id=res.get("speaker_id"),
                            speaker_name=speaker_name or "未知",
                            azimuth=az,
                            confidence=res.get("score", 0),
                            audio_duration=res.get("duration", 0),
                            start_time=log_time,
                            infer_ms=res.get("infer_ms", 0),
                            is_unknown=is_unknown,
                            vad_active=vad,
                        )
                    except Exception as e:
                        print(f"[SessionManager] DB写入失败: {e}",
                              file=sys.stderr)

                # 广播给前端
                payload = {
                    "type": "speaker_recognition",
                    "ok": res.get("ok", False),
                    "msg": res.get("msg", ""),
                    "speaker_id": res.get("speaker_id"),
                    "speaker_name": res.get("speaker_name", ""),
                    "score": res.get("score", 0),
                    "is_match": res.get("is_match", False),
                    "is_silence": res.get("is_silence", False),
                    "all_scores": res.get("all_scores", [])[:5],
                    "infer_ms": res.get("infer_ms", 0),
                    "duration": res.get("duration", 0),
                    "ts": res.get("ts", time.time()),
                    "azimuth": az,
                    "vad_active": vad,
                    "session_id": self.session_id or "",
                    "interval": self.speaker_interval,
                }
                self._broadcast(payload)
            except Exception as e:
                print(f"[SessionManager] 说话人线程异常: {e}",
                      file=sys.stderr)
            elapsed = time.perf_counter() - t0
            sleep_for = max(0.05, self.speaker_interval - elapsed)
            self._speaker_stop.wait(sleep_for)

    # -------------------- 语音识别 (ASR) 控制 --------------------
    def configure_asr(self, enabled: Optional[bool] = None,
                      interval: Optional[float] = None,
                      language: Optional[str] = None) -> dict:
        """配置实时语音转写: 启停 / 间隔 / 语言; 自动管理后台线程"""
        if enabled is not None:
            self.asr_enabled = bool(enabled)
        if interval is not None:
            # 0 = 连续转写 (实际节奏取决于推理耗时); 窗口已与间隔解耦, 见 _asr_loop
            self.asr_interval = max(0.0, min(30.0, float(interval)))
        if language is not None:
            self.asr_language = normalize_language(language) or ""

        if self.asr_enabled:
            # 清空历史缓冲, 避免旧音频影响首次转写
            self.asr.clear_buffer()
            self._asr_prev_text = ""
            self._start_asr_thread()
        else:
            self._stop_asr_thread()

        return {
            "ok": True,
            "enabled": self.asr_enabled,
            "interval": self.asr_interval,
            "language": self.asr_language,
            "model_ready": self.asr.model_ready,
            "load_error": self.asr.load_error or "",
        }

    def asr_status(self) -> dict:
        return {
            "enabled": self.asr_enabled,
            "interval": self.asr_interval,
            "language": self.asr_language,
            "model_ready": self.asr.model_ready,
            "load_error": self.asr.load_error or "",
            "buffer_seconds": round(self.asr.buffer_duration_seconds(), 2),
            "last": (self._last_asr if self._last_asr.get("ts") else None),
        }

    def transcribe_file(self, wav_path: str,
                        language: Optional[str] = None) -> dict:
        """离线文件转写 (由 main.py 在线程池调用)"""
        try:
            r = self.asr.transcribe_file(
                wav_path, normalize_language(language) or None)
            return r
        except Exception as e:
            return {"ok": False, "msg": f"转写失败: {e}",
                    "text": "", "language": "",
                    "duration": 0.0, "infer_ms": 0.0}

    def _start_asr_thread(self) -> None:
        if (self._asr_thread is not None
                and self._asr_thread.is_alive()):
            return
        self._asr_stop.clear()
        t = threading.Thread(target=self._asr_loop,
                             name="AsrRecognizer", daemon=True)
        self._asr_thread = t
        t.start()

    def _stop_asr_thread(self) -> None:
        self._asr_stop.set()
        t = self._asr_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._asr_thread = None

    def _asr_loop(self) -> None:
        """后台线程: 每隔 `asr_interval` 秒对最近窗口做一次实时转写并广播"""
        self._asr_stop.wait(min(1.0, self.asr_interval))
        while not self._asr_stop.is_set():
            t0 = time.perf_counter()
            try:
                # 轮询间隔与转写窗口解耦: 间隔只管刷新频率, 窗口保底 3s 上下文
                window = min(max(self.asr_interval, 3.0), 8.0)
                res = self.asr.real_time_transcribe(
                    window, self.asr_language or None,
                    self._asr_prev_text)
                self._last_asr = res
                # 有增量文本时才更新"上次文本", 供下一轮去重
                if res.get("ok") and res.get("new_text"):
                    self._asr_prev_text = res.get("text", "")
                payload = {
                    "type": "asr",
                    "ok": res.get("ok", False),
                    "msg": res.get("msg", ""),
                    "text": res.get("text", ""),
                    "new_text": res.get("new_text", ""),
                    "language": res.get("language", ""),
                    "duration": res.get("duration", 0),
                    "infer_ms": res.get("infer_ms", 0),
                    "ts": time.time(),
                    "interval": self.asr_interval,
                }
                self._broadcast(payload)
            except Exception as e:
                print(f"[SessionManager] ASR 线程异常: {e}",
                      file=sys.stderr)
            elapsed = time.perf_counter() - t0
            sleep_for = max(0.05, self.asr_interval - elapsed)
            self._asr_stop.wait(sleep_for)

    # -------------------- 数据库 / 会话管理 --------------------
    def connect_db(self) -> dict:
        """连接 MySQL + 建库建表"""
        ok = self.db.connect()
        self._db_connected = ok
        self._db_err = self.db.error if not ok else ""
        return {"ok": ok, "msg": "" if ok else self._db_err,
                "db_connected": self._db_connected}

    def register_speaker(self, name: str, wav_path: str,
                         description: str = "") -> dict:
        """注册说话人: 从 WAV 提取 embedding → 存入 MySQL"""
        if not self._db_connected:
            # 尝试自动连接
            self.connect_db()
        if not self._db_connected:
            return {"ok": False, "msg": f"数据库不可用: {self._db_err}"}
        # 提取 embedding
        if not self.recognizer._ensure_model():
            return {"ok": False, "msg": self.recognizer.load_error or "模型未就绪"}
        emb = self.recognizer.extract_embedding(wav_path)
        if emb.size == 0:
            return {"ok": False, "msg": "embedding 提取失败, 请检查音频"}
        result = self.db.add_speaker(name, emb, wav_path, description)
        return result

    def list_speakers(self) -> list:
        if not self._db_connected:
            return []
        return self.db.get_speakers()

    def delete_speaker(self, speaker_id: int) -> dict:
        if not self._db_connected:
            return {"ok": False, "msg": "数据库不可用"}
        return self.db.delete_speaker(int(speaker_id))

    def start_session(self, description: str = "") -> dict:
        """开始新会话"""
        if not self._db_connected:
            self.connect_db()
        if not self._db_connected:
            return {"ok": False, "msg": f"数据库不可用: {self._db_err}"}
        # 关闭旧会话
        if self.session_id:
            self.db.close_session(self.session_id)
        result = self.db.create_session(description)
        if result.get("ok"):
            self.session_id = result["session_id"]
            self.session_start = time.time()
        return result

    def stop_session(self) -> dict:
        """结束当前会话"""
        if not self._db_connected or not self.session_id:
            return {"ok": False, "msg": "无活动会话"}
        result = self.db.close_session(self.session_id)
        self.session_id = None
        self.session_start = 0.0
        return result

    def get_conversation_logs(self, session_id: str = None,
                              limit: int = 100) -> list:
        if not self._db_connected:
            return []
        return self.db.get_conversation_logs(session_id, limit)

    def get_sessions(self) -> list:
        if not self._db_connected:
            return []
        return self.db.get_sessions()

    # -------------------- 降噪 / 工作流配置 --------------------
    def configure_denoise(self, mode: Optional[str] = None) -> dict:
        """配置降噪工作流

        mode:
          'off'        - 关闭降噪
          'sequential' - 先降噪再分类/识别 (降噪异步, 不阻塞定位)
          'parallel'   - 并行: 分类/识别吃原始音频, 降噪供录制输出
        """
        if mode is not None:
            mode = str(mode).lower().strip()
            if mode not in ("off", "sequential", "parallel"):
                return {"ok": False, "msg": f"不支持的模式: {mode}"}
            self.denoise_mode = mode
            self.denoise_enabled = (mode != "off")
            if mode == "off":
                # 停止后台 worker, 清空缓冲
                self.suppressor.stop_worker()
            else:
                # 启动后台 worker (惰性加载模型在 worker 内, 不阻塞)
                self.suppressor.start_worker()
                # 切换模式时清一次缓冲, 避免旧数据残留
                self.suppressor.clear_buffers()

        return {
            "ok": True,
            "mode": self.denoise_mode,
            "enabled": self.denoise_enabled,
            "suppressor": self.suppressor.status(),
        }

    def _on_denoised(self, denoised_mono: np.ndarray) -> None:
        """sequential 模式回调: 把降噪后单声道音频喂给分类器/识别器

        由降噪 worker 线程调用; 直接传 1D 单声道 (各模块 ingest_frame 已支持),
        不再 stack 成 4ch 再让下游 mean 回去。ingest_frame 自带锁, 线程安全。
        """
        if denoised_mono is None or denoised_mono.size == 0:
            return
        if self.classifier_enabled:
            self.classifier.ingest_frame(denoised_mono)
        if self.speaker_enabled:
            self.recognizer.ingest_frame(denoised_mono)
        if self.asr_enabled:
            self.asr.ingest_frame(denoised_mono)

    # -------------------- 多说话人跟踪器控制 --------------------
    def configure_tracker(self, enabled: Optional[bool] = None,
                          noise_filter: Optional[bool] = None,
                          merge_deg: Optional[float] = None,
                          identity_threshold: Optional[float] = None
                          ) -> dict:
        """配置多说话人跟踪器: 启停 / 噪声过滤 / 灵敏度 / 身份阈值"""
        if noise_filter is not None:
            self.tracker.set_noise_filter(bool(noise_filter))
        if merge_deg is not None:
            self.tracker.set_sensitivity(merge_deg)
        if identity_threshold is not None:
            self.tracker.set_identity_threshold(identity_threshold)
        if enabled is not None:
            if bool(enabled):
                self.tracker.start()
            else:
                self.tracker.stop()
        return {"ok": True, **self.tracker.status()}

    def tracker_status(self) -> dict:
        st = self.tracker.status()
        st["active_speakers"] = self.tracker.get_active_speakers()
        return st

    def calibrate_tracker(self, test_type: str,
                          target_az: Optional[float] = None,
                          duration: float = 3.0) -> dict:
        """启动一项校准测试 (单点/多点/抗噪)"""
        # 校准需 tracker 启用 + 已连接麦克风
        if not self.tracker.enabled:
            return {"ok": False, "msg": "请先启动增强定位"}
        if self.state not in ("streaming", "connected"):
            return {"ok": False, "msg": "请先连接麦克风阵列"}
        return self.tracker.calibrate(test_type, target_az, duration)

    def _on_calib_done(self, result: dict) -> None:
        """校准完成时由 tracker 调用 (广播结果给前端)"""
        try:
            self._broadcast({"type": "tracker_calib", **result})
        except Exception:
            pass

    # -------------------- 离线文件分析 --------------------
    def analyze_file(self, wav_path: str,
                     do_denoise: bool = False,
                     do_speaker: bool = False,
                     do_classify: bool = False,
                     do_asr: bool = False,
                     asr_language: str = "") -> dict:
        """离线分析录音文件: 可选降噪 / 说话人识别 / 音频分类 / 语音转写

        流程:
          1. 读取 WAV -> 单声道 -> 统一到 48kHz float32
          2. (可选) 降噪: denoise_wav -> 降噪后音频作为后续工作音频
          3. (可选) 说话人识别: 提取 embedding -> 与已注册说话人余弦比对
          4. (可选) 音频分类: classify_audio 直接对工作音频分类
          5. (可选) 语音转写: Qwen3-ASR 对工作音频转写 (asr_language: 空=自动)

        返回综合结果 (含降噪后文件名, 供前端播放)。
        """
        result = {
            "ok": True, "msg": "",
            "denoise": None, "speaker": None, "classify": None, "asr": None,
            "original_name": os.path.basename(wav_path),
            "denoised_name": "",
            "duration": 0.0, "sample_rate": 0,
        }
        try:
            import soundfile as sf
            from scipy.signal import resample_poly
            from math import gcd
            audio, sr = sf.read(wav_path, dtype="float32")
            if audio.ndim > 1:
                audio = audio.mean(axis=1)
            if sr != 48000:
                g = gcd(int(sr), 48000)
                up, down = 48000 // g, sr // g
                audio = resample_poly(
                    np.asarray(audio, dtype=np.float32), up=up, down=down)
                sr = 48000
            result["duration"] = round(len(audio) / sr, 2)
            result["sample_rate"] = sr
        except Exception as e:
            result["ok"] = False
            result["msg"] = f"读取音频失败: {e}"
            return result

        # 工作音频 (降噪后或原始), 48kHz 单声道
        work_audio = audio

        # ---------- 降噪 ----------
        if do_denoise:
            try:
                out_dir = os.path.dirname(wav_path)
                name_no_ext = os.path.splitext(
                    os.path.basename(wav_path))[0]
                dn_path = os.path.join(out_dir, f"dn_{name_no_ext}.wav")
                self.suppressor.denoise_wav(wav_path, dn_path)
                dn_audio, dn_sr = sf.read(dn_path, dtype="float32")
                if dn_audio.ndim > 1:
                    dn_audio = dn_audio.mean(axis=1)
                if dn_sr != 48000:
                    g = gcd(int(dn_sr), 48000)
                    up, down = 48000 // g, dn_sr // g
                    dn_audio = resample_poly(
                        np.asarray(dn_audio, dtype=np.float32),
                        up=up, down=down)
                work_audio = dn_audio
                result["denoised_name"] = os.path.basename(dn_path)
                result["denoise"] = {
                    "ok": True, "name": os.path.basename(dn_path)}
            except Exception as e:
                result["denoise"] = {"ok": False, "msg": str(e)}

        # ---------- 说话人识别 ----------
        if do_speaker:
            try:
                g = gcd(48000, 16000)
                audio_16k = resample_poly(
                    np.asarray(work_audio, dtype=np.float32),
                    up=16000 // g, down=48000 // g)
                emb = self.recognizer.extract_embedding_from_array(audio_16k)
                if emb.size == 0:
                    result["speaker"] = {
                        "ok": False,
                        "msg": self.recognizer.load_error
                        or "embedding 提取失败",
                        "scores": [], "best": None,
                    }
                else:
                    registered = self.db.get_speaker_embeddings()
                    if not registered:
                        result["speaker"] = {
                            "ok": True, "msg": "无已注册说话人, 无法比对",
                            "scores": [], "best": None,
                            "embedding_dim": int(emb.size),
                        }
                    else:
                        scores = []
                        best_id = None
                        best_name = "未知"
                        best_score = -1.0
                        for spk in registered:
                            spk_emb = np.asarray(
                                spk.get("embedding"),
                                dtype=np.float32).flatten()
                            if spk_emb.size == 0:
                                continue
                            score = float(
                                np.dot(emb, spk_emb) /
                                (np.linalg.norm(emb) *
                                 np.linalg.norm(spk_emb) + 1e-12))
                            scores.append({
                                "id": spk["id"], "name": spk["name"],
                                "score": round(score, 4),
                            })
                            if score > best_score:
                                best_score = score
                                best_id = spk["id"]
                                best_name = spk["name"]
                        scores.sort(
                            key=lambda x: x["score"], reverse=True)
                        thr = self.recognizer.threshold
                        is_match = best_score >= thr and best_id is not None
                        result["speaker"] = {
                            "ok": True, "msg": "",
                            "scores": scores,
                            "best": {
                                "id": best_id if is_match else None,
                                "name": best_name if is_match else "未知说话人",
                                "score": round(best_score, 4),
                                "is_match": is_match,
                            },
                            "threshold": thr,
                            "embedding_dim": int(emb.size),
                        }
            except Exception as e:
                result["speaker"] = {
                    "ok": False, "msg": str(e),
                    "scores": [], "best": None,
                }

        # ---------- 音频分类 ----------
        if do_classify:
            try:
                r = self.classifier.classify_audio(work_audio)
                result["classify"] = r
            except Exception as e:
                result["classify"] = {
                    "ok": False, "msg": str(e), "results": [],
                }

        # ---------- 语音转写 (ASR) ----------
        if do_asr:
            try:
                r = self.asr.transcribe_audio(
                    work_audio, normalize_language(asr_language) or None)
                result["asr"] = r
            except Exception as e:
                result["asr"] = {
                    "ok": False, "msg": str(e), "text": "",
                    "language": "", "duration": 0.0, "infer_ms": 0.0,
                }

        return result

    def denoise_status(self) -> dict:
        return {
            "mode": self.denoise_mode,
            "enabled": self.denoise_enabled,
            "suppressor": self.suppressor.status(),
        }

    # -------------------- 录制控制 --------------------
    def start_recording(self) -> dict:
        """开始录制, 把后续 PCM 写入 4ch 交错 WAV"""
        with self._rec_lock:
            if self.recording:
                return {"ok": False, "msg": "已在录制中"}
            if not self.stream_info:
                return {"ok": False, "msg": "尚未收到音频流, 无法录制"}
            RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
            name = "rec_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".wav"
            path = RECORDINGS_DIR / name
            try:
                w = wave.open(str(path), "wb")
                w.setnchannels(self.stream_info.channels)
                w.setsampwidth(self.stream_info.bits // 8)
                w.setframerate(self.stream_info.sample_rate)
            except Exception as e:
                return {"ok": False, "msg": f"打开文件失败: {e}"}
            self._rec_wav = w
            self._rec_filename = name
            self._rec_start = time.time()
            self._rec_bytes = 0
            self._rec_pending = bytearray()
            self.recording = True
            self._broadcast({"type": "recording", "recording": True,
                             "filename": name})
            return {"ok": True, "filename": name,
                    "msg": f"开始录制 {name}"}

    def stop_recording(self) -> dict:
        """停止录制, 关闭 WAV (回填长度)"""
        with self._rec_lock:
            if not self.recording:
                return {"ok": False, "msg": "未在录制"}
            # 先把缓冲里还没落盘的样本写完, 再关闭 (关 WAV 会回填长度头)
            with self._rec_io_lock:
                if self._rec_pending and self._rec_wav is not None:
                    try:
                        self._rec_wav.writeframes(bytes(self._rec_pending))
                    except Exception:
                        pass
                    self._rec_pending.clear()
                try:
                    self._rec_wav.close()
                except Exception:
                    pass
            name = self._rec_filename
            dur = time.time() - self._rec_start
            self.recording = False
            self._rec_wav = None
            self._rec_filename = ""
            self._broadcast({"type": "recording", "recording": False,
                             "filename": name})
            return {"ok": True, "filename": name,
                    "seconds": round(dur, 1),
                    "bytes": self._rec_bytes,
                    "msg": f"已保存 {name}"}

    # -------------------- 4 麦独立录制控制 --------------------
    def start_multi_recording(self) -> dict:
        """开始 4 麦独立录制: 每个麦克风各写一个单声道 WAV (帧级同步)

        文件名 rec4_<时间戳>_mic1.wav ... mic4.wav, 单声道/16bit/原始采样率。
        与 4ch 交错录制相互独立, 可同时进行。
        """
        with self._multi_lock:
            if self.multi_recording:
                return {"ok": False, "msg": "已在 4 麦独立录制中"}
            if not self.stream_info:
                return {"ok": False, "msg": "尚未收到音频流, 无法录制"}
            ch = self.stream_info.channels
            if ch < 1:
                return {"ok": False, "msg": "音频流通道数异常"}
            RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
            prefix = "rec4_" + datetime.now().strftime("%Y%m%d_%H%M%S")
            wavs: list = []
            names: list = []
            sr = self.stream_info.sample_rate
            sw = self.stream_info.bits // 8
            try:
                for i in range(ch):
                    nm = f"{prefix}_mic{i + 1}.wav"
                    w = wave.open(str(RECORDINGS_DIR / nm), "wb")
                    w.setnchannels(1)          # 单声道
                    w.setsampwidth(sw)
                    w.setframerate(sr)
                    wavs.append(w)
                    names.append(nm)
            except Exception as e:
                for w in wavs:
                    try:
                        w.close()
                    except Exception:
                        pass
                return {"ok": False, "msg": f"打开文件失败: {e}"}
            self._multi_wavs = wavs
            self._multi_filenames = names
            self._multi_prefix = prefix
            self._multi_start = time.time()
            self._multi_bytes = [0] * ch
            self._multi_pending = [bytearray() for _ in range(ch)]
            self.multi_recording = True
            self._broadcast({"type": "multi_recording", "recording": True,
                             "filenames": names, "channels": ch})
            return {"ok": True, "filenames": names, "channels": ch,
                    "msg": f"开始 4 麦独立录制 {prefix}"}

    def stop_multi_recording(self) -> dict:
        """停止 4 麦独立录制, 依次关闭 4 个 WAV"""
        with self._multi_lock:
            if not self.multi_recording:
                return {"ok": False, "msg": "未在 4 麦独立录制"}
            # 先把缓冲里还没落盘的样本写完, 再关闭
            with self._multi_io_lock:
                for i, buf in enumerate(self._multi_pending):
                    if not buf or i >= len(self._multi_wavs):
                        continue
                    try:
                        self._multi_wavs[i].writeframes(bytes(buf))
                    except Exception:
                        pass
                    buf.clear()
                for w in self._multi_wavs:
                    try:
                        w.close()
                    except Exception:
                        pass
            names = list(self._multi_filenames)
            dur = time.time() - self._multi_start
            total_bytes = sum(self._multi_bytes)
            per_ch = list(self._multi_bytes)
            self.multi_recording = False
            self._multi_wavs = []
            self._multi_filenames = []
            self._multi_prefix = ""
            self._multi_pending = []
            self._multi_bytes = [0, 0, 0, 0]
            self._broadcast({"type": "multi_recording", "recording": False,
                             "filenames": names})
            return {"ok": True, "filenames": names,
                    "seconds": round(dur, 1),
                    "bytes": total_bytes,
                    "per_channel_bytes": per_ch,
                    "msg": f"已保存 {len(names)} 个麦克风文件"}

    def _write_frame_to_multi_wav(self, per_channel) -> None:
        """把 (ch, 1024) float32 的每一路分别写入对应单声道 WAV (int16)

        同一帧的 4 路样本来自同一个 TCP 包, 时间严格对齐。
        这里只做转换并放进缓冲, 实际写盘在 rec-writer 线程里完成。
        """
        with self._multi_lock:
            if not self.multi_recording or not self._multi_wavs:
                return
            ch = min(len(self._multi_wavs), per_channel.shape[0],
                     len(self._multi_pending))
            for c in range(ch):
                # per_channel 是 [-1,1] 浮点, 必须先放大到 int16 量纲再落盘,
                # 否则写进 WAV 的样本只有 -1/0/1, 播放时完全没声音。
                pcm = np.clip(per_channel[c] * 32768.0,
                              -32768, 32767).astype("<i2")
                data = pcm.tobytes()
                self._multi_pending[c] += data
                self._multi_bytes[c] += len(data)

    def list_recordings(self) -> dict:
        """列出已录制文件 (含 4ch 交错 rec_*.wav 与 4 麦独立 rec4_*.wav)"""
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        seen = set()
        files = []
        for pattern in ("rec_*.wav", "rec4_*.wav"):
            for p in sorted(RECORDINGS_DIR.glob(pattern), reverse=True):
                if p.name in seen:
                    continue
                seen.add(p.name)
                try:
                    st = p.stat()
                    files.append({
                        "name": p.name,
                        "size": st.st_size,
                        "mtime": int(st.st_mtime),
                        "kind": "multi" if p.name.startswith("rec4_") else "mix",
                    })
                except OSError:
                    pass
        # 按修改时间统一倒序
        files.sort(key=lambda f: f["mtime"], reverse=True)
        return {"ok": True, "files": files, "dir": str(RECORDINGS_DIR)}

    def recording_path(self, name: str) -> Optional[Path]:
        """安全获取录制文件路径 (防止路径穿越)"""
        if not name.endswith(".wav") or "/" in name or "\\" in name:
            return None
        p = RECORDINGS_DIR / name
        return p if p.exists() else None

    def _write_frame_to_wav(self, per_channel) -> None:
        """把 (4, 1024) float32 写入 WAV (交错 int16), 只入缓冲不写盘"""
        with self._rec_lock:
            if not self.recording or self._rec_wav is None:
                return
            # (4,1024) -> 交错 (4096,) -> int16 bytes
            # per_channel 是 [-1,1] 浮点, 必须先放大到 int16 量纲
            inter = per_channel.T.reshape(-1) * 32768.0
            pcm = np.clip(inter, -32768, 32767).astype("<i2")
            data = pcm.tobytes()
            self._rec_pending += data
            self._rec_bytes += len(data)

    def _rec_writer_loop(self) -> None:
        """录制落盘线程: 每 300ms 把缓冲刷到 WAV, 不占用 TCP 接收线程"""
        while True:
            self._rec_writer_wake.wait(timeout=0.3)
            self._rec_writer_wake.clear()
            self._flush_recordings()

    def _flush_recordings(self) -> None:
        # 取数据时只短暂持锁, 真正的 writeframes 在锁外做,
        # 保证即便写盘被系统卡住也不会阻塞 TCP 线程。
        with self._rec_lock:
            data = bytes(self._rec_pending) if self._rec_pending else b""
            self._rec_pending.clear()
            wav = self._rec_wav if self.recording else None
        if data and wav is not None:
            with self._rec_io_lock:
                try:
                    wav.writeframes(data)
                except Exception:
                    pass

        with self._multi_lock:
            batches = []
            for i, buf in enumerate(self._multi_pending):
                if buf and i < len(self._multi_wavs):
                    batches.append((self._multi_wavs[i], bytes(buf)))
                    buf.clear()
        if batches:
            with self._multi_io_lock:
                for w, data in batches:
                    try:
                        w.writeframes(data)
                    except Exception:
                        pass

    # -------------------- 回调 (TCP 线程) --------------------
    def _on_status(self, state: str, msg: str) -> None:
        self.state = state
        self.status_msg = msg
        # 广播状态变化
        self._broadcast({
            "type": "status",
            "state": state,
            "msg": msg,
            "host": self.host,
            "port": self.port,
            "transport": self.transport,
            "serial_port": self.serial_port,
        })

    def _on_frame(self, per_channel, meta: FrameMeta,
                  stream_info: StreamInfo) -> None:
        if self.stream_info is None:
            self.stream_info = stream_info
        # 采样率可能随固件配置变化 (CH340 16kHz / CH343 48kHz), 同步定位器换算系数
        try:
            if self._localizer is not None and stream_info.sample_rate:
                self._localizer.set_fs(stream_info.sample_rate)
        except Exception:
            pass
        # 统计从 TCP 客户端取
        if self._client:
            self.frames = self._client.frames
            self.lost = self._client.lost
            self.bytes_pcm = self._client.bytes_pcm

        # ===================== 工作流: 降噪 → 分类/识别 =====================
        # 关键设计: 绝不在 TCP 接收线程同步跑模型推理, 否则会阻塞
        # 帧接收 → 丢帧 → 声源定位拿到不连续音频 → 角度错乱 + 卡顿。
        #
        # 性能优化: 整帧只做一次下混 (mono_raw), 复用于降噪/分类/识别/ASR,
        # 避免每个模块各自 mean(axis=0)。
        #
        #   sequential: 原始音频入降噪队列(非阻塞), worker 降噪后回调喂分类/识别
        #   parallel:   分类/识别吃原始音频, 降噪音频入队列(供录制/输出)
        #   off:        不降噪; 分类/识别仅在启用时吃原始音频

        # 判断是否需要单声道 (降噪或任一下游模块启用)
        need_mono = (self.denoise_enabled
                     or self.classifier_enabled
                     or self.bird_enabled
                     or self.speaker_enabled
                     or self.asr_enabled
                     or self.tracker.enabled)
        mono_raw = None
        if need_mono:
            try:
                # tcp_client 已按帧头 bits 把 PCM 归一到 [-1,1],
                # 此处只做下混, 不可再除以 32768 (否则变成 ~1e-5 的静音,
                # CLAP/CAM++/ASR/DFSMN 全部失效)。
                mono_raw = per_channel.mean(axis=0).astype(np.float32)
            except Exception:
                mono_raw = None

        # ===================== DSP 处理链 (AEC/ANC/AGC/约束) =====================
        # 定位器 (GCC-PHAT) 吃原始 per_channel, 不受 DSP 处理影响;
        # DSP 管线处理后的 mono 用于降噪/分类/识别/录制等下游模块。
        dsp_mono = None
        if self.dsp_enabled and self._dsp_pipeline is not None:
            try:
                enhanced = self._dsp_pipeline.process(per_channel)
                if enhanced is not None and enhanced.size > 0:
                    dsp_mono = enhanced.reshape(-1).astype(np.float32)
            except Exception:
                dsp_mono = None

        if self.denoise_enabled:
            # 非阻塞入队, 立即返回
            if mono_raw is not None:
                try:
                    self.suppressor.ingest_samples(mono_raw)
                except Exception:
                    pass
            # parallel: 分类/识别吃原始单声道 (sequential 由降噪回调喂数据)
            if self.denoise_mode == "parallel":
                if mono_raw is not None:
                    if self.classifier_enabled:
                        self.classifier.ingest_frame(mono_raw)
                    if self.speaker_enabled:
                        self.recognizer.ingest_frame(mono_raw)
                    if self.asr_enabled:
                        self.asr.ingest_frame(mono_raw)
            # sequential: 分类/识别由 _on_denoised 回调喂降噪后音频, 此处不喂
        else:
            # off: 分类/识别仅在启用时吃原始单声道
            if mono_raw is not None:
                if self.classifier_enabled:
                    self.classifier.ingest_frame(mono_raw)
                if self.speaker_enabled:
                    self.recognizer.ingest_frame(mono_raw)
                if self.asr_enabled:
                    self.asr.ingest_frame(mono_raw)

        # 鸟叫检测: 始终吃原始单声道 (降噪会削弱高频鸟鸣特征)
        if self.bird_enabled and mono_raw is not None:
            try:
                self.bird_detector.ingest_frame(mono_raw)
            except Exception:
                pass

        # 录制写入 (每帧, 不受广播限频影响, 保证音频完整)
        if self.recording:
            self._write_frame_to_wav(per_channel)
        # 4 麦独立录制: 同一帧的 4 路原始数据分别写盘, 与定位/降噪无关
        if self.multi_recording:
            self._write_frame_to_multi_wav(per_channel)

        # 定位
        result = self._localizer.ingest_frame(per_channel)
        # 鸟叫门控: 开启后未检测到鸟叫时, 清空定位输出 (雷达/电机都不动)
        bird_gated = self.bird_enabled and not self._bird_gate_active
        if bird_gated:
            result.vad_active = False
            result.confidence = 0.0
            result.is_speech = False
            result.voice_prob = 0.0
        self._last_result = result

        # 多说话人跟踪: 每帧喂 DOA 结果 + 单声道给 tracker
        # (tracker 内部仅在人声帧聚类, 静音帧只清理超时槽位)
        if self.tracker.enabled and not bird_gated:
            try:
                self.tracker.update(result, mono_raw)
            except Exception:
                pass

        # 方形 4 麦阵列: 波束约束 + 人声增强 + 降噪 (复用同一条 4 麦流)
        if self.sq4_enabled:
            try:
                sq4 = self._ensure_sq4()
                sq4.ingest_frame(per_channel)
                now_sq = time.time()
                if now_sq - self._last_sq4_ts >= 0.1:
                    self._last_sq4_ts = now_sq
                    self._broadcast({"type": "square4", "enabled": True,
                                     **sq4.snapshot()})
            except Exception:
                pass

        # 限频广播 (~20Hz): 每 50ms 至多一次
        now = time.time()
        if now - self._last_ts < 0.05:
            return
        self._last_ts = now

        # 录制实时统计
        rec_sec = (now - self._rec_start) if self.recording else 0
        rec_mb = self._rec_bytes / 1e6
        # 4 麦独立录制实时统计
        multi_sec = (now - self._multi_start) if self.multi_recording else 0
        multi_mb = sum(self._multi_bytes) / 1e6

        payload = {
            "type": "frame",
            "t": round(now - self.t0, 2),
            "az": round(result.az_deg, 1),
            "confidence": round(result.confidence, 3),
            "snr": round(result.snr_db, 1),
            "vad": int(result.vad_active),
            "tdoa_x": result.tdoa_x,
            "tdoa_y": result.tdoa_y,
            "cos_est": round(result.cos_est, 3),
            "sin_est": round(result.sin_est, 3),
            "levels": [round(l, 1) for l in result.levels_db],
            "frames": self.frames,
            "lost": self.lost,
            "mb": round(self.bytes_pcm / 1e6, 2),
            "window_ready": result.window_ready,
            # VAD 详细数据
            "vad_energy": round(result.vad_energy_db, 1),
            "vad_noise": round(result.vad_noise_db, 1),
            "vad_hangover": result.vad_hangover,
            "vad_threshold": result.vad_threshold_db,
            # 人声 VAD
            "voice_prob": round(result.voice_prob, 3),
            "is_speech": bool(result.is_speech),
            "voice_vad_ready": bool(result.voice_vad_ready),
            # 人声 VAD 开关状态 (前端实时同步, 避免 server 重启后不同步)
            "voice_vad_enabled": bool(self.voice_vad_enabled),
            # 录制状态 (4ch 交错)
            "recording": self.recording,
            "rec_sec": round(rec_sec, 1),
            "rec_mb": round(rec_mb, 2),
            "rec_filename": self._rec_filename,
            # 4 麦独立录制状态
            "multi_recording": self.multi_recording,
            "multi_sec": round(multi_sec, 1),
            "multi_mb": round(multi_mb, 2),
            "multi_filenames": list(self._multi_filenames),
            # 多说话人跟踪 (仅 tracker 启用时才填充, 避免无谓开销)
            "active_speakers": (self.tracker.get_active_speakers()
                                 if self.tracker.enabled else []),
            "tracker_enabled": bool(self.tracker.enabled),
            # 鸟叫门控 (前端雷达/状态同步)
            "bird_enabled": bool(self.bird_enabled),
            "bird_active": bool(self._bird_gate_active),
            "bird_score": round(float(
                self._last_bird.get("bird_score") or 0.0), 3),
            "bird_species": self._last_bird.get("species", ""),
        }
        self._broadcast(payload)

        # ---- 下行推送给 ESP32 驱动步进电机 (节流) ----
        if (self._client is not None and result.window_ready
                and not bird_gated):
            az = float(result.az_deg)
            d_az = abs((az - self._last_az_push + 180.0) % 360.0 - 180.0)
            if (d_az >= self.az_push_min_delta
                    and (now - self._last_az_push_ts) >= self.az_push_min_interval):
                if self._client.send_angle(az):
                    self._last_az_push = az
                    self._last_az_push_ts = now

    # -------------------- 广播 --------------------
    def _broadcast(self, data: dict) -> None:
        """向所有 WebSocket 客户端广播 (跨线程安全)"""
        if not self._ws_clients or self._loop is None:
            return
        # 清洗 numpy 标量, 否则 json.dumps 抛 TypeError 导致 WS 静默断流
        # (payload 含 _to_dict(DoaResult), is_speech 等字段是 np.bool_)
        try:
            msg = json.dumps(_clean_numpy(data), ensure_ascii=False)
        except Exception:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._async_broadcast(msg), self._loop)
        except Exception:
            pass

    async def _async_broadcast(self, msg: str) -> None:
        dead = []
        for ws in list(self._ws_clients):
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)

    # -------------------- 查询 --------------------
    def status(self) -> dict:
        return _clean_numpy({
            "state": self.state,
            "msg": self.status_msg,
            "host": self.host,
            "port": self.port,
            "transport": self.transport,
            "serial_port": self.serial_port,
            "stream": ({"sample_rate": self.stream_info.sample_rate,
                        "channels": self.stream_info.channels,
                        "bits": self.stream_info.bits}
                       if self.stream_info else None),
            "frames": self.frames,
            "lost": self.lost,
            "mb": round(self.bytes_pcm / 1e6, 2),
            "uptime": round(time.time() - self.t0, 1) if self.t0 else 0,
            "config": {
                "win_frames": self.win_frames,
                "vad_db": self.vad_db,
                "invert": self.invert,
                "voice_vad_enabled": self.voice_vad_enabled,
            },
            "recording": self.recording,
            "rec_filename": self._rec_filename,
            "rec_sec": round(time.time() - self._rec_start, 1) if self.recording else 0,
            "rec_mb": round(self._rec_bytes / 1e6, 2),
            # 4 麦独立录制
            "multi_recording": self.multi_recording,
            "multi_filenames": list(self._multi_filenames),
            "multi_sec": round(time.time() - self._multi_start, 1) if self.multi_recording else 0,
            "multi_mb": round(sum(self._multi_bytes) / 1e6, 2),
            "last": (_to_dict(self._last_result) if self._last_result else None),
            # 音频分类器
            "classifier": self.classifier_status(),
            # 鸟叫检测门控
            "bird": self.bird_status(),
            # 说话人识别
            "speaker": self.speaker_status(),
            # 语音识别
            "asr": self.asr_status(),
            # 降噪
            "denoise": self.denoise_status(),
            # 多说话人跟踪器 (增强定位)
            "tracker": self.tracker_status(),
        })


def _clean_numpy(obj):
    """递归把 numpy 标量转成 Python 原生类型, 避免 JSON 序列化
    TypeError: Object of type bool_/float32/int64 is not JSON serializable.
    asdict(DoaResult) 会保留 numpy 字段 (is_speech: np.bool_, az_deg: np.float32),
    连接麦克风后 status().last 触发 500 即此因。"""
    if isinstance(obj, dict):
        return {k: _clean_numpy(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean_numpy(v) for v in obj]
    if isinstance(obj, np.generic):
        return obj.item()
    return obj


def _to_dict(r: DoaResult) -> dict:
    d = asdict(r)
    return d


# 全局单例
manager = SessionManager()
