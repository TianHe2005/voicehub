/**
 * @file board_config.h
 * @brief ESP32-P4 底板引脚集中配置
 *
 * 实物: 启明云端 WT9932P4C61-TINY (模组 WT01P461-S1, P4 + ESP32-C61)
 *
 * 约束 (来自板级资料):
 *   - 板载 C61 SDIO 占用 GPIO14~19, C61 复位为 GPIO13 (勿用)
 *   - USB Serial/JTAG = J9 = COM37, GPIO24/25
 *   - BOOT=IO35 / RESET 键; IO0 为摄像头 PWDN/RESET
 *   - 板载 I2C (IO7/IO8) 只走到 MIPI DSI/CSI FPC, 未引出到排针
 *   - IO2 未引出到排针
 *
 * 可用排针:
 *   J3 = IO3,4,5,6,9,10,11,20,21,22,23
 *   J4 = IO50,49,48,47,46,45,44,43,39,36,34,31,29,28,27,26,30,32,33,35,37,38,40,41,42
 *
 * 下面引脚全部取自 J3/J4, 按此接线即可。
 */
#pragma once

/* ===================== ES7210 4MIC (I2C + I2S TDM 输入) ===================== */
#define BOARD_I2C_SDA_IO        (9)      /* J3 */
#define BOARD_I2C_SCL_IO        (10)     /* J3 */
#define BOARD_ES7210_I2C_ADDR   (0x82)   /* esp_codec_dev 用的 8 位地址 (7 位=0x41) */

#define BOARD_MIC_MCLK_IO       (20)     /* J3 */
#define BOARD_MIC_BCLK_IO       (21)     /* J3 */
#define BOARD_MIC_WS_IO         (22)     /* J3 */
#define BOARD_MIC_DIN_IO        (23)     /* J3 */

/* ===================== PCM5102A DAC (I2S STD 输出) =====================
 * PCM5102A 3 线模式: SCK_SEL/FMT/DEMP/FLT 接地, 内部 PLL 从 BCK 恢复主时钟
 */
#define BOARD_DAC_BCLK_IO       (32)     /* J4 */
#define BOARD_DAC_WS_IO         (33)     /* J4 */
#define BOARD_DAC_DOUT_IO       (48)     /* J4 */
#define BOARD_DAC_XSMT_IO       (26)     /* J4, 软静音, 高=输出; 硬件直连 3.3V 时设为 -1 */

/* ===================== 28BYJ-48 + ULN2003 步进电机 ===================== */
#define BOARD_STEPPER_IN1_IO    (3)      /* J3 */
#define BOARD_STEPPER_IN2_IO    (4)      /* J3 */
#define BOARD_STEPPER_IN3_IO    (5)      /* J3 */
#define BOARD_STEPPER_IN4_IO    (6)      /* J3 */
