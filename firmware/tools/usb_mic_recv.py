#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ESP32-S3 4 麦 USB 免驱虚拟串口接收示例 (配合固件 main/usb_mic4.c)

免安装专用驱动: 插上 ESP32-S3 的 USB 口, Windows 10/11 会枚举出
"USB 串行设备 (COMx)" (VID 303A), 直接用 pyserial 打开即可。

用法:
  python usb_mic_recv.py --list                 # 列出串口
  python usb_mic_recv.py                        # 自动挑选 ESP32 串口并接收
  python usb_mic_recv.py -p COM5                # 指定串口
  python usb_mic_recv.py -p COM5 -o mic4.wav    # 边收边存 4 通道 WAV
  python usb_mic_recv.py -p COM5 --angle 90     # 接收同时下发目标角度
  python usb_mic_recv.py -p COM5 --seconds 10   # 采 10 秒后退出
"""
from __future__ import annotations

import argparse
import struct
import sys
import time
import wave
from typing import Optional

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("缺少 pyserial, 请先执行: pip install pyserial")

# ---- 协议常量 (与固件 usb_mic4.h 一致) ----
HDR_FMT = struct.Struct("<IIIHBBHHH")
HDR_SIZE = 22
MAGIC = 0x31445541                 # "AUD1"

CTRL_MAGIC = 0x4C525443            # "CTRL"
CTRL_FMT = struct.Struct("<IBBHf")
CTRL_CMD_SET_ANGLE = 0x01
CTRL_CMD_STOP = 0x02
CTRL_CMD_HOME = 0x03

CHANNELS = 4
FRAME_SAMPLES = 1024
SAMPLE_RATE = 48000


def list_serial_devices() -> None:
    ports = list(list_ports.comports())
    if not ports:
        print("没有发现串口")
        return
    print(f"{'设备':<10} {'VID:PID':<14} 描述")
    for p in ports:
        vidpid = f"{p.vid:04X}:{p.pid:04X}" if p.vid is not None else "-"
        print(f"{p.device:<10} {vidpid:<14} {p.description}")


def auto_port() -> Optional[str]:
    esp = [p.device for p in list_ports.comports()
           if p.vid == 0x303A or "JTAG" in (p.description or "")
           or "USB 串行" in (p.description or "")]
    if len(esp) == 1:
        return esp[0]
    if not esp:
        all_ports = [p.device for p in list_ports.comports()]
        if len(all_ports) == 1:
            return all_ports[0]
    return None


def open_port(port: str) -> serial.Serial:
    ser = serial.Serial(port=port, baudrate=115200, timeout=0.5, write_timeout=1.0)
    try:
        ser.dtr = False
        ser.rts = False        # 避免部分 S3 板子被控制线复位
    except Exception:
        pass
    return ser


def send_ctrl(ser: serial.Serial, cmd: int, angle: float = 0.0) -> None:
    ser.write(CTRL_FMT.pack(CTRL_MAGIC, cmd, 0, 0, float(angle)))
    ser.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description="ESP32-S3 4 麦 USB 免驱串口接收")
    ap.add_argument("-l", "--list", action="store_true", help="列出串口后退出")
    ap.add_argument("-p", "--port", help="串口名, 如 COM5")
    ap.add_argument("-o", "--wav", help="保存 4 通道 WAV 的文件名")
    ap.add_argument("--seconds", type=float, default=0.0, help="采集时长, 0=一直运行")
    ap.add_argument("--angle", type=float, help="连接后下发一次目标角度 (SET_ANGLE)")
    args = ap.parse_args()

    if args.list:
        list_serial_devices()
        return 0

    port = args.port or auto_port()
    if not port:
        list_serial_devices()
        print("\n未能自动确定串口, 请用 -p 指定")
        return 1

    ser = open_port(port)
    print(f"已打开 {port}, 等待音频流 (Ctrl+C 退出)...")
    if args.angle is not None:
        send_ctrl(ser, CTRL_CMD_SET_ANGLE, args.angle)
        print(f"已下发 SET_ANGLE {args.angle:.1f}")

    wf = None
    if args.wav:
        wf = wave.open(args.wav, "wb")
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)

    buf = bytearray()
    frames = lost = 0
    bytes_pcm = 0
    last_seq = None
    flags = 0
    stream_printed = False
    t0 = time.time()
    t_stat = t0
    bytes_stat = 0

    try:
        while True:
            if args.seconds and time.time() - t0 >= args.seconds:
                break

            chunk = ser.read(ser.in_waiting or 1)
            if chunk:
                buf += chunk
            else:
                continue

            # 解析出一帧就处理一帧
            while True:
                if len(buf) < HDR_SIZE:
                    break
                magic, seq, ts_ms, sr, ch, bits, plen, flags, hdr_len = \
                    HDR_FMT.unpack_from(buf, 0)
                if magic != MAGIC or ch != CHANNELS or bits != 16 \
                        or plen != CHANNELS * FRAME_SAMPLES * 2 or hdr_len < HDR_SIZE:
                    idx = buf.find(struct.pack("<I", MAGIC))
                    if idx < 0:
                        buf = buf[-3:]
                        break
                    del buf[:idx]
                    continue
                need = hdr_len + plen
                if len(buf) < need:
                    break

                payload = bytes(buf[hdr_len:need])
                del buf[:need]

                if not stream_printed:
                    print(f"音频流: {sr}Hz {bits}bit {ch}ch, {plen}B/帧, "
                          f"约 {sr * ch * 2 / 1024:.0f} KB/s")
                    stream_printed = True

                if last_seq is not None:
                    gap = (seq - last_seq - 1) & 0xFFFFFFFF
                    if seq > last_seq and 0 < gap < 0x100000:
                        lost += gap
                last_seq = seq
                frames += 1
                bytes_pcm += len(payload)
                bytes_stat += len(payload)

                if wf:
                    wf.writeframes(payload)

            now = time.time()
            if now - t_stat >= 1.0:
                kbps = bytes_stat / 1024.0 / (now - t_stat)
                print(f"帧 {frames}, 丢帧 {lost}, {bytes_pcm / 1024:.0f} KB, "
                      f"{kbps:.0f} KB/s, valid={bool(flags & 1)}")
                t_stat = now
                bytes_stat = 0
    except KeyboardInterrupt:
        pass
    except serial.SerialException as e:
        print(f"\n串口异常: {e}")
    finally:
        if wf:
            wf.close()
            print(f"WAV 已保存: {args.wav}")
        ser.close()
        print(f"共 {frames} 帧, {bytes_pcm / 1024:.0f} KB, 丢帧 {lost}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
