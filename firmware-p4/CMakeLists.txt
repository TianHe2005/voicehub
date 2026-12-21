# ESP32-P4 + ESP32-C6/C61 固件工程
#
# 与 firmware/ (ESP32-S3) 功能一一对应:
#   ES7210 4MIC TDM 采集 -> WiFi TCP 推流
#   PCM5102A I2S 回放
#   28BYJ-48 步进电机伺服定位 (TCP 下行控制)
#
# P4 自身没有 WiFi, WiFi 由板载 C6/C61 通过 ESP-Hosted(SDIO) 提供,
# 上层代码仍然使用标准 esp_wifi API (见 main/idf_component.yml)。
cmake_minimum_required(VERSION 3.16)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
# "Trim" the build. Include the minimal set of components, main, and anything it depends on.
idf_build_set_property(MINIMAL_BUILD ON)

project(p4_es7210_tdm)
