/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file app_main.c
 * @brief ESP32-P4 双 ES7210 6+1 圆阵: 同步读取 + 板端声源定位
 *
 * 数据链路:
 *   共享 MCLK/BCK/WS
 *     ├─ ES7210-A (TDM 4slot) ─DIN0─► I2S0(主机) ─┐
 *     └─ ES7210-B (TDM 4slot) ─DIN1─► I2S1(从机) ─┤
 *                                                 ▼
 *                每帧读取两片原始 slot -> 映射为逻辑 MIC1..7
 *                -> localizer (VAD + GCC-PHAT + 三对轴 DOA) -> 串口慢速打印
 *
 * slot -> 逻辑通道映射 (详见 board_config.h):
 *   A: slot0=MIC1(0°) slot1=MIC3(120°) slot2=MIC4(180°) slot3=MIC6(300°)
 *   B: slot0=MIC2(60°) slot1=MIC5(240°) slot2=MIC7(圆心) slot3=未接丢弃
 */
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_codec_dev.h"

#include "board_config.h"
#include "es7210_dual.h"
#include "localizer.h"

static const char *TAG = "p4_array";

/* 采集缓冲 (静态分配) */
static int16_t s_raw_a[BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES];
static int16_t s_raw_b[BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES];
static int16_t s_pcm[BSP_LOGICAL_CH * BSP_FRAME_SAMPLES];

static es7210_dual_t s_audio;

/* 串口打印节拍 (帧长 10.67ms): DOA 5Hz, 电平 1Hz, 偏好慢速打印 */
#define DOA_PRINT_EVERY_FRAMES    (19)    /* ~203ms */
#define LVL_PRINT_EVERY_FRAMES    (94)    /* ~1.00s */
#define DEAD_WARN_EVERY_FRAMES    (100)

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
        o[0] = sa[0];   /* MIC1 0°    */
        o[1] = sb[0];   /* MIC2 60°   */
        o[2] = sa[1];   /* MIC3 120°  */
        o[3] = sa[2];   /* MIC4 180°  */
        o[4] = sb[1];   /* MIC5 240°  */
        o[5] = sa[3];   /* MIC6 300°  */
        o[6] = sb[2];   /* MIC7 圆心  */
        /* sb[3]: B 片未接 slot, 丢弃 */
    }
}

static void capture_task(void *arg)
{
    (void)arg;
    loc_result_t res;
    memset(&res, 0, sizeof(res));

    int frame_cnt = 0;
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

        /* 全 0xFFFF = ES7210 掉线特征, 限速告警 + I2C ping */
        if (frame_all_dead(s_raw_a, BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES)) {
            if (++dead_a == DEAD_WARN_EVERY_FRAMES) {
                int v = 0;
                esp_codec_dev_read_reg(s_audio.codec[0], 0x00, &v);
                ESP_LOGW(TAG, "A 片连续 %d 帧全 0xFFFF -> I2C ping reg0x00=0x%02X",
                         DEAD_WARN_EVERY_FRAMES, v & 0xFF);
                dead_a = 0;
            }
        } else {
            dead_a = 0;
        }
        if (frame_all_dead(s_raw_b, BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES)) {
            if (++dead_b == DEAD_WARN_EVERY_FRAMES) {
                int v = 0;
                esp_codec_dev_read_reg(s_audio.codec[1], 0x00, &v);
                ESP_LOGW(TAG, "B 片连续 %d 帧全 0xFFFF -> I2C ping reg0x00=0x%02X",
                         DEAD_WARN_EVERY_FRAMES, v & 0xFF);
                dead_b = 0;
            }
        } else {
            dead_b = 0;
        }

        remap_frame();
        localizer_process_frame(s_pcm, &res);
        frame_cnt++;

        /* ---- 慢速串口输出 ---- */
        if (res.window_ready && (frame_cnt % DOA_PRINT_EVERY_FRAMES) == 0) {
            ESP_LOGI(TAG,
                     "DOA %6.1f° conf %.2f SNR %5.1fdB lag[%3d %3d %3d] %s",
                     res.az_deg, res.confidence, res.snr_db,
                     res.tdoa[0], res.tdoa[1], res.tdoa[2],
                     res.vad_active ? "VOICE" : "  -  ");
        }
        if ((frame_cnt % LVL_PRINT_EVERY_FRAMES) == 0) {
            ESP_LOGI(TAG,
                     "电平dBFS 1:%6.1f 2:%6.1f 3:%6.1f 4:%6.1f 5:%6.1f 6:%6.1f C:%6.1f",
                     res.levels_db[0], res.levels_db[1], res.levels_db[2],
                     res.levels_db[3], res.levels_db[4], res.levels_db[5],
                     res.levels_db[6]);
        }
    }
}

static void app_task(void *arg)
{
    (void)arg;
    ESP_LOGI(TAG, "ESP32-P4 双 ES7210 6+1 圆阵: %d 路有效 x %dHz x %dbit, 共享同时钟采集+板端定位",
             BSP_LOGICAL_CH, BSP_SAMPLE_RATE, BSP_BITS);

    es7210_dual_init(&s_audio);
    localizer_init();

    xTaskCreatePinnedToCore(capture_task, "mic_cap", 8192, NULL, 10, NULL, 1);
    ESP_LOGI(TAG, "采集定位任务已启动 (核1)");

    vTaskDelete(NULL);
}

void app_main(void)
{
    /* 双 codec 初始化栈开销较大, 用独立任务跑 */
    xTaskCreate(app_task, "app_init", 8192, NULL, 5, NULL);
}
