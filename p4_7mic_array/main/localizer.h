/**
 * @file localizer.h
 * @brief 6+1 圆形麦克风阵列声源定位 (板端实时)
 *
 * 算法链路:
 *   7 路 PCM -> 滑动窗口 -> VAD(能量+噪底跟踪+hangover)
 *          -> 3 对对置麦 GCC-PHAT 互相关得 TDOA
 *          -> 三轴投影最小二乘解单位向量 -> atan2 方位角
 *
 * 三对轴 (对置麦全部位于同一片 ES7210, 片间固定延时不影响 TDOA):
 *   pair0 轴 0°   : MIC1(0°)   - MIC4(180°)
 *   pair1 轴 60°  : MIC2(60°)  - MIC5(240°)
 *   pair2 轴 120° : MIC3(120°) - MIC6(300°)
 * MIC7(圆心) 只参与 VAD/电平, 不参与 TDOA。
 *
 * FFT 为自包含 radix-2 复数 FFT + 实序列封装, 无外部 DSP 依赖。
 */
#pragma once

#include <stdint.h>
#include "board_config.h"

#ifdef __cplusplus
extern "C" {
#endif

#define LOC_PAIRS               (3)

typedef struct {
    float    az_deg;                         /* 方位角 0~360° */
    float    confidence;                     /* 置信度 0~1 (GCC 峰尖锐度) */
    float    snr_db;                         /* 帧能量相对噪底 dB */
    int      vad_active;                     /* VAD 激活(含 hangover) */
    int      tdoa[LOC_PAIRS];                /* 三对轴 TDOA, 单位: 样本 */
    float    levels_db[BSP_LOGICAL_CH];      /* 7 路麦克风电平 dBFS (单帧 RMS) */
    float    energy_db;                      /* 当前窗口能量 dBFS */
    float    noise_db;                       /* 估计噪底 dBFS */
    int      window_ready;                   /* 滑动窗口是否填满 */
    int      frame_count;                    /* 累计处理帧数 */
} loc_result_t;

/**
 * @brief 初始化定位器 (旋转因子/Hann 窗/内部缓冲)
 */
void localizer_init(void);

/**
 * @brief 处理一帧 PCM 并刷新定位结果
 *
 * @param pcm 逻辑顺序交错 PCM, BSP_LOGICAL_CH(7) x BSP_FRAME_SAMPLES int16
 *            通道顺序: MIC1(0°),MIC2(60°),MIC3(120°),MIC4(180°),
 *                      MIC5(240°),MIC6(300°),MIC7(圆心)
 * @param out 输出结果 (未到解算节拍时沿用上一窗口结果, 电平每帧更新)
 */
void localizer_process_frame(const int16_t *pcm, loc_result_t *out);

#ifdef __cplusplus
}
#endif
