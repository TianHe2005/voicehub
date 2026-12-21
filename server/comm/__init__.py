"""
io: 输入输出模块 (TCP/串口/媒体)

- tcp_client      ESP32 WiFi/TCP 客户端
- usb_serial_client  USB 虚拟串口客户端
- media_utils     WAV/MP3 编解码工具
"""

from .tcp_client import MicTcpClient, FrameMeta, StreamInfo, scan_devices, DEFAULT_PORT
from .media_utils import *

__all__ = [
    "MicTcpClient",
    "FrameMeta",
    "StreamInfo",
    "scan_devices",
    "DEFAULT_PORT",
]
