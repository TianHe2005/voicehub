/**
 * @file localizer.h
 * @brief 6+1 圆阵 GCC-PHAT 声源定位 V3 (双核解耦)
 *
 * 双核架构 (采集 vs 定位):
 *   采集任务 (核1, 高频): localizer_push_frame() — 只电平+写环形缓冲, < 1ms
 *   定位任务 (核0, 节拍): localizer_need_eval() → localizer_eval() — GCC-PHAT, ~22ms
 *
 * 算法链路:
 *   7 路 PCM → 42.7ms Hann 窗 → 2-8kHz PHAT 带通 GCC × 9 对
 *          → 对角化最小二乘 → atan2 方位角 → prom_min × residual = conf
 *
 * 双门限 VAD:
 *   SNR > 2.5dB  AND  高频比 hf_ratio > 0.35 → 才触发
 *   风噪声 (低 hf_ratio) 自动被挡住
 */
#pragma once

#include <stdint.h>
#include "board_config.h"

#ifdef __cplusplus
extern "C" {
#endif

#define LOC_PAIRS               (3)

typedef struct {
    float    az_deg;                         /* 方位角 0~360° (-1 表示无效) */
    float    confidence;                     /* 置信度 0~1 */
    float    snr_db;                         /* 帧能量相对噪底 dB */
    int      vad_active;                     /* VAD 激活(含 hangover) */
    int      tdoa[LOC_PAIRS];                /* 三对轴 TDOA (整样本) */
    float    tdoa_f[LOC_PAIRS];              /* 三对轴 TDOA (亚样本) */
    float    prominence;                     /* 9 对 GCC 中最弱主峰/次峰比 */
    float    residual;                       /* 9 对投影与估计值的均方误差 */
    float    hf_ratio;                       /* 高频能量微分RMS/原始RMS (鸟叫>0.35, 风<0.25) */
    float    levels_db[BSP_LOGICAL_CH];      /* 7 路麦克风电平 dBFS */
    float    energy_db;                      /* 当前窗口能量 dBFS */
    float    noise_db;                       /* 估计噪底 dBFS */
    int      window_ready;
    int      frame_count;
} loc_result_t;

void localizer_init(void);          /* 初始化 (FFT/Hann/状态) */
void localizer_push_frame(const int16_t *pcm);  /* 采集任务: 写帧 */
int  localizer_need_eval(void);      /* 定位任务: 查是否到解算节拍 */
void localizer_eval(void);           /* 定位任务: 跑 GCC-PHAT */
void localizer_get_result(loc_result_t *out);    /* 取最新结果 */

#ifdef __cplusplus
}
#endif
