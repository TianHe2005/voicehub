/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file app_main.c
 * @brief ESP32-S3 双 ES7210 6+1 圆阵: 同步采集 + 原生 USB 免驱虚拟串口实时上传
 *
 * 本工程由 s3_7mic_wifi (WiFi/TCP 版) 移植而来, 采集/通道映射完全一致,
 * 仅把传输层从 WiFi/TCP 换成 ESP32-S3 原生 USB Serial/JTAG 虚拟串口:
 *   插 USB 线 (GPIO19/20) 到电脑 -> Windows 10/11 免驱出现 "USB 串行设备(COMx)"
 *   -> 上位机按下面帧协议直接读 COM 口即可, 不需要 WiFi、不需要装 CH340 驱动。
 *
 * 数据链路:
 *   共享 MCLK/BCK/WS
 *     ├─ ES7210-A (TDM 4slot) ─DIN0─► I2S0(主机) ─┐
 *     └─ ES7210-B (TDM 4slot) ─DIN1─► I2S1(从机) ─┤
 *                                                 ▼
 *     重映射为 8 声道交错帧 -> 帧池队列 -> USB Serial/JTAG -> 上位机
 *
 * 8 声道顺序 (与 7 麦 WiFi 版 / localizer7.py 一致, 固定):
 *   ch0=0°(A s0) ch1=60°(A s2) ch2=120°(A s1) ch3=180°(A s3)
 *   ch4=240°(B s0) ch5=300°(B s2) ch6=圆心(B s1) ch7=全0填充
 *
 * 上行帧协议 (与 WiFi/TCP 版完全一致, 小端, 22 字节帧头 + PCM):
 *   offset 0  uint32 magic       = 0x31445541 ("AUD1")
 *   offset 4  uint32 seq         帧序号, 每帧+1
 *   offset 8  uint32 ts_ms       开机以来毫秒时间戳 (采集时刻)
 *   offset 12 uint16 sample_rate = 48000
 *   offset 14 uint8  channels    = 8
 *   offset 15 uint8  bits        = 16   (USB FS 带宽限制, 固定 16bit)
 *   offset 16 uint16 payload_len = 16384
 *   offset 18 uint16 flags       bit0=帧数据有效
 *   offset 20 uint16 hdr_len     = 22
 *   payload: 每声道 1024 样本 x 8 声道 x int16 交错 = 16384 字节
 *
 * 上位机接入 (参考 server/usb_serial_client.py):
 *   打开 COMx (原生 USB CDC 忽略波特率), 解析帧头; 必须按
 *   channels=8 / frame_samples=1024 / bits=16 解析, 否则会因长度校验失败而丢帧。
 *
 * 注意:
 *   1. USB Serial/JTAG 与 USB OTG 共用 GPIO19/20, 同一时刻只能用其一。
 *   2. 日志固定走 UART0 (sdkconfig.defaults 已关闭 USB 二级控制台),
 *      否则日志文本混入 PCM 流会导致丢帧/花屏。
 *   3. 8ch x 48kHz x 16bit = 768KB/s, 是 USB FS (12Mbps) 虚拟串口可稳定承载的量;
 *      不要改成 24bit (1.5MB/s 会超带宽)。
 */
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <assert.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "driver/usb_serial_jtag.h"

#include "board_config.h"
#include "es7210_dual.h"

static const char *TAG = "s3_7mic_usb";

/* ===================== USB / 流配置 ===================== */
#define USJ_TX_BUF_SIZE      (32768)   /* > 单帧 16406B, 保证整帧一次写入不被拆 */
#define USJ_RX_BUF_SIZE      (1024)
#define TX_TIMEOUT_MS        (100)     /* 单次 USB 写入超时 */
#define TX_RETRY             (3)

#define STREAM_CHANNELS      (8)       /* 7 有效麦 + 1 路全0填充 */
#define POOL_FRAMES          (6)       /* 帧池深度, 约 128ms 抖动缓冲 */
#define STATS_PERIOD_US      (5000000LL)

/* ===================== 帧格式 ===================== */
#define STREAM_MAGIC         (0x31445541UL)  /* "AUD1" */
#define STREAM_FLAGS_VALID   (0x0001)
#define HDR_LEN              (22)
#define PAYLOAD_BYTES        (BSP_FRAME_SAMPLES * STREAM_CHANNELS * (BSP_BITS / 8))
#define FRAME_BYTES          (HDR_LEN + PAYLOAD_BYTES)   /* 22 + 16384 = 16406 */

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint32_t seq;
    uint32_t ts_ms;
    uint16_t sample_rate;
    uint8_t  channels;
    uint8_t  bits;
    uint16_t payload_len;
    uint16_t flags;
    uint16_t hdr_len;
} stream_hdr_t;

_Static_assert(sizeof(stream_hdr_t) == HDR_LEN, "stream_hdr_t 必须是 22 字节");

/* ===================== 全局状态 ===================== */
/* 帧池: 采集任务从 free_q 取帧填数据, USB 任务发送后归还 */
static uint8_t s_pool[POOL_FRAMES][FRAME_BYTES];          /* ~96KB */
static QueueHandle_t s_free_q;
static QueueHandle_t s_full_q;

/* 两片原始 TDM slot 数据 (16bit) */
static int16_t s_raw_a[BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES];
static int16_t s_raw_b[BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES];

static es7210_dual_t s_audio;

static uint32_t s_sent_frames;
static uint32_t s_drop_frames;      /* 帧池满: USB 发送跟不上 */
static uint32_t s_fail_frames;      /* USB 写入失败/超时 */
static uint64_t s_sent_bytes;

/* ===================== 采集任务 ===================== */
/* slot -> 8 声道交错帧: 通道顺序与上位机约定固定
 * 实际接线 (与 7 麦 WiFi 版一致): A片(右,0x82) MIC1~4 = 0°/60°/120°/180°
 *                               B片(左,0x80) MIC1=240° MIC2=300° MIC3=圆心
 * ES7210 TDM slot 交叉 (旧工程实测结论): slot1=MIC3数据, slot2=MIC2数据
 * 故: ch0=0°(A s0)  ch1=60°(A s2)  ch2=120°(A s1) ch3=180°(A s3)
 *     ch4=240°(B s0) ch5=300°(B s2) ch6=圆心(B s1) ch7=0 (B s3 未接, 丢弃) */
static void remap_frame_8ch(int16_t *out)
{
    for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
        const int16_t *sa = &s_raw_a[n * BSP_CHIP_CHANNELS];
        const int16_t *sb = &s_raw_b[n * BSP_CHIP_CHANNELS];
        int16_t *o = &out[n * STREAM_CHANNELS];
        o[0] = sa[0];
        o[1] = sa[2];
        o[2] = sa[1];
        o[3] = sa[3];
        o[4] = sb[0];
        o[5] = sb[2];
        o[6] = sb[1];
        o[7] = 0;
    }
}

static void capture_task(void *arg)
{
    (void)arg;
    bool first = true;

    for (;;) {
        bool read_ok = es7210_dual_read(&s_audio, s_raw_a, s_raw_b, BSP_FRAME_SAMPLES);

        if (first) {
            first = false;
            ESP_LOGI(TAG, "首帧 A[0..3]=%5d %5d %5d %5d  B[0..3]=%5d %5d %5d %5d",
                     s_raw_a[0], s_raw_a[1], s_raw_a[2], s_raw_a[3],
                     s_raw_b[0], s_raw_b[1], s_raw_b[2], s_raw_b[3]);
        }

        uint8_t *frame = NULL;
        if (xQueueReceive(s_free_q, &frame, 0) != pdTRUE) {
            s_drop_frames++;  /* 帧池满: USB 发送慢, 丢整帧保实时 */
            continue;
        }

        remap_frame_8ch((int16_t *)(frame + HDR_LEN));

        stream_hdr_t *h = (stream_hdr_t *)frame;
        h->magic       = STREAM_MAGIC;
        h->seq         = 0;  /* 由 USB 任务在发送前覆写, 避免跨任务竞态 */
        h->ts_ms       = (uint32_t)(esp_timer_get_time() / 1000);
        h->sample_rate = BSP_SAMPLE_RATE;
        h->channels    = STREAM_CHANNELS;
        h->bits        = BSP_BITS;
        h->payload_len = PAYLOAD_BYTES;
        h->flags       = read_ok ? STREAM_FLAGS_VALID : 0;
        h->hdr_len     = HDR_LEN;

        xQueueSend(s_full_q, &frame, 0);
    }
}

/* ===================== USB 发送任务 ===================== */
/* tx ring buffer (32KB) > 单帧 (16406B), 整帧入队成功或失败, 不会写出半帧 */
static bool usb_write_frame(const uint8_t *data, size_t len)
{
    for (int attempt = 0; attempt < TX_RETRY; attempt++) {
        int n = usb_serial_jtag_write_bytes(data, len, pdMS_TO_TICKS(TX_TIMEOUT_MS));
        if (n == (int)len) {
            return true;
        }
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    return false;
}

static void usb_tx_task(void *arg)
{
    (void)arg;
    uint8_t *frame = NULL;
    uint32_t seq = 0;
    int64_t next_stat = esp_timer_get_time() + STATS_PERIOD_US;
    bool last_fail = false;

    for (;;) {
        if (xQueueReceive(s_full_q, &frame, pdMS_TO_TICKS(200)) != pdTRUE) {
            continue;
        }

        ((stream_hdr_t *)frame)->seq = seq++;

        if (usb_write_frame(frame, FRAME_BYTES)) {
            s_sent_frames++;
            s_sent_bytes += FRAME_BYTES;
            /* 从"发送失败"恢复(例如上位机刚打开串口): 丢弃积压旧帧, 保证实时性 */
            if (last_fail) {
                uint8_t *stale = NULL;
                while (xQueueReceive(s_full_q, &stale, 0) == pdTRUE) {
                    xQueueSend(s_free_q, &stale, 0);
                }
                ESP_LOGI(TAG, "USB 已恢复发送, 已清空积压旧帧");
            }
            last_fail = false;
        } else {
            s_fail_frames++;
            last_fail = true;
        }
        xQueueSend(s_free_q, &frame, 0);

        int64_t now = esp_timer_get_time();
        if (now >= next_stat) {
            next_stat = now + STATS_PERIOD_US;
            ESP_LOGI(TAG, "已发 %lu 帧 / %lu KB, 采集丢帧 %lu, USB 发送失败 %lu",
                     (unsigned long)s_sent_frames,
                     (unsigned long)(s_sent_bytes / 1024),
                     (unsigned long)s_drop_frames,
                     (unsigned long)s_fail_frames);
        }
    }
}

/* ===================== 入口 ===================== */
static void app_task(void *arg)
{
    (void)arg;
    ESP_LOGI(TAG, "ESP32-S3 双 ES7210 7麦 -> USB 虚拟串口推流 "
                  "(%dch x %dHz x %dbit, %d 字节/帧)",
             STREAM_CHANNELS, BSP_SAMPLE_RATE, BSP_BITS, FRAME_BYTES);

    /* 1) USB 虚拟串口 (先装好, 采集一开始就能发) */
    usb_serial_jtag_driver_config_t usj_cfg = {
        .tx_buffer_size = USJ_TX_BUF_SIZE,
        .rx_buffer_size = USJ_RX_BUF_SIZE,
    };
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usj_cfg));

    /* 2) 双 ES7210 + 双 I2S 同步采集 */
    es7210_dual_init(&s_audio);

    /* 3) 帧池 + 队列 */
    s_free_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    s_full_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    assert(s_free_q && s_full_q);
    for (int i = 0; i < POOL_FRAMES; i++) {
        uint8_t *f = s_pool[i];
        xQueueSend(s_free_q, &f, 0);
    }

    xTaskCreatePinnedToCore(capture_task, "mic_cap", 8192, NULL, 10, NULL, 1);
    xTaskCreatePinnedToCore(usb_tx_task, "usb_tx", 4096, NULL, 9, NULL, 0);
    ESP_LOGI(TAG, "采集任务(核1)与 USB 发送任务(核0)已启动, 插 USB 线打开 COM 口即可收流");

    vTaskDelete(NULL);
}

void app_main(void)
{
    /* 双 codec 初始化栈开销较大, 用独立任务跑 */
    xTaskCreate(app_task, "app_init", 8192, NULL, 5, NULL);
}
