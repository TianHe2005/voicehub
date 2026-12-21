/**
 * @file board_config.h
 * @brief ESP32-S3 + 双 ES7210 6+1 圆形麦克风阵列 板级配置 (USB 版)
 *
 * ============ 硬件拓扑 ============
 *
 *   ESP32-S3
 *     I2S0 (MASTER) ──MCLK──┬──────────► ES7210-A MCLK
 *                    ──BCK──┼──────────► ES7210-A SCLK   (两片共同时钟)
 *                    ──WS ──┼──────────► ES7210-A LRCK
 *                           └──────────► ES7210-B MCLK/SCLK/LRCK (同名脚并联)
 *     DIN0 (GPIO15) ◄────────────────── ES7210-A SDIN
 *     I2S1 (SLAVE)  BCK/WS 经 GPIO matrix 复用同一组 pad (见下)
 *     DIN1 (GPIO7)  ◄────────────────── ES7210-B SDIN
 *
 *     I2C0 SDA/SCL ───────────────────► 两片 ES7210 (同总线, 靠地址区分)
 *
 * ============ USB 数据口 ============
 *   使用 ESP32-S3 原生 USB Serial/JTAG (GPIO19=D-, GPIO20=D+), 插 USB 线到电脑,
 *   Windows 10/11 免驱枚举为 "USB 串行设备(COMx)"。数据口不再走 WiFi/TCP。
 *   注意: 该外设与 USB OTG 共用 GPIO19/20, 同一时刻只能用其一;
 *         日志已改为 UART0 输出, 不得再把 USB Serial/JTAG 设为控制台。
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
 *   注: 若实际 PCB 上 slot 与麦克风编号有交叉(如旧 4 麦板 slot1/slot2 互换),
 *       只需改 app_main.c 里 remap_frame_8ch() 的映射, 其余逻辑不动。
 */
#pragma once

/* ===================== I2C (两片 ES7210 共用) ===================== */
/* 沿用旧 S3 工程已验证引脚 */
#define BSP_I2C_SDA_IO          (1)
#define BSP_I2C_SCL_IO          (2)
#define BSP_I2C_PORT            (0)
#define BSP_I2C_FREQ_HZ         (100000)

/* ===================== I2S / ES7210 引脚 =====================
 * ESP32-S3 引脚约束:
 *   GPIO26~32 = SPI Flash, GPIO33~37 = Octal PSRAM(部分模组), 禁用
 *   GPIO19/20 = USB D-/D+, GPIO0/3/45/46 = strapping, 避免使用
 *   下面默认脚位沿用旧 S3 工程已验证组合 (MCK42/BCK40/WS39/DIN15)。
 */
/* I2S0 主机: 输出 MCLK/BCK/WS, 收 ES7210-A 数据 */
#define BSP_I2S0_MCK_IO         (42)    /* 同时接到两片 ES7210 的 MCLK */
#define BSP_I2S0_BCK_IO         (40)    /* 同时接到两片 ES7210 的 SCLK, 也作为 I2S1 从机时钟输入 */
#define BSP_I2S0_WS_IO          (39)    /* 同时接到两片 ES7210 的 LRCK, 也作为 I2S1 从机帧同步输入 */
#define BSP_I2S0_DIN_IO         (15)    /* ES7210-A SDIN */

/* I2S1 从机: 不输出时钟 (BCK/WS 复用上面 40/39 pad), 只收 ES7210-B 数据 */
#define BSP_I2S1_DIN_IO         (7)     /* ES7210-B SDIN (可按实际接线改) */

/* I2S1 从机时钟输入来源:
 * 默认 = 与主机同 pad (40/39), 经 GPIO matrix "一线双用", 硬件零跳线。
 * 若一线双用在你的板子上不生效 (I2S1 读超时), 用两根杜邦线把
 *   GPIO40 -- 短到 --> 空闲脚X (如 GPIO16), GPIO39 -- 短到 --> 空闲脚Y (如 GPIO17)
 * 并把下面两个宏改成 X/Y 即可, 固件其余逻辑不变。 */
#define BSP_I2S1_BCK_IO         (BSP_I2S0_BCK_IO)
#define BSP_I2S1_WS_IO          (BSP_I2S0_WS_IO)

/* esp_codec_dev 使用 8 位 I2C 地址 */
#define BSP_ES7210_ADDR_A       (0x82)  /* 7位 0x41, AD0=1 */
#define BSP_ES7210_ADDR_B       (0x80)  /* 7位 0x40, AD0=0 */

/* ===================== 音频参数 =====================
 * USB 全速 (12Mbps) 实际可承载的 CDC 吞吐约 0.8~1MB/s, 因此这里固定 16bit:
 *   8ch x 48kHz x 16bit = 768 KB/s, 可以稳定持续发送。
 *   若改用 24bit (1.5MB/s) 会超过 USB FS 虚拟串口带宽, 必然丢帧。
 * 采样率如有需要可整体调低 (如 32000) 以留更多余量, 上位机需同步修改。
 */
#define BSP_SAMPLE_RATE         (48000)
#define BSP_BITS                (16)    /* 必须 16bit: USB FS 带宽限制 */
#define BSP_BYTES_PER_SAMPLE    (BSP_BITS / 8)
#define BSP_CHIPS               (2)     /* 两片 ES7210 */
#define BSP_CHIP_CHANNELS       (4)     /* 每片 TDM 4 slot, 必须按 4 通道打开 */
#define BSP_LOGICAL_CH          (7)     /* 6 环形 + 1 圆心, 第 8 路 slot 未接 */
#define BSP_FRAME_SAMPLES       (1024)  /* 每次每通道读取样本数: 48kHz 下 21.33ms */

/* PGA 增益 (ES7210 硬件上限 37.5dB, 超过会被 get_db() 截断到 GAIN_37_5DB)
 * 建议从 30dB 开始测环境底噪, 底噪不可接受时逐步降到 24dB;
 * 远场拾音优先靠波束成形, 靠堆 PGA 只会 SNR 不变、整体一起炸 */
#define BSP_MIC_GAIN_DB         (37.5f)

/* ES7210 ADC 高通滤波器 (HPF) 截止频率选择:
 * 0=默认 ~70Hz (保留最多低频, 风噪/桌震也最多)
 * 1=~150Hz (推荐: 砍掉风噪/空调低频, 语音几乎无感)
 * 2=~250Hz (强降噪: 去低频共振但也砍一点人声气息) */
#define BSP_HPF_MODE            (1)

/* ===================== 阵列几何 (按实际结构改, 与上位机 localizer7.py 的 R7 保持一致) ===================== */
#define BSP_RING_MICS           (6)
#define BSP_ARRAY_RADIUS_M      (0.042f)  /* 正六边形: 相邻麦直线间距 = 半径 = 42mm */
#define BSP_SOUND_SPEED_MPS     (343.0f)  /* 声速 m/s */

/* 现场校准: 若定位结果整体偏 180°, 置 1 翻符号 (与旧 S3 工程一致) */
#define BSP_DOA_INVERT          (0)
