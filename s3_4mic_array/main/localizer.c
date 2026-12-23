/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file localizer.c
 * @brief 方形 4 麦 (边长 40mm) GCC-PHAT 声源定位实现 (ESP32-S3, 纯 C + libm)
 *
 * 算法与 server/core/localizer.py 对齐, 仅按方形阵几何做了推广:
 *   1. 4096 样本 Hann 窗 (win_frames=4 x 1024) -> NFFT 8192 (零填充)
 *   2. GCC-PHAT: G = X1·conj(X2), G/|G|, 逆变换 -> 互相关, 全带宽 (server 无带通)
 *   3. 两对对置麦 (方形对角线): (MIC1,MIC3) 轴线 45°, (MIC2,MIC4) 轴线 135°
 *      lag>0 = 前者比后者晚到 lag 样本
 *   4. 投影 proj_i = cos(θ - 轴线_i) = -K·lag_i, K = c/(fs·2R), 2R = 对角 56.57mm
 *      cosθ = Σ proj_i·cos(轴线_i), sinθ = Σ proj_i·sin(轴线_i) -> θ = atan2
 *      (轴线为 0°/90° 时正好退化为 server 的 cos=-K·lag_x, sin=-K·lag_y)
 *   5. 亚样本: |cc| 三点抛物线插值 (整样本量化误差 ±7° -> ~1°)
 *   6. VAD: 窗口能量 > 噪底 + 4dB 触发, 15 窗 hangover, 开机 20 窗标定噪底
 *   7. conf = min(1, (prom-1)/2) (prom > 1.3 才算清晰)
 *
 * 与 server 的差异 (工程折中, 不影响定位结果):
 *   1. server 每帧 (21ms) 解算一次; 板上按 HOP_FRAMES=4 帧 (85ms, ~12Hz) 解算,
 *      单次 2 对 GCC 约 11ms, 让出 CPU 给采集任务; 串口再按 250ms 节流打印。
 *   2. server 标定期的噪底初始化分支 (noise < -50 时保持) 实际不会触发,
 *      本实现按标定期首窗直接初始化噪底 (与 s3_7mic_array 一致), 使 SNR 有意义。
 *   3. 亚样本抛物线插值: server 用整样本 lag, 本实现插值到亚样本 (25mm 阵必需)。
 */
#include <string.h>
#include <stdint.h>
#include <stdlib.h>
#include <math.h>

#include "esp_log.h"

#include "board_config.h"
#include "localizer.h"

static const char *TAG = "localizer";

/* ===================== 窗口/FFT 尺寸 (对齐 server localizer.py) =====================
 * server: win_frames=4, 每帧 1024 -> win_samples=4096, nfft=8192 */
#define WIN_FRAMES          (4)
#define WIN_N               (WIN_FRAMES * BSP_FRAME_SAMPLES)   /* 4096, 85.3ms */
#define HOP_FRAMES          (4)                                /* 4 帧 ≈ 85ms, ~12 次/秒 */
#define NFFT                (8192)
#define FFT_M               (NFFT / 2)
#define FFT_BITS            (12)

/* MAX_LAG: 最大声程差 = 对角 2R = 56.57mm -> 2R/c*fs = 7.92 样本, +4 余量 = 11 */
#define MAX_LAG             ((int)(2.0f * BSP_MIC_RADIUS_M / BSP_SOUND_SPEED_MPS \
                                   * BSP_SAMPLE_RATE) + 4)

/* K: c/(fs·2R) = 343/(48000*0.0565685) ≈ 0.1263 (1 样本 lag 对应的 cos 步长) */
#define K_XY                (BSP_SOUND_SPEED_MPS / (BSP_SAMPLE_RATE * 2.0f * BSP_MIC_RADIUS_M))

/* ===================== VAD / 置信度参数 (对齐 server) ===================== */
#define VAD_THRESHOLD_DB    (4.0f)     /* server VAD_THRESHOLD_DB */
#define VAD_CALIB_WINDOWS   (20)       /* server CALIB_FRAMES */
#define VAD_HANGOVER        (15)       /* server VAD_HANGOVER */
#define MIN_PROMINENCE      (1.3f)     /* server MIN_PROMINENCE */

/* 对置麦对 (方形四角, 轴线 = 对角线方向)
 *   (MIC1,MIC3) 轴线  45°: axis_cos=+√2/2, axis_sin=+√2/2
 *   (MIC2,MIC4) 轴线 135°: axis_cos=-√2/2, axis_sin=+√2/2 */
#define NUM_PAIRS           (2)
#define SQRT1_2             (0.70710678118f)

typedef struct {
    int   ch_a, ch_b;
    float axis_cos, axis_sin;
} pair_info_t;

static const pair_info_t s_pairs[NUM_PAIRS] = {
    { 0, 2,  SQRT1_2, SQRT1_2 },   /* 轴线  45° */
    { 1, 3, -SQRT1_2, SQRT1_2 },   /* 轴线 135° */
};

#define PI_F                (3.14159265358979323846f)

typedef struct {
    float r, i;
} cplx_t;

/* ===================== 静态缓冲 (约 187KB, 放 BSS 而非栈) ===================== */
static cplx_t   s_w[NFFT / 2 + 1];      /* 旋转因子 e^-j2πk/NFFT */
static uint16_t s_rev[FFT_M];           /* 位反转表 */
static cplx_t   s_A[FFT_M];             /* 复 FFT 工作区 / 逆变换输出 */
static cplx_t   s_S1[FFT_M + 1];        /* 实 FFT 谱 1 */
static cplx_t   s_S2[FFT_M + 1];        /* 实 FFT 谱 2 */
static float    s_hann[WIN_N];
static int16_t  s_ring[BSP_CHANNELS][WIN_N];

/* ===================== 状态 ===================== */
static int      s_head;                 /* 环形缓冲写指针 */
static int      s_count;                /* 已写入样本数 (判 window_ready) */
static int      s_frames_since_eval;
static int      s_calib;
static int      s_hangover;
static float    s_noise_db;
static float    s_last_az;
static int      s_total_frames;
static loc_result_t s_res;

/* ===================== radix-2 复数 FFT (长度 FFT_M) ===================== */
static void fft_c(cplx_t *a, int inverse)
{
    for (int i = 0; i < FFT_M; i++) {
        int j = s_rev[i];
        if (j > i) {
            cplx_t t = a[i]; a[i] = a[j]; a[j] = t;
        }
    }
    for (int len = 2; len <= FFT_M; len <<= 1) {
        int half = len >> 1;
        int step = NFFT / len;
        for (int i = 0; i < FFT_M; i += len) {
            for (int k = 0; k < half; k++) {
                float wr = s_w[k * step].r;
                float wi = s_w[k * step].i;
                if (inverse) wi = -wi;
                cplx_t *u = &a[i + k];
                cplx_t *v = &a[i + k + half];
                float tr = wr * v->r - wi * v->i;
                float ti = wr * v->i + wi * v->r;
                v->r = u->r - tr;
                v->i = u->i - ti;
                u->r += tr;
                u->i += ti;
            }
        }
    }
    if (inverse) {
        float inv = 1.0f / FFT_M;
        for (int i = 0; i < FFT_M; i++) {
            a[i].r *= inv;
            a[i].i *= inv;
        }
    }
}

/* 实信号 NFFT 点 FFT: 直接从未加零填充的环形缓冲读取 (省掉 2x32KB 输入缓冲)
 * 前 WIN_N 个样本乘 Hann 窗, 其余 (WIN_N..NFFT-1) 为 0
 * head 由调用方在解算开始时快照一次, 避免采集任务并发写导致窗口内出现接缝 */
static void rfft_forward(int ch, int head, cplx_t *S)
{
    const int16_t *ring = s_ring[ch];
    for (int m = 0; m < FFT_M; m++) {
        int i0 = 2 * m;
        if (i0 + 1 < WIN_N) {
            int i1 = i0 + 1;
            s_A[m].r = (ring[(head + i0) & (WIN_N - 1)] / 32768.0f) * s_hann[i0];
            s_A[m].i = (ring[(head + i1) & (WIN_N - 1)] / 32768.0f) * s_hann[i1];
        } else {
            s_A[m].r = 0.0f;
            s_A[m].i = 0.0f;
        }
    }
    fft_c(s_A, 0);

    /* 复 FFT -> 实 FFT 谱 (与 numpy rfft 一致) */
    S[0].r = s_A[0].r + s_A[0].i;
    S[0].i = 0.0f;
    S[FFT_M].r = s_A[0].r - s_A[0].i;
    S[FFT_M].i = 0.0f;

    for (int k = 1; k < FFT_M; k++) {
        float akr = s_A[k].r, aki = s_A[k].i;
        float amr = s_A[FFT_M - k].r, ami = s_A[FFT_M - k].i;
        float fer = 0.5f * (akr + amr);
        float fei = 0.5f * (aki - ami);
        float dr  = 0.5f * (akr - amr);
        float di  = 0.5f * (aki + ami);
        float wr = s_w[k].r, wi = s_w[k].i;
        float p = wr * dr - wi * di;
        float q = wr * di + wi * dr;
        S[k].r = fer + q;
        S[k].i = fei - p;
    }
}

/* 实信号 NFFT 点逆 FFT: 结果 packed 进 s_A (s_A[m].r=cc[2m], s_A[m].i=cc[2m+1]) */
static void rfft_inverse(const cplx_t *S)
{
    for (int k = 0; k < FFT_M; k++) {
        float xkr = S[k].r, xki = S[k].i;
        const cplx_t *sm = &S[(k == 0) ? FFT_M : (FFT_M - k)];
        float xcr = sm->r, xci = -sm->i;
        float pr = 0.5f * (xkr + xcr);
        float pi = 0.5f * (xki + xci);
        float qr = 0.5f * (xkr - xcr);
        float qi = 0.5f * (xki - xci);
        float wr = s_w[k].r, wi = s_w[k].i;
        float u = wr * qr + wi * qi;
        float v = wr * qi - wi * qr;
        s_A[k].r = pr - v;
        s_A[k].i = pi + u;
    }
    fft_c(s_A, 1);
}

/* 取逆变换结果的第 idx 个样本 (0 <= idx < NFFT) */
static float cc_at(int idx)
{
    const cplx_t *p = &s_A[idx >> 1];
    return (idx & 1) ? p->i : p->r;
}

/* 取任意整数 lag 的互相关值 (lag<0 从 NFFT 尾部取) */
static float cc_lag(int lag)
{
    return cc_at(lag >= 0 ? lag : NFFT + lag);
}

/* ===================== GCC-PHAT =====================
 * 对齐 server gcc_phat(): lag>0 表示 ch_a 比 ch_b 晚到 lag 个样本
 * 输出: 亚样本 lag (三点抛物线插值) + prominence (主峰 / 次峰) */
static void gcc_phat(int ch_a, int ch_b, int head, float *lag_out, float *prom_out)
{
    rfft_forward(ch_a, head, s_S1);
    rfft_forward(ch_b, head, s_S2);

    /* PHAT 加权: 只保留相位 (server 4 麦无带通掩码) */
    for (int k = 0; k <= FFT_M; k++) {
        float gr = s_S1[k].r * s_S2[k].r + s_S1[k].i * s_S2[k].i;
        float gi = s_S1[k].i * s_S2[k].r - s_S1[k].r * s_S2[k].i;
        float mag = sqrtf(gr * gr + gi * gi) + 1e-12f;
        s_S1[k].r = gr / mag;
        s_S1[k].i = gi / mag;
    }

    rfft_inverse(s_S1);

    /* 峰搜索: 候选 lag = [0..MAX_LAG, -MAX_LAG..-1] (对齐 server) */
    enum { NCAND = 2 * MAX_LAG + 1 };
    float mags[NCAND];
    int   lags[NCAND];
    int   n = 0;

    for (int d = 0; d <= MAX_LAG; d++) {
        lags[n] = d;
        mags[n] = fabsf(cc_lag(d));
        n++;
    }
    for (int d = MAX_LAG; d >= 1; d--) {
        lags[n] = -d;
        mags[n] = fabsf(cc_lag(-d));
        n++;
    }

    int best = 0;
    for (int i = 1; i < n; i++) {
        if (mags[i] > mags[best]) best = i;
    }

    /* 次峰: 排除主峰 ±1 邻域 */
    float second = 0.0f;
    for (int i = 0; i < n; i++) {
        if (abs(i - best) <= 1) continue;
        if (mags[i] > second) second = mags[i];
    }

    /* 亚样本细化: 主峰左右各取 1 点做抛物线顶点插值
     * delta = 0.5·(ym - yp)/(ym - 2y0 + yp), 限制在 ±0.5 样本内 */
    int   bl = lags[best];
    float y0 = mags[best];
    float ym = fabsf(cc_lag(bl - 1));
    float yp = fabsf(cc_lag(bl + 1));
    float denom = ym - 2.0f * y0 + yp;
    float delta = 0.0f;
    if (denom < -1e-12f) {
        delta = 0.5f * (ym - yp) / denom;
        if (delta >  0.5f) delta =  0.5f;
        if (delta < -0.5f) delta = -0.5f;
    }

    *lag_out  = (float)bl + delta;
    *prom_out = y0 / (second + 1e-12f);
}

/* ===================== 窗口能量 (对齐 server: 4 麦平均) =====================
 * 用 float 累加: ESP32-S3 只有单精度 FPU, double 走软件实现会慢一个量级 */
static float window_energy_db(int head)
{
    float sum = 0.0f;
    for (int c = 0; c < BSP_CHANNELS; c++) {
        const int16_t *ring = s_ring[c];
        for (int t = 0; t < WIN_N; t++) {
            float v = ring[(head + t) & (WIN_N - 1)] * (1.0f / 32768.0f);
            sum += v * v;
        }
    }
    return 10.0f * log10f(sum / (BSP_CHANNELS * WIN_N) + 1e-12f);
}

/* ===================== 单窗解算 (对齐 server ingest_frame) ===================== */
static void evaluate_window(void)
{
    const int head = s_head;          /* 快照读指针, 保证整窗数据来自同一时刻 */
    float frame_db = window_energy_db(head);
    float snr = 0.0f;
    int   vad_flag = 0;

    /* ---- VAD 标定 / 噪底追踪 (对齐 server 0.9/0.1, 只上行) ---- */
    if (s_calib > 0) {
        s_calib--;
        if (s_noise_db < -50.0f) {
            s_noise_db = frame_db;                  /* 首窗直接初始化噪底 */
        } else {
            s_noise_db = 0.9f * s_noise_db + 0.1f * frame_db;
        }
        if (s_calib == 0) {
            ESP_LOGI(TAG, "标定完成: noise=%.1fdB (20 窗, 对齐 server CALIB_FRAMES)",
                     s_noise_db);
        }
    } else {
        snr = frame_db - s_noise_db;
        vad_flag = (snr > VAD_THRESHOLD_DB) ? 1 : 0;
        if (!vad_flag && s_noise_db < frame_db) {
            s_noise_db = 0.9f * s_noise_db + 0.1f * frame_db;
        }
    }
    s_res.snr_db = snr;
    s_res.energy_db = frame_db;
    s_res.noise_db = s_noise_db;

    /* ---- hangover (对齐 server VAD_HANGOVER=15) ---- */
    if (vad_flag) {
        s_hangover = VAD_HANGOVER;
    } else if (s_hangover > 0) {
        s_hangover--;
    }
    int vad_active = (s_hangover > 0) ? 1 : 0;

    /* ---- GCC-PHAT + DOA (每窗都算, 结果由 VAD 决定是否上报) ---- */
    {
        float lag_f[NUM_PAIRS];
        float prom[NUM_PAIRS];

        for (int p = 0; p < NUM_PAIRS; p++) {
            gcc_phat(s_pairs[p].ch_a, s_pairs[p].ch_b, head, &lag_f[p], &prom[p]);
        }

        /* 广义投影解算: proj_i = cos(θ - 轴线_i) = sign·K·lag_i
         * 两对正交轴 -> cosθ = Σ proj_i·cos(轴线_i), sinθ = Σ proj_i·sin(轴线_i)
         * (轴线为 0°/90° 时退化为 server 的 cos=-K·lag_x, sin=-K·lag_y) */
        float sign = BSP_DOA_INVERT ? 1.0f : -1.0f;
        float cos_est = 0.0f, sin_est = 0.0f;
        float prom_min = prom[0];

        for (int p = 0; p < NUM_PAIRS; p++) {
            float proj = sign * K_XY * lag_f[p];
            if (proj >  1.0f) proj =  1.0f;
            if (proj < -1.0f) proj = -1.0f;
            cos_est += proj * s_pairs[p].axis_cos;
            sin_est += proj * s_pairs[p].axis_sin;
            if (prom[p] < prom_min) prom_min = prom[p];
        }
        if (cos_est >  1.0f) cos_est =  1.0f;
        if (cos_est < -1.0f) cos_est = -1.0f;
        if (sin_est >  1.0f) sin_est =  1.0f;
        if (sin_est < -1.0f) sin_est = -1.0f;

        float az = atan2f(sin_est, cos_est) * 180.0f / PI_F;
        if (az < 0.0f) az += 360.0f;

        float conf = 0.0f;
        if (prom_min > MIN_PROMINENCE) {
            conf = (prom_min - 1.0f) / 2.0f;
            if (conf > 1.0f) conf = 1.0f;
        }

        s_last_az = az;
        s_res.az_deg     = az;
        s_res.confidence = conf;
        s_res.vad_active = vad_active;   /* 是否上报由 VAD 决定 */
        s_res.tdoa_x     = (int)lroundf(lag_f[0]);   /* 第 1 对 (MIC1,MIC3) 轴线 45° */
        s_res.tdoa_y     = (int)lroundf(lag_f[1]);   /* 第 2 对 (MIC2,MIC4) 轴线 135° */
        s_res.cos_est    = cos_est;
        s_res.sin_est    = sin_est;
        s_res.prominence = prom_min;
    }
    s_total_frames++;
}

/* ===================== 对外接口 ===================== */
void localizer_init(void)
{
    memset(&s_res, 0, sizeof(s_res));
    s_head = 0;
    s_count = 0;
    s_frames_since_eval = 0;
    s_calib = VAD_CALIB_WINDOWS;
    s_hangover = 0;
    s_noise_db = -90.0f;
    s_last_az = 0.0f;
    s_total_frames = 0;

    for (int k = 0; k <= NFFT / 2; k++) {
        float ang = -2.0f * PI_F * k / NFFT;
        s_w[k].r = cosf(ang);
        s_w[k].i = sinf(ang);
    }
    for (int i = 0; i < FFT_M; i++) {
        int r = 0, v = i;
        for (int b = 0; b < FFT_BITS; b++) {
            r = (r << 1) | (v & 1);
            v >>= 1;
        }
        s_rev[i] = (uint16_t)r;
    }
    for (int t = 0; t < WIN_N; t++) {
        s_hann[t] = 0.5f - 0.5f * cosf(2.0f * PI_F * t / (WIN_N - 1));
    }

    ESP_LOGI(TAG, "方形4麦: 边长%.0fmm 对角%.1fmm | NFFT=%d win=%d(%.1fms) hop=%d帧(%.1fms) MAX_LAG=%d K=%.4f",
             BSP_ARRAY_SIDE_M * 1000.0f, BSP_MIC_RADIUS_M * 2000.0f,
             NFFT, WIN_N, WIN_N * 1000.0f / BSP_SAMPLE_RATE,
             HOP_FRAMES, HOP_FRAMES * BSP_FRAME_SAMPLES * 1000.0f / BSP_SAMPLE_RATE,
             MAX_LAG, (double)K_XY);
}

/* 采集任务调用: 只做电平 + 写环形缓冲, 不做 GCC */
void localizer_push_frame(const int16_t *pcm)
{
    for (int c = 0; c < BSP_CHANNELS; c++) {
        float sum = 0.0f;
        for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
            float v = pcm[n * BSP_CHANNELS + c] * (1.0f / 32768.0f);
            sum += v * v;
        }
        s_res.levels_db[c] =
            10.0f * log10f(sum / BSP_FRAME_SAMPLES + 1e-12f);
    }

    for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
        for (int c = 0; c < BSP_CHANNELS; c++) {
            s_ring[c][s_head] = pcm[n * BSP_CHANNELS + c];
        }
        s_head = (s_head + 1) & (WIN_N - 1);
    }

    s_count += BSP_FRAME_SAMPLES;
    s_res.frame_count++;
    if (s_res.window_ready) {
        s_frames_since_eval++;
    }
}

/* 定位任务调用: 按 HOP 节拍返回 1 (窗口未满时等填满) */
int localizer_need_eval(void)
{
    if (!s_res.window_ready) {
        if (s_count >= WIN_N) {
            s_res.window_ready = 1;
            s_frames_since_eval = 0;
            return 1;
        }
        return 0;
    }
    if (s_frames_since_eval >= HOP_FRAMES) {
        s_frames_since_eval = 0;
        return 1;
    }
    return 0;
}

/* 定位任务调用: 真正跑 GCC (重计算, 放核0) */
void localizer_eval(void)
{
    evaluate_window();
}

/* 取结果 */
void localizer_get_result(loc_result_t *out)
{
    *out = s_res;
}
