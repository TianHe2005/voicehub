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
 *   方形 4 麦: 边长 S=25mm, 四麦在四角 (相邻麦中心距 25mm, 对角 35.36mm),
 *   俯视按下方编号, ch0..ch3 逆时针依次相隔 90°:
 *
 *        MIC1(45°)  ┌────────┐  MIC2(135°)
 *                   │  圆心   │
 *        MIC4(315°) └────────┘  MIC3(225°)
 *
 *   麦到圆心距离 = S/√2 ≈ 17.68mm, 四个麦角 45°/135°/225°/315°。
 *
 *   ES7210 TDM slot 与麦克风编号存在交叉 (旧 4 麦板实测): slot1/slot2 互换
 *     slot0 -> MIC1 (45°)     slot1 -> MIC3 (225°)
 *     slot2 -> MIC2 (135°)    slot3 -> MIC4 (315°)
 *   固件逻辑通道顺序 0..3 = MIC1,MIC2,MIC3,MIC4 (remap 在 app_main.c 完成)。
 *
 *   对置麦对 (TDOA 轴 = 方形对角线):
 *     (MIC1,MIC3) 轴线  45°   —— 逻辑通道 (0, 2), 间距 = 对角 35.36mm
 *     (MIC2,MIC4) 轴线 135°   —— 逻辑通道 (1, 3), 间距 = 对角 35.36mm
 *
 *   注: 若实际板上端角与 slot 的对应关系与此处不同, 只需改 app_main.c 的
 *       remap_frame() (通道顺序) 或本文件的麦角定义, 定位算法本身不动。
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

/* ===================== 阵列几何 (方形 4 麦, 边长 25mm) ===================== */
#define BSP_MIC_COUNT           (4)
/* 方形边长 m (相邻两麦中心距) */
#define BSP_ARRAY_SIDE_M        (0.025f)
/* 麦到圆心距离 = S/√2 ≈ 17.68mm (对角半径 2R = 35.36mm) */
#define BSP_MIC_RADIUS_M        (0.0176777f)
#define BSP_SOUND_SPEED_MPS     (343.0f)  /* 声速 m/s */

/* 现场校准: 若定位结果整体偏 180°, 置 1 翻符号 (对齐 server invert 参数) */
#define BSP_DOA_INVERT          (0)
