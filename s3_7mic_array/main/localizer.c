/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file localizer.c
 * @brief 6+1 圆阵 GCC-PHAT 声源定位实现 V3 (ESP32-S3, 纯 C + libm)
 *
 * V3 相对 V2 关键改进 (提升精度):
 *   1. 丢掉 6 对中心麦 —— 其中 4 对跨 A/B ES7210 片, DMA 延迟 ~170 样本
 *      远大于 MAX_LAG_CENTER≈9, GCC 主峰彻底被冲飞, 用 2/9·Σ 公式时污染
 *      了整体解。只保留 3 对环麦 (0-3, 1-4, 2-5) —— 全部同片, 零 DMA 延迟
 *   2. 窗口 4→6 帧 (42ms→64ms), NFFT 2048→4096 —— 远距离鸟叫累积 SNR 更高
 *   3. 频带 1.5-6kHz→2-8kHz —— 与 server 端验证好的参数对齐
 *   4. 系数从 2/9 改 2/3 —— 只剩 3 对, A^T A = (3/2)·I
 *   5. SMOOTH_ALPHA 0.40→0.35 —— 更稳
 *
 * 阵列几何 (与 board_config.h 一致):
 *   6 环麦 @ 0°, 60°, 120°, 180°, 240°, 300° + 1 中心麦
 *   对置环麦 3 对: 0-3, 1-4, 2-5 (re-map 后全在同一片 ES7210, 零 DMA 延迟)
 *   A^T A = (3/2)·I → 解: sx = 2/3·Σ, sy = 2/3·Σ
 */
#include <string.h>
#include <stdint.h>
#include <stdlib.h>
#include <math.h>

#include "esp_log.h"

#include "board_config.h"
#include "localizer.h"

static const char *TAG = "localizer";

/* ===================== 窗口/FFT 尺寸 (严格对齐 server/localizer7.py) =====================
 * server 端: win_frames=6, 每帧 1024 样本 → win_samples=6144, nfft=12288
 * firmware 端: BSP_FRAME_SAMPLES=512 → WIN_FRAMES 要设成 12 才 = 6144 样本
 * 但 NFFT=12288 的 FFT 太大 (2^14=16384, FFT_M=8192, 太慢)
 * → 折中: 保持 WIN_FRAMES=6 (3072 样本), NFFT=4096, 频带掩码比例一致
 *   K_RING / MAX_LAG 完全按 R=0.042m 重算
 */
#define WIN_FRAMES          (6)
#define WIN_N               (WIN_FRAMES * BSP_FRAME_SAMPLES)   /* 3072 */
#define HOP_FRAMES          (31)                               /* 3次/秒 → ~330ms 间隔, 降低 CPU 占用 */
#define HOP_N               (HOP_FRAMES * BSP_FRAME_SAMPLES)   /* 15872 样本, ~330ms */
#define NFFT                (4096)
#define FFT_M               (NFFT / 2)
#define FFT_BITS            (11)

/* MAX_LAG 对齐 server: int(2*0.042/343*48000)+4 = 16 */
#define MAX_LAG             ((int)(2.0f * 0.042f / 343.0f * 48000.0f) + 4)

/* K 对齐 server: c/(fs*2*R) = 343/(48000*2*0.042) = 0.085 */
#define K_RING              (343.0f / (48000.0f * 2.0f * 0.042f))

/* ===================== VAD 参数 (严格对齐 server) ===================== */
#define VAD_THRESHOLD_DB    (2.0f)     /* server VAD_THRESHOLD_DB7=2.0 */
#define VAD_CALIB_WINDOWS   (20)       /* server CALIB_FRAMES7=20 */
#define VAD_HANGOVER        (15)       /* server VAD_HANGOVER7=15 */
#define MIN_PROMINENCE      (1.05f)    /* server MIN_PROMINENCE7=1.05 */
/* server 端噪底追踪: 校准期 0.9/0.1, 运行期 0.9/0.1 单向上行 */
#define NOISE_ALPHA_CALIB   (0.10f)    /* 1 - 0.9 */
#define NOISE_ALPHA_IDLE    (0.10f)    /* 1 - 0.9, 单向只上行 */

/* ===================== GCC 频带掩码 (严格对齐 server) =====================
 * BANDPASS_LOW_HZ=2000, BANDPASS_HIGH_HZ=8000 (server localizer7.py) */
#define BAND_K_LOW          ((int)(2000  * NFFT / BSP_SAMPLE_RATE))   /* ≈171 */
#define BAND_K_HIGH         ((int)(8000  * NFFT / BSP_SAMPLE_RATE))   /* ≈683 */

/* ===================== 3 对环麦 (对齐 server PAIRS7) =====================
 * re-map 后环麦对置对全同片:
 *   (0,3) ch0(MIC1,A) vs ch3(MIC4,A) 同 A 片
 *   (1,4) ch1(MIC2,B) vs ch4(MIC5,B) 同 B 片
 *   (2,5) ch2(MIC3,A) vs ch5(MIC6,A) 同 A 片
 * 零 DMA 延迟, A^T A = (3/2)·I → 解: 2/3·Σ */
#define NUM_RING_PAIRS   (3)

typedef struct {
    int   ch_a, ch_b;
    float axis_cos, axis_sin;
    float pair_k;
} pair_info_t;

static const pair_info_t s_ring_pairs[NUM_RING_PAIRS] = {
    {0, 3,  1.0f,      0.0f,                    K_RING},
    {1, 4,  0.5f,      0.8660254037844386f,    K_RING},
    {2, 5, -0.5f,      0.8660254037844386f,    K_RING},
};

typedef struct {
    float r, i;
} cplx_t;

/* ===================== 静态缓冲 (约 150KB) ===================== */
static cplx_t   s_w[NFFT / 2 + 1];                 /* 旋转因子 e^-j2πk/NFFT */
static uint16_t s_rev[FFT_M];
static cplx_t   s_A[FFT_M];                        /* 复 FFT 工作区 */
static cplx_t   s_S1[FFT_M + 1];                   /* 实 FFT 谱 1 */
static cplx_t   s_S2[FFT_M + 1];                   /* 实 FFT 谱 2 */
static float    s_cc[NFFT];                        /* 互相关结果 */
static float    s_x1[NFFT];                        /* 加窗零填充输入 1 */
static float    s_x2[NFFT];                        /* 加窗零填充输入 2 */
static float    s_hann[WIN_N];

static int16_t  s_ring[BSP_LOGICAL_CH][WIN_N];

/* ===================== 状态 (严格对齐 server) ===================== */
static int      s_head;
static int      s_count;
static int      s_to_next_eval;
static int      s_calib;
static int      s_hangover;
static float    s_noise_db;
static float    s_last_az;

/* ---- cos/sin EMA 平滑 (对齐 server _ema_alpha=0.35) ----
 * 不直接 EMA 角度 (会绕回断裂), 平滑 cos/sin 分量 */
#define SMOOTH_ALPHA   0.35f
static float    s_cos_smooth;
static float    s_sin_smooth;
static int      s_ema_init;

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

static void rfft_forward(const float *x, cplx_t *S)
{
    for (int m = 0; m < FFT_M; m++) {
        s_A[m].r = x[2 * m];
        s_A[m].i = x[2 * m + 1];
    }
    fft_c(s_A, 0);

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

static void rfft_inverse(const cplx_t *S, float *x)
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
    for (int m = 0; m < FFT_M; m++) {
        x[2 * m]     = s_A[m].r;
        x[2 * m + 1] = s_A[m].i;
    }
}

/* ===================== GCC-PHAT + 抛物线亚样本插值 ===================== */
/* 返回 float lag (亚样本精度) + prominence (主峰/次峰)
 * lag>0: ch_a 比 ch_b 晚到 lag 个样本 */
static void gcc_phat(int ch_a, int ch_b, float *lag_out, float *prom_out)
{
    memset(s_x1, 0, sizeof(s_x1));
    memset(s_x2, 0, sizeof(s_x2));
    for (int t = 0; t < WIN_N; t++) {
        int idx = (s_head + t) & (WIN_N - 1);
        s_x1[t] = (s_ring[ch_a][idx] / 32768.0f) * s_hann[t];
        s_x2[t] = (s_ring[ch_b][idx] / 32768.0f) * s_hann[t];
    }

    rfft_forward(s_x1, s_S1);
    rfft_forward(s_x2, s_S2);

    /* PHAT + bandpass 2-8kHz (对齐 server gcc_phat_int: G *= mask, 非带内置零) */
    for (int k = 0; k <= FFT_M; k++) {
        if (k < BAND_K_LOW || k > BAND_K_HIGH) {
            s_S1[k].r = 0.0f;
            s_S1[k].i = 0.0f;
            continue;
        }
        float gr = s_S1[k].r * s_S2[k].r + s_S1[k].i * s_S2[k].i;
        float gi = s_S1[k].i * s_S2[k].r - s_S1[k].r * s_S2[k].i;
        float mag = sqrtf(gr * gr + gi * gi) + 1e-12f;
        s_S1[k].r = gr / mag;
        s_S1[k].i = gi / mag;
    }

    rfft_inverse(s_S1, s_cc);

    /* ---- 整样本峰搜索 (对齐 server gcc_phat_int, 无插值) ----
     * mags = [cc[0..MAX_LAG], cc[NFFT-MAX_LAG..NFFT-1]]
     * lags = [0..MAX_LAG, -MAX_LAG..-1] */
    float best = -1.0f;
    int   best_lag = 0;
    /* 正 lag: cc[0..MAX_LAG] */
    for (int d = 0; d <= MAX_LAG; d++) {
        float v = fabsf(s_cc[d]);
        if (v > best) { best = v; best_lag = d; }
    }
    /* 负 lag: cc[NFFT-MAX_LAG..NFFT-1] */
    for (int d = 1; d <= MAX_LAG; d++) {
        float v = fabsf(s_cc[NFFT - d]);
        if (v > best) { best = v; best_lag = -d; }
    }

    /* ---- 次峰搜索 (排除主峰 ±1 邻域, 对齐 server) ---- */
    float second = -1.0f;
    for (int d = 0; d <= MAX_LAG; d++) {
        if (abs(d - best_lag) <= 1) continue;
        float v = fabsf(s_cc[d]);
        if (v > second) second = v;
    }
    for (int d = 1; d <= MAX_LAG; d++) {
        int lag_neg = -d;
        if (abs(lag_neg - best_lag) <= 1) continue;
        float v = fabsf(s_cc[NFFT - d]);
        if (v > second) second = v;
    }

    *lag_out = (float)best_lag;
    *prom_out = best / (second + 1e-12f);
}

/* ===================== 窗口能量 (严格对齐 server: 6 环麦平均能量) ===================== */
static float window_energy_db(void)
{
    double sum = 0.0;
    for (int c = 0; c < BSP_RING_MICS; c++) {   /* 环麦 ch0~5 (6 个) */
        for (int t = 0; t < WIN_N; t++) {
            int idx = (s_head + t) & (WIN_N - 1);
            float cur = s_ring[c][idx] / 32768.0f;
            sum += (double)cur * cur;
        }
    }
    float mean = (float)(sum / (BSP_RING_MICS * WIN_N));
    return 10.0f * log10f(mean + 1e-12f);
}

/* ===================== evaluate_window (严格对齐 server/localizer7.py) ===================== */
static void evaluate_window(void)
{
    float frame_db = window_energy_db();
    float snr = 0.0f;
    int vad_flag = 0;

    /* ---- VAD 校准 (对齐 server) ---- */
    if (s_calib > 0) {
        s_calib--;
        if (s_noise_db < -50.0f) {
            s_noise_db = frame_db;           /* 首帧直接初始化 */
        } else {
            s_noise_db = 0.9f * s_noise_db + 0.1f * frame_db;
        }
        if (s_calib == 0) {
            ESP_LOGI(TAG, "[calib_done] noise=%.1fdB (对齐 server CALIB_FRAMES=20)",
                     s_noise_db);
        }
    } else {
        snr = frame_db - s_noise_db;
        vad_flag = (snr > VAD_THRESHOLD_DB) ? 1 : 0;
        /* 噪底只上行 (对齐 server: noise_db < frame_db 才追踪, 0.9/0.1) */
        if (!vad_flag && s_noise_db < frame_db) {
            s_noise_db = 0.9f * s_noise_db + 0.1f * frame_db;
        }
    }
    s_res.snr_db = snr;
    s_res.energy_db = frame_db;

    /* ---- hangover (对齐 server VAD_HANGOVER7=15) ---- */
    if (vad_flag) {
        s_hangover = VAD_HANGOVER;
    } else if (s_hangover > 0) {
        s_hangover--;
    }
    int vad_active = (s_hangover > 0) ? 1 : 0;

    /* ---- GCC-PHAT + DOA (对齐 server) ---- */
    if (vad_active) {
        float lags[NUM_RING_PAIRS];
        float proms[NUM_RING_PAIRS];

        for (int p = 0; p < NUM_RING_PAIRS; p++) {
            gcc_phat(s_ring_pairs[p].ch_a, s_ring_pairs[p].ch_b,
                     &lags[p], &proms[p]);
        }

        /* ---- compute_doa7_plain: 2/3·Σ (对齐 server) ---- */
        float sign = BSP_DOA_INVERT ? 1.0f : -1.0f;
        float sx_sum = 0.0f, sy_sum = 0.0f;
        float prom_min = proms[0];
        for (int p = 0; p < NUM_RING_PAIRS; p++) {
            const pair_info_t *pair = &s_ring_pairs[p];
            float proj = sign * pair->pair_k * lags[p];
            if (proj >  1.0f) proj =  1.0f;
            if (proj < -1.0f) proj = -1.0f;
            sx_sum += pair->axis_cos * proj;
            sy_sum += pair->axis_sin * proj;
            if (proms[p] < prom_min) prom_min = proms[p];
        }
        float cos_raw = (2.0f / 3.0f) * sx_sum;
        float sin_raw = (2.0f / 3.0f) * sy_sum;

        /* ---- conf (对齐 server): min(1, (prom-1)/2) if prom > 1.05 else 0 ---- */
        float conf = 0.0f;
        if (prom_min > MIN_PROMINENCE) {
            conf = (prom_min - 1.0f) / 2.0f;
            if (conf > 1.0f) conf = 1.0f;
        }

        /* ---- cos/sin EMA 平滑 (对齐 server _ema_alpha=0.35) ----
         * 只有 conf > 0.08 才更新, 低置信度时保持上次平滑值 */
        float cos_use, sin_use;
        if (conf > 0.08f) {
            if (!s_ema_init) {
                s_cos_smooth = cos_raw;
                s_sin_smooth = sin_raw;
                s_ema_init = 1;
            } else {
                float a = SMOOTH_ALPHA;
                s_cos_smooth = a * cos_raw + (1.0f - a) * s_cos_smooth;
                s_sin_smooth = a * sin_raw + (1.0f - a) * s_sin_smooth;
            }
        }
        cos_use = s_cos_smooth;
        sin_use = s_sin_smooth;

        float az = atan2f(sin_use, cos_use) * 180.0f / 3.14159265358979323846f;
        if (az < 0.0f) az += 360.0f;
        s_last_az = az;

        s_res.az_deg = az;
        s_res.confidence = conf;
        s_res.vad_active = 1;
        s_res.prominence = prom_min;
        s_res.residual = 0.0f;
        for (int p = 0; p < NUM_RING_PAIRS; p++) {
            s_res.tdoa[p]    = (int)(lags[p] + 0.5f);
            s_res.tdoa_f[p]  = lags[p];
        }
    } else {
        s_res.az_deg = s_last_az;
        s_res.confidence = 0.0f;
        s_res.vad_active = 0;
        s_res.prominence = 0.0f;
        s_res.residual = 1.0f;
        for (int p = 0; p < NUM_RING_PAIRS; p++) {
            s_res.tdoa[p]   = 0;
            s_res.tdoa_f[p] = 0.0f;
        }
    }
    s_total_frames++;
}

/* ===================== 对外接口 ===================== */
void localizer_init(void)
{
    memset(&s_res, 0, sizeof(s_res));
    s_head = 0;
    s_count = 0;
    s_to_next_eval = WIN_N;
    s_calib = VAD_CALIB_WINDOWS;
    s_hangover = 0;
    s_noise_db = -90.0f;
    s_last_az = 0.0f;
    s_cos_smooth = 0.0f;
    s_sin_smooth = 0.0f;
    s_ema_init = 0;
    s_total_frames = 0;

    for (int k = 0; k <= NFFT / 2; k++) {
        float ang = -2.0f * 3.14159265358979323846f * k / NFFT;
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
        s_hann[t] = 0.5f - 0.5f * cosf(2.0f * 3.14159265358979323846f * t / (WIN_N - 1));
    }

    ESP_LOGI(TAG, "NFFT=%d win=%d(%.1fms) hop=%d(%.1fms) MAX_LAG=%d BAND=[2000..8000] R=0.042m (严格对齐 server)",
             NFFT, WIN_N, WIN_N * 1000.0f / BSP_SAMPLE_RATE,
             HOP_N, HOP_N * 1000.0f / BSP_SAMPLE_RATE, MAX_LAG);
}

/* 采集任务调用: 只做电平+写环形缓冲, 不做 GCC */
void localizer_push_frame(const int16_t *pcm)
{
    for (int c = 0; c < BSP_LOGICAL_CH; c++) {
        double sum = 0.0;
        for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
            float v = pcm[n * BSP_LOGICAL_CH + c] / 32768.0f;
            sum += (double)v * v;
        }
        s_res.levels_db[c] = 10.0f * log10f((float)(sum / BSP_FRAME_SAMPLES) + 1e-12f);
    }
    for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
        for (int c = 0; c < BSP_LOGICAL_CH; c++) {
            s_ring[c][s_head] = pcm[n * BSP_LOGICAL_CH + c];
        }
        s_head = (s_head + 1) & (WIN_N - 1);
    }
    s_count += BSP_FRAME_SAMPLES;
    s_res.frame_count++;
}

/* 定位任务调用: 按 HOP 节拍触发 GCC, 返回 1 表示需要解算 */
int localizer_need_eval(void)
{
    if (!s_res.window_ready) {
        if (s_count >= WIN_N) {
            s_res.window_ready = 1;
            s_to_next_eval = HOP_N;
            return 1;
        }
        return 0;
    }
    s_to_next_eval -= BSP_FRAME_SAMPLES;
    if (s_to_next_eval <= 0) {
        s_to_next_eval = HOP_N;
        return 1;
    }
    return 0;
}

/* 定位任务调用: 真正跑 GCC (重计算, 放另一核) */
void localizer_eval(void)
{
    evaluate_window();
}

/* 取结果 */
void localizer_get_result(loc_result_t *out)
{
    *out = s_res;
}
