/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file es7210_dual.c
 * @brief ESP32-S3 双 ES7210 (共享 MCLK/BCK/WS) TDM 同步采集 (16bit USB 版)
 *
 * 时钟方案:
 *   I2S0 = 主机, 输出 MCLK/BCK/WS, 接 ES7210-A, DIN0 收 A 的 SDIN
 *   I2S1 = 从机, 不输出时钟; BCK/WS 在 GPIO 配置里指向与主机相同的 pad,
 *          经 GPIO matrix "一线双用" (I2S0 驱动 pad, I2S1 从 pad 读输入),
 *          DIN1 收 ES7210-B 的 SDIN。两片 ES7210 的 MCLK/SCLK/LRCK 同名脚并联。
 *
 *   初始化两路通道后, 显式把 BCK/WS pad 恢复为 INPUT_OUTPUT, 避免从机
 *   gpio 配置把主机输出使能关掉。
 *
 * 寄存器强制配置 (0x12/0x13/0x14/0x15) 沿用旧 S3 工程已调通结论, 两片都要写。
 * 必须按 4 通道打开 codec, 保持 TDM 4 slot 全收 (B 片 slot3 未接, 数据丢弃)。
 *
 * 与 WiFi 版区别: 采样位深固定 16bit, 读回缓冲用 int16_t, 以便走 USB FS 带宽。
 */
#include <string.h>
#include <stdint.h>
#include <stdbool.h>
#include <assert.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "driver/i2s_tdm.h"
#include "driver/i2c_master.h"
#include "driver/gpio.h"
#include "esp_rom_gpio.h"
#include "soc/gpio_sig_map.h"
#include "soc/gpio_reg.h"     /* 寄存器级诊断用 */
#include "esp_codec_dev_defaults.h"
#include "esp_codec_dev.h"

#include "board_config.h"
#include "es7210_dual.h"

_Static_assert(BSP_BITS == 16, "USB 版固定 16bit, 24bit 会超出 USB FS 虚拟串口带宽");

/* I2S1 输入信号索引 (不同 IDF/芯片头文件命名风格不同, 做一层兼容)
 * ESP32-S3: I2S1I_BCK_IN_IDX=31, I2S1I_WS_IN_IDX=32 (已核对 esp-idf v5.5) */
#if defined(I2S1I_BCK_IN_IDX)
#define I2S1_BCK_IN_SIG     I2S1I_BCK_IN_IDX
#define I2S1_WS_IN_SIG      I2S1I_WS_IN_IDX
#elif defined(I2S1_I_BCK_IN_IDX)
#define I2S1_BCK_IN_SIG     I2S1_I_BCK_IN_IDX
#define I2S1_WS_IN_SIG      I2S1_I_WS_IN_IDX
#else
#error "找不到 I2S1 BCK/WS 输入信号索引, 请查 soc/gpio_sig_map.h 里的实际宏名"
#endif

/* I2S1 时钟是否与 I2S0 共享同一物理 pad (一线双用) */
#define I2S_CLK_PAD_SHARED    (BSP_I2S1_BCK_IO == BSP_I2S0_BCK_IO && \
                               BSP_I2S1_WS_IO  == BSP_I2S0_WS_IO)

static const char *TAG = "es7210_dual";

/* ---- 一次性时钟诊断: 判断 MCLK/BCK/WS 是否真正出现在 pad 上, 及矩阵/使能寄存器状态 ---- */
static bool pin_toggling(int gpio)
{
    bool hi = false, lo = false;
    for (int i = 0; i < 128; i++) {
        if (gpio_get_level(gpio)) hi = true;
        else                      lo = true;
    }
    return hi && lo;
}

static void clk_pad_diag(void)
{
#if I2S_CLK_PAD_SHARED
    uint32_t en1 = REG_READ(GPIO_ENABLE1_REG);
    ESP_LOGW(TAG, "诊断: MCK翻转=%d BCK翻转=%d WS翻转=%d (1=pad上有时钟)",
             pin_toggling(BSP_I2S0_MCK_IO), pin_toggling(BSP_I2S0_BCK_IO),
             pin_toggling(BSP_I2S0_WS_IO));
    ESP_LOGW(TAG, "诊断: EN1=0x%08lX BCK输出使能=%ld WS输出使能=%ld",
             (unsigned long)en1,
             (en1 >> (BSP_I2S0_BCK_IO - 32)) & 1, (en1 >> (BSP_I2S0_WS_IO - 32)) & 1);
    ESP_LOGW(TAG, "诊断: BCK_OUT_SEL=0x%02lX(期望0x%02X) WS_OUT_SEL=0x%02lX(期望0x%02X)",
             REG_READ(GPIO_FUNC0_OUT_SEL_CFG_REG + 4 * BSP_I2S0_BCK_IO) & 0xFF, (uint32_t)I2S0I_BCK_OUT_IDX,
             REG_READ(GPIO_FUNC0_OUT_SEL_CFG_REG + 4 * BSP_I2S0_WS_IO) & 0xFF, (uint32_t)I2S0I_WS_OUT_IDX);
    ESP_LOGW(TAG, "诊断: 从机输入矩阵 BCK_IN=0x%02lX(期望0x%02X) WS_IN=0x%02lX(期望0x%02X)",
             REG_READ(GPIO_FUNC0_IN_SEL_CFG_REG + 4 * I2S1_BCK_IN_SIG) & 0xFF,
             (uint32_t)(BSP_I2S0_BCK_IO | GPIO_SIG0_IN_SEL),
             REG_READ(GPIO_FUNC0_IN_SEL_CFG_REG + 4 * I2S1_WS_IN_SIG) & 0xFF,
             (uint32_t)(BSP_I2S0_WS_IO | GPIO_SIG0_IN_SEL));
#endif
}

/* 让同一个 pad 同时: 由 I2S0 驱动输出时钟 + 被 I2S1 当输入回读 (一线双用)。
 * 严禁用 gpio_set_direction(INPUT_OUTPUT): 它内部走 gpio_output_enable(),
 * 而后者会调 gpio_hal_matrix_out_default() 把 func_out_sel 重置为
 * SIG_GPIO_OUT_IDX(256, 普通 GPIO 输出), 时钟输出矩阵因此被清空 —— 这是
 * 之前 BCK/WS 引脚上没有时钟的真正原因。正确做法是重挂输出信号 + 仅开输入缓冲。 */
static void clk_pad_share_setup(int gpio, int out_sig, int in_sig)
{
    esp_rom_gpio_connect_out_signal(gpio, out_sig, false, false); /* 输出矩阵 -> I2S0 时钟 */
    gpio_input_enable(gpio);                                      /* pad 输入缓冲使能 (不动输出矩阵) */
    esp_rom_gpio_connect_in_signal(gpio, in_sig, false);          /* 输入矩阵 -> I2S1 时钟输入 */
}

/* ===================== I2S ===================== */
static void i2s_channels_init(es7210_dual_t *dev)
{
    /* ---- I2S0 主机: 提供全系统时钟, DIN 接 A 片 ---- */
    ESP_LOGI(TAG, "创建 I2S0 (MASTER) TDM 4slot x %dbit @ %dHz",
             BSP_BITS, BSP_SAMPLE_RATE);
    i2s_chan_config_t mst_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    mst_cfg.dma_desc_num = 8;
    mst_cfg.dma_frame_num = 504;
    ESP_ERROR_CHECK(i2s_new_channel(&mst_cfg, NULL, &dev->rx[0]));

    i2s_tdm_slot_config_t slot_cfg = I2S_TDM_PHILIPS_SLOT_DEFAULT_CONFIG(
        I2S_DATA_BIT_WIDTH_16BIT,
        I2S_SLOT_MODE_STEREO,
        I2S_TDM_SLOT0 | I2S_TDM_SLOT1 | I2S_TDM_SLOT2 | I2S_TDM_SLOT3);
    slot_cfg.total_slot = 4;

    i2s_tdm_config_t mst_tdm = {
        .slot_cfg = slot_cfg,
        .clk_cfg = {
            .clk_src = I2S_CLK_SRC_DEFAULT,
            .sample_rate_hz = BSP_SAMPLE_RATE,
            .mclk_multiple = I2S_MCLK_MULTIPLE_256,
        },
        .gpio_cfg = {
            .mclk = BSP_I2S0_MCK_IO,
            .bclk = BSP_I2S0_BCK_IO,
            .ws   = BSP_I2S0_WS_IO,
            .dout = -1,
            .din  = BSP_I2S0_DIN_IO,
        },
    };
    ESP_ERROR_CHECK(i2s_channel_init_tdm_mode(dev->rx[0], &mst_tdm));

    /* ---- I2S1 从机: BCK/WS 复用主机 pad, DIN 接 B 片 ---- */
    ESP_LOGI(TAG, "创建 I2S1 (SLAVE)  复用 BCK=GPIO%d/WS=GPIO%d, DIN=GPIO%d",
             BSP_I2S1_BCK_IO, BSP_I2S1_WS_IO, BSP_I2S1_DIN_IO);
    i2s_chan_config_t slv_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_SLAVE);
    slv_cfg.dma_desc_num = 8;
    slv_cfg.dma_frame_num = 504;
    ESP_ERROR_CHECK(i2s_new_channel(&slv_cfg, NULL, &dev->rx[1]));

    i2s_tdm_config_t slv_tdm = {
        .slot_cfg = slot_cfg,
        .clk_cfg = {
            .clk_src = I2S_CLK_SRC_DEFAULT,   /* 从机不用, 占位 */
            .sample_rate_hz = BSP_SAMPLE_RATE,
            .mclk_multiple = I2S_MCLK_MULTIPLE_256,
        },
        .gpio_cfg = {
            .mclk = -1,                       /* MCLK 由主机 pad 直连 B 片 */
            .bclk = BSP_I2S1_BCK_IO,
            .ws   = BSP_I2S1_WS_IO,
            .dout = -1,
            .din  = BSP_I2S1_DIN_IO,
        },
    };
    ESP_ERROR_CHECK(i2s_channel_init_tdm_mode(dev->rx[1], &slv_tdm));

    /* 从机初始化会把 bclk/ws pad 设为输入-only, 从而关掉 I2S0 的输出使能。
     * 先把 pad 恢复双向 (保留输出驱动 + 允许输入回读)。
     * 注意: esp_codec_dev_open 之后可能再次触碰 pad, 所以下面
     * 在 es7210_dual_init() 末尾还会再执行一次。 */
#if I2S_CLK_PAD_SHARED
    clk_pad_share_setup(BSP_I2S0_BCK_IO, I2S0I_BCK_OUT_IDX, I2S1_BCK_IN_SIG);
    clk_pad_share_setup(BSP_I2S0_WS_IO,  I2S0I_WS_OUT_IDX,  I2S1_WS_IN_SIG);
#endif
}

/* ===================== I2C ===================== */
static void i2c_scan_bus(i2c_master_bus_handle_t bus)
{
    int found = 0;
    ESP_LOGI(TAG, "扫描 I2C 总线 (0x08~0x77) 寻找两片 ES7210 ...");
    for (uint8_t addr = 0x08; addr < 0x78; addr++) {
        if (i2c_master_probe(bus, addr, 30) == ESP_OK) {
            ESP_LOGI(TAG, "  I2C 设备 0x%02X (8位地址 0x%02X)", addr, addr << 1);
            found++;
        }
    }
    if (found) {
        ESP_LOGI(TAG, "I2C 扫描完成: %d 个设备应答", found);
    } else {
        ESP_LOGE(TAG, "I2C 扫描完成: 无设备应答! 检查供电/接线/上拉/AD0");
    }
}

static esp_err_t es7210_write_reg_direct(i2c_master_bus_handle_t bus,
                                         uint8_t addr8, uint8_t reg, uint8_t val)
{
    uint8_t addr7 = (addr8 >> 1) & 0x7F;
    i2c_master_dev_handle_t dev_h = NULL;
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = addr7,
        .scl_speed_hz = BSP_I2C_FREQ_HZ,
    };
    esp_err_t err = i2c_master_bus_add_device(bus, &dev_cfg, &dev_h);
    if (err != ESP_OK) return err;

    uint8_t write_buf[2] = {reg, val};
    err = i2c_master_transmit(dev_h, write_buf, 2, -1);
    i2c_master_bus_rm_device(dev_h);
    return err;
}

static esp_codec_dev_handle_t codec_open_one(i2c_master_bus_handle_t bus,
                                             i2s_chan_handle_t rx_chan,
                                             int i2s_port, uint8_t addr8,
                                             const char *tag)
{
    /* 驱动初始化前强制写寄存器 (两片都写, 沿用已调通值) */
    ESP_LOGI(TAG, "[%s] 强制写 ES7210 寄存器 @0x%02X ...", tag, addr8);
    ESP_ERROR_CHECK(es7210_write_reg_direct(bus, addr8, 0x12, 0x02)); /* TDM-X1 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(bus, addr8, 0x13, 0x03)); /* CH_NUM=4 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(bus, addr8, 0x14, 0x0F)); /* slot0-3 使能 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(bus, addr8, 0x15, 0x00));

    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = BSP_I2C_PORT,
        .addr = addr8,
        .bus_handle = bus,
    };
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);
    assert(ctrl_if);

    audio_codec_i2s_cfg_t i2s_cfg = {
        .port = i2s_port,
        .rx_handle = rx_chan,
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

    const audio_codec_if_t *iface = NULL;
    for (int i = 0; i < 5 && iface == NULL; i++) {
        iface = es7210_codec_new(&es7210_cfg);
        if (iface == NULL) {
            ESP_LOGE(TAG, "[%s] es7210_codec_new 失败 (%d/5), 0x%02X 无应答, 重试...",
                     tag, i + 1, addr8);
            vTaskDelay(pdMS_TO_TICKS(300));
        }
    }
    if (iface == NULL) {
        ESP_LOGE(TAG, "[%s] ES7210 初始化失败: 检查该芯片供电/AD0 地址/SDA-SCL", tag);
        abort();
    }
    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN,
        .codec_if = iface,
        .data_if = data_if,
    };
    esp_codec_dev_handle_t h = esp_codec_dev_new(&dev_cfg);
    assert(h);
    return h;
}

static void codec_enable(esp_codec_dev_handle_t h, const char *tag)
{
    /* 必须按 4 通道打开, 保持 TDM 4 slot 全收 */
    esp_codec_dev_sample_info_t sample_cfg = {
        .bits_per_sample = I2S_DATA_BIT_WIDTH_16BIT,
        .channel = BSP_CHIP_CHANNELS,
        .channel_mask = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 |
                        ES7210_SEL_MIC3 | ES7210_SEL_MIC4,
        .sample_rate = BSP_SAMPLE_RATE,
    };
    if (esp_codec_dev_open(h, &sample_cfg) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "[%s] esp_codec_dev_open 失败", tag);
        abort();
    }
    if (esp_codec_dev_set_in_gain(h, BSP_MIC_GAIN_DB) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "[%s] set input gain 失败", tag);
        abort();
    }
}

/* HPF 高通: 改完 codec open 之后手动写寄存器覆盖驱动默认
 * ES7210 每片两组 HPF (ADC12=MIC1/2, ADC34=MIC3/4), 二阶 IIR 系数写 HPF2/HPF1.
 * Mode 0: 0x2a/0x0a → ~70Hz (默认, 保留最多低频)
 * Mode 1: 0x1a/0x06 → ~150Hz (推荐, 砍风噪/桌震, 语音无感)
 * Mode 2: 0x10/0x04 → ~250Hz (强降噪) */
static void codec_set_hpf(i2c_master_bus_handle_t bus, uint8_t addr8, const char *tag)
{
    static const uint8_t hpf_tbl[][2] = {
        { 0x2a, 0x0a },   /* mode 0 ~70Hz */
        { 0x1a, 0x06 },   /* mode 1 ~150Hz */
        { 0x10, 0x04 },   /* mode 2 ~250Hz */
    };
    int mode = (BSP_HPF_MODE >= 0 && BSP_HPF_MODE <= 2) ? BSP_HPF_MODE : 1;
    uint8_t hpf2 = hpf_tbl[mode][0];
    uint8_t hpf1 = hpf_tbl[mode][1];

    /* 每片两组 HPF, 都写成同样的值 (驱动默认把 ADC12 与 ADC34 组的值对调, 意义不大, 统一) */
    ESP_ERROR_CHECK(es7210_write_reg_direct(bus, addr8, 0x23, hpf2));   /* ADC12_HPF2 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(bus, addr8, 0x22, hpf1));   /* ADC12_HPF1 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(bus, addr8, 0x20, hpf2));   /* ADC34_HPF2 */
    ESP_ERROR_CHECK(es7210_write_reg_direct(bus, addr8, 0x21, hpf1));   /* ADC34_HPF1 */
    ESP_LOGI(TAG, "[%s] HPF mode %d (~%dHz): HPF2=0x%02X HPF1=0x%02X",
             tag, mode, mode == 0 ? 70 : mode == 1 ? 150 : 250, hpf2, hpf1);
}

/* ===================== 对外接口 ===================== */
void es7210_dual_init(es7210_dual_t *dev)
{
    memset(dev, 0, sizeof(*dev));

    /* 1. 双 I2S 通道 (先不 enable), 并恢复共享 pad 双向 */
    i2s_channels_init(dev);

    /* 2. I2C 总线 (两片共用) */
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
    i2c_scan_bus(bus);

    /* 3. 创建两片 codec 设备对象 (此时时钟尚未起振, 与旧 S3 流程一致) */
    dev->codec[0] = codec_open_one(bus, dev->rx[0], 0, BSP_ES7210_ADDR_A, "A");
    dev->codec[1] = codec_open_one(bus, dev->rx[1], 1, BSP_ES7210_ADDR_B, "B");

    /* 4. 先打开 A (主机通道使能 -> MCLK/BCK/WS 起振), 再打开 B (从机) */
    codec_enable(dev->codec[0], "A");
    codec_enable(dev->codec[1], "B");

    /* 5. HPF 高通滤波覆盖驱动默认, 抑制风噪/桌震/低频噪声 */
    codec_set_hpf(bus, BSP_ES7210_ADDR_A, "A");
    codec_set_hpf(bus, BSP_ES7210_ADDR_B, "B");

    /* 6. 两路 codec open 之后, esp_codec_dev 内部可能再次 reconfig I2S 通道,
     *    把共享 pad 又改回输入-only。这里做最终兜底:
     *    a) pad 恢复 INPUT_OUTPUT (I2S0 继续驱动, I2S1 可以回读)
     *    b) 显式重挂 I2S1 的 BCK/WS 输入矩阵, 确保从机一定能收到时钟 */
#if I2S_CLK_PAD_SHARED
    clk_pad_share_setup(BSP_I2S0_BCK_IO, I2S0I_BCK_OUT_IDX, I2S1_BCK_IN_SIG);
    clk_pad_share_setup(BSP_I2S0_WS_IO,  I2S0I_WS_OUT_IDX,  I2S1_WS_IN_SIG);
    ESP_LOGI(TAG, "共享时钟 pad 最终配置: BCK=GPIO%d, WS=GPIO%d (输出矩阵重挂 + 输入矩阵重挂)",
             BSP_I2S0_BCK_IO, BSP_I2S0_WS_IO);
    vTaskDelay(pdMS_TO_TICKS(50));      /* 等时钟稳定后再采样 */
    clk_pad_diag();
#endif

    ESP_LOGI(TAG, "双 ES7210 就绪: A@0x%02X + B@0x%02X, %dHz/%dbit/每片4slot, 共享时钟",
             BSP_ES7210_ADDR_A, BSP_ES7210_ADDR_B, BSP_SAMPLE_RATE, BSP_BITS);
}

static bool buf_all_byte(const void *p, size_t n, uint8_t v)
{
    const uint8_t *b = (const uint8_t *)p;
    for (size_t i = 0; i < n; i++) {
        if (b[i] != v) return false;
    }
    return true;
}

bool es7210_dual_read(es7210_dual_t *dev, int16_t *raw_a, int16_t *raw_b,
                      size_t n_per_ch)
{
    size_t want = n_per_ch * BSP_CHIP_CHANNELS * sizeof(int16_t);
    size_t got_a = 0, got_b = 0;
    esp_err_t e0 = i2s_channel_read(dev->rx[0], raw_a, want, &got_a,
                                    pdMS_TO_TICKS(1000));
    esp_err_t e1 = i2s_channel_read(dev->rx[1], raw_b, want, &got_b,
                                    pdMS_TO_TICKS(1000));
    bool ok = (e0 == ESP_OK && got_a == want && e1 == ESP_OK && got_b == want);
    if (!ok) {
        static bool err_detail_done = false;
        if (!err_detail_done) {   /* 只在首次失败时打印精确错误码, 便于区分超时/未使能 */
            err_detail_done = true;
            ESP_LOGE(TAG, "首帧读失败细节: A err=%s got=%u/%u | B err=%s got=%u/%u",
                     esp_err_to_name(e0), (unsigned)got_a, (unsigned)want,
                     esp_err_to_name(e1), (unsigned)got_b, (unsigned)want);
        }
        if (e0 != ESP_OK || got_a != want) {
            if (e0 == ESP_ERR_TIMEOUT) {
                ESP_LOGW(TAG, "I2S0(A) 读超时: 未收到 BCK/WS —— 查主机时钟输出路径");
            } else {
                ESP_LOGW(TAG, "I2S0(A) 读: %s (%u/%u 字节)", esp_err_to_name(e0),
                         (unsigned)got_a, (unsigned)want);
            }
            memset(raw_a, 0, want);
        }
        if (e1 != ESP_OK || got_b != want) {
            if (e1 == ESP_ERR_TIMEOUT) {
                ESP_LOGW(TAG, "I2S1(B) 读超时: 从机未收到 BCK/WS —— 一线双用未生效? "
                              "见 board_config.h 外部跳线回退方案");
            } else {
                ESP_LOGW(TAG, "I2S1(B) 读: %s (%u/%u 字节)", esp_err_to_name(e1),
                         (unsigned)got_b, (unsigned)want);
            }
            memset(raw_b, 0, want);
        }
    } else {
        /* 数据通路到位了但内容异常 —— 两种典型特征与不同根因对应 */
        static int diag = 0;
        if (diag < 10) {
            if (buf_all_byte(raw_a, want, 0x00)) {
                ESP_LOGW(TAG, "I2S0(A) 全零: A片 SDIN 未输出数据 (查A片 0x12~0x15/供电/MCLK)");
                diag++;
            } else if (buf_all_byte(raw_a, want, 0xFF)) {
                ESP_LOGW(TAG, "I2S0(A) 全0xFF: A片掉线特征");
                diag++;
            }
            if (buf_all_byte(raw_b, want, 0x00)) {
                ESP_LOGW(TAG, "I2S1(B) 全零: B片 SDIN 未输出数据 (查B片 0x12~0x15/供电/MCLK)");
                diag++;
            } else if (buf_all_byte(raw_b, want, 0xFF)) {
                ESP_LOGW(TAG, "I2S1(B) 全0xFF: B片掉线特征");
                diag++;
            }
        }
    }
    return ok;
}
