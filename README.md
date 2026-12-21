# VoiceHub — ESP32 麦克风阵列声源定位系统

> ESP32-S3 / ESP32-P4 麦克风阵列 + Python 上位机 + AI 语音模型的完整声源定位解决方案

## 功能概览

| 能力 | 说明 |
|------|------|
| **声源定位** | 4 麦 / 7 麦阵列，GCC-PHAT 时差估计算法，支持 WiFi/TCP 和 USB 串口双传输 |
| **自动追踪** | 旋转底座（28BYJ-48 步进电机），声源到达自动转向 |
| **鸟叫识别门控** | BirdNET v2.4 TFLite 推理，仅鸟类命中时触发定位，抑制引擎/人声/狗叫等干扰 |
| **说话人识别** | CAM++ 声纹嵌入 + SQLite 本地数据库，支持注册/比对 |
| **语音识别 (ASR)** | Qwen3-ASR 0.6B，通过 llama-server 本地推理 |
| **降噪 / VAD** | DFSMN 深度降噪 + Silero VAD 端点检测 |
| **Web 上位机** | FastAPI 后端 + 原生 JS 前端，雷达动态显示、角度置信度、串口状态面板 |

## 仓库结构

```
voicehub/
├── server/                      # Python 上位机 (FastAPI + 前端静态资源)
│   ├── main.py                  # 入口: python main.py  → http://localhost:8000
│   ├── manager.py               # 应用管理器 (设备会话 / WS 广播 / 电机指令)
│   ├── requirements.txt
│   ├── comm/                    # 通信层
│   │   ├── tcp_client.py        # WiFi/TCP 音频接收
│   │   ├── usb_serial_client.py # USB 虚拟串口接收 (7麦 USB 固件)
│   │   └── media_utils.py       # 音频帧解码 / PCM → float32
│   ├── core/                    # 定位算法
│   │   ├── localizer.py         # 4麦 GCC-PHAT
│   │   ├── localizer7.py        # 7麦阵列定位 + 轴对称精确解
│   │   ├── beamformer.py        # 自适应波束成形
│   │   └── square4.py           # 方形 4 麦阵列几何
│   ├── dsp/                     # 数字信号处理
│   │   ├── pipeline.py          # 处理流水线编排
│   │   ├── aec.py / agc.py / anc.py
│   │   └── waveform_constraint.py
│   ├── models/                  # AI 模型封装
│   │   ├── bird_detector.py     # BirdNET 鸟叫门控
│   │   ├── asr_recognizer.py    # Qwen3-ASR (llama-server 调用)
│   │   ├── audio_classifier.py  # CLAP zero-shot 分类
│   │   ├── speaker_recognizer.py# CAM++ 声纹
│   │   ├── voice_vad.py         # Silero VAD
│   │   └── noise_suppressor.py  # DFSMN 降噪
│   ├── tracker/
│   │   └── speaker_tracker.py   # 说话人追踪
│   ├── db/
│   │   └── speaker_db.py        # SQLite 声纹数据库
│   ├── static/                  # 前端 (index.html / localize7.html / 雷达面板)
│   ├── test/                    # 测试音频与脚本
│   └── start_asr_server.bat     # 一键启动 llama-server (Windows)
│
├── firmware/                    # ESP32-S3 基础固件 (I2S + 步进电机 + USB 麦)
│   └── main/
│       ├── mic_stream.c         # I2S/ES7210 双声道采集
│       ├── usb_mic4.c           # USB 免驱 4 麦虚拟串口
│       └── stepper_28byj48.c    # 步进电机驱动
│
├── s3_7mic_array/               # ESP32-S3 七麦阵列 WiFi 固件 ⭐ 主推荐
│   ├── main/
│   │   ├── app_main.c           # 双核架构: Core1 采集 / Core0 定位
│   │   ├── localizer.c          # 8192 点 FFT GCC-PHAT + 2-8kHz 带通 + EMA 角度平滑
│   │   ├── es7210_dual.c        # 双 ES7210 TDM 同步
│   │   └── board_config.h
│   └── release/flash_args.txt
│
├── s3_7mic_usb/                 # ESP32-S3 七麦 USB 串口版本
├── s3_7mic_wifi/                # ESP32-S3 七麦 WiFi 固件 (早期)
├── firmware-uart/               # UART 传输版本
├── firmware-p4/                 # ESP32-P4 麦克风固件
├── p4_7mic_array/               # ESP32-P4 七麦阵列
└── .gitignore
```

## 快速开始

### 1. 克隆 & 安装依赖

```bash
git clone https://github.com/TianHe2005/voicehub.git
cd voicehub/server

# 推荐国内镜像
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

### 2. 拷贝 ML 模型

仓库因体积原因 **不包含** 模型文件，部署时将以下目录手动放到 `server/` 下：

```
server/model/
├── BirdNET/BirdNET_GLOBAL_6K_V2.4_Labels.txt
├── BirdNET/BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite
├── speech_campplus/          # CAM++ 说话人识别权重
├── Qwen3-ASR-0.6B/           # ASR 模型 (配合 llama-server 使用)
├── silero_vad/silero_vad.jit
├── FSMN_VAD/
└── Noise_Cancelling/
```

### 3. 启动上位机

```bash
cd server
python main.py
# 访问 http://localhost:8000
```

### 4. 烧录固件

固件工程使用 ESP-IDF，推荐 ESP-IDF v5.3+：

```bash
# 以 s3_7mic_array 为例
cd s3_7mic_array
idf.py set-target esp32s3
idf.py build flash monitor
```

| 固件 | 适用硬件 | 传输方式 | 推荐场景 |
|------|----------|----------|----------|
| `s3_7mic_array` | ESP32-S3 + 双 ES7210 七麦板 | WiFi/TCP | 远距离鸟叫定位、正式部署 |
| `s3_7mic_usb` | ESP32-S3 + 七麦板 | USB 虚拟串口 | 桌面近距离调试、无需路由器 |
| `firmware-uart` | ESP32-S3 + 单 ES7210 | UART | 最简硬件验证 |

## 系统架构

```
┌─────────────────────────────────────────────────────┐
│  ESP32-S3 七麦阵列 (s3_7mic_array)                   │
│  ┌──────────────┐    ┌──────────────────────────┐    │
│  │ Core1: I2S   │───▶│ 8 通道 @ 48kHz @ 16bit   │    │
│  │ 采集任务      │    │ DMA → WiFi/TCP 或 USB     │    │
│  └──────────────┘    └────────────┬─────────────┘    │
└───────────────────────────────────┼──────────────────┘
                                    │
                                    ▼
┌─────────────────────────────────────────────────────┐
│  PC 上位机 (server/main.py)                          │
│                                                      │
│  comm/ ──▶ core/localizer7.py (GCC-PHAT → DOA)      │
│                  │                                    │
│                  ▼                                    │
│         models/bird_detector.py (BirdNET 门控)       │
│                  │                                    │
│                  ▼                                    │
│         manager.py ──▶ 步进电机指令 / WebSocket       │
│                                                      │
│  Web UI (静态) ←──── ws://radar / conf / SNR         │
└─────────────────────────────────────────────────────┘
```

### 7麦定位核心参数

| 参数 | 值 | 说明 |
|------|----|------|
| FFT 长度 | 8192 | 分辨率 Δf ≈ 5.86 Hz |
| 带通掩码 | 2–8 kHz | 抑制低频风噪、高频混叠 |
| 跳帧间隔 | 31 帧 / 330 ms | 输出频率 ≈ 3 Hz |
| 角度平滑 | EMA α=0.35 | cos/sin 域平滑，避免 360° 断裂 |
| 置信度 | 近 5 帧方向向量方差 | 反映方向时间稳定性 |
| BirdNET hangover | 4 s | 避免鸟叫停顿导致雷达闪烁 |

## 串口输出格式

固件运行时仅输出三行核心字段，方便上位机解析：

```
DOA: 142.3  conf: 0.86  SNR: 31.2
```

## 常见问题

**Q: Windows 下 `libiomp5md.dll already initialized` ?**

已在 `main.py` 开头设置 `KMP_DUPLICATE_LIB_OK=TRUE`，保持此环境变量即可。

**Q: `node_modules` 为什么不忽略？**

本仓库不含前端构建工具链，前端为原生 JS + CSS，直接通过 FastAPI StaticFiles 挂载。

**Q: 如何切换 WiFi 和 USB 传输？**

固件选择 `s3_7mic_array` (WiFi) 或 `s3_7mic_usb` (USB) 烧录；上位机 Web UI 连接面板中选择对应传输模式。

## License

MIT
