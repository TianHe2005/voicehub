/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file localizer.c
 * @brief 6+1 圆阵 GCC-PHAT 声源定位实现 (ESP32-P4, 纯 C + libm)
 *
 * FFT: radix-2 DIT 复数 FFT (长度 M=NFFT/2=2048) + 实序列前/后处理封装。
 * GCC-PHAT: R = IFFT( X1·conj(X2) / |X1·conj(X2)| ), 峰值索引即时延。
 * DOA: 三对 60° 间隔对置麦给出单位向量在 0°/60°/120° 三轴上的投影,
 *      最小二乘闭合解 (U^T U = 3/2·I):
 *        sx = 2/3·(p0 + 0.5·p1 - 0.5·p2)
 *        sy = 2/3·(√3/2·p1 + √3/2·p2)
 */
#include <string.h>
#include <stdint.h>
#include <stdlib.h>
#include <math.h>

#include "esp_log.h"

#include "board_config.h"
#include "localizer.h"

static const char *TAG = "localizer";

/* ===================== 窗口/FFT 尺寸 ===================== */
#define WIN_FRAMES          (4)
#define WIN_N               (WIN_FRAMES * BSP_FRAME_SAMPLES)   /* 2048 (42.7ms) */
#define HOP_FRAMES          (2)
#define HOP_N               (HOP_FRAMES * BSP_FRAME_SAMPLES)   /* 1024 (21.3ms, 50% overlap) */
#define NFFT                (4096)
#define FFT_M               (NFFT / 2)                        /* 复 FFT 长度 2048 */
#define FFT_BITS            (11)

/* 物理最大时延样本数 + 余量 */
#define MAX_LAG             ((int)(2.0f * BSP_ARRAY_RADIUS_M / BSP_SOUND_SPEED_MPS * BSP_SAMPLE_RATE) + 4)
/* lag(样本) -> 方向投影余弦 */
#define K_LAG               (BSP_SOUND_SPEED_MPS / ((float)BSP_SAMPLE_RATE * 2.0f * BSP_ARRAY_RADIUS_M))

/* ===================== VAD 参数 ===================== */
#define VAD_THRESHOLD_DB    (4.0f)
#define VAD_CALIB_WINDOWS   (20)
#define VAD_HANGOVER        (8)
#define MIN_PROMINENCE      (1.3f)

/* 对置对: 逻辑通道索引 (MIC1..6 = 0..5), 对应轴 0°/60°/120° */
static const int PAIR_A[LOC_PAIRS] = {0, 1, 2};
static const int PAIR_B[LOC_PAIRS] = {3, 4, 5};
#define AXIS60_COS          (0.5f)
#define AXIS60_SIN          (0.8660254037844386f)
#define AXIS120_COS         (-0.5f)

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

/* ===================== 状态 ===================== */
static int      s_head;        /* 下一个写入位置 */
static int      s_count;       /* 累计写入样本数 */
static int      s_to_next_eval;
static int      s_calib;
static int      s_hangover;
static float    s_noise_db;
static float    s_last_az;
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
        int step = NFFT / len;    /* 在全长度旋转因子表中的步进 */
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

/* 实序列前向 FFT: x[NFFT] -> S[0..FFT_M] (S[0]/S[M] 虚部为0) */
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
        /* Fe = 0.5(Ak + conj(A[M-k])); D = 0.5(Ak - conj(A[M-k])) */
        float fer = 0.5f * (akr + amr);
        float fei = 0.5f * (aki - ami);
        float dr  = 0.5f * (akr - amr);
        float di  = 0.5f * (aki + ami);
        /* S = Fe - j·W·D, W = e^-j2πk/NFFT */
        float wr = s_w[k].r, wi = s_w[k].i;
        float p = wr * dr - wi * di;   /* Re(W·D) */
        float q = wr * di + wi * dr;   /* Im(W·D) */
        S[k].r = fer + q;
        S[k].i = fei - p;
    }
}

/* 实序列逆向 FFT: S[0..FFT_M] -> x[NFFT] */
static void rfft_inverse(const cplx_t *S, float *x)
{
    for (int k = 0; k < FFT_M; k++) {
        float xkr = S[k].r, xki = S[k].i;
        /* conj(S[M-k]), k=0 时取 S[M] */
        const cplx_t *sm = &S[(k == 0) ? FFT_M : (FFT_M - k)];
        float xcr = sm->r, xci = -sm->i;
        float pr = 0.5f * (xkr + xcr);
        float pi = 0.5f * (xki + xci);
        float qr = 0.5f * (xkr - xcr);
        float qi = 0.5f * (xki - xci);
        /* A = P + j·W^-1·Q, W^-1=(wr,-wi) */
        float wr = s_w[k].r, wi = s_w[k].i;
        float u = wr * qr + wi * qi;   /* Re(W^-1·Q) */
        float v = wr * qi - wi * qr;   /* Im(W^-1·Q) */
        s_A[k].r = pr - v;             /* j(u+jv) = -v + ju */
        s_A[k].i = pi + u;
    }
    fft_c(s_A, 1);
    for (int m = 0; m < FFT_M; m++) {
        x[2 * m]     = s_A[m].r;
        x[2 * m + 1] = s_A[m].i;
    }
}

/* ===================== GCC-PHAT ===================== */
/* lag>0: ch1 比 ch2 晚到 lag 个样本 (与旧工程同符号约定) */
static void gcc_phat(int ch1, int ch2, int *lag_out, float *prom_out)
{
    memset(s_x1, 0, sizeof(s_x1));
    memset(s_x2, 0, sizeof(s_x2));
    for (int t = 0; t < WIN_N; t++) {
        int idx = (s_head + t) & (WIN_N - 1);
        s_x1[t] = (s_ring[ch1][idx] / 32768.0f) * s_hann[t];
        s_x2[t] = (s_ring[ch2][idx] / 32768.0f) * s_hann[t];
    }

    rfft_forward(s_x1, s_S1);
    rfft_forward(s_x2, s_S2);

    /* G = X1·conj(X2) / |·|  (PHAT 只留相位) */
    for (int k = 0; k <= FFT_M; k++) {
        float gr = s_S1[k].r * s_S2[k].r + s_S1[k].i * s_S2[k].i;
        float gi = s_S1[k].i * s_S2[k].r - s_S1[k].r * s_S2[k].i;
        float mag = sqrtf(gr * gr + gi * gi) + 1e-12f;
        s_S1[k].r = gr / mag;
        s_S1[k].i = gi / mag;
    }

    rfft_inverse(s_S1, s_cc);

    float best = -1.0f, second = -1.0f;
    int best_lag = 0;
    for (int d = 0; d <= MAX_LAG; d++) {
        float v = fabsf(s_cc[d]);
        if (v > best) { best = v; best_lag = d; }
    }
    for (int d = 1; d <= MAX_LAG; d++) {
        float v = fabsf(s_cc[NFFT - d]);
        if (v > best) { best = v; best_lag = -d; }
    }
    /* 次峰: 排除主峰 ±1 邻域 */
    for (int d = 0; d <= MAX_LAG; d++) {
        if (abs(d - best_lag) <= 1) continue;
        float v = fabsf(s_cc[d]);
        if (v > second) second = v;
    }
    for (int d = 1; d <= MAX_LAG; d++) {
        if (abs(-d - best_lag) <= 1) continue;
        float v = fabsf(s_cc[NFFT - d]);
        if (v > second) second = v;
    }

    *lag_out = best_lag;
    *prom_out = best / (second + 1e-12f);
}

/* ===================== 窗口解算 ===================== */
static float window_energy_db(void)
{
    double sum = 0.0;
    for (int c = 0; c < BSP_LOGICAL_CH; c++) {
        for (int t = 0; t < WIN_N; t++) {
            int idx = (s_head + t) & (WIN_N - 1);
            float v = s_ring[c][idx] / 32768.0f;
            sum += (double)v * v;
        }
    }
    float mean = (float)(sum / (BSP_LOGICAL_CH * WIN_N));
    return 10.0f * log10f(mean + 1e-12f);
}

static void evaluate_window(void)
{
    float frame_db = window_energy_db();
    s_res.energy_db = frame_db;

    float snr = 0.0f;
    int vad = 0;
    if (s_calib > 0) {
        s_calib--;
        if (s_noise_db < -50.0f) {
            s_noise_db = frame_db;   /* 首个校准窗: 直接赋初值 */
        } else {
            s_noise_db = 0.9f * s_noise_db + 0.1f * frame_db;
        }
    } else {
        snr = frame_db - s_noise_db;
        vad = (snr > VAD_THRESHOLD_DB) ? 1 : 0;
        if (!vad && s_noise_db < frame_db) {
            s_noise_db = 0.9f * s_noise_db + 0.1f * frame_db;
        }
    }
    s_res.snr_db = snr;

    if (vad) {
        s_hangover = VAD_HANGOVER;
    } else if (s_hangover > 0) {
        s_hangover--;
    }

    if (s_hangover > 0) {
        int lag[LOC_PAIRS];
        float prom[LOC_PAIRS];
        for (int p = 0; p < LOC_PAIRS; p++) {
            gcc_phat(PAIR_A[p], PAIR_B[p], &lag[p], &prom[p]);
        }

        float sign = BSP_DOA_INVERT ? 1.0f : -1.0f;
        float proj[LOC_PAIRS];
        float prom_min = prom[0];
        for (int p = 0; p < LOC_PAIRS; p++) {
            proj[p] = sign * K_LAG * lag[p];
            if (proj[p] > 1.0f) proj[p] = 1.0f;
            if (proj[p] < -1.0f) proj[p] = -1.0f;
            s_res.tdoa[p] = lag[p];
            if (prom[p] < prom_min) prom_min = prom[p];
        }

        /* 三轴投影最小二乘: 轴 0°(1,0), 60°(1/2,√3/2), 120°(-1/2,√3/2) */
        float sx = (2.0f / 3.0f) * (proj[0] + AXIS60_COS * proj[1] + AXIS120_COS * proj[2]);
        float sy = (2.0f / 3.0f) * (AXIS60_SIN * proj[1] + AXIS60_SIN * proj[2]);
        float az = atan2f(sy, sx) * 180.0f / 3.14159265358979323846f;
        if (az < 0.0f) az += 360.0f;
        s_last_az = az;

        s_res.az_deg = az;
        if (prom_min > MIN_PROMINENCE) {
            float conf = (prom_min - 1.0f) / 2.0f;
            s_res.confidence = (conf > 1.0f) ? 1.0f : conf;
        } else {
            s_res.confidence = 0.0f;
        }
        s_res.vad_active = 1;
    } else {
        s_res.vad_active = 0;
        s_res.confidence = 0.0f;
        for (int p = 0; p < LOC_PAIRS; p++) s_res.tdoa[p] = 0;
        s_res.az_deg = s_last_az;
    }
    s_res.noise_db = s_noise_db;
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

    /* 旋转因子表 w[k] = e^-j2πk/NFFT */
    for (int k = 0; k <= NFFT / 2; k++) {
        float ang = -2.0f * 3.14159265358979323846f * k / NFFT;
        s_w[k].r = cosf(ang);
        s_w[k].i = sinf(ang);
    }
    /* 位反转表 (FFT_M=2048, 11bit) */
    for (int i = 0; i < FFT_M; i++) {
        int r = 0, v = i;
        for (int b = 0; b < FFT_BITS; b++) {
            r = (r << 1) | (v & 1);
            v >>= 1;
        }
        s_rev[i] = (uint16_t)r;
    }
    /* Hann 窗 */
    for (int t = 0; t < WIN_N; t++) {
        s_hann[t] = 0.5f - 0.5f * cosf(2.0f * 3.14159265358979323846f * t / (WIN_N - 1));
    }

    ESP_LOGI(TAG, "定位器: FFT=%d 窗=%d(%.1fms) hop=%d(%.1fms) MAX_LAG=%d样本 K=%.4f",
             NFFT, WIN_N, WIN_N * 1000.0f / BSP_SAMPLE_RATE,
             HOP_N, HOP_N * 1000.0f / BSP_SAMPLE_RATE, MAX_LAG, (double)K_LAG);
}

void localizer_process_frame(const int16_t *pcm, loc_result_t *out)
{
    /* 1. 每通道单帧 RMS 电平 */
    for (int c = 0; c < BSP_LOGICAL_CH; c++) {
        double sum = 0.0;
        for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
            float v = pcm[n * BSP_LOGICAL_CH + c] / 32768.0f;
            sum += (double)v * v;
        }
        s_res.levels_db[c] = 10.0f * log10f((float)(sum / BSP_FRAME_SAMPLES) + 1e-12f);
    }

    /* 2. 写入环形缓冲 */
    for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
        for (int c = 0; c < BSP_LOGICAL_CH; c++) {
            s_ring[c][s_head] = pcm[n * BSP_LOGICAL_CH + c];
        }
        s_head = (s_head + 1) & (WIN_N - 1);
    }
    s_count += BSP_FRAME_SAMPLES;
    s_res.frame_count++;

    /* 3. 按 HOP 节拍解算 */
    if (!s_res.window_ready) {
        if (s_count >= WIN_N) {
            s_res.window_ready = 1;
            s_to_next_eval = HOP_N;  /* 再积累一个 hop 后开始首次解算 */
            ESP_LOGI(TAG, "滑动窗口已填满, 开始定位 (VAD 校准前 %d 窗)", VAD_CALIB_WINDOWS);
        }
    } else {
        s_to_next_eval -= BSP_FRAME_SAMPLES;
        if (s_to_next_eval <= 0) {
            s_to_next_eval = HOP_N;
            evaluate_window();
        }
    }

    *out = s_res;
}
