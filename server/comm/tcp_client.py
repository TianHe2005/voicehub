#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ESP32-S3 4MIC TCP 客户端 (配合固件 main/mic_stream.c)

由 tcp_mic_recv.py / sound_localizer.py 重构: 后台线程接收 AUD1 帧,
通过回调把 (per_channel_pcm, frame_meta) 投递给上层 (定位器/管理器)。

协议: [22字节帧头][PCM]  帧头 struct "<IIIHBBHHH"
  magic(4) seq(4) ts_ms(4) sample_rate(2) channels(1) bits(1)
  payload_len(2) flags(2) hdr_len(2), magic = "AUD1"(0x31445541)
"""
from __future__ import annotations

import socket
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional

# 帧头: magic, seq, ts_ms, sample_rate, channels, bits, payload_len, flags, hdr_len
HDR_FMT = struct.Struct("<IIIHBBHHH")
HDR_SIZE = HDR_FMT.size  # 22
MAGIC = 0x31445541       # "AUD1"
MAGIC_BYTES = struct.pack("<I", MAGIC)

# ---- 下行控制协议 (服务器 -> ESP32) ----
CTRL_MAGIC = 0x4C525443  # "CTRL"
CTRL_LEN = 12
CTRL_FMT = struct.Struct("<IBBHf")  # magic(4) cmd(1) flags(1) reserved(2) angle(4)

CTRL_CMD_SET_ANGLE = 0x01
CTRL_CMD_STOP      = 0x02
CTRL_CMD_HOME      = 0x03

DEFAULT_PORT = 8888


@dataclass
class FrameMeta:
    seq: int
    ts_ms: int
    sample_rate: int
    channels: int
    bits: int
    flags: int
    valid: bool          # flags bit0
    payload_len: int


@dataclass
class StreamInfo:
    """首帧确定的流信息"""
    sample_rate: int
    channels: int
    bits: int


def local_ip() -> str:
    """返回本机默认网卡的 IP (UDP connect 不发包, 仅查路由表)"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def scan_devices(port: int = DEFAULT_PORT, timeout: float = 0.25,
                 on_progress: Optional[Callable[[str], None]] = None) -> list[str]:
    """扫描本机所在 /24 网段, 找监听 port 的 ESP32, 返回命中 IP 列表"""
    my = local_ip()
    prefix = my.rsplit(".", 1)[0]
    if on_progress:
        on_progress(f"扫描 {prefix}.1~254:{port} (本机 {my})")
    hosts = [f"{prefix}.{i}" for i in range(1, 255)]

    def probe(h):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            return h if s.connect_ex((h, port)) == 0 else None
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=64) as ex:
        hits = [h for h in ex.map(probe, hosts) if h]
    return hits


def _resync(buf: bytearray) -> bytearray:
    """帧头失步时, 丢弃 magic 之前的脏数据, 定位下一个帧头"""
    idx = buf.find(MAGIC_BYTES)
    if idx < 0:
        return buf[-3:] if len(buf) >= 3 else bytearray()
    return buf[idx:]


class MicTcpClient:
    """ESP32 MIC TCP 接收客户端 (后台线程)

    on_frame(per_channel, meta, stream_info): 每收到一帧调用
        per_channel: np.ndarray shape (channels, frame_samples) float32
                     按帧头 bits 自动从 int16/int32 解码归一到 [-1,1]
        meta: FrameMeta
        stream_info: StreamInfo (首帧后非 None)
    on_status(state, msg): 状态变化回调
        state: "connecting"|"connected"|"streaming"|"error"|"closed"

    参数化:
        channels: 期望通道数 (默认 4; 7麦设备为 8, 其中 ch7 恒 0)
        frame_samples: 每声道每帧样本数 (默认 1024)
        bits: 期望位深 (默认 16; 7麦固件升级后为 24, 实际 TCP 里按 32bit 对齐传输)
              若传 0 或 None, 则接受帧头声明的 bits 做自适应解码 (推荐!)
    """

    def __init__(self, host: str, port: int = DEFAULT_PORT,
                 on_frame: Optional[Callable] = None,
                 on_status: Optional[Callable] = None,
                 channels: int = 4, frame_samples: int = 1024,
                 bits: int = 16):
        self.host = host
        self.port = port
        self.on_frame = on_frame
        self.on_status = on_status
        self.channels = int(channels)
        self.frame_samples = int(frame_samples)
        self.bits = int(bits) if bits else 0   # 0 = 自适应

        # 运行期状态 (start() 前必须已存在, running/stop 会访问)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._sock_lock = threading.Lock()   # 保护 socket 发送/关闭
        self.stream_info: Optional[StreamInfo] = None
        self.frames = 0
        self.lost = 0
        self.bytes_pcm = 0
        self.last_seq: Optional[int] = None
        self.t0 = time.time()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._sock = None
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
        with self._sock_lock:
            try:
                if self._sock:
                    self._sock.close()
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=2.0)
        self._sock = None
        self._thread = None

    def _emit_status(self, state: str, msg: str = "") -> None:
        if self.on_status:
            try:
                self.on_status(state, msg)
            except Exception:
                pass

    def _run(self) -> None:
        import numpy as np
        self._emit_status("connecting", f"连接 {self.host}:{self.port} ...")
        try:
            sock = socket.create_connection((self.host, self.port), timeout=5)
            sock.settimeout(5)
        except (OSError, socket.timeout) as e:
            self._emit_status("error", f"连接失败: {e}")
            return
        with self._sock_lock:
            self._sock = sock

        self._emit_status("connected", "已连接, 等待音频流...")
        buf = bytearray()
        try:
            while not self._stop.is_set():
                # ---- 取够一帧头 (22字节) ----
                while len(buf) < HDR_SIZE:
                    data = self._recv_chunk(sock)
                    if data is None:
                        return
                    buf += data

                magic, seq, ts_ms, sr_h, ch_h, bits_h, plen, flags, hdr_len = \
                    HDR_FMT.unpack_from(buf, 0)
                if magic != MAGIC or hdr_len < HDR_SIZE:
                    buf = _resync(buf)
                    continue

                # 硬校验通道数 (阵列几何是固定的)
                if ch_h != self.channels:
                    buf = _resync(buf[4:])
                    continue

                # bits 动态对齐: 固件升级前后 payload bytes-per-sample 可能是 2 或 4
                bytes_per_samp = bits_h // 8 if bits_h in (16, 24, 32) else (2 if bits_h < 20 else 4)
                expected_plen = self.channels * self.frame_samples * bytes_per_samp
                if plen != expected_plen:
                    buf = _resync(buf[4:])
                    continue

                # ---- 取够整帧 (帧头 + PCM) ----
                need = hdr_len + plen
                while len(buf) < need:
                    data = self._recv_chunk(sock)
                    if data is None:
                        return
                    buf += data

                payload = bytes(buf[hdr_len:need])
                del buf[:need]

                # ---- 首帧: 记录流信息 ----
                if self.stream_info is None:
                    self.stream_info = StreamInfo(sr_h, ch_h, bits_h)
                    self._emit_status("streaming",
                                      f"音频流: {sr_h}Hz {bits_h}bit {ch_h}通道 "
                                      f"({plen}B/帧, {bytes_per_samp}B/样本)")

                # ---- 丢帧检测 ----
                if self.last_seq is not None:
                    gap = (seq - self.last_seq - 1) & 0xFFFFFFFF
                    if seq > self.last_seq and 0 < gap < 0x100000:
                        self.lost += gap
                self.last_seq = seq

                # ---- 解码: 按帧头 bits 选 dtype + 归一到 [-1, 1] float32 ----
                if bytes_per_samp == 2:
                    raw = np.frombuffer(payload, dtype="<i2").astype(np.float32)
                    raw /= 32768.0
                else:   # 24bit 在 TCP 中按 32bit 对齐 (ESP32-S3 I2S TDM 天然返回)
                    raw = np.frombuffer(payload, dtype="<i4").astype(np.float32)
                    # 24bit 有效位在低 24 位, 高 8 位是符号扩展 — 右移 8 再除 2^23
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

        except (ConnectionError, socket.timeout, OSError) as e:
            if not self._stop.is_set():
                self._emit_status("error", f"连接异常: {e}")
        finally:
            self._emit_status("closed", "连接已关闭")

    def _recv_chunk(self, sock: Optional[socket.socket] = None) -> Optional[bytes]:
        sock = sock or self._sock
        if sock is None:
            return None
        try:
            data = sock.recv(65536)
        except socket.timeout:
            if self._stop.is_set():
                return None
            return b""
        except OSError:
            return None
        if not data:
            if not self._stop.is_set():
                self._emit_status("error", "ESP32 关闭了连接")
            return None
        return data

    # ==================== 下行控制 (服务器 -> ESP32) ====================

    def send_ctrl(self, cmd: int, angle_deg: float = 0.0) -> bool:
        """发送下行控制帧 (线程安全, 与 recv 线程共用同一 socket)

        Args:
            cmd: CTRL_CMD_SET_ANGLE / CTRL_CMD_STOP / CTRL_CMD_HOME
            angle_deg: 目标角度 (仅 SET_ANGLE 有效)

        Returns:
            True if send ok
        """
        frame = CTRL_FMT.pack(CTRL_MAGIC, cmd, 0, 0, float(angle_deg))
        with self._sock_lock:
            if self._sock is None:
                return False
            try:
                self._sock.sendall(frame)
                return True
            except (OSError, BrokenPipeError):
                return False

    def send_angle(self, angle_deg: float) -> bool:
        """快捷方法: 把声源定位角度推给 ESP32 驱动步进电机"""
        return self.send_ctrl(CTRL_CMD_SET_ANGLE, angle_deg)
