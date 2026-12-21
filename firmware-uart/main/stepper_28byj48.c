/**
 * @file stepper_28byj48.c
 * @brief 28BYJ-48 + ULN2003 步进电机驱动实现
 *
 * 关键实现点: 步进延时用 esp_rom_delay_us (微秒级), 不能用 vTaskDelay(ms)。
 * FreeRTOS tick 默认 10ms, pdMS_TO_TICKS(3) = 0 tick, 会导致 3ms 的步进延时
 * 变成 0, 线圈以 kHz 频率切换, 电机只有嗡嗡响/原地抖, 不转。
 * (这是步进电机驱动中最常见的坑之一, 详见 ExperienceRecall)
 */
#include "stepper_28byj48.h"
#include "driver/gpio.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_rom_sys.h"

static const char *TAG = "stepper";

/* 8 拍半步序列 (A, AB, B, BC, C, CD, D, DA)
 * 每元素低 4 位 = IN1 IN2 IN3 IN4 的电平 (bit0=IN1 ... bit3=IN4)
 */
static const uint8_t s_half_step[8] = {
    0b0001,  /* A   */
    0b0011,  /* AB  */
    0b0010,  /* B   */
    0b0110,  /* BC  */
    0b0100,  /* C   */
    0b1100,  /* CD  */
    0b1000,  /* D   */
    0b1001,  /* DA  */
};

/* 4 个 IN 引脚按顺序排列, 便于按位输出 */
static const gpio_num_t s_in_gpio[4] = {
    STEPPER_IN1_IO,
    STEPPER_IN2_IO,
    STEPPER_IN3_IO,
    STEPPER_IN4_IO,
};

static uint8_t s_cur_phase = 0;   /* 当前相位索引 0~7 */
static bool s_inited = false;

static void set_phase(uint8_t phase)
{
    uint8_t pat = s_half_step[phase & 0x07];
    for (int i = 0; i < 4; i++) {
        gpio_set_level(s_in_gpio[i], (pat >> i) & 1);
    }
    s_cur_phase = phase & 0x07;
}

void stepper_init(void)
{
    if (s_inited) return;

    gpio_config_t io_conf = {
        .pin_bit_mask = (1ULL << STEPPER_IN1_IO) |
                        (1ULL << STEPPER_IN2_IO) |
                        (1ULL << STEPPER_IN3_IO) |
                        (1ULL << STEPPER_IN4_IO),
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&io_conf);

    /* 全低, 电机断电 */
    for (int i = 0; i < 4; i++) {
        gpio_set_level(s_in_gpio[i], 0);
    }
    s_inited = true;
    ESP_LOGI(TAG, "28BYJ-48 inited: IN1=%d IN2=%d IN3=%d IN4=%d (8-phase half-step)",
             STEPPER_IN1_IO, STEPPER_IN2_IO, STEPPER_IN3_IO, STEPPER_IN4_IO);
}

void stepper_step_us(int32_t steps, stepper_dir_t dir, uint32_t delay_us)
{
    if (!s_inited) {
        ESP_LOGE(TAG, "call stepper_init() first");
        return;
    }
    if (steps <= 0) return;
    /* 下限保护: 再快 28BYJ-48 也跟不上, 只会嗡嗡抖不转 */
    if (delay_us < 800) delay_us = 800;

    int8_t inc = (dir == STEPPER_DIR_CW) ? 1 : -1;

    /* 用 esp_rom_delay_us 做微秒级延时, 避免 pdMS_TO_TICKS(3) = 0 tick 的坑。
     * ESP32 tick 默认 10ms, pdMS_TO_TICKS(3) 结果为 0, 导致零延时疯狂切换。
     *
     * 注意: esp_rom_delay_us 是忙等 (busy-wait), 不释放 CPU。
     * 长时间连续步进时会饿死 IDLE 任务, 触发 task watchdog。
     * 所以每走 ~100 步主动让出 CPU 1 tick, 让 IDLE 有机会喂 watchdog。
     */
    for (int32_t i = 0; i < steps; i++) {
        s_cur_phase = (uint8_t)((s_cur_phase + inc) & 0x07);
        set_phase(s_cur_phase);
        esp_rom_delay_us(delay_us);

        /* 大批量步进时 (>200步) 每 100 步让出 1 tick, 避免饿死 IDLE 触发 watchdog。
         * 小批量 (servo 每步走 1 步检查中断) 不让, 否则每步白白多 1 tick (10ms)。
         */
        if (steps > 200 && (i % 100) == 0) {
            vTaskDelay(1);
        }
    }
    /* 走完保持最后相位, 有保持力矩; 若希望断电不发热, 调用 stepper_stop() */
}

void stepper_step(int32_t steps, stepper_dir_t dir, uint32_t delay_ms)
{
    if (delay_ms < 1) delay_ms = 1;
    stepper_step_us(steps, dir, delay_ms * 1000);
}

void stepper_rotate(float angle_deg, uint32_t delay_ms)
{
    if (!s_inited) {
        ESP_LOGE(TAG, "call stepper_init() first");
        return;
    }
    if (angle_deg == 0.0f) return;

    stepper_dir_t dir = (angle_deg > 0) ? STEPPER_DIR_CW : STEPPER_DIR_CCW;
    float abs_angle = (angle_deg < 0) ? -angle_deg : angle_deg;
    int32_t steps = (int32_t)(abs_angle / 360.0f * STEPPER_STEPS_PER_REV + 0.5f);
    if (steps <= 0) steps = 1;

    ESP_LOGI(TAG, "rotate %.1f deg -> %d steps (%s)", angle_deg, steps,
             dir == STEPPER_DIR_CW ? "CW" : "CCW");
    stepper_step(steps, dir, delay_ms);
}

void stepper_stop(void)
{
    if (!s_inited) return;
    for (int i = 0; i < 4; i++) {
        gpio_set_level(s_in_gpio[i], 0);
    }
    ESP_LOGD(TAG, "stepper stopped (power off)");
}

void stepper_hold(void)
{
    if (!s_inited) return;
    set_phase(s_cur_phase);
}
