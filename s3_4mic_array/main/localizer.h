/**
 * @file localizer.h
 * @brief 方形 4 麦 (边长 25mm) GCC-PHAT 声源定位 (双核解耦)
 *
 * 采集任务 (核1, 高频): localizer_push_frame()  —— 只算电平 + 写环形缓冲, < 1ms
 * 定位任务 (核0, 节拍): localizer_need_eval() → localizer_eval() —— GCC-PHAT, ~11ms
 *
 * 算法链路 (对齐 server/core/localizer.py, 按方形阵几何推广):
 *   4 路 PCM → 4096 样本 Hann 窗 (4 帧) → NFFT 8192 → PHAT 互相关 (全带宽)
 *          → 两对对置麦 (对角线) TDOA: (MIC1,MIC3) 45°, (MIC2,MIC4) 135°
 *          → 亚样本抛物线插值 → 投影合成 cosθ/sinθ → atan2 → 方位角 0~360°
 *          → 主峰/次峰比 → 置信度
 *
 * VAD: 窗口能量比噪底高 4dB 触发, 15 窗 hangover
 */
#pragma once

#include <stdint.h>
#include "board_config.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    float az_deg;                              /* 方位角 0~360° */
    float confidence;                          /* 置信度 0~1 (主峰/次峰比换算) */
    float snr_db;                              /* 窗口能量相对噪底 dB */
    int   vad_active;                          /* 有源 (含 hangover) */
    int   tdoa_x;                              /* 第 1 对 (MIC1,MIC3, 轴线 45°) 时延样本 */
    int   tdoa_y;                              /* 第 2 对 (MIC2,MIC4, 轴线 135°) 时延样本 */
    float cos_est;                             /* 估计 cos(θ) */
    float sin_est;                             /* 估计 sin(θ) */
    float prominence;                          /* 两对 GCC 中最弱主峰/次峰比 */
    float levels_db[BSP_CHANNELS];             /* 4 路麦克风电平 dBFS */
    float energy_db;                           /* 当前窗口能量 dBFS */
    float noise_db;                            /* 估计噪底 dBFS */
    int   window_ready;                        /* 滑动窗口是否已填满 */
    int   frame_count;                         /* 累计帧数 */
} loc_result_t;

void localizer_init(void);                      /* 初始化 (FFT 表/Hann/状态) */
void localizer_push_frame(const int16_t *pcm);  /* 采集任务: 写一帧 (4ch 交错) */
int  localizer_need_eval(void);                 /* 定位任务: 查是否到解算节拍 */
void localizer_eval(void);                      /* 定位任务: 跑 GCC-PHAT */
void localizer_get_result(loc_result_t *out);   /* 取最新结果 */

#ifdef __cplusplus
}
#endif
