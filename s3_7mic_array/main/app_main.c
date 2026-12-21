/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file app_main.c
 * @brief ESP32-S3 双 ES7210 6+1 圆阵 — 双核解耦架构
 *
 *   核1: capture_task (prio 10) — I2S 读 + remap + 写环形缓冲
 *   核0: loc_task    (prio  9) — 查节拍 → 跑 GCC-PHAT → 极简打印
 *
 * 以前 GCC 同步跑在采集任务里导致 112ms 阻塞 → I2S 缓冲溢出 → 卡死。
 * 现在 NFFT=2048 + 双核 → GCC 约 22ms，采集永不阻塞。
 *
 * slot -> 逻辑通道映射:
 *   A: slot0=MIC1(0°) slot1=MIC3(120°) slot2=MIC4(180°) slot3=MIC6(300°)
 *   B: slot0=MIC2(60°) slot1=MIC5(240°) slot2=MIC7(圆心) slot3=未接丢弃
 */
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_codec_dev.h"
#include <math.h>

#include "board_config.h"
#include "es7210_dual.h"
#include "localizer.h"

static const char *TAG = "s3_array";

/* 把 esp_timer 微秒时间戳格式化成 HH:MM:SS:mmm (boot 以来的时间) */
static void fmt_time(char *buf, size_t buflen)
{
    int64_t us = esp_timer_get_time();
    int64_t ms = us / 1000;
    int hh = (int)(ms / 3600000);
    int mm = (int)((ms % 3600000) / 60000);
    int ss = (int)((ms % 60000) / 1000);
    int ml = (int)(ms % 1000);
    snprintf(buf, buflen, "%02d:%02d:%02d:%03d", hh, mm, ss, ml);
}

static int16_t s_raw_a[BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES];
static int16_t s_raw_b[BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES];
static int16_t s_pcm[BSP_LOGICAL_CH * BSP_FRAME_SAMPLES];

/* B 片通道索引 (usb remap: sb[0]→ch4, sb[2]→ch5, sb[1]→ch6) */
#define B_CH0_IDX  (4)
#define B_CH1_IDX  (5)
#define B_CH2_IDX  (6)
static int16_t s_b_prev[3 * BSP_FRAME_SAMPLES];
static int16_t s_b_cur[3 * BSP_FRAME_SAMPLES];   /* DMA 对齐用, 移到全局避免栈溢出 */
static bool    s_b_prev_valid = false;
static int     s_dma_offset = 0;   /* 动态校准值, 开机后自动填充 */

/* ---- 开机 DMA 校准: ch0(A s0) vs ch6(B s1, 圆心) 时域互相关 ----
 * 因为圆心到任何边缘麦都是 R=42mm, 声学延迟仅 ±6 样本,
 * 远小于 DMA 偏移 ~170, 所以 GCC 主峰就是纯 DMA 偏移。
 * 返回值: +N = B 早到 N 样本, -N = B 晚到 N 样本 */
#define CALIB_FRAMES    (10)
#define CALIB_SAMPLES   (CALIB_FRAMES * BSP_FRAME_SAMPLES)
#define CALIB_SEARCH    (256)
static int16_t s_calib_a[CALIB_SAMPLES];   /* A s0 (ch0 原始) */
static int16_t s_calib_b[CALIB_SAMPLES];   /* B s1 (ch6 原始, 圆心) */
static int     s_calib_idx = 0;
static bool    s_dma_calib_done = false;

static int measure_dma_offset(void)
{
    /* 与 server/localizer7.py _estimate_b_offset 符号完全一致:
     *   +lag = B 晚到 lag 样本
     *   -lag = B 早到 |lag| 样本 */
    float a_mean = 0.0f, b_mean = 0.0f;
    for (int i = 0; i < CALIB_SAMPLES; i++) {
        a_mean += (float)s_calib_a[i];
        b_mean += (float)s_calib_b[i];
    }
    a_mean /= CALIB_SAMPLES;
    b_mean /= CALIB_SAMPLES;

    int n = CALIB_SAMPLES - CALIB_SEARCH;
    float best_corr = 0.0f;
    int   best_lag  = 0;

    for (int lag = -CALIB_SEARCH; lag <= CALIB_SEARCH; lag++) {
        float corr = 0.0f;
        for (int i = 0; i < n; i++) {
            float av = (float)s_calib_a[i]     - a_mean;
            float bv = (float)s_calib_b[i + lag] - b_mean;
            corr += av * bv;
        }
        if (fabsf(corr) > fabsf(best_corr)) {
            best_corr = corr;
            best_lag  = lag;
        }
    }
    return best_lag;   /* +N = B 晚到 N, -N = B 早到 N (对齐 server) */
}

static es7210_dual_t s_audio;

#define DEAD_WARN_EVERY_FRAMES  (100)

static bool frame_all_dead(const int16_t *buf, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        if (buf[i] != (int16_t)0xFFFF) return false;
    }
    return true;
}

static void remap_frame(void)
{
    for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
        const int16_t *sa = &s_raw_a[n * BSP_CHIP_CHANNELS];
        const int16_t *sb = &s_raw_b[n * BSP_CHIP_CHANNELS];
        int16_t *o = &s_pcm[n * BSP_LOGICAL_CH];
        /*
         * 与 s3_7mic_usb / server/localizer7.py 完全一致
         * ES7210 TDM slot 交叉 (旧工程实测): slot1=MIC3, slot2=MIC2
         *   ch0=0°(A s0)  ch1=60°(A s2)  ch2=120°(A s1) ch3=180°(A s3)
         *   ch4=240°(B s0) ch5=300°(B s2) ch6=圆心(B s1)
         */
        o[0] = sa[0];
        o[1] = sa[2];
        o[2] = sa[1];
        o[3] = sa[3];
        o[4] = sb[0];
        o[5] = sb[2];
        o[6] = sb[1];
    }
}

/* =====================================================
 * DMA 对齐: 把 B 片通道 (ch4,ch5,ch6) 整体前移 DMA_B_OFFSET 样本
 *
 * 两片 ES7210 共享 BCK/WS 但 DMA 启动不同步 → B 片数据流恒定早到 ~170 样本。
 * 2/3 对置对跨 A/B 片 (1,4)(2,5), 声学 TDOA 仅 ±12 样本, 必须对齐。
 *
 * 做法和 server localizer7.py _align_ab() 完全一致:
 *   cat = [prev_b, cur_b]   // 拼上一帧 B 和当前帧 B
 *   aligned = cat[DMA_B_OFFSET : DMA_B_OFFSET + FRAME]  // 前移 170 样本
 *   prev_b = cur_b           // 当前帧存为历史
 * ===================================================== */
static void dma_align_b(void)
{
    const int B_IDX[3] = { B_CH0_IDX, B_CH1_IDX, B_CH2_IDX };
    const int off = s_dma_offset;
    const int N = BSP_FRAME_SAMPLES;

    /* 把当前帧 B 片 3 通道抽到全局缓冲 s_b_cur (避免栈分配) */
    for (int c = 0; c < 3; c++) {
        int idx = B_IDX[c];
        for (int t = 0; t < N; t++)
            s_b_cur[c * N + t] = s_pcm[t * BSP_LOGICAL_CH + idx];
    }

    if (off <= 0 || !s_b_prev_valid) {
        if (!s_b_prev_valid) {
            memcpy(s_b_prev, s_b_cur, sizeof(s_b_prev));
            s_b_prev_valid = true;
        }
        return;
    }

    /* off > 0: B 比 A 早到 off 样本 → 把 B 往后拖 off 样本 */
    for (int c = 0; c < 3; c++) {
        int idx = B_IDX[c];
        const int16_t *prev = &s_b_prev[c * N];
        const int16_t *cur  = &s_b_cur[c * N];
        for (int t = 0; t < N; t++) {
            int16_t val = (t < off) ? prev[N - off + t] : cur[t - off];
            s_pcm[t * BSP_LOGICAL_CH + idx] = val;
        }
    }

    memcpy(s_b_prev, s_b_cur, sizeof(s_b_prev));
    s_b_prev_valid = true;
}

/* =====================================================
 * 采集任务 — 核1, 高频, 永不阻塞
 * 单帧循环: I2S读(~10.67ms) + remap(~1ms) + 写缓冲(<1ms) ≈ 12ms
 * ===================================================== */
static void capture_task(void *arg)
{
    (void)arg;
    int dead_a = 0, dead_b = 0;
    bool first = true;

    for (;;) {
        es7210_dual_read(&s_audio, s_raw_a, s_raw_b, BSP_FRAME_SAMPLES);

        if (first) {
            first = false;
            ESP_LOGI(TAG, "首帧 A[0..3]=%5d %5d %5d %5d  B[0..3]=%5d %5d %5d %5d",
                     s_raw_a[0], s_raw_a[1], s_raw_a[2], s_raw_a[3],
                     s_raw_b[0], s_raw_b[1], s_raw_b[2], s_raw_b[3]);
        }

        if (frame_all_dead(s_raw_a, BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES)) {
            if (++dead_a == DEAD_WARN_EVERY_FRAMES) {
                int v = 0;
                esp_codec_dev_read_reg(s_audio.codec[0], 0x00, &v);
                ESP_LOGW(TAG, "A片全0xFFFF -> reg0x00=0x%02X", v & 0xFF);
                dead_a = 0;
            }
        } else { dead_a = 0; }
        if (frame_all_dead(s_raw_b, BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES)) {
            if (++dead_b == DEAD_WARN_EVERY_FRAMES) {
                int v = 0;
                esp_codec_dev_read_reg(s_audio.codec[1], 0x00, &v);
                ESP_LOGW(TAG, "B片全0xFFFF -> reg0x00=0x%02X", v & 0xFF);
                dead_b = 0;
            }
        } else { dead_b = 0; }

        /* ---- 开机自动 DMA 校准 (前 10 帧) ---- */
        if (!s_dma_calib_done) {
            /* 攒 A s0 (ch0 原始) 和 B s1 (ch6 圆心原始) */
            for (int t = 0; t < BSP_FRAME_SAMPLES; t++) {
                s_calib_a[s_calib_idx + t] = s_raw_a[t * BSP_CHIP_CHANNELS + 0];  /* A s0 */
                s_calib_b[s_calib_idx + t] = s_raw_b[t * BSP_CHIP_CHANNELS + 1];  /* B s1 圆心 */
            }
            s_calib_idx += BSP_FRAME_SAMPLES;
            if (s_calib_idx >= CALIB_SAMPLES) {
                int raw = measure_dma_offset();
                /* 与 server/localizer7.py _estimate_b_offset 符号完全一致:
                 *   raw > 0 = B 晚到 N 样本
                 *   raw < 0 = B 早到 |N| 样本 (实测常见值 -111 ~ -170)
                 * 对齐量 = max(0, -raw) — 只有 B 早到才需要往后拖
                 * server 同公式: b_offset = max(0, -estimate_return) */
                s_dma_offset = (-raw > 0) ? -raw : 0;
                s_dma_calib_done = true;
                ESP_LOGI(TAG, "DMA 校准: raw=%+d, 使用 b_offset=%d", raw, s_dma_offset);
                /* 首帧历史: 让 dma_align_b 有 prev 可用 */
                remap_frame();
                const int B_IDX_INIT[3] = { B_CH0_IDX, B_CH1_IDX, B_CH2_IDX };
                for (int c = 0; c < 3; c++) {
                    int idx = B_IDX_INIT[c];
                    for (int t = 0; t < BSP_FRAME_SAMPLES; t++)
                        s_b_prev[c * BSP_FRAME_SAMPLES + t] = s_pcm[t * BSP_LOGICAL_CH + idx];
                }
                s_b_prev_valid = true;
            }
            continue;   /* 校准期间不推 localizer */
        }

        remap_frame();
        dma_align_b();
        localizer_push_frame(s_pcm);
    }
}

/* =====================================================
 * 定位任务 — 核0, 节拍驱动, 让出 CPU 喂看门狗
 * GCC-PHAT 9对 × NFFT=2048 ≈ 22ms, 32ms HOP 节拍
 * 关键: eval 完必须 vTaskDelay(1) 让 IDLE 跑, 否则 5s 后看门狗炸
 * ===================================================== */
static void loc_task(void *arg)
{
    (void)arg;
    loc_result_t res;

    for (;;) {
        if (localizer_need_eval()) {
            localizer_eval();           /* 重计算: 9对 GCC-PHAT ≈ 22ms */
            localizer_get_result(&res);

            /* ---- 极简输出 + 时间戳 ---- */
            if (res.vad_active && res.confidence > 0.01f) {
                char ts[16];
                fmt_time(ts, sizeof(ts));
                ESP_LOGI(TAG, "DOA %6.1f SNR %5.1fdB conf %.2f time:%s",
                         res.az_deg, res.snr_db, res.confidence, ts);
            }
            vTaskDelay(1);  /* ← 关键! 让出 1 tick 给 IDLE0 喂狗 */
        } else {
            vTaskDelay(pdMS_TO_TICKS(2));
        }
    }
}

static void app_task(void *arg)
{
    (void)arg;
    ESP_LOGI(TAG, "双核架构: cap(核1,prio10) + loc(核0,prio9), GCC 2048点");

    es7210_dual_init(&s_audio);
    localizer_init();

    xTaskCreatePinnedToCore(capture_task, "cap", 8192, NULL, 10, NULL, 1);
    xTaskCreatePinnedToCore(loc_task,     "loc", 16384, NULL,  9, NULL, 0);

    ESP_LOGI(TAG, "采集+定位双任务已启动");
    vTaskDelete(NULL);
}

void app_main(void)
{
    xTaskCreate(app_task, "app_init", 8192, NULL, 5, NULL);
}
