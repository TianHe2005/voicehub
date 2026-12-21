/**
 * @file es7210_dual.h
 * @brief ESP32-S3 双 ES7210 共享时钟采集
 *
 * I2S0 主机产生 MCLK/BCK/WS, I2S1 从机经 GPIO matrix 复用同一组时钟 pad,
 * 两片 ES7210 的 TDM 4slot 数据分别从两根 DIN 同步进入两个 I2S 控制器。
 */
#pragma once

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include "driver/i2s_tdm.h"
#include "esp_codec_dev.h"
#include "board_config.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    i2s_chan_handle_t      rx[BSP_CHIPS];    /* [0]=主机I2S0/A片, [1]=从机I2S1/B片 */
    esp_codec_dev_handle_t codec[BSP_CHIPS];
} es7210_dual_t;

/**
 * @brief 初始化 I2C + 双 I2S + 双 ES7210 (内部含总线扫描/重试, 失败 abort)
 */
void es7210_dual_init(es7210_dual_t *dev);

/**
 * @brief 同步阻塞读取一帧 (两片各 BSP_CHIP_CHANNELS x n_per_ch 交错 int32)
 *        24bit ADC 在 I2S TDM 中按 32bit 对齐返回, 低 24 位有效
 *
 * @param raw_a  A 片原始 TDM slot 顺序 [s0..s3, s0..s3, ...], 长度 n_per_ch*4, int32
 * @param raw_b  B 片原始 TDM slot 顺序
 * @return true=两路均完整读取; false=任一路 I2S 读失败(缓冲已清零)
 */
bool es7210_dual_read(es7210_dual_t *dev, int32_t *raw_a, int32_t *raw_b,
                      size_t n_per_ch);

#ifdef __cplusplus
}
#endif
