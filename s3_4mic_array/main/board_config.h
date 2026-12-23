/**
 * @file board_config.h
 * @brief ESP32-S3 + 单片 ES7210 方形 4 麦阵列 板级配置 (板载定位版)
 *
 * ============ 硬件拓扑 ============
 *
 *   ESP32-S3
 *     I2S0 (MASTER) ──MCLK/BCK/WS──► ES7210 (单芯片, 4 通道 TDM)
 *      DIN (GPIO15) ◄─────────────── ES7210 SDIN
 *     I2C0 SDA/SCL ────────────────► ES7210 (控制, 7位地址 0x41)
 *
 *   与旧 firmware/main/mic_stream.c 完全相同的已调通配置:
 *     引脚沿用 MCK42 / BCK40 / WS39 / DIN15, I2C SDA1 / SCL2, 增益 42dB,
 *     TDM 4 slot x 16bit, 48kHz, 每帧 1024 样本 (21.33ms)。
 *
 * ============ 麦克风通道映射 ============
 *   方形 4 麦 (按实际 PCB): 板 50x50mm, 四麦在四角, 相邻麦中心距 S=40mm,
 *   麦中心距板边 5mm; 对角 = 40*√2 = 56.57mm, 麦到圆心 R = 28.28mm。
 *   俯视按下方编号, ch0..ch3 逆时针依次相隔 90°:
 *
 *        MIC1(45°)  ┌────────┐  MIC2(135°)
 *                   │  圆心   │
 *        MIC4(315°) └────────┘  MIC3(225°)
 *
 *   ES7210 TDM slot 与麦克风编号交叉 (硬件实测, 与 i2s_es7210_tdm 参考工程一致):
 *     slot0 -> ch0 (MIC1, 45°)    slot2 -> ch1 (MIC2, 135°)
 *     slot1 -> ch2 (MIC3, 225°)   slot3 -> ch3 (MIC4, 315°)
 *   固件在 app_main.c 的 remap_frame() 里完成交叉修正。
 *
 *   对置麦对 (TDOA 轴 = 方形对角线):
 *     (ch0,ch2) 轴线  45°   —— 间距 = 对角 56.57mm
 *     (ch1,ch3) 轴线 135°   —— 间距 = 对角 56.57mm
 *
 *   注: PCB 上未标注 MIC1~4 丝印, 上表的角位分配是按 slot 顺序假设的。
 *       若实测角度整体差 90°/180°/270°, 改 remap_frame() 里的通道对应即可,
 *       定位算法本身不动。启动时会打印 PROBE 日志确认 4 路都有数据。
 */
#pragma once

/* ===================== I2C (ES7210 控制) ===================== */
#define BSP_I2C_SDA_IO          (1)
#define BSP_I2C_SCL_IO          (2)
#define BSP_I2C_PORT            (0)
#define BSP_I2C_FREQ_HZ         (100000)

/* ===================== I2S / ES7210 引脚 ===================== */
#define BSP_I2S_MCK_IO          (42)
#define BSP_I2S_BCK_IO          (40)
#define BSP_I2S_WS_IO           (39)
#define BSP_I2S_DIN_IO          (15)

/* esp_codec_dev 使用 8 位 I2C 地址 (7位 = 0x41, AD0=1) */
#define BSP_ES7210_I2C_ADDR     (0x82)

/* ===================== 音频参数 ===================== */
#define BSP_SAMPLE_RATE         (48000)
#define BSP_BITS                (16)
#define BSP_CHANNELS            (4)     /* 单芯片 TDM 4 slot 全开 */
#define BSP_FRAME_SAMPLES       (1024)  /* 每通道每帧样本数: 48kHz 下 21.33ms */
#define BSP_MIC_GAIN_DB         (42)

/* ===================== 阵列几何 (方形 4 麦, 边长 40mm) ===================== */
#define BSP_MIC_COUNT           (4)
/* 方形边长 m (相邻两麦中心距, 按 PCB 标注 40.0mm) */
#define BSP_ARRAY_SIDE_M        (0.040f)
/* 麦到圆心距离 = S/√2 ≈ 28.28mm (对角 2R = 56.57mm) */
#define BSP_MIC_RADIUS_M        (0.0282843f)
#define BSP_SOUND_SPEED_MPS     (343.0f)  /* 声速 m/s */

/* 现场校准: 若定位结果整体偏 180°, 置 1 翻符号 (对齐 server invert 参数) */
#define BSP_DOA_INVERT          (0)
