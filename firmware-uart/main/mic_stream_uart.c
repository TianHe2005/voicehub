/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file mic_stream_uart.c
 * @brief ES7210 4MIC 同步采集 + 硬件 UART0 实时上传给上位机 (经板载 CH343P 右侧 Type-C)
 *
 * 与 mic_stream.c (WiFi TCP 版) 的区别: 仅把传输层从 WiFi/TCP 换成 UART, 其余
 * (ES7210 采集 / 去交错 / I2S2 回环播放 / 28BYJ-48 伺服定位 / 下行 CTRL) 完全一致,
 * 帧协议也完全一致, 因此上位机 (server) 可直接复用现成的串口接收链路。
 *
 * 数据链路:
 *   ES7210(TDM 4slot, 48kHz/16bit) -> I2S DMA -> 去交错(slot映射修正) -> 组帧
 *   -> 帧池队列 -> UART 任务 uart_write_bytes() -> CH350G/CH343 -> USB -> 上位机
 *
 * 上行帧协议 (与 TCP/USB 版完全一致, 小端):
 *   [22字节帧头][PCM数据] 逐帧连续发送, 上位机按 magic 同步
 *   帧头:
 *     offset 0  uint32 magic        = 0x31445541 ("AUD1")
 *     offset 4  uint32 seq          帧序号, 每帧+1
 *     offset 8  uint32 ts_ms        开机以来的毫秒时间戳 (采集时刻)
 *     offset 12 uint16 sample_rate  采样率 (48000)
 *     offset 14 uint8  channels     通道数 (4)
 *     offset 15 uint8  bits         位深 (16)
 *     offset 16 uint16 payload_len  本帧 PCM 字节数 (8192)
 *     offset 18 uint16 flags        bit0=帧数据有效
 *     offset 20 uint16 hdr_len      帧头长度=22
 *   PCM 逐样本交错: [s0ch0, s0ch1, s0ch2, s0ch3, s1ch0, ...]
 *   通道顺序: ch0=MIC1(slot0), ch1=MIC2(slot2), ch2=MIC3(slot1), ch3=MIC4(slot3)
 *
 * 下行控制协议 (上位机 -> ESP32), 在 PCM 帧间隙插入, 固定 12 字节:
 *     offset 0  uint32 magic = 0x4C525443 ("CTRL")
 *     offset 4  uint8  cmd   0x01=SET_ANGLE 0x02=STOP 0x03=HOME
 *     offset 5  uint8  flags
 *     offset 6  uint16 reserved
 *     offset 8  float  angle_deg
 *
 * === UART 接线 (板载 CH343P, 右侧 Type-C 口, 与 ES7210/步进接线互不影响) ===
 *   ESP32-S3 GPIO43 (U0TXD) -> 板载 CH343P RXD
 *   ESP32-S3 GPIO44 (U0RXD) <- 板载 CH343P TXD
 *   插右侧 Type-C 口即可, 无需外接模块
 *   波特率 4000000 (4Mbaud), 8N1, 无流控
 *   console 日志改走左侧原生 USB (USB Serial/JTAG), 不占用 UART0 数据流。
 *
 * === 带宽核算 (板载 CH343P: 6Mbaud 上限, 传原始 48kHz) ===
 *   4ch x 48kHz x 16bit = 384 KB/s, 8N1 线速约 3.84 Mbaud。
 *   CH343P 支持 6Mbaud, 取 4Mbaud 留余量, 传原始 48kHz 无压力。
 *   上位机打开 COM 口时波特率必须设为 4000000, 否则全是乱码。
 */
#include <string.h>
#include <stdint.h>
#include <stdbool.h>
#include <assert.h>
#include <errno.h>
#include <math.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_eth.h"
#include "driver/spi_master.h"
#include "nvs_flash.h"
#include "lwip/sockets.h"
#include "esp_heap_caps.h"
#include "driver/i2s_tdm.h"
#include "driver/i2s_std.h"
#include "driver/i2c_master.h"
#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_codec_dev_defaults.h"
#include "esp_codec_dev.h"
#include "stepper_28byj48.h"

static const char *TAG = "mic_uart";

/* ===================== UART0 配置 (板载 CH343P, 右侧 Type-C) ===================== */
#define UART_PORT_NUM       UART_NUM_0
#define UART_TX_IO          (43)        /* U0TXD -> 板载 CH343P RXD */
#define UART_RX_IO          (44)        /* U0RXD <- 板载 CH343P TXD */
#define UART_BAUD           (4000000)   /* 4Mbaud: 承载 4ch@48kHz/16bit (3.84Mbaud), CH343P 6M 可稳跑 */
#define UART_TX_BUF_SIZE    (16384)     /* > 单帧 8214B, 保证整帧入队不被拆 */
#define UART_RX_BUF_SIZE    (1024)      /* 下行 CTRL 足够 */

/* ===================== W5500 SPI-Ethernet (与 UART 并存, 二选一或双路同时推流) =====================
 * W5500 板 (2.54mm 10P 排针) -> ESP32-S3 GPIO
 *   SCLK     -> GPIO18
 *   MISO     -> GPIO17
 *   MOSI     -> GPIO16
 *   SCS      -> GPIO21
 *   RST_L    -> GPIO38
 *   INT_L    -> GPIO37
 * GPIO16 本来就空着 (PCM5102 XSMT 用的是 GPIO3 FMT 脚), 不冲突。
 */
#define ETH_SCLK_IO     (18)
#define ETH_MISO_IO     (17)
#define ETH_MOSI_IO     (16)
#define ETH_CS_IO       (21)
#define ETH_RST_IO      (38)
#define ETH_INT_IO      (37)
#define ETH_SPI_HOST    SPI2_HOST
#define TCP_PORT        (8888)
#define SND_TIMEOUT_S   (10)

/* 板级引脚 (与 UART 版一致) */

/* ===================== 板级引脚 (ESP32-S3, 与 WiFi 版完全一致, 接线不变) ===================== */
#define I2C_SDA_IO      (1)
#define I2C_SCL_IO      (2)
#define I2S_MCK_IO      (42)
#define I2S_BCK_IO      (40)
#define I2S_WS_IO       (39)
#define I2S_DI_IO       (15)
#define ES7210_I2C_ADDR (0x82)  /* esp_codec_dev 用的 8 位地址 (7位=0x41) */

/* ===================== I2S2 输出 -> PCM5102A DAC -> OPA1637 引脚 (同 WiFi 版) ===================== */
#define I2S2_NUM        (I2S_NUM_1)
#define I2S2_BCK_IO     (5)
#define I2S2_WS_IO      (6)
#define I2S2_DOUT_IO    (7)
#define PCM5102_XSMT_IO (16)

/* ===================== 采集/流配置 ===================== */
#define SAMPLE_RATE     (48000)  /* 原始采样率, 板载 CH343P (6Mbaud) 可承载 */
#define FRAME_SAMPLES   (1024)   /* 每帧每通道样本数: 48kHz 下 21.33ms */
#define CHANNELS        (4)
#define MIC_GAIN_DB     (42)
#define POOL_FRAMES     (10)     /* 发送帧池深度, 兜底约 213ms 抖动 */

/* ===================== I2S2 播放配置 ===================== */
#define PLAY_CHANS      (2)
#define PLAY_BITS       (16)
#define PLAY_BUF_FRAMES (4)

/* ===================== 帧格式 ===================== */
#define STREAM_MAGIC    0x31445541UL  /* "AUD1" */
#define STREAM_FLAGS_VALID 0x0001
#define HDR_LEN         (22)
#define PAYLOAD_BYTES   (FRAME_SAMPLES * CHANNELS * 2)   /* 8192 */
#define FRAME_BYTES     (HDR_LEN + PAYLOAD_BYTES)        /* 8214 */

/* ===================== 下行控制协议 (与 TCP 版一致) ===================== */
#define CTRL_MAGIC      0x4C525443UL  /* "CTRL" */
#define CTRL_LEN        (12)

typedef enum {
    CTRL_CMD_SET_ANGLE = 0x01,
    CTRL_CMD_STOP      = 0x02,
    CTRL_CMD_HOME      = 0x03,
} ctrl_cmd_t;

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint8_t  cmd;
    uint8_t  flags;
    uint16_t reserved;
    float    angle_deg;
} ctrl_frame_t;

/* ---- 全局目标角度 (servo_task 消费) ---- */
static SemaphoreHandle_t s_angle_mutex;
static volatile float s_target_angle = 0.0f;
static volatile bool  s_target_updated = false;
static volatile float s_cur_angle = 0.0f;
static volatile bool  s_force_stop = false;
static TaskHandle_t   s_servo_task_h = NULL;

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
static uint8_t s_pool[POOL_FRAMES][FRAME_BYTES];
static QueueHandle_t s_free_q;
static QueueHandle_t s_full_q;

static int16_t s_rxbuf[CHANNELS * FRAME_SAMPLES];

/* UART 始终在线 (插上就推流), 故采集任务一直组帧; 发送端背压由帧池丢帧兜底 */
static volatile bool s_client_on = true;
static uint32_t s_seq;
static uint32_t s_sent_frames;
static uint32_t s_drop_frames;
static uint64_t s_sent_bytes;

typedef struct {
    i2s_chan_handle_t i2s;
    esp_codec_dev_handle_t codec;
} capture_ctx_t;
static capture_ctx_t s_cap;

/* ---- I2S2 输出 (PCM5102A) ---- */
static i2s_chan_handle_t s_tx_chan;
static QueueHandle_t s_play_q;
static QueueHandle_t s_play_free_q;
static int16_t s_play_buf[PLAY_BUF_FRAMES][FRAME_SAMPLES * PLAY_CHANS];

/* ===================== I2S / ES7210 初始化 (沿用 WiFi 版已调通配置) ===================== */
static i2s_chan_handle_t es7210_i2s_init(void)
{
    i2s_chan_handle_t rx_chan = NULL;
    ESP_LOGI(TAG, "Create I2S receive channel (TDM)");
    i2s_chan_config_t rx_conf = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_AUTO, I2S_ROLE_MASTER);
    rx_conf.dma_desc_num = 8;
    rx_conf.dma_frame_num = 504;
    ESP_ERROR_CHECK(i2s_new_channel(&rx_conf, NULL, &rx_chan));

    i2s_tdm_slot_config_t slot_cfg = I2S_TDM_PHILIPS_SLOT_DEFAULT_CONFIG(
        I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO,
        I2S_TDM_SLOT0 | I2S_TDM_SLOT1 | I2S_TDM_SLOT2 | I2S_TDM_SLOT3);
    slot_cfg.total_slot = 4;
    i2s_tdm_config_t tdm_conf = {
        .slot_cfg = slot_cfg,
        .clk_cfg = {
            .clk_src = I2S_CLK_SRC_DEFAULT,
            .sample_rate_hz = SAMPLE_RATE,
            .mclk_multiple = I2S_MCLK_MULTIPLE_256,
        },
        .gpio_cfg = {
            .mclk = I2S_MCK_IO,
            .bclk = I2S_BCK_IO,
            .ws   = I2S_WS_IO,
            .dout = -1,
            .din  = I2S_DI_IO,
        },
    };
    ESP_ERROR_CHECK(i2s_channel_init_tdm_mode(rx_chan, &tdm_conf));
    ESP_LOGI(TAG, "I2S TDM: 4slot x 16bit @ %dHz", SAMPLE_RATE);
    return rx_chan;
}

static void i2c_scan_bus(i2c_master_bus_handle_t bus)
{
    int found = 0;
    ESP_LOGI(TAG, "Scanning I2C bus (0x08~0x77) to locate ES7210...");
    for (uint8_t addr = 0x08; addr < 0x78; addr++) {
        if (i2c_master_probe(bus, addr, 30) == ESP_OK) {
            ESP_LOGI(TAG, "  I2C device at 0x%02X (dev 0x%02X)", addr, addr << 1);
            found++;
        }
    }
    if (found) {
        ESP_LOGI(TAG, "I2C scan done: %d device(s) responding", found);
    } else {
        ESP_LOGE(TAG, "I2C scan done: NO device responded! 请检查供电/接线");
    }
}

static esp_err_t es7210_write_reg_direct(i2c_master_bus_handle_t bus, uint8_t reg, uint8_t val)
{
    uint8_t addr8 = (ES7210_I2C_ADDR >> 1) & 0x7F;
    i2c_master_dev_handle_t dev_h = NULL;
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = addr8,
        .scl_speed_hz = 100000,
    };
    esp_err_t err = i2c_master_bus_add_device(bus, &dev_cfg, &dev_h);
    if (err != ESP_OK) return err;

    uint8_t write_buf[2] = {reg, val};
    err = i2c_master_transmit(dev_h, write_buf, 2, -1);
    i2c_master_bus_rm_device(dev_h);
    return err;
}

static esp_codec_dev_handle_t es7210_codec_init(i2s_chan_handle_t rx_chan)
{
    ESP_LOGI(TAG, "Init I2C used to configure ES7210");
    i2c_master_bus_handle_t i2c_bus_handle = NULL;
    i2c_master_bus_config_t i2c_mst_cfg = {
        .i2c_port = 0,
        .sda_io_num = I2C_SDA_IO,
        .scl_io_num = I2C_SCL_IO,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    ESP_ERROR_CHECK(i2c_new_master_bus(&i2c_mst_cfg, &i2c_bus_handle));
    i2c_scan_bus(i2c_bus_handle);

    /* 注意: 驱动 es7210_open() 内部有 reset 寄存器操作, 会清掉所有手动写的配置.
     * TDM 模式、通道使能、采样率等全部由驱动 es7210_mic_select() / es7210_start() 正确配置,
     * 这里无需也不能在驱动之前写寄存器 (会被 reset 清掉). */

    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = 0,
        .addr = ES7210_I2C_ADDR,
        .bus_handle = i2c_bus_handle,
    };
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);
    assert(ctrl_if);

    audio_codec_i2s_cfg_t i2s_cfg = {
        .port = 0,
        .rx_handle = rx_chan,
        .tx_handle = NULL,
    };
    const audio_codec_data_if_t *data_if = audio_codec_new_i2s_data(&i2s_cfg);
    assert(data_if);

    ESP_LOGI(TAG, "Configure ES7210 codec parameters");
    es7210_codec_cfg_t es7210_cfg = {
        .ctrl_if = ctrl_if,
        .master_mode = false,
        .mic_selected = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 | ES7210_SEL_MIC3 | ES7210_SEL_MIC4,
        .mclk_src = ES7210_MCLK_FROM_PAD,
        .mclk_div = I2S_MCLK_MULTIPLE_256,
    };
    const audio_codec_if_t *es7210_if = NULL;
    for (int i = 0; i < 5 && es7210_if == NULL; i++) {
        es7210_if = es7210_codec_new(&es7210_cfg);
        if (es7210_if == NULL) {
            ESP_LOGE(TAG, "es7210_codec_new failed (%d/5), 地址 0x%02X 无应答, 稍后重试...",
                     i + 1, ES7210_I2C_ADDR);
            vTaskDelay(pdMS_TO_TICKS(300));
        }
    }
    if (es7210_if == NULL) {
        ESP_LOGE(TAG, "ES7210 初始化失败: I2C 写寄存器无应答. 硬件排查清单:");
        ESP_LOGE(TAG, "  1. ES7210 VDD 是否 3.3V 供电");
        ESP_LOGE(TAG, "  2. SDA=GPIO%d / SCL=GPIO%d 接线是否正确, 建议外部 4.7k 上拉",
                 I2C_SDA_IO, I2C_SCL_IO);
        abort();
    }

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN,
        .codec_if = es7210_if,
        .data_if = data_if,
    };
    esp_codec_dev_handle_t codec_handle = esp_codec_dev_new(&dev_cfg);
    assert(codec_handle);

    esp_codec_dev_sample_info_t sample_cfg = {
        .bits_per_sample = I2S_DATA_BIT_WIDTH_16BIT,
        .channel = CHANNELS,
        .channel_mask = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 | ES7210_SEL_MIC3 | ES7210_SEL_MIC4,
        .sample_rate = SAMPLE_RATE,
    };
    if (esp_codec_dev_open(codec_handle, &sample_cfg) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "Open codec device failed");
        abort();
    }
    if (esp_codec_dev_set_in_gain(codec_handle, MIC_GAIN_DB) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "set input gain failed");
        abort();
    }
    return codec_handle;
}

/* ===================== I2S2 输出 -> PCM5102A (同 WiFi 版) ===================== */
static i2s_chan_handle_t pcm5102_i2s_init(void)
{
    i2s_chan_handle_t tx_chan = NULL;
    ESP_LOGI(TAG, "Create I2S%d transmit channel (STD) -> PCM5102A", I2S2_NUM);
    i2s_chan_config_t tx_conf = I2S_CHANNEL_DEFAULT_CONFIG(I2S2_NUM, I2S_ROLE_MASTER);
    tx_conf.dma_desc_num = 6;
    tx_conf.dma_frame_num = 240;
    ESP_ERROR_CHECK(i2s_new_channel(&tx_conf, &tx_chan, NULL));

    i2s_std_config_t std_conf = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(
                        I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = -1,
            .bclk = I2S2_BCK_IO,
            .ws   = I2S2_WS_IO,
            .dout = I2S2_DOUT_IO,
            .din  = -1,
        },
    };
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(tx_chan, &std_conf));
    ESP_LOGI(TAG, "I2S%d STD TX: stereo 16bit @ %dHz", I2S2_NUM, SAMPLE_RATE);
    return tx_chan;
}

static void pcm5102_xsmt_set(bool enable)
{
#if PCM5102_XSMT_IO >= 0
    gpio_config_t io_conf = {
        .pin_bit_mask = (1ULL << PCM5102_XSMT_IO),
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&io_conf);
    gpio_set_level(PCM5102_XSMT_IO, enable ? 1 : 0);
    ESP_LOGI(TAG, "PCM5102A XSMT (GPIO%d) = %d (%s)",
             PCM5102_XSMT_IO, enable ? 1 : 0, enable ? "OUTPUT ON" : "MUTED");
#endif
}

/* 生成测试正弦波并输出, 验证 DAC 硬件通路 */
static void dac_self_test_500ms(void)
{
    const int rate = SAMPLE_RATE;
    const int freq = 1000;   /* 1kHz */
    const float amp = 0.3f;  /* 30% 幅度, 避免削波 */
    const int ms = 500;
    const int total_samples = (rate * PLAY_CHANS * ms) / 1000;
    int16_t *buf = heap_caps_malloc(total_samples * sizeof(int16_t), MALLOC_CAP_DMA | MALLOC_CAP_8BIT);
    if (!buf) { ESP_LOGE(TAG, "DAC 自检: malloc fail"); return; }

    for (int i = 0; i < total_samples; i += PLAY_CHANS) {
        float phase = (float)(i / PLAY_CHANS) * (2.0f * 3.14159265f * freq / rate);
        int16_t v = (int16_t)(amp * 32767.0f * sinf(phase));
        buf[i + 0] = v;  /* L */
        buf[i + 1] = v;  /* R */
    }

    size_t written = 0;
    esp_err_t ret = i2s_channel_write(s_tx_chan, buf, total_samples * sizeof(int16_t), &written, pdMS_TO_TICKS(2000));
    ESP_LOGI(TAG, "DAC 自检: 写 %d bytes, ret=%s, written=%d",
             total_samples * 2, esp_err_to_name(ret), (int)written);
    free(buf);
    ESP_LOGI(TAG, "DAC 自检完成, 若扬声器/耳机听到 1kHz 正弦音 -> PCM5102A + OPA1637 通路正常");
}

static void playback_task(void *arg)
{
    (void)arg;
    int16_t *block = NULL;
    const int block_samples = FRAME_SAMPLES * PLAY_CHANS;
    const int block_bytes = block_samples * sizeof(int16_t);

    ESP_LOGI(TAG, "playback_task: 先 enable I2S2 TX...");
    esp_err_t e = i2s_channel_enable(s_tx_chan);
    ESP_LOGI(TAG, "i2s_channel_enable ret=%s", esp_err_to_name(e));
    ESP_ERROR_CHECK(e);

    pcm5102_xsmt_set(true);

    /* 启动自检: 输出 500ms 1kHz 正弦波, 验证 DAC 硬件通路 */
    dac_self_test_500ms();

    ESP_LOGI(TAG, "I2S2 playback task started (loopback MIC1->L, MIC2->R)");

    for (;;) {
        if (xQueueReceive(s_play_q, &block, pdMS_TO_TICKS(50)) == pdTRUE) {
            size_t written = 0;
            i2s_channel_write(s_tx_chan, block, block_bytes, &written, portMAX_DELAY);
            (void)written;
            xQueueSend(s_play_free_q, &block, 0);
        } else {
            static int16_t silence[FRAME_SAMPLES * PLAY_CHANS];
            memset(silence, 0, sizeof(silence));
            size_t written = 0;
            i2s_channel_write(s_tx_chan, silence, sizeof(silence), &written, portMAX_DELAY);
        }
    }
}

/* ===================== UART 发送 / 下行控制 ===================== */
static void handle_ctrl_frame(const ctrl_frame_t *f)
{
    if (f->magic != CTRL_MAGIC) return;

    if (xSemaphoreTake(s_angle_mutex, pdMS_TO_TICKS(10)) != pdTRUE) return;

    bool wake = true;
    switch (f->cmd) {
    case CTRL_CMD_SET_ANGLE: {
        float a = f->angle_deg;
        while (a < 0.0f)    a += 360.0f;
        while (a >= 360.0f) a -= 360.0f;
        s_target_angle = a;
        s_target_updated = true;
        s_force_stop = false;
        ESP_LOGI(TAG, "CTRL SET_ANGLE: %.1f deg", a);
        break;
    }
    case CTRL_CMD_STOP:
        s_force_stop = true;
        ESP_LOGI(TAG, "CTRL STOP");
        break;
    case CTRL_CMD_HOME:
        s_target_angle = 0.0f;
        s_target_updated = true;
        s_force_stop = false;
        ESP_LOGI(TAG, "CTRL HOME -> 0 deg");
        break;
    default:
        wake = false;
        ESP_LOGW(TAG, "CTRL unknown cmd=0x%02X", f->cmd);
        break;
    }

    xSemaphoreGive(s_angle_mutex);

    if (wake && s_servo_task_h) {
        xTaskNotifyGive(s_servo_task_h);
    }
}

/* 非阻塞读取下行 CTRL, 按字节流扫描 magic 对齐 (同 TCP 版 recv_ctrl) */
static void uart_poll_ctrl(void)
{
    static uint8_t s_rxbuf_ctrl[256];
    int n = uart_read_bytes(UART_PORT_NUM, s_rxbuf_ctrl, sizeof(s_rxbuf_ctrl), 0);
    if (n <= 0) return;

    int i = 0;
    while (i + CTRL_LEN <= n) {
        uint32_t m = *(uint32_t *)&s_rxbuf_ctrl[i];
        if (m == CTRL_MAGIC) {
            ctrl_frame_t f;
            memcpy(&f, &s_rxbuf_ctrl[i], CTRL_LEN);
            handle_ctrl_frame(&f);
            i += CTRL_LEN;
        } else {
            i++;
        }
    }
}

static void uart_init(void)
{
    uart_config_t cfg = {
        .baud_rate = UART_BAUD,
        .data_bits = UART_DATA_8_BITS,
        .parity    = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_driver_install(UART_PORT_NUM, UART_RX_BUF_SIZE, UART_TX_BUF_SIZE,
                                        0, NULL, 0));
    ESP_ERROR_CHECK(uart_param_config(UART_PORT_NUM, &cfg));
    ESP_ERROR_CHECK(uart_set_pin(UART_PORT_NUM, UART_TX_IO, UART_RX_IO,
                                 UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));
    /* 清空启动瞬间可能收到的垃圾字节 */
    uart_flush_input(UART_PORT_NUM);
    ESP_LOGI(TAG, "UART%d 就绪: TX=GPIO%d RX=GPIO%d @ %d baud (8N1), "
             "上位机用同波特率打开 COM 口",
             UART_PORT_NUM, UART_TX_IO, UART_RX_IO, UART_BAUD);
}

/* ===================== W5500 SPI-Ethernet ===================== */
static esp_eth_handle_t s_eth_handle = NULL;
static esp_netif_t *s_eth_netif = NULL;

static void eth_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == ETH_EVENT) {
        switch (id) {
        case ETH_EVENT_START: ESP_LOGI(TAG, "W5500 ETH started"); break;
        case ETH_EVENT_STOP:  ESP_LOGW(TAG, "W5500 ETH stopped"); break;
        default: break;
        }
    } else if (base == IP_EVENT && id == IP_EVENT_ETH_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "W5500 Got IP: " IPSTR "  <- 上位机 TCP 连 :%d (或走 UART)",
                 IP2STR(&ev->ip_info.ip), TCP_PORT);
    }
}

static void eth_w5500_init(void)
{
    const spi_bus_config_t buscfg = {
        .mosi_io_num   = ETH_MOSI_IO,
        .miso_io_num   = ETH_MISO_IO,
        .sclk_io_num   = ETH_SCLK_IO,
        .quadwp_io_num = -1,
        .quadhd_io_num = -1,
        .max_transfer_sz = 1600,
    };
    ESP_ERROR_CHECK(spi_bus_initialize(ETH_SPI_HOST, &buscfg, SPI_DMA_CH_AUTO));

    eth_mac_config_t mac_cfg = ETH_MAC_DEFAULT_CONFIG();
    mac_cfg.rx_task_stack_size = 2048;
    eth_phy_config_t phy_cfg = ETH_PHY_DEFAULT_CONFIG();
    phy_cfg.spi_cs_io_addr = ETH_CS_IO;
    phy_cfg.int_gpio_num   = ETH_INT_IO;
    phy_cfg.reset_gpio_num = ETH_RST_IO;
    phy_cfg.phy_addr       = 1;

    ESP_ERROR_CHECK(esp_eth_driver_install(&mac_cfg, &phy_cfg, &s_eth_handle));

    esp_netif_config_t netif_cfg = ESP_NETIF_DEFAULT_ETH();
    s_eth_netif = esp_netif_new(&netif_cfg);
    assert(s_eth_netif);
    esp_eth_netif_glue_handle_t glue = esp_eth_new_netif_glue(s_eth_handle);
    assert(glue);
    ESP_ERROR_CHECK(esp_netif_attach(s_eth_netif, glue));
    esp_netif_set_hostname(s_eth_netif, "voice-s3");

    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        ETH_EVENT, ESP_EVENT_ANY_ID, &eth_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        IP_EVENT, IP_EVENT_ETH_GOT_IP, &eth_event_handler, NULL, NULL));

    ESP_ERROR_CHECK(esp_eth_start(s_eth_handle));
    ESP_LOGI(TAG, "W5500 启动中, 等待 DHCP (最多 15s)...");
}

/* ===================== TCP server (W5500 通道, 与 UART 共用帧池) ===================== */
static bool tcp_send_all(int sock, const void *data, size_t len)
{
    const uint8_t *p = (const uint8_t *)data;
    size_t off = 0;
    while (off < len) {
        int n = send(sock, p + off, len - off, 0);
        if (n <= 0) return false;
        off += (size_t)n;
    }
    return true;
}

static void tcp_recv_ctrl(int sock)
{
    static uint8_t rx[256];
    int n = recv(sock, rx, sizeof(rx), 0);
    if (n <= 0) return;
    int i = 0;
    while (i + CTRL_LEN <= n) {
        uint32_t m = *(uint32_t *)&rx[i];
        if (m == CTRL_MAGIC) {
            ctrl_frame_t f;
            memcpy(&f, &rx[i], CTRL_LEN);
            handle_ctrl_frame(&f);   /* 复用 UART 版已有的 CTRL 处理 */
            i += CTRL_LEN;
        } else {
            i++;
        }
    }
}

static void tcp_server_task(void *arg)
{
    (void)arg;
    uint8_t *frame;
    uint32_t tcp_seq = 0, tcp_sent = 0, tcp_drop = 0;
    int64_t t_stat = esp_timer_get_time();

    for (;;) {
        int listen_sock = socket(AF_INET, SOCK_STREAM, IPPROTO_IP);
        if (listen_sock < 0) {
            ESP_LOGE(TAG, "TCP socket create failed: errno %d", errno);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        int opt = 1;
        setsockopt(listen_sock, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
        struct sockaddr_in addr = {
            .sin_addr.s_addr = htonl(INADDR_ANY),
            .sin_family = AF_INET,
            .sin_port = htons(TCP_PORT),
        };
        if (bind(listen_sock, (struct sockaddr *)&addr, sizeof(addr)) != 0 ||
            listen(listen_sock, 1) != 0) {
            ESP_LOGE(TAG, "TCP bind/listen failed: errno %d", errno);
            close(listen_sock);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        ESP_LOGI(TAG, "W5500 TCP 监听 0.0.0.0:%d, 等待上位机连接...", TCP_PORT);

        struct sockaddr_in src;
        socklen_t sl = sizeof(src);
        int sock = accept(listen_sock, (struct sockaddr *)&src, &sl);
        close(listen_sock);
        if (sock < 0) {
            ESP_LOGE(TAG, "TCP accept failed");
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        struct timeval tv = { .tv_sec = SND_TIMEOUT_S, .tv_usec = 0 };
        setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        struct timeval rtv = { .tv_sec = 0, .tv_usec = 10000 };
        setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &rtv, sizeof(rtv));

        tcp_seq = 0; tcp_sent = 0; tcp_drop = 0;
        ESP_LOGI(TAG, "TCP 上位机已连接, 开始推流 (UART 仍在同步推)");

        bool run = true;
        while (run) {
            if (xQueueReceive(s_full_q, &frame, pdMS_TO_TICKS(500)) != pdTRUE) continue;
            ((stream_hdr_t *)frame)->seq = tcp_seq++;
            if (tcp_send_all(sock, frame, FRAME_BYTES)) {
                tcp_sent++;
            } else {
                ESP_LOGW(TAG, "TCP 发送失败/超时, 断开");
                run = false;
            }
            xQueueSend(s_free_q, &frame, 0);   /* 还给 UART 版帧池 */
            tcp_recv_ctrl(sock);

            int64_t now = esp_timer_get_time();
            if (now - t_stat >= 5000000LL) {
                t_stat = now;
                ESP_LOGI(TAG, "TCP 统计: 已发 %lu 帧, 丢 %lu",
                         (unsigned long)tcp_sent, (unsigned long)tcp_drop);
            }
        }
        close(sock);
        ESP_LOGI(TAG, "TCP 上位机已断开, 等待下一次连接...");
    }
}

static void uart_stream_task(void *arg)
{
    (void)arg;
    uint8_t *frame;

    /* 清空启动前残留帧, 复位统计 */
    while (xQueueReceive(s_full_q, &frame, 0) == pdTRUE) {
        xQueueSend(s_free_q, &frame, 0);
    }
    s_seq = 0;
    s_sent_frames = 0;
    s_drop_frames = 0;
    s_sent_bytes = 0;
    int64_t t_stat = esp_timer_get_time();

    s_client_on = true;
    ESP_LOGI(TAG, "UART 推流开始: %dch x %dHz x 16bit, %d 字节/帧, "
             "约 %d KB/s (线速 %.2f Mbaud)",
             CHANNELS, SAMPLE_RATE, FRAME_BYTES,
             (SAMPLE_RATE * CHANNELS * 2) / 1024,
             (double)(SAMPLE_RATE * CHANNELS * 2 * 10) / 1000000.0);

    for (;;) {
        if (xQueueReceive(s_full_q, &frame, pdMS_TO_TICKS(500)) != pdTRUE) {
            /* 无帧时也抽空读下行, 保证 CTRL 响应及时 */
            uart_poll_ctrl();
            continue;
        }
        ((stream_hdr_t *)frame)->seq = s_seq++;

        /* TX 缓冲 16KB > 单帧 8214B: 整帧拷进环形缓冲即返回, 后台由硬件发出;
         * 缓冲满(上位机不读)时阻塞在此, 形成背压, 采集端会丢帧保实时。 */
        int w = uart_write_bytes(UART_PORT_NUM, frame, FRAME_BYTES);
        if (w == FRAME_BYTES) {
            s_sent_frames++;
            s_sent_bytes += FRAME_BYTES;
        } else {
            s_drop_frames++;
        }
        xQueueSend(s_free_q, &frame, 0);

        uart_poll_ctrl();

        int64_t now = esp_timer_get_time();
        if (now - t_stat >= 5000000LL) {
            t_stat = now;
            ESP_LOGI(TAG, "流统计: 已发 %lu 帧 / %lu KB, 丢帧 %lu",
                     (unsigned long)s_sent_frames,
                     (unsigned long)(s_sent_bytes / 1024),
                     (unsigned long)s_drop_frames);
        }
    }
}

/* ===================== 采集任务 ===================== */
static void capture_task(void *arg)
{
    (void)arg;
    int frame_cnt = 0;
    int dead_frames = 0;

    for (;;) {
        size_t bytes_read = 0;
        esp_err_t err = i2s_channel_read(s_cap.i2s, s_rxbuf, sizeof(s_rxbuf),
                                         &bytes_read, pdMS_TO_TICKS(1000));
        bool read_ok = (err == ESP_OK && bytes_read == sizeof(s_rxbuf));
        if (!read_ok) {
            ESP_LOGW(TAG, "i2s read: %s (%d bytes), zeroing frame",
                     esp_err_to_name(err), (int)bytes_read);
            memset(s_rxbuf, 0, sizeof(s_rxbuf));
        }

        frame_cnt++;
        if (frame_cnt == 1) {
            ESP_LOGI(TAG, "RAW buf[0..7]=0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X",
                     (uint16_t)s_rxbuf[0], (uint16_t)s_rxbuf[1], (uint16_t)s_rxbuf[2],
                     (uint16_t)s_rxbuf[3], (uint16_t)s_rxbuf[4], (uint16_t)s_rxbuf[5],
                     (uint16_t)s_rxbuf[6], (uint16_t)s_rxbuf[7]);
        }

        bool all_dead = true;
        for (int i = 0; i < CHANNELS * FRAME_SAMPLES; i++) {
            if (s_rxbuf[i] != (int16_t)0xFFFF) {
                all_dead = false;
                break;
            }
        }
        if (all_dead) {
            if (++dead_frames >= 100) {
                dead_frames = 0;
                int v = 0;
                if (esp_codec_dev_read_reg(s_cap.codec, 0x00, &v) == ESP_CODEC_DEV_OK) {
                    ESP_LOGW(TAG, "DATA DEAD -> I2C ping reg0x00=0x%02X (wake test)", v & 0xFF);
                }
            }
        } else {
            dead_frames = 0;
        }

        /* I2S2 回环播放: MIC1(slot0)->L, MIC2(slot2)->R */
        {
            int16_t *blk = NULL;
            if (xQueueReceive(s_play_free_q, &blk, 0) == pdTRUE) {
                for (int n = 0; n < FRAME_SAMPLES; n++) {
                    const int16_t *in = &s_rxbuf[n * CHANNELS];
                    blk[n * PLAY_CHANS + 0] = in[0];
                    blk[n * PLAY_CHANS + 1] = in[2];
                }
                xQueueSend(s_play_q, &blk, 0);
            }
        }

        if (!s_client_on) {
            continue;
        }

        uint8_t *frame = NULL;
        if (xQueueReceive(s_free_q, &frame, 0) != pdTRUE) {
            s_drop_frames++;
            continue;
        }

        /* 逐样本去交错 + 硬件映射修正: 输出 MIC1..4 = slot0, slot2, slot1, slot3 */
        int16_t *out = (int16_t *)(frame + HDR_LEN);
        int valid = 0;
        for (int n = 0; n < FRAME_SAMPLES; n++) {
            const int16_t *in = &s_rxbuf[n * CHANNELS];
            int16_t v0 = in[0], v1 = in[1], v2 = in[2], v3 = in[3];
            valid += (v0 != (int16_t)0xFFFF) + (v1 != (int16_t)0xFFFF)
                   + (v2 != (int16_t)0xFFFF) + (v3 != (int16_t)0xFFFF);
            out[n * CHANNELS + 0] = v0;
            out[n * CHANNELS + 1] = v2;
            out[n * CHANNELS + 2] = v1;
            out[n * CHANNELS + 3] = v3;
        }

        stream_hdr_t *h = (stream_hdr_t *)frame;
        h->magic       = STREAM_MAGIC;
        h->seq         = 0;
        h->ts_ms       = (uint32_t)(esp_timer_get_time() / 1000);
        h->sample_rate = SAMPLE_RATE;
        h->channels    = CHANNELS;
        h->bits        = 16;
        h->payload_len = PAYLOAD_BYTES;
        h->flags       = (read_ok && valid >= (int)(CHANNELS * FRAME_SAMPLES / 2))
                         ? STREAM_FLAGS_VALID : 0;
        h->hdr_len     = HDR_LEN;

        xQueueSend(s_full_q, &frame, 0);
    }
}

/* ===================== 伺服定位任务 (同 WiFi 版, 仅去掉 WiFi 等待) ===================== */
static float angle_diff(float from, float to)
{
    float d = to - from;
    while (d > 180.0f)  d -= 360.0f;
    while (d < -180.0f) d += 360.0f;
    return d;
}

#define STEPPER_DEG_PER_STEP   (360.0f / STEPPER_STEPS_PER_REV)
#define STEP_US_CRUISE         (1000)
#define STEP_US_START          (3000)
#define STEP_ACCEL_STEPS       (250)
#define STEP_SLEW_US           (50)
#define SERVO_TOLERANCE_DEG    (0.5f)

static uint32_t s_step_us = STEP_US_START;

static uint32_t servo_step_delay_us(int32_t step, int32_t total)
{
    int32_t accel = STEP_ACCEL_STEPS;
    if (accel * 2 > total) accel = total / 2;
    if (accel < 1) accel = 1;

    int32_t remain = total - step;
    int32_t ramp = (step < remain) ? step : remain;

    uint32_t target = STEP_US_CRUISE;
    if (ramp < accel) {
        target = STEP_US_CRUISE +
                 (uint32_t)((STEP_US_START - STEP_US_CRUISE) *
                            (uint32_t)(accel - ramp) / (uint32_t)accel);
    }

    if (s_step_us + STEP_SLEW_US < target)      s_step_us += STEP_SLEW_US;
    else if (s_step_us > target + STEP_SLEW_US) s_step_us -= STEP_SLEW_US;
    else                                        s_step_us = target;

    return s_step_us;
}

static void servo_task(void *arg)
{
    (void)arg;

    /* 开机自检: 正转 1 圈再停。UART 版无 WiFi 关联, 上电稳定 0.5s 后直接自检。 */
    vTaskDelay(pdMS_TO_TICKS(500));
    ESP_LOGI(TAG, "====== 28BYJ-48 开机自检: 正转 1 圈 =====");
    stepper_rotate(360.0f, 3);
    stepper_stop();
    ESP_LOGI(TAG, "====== 自检完成, 进入伺服等待模式 (等服务器下发角度) =====");

    bool stop_logged = false;
    for (;;) {
        bool do_move = false;
        float target = 0.0f;
        bool force_stop = false;

        if (xSemaphoreTake(s_angle_mutex, 0) == pdTRUE) {
            force_stop = s_force_stop;
            if (s_target_updated) {
                target = s_target_angle;
                s_target_updated = false;
                do_move = true;
            }
            xSemaphoreGive(s_angle_mutex);
        }

        if (force_stop) {
            stepper_stop();
            s_step_us = STEP_US_START;
            if (!stop_logged) {
                ESP_LOGI(TAG, "SERVO: force stop @ %.1f deg", s_cur_angle);
                stop_logged = true;
            }
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
            continue;
        }

        if (!do_move) {
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
            continue;
        }
        stop_logged = false;

        float cur = s_cur_angle;
        float delta = angle_diff(cur, target);
        int32_t total_steps = (int32_t)(delta / STEPPER_DEG_PER_STEP);

        if (total_steps == 0) {
            ESP_LOGI(TAG, "SERVO: already @ target %.1f deg", target);
            continue;
        }

        stepper_dir_t dir = (delta > 0) ? STEPPER_DIR_CW : STEPPER_DIR_CCW;
        int32_t abs_steps = (total_steps < 0) ? -total_steps : total_steps;

        ESP_LOGI(TAG, "SERVO: %.1f -> %.1f deg (%+0.1f deg, %ld steps, %s)",
                 cur, target, delta, (long)abs_steps,
                 dir == STEPPER_DIR_CW ? "CW" : "CCW");

        int32_t step = 0;
        while (step < abs_steps) {
            stepper_dir_t step_dir = (delta > 0) ? STEPPER_DIR_CW : STEPPER_DIR_CCW;
            stepper_step_us(1, step_dir, servo_step_delay_us(step, abs_steps));
            step++;

            float inc = (delta > 0) ? STEPPER_DEG_PER_STEP : -STEPPER_DEG_PER_STEP;
            s_cur_angle = fmodf(s_cur_angle + inc + 360.0f, 360.0f);

            bool check_now = (step >= abs_steps) || (step % 10 == 0);
            if (check_now && xSemaphoreTake(s_angle_mutex, 0) == pdTRUE) {
                if (s_force_stop) {
                    xSemaphoreGive(s_angle_mutex);
                    stepper_stop();
                    s_step_us = STEP_US_START;
                    ESP_LOGI(TAG, "SERVO: interrupted by STOP @ %.1f deg", s_cur_angle);
                    break;
                }
                if (s_target_updated) {
                    xSemaphoreGive(s_angle_mutex);
                    ESP_LOGI(TAG, "SERVO: new target queued @ %.1f deg", s_cur_angle);
                    break;
                }
                xSemaphoreGive(s_angle_mutex);
                if (step % 200 == 0) {
                    vTaskDelay(1);
                }
            }
        }

        if (step >= abs_steps) {
            s_step_us = STEP_US_START;
        }
    }
}

/* ===================== 入口 ===================== */
static void app_task(void *arg)
{
    (void)arg;
    ESP_LOGI(TAG, "ES7210 4MIC -> UART0 + W5500 TCP 双路推流 (%dch x %dHz x 16bit)",
             CHANNELS, SAMPLE_RATE);

    /* ---- 公共系统初始化 (W5500 需要, UART 不需要 LWIP 但也无副作用) ---- */
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    /* ---- W5500 有线网口 (SPI 40MHz, DHCP, TCP server :8888) ---- */
    eth_w5500_init();

    /* 先起伺服任务 (不依赖 UART/Codec), 保证上电就能验证电机硬件 */
    stepper_init();
    s_angle_mutex = xSemaphoreCreateMutex();
    assert(s_angle_mutex);
    xTaskCreatePinnedToCore(servo_task, "servo", 3072, NULL, 5, &s_servo_task_h, 0);

    /* ES7210: I2S + I2C + codec */
    s_cap.i2s = es7210_i2s_init();
    s_cap.codec = es7210_codec_init(s_cap.i2s);

    /* I2S2 输出 -> PCM5102A DAC -> OPA1637 (回环播放) */
    s_tx_chan = pcm5102_i2s_init();
    s_play_q = xQueueCreate(PLAY_BUF_FRAMES, sizeof(int16_t *));
    s_play_free_q = xQueueCreate(PLAY_BUF_FRAMES, sizeof(int16_t *));
    assert(s_play_q && s_play_free_q);
    for (int i = 0; i < PLAY_BUF_FRAMES; i++) {
        int16_t *b = s_play_buf[i];
        xQueueSend(s_play_free_q, &b, 0);
    }

    /* 帧池 (UART 和 TCP 两条链路共享) */
    s_free_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    s_full_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    assert(s_free_q && s_full_q);
    for (int i = 0; i < POOL_FRAMES; i++) {
        uint8_t *f = s_pool[i];
        xQueueSend(s_free_q, &f, 0);
    }

    /* UART0 (数据口, 板载 CH343P) — 必须在采集启动前就绪 */
    uart_init();

    xTaskCreatePinnedToCore(capture_task, "mic_cap", 4096, NULL, 10, NULL, 1);
    xTaskCreatePinnedToCore(playback_task, "i2s2_play", 4096, NULL, 9, NULL, 1);
    xTaskCreatePinnedToCore(uart_stream_task, "uart_tx", 6144, NULL, 8, NULL, 1);
    xTaskCreatePinnedToCore(tcp_server_task, "tcp_tx", 6144, NULL, 7, NULL, 1);

    ESP_LOGI(TAG, "采集 / I2S2播放 / UART推流 / W5500 TCP / 伺服定位 任务已启动");

    vTaskDelete(NULL);
}

void app_main(void)
{
    xTaskCreate(app_task, "app_init", 8192, NULL, 5, NULL);
}
