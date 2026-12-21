/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file mic_stream.c
 * @brief ES7210 4MIC 同步采集 + WiFi STA + TCP 实时上传给上位机
 *
 * 数据链路:
 *   ES7210(TDM 4slot, 48kHz/16bit) -> I2S DMA -> 去交错(slot映射修正) -> 组帧
 *   -> 帧池队列 -> TCP 任务 send() -> 上位机 (tools/tcp_mic_recv.py)
 *
 * TCP 协议 (帧头与旧串口协议一致, 小端):
 *   [22字节帧头][PCM数据] 逐帧连续发送, 上位机按 magic 同步
 *   帧头:
 *     offset 0  uint32 magic        = 0x31445541 ("AUD1")
 *     offset 4  uint32 seq          帧序号, 每帧+1 (上位机检测丢帧, 新连接复位为0)
 *     offset 8  uint32 ts_ms        开机以来的毫秒时间戳 (采集时刻)
 *     offset 12 uint16 sample_rate  采样率 (48000)
 *     offset 14 uint8  channels     通道数 (4)
 *     offset 15 uint8  bits         位深 (16)
 *     offset 16 uint16 payload_len  本帧 PCM 字节数 (8192)
 *     offset 18 uint16 flags        bit0=帧数据有效 (1=正常, 0=I2S读失败/无效帧)
 *     offset 20 uint16 hdr_len      帧头长度=22 (前向兼容, 上位机按此跳过)
 *   PCM 为逐样本交错: [s0ch0, s0ch1, s0ch2, s0ch3, s1ch0, ...], 与 WAV 交织一致。
 *   通道顺序: ch0=MIC1(slot0), ch1=MIC2(slot2), ch2=MIC3(slot1), ch3=MIC4(slot3)
 *   (硬件 slot1/slot2 与 MIC2/MIC3 交叉, 已在读数时修正, 上传即 MIC1..4 顺序)
 *
 * 数据量: 4ch x 48kHz x 16bit = 384KB/s ≈ 3.1Mbps, WiFi TCP 可承载, 不降采样。
 *
 * 连接方式: 固件为 TCP 服务器, 上位机主动连接 (IP 见串口日志 "Got IP:")。
 * 同一时刻只服务一个上位机; 断开后回到监听状态等待下一次连接。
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
#include "freertos/event_groups.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "nvs_flash.h"
#include "lwip/sockets.h"
#include "driver/i2s_tdm.h"
#include "driver/i2s_std.h"
#include "driver/i2c_master.h"
#include "driver/gpio.h"
#include "esp_heap_caps.h"
#include "esp_codec_dev_defaults.h"
#include "esp_codec_dev.h"
#include "stepper_28byj48.h"

/* ---- 条件编译: WiFi vs W5500 Ethernet ---- */
#if defined(CONFIG_USE_W5500_ETH)
#include "esp_eth.h"
#include "driver/spi_master.h"
#else
#include "esp_wifi.h"
#endif

static const char *TAG = "mic_stream";

/* ===================== 网络配置 (WiFi / W5500 二选一) ===================== */
#if defined(CONFIG_USE_W5500_ETH)
/* ---- W5500 SPI-Ethernet 引脚 ----
 *   SCLK     -> GPIO18
 *   MISO     -> GPIO17
 *   MOSI     -> GPIO16
 *   SCS      -> GPIO21
 *   RST_L    -> GPIO38
 *   INT_L    -> GPIO37
 *   GND      -> GND
 *   VCC_MCU  -> 3.3V
 * GPIO16 原本就是空的 (PCM5102 XSMT 用的是 GPIO3 FMT 脚), 不冲突。
 */
#define ETH_SCLK_IO     (18)
#define ETH_MISO_IO     (17)
#define ETH_MOSI_IO     (16)
#define ETH_CS_IO       (21)
#define ETH_RST_IO      (38)
#define ETH_INT_IO      (37)
#define ETH_SPI_HOST    SPI2_HOST
#define ETH_SPI_FREQ_HZ (40 * 1000 * 1000)   /* 40MHz SPI, 承载 3.1Mbps 音频绰绰有余 */
#else
/* ---- WiFi STA ---- */
#define WIFI_SSID     "vivo X500 Pro Max"
#define WIFI_PASS     "ghz200501"
#endif

#define TCP_PORT      (8888)           /* TCP 服务器端口, 上位机连此端口 */
#define SND_TIMEOUT_S (10)             /* TCP 发送超时(秒), 超时视为上位机断开 */

/* ===================== 板级引脚(ESP32-S3, 与旧版一致) ===================== */
#define I2C_SDA_IO      (1)
#define I2C_SCL_IO      (2)
#define I2S_MCK_IO      (42)
#define I2S_BCK_IO      (40)
#define I2S_WS_IO       (39)
#define I2S_DI_IO       (15)
#define ES7210_I2C_ADDR (0x82)  /* esp_codec_dev 用的 8 位地址 (7位=0x41) */

/* ===================== I2S2 输出 -> PCM5102A DAC -> OPA1637 引脚 =====================
 * PCM5102A 接线 (3线 I2S 模式, 内部 PLL 从 BCK 恢复主时钟, 无需外部 MCK):
 *   PCM5102A BCK   <- GPIO5
 *   PCM5102A LRCK  <- GPIO6
 *   PCM5102A DIN   <- GPIO7
 *   PCM5102A XSMT  <- GPIO16  (软静音, 低有效; 拉高使能输出, 也可直接接 3.3V)
 *   PCM5102A SCK_SEL -> GND   (选择内部 PLL, 不需要外部 SCK/MCK)
 *   PCM5102A FMT   -> GND     (I2S 飞利浦格式)
 *   PCM5102A DEMP  -> GND
 *   PCM5102A FLT   -> GND
 *   PCM5102A VIN   -> 3.3V, GND -> GND
 *   PCM5102A LOUT/ROUT -> OPA1637 同相输入, OPA1637 输出接喇叭/耳机
 * 注意: GPIO0/3/45/46 为 strapping 脚, GPIO27~32 为 Flash 脚, 已避开。
 */
#define I2S2_NUM        (I2S_NUM_1)   /* ESP32-S3 只有 I2S0/I2S1, 采集用 I2S0, 输出用 I2S1 */
#define I2S2_BCK_IO     (5)
#define I2S2_WS_IO      (6)
#define I2S2_DOUT_IO    (7)
#define PCM5102_XSMT_IO (16)   /* 软静音控制脚, -1 表示不控制(硬件已接 3.3V) */

/* ===================== 采集/流配置 ===================== */
#define SAMPLE_RATE     (48000)
#define FRAME_SAMPLES   (1024)  /* 每帧每通道样本数: 48kHz 下 21.33ms */
#define CHANNELS        (4)
#define MIC_GAIN_DB     (42)
#define POOL_FRAMES     (10)    /* 发送帧池深度, 兜底网络抖动约 213ms */

/* ===================== I2S2 播放配置 ===================== */
/* 立体声 16bit @ 48kHz, 与采集同采样率, 回环 MIC1->L, MIC2->R */
#define PLAY_CHANS      (2)
#define PLAY_BITS       (16)
#define PLAY_BUF_FRAMES (4)     /* 播放缓冲帧数, 约 85ms, 防抖 */

/* ===================== 帧格式 ===================== */
#define STREAM_MAGIC    0x31445541UL  /* "AUD1" */
#define STREAM_FLAGS_VALID 0x0001
#define HDR_LEN         (22)
#define PAYLOAD_BYTES   (FRAME_SAMPLES * CHANNELS * 2)   /* 8192 */
#define FRAME_BYTES     (HDR_LEN + PAYLOAD_BYTES)        /* 8214 */

/* ===================== 下行控制协议 (服务器 -> ESP32) =====================
 * 同一条 TCP socket, 服务器在 PCM 帧间隙下发控制帧。
 * 帧头 magic 不同 (0x4C525443 = "CTRL") 便于区分。
 *
 * 控制帧 (小端, 固定 12 字节, packed):
 *   offset 0  uint32 magic      = 0x4C525443
 *   offset 4  uint8  cmd        命令码
 *   offset 5  uint8  flags      (保留)
 *   offset 6  uint16 reserved   = 0
 *   offset 8  float  angle_deg  目标角度 (度)
 */
#define CTRL_MAGIC      0x4C525443UL  /* "CTRL" */
#define CTRL_LEN        (12)

typedef enum {
    CTRL_CMD_SET_ANGLE = 0x01,   /* 设置目标角度 */
    CTRL_CMD_STOP      = 0x02,   /* 立即停止电机 */
    CTRL_CMD_HOME      = 0x03,   /* 回零 (转到 0 度绝对位置) */
} ctrl_cmd_t;

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint8_t  cmd;
    uint8_t  flags;
    uint16_t reserved;
    float    angle_deg;
} ctrl_frame_t;

/* ---- 全局目标角度 (servo_task 消费) ---- */
static SemaphoreHandle_t s_angle_mutex;       /* 保护 s_target_angle 写读 */
static volatile float s_target_angle = 0.0f;   /* 目标绝对角度 (度, 0~360) */
static volatile bool  s_target_updated = false;  /* 新指令到达标志 */
static volatile float s_cur_angle = 0.0f;      /* 电机当前绝对角度 (度, 累积) */
static volatile bool  s_force_stop = false;    /* 立即停止标志 */
static TaskHandle_t   s_servo_task_h = NULL;   /* 用于新指令到达时立刻唤醒 servo_task */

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
/* 帧池: 采集任务从 free_q 取帧填数据, TCP 任务发送后归还 */
static uint8_t s_pool[POOL_FRAMES][FRAME_BYTES];   /* ~82KB 静态分配 */
static QueueHandle_t s_free_q;
static QueueHandle_t s_full_q;

static int16_t s_rxbuf[CHANNELS * FRAME_SAMPLES];  /* I2S 原始交错读缓冲 */

static volatile bool s_client_on;   /* 上位机已连接, 采集任务据此组帧 */
static uint32_t s_seq;              /* TCP 任务发送前覆写, 会话内单调递增 */
static uint32_t s_sent_frames;
static uint32_t s_drop_frames;
static uint64_t s_sent_bytes;

typedef struct {
    i2s_chan_handle_t i2s;
    esp_codec_dev_handle_t codec;
} capture_ctx_t;
static capture_ctx_t s_cap;

/* ---- I2S2 输出 (PCM5102A) ---- */
static i2s_chan_handle_t s_tx_chan;                      /* I2S2 TX 通道 */
static QueueHandle_t s_play_q;                            /* 采集任务 -> 播放任务 的 stereo PCM 块队列 */
static QueueHandle_t s_play_free_q;                       /* 播放任务 -> 采集任务 的空缓冲队列 */
static int16_t s_play_buf[PLAY_BUF_FRAMES][FRAME_SAMPLES * PLAY_CHANS];

/* ===================== 网络事件标志 (WiFi / W5500 共用) ===================== */
#define WIFI_CONNECTED_BIT BIT0   /* 复用位名, 两边 set 的语义都是 "TCP 栈 ready" */
static EventGroupHandle_t s_wifi_ev;

#if defined(CONFIG_USE_W5500_ETH)

/* ===================== W5500 SPI-Ethernet ===================== */
static esp_eth_handle_t s_eth_handle = NULL;
static esp_netif_t *s_eth_netif = NULL;

static void eth_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == ETH_EVENT) {
        switch (id) {
        case ETH_EVENT_START:
            ESP_LOGI(TAG, "W5500 ETH started");
            break;
        case ETH_EVENT_STOP:
            xEventGroupClearBits(s_wifi_ev, WIFI_CONNECTED_BIT);
            ESP_LOGW(TAG, "W5500 ETH stopped");
            break;
        default:
            break;
        }
    } else if (base == IP_EVENT && id == IP_EVENT_ETH_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "W5500 Got IP: " IPSTR "  <- 上位机连 :%d",
                 IP2STR(&ev->ip_info.ip), TCP_PORT);
        xEventGroupSetBits(s_wifi_ev, WIFI_CONNECTED_BIT);
    }
}

static void eth_w5500_init(void)
{
    /* SPI 主机总线 */
    const spi_bus_config_t buscfg = {
        .mosi_io_num   = ETH_MOSI_IO,
        .miso_io_num   = ETH_MISO_IO,
        .sclk_io_num   = ETH_SCLK_IO,
        .quadwp_io_num = -1,
        .quadhd_io_num = -1,
        .max_transfer_sz = 1600,   /* MTU 1500 + 余量 */
    };
    ESP_ERROR_CHECK(spi_bus_initialize(ETH_SPI_HOST, &buscfg, SPI_DMA_CH_AUTO));

    /* MAC / PHY 配置 (W5500 phy_addr 固定 1) */
    eth_mac_config_t mac_cfg = ETH_MAC_DEFAULT_CONFIG();
    mac_cfg.rx_task_stack_size = 2048;
    eth_phy_config_t phy_cfg = ETH_PHY_DEFAULT_CONFIG();
    phy_cfg.spi_cs_io_addr = ETH_CS_IO;
    phy_cfg.int_gpio_num   = ETH_INT_IO;
    phy_cfg.reset_gpio_num = ETH_RST_IO;
    phy_cfg.phy_addr       = 1;
    /* SPI 时钟默认 10MHz, W5500 上限 80MHz, 40MHz 可在 SPI host 层调 */

    ESP_ERROR_CHECK(esp_eth_driver_install(&mac_cfg, &phy_cfg, &s_eth_handle));

    /* esp_netif + 胶水 + DHCP client */
    esp_netif_config_t netif_cfg = ESP_NETIF_DEFAULT_ETH();
    s_eth_netif = esp_netif_new(&netif_cfg);
    assert(s_eth_netif);
    esp_eth_netif_glue_handle_t glue = esp_eth_new_netif_glue(s_eth_handle);
    assert(glue);
    ESP_ERROR_CHECK(esp_netif_attach(s_eth_netif, glue));
    esp_netif_set_hostname(s_eth_netif, "voice-s3");

    /* 事件 */
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        ETH_EVENT, ESP_EVENT_ANY_ID, &eth_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        IP_EVENT, IP_EVENT_ETH_GOT_IP, &eth_event_handler, NULL, NULL));

    ESP_ERROR_CHECK(esp_eth_start(s_eth_handle));
    ESP_LOGI(TAG, "W5500 启动中, 等待 DHCP (最多 15s)...");
    if (!(xEventGroupWaitBits(s_wifi_ev, WIFI_CONNECTED_BIT,
                              pdFALSE, pdTRUE, pdMS_TO_TICKS(15000)) & WIFI_CONNECTED_BIT)) {
        ESP_LOGW(TAG, "W5500 15s 没拿到 IP: 检查网线/路由器 DHCP/板载 LINKLED");
    }
}

#else  /* !CONFIG_USE_W5500_ETH: WiFi STA */

/* ===================== WiFi STA ===================== */

/* 断连原因 -> 可读说明 */
static const char *wifi_reason_str(uint8_t reason)
{
    switch (reason) {
    case WIFI_REASON_AUTH_EXPIRE:              return "认证过期";
    case WIFI_REASON_ASSOC_EXPIRE:             return "关联过期";
    case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT:   return "4次握手超时(密码或加密方式不匹配)";
    case WIFI_REASON_GROUP_KEY_UPDATE_TIMEOUT: return "组密钥更新超时";
    case WIFI_REASON_BEACON_TIMEOUT:           return "信标丢失(信号弱/干扰/AP省电)";
    case WIFI_REASON_NO_AP_FOUND:              return "找不到AP(热点关闭/非2.4G/信号太弱)";
    case WIFI_REASON_AUTH_FAIL:                return "认证失败(密码错误)";
    case WIFI_REASON_ASSOC_FAIL:               return "关联失败(AP拒绝/连接数已满)";
    case WIFI_REASON_HANDSHAKE_TIMEOUT:        return "握手超时";
    case WIFI_REASON_CONNECTION_FAIL:          return "连接失败";
    case WIFI_REASON_ROAMING:                  return "漫游切换";
    default:                                   return "其它";
    }
}

static esp_timer_handle_t s_wifi_reconn_timer;
static int s_wifi_retry = 0;

static void wifi_reconn_timer_cb(void *arg)
{
    (void)arg;
    esp_wifi_connect();
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)data;
        uint8_t reason = d ? d->reason : 0;
        xEventGroupClearBits(s_wifi_ev, WIFI_CONNECTED_BIT);
        s_wifi_retry++;
        uint32_t backoff_ms = 500;
        for (int i = 1; i < s_wifi_retry && backoff_ms < 5000; i++) backoff_ms *= 2;
        if (backoff_ms > 5000) backoff_ms = 5000;
        ESP_LOGW(TAG, "WiFi 断开: reason=%d (%s), 第 %d 次重连, %u ms 后重试",
                 reason, wifi_reason_str(reason), s_wifi_retry, (unsigned)backoff_ms);
        esp_timer_stop(s_wifi_reconn_timer);
        esp_timer_start_once(s_wifi_reconn_timer, (uint64_t)backoff_ms * 1000);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "Got IP: " IPSTR "  <- 上位机请连接此地址, 端口 %d",
                 IP2STR(&ev->ip_info.ip), TCP_PORT);
        s_wifi_retry = 0;
        esp_timer_stop(s_wifi_reconn_timer);
        xEventGroupSetBits(s_wifi_ev, WIFI_CONNECTED_BIT);
    }
}

static void wifi_sta_init(void)
{
    const esp_timer_create_args_t targs = {
        .callback = wifi_reconn_timer_cb,
        .name = "wifi_reconn",
    };
    ESP_ERROR_CHECK(esp_timer_create(&targs, &s_wifi_reconn_timer));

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
            .threshold.authmode = WIFI_AUTH_WPA2_PSK,
            .pmf_cfg = { .capable = true, .required = false },
        },
    };
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_cfg));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));

    ESP_LOGI(TAG, "Connecting to WiFi SSID:%s ...", WIFI_SSID);
    while (!(xEventGroupWaitBits(s_wifi_ev, WIFI_CONNECTED_BIT,
                                 pdFALSE, pdTRUE, pdMS_TO_TICKS(10000)) & WIFI_CONNECTED_BIT)) {
        ESP_LOGW(TAG, "WiFi 未连上, 继续等待... (请检查 SSID/密码/信号)");
    }
}

#endif  /* CONFIG_USE_W5500_ETH */

/* ===================== I2S / ES7210 初始化(沿用旧版已调通配置) ===================== */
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
            .dout = -1,  /* ES7210 只有 ADC */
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
        ESP_LOGE(TAG, "I2C scan done: NO device responded! 请检查: "
                 "1)ES7210 供电(3.3V) 2)SDA/SCL 接线 3)芯片是否虚焊");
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
        /* 内部上拉兜底, 建议外部 4.7k 上拉 */
        .flags.enable_internal_pullup = true,
    };
    ESP_ERROR_CHECK(i2c_new_master_bus(&i2c_mst_cfg, &i2c_bus_handle));
    i2c_scan_bus(i2c_bus_handle);

    /* ===== 驱动初始化前强制配置 ES7210 寄存器 (沿用旧版调通值) ===== */
    ESP_LOGI(TAG, "强制配置 ES7210 寄存器（绕过驱动封装）...");
    ESP_ERROR_CHECK(es7210_write_reg_direct(i2c_bus_handle, 0x12, 0x02)); /* TDM-X1 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(i2c_bus_handle, 0x13, 0x03)); /* CH_NUM=4 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(i2c_bus_handle, 0x14, 0x0F)); /* slot0-slot3 使能 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(i2c_bus_handle, 0x15, 0x00));
    ESP_LOGI(TAG, "ES7210 强制配置完成");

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
        ESP_LOGE(TAG, "  1. ES7210 VDD 是否 3.3V 供电(万用表量)");
        ESP_LOGE(TAG, "  2. SDA=GPIO%d / SCL=GPIO%d 接线是否正确, 建议外部 4.7k 上拉",
                 I2C_SDA_IO, I2C_SCL_IO);
        ESP_LOGE(TAG, "  3. 若 I2C 扫描到其他地址, 修改 mic_stream.c 的 ES7210_I2C_ADDR 后重编译");
        abort();
    }

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN,
        .codec_if = es7210_if,
        .data_if = data_if,
    };
    esp_codec_dev_handle_t codec_handle = esp_codec_dev_new(&dev_cfg);
    assert(codec_handle);

    /* 必须按 4 通道打开保持 TDM 4 slot 全收 (沿用旧版结论) */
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

/* ===================== I2S2 输出 -> PCM5102A ===================== */
/* 初始化 I2S2 为标准 I2S (飞利浦) 主机 TX, 立体声 16bit @ SAMPLE_RATE
 * PCM5102A 用 3 线模式 (无 MCK), 内部 PLL 从 BCK 恢复主时钟。
 */
static i2s_chan_handle_t pcm5102_i2s_init(void)
{
    i2s_chan_handle_t tx_chan = NULL;
    ESP_LOGI(TAG, "Create I2S%d transmit channel (STD) -> PCM5102A", I2S2_NUM);
    i2s_chan_config_t tx_conf = I2S_CHANNEL_DEFAULT_CONFIG(I2S2_NUM, I2S_ROLE_MASTER);
    tx_conf.dma_desc_num = 6;
    tx_conf.dma_frame_num = 240;   /* 48kHz x 240 = 5ms 每 DMA 帧 */
    ESP_ERROR_CHECK(i2s_new_channel(&tx_conf, &tx_chan, NULL));

    i2s_std_config_t std_conf = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(
                        I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = -1,               /* PCM5102A 3线模式, 不需要 MCK */
            .bclk = I2S2_BCK_IO,
            .ws   = I2S2_WS_IO,
            .dout = I2S2_DOUT_IO,
            .din  = -1,
        },
    };
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(tx_chan, &std_conf));
    ESP_LOGI(TAG, "I2S%d STD TX: stereo 16bit @ %dHz, BCK=%d WS=%d DOUT=%d",
             I2S2_NUM, SAMPLE_RATE, I2S2_BCK_IO, I2S2_WS_IO, I2S2_DOUT_IO);
    return tx_chan;
}

/* PCM5102A 软静音控制: XSMT 拉高使能输出, 拉低静音
 * 若硬件已把 XSMT 接 3.3V, 把 PCM5102_XSMT_IO 设为 -1 跳过。
 */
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

/* ===================== I2S2 正弦波自检 ===================== */
/* 生成 1kHz 立体声正弦波直接写到 I2S2 TX, 验证 PCM5102A + 功放通路
 * 烧录后如果能听到正弦音, 说明 I2S2 输出通路正常;
 * 如果听不到, 优先检查:
 *   1) PCM5102A SCK_SEL 是否接 GND (3线模式, mclk=-1)
 *   2) GPIO5=BCK GPIO6=LRCK GPIO7=DIN 接线是否正确
 *   3) PCM5102A VIN 是否 3.3V 供电
 *   4) 功放信号输入是否接对 (PCM5102A LOUT/ROUT -> OPA1637 -> 功放)
 */
static void play_sine_test(void)
{
    ESP_LOGI(TAG, "====== I2S2 正弦波自检: 1kHz, 持续 3 秒 ======");
    const float freq = 1000.0f;
    const float amp  = 0.6f;
    const int   test_ms    = 3000;
    const int   block_ms   = 100;
    const int   block_samples = SAMPLE_RATE * block_ms / 1000;   /* 4800 */
    const int   block_bytes   = block_samples * PLAY_CHANS * sizeof(int16_t);

    int16_t *sine_buf = heap_caps_malloc(block_bytes, MALLOC_CAP_DMA);
    if (!sine_buf) {
        ESP_LOGE(TAG, "sine test: malloc failed");
        return;
    }

    for (int i = 0; i < block_samples; i++) {
        float t = (float)i / (float)SAMPLE_RATE;
        float s = sinf(2.0f * 3.14159265f * freq * t);
        int16_t v = (int16_t)(s * amp * 32767.0f);
        sine_buf[i * PLAY_CHANS + 0] = v;   /* L */
        sine_buf[i * PLAY_CHANS + 1] = v;   /* R */
    }

    size_t written = 0;
    for (int i = 0; i < test_ms / block_ms; i++) {
        ESP_ERROR_CHECK(i2s_channel_write(s_tx_chan, sine_buf,
                                          block_bytes, &written,
                                          pdMS_TO_TICKS(500)));
    }
    free(sine_buf);
    ESP_LOGI(TAG, "====== 正弦波自检结束, 进入 MIC 回环模式 ======");
}

/* 播放任务: 先播 3 秒正弦波自检, 再切回采集回环 (MIC1->L, MIC2->R)
 * 队列空时写静音 (0), 保证 I2S 时钟持续输出, PCM5102A 不丢锁。
 */
static void playback_task(void *arg)
{
    (void)arg;
    int16_t *block = NULL;
    const int block_samples = FRAME_SAMPLES * PLAY_CHANS;
    const int block_bytes = block_samples * sizeof(int16_t);

    /* 先解除 PCM5102A 静音, 再 enable I2S */
    pcm5102_xsmt_set(true);
    ESP_ERROR_CHECK(i2s_channel_enable(s_tx_chan));

    /* 开机先播放 1kHz 正弦波, 验证 I2S2->PCM5102A->功放 通路 */
    play_sine_test();

    ESP_LOGI(TAG, "I2S2 playback task started (loopback MIC1->L, MIC2->R)");

    for (;;) {
        if (xQueueReceive(s_play_q, &block, pdMS_TO_TICKS(50)) == pdTRUE) {
            size_t written = 0;
            i2s_channel_write(s_tx_chan, block, block_bytes, &written, portMAX_DELAY);
            (void)written;
            xQueueSend(s_play_free_q, &block, 0);   /* 播完归还 */
        } else {
            /* 无新数据: 输出静音, 维持 I2S 时钟 */
            static int16_t silence[FRAME_SAMPLES * PLAY_CHANS];
            memset(silence, 0, sizeof(silence));
            size_t written = 0;
            i2s_channel_write(s_tx_chan, silence, sizeof(silence), &written, portMAX_DELAY);
        }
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

/* 解析并处理收到的下行控制帧 */
static void handle_ctrl_frame(const ctrl_frame_t *f)
{
    if (f->magic != CTRL_MAGIC) return;

    if (xSemaphoreTake(s_angle_mutex, pdMS_TO_TICKS(10)) != pdTRUE) return;

    bool wake = true;
    switch (f->cmd) {
    case CTRL_CMD_SET_ANGLE: {
        float a = f->angle_deg;
        while (a < 0.0f)   a += 360.0f;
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

    /* 立刻唤醒 servo_task, 不用等它的 1 秒兜底超时 */
    if (wake && s_servo_task_h) {
        xTaskNotifyGive(s_servo_task_h);
    }
}

/* 尝试从 socket 读若干下行控制帧 (非阻塞或短超时) */
static void recv_ctrl(int sock)
{
    static uint8_t s_rxbuf_ctrl[256];
    int n = recv(sock, s_rxbuf_ctrl, sizeof(s_rxbuf_ctrl), 0);
    if (n <= 0) return;   /* 超时/无数据/断开, 正常情况 (无下行指令) */

    /* 按字节流扫描 CTRL magic, 对齐后处理 */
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

        /* 读超时 10ms: 每帧发送后快速 recv 下行指令, 不阻塞推流 */
        struct timeval rtv = { .tv_sec = 0, .tv_usec = 10000 };
        setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &rtv, sizeof(rtv));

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
                 inet_ntoa(src_addr.sin_addr), CHANNELS, SAMPLE_RATE, FRAME_BYTES);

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

            /* 尝试接收下行控制帧 (10ms 超时, 正常情况无数据直接返回) */
            recv_ctrl(sock);

            int64_t now = esp_timer_get_time();
            if (now - t_stat >= 5000000LL) {
                t_stat = now;
                ESP_LOGI(TAG, "流统计: 已发 %lu 帧 / %lu KB, 采集丢帧 %lu",
                         (unsigned long)s_sent_frames,
                         (unsigned long)(s_sent_bytes / 1024),
                         (unsigned long)s_drop_frames);
            }
        }

        s_client_on = false;
        close(sock);
        ESP_LOGI(TAG, "上位机已断开, 等待下一次连接...");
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
            /* 首帧原始槽位抽查, 便于确认接线/格式 */
            ESP_LOGI(TAG, "RAW buf[0..7]=0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X 0x%04X",
                     (uint16_t)s_rxbuf[0], (uint16_t)s_rxbuf[1], (uint16_t)s_rxbuf[2],
                     (uint16_t)s_rxbuf[3], (uint16_t)s_rxbuf[4], (uint16_t)s_rxbuf[5],
                     (uint16_t)s_rxbuf[6], (uint16_t)s_rxbuf[7]);
        }

        /* 全 0xFFFF 检测: ES7210 掉线特征, 定期 I2C ping 唤醒 */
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

        /* ===== I2S2 回环播放: MIC1(slot0)->L, MIC2(slot2)->R, 持续输出便于硬件调试 ===== */
        {
            int16_t *blk = NULL;
            if (xQueueReceive(s_play_free_q, &blk, 0) == pdTRUE) {
                for (int n = 0; n < FRAME_SAMPLES; n++) {
                    const int16_t *in = &s_rxbuf[n * CHANNELS];
                    blk[n * PLAY_CHANS + 0] = in[0];  /* L = slot0 = MIC1 */
                    blk[n * PLAY_CHANS + 1] = in[2];  /* R = slot2 = MIC2 */
                }
                xQueueSend(s_play_q, &blk, 0);
            }
            /* 取不到空缓冲说明播放任务来不及消费, 丢本帧不阻塞采集 */
        }

        /* 无上位机连接: 只读 I2S 维持 DMA 不溢出, 不组帧 */
        if (!s_client_on) {
            continue;
        }

        uint8_t *frame = NULL;
        if (xQueueReceive(s_free_q, &frame, 0) != pdTRUE) {
            s_drop_frames++;  /* 帧池满: 网络发送慢, 丢整帧保实时 */
            continue;
        }

        /* 逐样本去交错 + 硬件映射修正: 输出通道 MIC1..4 = slot0, slot2, slot1, slot3 */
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
        h->seq         = 0;  /* 由 TCP 任务在发送前覆写, 避免跨任务竞态 */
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

/* ===================== 伺服定位任务: 监听目标角度, 驱动步进电机 =====================
 * 从服务器收到 CTRL SET_ANGLE 后, 计算最短路径方向, 逐步走到目标角度。
 * 电机转动期间收到新指令会立即中断并转向新目标 (通过 s_force_stop 协同)。
 *
 * 角度约定:
 *   0~360 度顺时针, 0 度 = 初始化时电机所在位置 (假设为"正前方")。
 *   机械安装时注意初始朝向对准期望的 0 度方向。
 */

/* 计算从 from 到 to 的最短有符号角度差 (-180 ~ +180)
 * 正值 = from 顺时针到 to, 负值 = from 逆时针到 to
 */
static float angle_diff(float from, float to)
{
    float d = to - from;
    while (d > 180.0f)  d -= 360.0f;
    while (d < -180.0f) d += 360.0f;
    return d;
}

#define STEPPER_DEG_PER_STEP   (360.0f / STEPPER_STEPS_PER_REV)  /* ≈ 0.0879° */
/* 速度参数: 28BYJ-48 不能一步到位全速, 必须加减速, 否则直接丢步(原地抖)。
 * 巡航 1000us/步 = 4096 步/圈 ≈ 4.1 秒/圈 (原来 3ms/步要 12.3 秒)。
 * 若带负载出现丢步/异响/嗡嗡不转, 把 STEP_US_CRUISE 调到 1500~2000。
 */
#define STEP_US_CRUISE         (1000)   /* 巡航每步延时 us */
#define STEP_US_START          (3000)   /* 起步/收尾每步延时 us */
#define STEP_ACCEL_STEPS       (250)    /* 加/减速区步数, 越大越平顺 */
#define STEP_SLEW_US           (50)     /* 每步允许的速度变化量, 防重定向时突变丢步 */
#define SERVO_TOLERANCE_DEG    (0.5f)   /* 到达目标的容差 */

static uint32_t s_step_us = STEP_US_START;   /* 当前步进延时, 跨指令保持以便连续跟踪 */

/* 计算下一步的延时 (us): 前/后 STEP_ACCEL_STEPS 步线性加减速, 中段全速。
 * 用全局 s_step_us 做斜率限制, 连续重定向时可以接着当前速度继续加速, 不会每次从 3ms 重来。
 */
static uint32_t servo_step_delay_us(int32_t step, int32_t total)
{
    int32_t accel = STEP_ACCEL_STEPS;
    if (accel * 2 > total) accel = total / 2;   /* 短距离全程斜坡 */
    if (accel < 1) accel = 1;

    int32_t remain = total - step;                    /* 剩余步数 */
    int32_t ramp = (step < remain) ? step : remain;   /* 离起点/终点较近的一侧 */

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

    /* ---- 开机自检: 正转 1 圈再停 ----
     * 服务器没启动/没连接时用户也能立刻验证硬件通路 (GPIO+ULN2003+28BYJ-48+5V供电)。
     * 如果电机转了, 说明硬件 OK, 问题在下行控制链路;
     * 如果电机不转, 优先检查 5V 供电 / ULN2003 IN1~IN4 接线 / 共地 / 相序。
     *
     * 先等 WiFi 关联完成再动电机 (最多等 10 秒):
     * 电机启动瞬间电流约 240mA, 和 WiFi 关联同时抢 5V 电源与 CPU0,
     * 容易把刚连上的 WiFi 拽掉, 表现为"一上电就反复断连"。
     * 若 WiFi 一直连不上, 10 秒超时后也照常自检, 保证硬件可验证。
     */
    xEventGroupWaitBits(s_wifi_ev, WIFI_CONNECTED_BIT, pdFALSE, pdTRUE,
                        pdMS_TO_TICKS(10000));
    vTaskDelay(pdMS_TO_TICKS(1000));
    ESP_LOGI(TAG, "====== 28BYJ-48 开机自检: 正转 1 圈 =====");
    stepper_rotate(360.0f, 3);   /* 4096 步 x 3ms ≈ 12.3 秒转一圈 (慢速, 便于肉眼确认) */
    stepper_stop();
    ESP_LOGI(TAG, "====== 自检完成, 进入伺服等待模式 (等服务器下发角度) =====");

    /* 伺服循环: 无指令时阻塞等通知, CPU 全让给 WiFi/音频任务 */
    bool stop_logged = false;
    for (;;) {
        bool do_move = false;
        float target = 0.0f;
        bool force_stop = false;

        /* 非阻塞 take: 保护共享变量读, 不阻塞调度 */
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
            /* 等新指令通知唤醒, 避免每 20ms 刷一次日志 */
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
            continue;
        }

        if (!do_move) {
            /* idle: 阻塞等新指令通知 (最长 1 秒兜底)。
             * 用通知而不是固定 vTaskDelay(1000): 新角度到达时立刻唤醒,
             * 反应延迟从"最多 1 秒"降到"毫秒级"。
             */
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
            continue;
        }
        stop_logged = false;

        /* 计算当前角度 -> 目标角度 的最短带符号差 */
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

        /* 逐步执行: 按加/减速曲线给延时, 每 10 步检查一次新指令/STOP */
        int32_t step = 0;
        while (step < abs_steps) {
            stepper_dir_t step_dir = (delta > 0) ? STEPPER_DIR_CW : STEPPER_DIR_CCW;
            stepper_step_us(1, step_dir, servo_step_delay_us(step, abs_steps));
            step++;

            /* 更新当前累计角度 (以 360 为模循环) */
            float inc = (delta > 0) ? STEPPER_DEG_PER_STEP : -STEPPER_DEG_PER_STEP;
            s_cur_angle = fmodf(s_cur_angle + inc + 360.0f, 360.0f);

            /* 检查是否被中断: 每 10 步一次 (跟踪新角度更跟手),
             * 每 200 步让出一次 CPU, 避免饿死 IDLE0 触发 watchdog。
             */
            bool check_now = (step >= abs_steps) || (step % 10 == 0);
            if (check_now && xSemaphoreTake(s_angle_mutex, 0) == pdTRUE) {
                if (s_force_stop) {
                    xSemaphoreGive(s_angle_mutex);
                    stepper_stop();
                    s_step_us = STEP_US_START;   /* 停转后下次重新加速 */
                    ESP_LOGI(TAG, "SERVO: interrupted by STOP @ %.1f deg", s_cur_angle);
                    break;
                }
                if (s_target_updated) {
                    xSemaphoreGive(s_angle_mutex);
                    ESP_LOGI(TAG, "SERVO: new target queued @ %.1f deg", s_cur_angle);
                    break;   /* 保留当前速度, 接着加速, 连续跟踪不卡顿 */
                }
                xSemaphoreGive(s_angle_mutex);
                if (step % 200 == 0) {
                    vTaskDelay(1);   /* 每 200 步让出 1 tick 给 IDLE0, 不拖慢巡航 */
                }
            }
        }

        if (step >= abs_steps) {
            s_step_us = STEP_US_START;   /* 到位停转, 下次从头加速 */
        }
    }
}

/* ===================== 入口 ===================== */
static void app_task(void *arg)
{
    (void)arg;
#if defined(CONFIG_USE_W5500_ETH)
    ESP_LOGI(TAG, "ES7210 4MIC -> W5500 ETH TCP 推流 (%dch x %dHz x 16bit, 不降采样)",
             CHANNELS, SAMPLE_RATE);
#else
    ESP_LOGI(TAG, "ES7210 4MIC -> WiFi TCP 推流 (%dch x %dHz x 16bit, 不降采样)",
             CHANNELS, SAMPLE_RATE);
#endif

    /* ---- 公共系统初始化 (WiFi / W5500 共用) ----
     * 这些必须在网络 init 之前, 顺序不能乱 (esp_netif_init -> event_loop_create_default)。
     */
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    /* ---- 步进电机 28BYJ-48 + ULN2003 (伺服定位) ----
     * 必须先起伺服任务: 后面的网络 init 是阻塞等待联网的无限循环,
     * 电机自检就永远跑不到。
     * 伺服任务里会先等网络连上 (最多 10 秒) 再自检, 避免电机电流与联网互相干扰。
     */
    stepper_init();
    s_wifi_ev = xEventGroupCreate();
    s_angle_mutex = xSemaphoreCreateMutex();
    assert(s_wifi_ev && s_angle_mutex);
    xTaskCreatePinnedToCore(servo_task, "servo", 3072, NULL, 5, &s_servo_task_h, 0);

    /* ---- 网络 init (二选一) ---- */
#if defined(CONFIG_USE_W5500_ETH)
    eth_w5500_init();
#else
    wifi_sta_init();
#endif

    s_cap.i2s = es7210_i2s_init();
    s_cap.codec = es7210_codec_init(s_cap.i2s);

    /* ---- I2S2 输出 -> PCM5102A DAC -> OPA1637 ---- */
    s_tx_chan = pcm5102_i2s_init();
    s_play_q = xQueueCreate(PLAY_BUF_FRAMES, sizeof(int16_t *));
    s_play_free_q = xQueueCreate(PLAY_BUF_FRAMES, sizeof(int16_t *));
    assert(s_play_q && s_play_free_q);
    for (int i = 0; i < PLAY_BUF_FRAMES; i++) {
        int16_t *b = s_play_buf[i];
        xQueueSend(s_play_free_q, &b, 0);
    }

    s_free_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    s_full_q = xQueueCreate(POOL_FRAMES, sizeof(uint8_t *));
    assert(s_free_q && s_full_q);
    for (int i = 0; i < POOL_FRAMES; i++) {
        uint8_t *f = s_pool[i];
        xQueueSend(s_free_q, &f, 0);
    }

    xTaskCreatePinnedToCore(capture_task, "mic_cap", 4096, NULL, 10, NULL, 1);
    xTaskCreatePinnedToCore(playback_task, "i2s2_play", 4096, NULL, 9, NULL, 1);
    xTaskCreatePinnedToCore(tcp_server_task, "tcp_send", 6144, NULL, 8, NULL, 1);

    /* ---- 步进电机已在 app_task 开头启动 (不依赖 WiFi), 此处仅记录 ---- */
    ESP_LOGI(TAG, "采集 / I2S2播放 / TCP / 伺服定位 任务已启动");

    vTaskDelete(NULL);
}

void app_main(void)
{
    /* WiFi + 编解码初始化栈开销较大, 用独立任务跑, 不依赖 main task 栈配置 */
    xTaskCreate(app_task, "app_init", 8192, NULL, 5, NULL);
}
