#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多说话人跟踪器: 方位聚类成槽位 + CAM++ 声纹身份映射

设计要点:
  1. 不基于响度定位。每帧仅当人声 VAD 判定 is_speech=True 时, 才把 DOA 方位
     角作为样本喂入在线聚类器。
  2. 在线聚类 (方位槽位): 新样本与现有槽位方位差 < merge_deg 则归入该槽位并
     EMA 更新方位, 否则新建槽位。槽位 hold_sec 无更新则消亡。
  3. 每槽位维护 3s 单声道环形缓冲。周期性 (每 2s) 对每活跃槽位提取 CAM++
     embedding, 与已注册说话人做余弦相似度比对, 映射身份。modelscope 不可用
     时槽位保持匿名 (纯方位模式)。
  4. 输出 active_speakers: [{slot_id, az_deg, confidence, voice_prob,
     speaker_id?, speaker_name?, last_seen_ts, samples,
     identity_confidence, ...}]。
  5. 噪声过滤开关、灵敏度 (merge_deg) 调节、校准、重置接口。

线程安全: update() 由 TCP 接收线程调用; identity 后台线程独立周期工作。
"""
from __future__ import annotations

import time
import threading
import numpy as np
from dataclasses import dataclass, field
from typing import Optional

# 阵列参数 (与 localizer 一致)
FS = 48000
# 槽位环形缓冲长度: 3s 单声道
SLOT_BUFFER_SEC = 3.0
SLOT_BUFFER_LEN = int(FS * SLOT_BUFFER_SEC)
# 身份解析周期
IDENTITY_INTERVAL = 2.0
# 槽位消亡超时 (无更新多久后清除)
HOLD_SEC = 3.0
# EMA 平滑系数
AZ_EMA_ALPHA = 0.3
# 默认聚类合并角 (灵敏度: 越小越敏感, 越大越易合并)
DEFAULT_MERGE_DEG = 25.0
# 噪声过滤: 启用时仅 is_speech=True 的样本入槽位 (即人声门控)
# 关闭时退化为能量 VAD 门控 (vad_active), 便于对比/调试
# 说话人识别阈值 (余弦相似度)
DEFAULT_IDENTITY_THRESHOLD = 0.31


@dataclass
class Slot:
    """方位槽位: 一个潜在说话人"""
    slot_id: int
    az_deg: float                # EMA 平滑后的当前方位
    confidence: float = 0.0      # 定位置信度 (来自 DOA)
    voice_prob: float = 0.0      # 人声概率 (来自 Silero VAD)
    last_seen_ts: float = 0.0    # 最近一次更新时间
    samples: int = 0             # 累计样本数
    # 身份
    speaker_id: Optional[int] = None
    speaker_name: str = ""
    identity_confidence: float = 0.0  # 身份匹配相似度
    # 3s 单声道环形缓冲 (预分配 ndarray + 写指针)
    buffer: np.ndarray = field(
        default_factory=lambda: np.zeros(SLOT_BUFFER_LEN, dtype=np.float32))
    buf_w: int = 0               # 写指针 (取模滚动)
    buf_filled: int = 0          # 已写入样本数 (用于判断是否够 3s)
    # 身份解析控制
    last_identity_ts: float = 0.0


def _angular_diff(a: float, b: float) -> float:
    """圆周角度差 (0~180)"""
    d = (a - b + 180.0) % 360.0 - 180.0
    return abs(d)


class SpeakerTracker:
    """多说话人跟踪器

    用法:
      tracker = SpeakerTracker(recognizer, db)
      tracker.start()
      # 每帧:
      tracker.update(doa_result, mono_raw)
      # 读取:
      speakers = tracker.get_active_speakers()
    """

    def __init__(self, recognizer, db):
        self._recognizer = recognizer
        self._db = db
        self._lock = threading.Lock()
        self._slots: list[Slot] = []
        self._next_slot_id = 1

        # 运行状态
        self.enabled = False
        self.noise_filter = True          # 默认开启人声门控
        self.merge_deg = DEFAULT_MERGE_DEG
        self.identity_threshold = DEFAULT_IDENTITY_THRESHOLD

        # 后台身份解析线程
        self._identity_thread: Optional[threading.Thread] = None
        self._identity_stop = threading.Event()
        self._last_identity_msg = ""

        # 校准状态
        self._calibrating = False
        self._calib_type = ""
        self._calib_target_az: Optional[float] = None
        self._calib_start_ts = 0.0
        self._calib_duration = 3.0
        self._calib_samples: list = []    # 收集的方位样本
        self._calib_voice_frames = 0
        self._calib_total_frames = 0
        self._calib_slots_seen: set = set()
        self._last_calib_result: dict = {}

        # 统计
        self._update_count = 0
        self._last_update_ts = 0.0
        self._update_rate_hz = 0.0

    # -------------------- 生命周期 --------------------
    def start(self) -> dict:
        self.enabled = True
        self._start_identity_thread()
        return {"ok": True, "enabled": True,
                "noise_filter": self.noise_filter,
                "merge_deg": self.merge_deg}

    def stop(self) -> dict:
        self.enabled = False
        self._stop_identity_thread()
        with self._lock:
            self._slots.clear()
        return {"ok": True, "enabled": False}

    def reset(self) -> dict:
        with self._lock:
            self._slots.clear()
            self._next_slot_id = 1
            self._calibrating = False
            self._calib_samples.clear()
            self._calib_voice_frames = 0
            self._calib_total_frames = 0
            self._calib_slots_seen.clear()
        return {"ok": True, "msg": "已重置所有槽位"}

    # -------------------- 配置 --------------------
    def set_noise_filter(self, enabled: bool) -> dict:
        self.noise_filter = bool(enabled)
        return {"ok": True, "noise_filter": self.noise_filter}

    def set_sensitivity(self, merge_deg: float) -> dict:
        # 灵敏度: merge_deg 范围 5~60 度, 越小越敏感 (越易分出多人)
        self.merge_deg = max(5.0, min(60.0, float(merge_deg)))
        return {"ok": True, "merge_deg": self.merge_deg}

    def set_identity_threshold(self, t: float) -> dict:
        self.identity_threshold = max(0.0, min(1.0, float(t)))
        return {"ok": True, "identity_threshold": self.identity_threshold}

    # -------------------- 主更新 (TCP 线程调用) --------------------
    def update(self, doa_result, mono_raw: Optional[np.ndarray]) -> None:
        """每帧调用: 把 DOA 方位聚类成槽位

        Args:
          doa_result: localizer.DoaResult (含 az_deg, is_speech, voice_prob,
                                       confidence, vad_active)
          mono_raw: (N,) float32 单声道 (用于槽位身份缓冲); 可为 None
        """
        if not self.enabled:
            return

        now = time.time()
        self._update_count += 1
        # 更新频率统计 (EMA)
        if self._last_update_ts:
            dt = now - self._last_update_ts
            if dt > 0:
                inst = 1.0 / dt
                self._update_rate_hz = (
                    0.9 * self._update_rate_hz + 0.1 * inst)
        self._last_update_ts = now

        # 噪声过滤门控
        if self.noise_filter:
            # 人声 VAD 门控: 仅人声帧入槽位
            gate = bool(doa_result.is_speech)
        else:
            # 退化为能量 VAD 门控 (用于对比/调试)
            gate = bool(doa_result.vad_active)

        # 校准模式: 收集所有门控通过的样本
        if self._calibrating:
            self._calib_total_frames += 1
            if gate:
                self._calib_voice_frames += 1
                self._calib_samples.append(float(doa_result.az_deg))

        if not gate:
            # 静音帧不聚类, 但仍需清理超时槽位
            self._prune_stale(now)
            return

        az = float(doa_result.az_deg)
        vp = float(doa_result.voice_prob)
        conf = float(doa_result.confidence)

        with self._lock:
            # 找最近的槽位
            target: Optional[Slot] = None
            best_diff = 1e9
            for s in self._slots:
                d = _angular_diff(az, s.az_deg)
                if d < best_diff:
                    best_diff = d
                    target = s

            if target is not None and best_diff <= self.merge_deg:
                # 归入既有槽位, EMA 更新方位
                target.az_deg = (
                    AZ_EMA_ALPHA * az +
                    (1 - AZ_EMA_ALPHA) * target.az_deg)
                target.confidence = conf
                target.voice_prob = vp
                target.last_seen_ts = now
                target.samples += 1
                if self._calibrating:
                    self._calib_slots_seen.add(target.slot_id)
                self._push_buffer(target, mono_raw)
            else:
                # 新建槽位
                slot = Slot(
                    slot_id=self._next_slot_id,
                    az_deg=az,
                    confidence=conf,
                    voice_prob=vp,
                    last_seen_ts=now,
                    samples=1,
                    last_identity_ts=now,
                )
                self._next_slot_id += 1
                self._push_buffer(slot, mono_raw)
                self._slots.append(slot)
                if self._calibrating:
                    self._calib_slots_seen.add(slot.slot_id)

            # 清理超时槽位
            self._prune_stale_unlocked(now)

    def _push_buffer(self, slot: Slot,
                     mono: Optional[np.ndarray]) -> None:
        """把单声道样本推入槽位环形缓冲 (无锁, 由 _lock 保护)"""
        if mono is None or mono.size == 0:
            return
        n = mono.size
        buf = slot.buffer
        w = slot.buf_w
        # 简单滚动写入 (可能跨尾)
        if w + n <= buf.size:
            buf[w:w + n] = mono
        else:
            head = buf.size - w
            buf[w:] = mono[:head]
            buf[:n - head] = mono[head:]
        slot.buf_w = (w + n) % buf.size
        slot.buf_filled = min(buf.size, slot.buf_filled + n)

    def _prune_stale(self, now: float) -> None:
        with self._lock:
            self._prune_stale_unlocked(now)

    def _prune_stale_unlocked(self, now: float) -> None:
        """清除 hold_sec 无更新的槽位"""
        deadline = now - HOLD_SEC
        self._slots = [s for s in self._slots if s.last_seen_ts >= deadline]

    # -------------------- 身份解析 (后台线程) --------------------
    def _start_identity_thread(self) -> None:
        if (self._identity_thread is not None
                and self._identity_thread.is_alive()):
            return
        self._identity_stop.clear()
        t = threading.Thread(target=self._identity_loop,
                             name="SpeakerIdentity", daemon=True)
        self._identity_thread = t
        t.start()

    def _stop_identity_thread(self) -> None:
        self._identity_stop.set()
        t = self._identity_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._identity_thread = None

    def _identity_loop(self) -> None:
        """每 IDENTITY_INTERVAL 秒对每活跃槽位做一次身份解析"""
        from scipy.signal import resample_poly
        from math import gcd
        self._identity_stop.wait(min(1.0, IDENTITY_INTERVAL))
        while not self._identity_stop.is_set():
            t0 = time.perf_counter()
            try:
                # 模型不可用则跳过 (槽位保持匿名)
                if not self._recognizer.model_ready:
                    self._last_identity_msg = (
                        self._recognizer.load_error
                        or "声纹模型未就绪, 槽位保持匿名 (纯方位模式)")
                else:
                    self._resolve_all_slots()
                    self._last_identity_msg = ""
            except Exception as e:
                self._last_identity_msg = f"身份解析异常: {e}"
            elapsed = time.perf_counter() - t0
            sleep_for = max(0.2, IDENTITY_INTERVAL - elapsed)
            self._identity_stop.wait(sleep_for)

    def _resolve_all_slots(self) -> None:
        """对每个活跃槽位提取 embedding 并匹配已注册说话人"""
        from scipy.signal import resample_poly
        from math import gcd
        # 拷贝槽位快照 (避免长持锁)
        with self._lock:
            slots_snapshot = [
                (s.slot_id, s.buf_filled,
                 np.array(self._buffer_contiguous(s), dtype=np.float32),
                 s.last_seen_ts)
                for s in self._slots
                if s.buf_filled >= FS * 0.5]  # 至少 0.5s 音频

        if not slots_snapshot:
            return

        # 取已注册说话人 embedding (只读 _available 标志, 避免同步重连阻塞)
        try:
            registered = (self._db.get_speaker_embeddings()
                          if getattr(self._db, "_available", False) else [])
        except Exception:
            registered = []

        now = time.time()
        # 48k -> 16k
        g = gcd(48000, 16000)
        up, down = 16000 // g, 48000 // g

        for slot_id, buf_len, audio_48k, last_seen in slots_snapshot:
            try:
                audio_16k = resample_poly(audio_48k, up=up, down=down)
                emb = self._recognizer.extract_embedding_from_array(audio_16k)
                if emb.size == 0:
                    continue
                # 余弦相似度比对
                best_id, best_name, best_score = None, "未知", -1.0
                scores_all = []
                for spk in registered:
                    spk_emb = np.asarray(
                        spk.get("embedding"), dtype=np.float32).flatten()
                    if spk_emb.size == 0:
                        continue
                    score = float(
                        np.dot(emb, spk_emb) /
                        (np.linalg.norm(emb) *
                         np.linalg.norm(spk_emb) + 1e-12))
                    scores_all.append({
                        "id": spk["id"], "name": spk["name"],
                        "score": round(score, 4),
                    })
                    if score > best_score:
                        best_score = score
                        best_id = spk["id"]
                        best_name = spk["name"]
                scores_all.sort(key=lambda x: x["score"], reverse=True)
                is_match = (best_score >= self.identity_threshold
                            and best_id is not None)

                # 回写槽位
                with self._lock:
                    for s in self._slots:
                        if s.slot_id == slot_id:
                            if is_match:
                                s.speaker_id = best_id
                                s.speaker_name = best_name
                            else:
                                # 未匹配保持原身份或清空
                                s.speaker_id = None
                                s.speaker_name = (
                                    "未知" if registered else "未注册")
                            s.identity_confidence = best_score
                            s.last_identity_ts = now
                            break
            except Exception:
                continue

    @staticmethod
    def _buffer_contiguous(slot: Slot) -> np.ndarray:
        """从环形缓冲取出连续的已写入部分"""
        if slot.buf_filled < slot.buffer.size:
            return slot.buffer[:slot.buf_filled]
        # 已绕一圈, 拼接
        w = slot.buf_w
        return np.concatenate([slot.buffer[w:], slot.buffer[:w]])

    # -------------------- 查询 --------------------
    def get_active_speakers(self) -> list:
        """返回当前活跃说话人列表 (前端可视化用)"""
        now = time.time()
        with self._lock:
            out = []
            for s in self._slots:
                if now - s.last_seen_ts > HOLD_SEC:
                    continue
                # 身份置信度: 归一化到 0~1
                id_conf = max(0.0, min(1.0, s.identity_confidence))
                out.append({
                    "slot_id": s.slot_id,
                    "az_deg": round(s.az_deg, 1),
                    "confidence": round(s.confidence, 3),
                    "voice_prob": round(s.voice_prob, 3),
                    "speaker_id": s.speaker_id,
                    "speaker_name": s.speaker_name or "未识别",
                    "identity_confidence": round(id_conf, 3),
                    "last_seen_ago": round(now - s.last_seen_ts, 2),
                    "samples": s.samples,
                    "buffer_sec": round(
                        s.buf_filled / FS, 1),
                    "identity_ready": self._recognizer.model_ready,
                })
            return out

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "noise_filter": self.noise_filter,
            "merge_deg": self.merge_deg,
            "identity_threshold": self.identity_threshold,
            "identity_model_ready": self._recognizer.model_ready,
            "identity_load_error": self._recognizer.load_error or "",
            "identity_msg": self._last_identity_msg,
            "active_count": len(self.get_active_speakers()),
            "update_rate_hz": round(self._update_rate_hz, 1),
            # 注意: 只读 _available 标志位, 不调 _get_conn() 触发同步重连
            # (否则每次 status 轮询都会阻塞事件循环数秒, 拖垮定位雷达)
            "db_connected": getattr(self._db, "_available", False),
            "registered_count": (
                len(self._db.get_speakers())
                if getattr(self._db, "_available", False) else 0),
            "calibrating": self._calibrating,
            "calib_type": self._calib_type,
            "last_calib_result": self._last_calib_result,
        }

    # -------------------- 校准 / 测试 --------------------
    def calibrate(self, test_type: str,
                  target_az: Optional[float] = None,
                  duration: float = 3.0) -> dict:
        """启动一项校准测试

        test_type:
          'single_point'  - 单点定位 (需提供 target_az 度, 在该角度说话)
          'multi_speaker' - 多点分离 (两人不同角度交替说话)
          'noise_reject'  - 抗噪 (播放电视/环境音同时说话)
        duration: 采集秒数 (3~10)
        """
        test_type = str(test_type).lower().strip()
        if test_type not in ("single_point", "multi_speaker",
                             "noise_reject"):
            return {"ok": False, "msg": f"未知测试类型: {test_type}"}
        if self._calibrating:
            return {"ok": False, "msg": "已有校准进行中, 请等待结束"}

        with self._lock:
            self._calib_type = test_type
            self._calib_target_az = (
                float(target_az) if target_az is not None else None)
            self._calib_duration = max(3.0, min(10.0, float(duration)))
            self._calib_start_ts = time.time()
            self._calib_samples.clear()
            self._calib_voice_frames = 0
            self._calib_total_frames = 0
            self._calib_slots_seen.clear()
            self._calibrating = True

        # 启动后台收尾线程 (到时间自动结算)
        t = threading.Thread(target=self._calib_finalize_loop,
                             name="CalibFinalize", daemon=True)
        t.start()
        return {
            "ok": True, "msg": "校准已开始, 请按引导说话",
            "test_type": test_type,
            "target_az": self._calib_target_az,
            "duration": self._calib_duration,
        }

    def _calib_finalize_loop(self) -> None:
        """到 duration 秒后结算校准结果"""
        dur = self._calib_duration
        deadline = time.time() + dur
        while time.time() < deadline:
            if not self._calibrating:
                return
            time.sleep(0.1)
        self._finish_calibration()

    def _finish_calibration(self) -> None:
        if not self._calibrating:
            return
        with self._lock:
            self._calibrating = False
            samples = list(self._calib_samples)
            voice = self._calib_voice_frames
            total = self._calib_total_frames
            slots_seen = sorted(self._calib_slots_seen)
            ttype = self._calib_type
            target = self._calib_target_az

        now = time.time()
        result = {
            "test_type": ttype,
            "ts": now,
            "duration_sec": self._calib_duration,
            "samples_collected": len(samples),
            "voice_frames": voice,
            "total_frames": total,
            "voice_pass_rate": round(voice / total, 3) if total else 0,
            "slots_seen": len(slots_seen),
            "slot_ids": slots_seen,
        }

        if ttype == "single_point":
            if not samples:
                result["ok"] = False
                result["msg"] = "未采集到人声样本"
            else:
                arr = np.array(samples)
                mean_az = float(arr.mean()) % 360
                std_az = float(arr.std())
                # 圆周误差
                target_az = target if target is not None else mean_az
                err = _angular_diff(mean_az, target_az)
                result.update({
                    "ok": True,
                    "mean_az": round(mean_az, 1),
                    "std_az": round(std_az, 1),
                    "target_az": target_az,
                    "mean_error_deg": round(err, 1),
                    "stability": round(1.0 - min(1.0, std_az / 30.0), 3),
                    "verdict": ("PASS" if err < 15.0 and std_az < 20.0
                                else "FAIL"),
                })

        elif ttype == "multi_speaker":
            # 至少分出 2 个槽位才算分离成功
            n = len(slots_seen)
            result.update({
                "ok": True,
                "separation_count": n,
                "verdict": ("PASS" if n >= 2 else "FAIL"),
                "msg": (f"分离出 {n} 个说话人槽位"
                        if n >= 2 else "未能分离多人, 请拉开角度差"),
            })

        elif ttype == "noise_reject":
            # 人声通过率 + 误触发率
            vpr = result["voice_pass_rate"]
            # 误触发率: 非人声帧占比的补 (粗略, 真实需要标注)
            false_trigger = 1.0 - vpr
            score = max(0.0, 1.0 - false_trigger * 0.5)
            result.update({
                "ok": True,
                "noise_rejection_score": round(score, 3),
                "false_trigger_rate": round(false_trigger, 3),
                "verdict": ("PASS" if score >= 0.6 else "FAIL"),
            })

        self._last_calib_result = result
        # 广播由 manager 在 status 时读取; 这里也发一次广播
        # (manager 提供 broadcast 回调, 但 tracker 不直接依赖)
        # 通过 _on_calib_done 钩子 (manager 设置)
        if self._on_calib_done:
            try:
                self._on_calib_done(result)
            except Exception:
                pass

    # manager 注入的回调 (校准完成时广播)
    _on_calib_done = None
