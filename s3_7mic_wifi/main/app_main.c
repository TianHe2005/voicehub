/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file app_main.c
 * @brief ESP32-S3 双 ES7210 6+1 圆阵: 同步采集 + WiFi STA + TCP 实时推流给上位机
 *
 * 数据链路:
 *   共享 MCLK/BCK/WS
 *     ├─ ES7210-A (TDM 4slot) ─DIN0─► I2S0(主机) ─┐
 *     └─ ES7210-B (TDM 4slot) ─DIN1─► I2S1(从机) ─┤
 *                                                 ▼
 *      重映射为 8 声道交错帧 -> 帧池队列 -> TCP 服务器(8888) -> 上位机
 *
 * 8 声道顺序 (与上位机约定, 固定):
 *   ch0=0°(A s0) ch1=60°(A s2) ch2=120°(A s1) ch3=180°(A s3)
 *   ch4=240°(B s0) ch5=300°(B s2) ch6=圆心(B s1) ch7=全0填充
 *
 * TCP 协议 (22 字节帧头 + PCM, 小端, "<IIIHBBHHH"):
 *   offset 0  uint32 magic       = 0x31445541 ("AUD1")
 *   offset 4  uint32 seq         帧序号, 每帧+1 (新连接复位为0)
 *   offset 8  uint32 ts_ms       开机以来毫秒时间戳 (采集时刻)
 *   offset 12 uint16 sample_rate = 48000
 *   offset 14 uint8  channels    = 8
 *   offset 15 uint8  bits        = 16
 *   offset 16 uint16 payload_len = 16384
 *   offset 18 uint16 flags       bit0=帧数据有效
 *   offset 20 uint16 hdr_len     = 22
 *   payload: 每声道 1024 样本 x 8 声道 x int16 交错 = 16384 字节
 *
 * 连接方式: 固件为 TCP 服务器, 上位机主动连接 (IP 见串口 "Got IP" 日志)。
 * 同一时刻只服务一个上位机; 断开后回到监听状态。WiFi 断开自动重连。
 */
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <assert.h>
#include <errno.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/event_groups.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_event.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "nvs_flash.h"
#include "lwip/sockets.h"

#include "board_config.h"
#include "es7210_dual.h"

static const char *TAG = "s3_7mic_wifi";

/* ===================== WiFi / TCP 配置(按需修改) ===================== */
#define WIFI_SSID     "JHRZ"         /* TODO: 改成你的 WiFi 名称 */
#define WIFI_PASS     "ghz20050101"  /* TODO: 改成你的 WiFi 密码 */
#define TCP_PORT      (8888)         /* 固件为 TCP 服务器, 上位机连此端口 */
#define SND_TIMEOUT_S (10)           /* TCP 发送超时(秒), 超时视为上位机断开 */

/* ===================== 流配置 ===================== */
#define STREAM_CHANNELS (8)      /* 7 有效麦 + 1 路全0填充 */
#define POOL_FRAMES     (5)      /* 帧池深度, 兜底网络抖动 ~107ms */

/* ===================== 帧格式 ===================== */
#define STREAM_MAGIC        0x31445541UL  /* "AUD1" */
#define STREAM_FLAGS_VALID  0x0001
#define HDR_LEN             (22)
/* 24bit 样本在 ESP32-S3 I2S TDM 中按 32bit 对齐返回 (低 24 位有效), TCP payload 统一按 32bit 对齐 */
#define PAYLOAD_SAMPLE_BYTES (4)   /* int32_t 对齐 */
#define PAYLOAD_BYTES       (BSP_FRAME_SAMPLES * STREAM_CHANNELS * PAYLOAD_SAMPLE_BYTES)
#define FRAME_BYTES         (HDR_LEN + PAYLOAD_BYTES)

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

/* ===================== 全局状态 ===================== */
/* 帧池: 采集任务从 free_q 取帧填数据, TCP 任务发送后归还 (堆上静态分配) */
static uint8_t s_pool[POOL_FRAMES][FRAME_BYTES];   /* ~80KB */
static QueueHandle_t s_free_q;
static QueueHandle_t s_full_q;

/* 24bit ADC 在 ESP32-S3 I2S TDM 中按 32bit 对齐返回 (低 24 位有效), 所以用 int32_t 缓冲 */
static int32_t s_raw_a[BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES];
static int32_t s_raw_b[BSP_CHIP_CHANNELS * BSP_FRAME_SAMPLES];

static es7210_dual_t s_audio;

static volatile bool s_client_on;   /* 上位机已连接, 采集任务据此组帧 */
static uint32_t s_seq;              /* TCP 任务发送前覆写, 会话内单调递增 */
static uint32_t s_sent_frames;
static uint32_t s_drop_frames;
static uint64_t s_sent_bytes;

/* ===================== WiFi ===================== */
#define WIFI_CONNECTED_BIT BIT0
static EventGroupHandle_t s_wifi_ev;

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        ESP_LOGW(TAG, "WiFi 断开, 重连中...");
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "Got IP: " IPSTR "  <- 上位机请连接此地址, 端口 %d",
                 IP2STR(&ev->ip_info.ip), TCP_PORT);
        xEventGroupSetBits(s_wifi_ev, WIFI_CONNECTED_BIT);
    }
}

static void wifi_sta_init(void)
{
    s_wifi_ev = xEventGroupCreate();
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, NULL, NULL));

    wifi_config_t wifi_cfg = {
        .sta = {
            .ssid = WIFI_SSID,
            .password = WIFI_PASS,
        },
    };
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_cfg));
    ESP_ERROR_CHECK(esp_wifi_start());
    /* 关闭省电模式: 保证持续推流吞吐与低抖动 */
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));

    ESP_LOGI(TAG, "Connecting to WiFi SSID:%s ...", WIFI_SSID);
    while (!(xEventGroupWaitBits(s_wifi_ev, WIFI_CONNECTED_BIT,
                                 pdFALSE, pdTRUE, pdMS_TO_TICKS(10000)) & WIFI_CONNECTED_BIT)) {
        ESP_LOGW(TAG, "WiFi 未连上, 继续等待... (请检查 SSID/密码/信号)");
    }
}

/* ===================== TCP 发送 ===================== */
static bool send_all(int sock, const void *data, size_t len)
{
    const uint8_t *p = (const uint8_t *)data;
    size_t off = 0;
    while (off < len) {
        int n = send(sock, p + off, len - off, 0);
        if (n <= 0) {
            return false;
        }
        off += (size_t)n;
    }
    return true;
}

static void tcp_server_task(void *arg)
{
    (void)arg;
    uint8_t *frame;
    for (;;) {
        int listen_sock = socket(AF_INET, SOCK_STREAM, IPPROTO_IP);
        if (listen_sock < 0) {
            ESP_LOGE(TAG, "socket create failed: errno %d", errno);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        int opt = 1;
        setsockopt(listen_sock, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

        struct sockaddr_in dest_addr = {
            .sin_addr.s_addr = htonl(INADDR_ANY),
            .sin_family = AF_INET,
            .sin_port = htons(TCP_PORT),
        };
        if (bind(listen_sock, (struct sockaddr *)&dest_addr, sizeof(dest_addr)) != 0 ||
            listen(listen_sock, 1) != 0) {
            ESP_LOGE(TAG, "bind/listen failed: errno %d", errno);
            close(listen_sock);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        ESP_LOGI(TAG, "TCP 监听 0.0.0.0:%d, 等待上位机连接 (板子 IP 见 \"Got IP\" 日志)", TCP_PORT);

        struct sockaddr_in src_addr;
        socklen_t socklen = sizeof(src_addr);
        int sock = accept(listen_sock, (struct sockaddr *)&src_addr, &socklen);
        close(listen_sock);
        if (sock < 0) {
            ESP_LOGE(TAG, "accept failed: errno %d", errno);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }

        struct timeval tv = { .tv_sec = SND_TIMEOUT_S, .tv_usec = 0 };
        setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

        /* 清空上一会话残留帧(归还帧池), 复位序号与统计 */
        while (xQueueReceive(s_full_q, &frame, 0) == pdTRUE) {
            xQueueSend(s_free_q, &frame, 0);
        }
        s_seq = 0;
        s_sent_frames = 0;
        s_drop_frames = 0;
        s_sent_bytes = 0;
        int64_t t_stat = esp_timer_get_time();

        s_client_on = true;
        ESP_LOGI(TAG, "上位机已连接: %s, 开始推流 (%dch x %dHz x 16bit, %d 字节/帧)",
                 inet_ntoa(src_addr.sin_addr), STREAM_CHANNELS, BSP_SAMPLE_RATE, FRAME_BYTES);

        bool run = true;
        while (run) {
            if (xQueueReceive(s_full_q, &frame, pdMS_TO_TICKS(500)) != pdTRUE) {
                continue;
            }
            ((stream_hdr_t *)frame)->seq = s_seq++;
            if (send_all(sock, frame, FRAME_BYTES)) {
                s_sent_frames++;
                s_sent_bytes += FRAME_BYTES;
            } else {
                ESP_LOGW(TAG, "发送失败/超时(%ds), 断开上位机", SND_TIMEOUT_S);
                run = false;
            }
            xQueueSend(s_free_q, &frame, 0);

            int64_t now = esp_timer_get_time();
            if (now - t_stat >= 5000000LL) {   /* 每 5 秒一行统计 */
                uint64_t bytes = s_sent_bytes;
                t_stat = now;
                ESP_LOGI(TAG, "流统计: 已发 %lu 帧, 采集丢帧 %lu, 码率 %lu KB/s",
                         (unsigned long)s_sent_frames,
                         (unsigned long)s_drop_frames,
                         (unsigned long)(bytes / 1024 / 5));
                s_sent_bytes = 0;
            }
        }

        s_client_on = false;
        close(sock);
        ESP_LOGI(TAG, "上位机已断开, 等待下一次连接...");
    }
}

/* ===================== 采集任务 ===================== */
/* slot -> 8 声道交错帧: 通道顺序与上位机约定固定
 * 实际接线 (用户确认): A片(右,0x82) MIC1~4 = 0°/60°/120°/180°
 *                     B片(左,0x80) MIC1=240° MIC2=300° MIC3=圆心(MICBIAS34)
 * ES7210 TDM slot 交叉 (旧工程实测结论): slot1=MIC3数据, slot2=MIC2数据
 * 故: ch0=0°(A s0)  ch1=60°(A s2)  ch2=120°(A s1) ch3=180°(A s3)
 *     ch4=240°(B s0) ch5=300°(B s2) ch6=圆心(B s1) ch7=0 (B s3 未接, 丢弃) */
static void remap_frame_8ch(int32_t *out)
{
    for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
        const int32_t *sa = &s_raw_a[n * BSP_CHIP_CHANNELS];
        const int32_t *sb = &s_raw_b[n * BSP_CHIP_CHANNELS];
        int32_t *o = &out[n * STREAM_CHANNELS];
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

        /* 无上位机连接: 只读 I2S 维持 DMA 不溢出, 不组帧 */
        if (!s_client_on) {
            continue;
        }

        uint8_t *frame = NULL;
        if (xQueueReceive(s_free_q, &frame, 0) != pdTRUE) {
            s_drop_frames++;  /* 帧池满: 网络发送慢, 丢整帧保实时, 只累计不阻塞 */
            continue;
        }

        remap_frame_8ch((int32_t *)(frame + HDR_LEN));

        stream_hdr_t *h = (stream_hdr_t *)frame;
        h->magic       = STREAM_MAGIC;
        h->seq         = 0;  /* 由 TCP 任务在发送前覆写, 避免跨任务竞态 */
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

/* ===================== 入口 ===================== */
static void app_task(void *arg)
{
    (void)arg;
    ESP_LOGI(TAG, "ESP32-S3 双 ES7210 7麦 -> WiFi TCP 推流 (%dch x %dHz x %dbit, 端口 %d)",
             STREAM_CHANNELS, BSP_SAMPLE_RATE, BSP_BITS, TCP_PORT);

    /* NVS (WiFi 需要) */
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    wifi_sta_init();

    es7210_dual_init(&s_audio);

    s_free_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    s_full_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    assert(s_free_q && s_full_q);
    for (int i = 0; i < POOL_FRAMES; i++) {
        uint8_t *f = s_pool[i];
        xQueueSend(s_free_q, &f, 0);
    }

    xTaskCreatePinnedToCore(capture_task, "mic_cap", 8192, NULL, 10, NULL, 1);
    xTaskCreatePinnedToCore(tcp_server_task, "tcp_send", 6144, NULL, 8, NULL, 0);
    ESP_LOGI(TAG, "采集任务(核1)与 TCP 任务(核0)已启动");

    vTaskDelete(NULL);
}

void app_main(void)
{
    /* WiFi + 双 codec 初始化栈开销较大, 用独立任务跑 */
    xTaskCreate(app_task, "app_init", 8192, NULL, 5, NULL);
}
