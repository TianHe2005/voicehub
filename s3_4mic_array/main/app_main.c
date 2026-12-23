/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file app_main.c
 * @brief ESP32-S3 + 单片 ES7210 方形 4 麦阵列 (边长 25mm) — 板载定位 + 串口输出角度
 *
 *   核1: capture_task (prio 10) — I2S 读 + slot 重映射 + 写环形缓冲
 *   核0: loc_task    (prio  9) — 查节拍 → 跑 GCC-PHAT → 串口打印 DOA/SNR/conf
 *
 * 与旧 firmware(4 麦 WiFi 推流) 的区别:
 *   不组帧上传, 角度完全在板上算完 (算法对齐 server/core/localizer.py),
 *   串口打印格式与 s3_7mic_array 一致:
 *     DOA  123.4 SNR   6.2dB conf 0.42 time:00:01:23:456
 *
 * slot -> 逻辑通道: slot1/slot2 交叉 (slot1=MIC3, slot2=MIC2), 与参考工程一致
 */
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <assert.h>
#include <math.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_codec_dev.h"
#include "esp_codec_dev_defaults.h"
#include "driver/i2s_tdm.h"
#include "driver/i2c_master.h"

#include "board_config.h"
#include "localizer.h"

static const char *TAG = "s3_4mic";

#define DOA_PRINT_INTERVAL_MS   (250)   /* 串口打印节流: ~4 次/秒, 偏好慢速打印 */
#define DEAD_WARN_EVERY_FRAMES  (100)   /* 全 0xFFFF 帧连续出现多少次才告警 */
#define DOA_DEBUG_STAT          (1)     /* 1=每 2s 打一行 STAT 诊断, 稳定后改 0 */

static i2s_chan_handle_t         s_rx_chan;
static esp_codec_dev_handle_t    s_codec;

/* 采集缓冲 (静态分配): 一帧 = 1024 样本 x 4 通道 */
static int16_t s_rxbuf[BSP_CHANNELS * BSP_FRAME_SAMPLES];
static int16_t s_pcm[BSP_CHANNELS * BSP_FRAME_SAMPLES];

/* slot -> 逻辑通道重映射 (与 i2s_es7210_tdm 参考工程一致):
 * 硬件实际 slot1=MIC3, slot2=MIC2, 需要交叉
 *   ch0(MIC1) <- slot0   ch1(MIC2) <- slot2
 *   ch2(MIC3) <- slot1   ch3(MIC4) <- slot3 */
static void remap_frame(void)
{
    for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
        const int16_t *in = &s_rxbuf[n * BSP_CHANNELS];
        int16_t *o = &s_pcm[n * BSP_CHANNELS];
        o[0] = in[0];
        o[1] = in[2];
        o[2] = in[1];
        o[3] = in[3];
    }
}

/* ES7210 关键寄存器回读 (参考工程同款诊断, 用于确认驱动配置是否生效) */
static void es7210_reg_dump(void)
{
    static const int regs[] = { 0x00, 0x01, 0x02, 0x06, 0x07, 0x08, 0x0A, 0x0B,
                                0x11, 0x12, 0x13, 0x14, 0x15,
                                0x40, 0x41, 0x42, 0x43, 0x44, 0x45, 0x46, 0x4B, 0x4C };
    for (int i = 0; i < (int)(sizeof(regs) / sizeof(regs[0])); i++) {
        int v = 0;
        if (esp_codec_dev_read_reg(s_codec, regs[i], &v) == ESP_CODEC_DEV_OK) {
            ESP_LOGI(TAG, "ES7210 reg 0x%02X = 0x%02X", regs[i], v & 0xFF);
        } else {
            ESP_LOGE(TAG, "ES7210 reg 0x%02X read FAIL", regs[i]);
        }
    }
}

/* 把 esp_timer 微秒时间戳格式化成 HH:MM:SS:mmm (boot 以来的时间) */
static void fmt_time(char *buf, size_t buflen)
{
    int64_t ms = esp_timer_get_time() / 1000;
    int hh = (int)(ms / 3600000);
    int mm = (int)((ms % 3600000) / 60000);
    int ss = (int)((ms % 60000) / 1000);
    int ml = (int)(ms % 1000);
    snprintf(buf, buflen, "%02d:%02d:%02d:%03d", hh, mm, ss, ml);
}

/* ===================== I2S TDM (单芯片 4 slot) ===================== */
static void i2s_tdm_init(void)
{
    i2s_chan_config_t rx_conf = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_AUTO, I2S_ROLE_MASTER);
    rx_conf.dma_desc_num = 8;
    rx_conf.dma_frame_num = 504;
    ESP_ERROR_CHECK(i2s_new_channel(&rx_conf, NULL, &s_rx_chan));

    i2s_tdm_slot_config_t slot_cfg = I2S_TDM_PHILIPS_SLOT_DEFAULT_CONFIG(
        I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO,
        I2S_TDM_SLOT0 | I2S_TDM_SLOT1 | I2S_TDM_SLOT2 | I2S_TDM_SLOT3);
    slot_cfg.total_slot = 4;

    i2s_tdm_config_t tdm_conf = {
        .slot_cfg = slot_cfg,
        .clk_cfg = {
            .clk_src = I2S_CLK_SRC_DEFAULT,
            .sample_rate_hz = BSP_SAMPLE_RATE,
            .mclk_multiple = I2S_MCLK_MULTIPLE_256,
        },
        .gpio_cfg = {
            .mclk = BSP_I2S_MCK_IO,
            .bclk = BSP_I2S_BCK_IO,
            .ws   = BSP_I2S_WS_IO,
            .dout = -1,                 /* ES7210 只有 ADC */
            .din  = BSP_I2S_DIN_IO,
        },
    };
    ESP_ERROR_CHECK(i2s_channel_init_tdm_mode(s_rx_chan, &tdm_conf));
    ESP_LOGI(TAG, "I2S TDM: 4slot x %dbit @ %dHz (MCK=%d BCK=%d WS=%d DIN=%d)",
             BSP_BITS, BSP_SAMPLE_RATE, BSP_I2S_MCK_IO, BSP_I2S_BCK_IO,
             BSP_I2S_WS_IO, BSP_I2S_DIN_IO);
}

/* ===================== I2C + ES7210 ===================== */
static i2c_master_bus_handle_t i2c_init(void)
{
    i2c_master_bus_handle_t bus = NULL;
    i2c_master_bus_config_t bus_cfg = {
        .i2c_port = BSP_I2C_PORT,
        .sda_io_num = BSP_I2C_SDA_IO,
        .scl_io_num = BSP_I2C_SCL_IO,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,   /* 建议外部 4.7k 上拉 */
    };
    ESP_ERROR_CHECK(i2c_new_master_bus(&bus_cfg, &bus));
    return bus;
}

static void i2c_scan_bus(i2c_master_bus_handle_t bus)
{
    int found = 0;
    ESP_LOGI(TAG, "扫描 I2C 总线 (0x08~0x77) 寻找 ES7210 ...");
    for (uint8_t addr = 0x08; addr < 0x78; addr++) {
        if (i2c_master_probe(bus, addr, 30) == ESP_OK) {
            ESP_LOGI(TAG, "  I2C 设备 0x%02X (8位地址 0x%02X)", addr, addr << 1);
            found++;
        }
    }
    if (found) {
        ESP_LOGI(TAG, "I2C 扫描完成: %d 个设备应答", found);
    } else {
        ESP_LOGE(TAG, "I2C 扫描完成: 无设备应答! 检查 ES7210 供电/SDA-SCL/上拉");
    }
}

/* 直接在 I2C 总线上写/读 ES7210 寄存器 (绕过 esp_codec_dev 封装)
 * 0x12~0x15 是 TDM 模式 / 通道数 / slot 使能, 不写则 SDIN 输出全零 (旧板实测) */
static esp_err_t es7210_write_reg_direct(i2c_master_bus_handle_t bus, uint8_t reg, uint8_t val)
{
    i2c_master_dev_handle_t dev_h = NULL;
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = (BSP_ES7210_I2C_ADDR >> 1) & 0x7F,
        .scl_speed_hz = BSP_I2C_FREQ_HZ,
    };
    esp_err_t err = i2c_master_bus_add_device(bus, &dev_cfg, &dev_h);
    if (err != ESP_OK) return err;
    uint8_t buf[2] = { reg, val };
    err = i2c_master_transmit(dev_h, buf, 2, -1);
    i2c_master_bus_rm_device(dev_h);
    return err;
}

static int es7210_read_reg_direct(i2c_master_bus_handle_t bus, uint8_t reg)
{
    i2c_master_dev_handle_t dev_h = NULL;
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = (BSP_ES7210_I2C_ADDR >> 1) & 0x7F,
        .scl_speed_hz = BSP_I2C_FREQ_HZ,
    };
    if (i2c_master_bus_add_device(bus, &dev_cfg, &dev_h) != ESP_OK) return -1;
    uint8_t v = 0;
    esp_err_t err = i2c_master_transmit_receive(dev_h, &reg, 1, &v, 1, -1);
    i2c_master_bus_rm_device(dev_h);
    return (err == ESP_OK) ? (int)v : -1;
}

/* 启动自检: 逐个寄存器预设试探, 选出 4 个 slot 全部有数据的配置
 * 背景: 0x13=ADC_AUTOMUTE / 0x14=ADC34_MUTERANGE / 0x15=ADC12_MUTERANGE,
 *       写错会把 MIC3/MIC4 静音 (实测只剩 2 路有数据), 所以默认用驱动配置不额外写 */
typedef struct {
    const char *name;
    int         n;
    uint8_t     reg[4];
    uint8_t     val[4];
} slot_preset_t;

static const slot_preset_t s_slot_presets[] = {
    { "驱动默认(不写寄存器)",              0, {0},                              {0} },
    { "0x13/0x14/0x15=0 (关自动静音)",     3, {0x13, 0x14, 0x15, 0},            {0x00, 0x00, 0x00, 0} },
    { "0x12=2 + 0x13/0x14/0x15=0",         4, {0x12, 0x13, 0x14, 0x15},         {0x02, 0x00, 0x00, 0x00} },
    { "旧强制值 0x12=2 0x13=3 0x14=0F",    4, {0x12, 0x13, 0x14, 0x15},         {0x02, 0x03, 0x0F, 0x00} },
};

#define PROBE_FRAMES   (8)
#define PROBE_ALIVE_DB (-90.0f)

/* 两个 slot 之间的归一化相关 (判断是否其实是同一路数据) */
static float slot_corr(const int16_t *buf, int a, int b)
{
    double sab = 0.0, saa = 0.0, sbb = 0.0;
    for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
        double x = buf[n * BSP_CHANNELS + a];
        double y = buf[n * BSP_CHANNELS + b];
        sab += x * y;
        saa += x * x;
        sbb += y * y;
    }
    double d = sqrt(saa * sbb);
    return (d > 0.0) ? (float)(sab / d) : 0.0f;
}

static int probe_slots(i2c_master_bus_handle_t bus)
{
    const int n_presets = (int)(sizeof(s_slot_presets) / sizeof(s_slot_presets[0]));

    for (int p = 0; p < n_presets; p++) {
        const slot_preset_t *ps = &s_slot_presets[p];
        for (int i = 0; i < ps->n; i++) {
            ESP_ERROR_CHECK(es7210_write_reg_direct(bus, ps->reg[i], ps->val[i]));
        }
        vTaskDelay(pdMS_TO_TICKS(60));   /* 等 ADC 稳定 */

        ESP_LOGI(TAG, "PROBE[%d] %s -> 0x12=%d 0x13=%d 0x14=%d 0x15=%d",
                 p, ps->name,
                 es7210_read_reg_direct(bus, 0x12), es7210_read_reg_direct(bus, 0x13),
                 es7210_read_reg_direct(bus, 0x14), es7210_read_reg_direct(bus, 0x15));

        double e[4] = { 0.0, 0.0, 0.0, 0.0 };
        int got_frames = 0;
        for (int f = 0; f < PROBE_FRAMES; f++) {
            size_t got = 0;
            if (i2s_channel_read(s_rx_chan, s_rxbuf, sizeof(s_rxbuf), &got,
                                 pdMS_TO_TICKS(500)) != ESP_OK || got != sizeof(s_rxbuf)) {
                break;
            }
            got_frames++;
            for (int n = 0; n < BSP_FRAME_SAMPLES; n++) {
                for (int c = 0; c < BSP_CHANNELS; c++) {
                    double v = s_rxbuf[n * BSP_CHANNELS + c] / 32768.0;
                    e[c] += v * v;
                }
            }
        }

        float db[4];
        int alive = 0;
        for (int c = 0; c < BSP_CHANNELS; c++) {
            db[c] = 10.0f * log10f((float)(e[c] / (PROBE_FRAMES * BSP_FRAME_SAMPLES)) + 1e-12f);
            if (db[c] > PROBE_ALIVE_DB) alive++;
        }

        ESP_LOGI(TAG, "PROBE[%d] %s frames=%d alive=%d slot=%.0f/%.0f/%.0f/%.0f "
                      "corr01=%.2f corr02=%.2f corr03=%.2f",
                 p, ps->name, got_frames, alive, db[0], db[1], db[2], db[3],
                 slot_corr(s_rxbuf, 0, 1), slot_corr(s_rxbuf, 0, 2), slot_corr(s_rxbuf, 0, 3));

        if (alive == BSP_CHANNELS) {
            ESP_LOGI(TAG, "PROBE: 选用预设[%d] %s", p, ps->name);
            return p;
        }
    }
    ESP_LOGW(TAG, "PROBE: 没有预设能让 4 个 slot 全部有数据, 沿用最后一个预设, 请看上面 slot 电平");
    return -1;
}

static void es7210_codec_init(i2c_master_bus_handle_t bus)
{
    /* 不在驱动之前写寄存器: es7210_open() 内部会 reset, 手写值会被清掉
     * (与 firmware-uart 一致), TDM/通道/采样率全部交给驱动配置 */
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = BSP_I2C_PORT,
        .addr = BSP_ES7210_I2C_ADDR,
        .bus_handle = bus,
    };
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);
    assert(ctrl_if);

    audio_codec_i2s_cfg_t i2s_cfg = {
        .port = 0,
        .rx_handle = s_rx_chan,
        .tx_handle = NULL,
    };
    const audio_codec_data_if_t *data_if = audio_codec_new_i2s_data(&i2s_cfg);
    assert(data_if);

    es7210_codec_cfg_t es7210_cfg = {
        .ctrl_if = ctrl_if,
        .master_mode = false,
        .mic_selected = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 |
                        ES7210_SEL_MIC3 | ES7210_SEL_MIC4,
        .mclk_src = ES7210_MCLK_FROM_PAD,
        .mclk_div = I2S_MCLK_MULTIPLE_256,
    };

    const audio_codec_if_t *es7210_if = NULL;
    for (int i = 0; i < 5 && es7210_if == NULL; i++) {
        es7210_if = es7210_codec_new(&es7210_cfg);
        if (es7210_if == NULL) {
            ESP_LOGE(TAG, "es7210_codec_new 失败 (%d/5), 8位地址 0x%02X 无应答, 重试...",
                     i + 1, BSP_ES7210_I2C_ADDR);
            vTaskDelay(pdMS_TO_TICKS(300));
        }
    }
    if (es7210_if == NULL) {
        ESP_LOGE(TAG, "ES7210 初始化失败: 检查供电(3.3V)/SDA%d-SCL%d/上拉电阻/地址",
                 BSP_I2C_SDA_IO, BSP_I2C_SCL_IO);
        abort();
    }

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN,
        .codec_if = es7210_if,
        .data_if = data_if,
    };
    s_codec = esp_codec_dev_new(&dev_cfg);
    assert(s_codec);

    /* 必须按 4 通道打开, 保持 TDM 4 slot 全收 (旧 4 麦板已调通结论) */
    esp_codec_dev_sample_info_t sample_cfg = {
        .bits_per_sample = I2S_DATA_BIT_WIDTH_16BIT,
        .channel = BSP_CHANNELS,
        .channel_mask = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 |
                        ES7210_SEL_MIC3 | ES7210_SEL_MIC4,
        .sample_rate = BSP_SAMPLE_RATE,
    };
    if (esp_codec_dev_open(s_codec, &sample_cfg) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "esp_codec_dev_open 失败");
        abort();
    }
    if (esp_codec_dev_set_in_gain(s_codec, BSP_MIC_GAIN_DB) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "set input gain 失败");
        abort();
    }

    ESP_LOGI(TAG, "ES7210 就绪: 0x%02X, 4ch x %dHz x %dbit, 增益 %ddB",
             BSP_ES7210_I2C_ADDR, BSP_SAMPLE_RATE, BSP_BITS, BSP_MIC_GAIN_DB);
}

static bool frame_all_dead(const int16_t *buf, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        if (buf[i] != (int16_t)0xFFFF) return false;
    }
    return true;
}

/* =====================================================
 * 采集任务 — 核1, 高频, 永不阻塞
 * 单帧循环: I2S 读 (~21ms) + remap (~1ms) + 写环形缓冲 (<1ms)
 * ===================================================== */
static void capture_task(void *arg)
{
    (void)arg;
    int dead_frames = 0;
    int read_err = 0;
    bool first = true;

    for (;;) {
        size_t bytes_read = 0;
        esp_err_t err = i2s_channel_read(s_rx_chan, s_rxbuf, sizeof(s_rxbuf),
                                         &bytes_read, pdMS_TO_TICKS(1000));
        if (err != ESP_OK || bytes_read != sizeof(s_rxbuf)) {
            if (read_err < 5) {
                ESP_LOGW(TAG, "i2s 读: %s (%d/%d 字节), 本帧零填充",
                         esp_err_to_name(err), (int)bytes_read, (int)sizeof(s_rxbuf));
                read_err++;
            }
            memset(s_rxbuf, 0, sizeof(s_rxbuf));
        }

        if (first) {
            first = false;
            ESP_LOGI(TAG, "首帧 slot[0..3]=%5d %5d %5d %5d",
                     s_rxbuf[0], s_rxbuf[1], s_rxbuf[2], s_rxbuf[3]);
        }

        /* 全 0xFFFF = ES7210 掉线特征, 定期 I2C ping 唤醒 */
        if (frame_all_dead(s_rxbuf, BSP_CHANNELS * BSP_FRAME_SAMPLES)) {
            if (++dead_frames >= DEAD_WARN_EVERY_FRAMES) {
                dead_frames = 0;
                int v = 0;
                if (esp_codec_dev_read_reg(s_codec, 0x00, &v) == ESP_CODEC_DEV_OK) {
                    ESP_LOGW(TAG, "数据全 0xFFFF -> I2C ping reg0x00=0x%02X", v & 0xFF);
                }
            }
        } else {
            dead_frames = 0;
        }

        remap_frame();
        localizer_push_frame(s_pcm);
    }
}

/* =====================================================
 * 定位任务 — 核0, 节拍驱动 (~12 次/秒解算), 串口按 250ms 节流打印
 * ===================================================== */
static void loc_task(void *arg)
{
    (void)arg;
    loc_result_t res;
    memset(&res, 0, sizeof(res));
    int64_t last_print_ms = 0;
    int64_t last_stat_ms = 0;
    int     eval_cnt = 0;

    for (;;) {
        if (localizer_need_eval()) {
            int64_t t0 = esp_timer_get_time();
            localizer_eval();
            int64_t cost_us = esp_timer_get_time() - t0;
            localizer_get_result(&res);
            eval_cnt++;

            int64_t now_ms = esp_timer_get_time() / 1000;
            if (res.vad_active &&
                now_ms - last_print_ms >= DOA_PRINT_INTERVAL_MS) {
                char ts[16];
                fmt_time(ts, sizeof(ts));
                ESP_LOGI(TAG, "DOA %6.1f SNR %5.1fdB conf %.2f time:%s",
                         res.az_deg, res.snr_db, res.confidence, ts);
                last_print_ms = now_ms;
            }

#if DOA_DEBUG_STAT
            /* 调试期 2s 一行: 看门狗/静音时也能确认解算在跑、四路电平是否正常 */
            if (now_ms - last_stat_ms >= 2000) {
                last_stat_ms = now_ms;
                ESP_LOGI(TAG, "STAT eval=%d cost=%dus E=%.1f N=%.1f SNR=%.1f "
                              "VAD=%d conf=%.2f prom=%.2f lag1=%d lag2=%d "
                              "L=%.0f/%.0f/%.0f/%.0f",
                         eval_cnt, (int)cost_us, res.energy_db, res.noise_db, res.snr_db,
                         res.vad_active, res.confidence, res.prominence,
                         res.tdoa_x, res.tdoa_y,
                         res.levels_db[0], res.levels_db[1],
                         res.levels_db[2], res.levels_db[3]);
            }
#endif
        }
        /* 必须让出至少 1 个 tick: CONFIG_FREERTOS_HZ=100 时 pdMS_TO_TICKS(2)=0,
         * 会造成本任务空转饿死 IDLE0 触发 task_wdt (实测) */
        vTaskDelay(1);
    }
}

static void app_task(void *arg)
{
    (void)arg;
    ESP_LOGI(TAG, "方形 4 麦板载定位: cap(核1,prio10) + loc(核0,prio9), NFFT 8192");

    i2s_tdm_init();
    i2c_master_bus_handle_t bus = i2c_init();
    i2c_scan_bus(bus);
    es7210_codec_init(bus);
    es7210_reg_dump();        /* 回读关键寄存器, 确认驱动配置生效 */
    probe_slots(bus);          /* 选出 4 个 slot 都有数据的寄存器配置 */
    localizer_init();

    xTaskCreatePinnedToCore(capture_task, "cap", 8192,  NULL, 10, NULL, 1);
    xTaskCreatePinnedToCore(loc_task,     "loc", 16384, NULL,  9, NULL, 0);

    ESP_LOGI(TAG, "采集 + 定位双任务已启动");
    vTaskDelete(NULL);
}

void app_main(void)
{
    xTaskCreate(app_task, "app_init", 8192, NULL, 5, NULL);
}
