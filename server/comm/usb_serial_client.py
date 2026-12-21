#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ESP32-S3 4MIC/7MIC 串口客户端 (配合固件 usb_mic4.c / mic_stream_uart.c / s3_7mic_usb)

设备侧既支持 ESP32-S3 原生 USB Serial/JTAG (Windows 10/11 自带驱动, 免驱),
也支持外接 USB 转串口桥 (CH340/CH343/CH9102/CH350 等, 需装对应驱动) ——
两者在 PC 上都表现为普通 COM 口, 本客户端用 pyserial 打开即可, 协议完全一致。
注意: 外接 UART 桥时波特率必须与固件一致 (固件 mic_stream_uart.c 默认 4000000),
      原生 USB CDC 虚拟串口则忽略波特率。

7 麦 USB 固件 (s3_7mic_usb) 使用 channels=8 / frame_samples=1024 / bits=16。

协议与 TCP 版完全一致 (直接复用 tcp_client 里的常量):
  上行: [22字节帧头 "<IIIHBBHHH"][交错 int16 PCM]
  下行: [12字节 "<IBBHf" CTRL 帧]

对外接口与 MicTcpClient 保持一致, manager 可以无差别替换。
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

import numpy as np

from .tcp_client import (
    CTRL_CMD_SET_ANGLE,
    CTRL_FMT,
    CTRL_MAGIC,
    HDR_FMT,
    HDR_SIZE,
    MAGIC,
    FrameMeta,
    StreamInfo,
    _resync,
)

# 自动挑选"音频设备"串口: ESP32-S3 原生 USB Serial/JTAG (VID 303A) +
# 常见外接 USB 转串口桥 (CH340/CH343/CH9102/CH350 = VID 1A86, CP210x = VID 10C4, FTDI = VID 0403)
_ESP_VID_HINTS = ("303A", "ESP32", "USB JTAG", "USB 串行", "USB Serial", "USB-SERIAL",
                  "1A86", "CH340", "CH343", "CH9102", "CH350",
                  "10C4", "CP210", "0403", "FTDI", "FT232")


def list_serial_ports() -> list[dict]:
    """列出本机串口, 供前端下拉框使用"""
    from serial.tools import list_ports
    return [
        {
            "device": p.device,
            "description": p.description or "",
            "hwid": p.hwid or "",
            "likely_esp32": _is_esp32_port(p),
        }
        for p in list_ports.comports()
    ]


def _is_esp32_port(p) -> bool:
    text = f"{p.hwid or ''} {p.description or ''} {p.manufacturer or ''}".upper()
    return any(h.upper() in text for h in _ESP_VID_HINTS)


def auto_detect_port() -> Optional[str]:
    """自动挑选 ESP32-S3 的 USB 串口; 找不到返回 None"""
    ports = list_serial_ports()
    esp = [p["device"] for p in ports if p["likely_esp32"]]
    if len(esp) == 1:
        return esp[0]
    if not esp and len(ports) == 1:
        return ports[0]["device"]
    return None


class MicUsbSerialClient:
    """ESP32 MIC USB 串口接收客户端 (后台线程, 接口同 MicTcpClient)"""

    transport = "usb"

    def __init__(self, port: str, baudrate: int = 115200,
                 on_frame: Optional[Callable] = None,
                 on_status: Optional[Callable] = None,
                 channels: int = 4, frame_samples: int = 1024,
                 bits: int = 16):
        self.port = port
        self.baudrate = int(baudrate)   # CDC 虚拟串口忽略; 外接 UART 桥必须与固件一致
        self.on_frame = on_frame
        self.on_status = on_status
        self.channels = int(channels)
        self.frame_samples = int(frame_samples)
        self.bits = int(bits) if bits else 0

        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._ser = None
        self._ser_lock = threading.Lock()
        self.stream_info: Optional[StreamInfo] = None
        self.frames = 0
        self.lost = 0
        self.bytes_pcm = 0
        self.last_seq: Optional[int] = None
        self.t0 = time.time()

    # ==================== 生命周期 ====================

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self.stream_info = None
        self.frames = 0
        self.lost = 0
        self.bytes_pcm = 0
        self.last_seq = None
        self.t0 = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._close_serial()
        if self._thread:
            self._thread.join(timeout=2.0)
        self._thread = None

    def _close_serial(self) -> None:
        with self._ser_lock:
            try:
                if self._ser is not None:
                    self._ser.close()
            except Exception:
                pass
            self._ser = None

    def _emit_status(self, state: str, msg: str = "") -> None:
        if self.on_status:
            try:
                self.on_status(state, msg)
            except Exception:
                pass

    # ==================== 接收线程 ====================

    def _run(self) -> None:
        import serial

        self._emit_status("connecting", f"打开 USB 串口 {self.port} ...")
        try:
            ser = serial.Serial(
                port=self.port,
                baudrate=self.baudrate,
                timeout=0.5,
                write_timeout=1.0,
            )
            # 7 麦 8ch@48kHz/16bit 约 768KB/s, 加大系统接收缓冲,
            # 避免 Python 线程抖动导致驱动缓冲溢出丢帧 (非 Windows 会抛异常, 忽略即可)
            try:
                ser.set_buffer_size(rx_size=256 * 1024)
            except Exception:
                pass
            # USB CDC 下 DTR/RTS 无实际作用, 显式拉低避免部分板子被复位
            try:
                ser.dtr = False
                ser.rts = False
            except Exception:
                pass
        except (serial.SerialException, OSError, ValueError) as e:
            self._emit_status("error", f"打开串口失败: {e}")
            return

        with self._ser_lock:
            self._ser = ser

        self._emit_status("connected", "串口已打开, 等待音频流...")
        buf = bytearray()
        try:
            while not self._stop.is_set():
                while len(buf) < HDR_SIZE:
                    data = self._read_chunk(ser)
                    if data is None:
                        return
                    buf += data

                magic, seq, ts_ms, sr_h, ch_h, bits_h, plen, flags, hdr_len = \
                    HDR_FMT.unpack_from(buf, 0)
                if magic != MAGIC or hdr_len < HDR_SIZE:
                    buf = _resync(buf)
                    continue

                if ch_h != self.channels:
                    buf = _resync(buf[4:])
                    continue

                bytes_per_samp = bits_h // 8 if bits_h in (16, 24, 32) else (2 if bits_h < 20 else 4)
                expected_plen = self.channels * self.frame_samples * bytes_per_samp
                if plen != expected_plen:
                    buf = _resync(buf[4:])
                    continue

                need = hdr_len + plen
                while len(buf) < need:
                    data = self._read_chunk(ser)
                    if data is None:
                        return
                    buf += data

                payload = bytes(buf[hdr_len:need])
                del buf[:need]

                if self.stream_info is None:
                    self.stream_info = StreamInfo(sr_h, ch_h, bits_h)
                    self._emit_status(
                        "streaming",
                        f"USB 音频流: {sr_h}Hz {bits_h}bit {ch_h}通道 "
                        f"({plen}B/帧, {bytes_per_samp}B/样本)",
                    )

                if self.last_seq is not None:
                    gap = (seq - self.last_seq - 1) & 0xFFFFFFFF
                    if seq > self.last_seq and 0 < gap < 0x100000:
                        self.lost += gap
                self.last_seq = seq

                if bytes_per_samp == 2:
                    raw = np.frombuffer(payload, dtype="<i2").astype(np.float32) / 32768.0
                else:
                    raw = np.frombuffer(payload, dtype="<i4").astype(np.float32)
                    raw = (raw / 256.0) / 8388608.0
                per = np.reshape(raw, (self.frame_samples, self.channels)).T

                self.frames += 1
                self.bytes_pcm += len(payload)

                meta = FrameMeta(
                    seq=seq, ts_ms=ts_ms, sample_rate=sr_h, channels=ch_h,
                    bits=bits_h, flags=flags, valid=bool(flags & 1),
                    payload_len=plen,
                )
                if self.on_frame:
                    try:
                        self.on_frame(per, meta, self.stream_info)
                    except Exception:
                        pass

        except Exception as e:
            if not self._stop.is_set():
                self._emit_status("error", f"串口读取异常: {e}（检查 USB 线/COM 口是否被其它程序占用）")
        finally:
            self._close_serial()
            self._emit_status("closed", "USB 串口已关闭")

    def _read_chunk(self, ser) -> Optional[bytes]:
        """读一段数据; 返回 None 表示连接结束/被停止"""
        try:
            n = ser.in_waiting
            data = ser.read(n if n else 1)
        except Exception:
            if not self._stop.is_set():
                self._emit_status("error", "串口已断开 (设备拔出?)")
            return None
        if not data and self._stop.is_set():
            return None
        return data

    # ==================== 下行控制 ====================

    def send_ctrl(self, cmd: int, angle_deg: float = 0.0) -> bool:
        """发送 12 字节 CTRL 帧 (线程安全)"""
        frame = CTRL_FMT.pack(CTRL_MAGIC, cmd, 0, 0, float(angle_deg))
        with self._ser_lock:
            if self._ser is None:
                return False
            try:
                self._ser.write(frame)
                self._ser.flush()
                return True
            except Exception:
                return False

    def send_angle(self, angle_deg: float) -> bool:
        return self.send_ctrl(CTRL_CMD_SET_ANGLE, angle_deg)
