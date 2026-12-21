/**
 * @file board_config.h
 * @brief ESP32-P4 + 双 ES7210 6+1 圆形麦克风阵列 板级配置
 *
 * ============ 硬件拓扑 ============
 *
 *   ESP32-P4
 *     I2S0 (MASTER) ──MCLK──┬──────────► ES7210-A MCLK
 *                    ──BCK──┼──────────► ES7210-A SCLK   (两片共同时钟)
 *                    ──WS ──┼──────────► ES7210-A LRCK
 *                           └──────────► ES7210-B MCLK/SCLK/LRCK (同名脚并联)
 *     DIN0 (GPIO19) ◄────────────────── ES7210-A SDIN
 *     I2S1 (SLAVE)  BCK/WS 经 GPIO matrix 复用同一组 pad (见下)
 *     DIN1 (GPIO18) ◄────────────────── ES7210-B SDIN
 *
 *     I2C0 SDA/SCL ───────────────────► 两片 ES7210 (同总线, 靠地址区分)
 *
 * ============ I2C 地址 ============
 *   ES7210 7 位地址由 AD0 脚选择:
 *     ES7210-A: AD0 拉高/悬空 -> 0x41 (8位 0x82, 与旧 S3 工程一致)
 *     ES7210-B: AD0 接地      -> 0x40 (8位 0x80)
 *
 * ============ 麦克风通道映射 (6+1 圆阵) ============
 *   环形 6 麦按 60° 均匀排布, 第 7 麦在圆心:
 *
 *                 MIC4(180°)
 *          MIC3(120°)   MIC5(240°)
 *                 MIC7(圆心)
 *          MIC2(60°)    MIC6(300°)
 *                 MIC1(0°)
 *
 *   对置对 (TDOA 轴, 全部在同一片芯片内部 -> 片间固定相位差不影响定位):
 *     轴 0°   : MIC1(0°)   vs MIC4(180°)   都在 ES7210-A
 *     轴 60°  : MIC2(60°)  vs MIC5(240°)   都在 ES7210-B
 *     轴 120° : MIC3(120°) vs MIC6(300°)   都在 ES7210-A
 *
 *   ES7210-A slot: slot0=MIC1(0°) slot1=MIC3(120°) slot2=MIC4(180°) slot3=MIC6(300°)
 *   ES7210-B slot: slot0=MIC2(60°) slot1=MIC5(240°) slot2=MIC7(中心) slot3=未接(忽略)
 *
 *   固件逻辑通道顺序(0..6): MIC1,MIC2,MIC3,MIC4,MIC5,MIC6,MIC7
 */
#pragma once

/* ===================== I2C (两片 ES7210 共用) ===================== */
/* TODO: 按实际 P4 板子接线修改 */
#define BSP_I2C_SDA_IO          (8)
#define BSP_I2C_SCL_IO          (9)
#define BSP_I2C_PORT            (0)
#define BSP_I2C_FREQ_HZ         (100000)

/* ===================== I2S / ES7210 引脚 =====================
 * 注意: ESP32-P4 的 GPIO24~31 一般用于 SPI Flash/PSRAM, 不要分配!
 *       下面默认脚位均在 8~22 安全区间 (按实际板子改)。
 */
/* I2S0 主机: 输出 MCLK/BCK/WS, 收 ES7210-A 数据 */
#define BSP_I2S0_MCK_IO         (22)    /* 同时接到两片 ES7210 的 MCLK */
#define BSP_I2S0_BCK_IO         (21)    /* 同时接到两片 ES7210 的 SCLK, 也作为 I2S1 从机时钟输入 */
#define BSP_I2S0_WS_IO          (20)    /* 同时接到两片 ES7210 的 LRCK, 也作为 I2S1 从机帧同步输入 */
#define BSP_I2S0_DIN_IO         (19)    /* ES7210-A SDIN */

/* I2S1 从机: 不输出时钟 (BCK/WS 复用上面 21/20 pad), 只收 ES7210-B 数据 */
#define BSP_I2S1_DIN_IO         (18)    /* ES7210-B SDIN */

/* I2S1 从机时钟输入来源:
 * 默认 = 与主机同 pad (21/20), 经 GPIO matrix "一线双用", 硬件零跳线。
 * 若一线双用在你的板子上不生效 (I2S1 读超时), 用两根杜邦线把
 *   GPIO21 -- 短到 --> 空闲脚X (如 GPIO16), GPIO20 -- 短到 --> 空闲脚Y (如 GPIO17)
 * 并把下面两个宏改成 X/Y 即可, 固件其余逻辑不变。 */
#define BSP_I2S1_BCK_IO         (BSP_I2S0_BCK_IO)
#define BSP_I2S1_WS_IO          (BSP_I2S0_WS_IO)

/* esp_codec_dev 使用 8 位 I2C 地址 */
#define BSP_ES7210_ADDR_A       (0x82)  /* 7位 0x41, AD0=1 */
#define BSP_ES7210_ADDR_B       (0x80)  /* 7位 0x40, AD0=0 */

/* ===================== 音频参数 ===================== */
#define BSP_SAMPLE_RATE         (48000)
#define BSP_BITS                (16)
#define BSP_CHIPS               (2)     /* 两片 ES7210 */
#define BSP_CHIP_CHANNELS       (4)     /* 每片 TDM 4 slot, 必须按 4 通道打开 */
#define BSP_LOGICAL_CH          (7)     /* 6 环形 + 1 圆心, 第 8 路 slot 未接 */
#define BSP_FRAME_SAMPLES       (512)   /* 每次每通道读取样本数: 48kHz 下 10.67ms */
#define BSP_MIC_GAIN_DB         (42)

/* ===================== 阵列几何 (按实际结构改) ===================== */
#define BSP_RING_MICS           (6)
#define BSP_ARRAY_RADIUS_M      (0.045f)  /* 环阵半径 m (TODO: 按实测改) */
#define BSP_SOUND_SPEED_MPS     (343.0f)  /* 声速 m/s */

/* 现场校准: 若定位结果整体偏 180°, 置 1 翻符号 (与旧 S3 工程一致) */
#define BSP_DOA_INVERT          (0)
