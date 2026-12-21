/*
 * SPDX-FileCopyrightText: 2026
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
/**
 * @file usb_mic4.h
 * @brief 独立模块: ES7210 4 麦同步采集 -> USB 免驱虚拟串口 -> 上位机
 *
 * 与 mic_stream.c 的区别: 不走 WiFi/TCP, 不依赖步进电机/播放, 插 USB 线即可用。
 * ESP32-S3 原生 USB Serial/JTAG 枚举成 Windows 自带驱动的 "USB 串行设备(COMx)",
 * 无需安装 CH340/CP210x 等驱动, 即所谓 "免驱"。
 *
 * === 协议 (与 mic_stream.c 的 TCP 帧完全一致, 小端) ===
 * 上行 (设备 -> 上位机), 连续发送:
 *   [22字节帧头][PCM数据]
 *     offset 0  uint32 magic        = 0x31445541 ("AUD1")
 *     offset 4  uint32 seq          帧序号, 每帧+1 (上位机检测丢帧)
 *     offset 8  uint32 ts_ms        开机以来毫秒时间戳 (采集时刻)
 *     offset 12 uint16 sample_rate  48000
 *     offset 14 uint8  channels     4
 *     offset 15 uint8  bits         16
 *     offset 16 uint16 payload_len  8192
 *     offset 18 uint16 flags        bit0=1 帧有效
 *     offset 20 uint16 hdr_len      22
 *   PCM 逐样本交错: [s0ch0..s0ch3, s1ch0..], 通道顺序 MIC1..MIC4
 *   (硬件 slot1/slot2 与 MIC2/MIC3 交叉, 模块内部已修正)。
 *   数据量 4ch x 48kHz x 16bit = 384KB/s, USB FS 可承载。
 *
 * 下行 (上位机 -> 设备), 在 PCM 帧间隙插入, 固定 12 字节:
 *     offset 0  uint32 magic        = 0x4C525443 ("CTRL")
 *     offset 4  uint8  cmd          0x01=SET_ANGLE 0x02=STOP 0x03=HOME
 *     offset 5  uint8  flags
 *     offset 6  uint16 reserved
 *     offset 8  float  angle_deg
 *
 * === 接入方法 ===
 *   usb_mic4_config_t cfg = USB_MIC4_CONFIG_DEFAULT();
 *   cfg.on_ctrl = my_ctrl_cb;          // 可为 NULL
 *   ESP_ERROR_CHECK(usb_mic4_start(&cfg));
 *
 * main/CMakeLists.txt:
 *   SRCS 增加 "usb_mic4.c"
 *   PRIV_REQUIRES 增加 esp_driver_usb_serial_jtag
 *   若同工程还保留 mic_stream.c, 必须二选一 (两者都带 app_main)。
 *
 * === 注意事项 ===
 *   1. USB Serial/JTAG 与 USB OTG 共用 ESP32-S3 的 GPIO19/20, 同一时刻只能用其一。
 *   2. 若 menuconfig 里把 USB Serial/JTAG 也当作二级控制台
 *      (CONFIG_ESP_CONSOLE_SECONDARY_USB_SERIAL_JTAG=y), 日志文本会混进 PCM 流,
 *      上位机虽然能靠 magic 重新同步, 但会丢帧。正式使用请改为
 *      CONFIG_ESP_CONSOLE_SECONDARY_NONE=y。
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/* ===================== 流参数 (上位机按此解析) ===================== */
#define USB_MIC4_SAMPLE_RATE    (48000)
#define USB_MIC4_FRAME_SAMPLES  (1024)   /* 每通道每帧样本数, 48kHz 下 21.33ms */
#define USB_MIC4_CHANNELS       (4)
#define USB_MIC4_BITS           (16)

/* ===================== 下行控制命令 ===================== */
#define USB_MIC4_CTRL_MAGIC     (0x4C525443UL)   /* "CTRL" */

typedef enum {
    USB_MIC4_CMD_SET_ANGLE = 0x01,   /* 设置目标角度 */
    USB_MIC4_CMD_STOP      = 0x02,   /* 立即停止 */
    USB_MIC4_CMD_HOME      = 0x03,   /* 回零 */
} usb_mic4_cmd_t;

/**
 * @brief 下行控制帧回调 (在 USB 发送任务上下文调用, 不要在里面做长时间阻塞)
 * @param cmd        命令码, 见 usb_mic4_cmd_t
 * @param angle_deg  目标角度 (仅 SET_ANGLE 有意义)
 * @param user_ctx   usb_mic4_config_t.user_ctx
 */
typedef void (*usb_mic4_ctrl_cb_t)(uint8_t cmd, float angle_deg, void *user_ctx);

/* ===================== 配置 ===================== */
typedef struct {
    /* I2C (ES7210 控制) */
    int i2c_sda_io;
    int i2c_scl_io;
    uint8_t es7210_i2c_addr;    /* esp_codec_dev 用的 8 位地址, 默认 0x82 */

    /* I2S TDM (ES7210 数据) */
    int i2s_mclk_io;
    int i2s_bck_io;
    int i2s_ws_io;
    int i2s_din_io;

    int mic_gain_db;            /* 输入增益 dB, 默认 42 */
    usb_mic4_ctrl_cb_t on_ctrl; /* 下行控制回调, 可 NULL */
    void *user_ctx;
} usb_mic4_config_t;

/** 与当前板子 (ESP32-S3 + ES7210) 匹配的默认配置 */
#define USB_MIC4_CONFIG_DEFAULT()           \
    {                                       \
        .i2c_sda_io = 1,                    \
        .i2c_scl_io = 2,                    \
        .es7210_i2c_addr = 0x82,            \
        .i2s_mclk_io = 42,                  \
        .i2s_bck_io = 40,                   \
        .i2s_ws_io = 39,                    \
        .i2s_din_io = 15,                   \
        .mic_gain_db = 42,                  \
        .on_ctrl = NULL,                    \
        .user_ctx = NULL,                   \
    }

/* ===================== 统计 ===================== */
typedef struct {
    uint32_t frames_sent;      /* 已成功推给上位机的帧数 */
    uint32_t frames_dropped;   /* 帧池满/发送超时丢掉的帧数 */
    uint32_t bytes_sent;       /* 已发送字节数 (含帧头) */
    uint32_t ctrl_frames;      /* 收到的下行控制帧数 */
    bool     host_active;      /* 最近 1 秒内发送成功, 视为上位机在线 */
} usb_mic4_stats_t;

/* ===================== API ===================== */

/**
 * @brief 启动模块: 初始化 ES7210/I2S + USB 串口 + 采集/发送任务
 * @param cfg 配置, 传 NULL 使用 USB_MIC4_CONFIG_DEFAULT()
 * @return ESP_OK 成功; 其它为初始化失败 (I2C/I2S/USB)
 */
esp_err_t usb_mic4_start(const usb_mic4_config_t *cfg);

/**
 * @brief 停止模块并释放资源 (可重复调用)
 */
esp_err_t usb_mic4_stop(void);

/** @brief 模块是否正在运行 */
bool usb_mic4_is_running(void);

/** @brief 读取统计快照 */
usb_mic4_stats_t usb_mic4_get_stats(void);

#ifdef __cplusplus
}
#endif
