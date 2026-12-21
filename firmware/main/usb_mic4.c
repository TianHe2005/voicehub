/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file usb_mic4.c
 * @brief ES7210 4 麦同步采集 -> USB 免驱虚拟串口 -> 上位机 (独立模块)
 *
 * 数据链路:
 *   ES7210(TDM 4slot, 48kHz/16bit) -> I2S DMA -> 去交错(slot 映射修正)
 *   -> 22 字节帧头 + PCM -> 帧池队列 -> USB Serial/JTAG 虚拟串口 -> 上位机
 *
 * USB 侧用的是 ESP32-S3 芯片自带的 USB Serial/JTAG 外设, Windows 10/11 自带
 * usbser.sys 驱动, 插线即出现 "USB 串行设备(COMx)", 不需要额外驱动。
 *
 * 频宽核算: 4ch x 48kHz x 16bit = 384 KB/s, 全速 USB (12Mbps) 足够。
 * 发送缓冲 16KB > 单帧 8214 字节, 保证 xRingbufferSend 不会把一帧拆开写。
 */
#include <string.h>
#include <stdint.h>
#include <stdbool.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"

#include "esp_log.h"
#include "esp_timer.h"
#include "esp_check.h"
#include "driver/i2s_tdm.h"
#include "driver/i2c_master.h"
#include "driver/usb_serial_jtag.h"
#include "esp_codec_dev_defaults.h"
#include "esp_codec_dev.h"

#include "usb_mic4.h"

#if defined(CONFIG_ESP_CONSOLE_SECONDARY_USB_SERIAL_JTAG) && CONFIG_ESP_CONSOLE_SECONDARY_USB_SERIAL_JTAG
#warning "USB Serial/JTAG 同时被配置为二级控制台: 日志文本会混入 PCM 流导致丢帧, 正式使用请设置 CONFIG_ESP_CONSOLE_SECONDARY_NONE=y"
#endif

static const char *TAG = "usb_mic4";

/* ===================== 协议常量 ===================== */
#define STREAM_MAGIC         (0x31445541UL)   /* "AUD1" */
#define STREAM_FLAGS_VALID   (0x0001)
#define CTRL_LEN             (12)
#define HDR_LEN              (22)
#define PAYLOAD_BYTES        (USB_MIC4_FRAME_SAMPLES * USB_MIC4_CHANNELS * 2)
#define FRAME_BYTES          (HDR_LEN + PAYLOAD_BYTES)   /* 8214 */

#define POOL_FRAMES          (6)     /* 帧池深度, 约 128ms 抖动缓冲 */
#define USJ_TX_BUF_SIZE      (16384)
#define USJ_RX_BUF_SIZE      (1024)
#define TX_TIMEOUT_MS        (100)
#define STATS_PERIOD_US      (5000000LL)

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

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint8_t  cmd;
    uint8_t  flags;
    uint16_t reserved;
    float    angle_deg;
} ctrl_frame_t;

_Static_assert(sizeof(stream_hdr_t) == HDR_LEN, "stream_hdr_t 必须是 22 字节");
_Static_assert(sizeof(ctrl_frame_t) == CTRL_LEN, "ctrl_frame_t 必须是 12 字节");

/* ===================== 模块状态 ===================== */
static bool                  s_running;
static usb_mic4_config_t     s_cfg;
static i2s_chan_handle_t     s_i2s;
static i2c_master_bus_handle_t s_i2c_bus;
static esp_codec_dev_handle_t s_codec;

static QueueHandle_t         s_free_q;
static QueueHandle_t         s_full_q;
static TaskHandle_t          s_cap_task_h;
static TaskHandle_t          s_tx_task_h;

static uint8_t  s_pool[POOL_FRAMES][FRAME_BYTES];
static int16_t  s_rxbuf[USB_MIC4_CHANNELS * USB_MIC4_FRAME_SAMPLES];

static volatile uint32_t s_frames_sent;
static volatile uint32_t s_frames_dropped;
static volatile uint32_t s_bytes_sent;
static volatile uint32_t s_ctrl_frames;
static volatile int64_t  s_last_tx_us;

/* 下行控制帧组包缓冲 (字节流里按 magic 对齐) */
static uint8_t s_ctrl_rx[256];
static size_t  s_ctrl_rx_len;

/* ===================== ES7210 / I2S ===================== */
static esp_err_t es7210_write_reg_direct(i2c_master_bus_handle_t bus, uint8_t reg, uint8_t val)
{
    i2c_master_dev_handle_t dev_h = NULL;
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = (s_cfg.es7210_i2c_addr >> 1) & 0x7F,
        .scl_speed_hz = 100000,
    };
    esp_err_t err = i2c_master_bus_add_device(bus, &dev_cfg, &dev_h);
    if (err != ESP_OK) {
        return err;
    }
    uint8_t write_buf[2] = {reg, val};
    err = i2c_master_transmit(dev_h, write_buf, sizeof(write_buf), -1);
    i2c_master_bus_rm_device(dev_h);
    return err;
}

static esp_err_t i2c_bus_init(void)
{
    i2c_master_bus_config_t i2c_cfg = {
        .i2c_port = 0,
        .sda_io_num = s_cfg.i2c_sda_io,
        .scl_io_num = s_cfg.i2c_scl_io,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,   /* 建议外部 4.7k 上拉 */
    };
    return i2c_new_master_bus(&i2c_cfg, &s_i2c_bus);
}

static esp_err_t i2s_tdm_init(void)
{
    ESP_LOGI(TAG, "创建 I2S TDM 接收通道 (4 slot x 16bit @ %dHz)", USB_MIC4_SAMPLE_RATE);

    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_AUTO, I2S_ROLE_MASTER);
    chan_cfg.dma_desc_num = 8;
    chan_cfg.dma_frame_num = 504;
    ESP_RETURN_ON_ERROR(i2s_new_channel(&chan_cfg, NULL, &s_i2s), TAG, "i2s_new_channel");

    i2s_tdm_slot_config_t slot_cfg = I2S_TDM_PHILIPS_SLOT_DEFAULT_CONFIG(
        I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO,
        I2S_TDM_SLOT0 | I2S_TDM_SLOT1 | I2S_TDM_SLOT2 | I2S_TDM_SLOT3);
    slot_cfg.total_slot = 4;

    i2s_tdm_config_t tdm_cfg = {
        .slot_cfg = slot_cfg,
        .clk_cfg = {
            .clk_src = I2S_CLK_SRC_DEFAULT,
            .sample_rate_hz = USB_MIC4_SAMPLE_RATE,
            .mclk_multiple = I2S_MCLK_MULTIPLE_256,
        },
        .gpio_cfg = {
            .mclk = s_cfg.i2s_mclk_io,
            .bclk = s_cfg.i2s_bck_io,
            .ws   = s_cfg.i2s_ws_io,
            .dout = -1,                 /* ES7210 只有 ADC */
            .din  = s_cfg.i2s_din_io,
        },
    };
    esp_err_t err = i2s_channel_init_tdm_mode(s_i2s, &tdm_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_channel_init_tdm_mode: %s", esp_err_to_name(err));
        i2s_del_channel(s_i2s);
        s_i2s = NULL;
    }
    return err;
}

static esp_err_t es7210_codec_init(void)
{
    /* 驱动初始化前先强制写关键寄存器 (沿用已验证的配置) */
    ESP_RETURN_ON_ERROR(es7210_write_reg_direct(s_i2c_bus, 0x12, 0x02), TAG, "ES7210 reg0x12"); /* TDM-X1 */
    ESP_RETURN_ON_ERROR(es7210_write_reg_direct(s_i2c_bus, 0x13, 0x03), TAG, "ES7210 reg0x13"); /* CH_NUM=4 */
    ESP_RETURN_ON_ERROR(es7210_write_reg_direct(s_i2c_bus, 0x14, 0x0F), TAG, "ES7210 reg0x14"); /* slot0~3 使能 */
    ESP_RETURN_ON_ERROR(es7210_write_reg_direct(s_i2c_bus, 0x15, 0x00), TAG, "ES7210 reg0x15");

    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = 0,
        .addr = s_cfg.es7210_i2c_addr,
        .bus_handle = s_i2c_bus,
    };
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);
    ESP_RETURN_ON_FALSE(ctrl_if != NULL, ESP_ERR_NO_MEM, TAG, "audio_codec_new_i2c_ctrl");

    audio_codec_i2s_cfg_t data_cfg = {
        .port = 0,
        .rx_handle = s_i2s,
        .tx_handle = NULL,
    };
    const audio_codec_data_if_t *data_if = audio_codec_new_i2s_data(&data_cfg);
    ESP_RETURN_ON_FALSE(data_if != NULL, ESP_ERR_NO_MEM, TAG, "audio_codec_new_i2s_data");

    es7210_codec_cfg_t es7210_cfg = {
        .ctrl_if = ctrl_if,
        .master_mode = false,
        .mic_selected = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 | ES7210_SEL_MIC3 | ES7210_SEL_MIC4,
        .mclk_src = ES7210_MCLK_FROM_PAD,
        .mclk_div = I2S_MCLK_MULTIPLE_256,
    };
    const audio_codec_if_t *codec_if = NULL;
    for (int i = 0; i < 5 && codec_if == NULL; i++) {
        codec_if = es7210_codec_new(&es7210_cfg);
        if (codec_if == NULL) {
            ESP_LOGW(TAG, "es7210_codec_new 失败 (%d/5), 地址 0x%02X 无应答, 稍后重试",
                     i + 1, s_cfg.es7210_i2c_addr);
            vTaskDelay(pdMS_TO_TICKS(300));
        }
    }
    ESP_RETURN_ON_FALSE(codec_if != NULL, ESP_ERR_NOT_FOUND, TAG,
                        "ES7210 无应答: 检查 3.3V 供电 / SDA(GPIO%d) / SCL(GPIO%d)",
                        s_cfg.i2c_sda_io, s_cfg.i2c_scl_io);

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN,
        .codec_if = codec_if,
        .data_if = data_if,
    };
    s_codec = esp_codec_dev_new(&dev_cfg);
    ESP_RETURN_ON_FALSE(s_codec != NULL, ESP_ERR_NO_MEM, TAG, "esp_codec_dev_new");

    /* 必须按 4 通道打开, 保持 TDM 4 slot 全收 */
    esp_codec_dev_sample_info_t sample_cfg = {
        .bits_per_sample = I2S_DATA_BIT_WIDTH_16BIT,
        .channel = USB_MIC4_CHANNELS,
        .channel_mask = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 | ES7210_SEL_MIC3 | ES7210_SEL_MIC4,
        .sample_rate = USB_MIC4_SAMPLE_RATE,
    };
    ESP_RETURN_ON_FALSE(esp_codec_dev_open(s_codec, &sample_cfg) == ESP_CODEC_DEV_OK,
                        ESP_FAIL, TAG, "esp_codec_dev_open");
    ESP_RETURN_ON_FALSE(esp_codec_dev_set_in_gain(s_codec, s_cfg.mic_gain_db) == ESP_CODEC_DEV_OK,
                        ESP_FAIL, TAG, "esp_codec_dev_set_in_gain");
    ESP_LOGI(TAG, "ES7210 就绪: 4ch @ %dHz, 增益 %d dB", USB_MIC4_SAMPLE_RATE, s_cfg.mic_gain_db);
    return ESP_OK;
}

/* ===================== 下行控制帧 ===================== */
static void handle_ctrl(const ctrl_frame_t *f)
{
    s_ctrl_frames++;

    float angle = f->angle_deg;
    while (angle < 0.0f)    angle += 360.0f;
    while (angle >= 360.0f) angle -= 360.0f;

    switch (f->cmd) {
    case USB_MIC4_CMD_SET_ANGLE:
        ESP_LOGI(TAG, "CTRL SET_ANGLE %.1f deg", angle);
        break;
    case USB_MIC4_CMD_STOP:
        ESP_LOGI(TAG, "CTRL STOP");
        break;
    case USB_MIC4_CMD_HOME:
        ESP_LOGI(TAG, "CTRL HOME -> 0 deg");
        angle = 0.0f;
        break;
    default:
        ESP_LOGW(TAG, "CTRL 未知命令 0x%02X", f->cmd);
        return;
    }

    if (s_cfg.on_ctrl) {
        s_cfg.on_ctrl(f->cmd, angle, s_cfg.user_ctx);
    }
}

/* 把新收到的字节喂给解析器, 扫描 CTRL magic 并对齐 */
static void ctrl_feed(const uint8_t *data, size_t len)
{
    if (len == 0) {
        return;
    }
    if (s_ctrl_rx_len + len > sizeof(s_ctrl_rx)) {
        s_ctrl_rx_len = 0;   /* 异常堆积直接丢弃, 靠 magic 重新对齐 */
    }
    memcpy(s_ctrl_rx + s_ctrl_rx_len, data, len);
    s_ctrl_rx_len += len;

    size_t i = 0;
    while (i + CTRL_LEN <= s_ctrl_rx_len) {
        uint32_t magic;
        memcpy(&magic, s_ctrl_rx + i, sizeof(magic));
        if (magic == USB_MIC4_CTRL_MAGIC) {
            ctrl_frame_t f;
            memcpy(&f, s_ctrl_rx + i, CTRL_LEN);
            handle_ctrl(&f);
            i += CTRL_LEN;
        } else {
            i++;
        }
    }
    if (i > 0) {
        memmove(s_ctrl_rx, s_ctrl_rx + i, s_ctrl_rx_len - i);
        s_ctrl_rx_len -= i;
    }
}

/* 非阻塞读取下行数据 (wait_ticks=0 时不等) */
static void usb_poll_ctrl(TickType_t wait_ticks)
{
    uint8_t buf[64];
    int n = usb_serial_jtag_read_bytes(buf, sizeof(buf), wait_ticks);
    if (n > 0) {
        ctrl_feed(buf, (size_t)n);
    }
}

/* ===================== USB 发送 ===================== */
/* Tx ring buffer (16KB) > 单帧 (8214B), xRingbufferSend 是整包语义,
 * 所以这里要么整帧入队成功, 要么失败, 不会出现半帧。 */
static bool usb_write_frame(const uint8_t *data, size_t len)
{
    for (int attempt = 0; attempt < 3; attempt++) {
        int n = usb_serial_jtag_write_bytes(data, len, pdMS_TO_TICKS(TX_TIMEOUT_MS));
        if (n == (int)len) {
            return true;
        }
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    return false;
}

/* ===================== 任务 ===================== */
static void capture_task(void *arg)
{
    (void)arg;
    uint32_t frame_cnt = 0;

    while (s_running) {
        size_t bytes_read = 0;
        esp_err_t err = i2s_channel_read(s_i2s, s_rxbuf, sizeof(s_rxbuf),
                                         &bytes_read, pdMS_TO_TICKS(1000));
        bool read_ok = (err == ESP_OK && bytes_read == sizeof(s_rxbuf));
        if (!read_ok) {
            if (s_running) {
                ESP_LOGW(TAG, "I2S 读取异常: %s (%d/%d 字节), 本帧填 0",
                         esp_err_to_name(err), (int)bytes_read, (int)sizeof(s_rxbuf));
            }
            memset(s_rxbuf, 0, sizeof(s_rxbuf));
        }

        frame_cnt++;
        if (frame_cnt == 1) {
            ESP_LOGI(TAG, "RAW buf[0..7]=0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X",
                     (uint16_t)s_rxbuf[0], (uint16_t)s_rxbuf[1], (uint16_t)s_rxbuf[2],
                     (uint16_t)s_rxbuf[3], (uint16_t)s_rxbuf[4], (uint16_t)s_rxbuf[5],
                     (uint16_t)s_rxbuf[6], (uint16_t)s_rxbuf[7]);
        }

        uint8_t *frame = NULL;
        if (xQueueReceive(s_free_q, &frame, 0) != pdTRUE) {
            s_frames_dropped++;   /* 帧池满: 发送跟不上, 丢整帧保实时 */
            continue;
        }

        /* 逐样本去交错 + 硬件映射修正: MIC1..4 = slot0, slot2, slot1, slot3 */
        int16_t *out = (int16_t *)(frame + HDR_LEN);
        int valid = 0;
        for (int n = 0; n < USB_MIC4_FRAME_SAMPLES; n++) {
            const int16_t *in = &s_rxbuf[n * USB_MIC4_CHANNELS];
            int16_t v0 = in[0], v1 = in[1], v2 = in[2], v3 = in[3];
            valid += (v0 != (int16_t)0xFFFF) + (v1 != (int16_t)0xFFFF)
                   + (v2 != (int16_t)0xFFFF) + (v3 != (int16_t)0xFFFF);
            out[n * USB_MIC4_CHANNELS + 0] = v0;
            out[n * USB_MIC4_CHANNELS + 1] = v2;
            out[n * USB_MIC4_CHANNELS + 2] = v1;
            out[n * USB_MIC4_CHANNELS + 3] = v3;
        }

        stream_hdr_t *h = (stream_hdr_t *)frame;
        h->magic       = STREAM_MAGIC;
        h->seq         = 0;    /* 由发送任务在真正发出前覆写 */
        h->ts_ms       = (uint32_t)(esp_timer_get_time() / 1000);
        h->sample_rate = USB_MIC4_SAMPLE_RATE;
        h->channels    = USB_MIC4_CHANNELS;
        h->bits        = USB_MIC4_BITS;
        h->payload_len = PAYLOAD_BYTES;
        h->flags       = (read_ok && valid >= (int)(USB_MIC4_CHANNELS * USB_MIC4_FRAME_SAMPLES / 2))
                         ? STREAM_FLAGS_VALID : 0;
        h->hdr_len     = HDR_LEN;

        xQueueSend(s_full_q, &frame, 0);
    }

    /* 交给 usb_mic4_stop() 删除, 避免自删后句柄失效 */
    vTaskSuspend(NULL);
}

static void usb_tx_task(void *arg)
{
    (void)arg;
    uint8_t *frame = NULL;
    uint32_t seq = 0;
    int64_t  next_stat = esp_timer_get_time() + STATS_PERIOD_US;

    while (s_running) {
        if (xQueueReceive(s_full_q, &frame, pdMS_TO_TICKS(200)) != pdTRUE) {
            usb_poll_ctrl(0);
            continue;
        }

        ((stream_hdr_t *)frame)->seq = seq++;

        if (usb_write_frame(frame, FRAME_BYTES)) {
            s_frames_sent++;
            s_bytes_sent += FRAME_BYTES;
            s_last_tx_us = esp_timer_get_time();
        } else {
            s_frames_dropped++;
        }
        xQueueSend(s_free_q, &frame, 0);

        usb_poll_ctrl(0);

        int64_t now = esp_timer_get_time();
        if (now >= next_stat) {
            next_stat = now + STATS_PERIOD_US;
            ESP_LOGI(TAG, "已发 %lu 帧 / %lu KB, 采集丢帧 %lu, 下行控制 %lu",
                     (unsigned long)s_frames_sent,
                     (unsigned long)(s_bytes_sent / 1024),
                     (unsigned long)s_frames_dropped,
                     (unsigned long)s_ctrl_frames);
        }
    }

    /* 交给 usb_mic4_stop() 删除, 避免自删后句柄失效 */
    vTaskSuspend(NULL);
}

/* ===================== 生命周期 ===================== */
esp_err_t usb_mic4_start(const usb_mic4_config_t *cfg)
{
    if (s_running) {
        return ESP_ERR_INVALID_STATE;
    }
    s_cfg = cfg ? *cfg : (usb_mic4_config_t)USB_MIC4_CONFIG_DEFAULT();

    if (s_cfg.mic_gain_db == 0) {
        s_cfg.mic_gain_db = 42;
    }

    /* 1) USB 虚拟串口 (先装好, 采集一开始就能发) */
    usb_serial_jtag_driver_config_t usj_cfg = {
        .tx_buffer_size = USJ_TX_BUF_SIZE,
        .rx_buffer_size = USJ_RX_BUF_SIZE,
    };
    esp_err_t err = usb_serial_jtag_driver_install(&usj_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "USB Serial/JTAG 驱动安装失败: %s", esp_err_to_name(err));
        return err;
    }

    /* 2) ES7210: I2C + I2S TDM + codec */
    err = i2c_bus_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "I2C 总线初始化失败: %s", esp_err_to_name(err));
        goto fail_usb;
    }
    err = i2s_tdm_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "I2S TDM 初始化失败: %s", esp_err_to_name(err));
        goto fail_i2c;
    }
    err = es7210_codec_init();
    if (err != ESP_OK) {
        goto fail_i2s;
    }

    /* 3) 帧池 + 队列 */
    s_free_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    s_full_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    if (!s_free_q || !s_full_q) {
        err = ESP_ERR_NO_MEM;
        goto fail_codec;
    }
    for (int i = 0; i < POOL_FRAMES; i++) {
        uint8_t *p = s_pool[i];
        xQueueSend(s_free_q, &p, 0);
    }

    s_ctrl_rx_len = 0;
    s_frames_sent = 0;
    s_frames_dropped = 0;
    s_bytes_sent = 0;
    s_ctrl_frames = 0;
    s_last_tx_us = 0;

    /* 4) 任务 (都放 CPU1, 避开 WiFi/系统任务; 本模块不依赖 WiFi) */
    s_running = true;
    if (xTaskCreatePinnedToCore(capture_task, "mic4_cap", 4096, NULL, 10,
                                &s_cap_task_h, 1) != pdPASS) {
        s_running = false;
        err = ESP_ERR_NO_MEM;
        goto fail_queues;
    }
    if (xTaskCreatePinnedToCore(usb_tx_task, "mic4_usb", 4096, NULL, 9,
                                &s_tx_task_h, 1) != pdPASS) {
        s_running = false;
        err = ESP_ERR_NO_MEM;
        goto fail_tasks;
    }

    ESP_LOGI(TAG, "已启动: 插 USB 线到电脑, 打开 COM 口即可收流 "
                  "(%dch x %dHz x 16bit, %d 字节/帧)",
             USB_MIC4_CHANNELS, USB_MIC4_SAMPLE_RATE, FRAME_BYTES);
    return ESP_OK;

fail_tasks:
    if (s_cap_task_h) {
        vTaskDelete(s_cap_task_h);
    }
fail_queues:
    if (s_free_q) { vQueueDelete(s_free_q); }
    if (s_full_q) { vQueueDelete(s_full_q); }
    s_free_q = s_full_q = NULL;
    s_cap_task_h = s_tx_task_h = NULL;
fail_codec:
    esp_codec_dev_close(s_codec);
    esp_codec_dev_delete(s_codec);
    s_codec = NULL;
fail_i2s:
    i2s_channel_disable(s_i2s);
    i2s_del_channel(s_i2s);
    s_i2s = NULL;
fail_i2c:
    i2c_del_master_bus(s_i2c_bus);
    s_i2c_bus = NULL;
fail_usb:
    usb_serial_jtag_driver_uninstall();
    return err;
}

esp_err_t usb_mic4_stop(void)
{
    if (!s_running) {
        return ESP_ERR_INVALID_STATE;
    }
    s_running = false;

    /* 等任务从阻塞点返回 (最坏 1s 的 I2S 超时, 这里给 1.2s) */
    vTaskDelay(pdMS_TO_TICKS(1200));

    if (s_cap_task_h) {
        vTaskDelete(s_cap_task_h);
        s_cap_task_h = NULL;
    }
    if (s_tx_task_h) {
        vTaskDelete(s_tx_task_h);
        s_tx_task_h = NULL;
    }

    if (s_free_q) { vQueueDelete(s_free_q); s_free_q = NULL; }
    if (s_full_q) { vQueueDelete(s_full_q); s_full_q = NULL; }

    if (s_codec) {
        esp_codec_dev_close(s_codec);
        esp_codec_dev_delete(s_codec);
        s_codec = NULL;
    }
    if (s_i2s) {
        i2s_channel_disable(s_i2s);
        i2s_del_channel(s_i2s);
        s_i2s = NULL;
    }
    if (s_i2c_bus) {
        i2c_del_master_bus(s_i2c_bus);
        s_i2c_bus = NULL;
    }
    usb_serial_jtag_driver_uninstall();

    ESP_LOGI(TAG, "已停止");
    return ESP_OK;
}

bool usb_mic4_is_running(void)
{
    return s_running;
}

usb_mic4_stats_t usb_mic4_get_stats(void)
{
    usb_mic4_stats_t st = {
        .frames_sent = s_frames_sent,
        .frames_dropped = s_frames_dropped,
        .bytes_sent = s_bytes_sent,
        .ctrl_frames = s_ctrl_frames,
        .host_active = (s_last_tx_us > 0) &&
                       (esp_timer_get_time() - s_last_tx_us < 1000000LL),
    };
    return st;
}
