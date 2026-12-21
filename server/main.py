#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ESP32-S3 4MIC 麦克风阵列声源定位上位机 - FastAPI 后端

启动:
  cd server
  python main.py
  # 或: uvicorn main:app --host 0.0.0.0 --port 8000

前端: http://localhost:8000/
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# 兼容 `python main.py` 与 `python -m server.main` 两种启动方式
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 显式注册 ES Modules / 样式 MIME, 避免 Windows 下 .js 被当作 text/plain
# 导致 <script type="module"> 严格 MIME 检查失败
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")

# Windows 下 numpy(MKL) 与 torch 各自捆绑 libiomp5md.dll,
# 同时加载会触发 OMP: Error #15 (libiomp5md.dll already initialized).
# 必须在导入 numpy/torch(manager / voice_vad / asr_recognizer 等) 之前设置。
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, UploadFile, File, Form
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from manager import manager
from comm.tcp_client import DEFAULT_PORT

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    manager.set_loop(asyncio.get_running_loop())
    # 启动时自动连接 MySQL (不阻塞)
    try:
        manager.connect_db()
    except Exception:
        pass
    yield
    # 关闭前停止所有后台线程
    try:
        manager.configure_classifier(enabled=False)
    except Exception:
        pass
    try:
        manager.configure_bird(enabled=False)
    except Exception:
        pass
    try:
        manager.configure_speaker(enabled=False)
    except Exception:
        pass
    try:
        manager.configure_asr(enabled=False)
    except Exception:
        pass
    try:
        manager.configure_denoise(mode="off")
    except Exception:
        pass
    try:
        manager.disconnect7()
    except Exception:
        pass
    manager.disconnect()


app = FastAPI(title="4MIC 声源定位上位机", lifespan=lifespan)


@app.middleware("http")
async def no_cache_frontend(request: Request, call_next):
    """前端 HTML/JS/CSS 禁止缓存

    否则新增面板后浏览器仍用旧 main.js, 页面会停留在 HTML 初始文案
    (例如鸟叫面板一直显示"模型未加载"、开关点了没反应)。
    """
    response = await call_next(request)
    path = request.url.path.lower()
    if path == "/" or path.endswith((".html", ".js", ".css")):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# 静态资源 (html=True 允许目录索引)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


# ===================== 数据模型 =====================
class ConnectReq(BaseModel):
    host: str = ""
    port: int = DEFAULT_PORT
    win_frames: int = 4
    vad_db: float = 4.0
    invert: bool = False
    # transport: "tcp" | "serial" | "usb"
    #   serial/usb 走串口: ESP32 原生 USB 虚拟串口 (固件 usb_mic4.c)
    #   或外接 USB 转串口桥 CH340/CH343/CH350 (固件 mic_stream_uart.c), 波特率需与固件一致
    transport: str = "tcp"
    serial_port: str = ""
    baudrate: int = 115200


class ScanReq(BaseModel):
    port: int = DEFAULT_PORT


class Connect7Req(BaseModel):
    """7麦定位 (6+1 圆阵) 连接请求

    transport="tcp": WiFi/TCP (s3_7mic_wifi)
    transport="usb": ESP32-S3 原生 USB 虚拟串口 (s3_7mic_usb), 波特率忽略
    """
    host: str = ""
    port: int = DEFAULT_PORT
    win_frames: int = 2
    vad_db: float = 4.0
    invert: bool = False
    transport: str = "tcp"
    serial_port: str = ""
    baudrate: int = 115200


class VadReq(BaseModel):
    vad_db: float


class BeamformReq(BaseModel):
    """波束成形请求"""
    az_deg: float                      # 指定方位角 0~360°
    algo: str = "mvdr"                 # 'mvdr' | 'dsb' | 'bartlett'
    save_wav: bool = False             # 是否同时保存 WAV 到 recordings/


class ScanReq7(BaseModel):
    """扫角热力图请求"""
    n_az: int = 60                     # 扫角度数 (60 = 每 6°一格)
    algo: str = "mvdr"


class Square4ConfigReq(BaseModel):
    """方形 4 麦 (40mm 间距 / 50mm 板) 波束约束配置"""
    enabled: bool | None = None
    az_deg: float | None = None        # 主瓣方位 -90~90, 0 = 正前方
    el_deg: float | None = None        # 主瓣俯仰 -60~60, 0 = 水平
    algo: str | None = None            # 'dsb' | 'mvdr'
    denoise: bool | None = None        # 谱减噪声门
    agc: bool | None = None            # 远场自动增益
    hp_hz: float | None = None         # 高通, 滤贴墙低频


class Square4WavReq(BaseModel):
    """保存方形阵列增强音频"""
    sec: float = 5.0


class VoiceVadReq(BaseModel):
    """人声 VAD (Silero) 运行时开关"""
    enabled: bool


class ClassifierConfigReq(BaseModel):
    """音频分类器配置"""
    enabled: bool | None = None
    interval: float | None = None
    labels: list[str] | None = None


class BirdConfigReq(BaseModel):
    """鸟叫门控配置 (BirdNET): 仅检测到鸟叫时输出定位"""
    enabled: bool | None = None
    threshold: float | None = None    # 鸟叫置信度阈值 0.01~0.99
    interval: float | None = None     # 检测间隔秒 0.3~10
    hangover: float | None = None     # 命中后保持定位的秒数 0~30


class SpeakerConfigReq(BaseModel):
    """说话人识别配置"""
    enabled: bool | None = None
    interval: float | None = None
    threshold: float | None = None


class RegisterSpeakerReq(BaseModel):
    """注册说话人"""
    name: str
    wav_path: str
    description: str = ""


class SessionReq(BaseModel):
    """会话管理"""
    description: str = ""


class DenoiseConfigReq(BaseModel):
    """降噪配置"""
    mode: str | None = None  # 'off' / 'sequential' / 'parallel'


# ===================== DSP 处理链 (AEC / ANC / AGC / 波形约束) =====================
class DspConfigReq(BaseModel):
    """DSP 处理链配置 (各阶段可独立开关)"""
    enabled: bool | None = None
    enable_aec: bool | None = False          # 回声消除 (需要扬声器参考)
    enable_anc: bool | None = False          # 自适应降噪 (4麦融合维纳滤波)
    enable_agc: bool | None = False          # 自动增益控制 (多频段)
    enable_constraint: bool | None = False   # 波形约束 (峰值/频谱/THD)
    enable_beamform: bool | None = False     # 内置波束成形 (Square4 4麦)


@app.get("/api/dsp/status")
async def api_dsp_status():
    """查询 DSP 处理链状态 + 各阶段统计"""
    return JSONResponse({"ok": True, **manager.dsp_status()})


@app.post("/api/dsp/config")
async def api_dsp_config(req: DspConfigReq):
    """配置 DSP 处理链 (总开关 + 各阶段开关)"""
    return JSONResponse(manager.configure_dsp(
        enabled=req.enabled,
        enable_aec=req.enable_aec,
        enable_anc=req.enable_anc,
        enable_agc=req.enable_agc,
        enable_constraint=req.enable_constraint,
        enable_beamform=req.enable_beamform,
    ))


class AsrConfigReq(BaseModel):
    """语音识别 (ASR) 配置"""
    enabled: bool | None = None
    interval: float | None = None
    language: str | None = None  # ''=自动 / 'Chinese' / 'English'


class TrackerConfigReq(BaseModel):
    """多说话人跟踪器 (增强定位) 配置"""
    enabled: bool | None = None
    noise_filter: bool | None = None     # 噪声过滤开关 (人声门控)
    merge_deg: float | None = None       # 灵敏度: 聚类合并角度 5~60
    identity_threshold: float | None = None  # 身份余弦阈值 0~1


class TrackerCalibReq(BaseModel):
    """跟踪器校准测试"""
    test_type: str                       # 'single_point'/'multi_speaker'/'noise_reject'
    target_az: float | None = None       # single_point 目标角度
    duration: float = 3.0                # 采集秒数


# ===================== 页面 =====================
@app.get("/", response_class=HTMLResponse)
async def index():
    """返回前端单页"""
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return HTMLResponse(index_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>static/index.html 不存在</h1>", status_code=404)


# ===================== REST API =====================
@app.get("/api/status")
async def api_status():
    return JSONResponse(manager.status())


@app.post("/api/connect")
async def api_connect(req: ConnectReq):
    """连接 ESP32 (TCP 或串口: 原生 USB 虚拟串口 / 外接 CH340/CH343/CH350)"""
    result = manager.connect(
        host=req.host, port=req.port,
        win_frames=req.win_frames, vad_db=req.vad_db, invert=req.invert,
        transport=req.transport, serial_port=req.serial_port,
        baudrate=req.baudrate,
    )
    return JSONResponse(result)


@app.get("/api/serial/ports")
async def api_serial_ports():
    """列出本机串口, 供前端选择 ESP32 的免驱 USB 串口"""
    try:
        from usb_serial_client import list_serial_ports, auto_detect_port
        return JSONResponse({"ok": True, "ports": list_serial_ports(),
                             "auto": auto_detect_port()})
    except Exception as e:
        return JSONResponse({"ok": False, "msg": f"需要安装 pyserial: {e}",
                             "ports": [], "auto": None})


@app.post("/api/disconnect")
async def api_disconnect():
    return JSONResponse(manager.disconnect())


@app.post("/api/scan")
async def api_scan(req: ScanReq):
    """扫描设备 (在线程池执行, 避免阻塞事件循环)"""
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, manager.rescan, req.port)
    return JSONResponse(result)


@app.post("/api/vad")
async def api_set_vad(req: VadReq):
    """实时调整 VAD 阈值"""
    return JSONResponse(manager.set_vad_db(req.vad_db))


@app.post("/api/vad/voice")
async def api_set_voice_vad(req: VoiceVadReq):
    """开关人声 VAD (Silero)

    关闭后定位门控退化为能量 VAD (响声即定位);
    开启后仅人声触发定位。
    """
    return JSONResponse(manager.set_voice_vad_enabled(req.enabled))


# ===================== 音频分类器 API =====================
@app.get("/api/classifier/config")
async def api_classifier_status():
    """查询当前分类器配置 + 上次推理结果"""
    return JSONResponse({"ok": True, **manager.classifier_status()})


@app.post("/api/classifier/config")
async def api_classifier_config(req: ClassifierConfigReq):
    """修改分类器配置 (启停 / 间隔 / 标签)"""
    result = manager.configure_classifier(
        enabled=req.enabled,
        interval=req.interval,
        labels=req.labels,
    )
    return JSONResponse(result)


# ===================== 鸟叫门控 API (BirdNET) =====================
@app.get("/api/bird/config")
async def api_bird_status():
    """查询鸟叫门控配置 + 最近一次检测结果"""
    return JSONResponse({"ok": True, **manager.bird_status()})


@app.post("/api/bird/config")
async def api_bird_config(req: BirdConfigReq):
    """启停 / 调整鸟叫置信度阈值、检测间隔、保持时长"""
    result = manager.configure_bird(
        enabled=req.enabled,
        threshold=req.threshold,
        interval=req.interval,
        hangover=req.hangover,
    )
    return JSONResponse(result)


# ===================== 说话人识别 API =====================
@app.get("/api/speaker/config")
async def api_speaker_status():
    """查询说话人识别配置 + 状态"""
    return JSONResponse({"ok": True, **manager.speaker_status()})


@app.post("/api/speaker/config")
async def api_speaker_config(req: SpeakerConfigReq):
    """修改说话人识别配置 (启停 / 间隔 / 阈值)"""
    result = manager.configure_speaker(
        enabled=req.enabled,
        interval=req.interval,
        threshold=req.threshold,
    )
    return JSONResponse(result)


@app.post("/api/speaker/register")
async def api_register_speaker(req: RegisterSpeakerReq):
    """注册说话人: 从 WAV 提取 embedding 存入 MySQL"""
    # 异步执行 (modelscope 推理较慢)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None, manager.register_speaker,
        req.name, req.wav_path, req.description)
    return JSONResponse(result)


@app.get("/api/speaker/list")
async def api_speaker_list():
    """列出已注册说话人"""
    return JSONResponse({"ok": True, "speakers": manager.list_speakers()})


@app.delete("/api/speaker/{speaker_id}")
async def api_delete_speaker(speaker_id: int):
    """删除说话人"""
    return JSONResponse(manager.delete_speaker(speaker_id))


@app.post("/api/speaker/register-wav")
async def api_register_speaker_wav(
    file: UploadFile = File(...),
    name: str = Form(...),
    description: str = Form(""),
):
    """上传 WAV + 说话人名 → 自动注册"""
    import tempfile, os
    # 保存上传的文件
    ext = os.path.splitext(file.filename or "audio.wav")[1] or ".wav"
    fd, tmp_path = tempfile.mkstemp(suffix=ext, prefix="spk_")
    try:
        content = await file.read()
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, manager.register_speaker,
            name, tmp_path, description)
        return JSONResponse(result)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


# ===================== 会话 / 对话记录 API =====================
@app.post("/api/session/start")
async def api_session_start(req: SessionReq):
    """开始新会话"""
    return JSONResponse(manager.start_session(req.description))


@app.post("/api/session/stop")
async def api_session_stop():
    """结束当前会话"""
    return JSONResponse(manager.stop_session())


@app.get("/api/session/list")
async def api_session_list():
    """列出历史会话"""
    return JSONResponse({"ok": True, "sessions": manager.get_sessions()})


@app.get("/api/conversation/logs")
async def api_conversation_logs(session_id: str = None, limit: int = 100):
    """查询对话记录"""
    return JSONResponse({
        "ok": True,
        "logs": manager.get_conversation_logs(session_id, limit),
        "session_id": manager.session_id or "",
    })


@app.post("/api/db/connect")
async def api_db_connect():
    """手动连接 MySQL"""
    return JSONResponse(manager.connect_db())


# ===================== 降噪 API =====================
@app.get("/api/denoise/config")
async def api_denoise_status():
    """查询降噪配置 + 状态"""
    return JSONResponse({"ok": True, **manager.denoise_status()})


@app.post("/api/denoise/config")
async def api_denoise_config(req: DenoiseConfigReq):
    """修改降噪工作流模式

    mode: 'off' | 'sequential' | 'parallel'
    """
    return JSONResponse(manager.configure_denoise(req.mode))


# ===================== 语音识别 (ASR) API =====================
@app.get("/api/asr/config")
async def api_asr_status():
    """查询 ASR 配置 + 最近一次实时转写结果"""
    return JSONResponse({"ok": True, **manager.asr_status()})


@app.post("/api/asr/config")
async def api_asr_config(req: AsrConfigReq):
    """修改 ASR 配置 (启停 / 间隔 / 语言)"""
    result = manager.configure_asr(
        enabled=req.enabled,
        interval=req.interval,
        language=req.language,
    )
    return JSONResponse(result)


@app.post("/api/asr/transcribe")
async def api_asr_transcribe(
    file: UploadFile = File(...),
    language: str = Form(""),
):
    """上传音频/视频文件 → 离线转写 (本地 Qwen3-ASR)

    后端为 llama.cpp llama-server (默认 http://127.0.0.1:8080/v1,
    用 LMSTUDIO_BASE_URL 环境变量可覆盖)。LM Studio 0.4.x 的
    OpenAI 兼容 API 尚未支持音频转写端点, 故由 llama-server 承担。
    支持 wav/mp3/flac/m4a/ogg 等音频, 以及 mp4/mov/mkv/avi 等视频
    (视频自动提取音轨后转写)。

    language: ''=自动 / 'Chinese' / 'English'
    """
    import tempfile, os, time as _t
    ext = os.path.splitext(file.filename or "audio.wav")[1] or ".wav"
    fd, tmp_path = tempfile.mkstemp(suffix=ext, prefix="asr_")
    try:
        content = await file.read()
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, manager.transcribe_file, tmp_path, language)
        return JSONResponse(result)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


@app.post("/api/asr/transcribe-recording/{name}")
async def api_asr_transcribe_recording(name: str, language: str = ""):
    """转写一条已录制文件 (recordings/rec_*.wav)"""
    path = manager.recording_path(name)
    if path is None:
        return JSONResponse({"ok": False, "msg": "文件不存在"}, status_code=404)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None, manager.transcribe_file, str(path), language)
    return JSONResponse(result)


# ===================== 多说话人跟踪器 (增强定位) API =====================
@app.get("/api/tracker/status")
async def api_tracker_status():
    """查询跟踪器配置 + 当前活跃说话人"""
    return JSONResponse({"ok": True, **manager.tracker_status()})


@app.post("/api/tracker/config")
async def api_tracker_config(req: TrackerConfigReq):
    """配置跟踪器: 启停 / 噪声过滤 / 灵敏度 / 身份阈值"""
    result = manager.configure_tracker(
        enabled=req.enabled,
        noise_filter=req.noise_filter,
        merge_deg=req.merge_deg,
        identity_threshold=req.identity_threshold,
    )
    return JSONResponse(result)


# 兼容前端旧式 start/stop/reset 路径
@app.post("/api/tracker/start")
async def api_tracker_start():
    return JSONResponse(manager.configure_tracker(enabled=True))


@app.post("/api/tracker/stop")
async def api_tracker_stop():
    return JSONResponse(manager.configure_tracker(enabled=False))


@app.post("/api/tracker/reset")
async def api_tracker_reset():
    """重置所有槽位 (可视化清空)"""
    return JSONResponse(manager.tracker.reset())


@app.post("/api/tracker/calibrate")
async def api_tracker_calibrate(req: TrackerCalibReq):
    """启动一项校准测试

    test_type:
      'single_point'  - 单点定位 (需 target_az)
      'multi_speaker' - 多点分离
      'noise_reject'  - 抗噪
    """
    return JSONResponse(manager.calibrate_tracker(
        req.test_type, req.target_az, req.duration))


# ===================== 录制 API =====================
@app.post("/api/recording/start")
async def rec_start():
    """开始录制"""
    return JSONResponse(manager.start_recording())


@app.post("/api/recording/multi/start")
async def rec_multi_start():
    """开始 4 麦独立录制 (4 个单声道 WAV, 帧级同步)"""
    return JSONResponse(manager.start_multi_recording())


@app.post("/api/recording/multi/stop")
async def rec_multi_stop():
    """停止 4 麦独立录制"""
    return JSONResponse(manager.stop_multi_recording())


# ===================== 离线文件分析 API =====================
UPLOADS_DIR = STATIC_DIR / "uploads"


@app.get("/analyze", response_class=HTMLResponse)
async def analyze_page():
    """离线分析页面"""
    p = STATIC_DIR / "analyze.html"
    if p.exists():
        return HTMLResponse(p.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>analyze.html 不存在</h1>", status_code=404)


@app.get("/localize", response_class=HTMLResponse)
async def localize_page():
    """增强声源定位页面 (多说话人跟踪 + 校准)"""
    p = STATIC_DIR / "localize.html"
    if p.exists():
        return HTMLResponse(p.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>localize.html 不存在</h1>", status_code=404)


@app.get("/localize7", response_class=HTMLResponse)
async def localize7_page():
    """7麦定位页面 (6+1 圆阵 GCC-PHAT DOA)"""
    p = STATIC_DIR / "localize7.html"
    if p.exists():
        return HTMLResponse(p.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>localize7.html 不存在</h1>", status_code=404)


@app.get("/square4", response_class=HTMLResponse)
async def square4_page():
    """方形 4 麦页面 (40mm 间距 / 50mm 板, 波束约束 + 人声增强)"""
    p = STATIC_DIR / "square4.html"
    if p.exists():
        return HTMLResponse(p.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>square4.html 不存在</h1>", status_code=404)


# ===================== 方形 4 麦阵列 API =====================
@app.get("/api/square4/status")
async def api_square4_status():
    """方形阵列状态 + 最近一帧快照 (电平/波形/频谱/方向图)"""
    return JSONResponse(manager.square4_status())


@app.post("/api/square4/config")
async def api_square4_config(req: Square4ConfigReq):
    """启停 / 调整主瓣方向、算法、降噪、AGC、高通"""
    return JSONResponse(manager.configure_square4(
        enabled=req.enabled, az_deg=req.az_deg, el_deg=req.el_deg,
        algo=req.algo, denoise=req.denoise, agc=req.agc, hp_hz=req.hp_hz,
    ))


@app.post("/api/square4/wav")
async def api_square4_wav(req: Square4WavReq):
    """把最近 sec 秒的增强音频保存成 WAV"""
    return JSONResponse(manager.save_square4_wav(req.sec))


# ===================== 7麦定位 (6+1 圆阵) API =====================
@app.get("/api/localize7/status")
async def api_localize7_status():
    return JSONResponse(manager.status7())


@app.post("/api/localize7/connect")
async def api_localize7_connect(req: Connect7Req):
    """连接 7 麦设备 (与 4 麦路径互不影响)"""
    result = manager.connect7(
        host=req.host, port=req.port,
        win_frames=req.win_frames, vad_db=req.vad_db, invert=req.invert,
        transport=req.transport, serial_port=req.serial_port,
        baudrate=req.baudrate,
    )
    return JSONResponse(result)


@app.post("/api/localize7/disconnect")
async def api_localize7_disconnect():
    return JSONResponse(manager.disconnect7())


@app.post("/api/localize7/vad")
async def api_localize7_vad(req: VadReq):
    """实时调整 7 麦 VAD 阈值"""
    return JSONResponse(manager.set_vad_db7(req.vad_db))


# ===================== 7麦波束成形 API =====================
@app.post("/api/localize7/beamform")
async def api_localize7_beamform(req: BeamformReq):
    """指定方位角做波束成形, 返回增强音频 + 统计 + (可选)WAV 文件

    返回:
      mono / spectrum_db: numpy array, 用 np.save() 存或 WAV 导出
      peak / rms / cov_ready: 快速判断波束质量
      wav: 若 save_wav=True, 返回 {"filename": ..., "path": ..., "duration_s": ...}
    """
    algo = req.algo if req.algo in ("mvdr", "dsb", "bartlett") else "mvdr"
    result = manager.beamform7(az_deg=req.az_deg, algo=algo)
    if result.get("ok") and req.save_wav:
        wav = manager.save_beamform_wav7(az_deg=req.az_deg, algo=algo)
        result["wav"] = wav
    # 把 numpy array 序列化成 list (JSON 不能直接传 np.array)
    if "mono" in result and result["mono"] is not None:
        result["mono"] = result["mono"].tolist() if len(result["mono"]) <= 4096 else None
    if "spectrum_db" in result and result["spectrum_db"] is not None:
        result["spectrum_db"] = result["spectrum_db"].tolist()
    return JSONResponse(result)


@app.post("/api/localize7/scan")
async def api_localize7_scan(req: ScanReq7):
    """全角 0~360° 扫一圈, 返回角度-能量曲线 + 最强角度

    用于:
      1. 实时 DOA 兜底 (MVDR Capon 扫描, 比 GCC-PHAT 对宽带鸟叫更鲁棒)
      2. 前端雷达热力图
    """
    algo = req.algo if req.algo in ("mvdr", "dsb", "bartlett") else "mvdr"
    result = manager.scan7(n_az=req.n_az, algo=algo)
    if result.get("ok"):
        result["energy_norm_db"] = result["energy_norm_db"].tolist()
        result["angles"] = result["angles"].tolist()
    return JSONResponse(result)


@app.post("/api/localize7/save-wav")
async def api_localize7_save_wav(req: BeamformReq):
    """把指定角度的波束成形增强音频保存成 WAV"""
    algo = req.algo if req.algo in ("mvdr", "dsb", "bartlett") else "mvdr"
    return JSONResponse(manager.save_beamform_wav7(az_deg=req.az_deg, algo=algo))


@app.post("/api/analyze")
async def api_analyze(
    file: UploadFile = File(...),
    denoise: bool = Form(False),
    speaker: bool = Form(False),
    classify: bool = Form(False),
    asr: bool = Form(False),
    asr_language: str = Form(""),
):
    """上传录音/视频文件 -> 降噪 / 说话人识别 / 音频分类 / 语音转写

    上传文件保存到 static/uploads/, 视频会自动提取音轨 (ax_*.wav),
    降噪输出也在同目录, 前端可通过 /static/uploads/<name> 播放。
    """
    import tempfile
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    ext = os.path.splitext(file.filename or "audio.wav")[1] or ".wav"
    # 用时间戳命名, 避免冲突
    import time as _time
    stem = _time.strftime("%Y%m%d_%H%M%S")
    save_path = UPLOADS_DIR / f"up_{stem}{ext}"
    try:
        content = await file.read()
        with open(save_path, "wb") as f:
            f.write(content)
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, manager.analyze_file,
            str(save_path), denoise, speaker, classify, asr, asr_language)
        # 补充可访问 URL (供前端 <audio> 播放)
        result["original_url"] = f"/static/uploads/{os.path.basename(save_path)}"
        if result.get("converted_name"):
            # 视频提取出的音轨 wav (浏览器 <audio> 播放更可靠)
            result["original_audio_url"] = (
                f"/static/uploads/{result['converted_name']}")
        if result.get("denoised_name"):
            result["denoised_url"] = (
                f"/static/uploads/{result['denoised_name']}")
        return JSONResponse(result)
    except Exception as e:
        return JSONResponse({"ok": False, "msg": f"分析失败: {e}"})


@app.get("/api/analyze/speakers")
async def api_analyze_speakers():
    """分析页查询已注册说话人 (用于提示用户是否可做说话人识别)"""
    return JSONResponse({"ok": True, "speakers": manager.list_speakers()})


@app.post("/api/recording/stop")
async def rec_stop():
    """停止录制"""
    return JSONResponse(manager.stop_recording())


@app.get("/api/recordings")
async def rec_list():
    """列出已录制文件"""
    return JSONResponse(manager.list_recordings())


@app.get("/api/recording/download/{name}")
async def rec_download(name: str):
    """下载录制文件"""
    path = manager.recording_path(name)
    if path is None:
        return JSONResponse({"ok": False, "msg": "文件不存在"}, status_code=404)
    return FileResponse(str(path), filename=name,
                        media_type="audio/wav")


# ===================== WebSocket 实时流 =====================
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    manager.add_ws(ws)
    # 首次连接推送当前状态
    await ws.send_text('{"type":"hello","msg":"已连接上位机"}')
    try:
        st = manager.status()
        await ws.send_text(json.dumps({
            "type": "status", "state": st["state"], "msg": st["msg"],
        }, ensure_ascii=False))
    except Exception:
        pass
    try:
        while True:
            # 保持连接, 接收心跳/控制消息
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        manager.remove_ws(ws)


# ===================== 入口 =====================
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
