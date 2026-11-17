"""方形 4 麦阵列: 波束成形 + 人声增强 + 降噪 (纯算法, 无 IO 依赖)

几何 (板子边长 50mm, 相邻麦克风间距 40mm, 竖直贴墙安装):
    阵面 = 墙面, 正前方 = +Y (垂直出墙)
    ch0 左下 (-20,-20)mm      ch1 右下 (+20,-20)mm
    ch2 右上 (+20,+20)mm      ch3 左上 (+20,-20)mm

    X: 面向阵列的右侧    Z: 正上方    Y: 出墙方向
    方位角 az: 0° = 正前方, 向右为正 (-90~90)
    俯仰角 el: 0° = 水平, 向上为正 (-60~60)

处理链: STFT -> 频域波束成形 (DSB / MVDR) -> 80Hz 高通 -> 谱减噪声门
        -> ISTFT -> AGC -> 限幅

用法:
    p = Square4Processor(fs=48000)
    out = p.ingest_frame(per_channel)   # (4, 1024) float32 -> 每帧返回 hop 个样本
    p.configure(az_deg=0, algo="mvdr")
"""

from __future__ import annotations

import numpy as np

C_AIR = 343.0          # 声速 m/s
MIC_SIDE_M = 0.040     # 相邻麦克风间距
BOARD_SIDE_M = 0.050   # 阵列板边长
N_CH = 4


class Square4Processor:
    """方形 4 麦阵列实时处理器"""

    def __init__(self, fs: int = 48000, win_frames: int = 2,
                 hop_frames: int = 1, side_m: float = MIC_SIDE_M):
        self.fs = int(fs)
        self.side = float(side_m)
        self.nfft = int(1024 * win_frames)
        self.hop = int(1024 * hop_frames)

        h = self.side / 2.0
        # (x, z) 平面坐标 (m), y 恒为 0
        self.pos = np.array([[-h, -h], [h, -h], [h, h], [-h, h]], np.float32)

        self.window = np.hanning(self.nfft).astype(np.float32)
        self.freqs = np.fft.rfftfreq(self.nfft, 1.0 / self.fs).astype(np.float32)
        # 汉宁窗分析+合成 50% 重叠后的幅度和 (hann^2 两帧相加 = 1.5)
        self.ola_norm = float(
            np.mean(self.window[:self.hop] ** 2 + self.window[self.hop:] ** 2))

        self.cfg = {
            "az_deg": 0.0,          # 主瓣方位 (正前方 = 0)
            "el_deg": 0.0,          # 主瓣俯仰
            "algo": "dsb",          # dsb | mvdr
            "denoise": True,        # 谱减噪声门
            "agc": True,            # 自动增益 (补偿远处人声)
            "hp_hz": 80.0,          # 高通, 滤掉贴墙的低频隆隆声
            "agc_target": 0.12,     # AGC 目标 RMS (~-18dBFS)
            "agc_max_db": 30.0,     # AGC 最大提升
        }

        self._inbuf = np.zeros((N_CH, self.nfft), np.float32)
        self._ola = np.zeros(self.nfft, np.float32)
        self._acc = 0                       # 距上次处理的样本数
        self._cov = None                    # (F,4,4) 协方差
        self._noise = None                  # (F,) 噪声底
        self._gate = None                   # (F,) 平滑后的门限增益
        self._agc_gain = 1.0
        self._spec_db = np.full(64, -90.0, np.float32)
        self._levels_db = [-90.0] * N_CH
        self._out_db = -90.0
        self._snr_db = 0.0
        self._doa = {"az": 0.0, "el": 0.0, "valid": False, "coh": 0.0}
        self._frames = 0
        self._pattern = None
        self._pattern_key = None

        # 最近 10s 增强音频 (WAV 导出 / 波形显示)
        self._ring = np.zeros(self.fs * 10, np.float32)
        self._ring_pos = 0
        self._ring_filled = 0
        self._tail = np.zeros(1024, np.float32)   # 最近一帧增强输出
        self._in_tail = np.zeros((N_CH, 1024), np.float32)

    # -------------------- 配置 --------------------
    def configure(self, **kw) -> dict:
        for k, v in kw.items():
            if k in self.cfg and v is not None:
                self.cfg[k] = v
        self.cfg["az_deg"] = float(np.clip(self.cfg["az_deg"], -90, 90))
        self.cfg["el_deg"] = float(np.clip(self.cfg["el_deg"], -60, 60))
        if self.cfg["algo"] not in ("dsb", "mvdr"):
            self.cfg["algo"] = "dsb"
        return dict(self.cfg)

    @property
    def f_nyq(self) -> float:
        """空间奈奎斯特频率: 40mm 间距约 4.3kHz, 以上会出现栅瓣"""
        return C_AIR / (2.0 * self.side)

    # -------------------- 几何 --------------------
    def _unit_vec(self) -> np.ndarray:
        az = np.deg2rad(float(self.cfg["az_deg"]))
        el = np.deg2rad(float(self.cfg["el_deg"]))
        return np.array([np.sin(az) * np.cos(el),
                         np.cos(az) * np.cos(el),
                         np.sin(el)], np.float32)

    def _steer(self) -> np.ndarray:
        """(F,4) 归一化导向矢量 a_i = exp(j2πf·τ_i)"""
        u = self._unit_vec()
        tau = (self.pos[:, 0] * u[0] + self.pos[:, 1] * u[2]) / C_AIR
        phase = 2j * np.pi * self.freqs[:, None] * tau[None, :]
        return np.exp(phase).astype(np.complex64)

    # -------------------- 主流程 --------------------
    def ingest_frame(self, per_channel) -> np.ndarray:
        """喂入一帧 (4, N) float32 [-1,1], 返回本帧增强后的输出样本"""
        x = np.asarray(per_channel, np.float32)
        if x.ndim != 2:
            return np.zeros(0, np.float32)
        if x.shape[0] < N_CH:
            pad = np.zeros((N_CH - x.shape[0], x.shape[1]), np.float32)
            x = np.concatenate([x, pad], axis=0)
        x = x[:N_CH]

        n = x.shape[1]
        self._in_tail = x.copy()
        if n >= self.nfft:
            self._inbuf = x[:, -self.nfft:].copy()
        else:
            self._inbuf = np.concatenate([self._inbuf[:, n:], x], axis=1)

        rms = np.sqrt(np.mean(x ** 2, axis=1) + 1e-12)
        self._levels_db = [round(float(20 * np.log10(r + 1e-9)), 1) for r in rms]

        self._acc += n
        if self._acc < self.hop:
            return np.zeros(0, np.float32)
        self._acc = 0
        out = self._process()
        self._push(out)
        self._frames += 1
        return out

    def _process(self) -> np.ndarray:
        spec = np.fft.rfft(self._inbuf * self.window, axis=1).T   # (F,4)
        a = self._steer()                                         # (F,4)

        if self.cfg["algo"] == "mvdr":
            self._update_cov(spec)
            w = self._mvdr_weights(a)
        else:
            w = a / N_CH

        y = np.einsum("fc,fc->f", np.conj(w), spec)
        y = y * self._hpf_gain()
        if self.cfg["denoise"]:
            y = y * self._noise_gate(y)

        frame = np.fft.irfft(y, n=self.nfft) * self.window
        self._ola += frame
        out = self._ola[:self.hop] / max(self.ola_norm, 1e-6)
        self._ola = np.concatenate(
            [self._ola[self.hop:], np.zeros(self.hop, np.float32)])

        if self.cfg["agc"]:
            out = self._apply_agc(out)
        out = np.clip(out, -0.99, 0.99).astype(np.float32)

        self._out_db = round(float(20 * np.log10(
            np.sqrt(np.mean(out ** 2) + 1e-12) + 1e-9)), 1)
        self._update_snr(y)
        self._update_spec(y)
        self._update_doa()
        if self._tail.size != out.size:
            self._tail = np.zeros(out.size, np.float32)
        self._tail = out.copy()
        return out

    # -------------------- 波束权重 --------------------
    def _update_cov(self, spec: np.ndarray) -> None:
        r = np.einsum("fi,fj->fij", spec, np.conj(spec))     # (F,4,4)
        lam = 0.08
        if self._cov is None:
            self._cov = r.astype(np.complex64)
        else:
            self._cov = (1 - lam) * self._cov + lam * r

    def _mvdr_weights(self, a: np.ndarray) -> np.ndarray:
        f = a.shape[0]
        cov = self._cov
        load = 0.03 * np.trace(cov, axis1=1, axis2=2).real / N_CH
        reg = cov + (load[:, None, None] + 1e-9) * np.eye(N_CH)
        try:
            inv = np.linalg.inv(reg)
        except np.linalg.LinAlgError:
            return a / N_CH
        num = np.einsum("fij,fj->fi", inv, a)
        den = np.einsum("fi,fi->f", np.conj(a), num) + 1e-12
        return (num / den[:, None]).astype(np.complex64)

    # -------------------- 后处理 --------------------
    def _hpf_gain(self) -> np.ndarray:
        hp = float(self.cfg["hp_hz"])
        g = np.clip((self.freqs - hp * 0.7) / (hp * 0.6 + 1e-9), 0.0, 1.0)
        return g.astype(np.float32)

    def _noise_gate(self, y: np.ndarray) -> np.ndarray:
        p = np.abs(y) ** 2 + 1e-12
        if self._noise is None:
            self._noise = p.copy()
            self._gate = np.ones_like(p)
        # 慢升快降: 只跟踪"更安静"的部分作为噪声底
        self._noise = np.where(p < self._noise,
                               0.7 * self._noise + 0.3 * p,
                               0.999 * self._noise)
        g = np.clip((p - 1.8 * self._noise) / p, 0.06, 1.0)
        self._gate = 0.6 * self._gate + 0.4 * g
        return self._gate.astype(np.float32)

    def _apply_agc(self, out: np.ndarray) -> np.ndarray:
        rms = float(np.sqrt(np.mean(out ** 2) + 1e-12))
        target = float(self.cfg["agc_target"])
        max_gain = 10 ** (float(self.cfg["agc_max_db"]) / 20.0)
        want = float(np.clip(target / (rms + 1e-9), 1.0, max_gain))
        if want > self._agc_gain:      # 快速提升 (远处说话)
            self._agc_gain = 0.7 * self._agc_gain + 0.3 * want
        else:                           # 缓慢回落 (避免忽大忽小)
            self._agc_gain = 0.97 * self._agc_gain + 0.03 * want
        return out * float(self._agc_gain)

    # -------------------- 指标 --------------------
    def _update_snr(self, y: np.ndarray) -> None:
        if self._noise is None:
            return
        band = (self.freqs >= 300) & (self.freqs <= 3400)
        sp = float(np.sum(np.abs(y[band]) ** 2) + 1e-12)
        ns = float(np.sum(self._noise[band]) + 1e-12)
        snr = 10 * np.log10(sp / ns)
        self._snr_db = 0.8 * self._snr_db + 0.2 * float(np.clip(snr, 0, 45))

    def _update_spec(self, y: np.ndarray) -> None:
        mag = np.abs(y) + 1e-9
        idx = np.linspace(1, mag.size - 1, 65).astype(int)
        bands = np.array([mag[idx[i]:idx[i + 1] + 1].mean()
                          for i in range(64)], np.float32)
        db = 20 * np.log10(bands + 1e-9)
        self._spec_db = 0.6 * self._spec_db + 0.4 * np.clip(db, -90, 0)

    def _update_doa(self) -> None:
        """水平/垂直两对对置麦做 GCC-PHAT, 估计前半球方位/俯仰"""
        pairs = ((0, 1), (3, 2), (0, 3), (1, 2))
        taus = []
        cohs = []
        for i, j in pairs:
            tau, coh = _gcc_phat(self._inbuf[i], self._inbuf[j], self.fs,
                                 max_delay=self.side / C_AIR)
            taus.append(tau)
            cohs.append(coh)
        tau_h = (taus[0] + taus[1]) / 2.0     # 左右两对
        tau_v = (taus[2] + taus[3]) / 2.0     # 上下两对
        # 阵元 0 在左下, 声源偏右/偏上时阵元 0 更晚到达 -> tau 为负, 故取反
        s_az = np.clip(-tau_h * C_AIR / self.side, -1.0, 1.0)
        s_el = np.clip(-tau_v * C_AIR / self.side, -1.0, 1.0)
        coh = float(np.mean(cohs))
        self._doa = {
            "az": round(float(np.degrees(np.arcsin(s_az))), 1),
            "el": round(float(np.degrees(np.arcsin(s_el))), 1),
            "valid": bool(coh > 0.25),
            "coh": round(coh, 3),
        }

    # -------------------- 输出 --------------------
    def _push(self, out: np.ndarray) -> None:
        if out.size == 0:
            return
        n = out.size
        end = self._ring_pos + n
        if end <= self._ring.size:
            self._ring[self._ring_pos:end] = out
        else:
            k = self._ring.size - self._ring_pos
            self._ring[self._ring_pos:] = out[:k]
            self._ring[:end - self._ring.size] = out[k:]
        self._ring_pos = end % self._ring.size
        self._ring_filled = min(self._ring_filled + n, self._ring.size)

    def last_seconds(self, sec: float = 5.0) -> np.ndarray:
        n = int(min(self._ring_filled, self.fs * sec))
        if n <= 0:
            return np.zeros(0, np.float32)
        pos = (self._ring_pos - n) % self._ring.size
        if pos + n <= self._ring.size:
            return self._ring[pos:pos + n].copy()
        k = self._ring.size - pos
        return np.concatenate([self._ring[pos:], self._ring[:n - k]])

    def pattern(self) -> dict:
        """方位 -> 归一化增益 dB 的波束方向图 (1kHz / 3kHz 两条, 供前端画图)"""
        key = (round(float(self.cfg["az_deg"]), 1),
               round(float(self.cfg["el_deg"]), 1))
        if self._pattern is not None and self._pattern_key == key:
            return self._pattern
        azs = np.arange(-90.0, 90.5, 2.5)
        u = self._unit_vec()
        tau_s = (self.pos[:, 0] * u[0] + self.pos[:, 1] * u[2]) / C_AIR
        curves = []
        for f0 in (1000.0, 3000.0):
            w = np.exp(2j * np.pi * f0 * tau_s) / N_CH
            gains = []
            for az in azs:
                r = np.deg2rad(az)
                src = np.array([np.sin(r), np.cos(r), 0.0])
                tau = ((self.pos[:, 0] * src[0]) +
                       (self.pos[:, 1] * src[2])) / C_AIR
                x = np.exp(-2j * np.pi * f0 * tau)
                g = abs(np.sum(np.conj(w) * x)) + 1e-9
                gains.append(round(float(20 * np.log10(g)), 1))
            curves.append({"f_hz": f0, "gain_db": gains})
        self._pattern = {"az": [round(float(v), 1) for v in azs],
                         "curves": curves}
        self._pattern_key = key
        return self._pattern

    def snapshot(self) -> dict:
        """给前端的轻量快照 (全部为可 JSON 序列化的原生类型)"""
        step = max(1, self._in_tail.shape[1] // 128)
        # 输入波形保留 4 位小数: 15m 远场人声幅度可能只有 1e-3 量级
        wave_in = [np.round(self._in_tail[c, ::step], 4).tolist()
                   for c in range(N_CH)]
        step_o = max(1, self._tail.size // 256)
        return {
            "frames": self._frames,
            "fs": self.fs,
            "geometry": {"side_mm": round(self.side * 1000, 1),
                         "board_mm": round(BOARD_SIDE_M * 1000, 1),
                         "f_nyq_hz": round(self.f_nyq)},
            "config": {k: (round(v, 2) if isinstance(v, float) else v)
                       for k, v in self.cfg.items()},
            "levels_db": self._levels_db,
            "out_db": self._out_db,
            "snr_db": round(self._snr_db, 1),
            "agc_gain_db": round(float(20 * np.log10(self._agc_gain + 1e-9)), 1),
            "doa": self._doa,
            "wave_in": wave_in,
            "wave_out": np.round(self._tail[::step_o], 3).tolist(),
            "spectrum_db": np.round(self._spec_db, 1).tolist(),
            "pattern": self.pattern(),
        }


def _gcc_phat(x: np.ndarray, y: np.ndarray, fs: int,
              max_delay: float) -> tuple[float, float]:
    """PHAT 加权互相关, 返回 (时延秒, 归一化相关峰值 0~1)"""
    n = 1 << int(np.ceil(np.log2(2 * max(x.size, y.size))))
    x = x - np.mean(x)
    y = y - np.mean(y)
    ex = float(np.sqrt(np.sum(x * x)) + 1e-9)
    ey = float(np.sqrt(np.sum(y * y)) + 1e-9)
    fx = np.fft.rfft(x, n)
    fy = np.fft.rfft(y, n)
    cross = fx * np.conj(fy)
    # 时延用 PHAT 加权, 抗混响; 相干度用未加权的归一化互相关峰值
    cc_phat = np.fft.irfft(cross / (np.abs(cross) + 1e-9), n)
    cc_norm = np.fft.irfft(cross, n) / (ex * ey)
    max_lag = int(min(n // 2 - 1, np.ceil(max_delay * fs) + 1))
    seg_p = np.concatenate([cc_phat[-max_lag:], cc_phat[:max_lag + 1]])
    seg_n = np.concatenate([cc_norm[-max_lag:], cc_norm[:max_lag + 1]])
    idx = int(np.argmax(seg_p))
    tau = (idx - max_lag) / fs
    coh = float(np.max(np.abs(seg_n)))
    return tau, max(0.0, min(1.0, coh))
