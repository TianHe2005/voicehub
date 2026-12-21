/**
 * @file stepper_28byj48.h
 * @brief 28BYJ-48 步进电机 + ULN2003 驱动板驱动 (ESP32-P4 版)
 *
 * 28BYJ-48 参数:
 *   - 4 相 5 线步进电机, 减速比 1:64
 *   - 步进角 5.625°/64 ≈ 0.0879° (8 拍半步模式)
 *   - 输出轴一圈 = 4096 步 (8 拍) 或 2048 步 (4 拍整步)
 *   - 工作电压 5V (ULN2003 板 VCC 接 5V, 信号电平可 3.3V)
 *
 * ULN2003 板接线 (引脚见 board_config.h):
 *   IN1~IN4 -> BOARD_STEPPER_IN1_IO ~ BOARD_STEPPER_IN4_IO
 *   VCC -> 5V, GND -> GND, 电机 5 线插头插到 M1~M5
 *
 * 驱动方式: 8 拍半步 (half-step), 序列 A - AB - B - BC - C - CD - D - DA
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ===================== 步数常量 ===================== */
/* 8 拍半步模式下, 输出轴一整圈的步数 */
#define STEPPER_STEPS_PER_REV  (4096)

/* 方向 */
typedef enum {
    STEPPER_DIR_CW  = 0,   /* 顺时针 (正视输出轴) */
    STEPPER_DIR_CCW = 1,   /* 逆时针 */
} stepper_dir_t;

/* ===================== API ===================== */

/**
 * @brief 初始化 4 个 GPIO 为输出, 上电默认全低 (电机断电, 不发热)
 */
void stepper_init(void);

/**
 * @brief 走指定步数 (阻塞)
 * @param steps    步数 (>0), 8 拍模式下 4096 步 = 1 圈
 * @param dir      方向
 * @param delay_ms 每步之间的延时 ms, 28BYJ-48 建议 >= 2ms
 */
void stepper_step(int32_t steps, stepper_dir_t dir, uint32_t delay_ms);

/**
 * @brief 走指定步数 (阻塞, 微秒级延时)
 * @param steps    步数 (>0)
 * @param dir      方向
 * @param delay_us 每步之间的延时 us, 建议 >= 800
 */
void stepper_step_us(int32_t steps, stepper_dir_t dir, uint32_t delay_us);

/**
 * @brief 转指定角度 (阻塞)
 * @param angle_deg  角度 (度), 正数顺时针, 负数逆时针
 * @param delay_ms   每步延时 ms
 */
void stepper_rotate(float angle_deg, uint32_t delay_ms);

/**
 * @brief 立即停止并断电 (4 路全低), 电机会自由转动, 不保持力矩
 */
void stepper_stop(void);

/**
 * @brief 保持当前位置 (上一步的相位保持), 有保持力矩但电机发热
 */
void stepper_hold(void);

#ifdef __cplusplus
}
#endif
