# ESP32-P4 + ESP32-C6/C61 固件

ESP32-S3 固件 `firmware/` 的 P4 移植版，功能与 TCP 协议完全一致。P4 本身没有射频，
WiFi 由板载 C6/C61 通过 **ESP-Hosted（SDIO）** 提供，应用层仍使用标准 `esp_wifi` API
（`esp_wifi_remote` 负责 RPC 转发）。

## 功能对照

| 功能 | ESP32-S3 (`firmware/`) | ESP32-P4 (`firmware-p4/`) |
| --- | --- | --- |
| 4 麦采集 | ES7210，I2S TDM 4slot @48kHz/16bit | 同左，仅引脚改为 `board_config.h` |
| 实时推流 | WiFi STA + TCP Server :8888，22 字节帧头 | 同左（WiFi 走板载 C6/C61） |
| 音频回放 | PCM5102A，I2S STD 立体声 | 同左（P4 I2S1） |
| 步进电机 | 28BYJ-48 + ULN2003，TCP 下行角度控制 | 同左，`stepper_28byj48.c` 复用 |
| 开机自检 | 上电转 1 圈 | 同左 |

## 目录

```
firmware-p4/
├── CMakeLists.txt
├── partitions.csv          # 16MB Flash，app 4MB
├── sdkconfig.defaults      # P4 + ESP-Hosted(SDIO) 默认配置
├── README.md
└── main/
    ├── CMakeLists.txt
    ├── idf_component.yml   # esp_codec_dev / esp_wifi_remote / esp_hosted
    ├── board_config.h      # 所有外设引脚（换底板只改这里）
    ├── mic_stream.c        # 采集 + TCP + 回放 + 伺服
    ├── stepper_28byj48.c
    └── stepper_28byj48.h
```

## 引脚（默认占位值）

集中定义在 [board_config.h](main/board_config.h)，按实物接线修改即可。

| 外设 | 信号 | 默认 GPIO |
| --- | --- | --- |
| ES7210 | I2C SDA / SCL | 7 / 8 |
| ES7210 | MCLK / BCLK / WS / DIN | 20 / 21 / 22 / 23 |
| PCM5102A | BCLK / WS / DOUT / XSMT | 32 / 33 / 48 / 26 |
| ULN2003 | IN1 / IN2 / IN3 / IN4 | 2 / 3 / 4 / 5 |
| 板载 C6/C61 | SDIO CLK/CMD/D0-D3/复位 | 18/19/14/15/16/17/54（在 sdkconfig 中配置） |

已避开：SDIO 总线 14~19、协处理器复位 54、UART0 37/38、strapping 34~36、USB 24/25。
若底板 GPIO7/8 同时接板载 ES8311，可与 ES7210 共用 I2C（地址不同）。

## 构建（P4）

需要 ESP-IDF **v5.5.x**（P4 支持 + 组件管理器）。

```bash
cd firmware-p4
idf.py set-target esp32p4
idf.py menuconfig
```

首次构建前确认：

- `Component config -> ESP-Hosted`：传输选 **SDIO**，slot 1，**4-bit**，引脚
  18/19/14~17，复位 54，slave target = **esp32c6**（C61 选 esp32c61）
- `Component config -> Wi-Fi Remote`：slave target 与上面一致

```bash
idf.py build
idf.py -p COMx flash monitor
```

> 若目录里已有别的 target 生成的 `sdkconfig` / `build/`，先删除再 `set-target`，
> 否则 `sdkconfig.defaults` 不会重新生效。

## 烧录 C6/C61 协处理器

P4 侧只负责业务，无线由协处理器运行 ESP-Hosted slave（`cp`）固件。
版本需与主机侧 `esp_hosted` 3.1.x 对应：

```bash
git clone --recursive https://github.com/espressif/esp-hosted-mcu.git
cd esp-hosted-mcu/examples/wifi/sta/cp
idf.py set-target esp32c6          # ESP32-C61 用 esp32c61
idf.py menuconfig                  # Component config -> ESP-Hosted 确认 SDIO
idf.py -p COM_C6 flash monitor
```

- 协处理器通常通过板上独立 USB 口或 P4 的烧录工装进入下载模式。
- 烧录后复位，P4 启动日志出现 `esp_hosted` 版本信息即链路正常。
- 若使用 ESP32-C61，主机侧 `sdkconfig.defaults` 同步改为：

```ini
CONFIG_SLAVE_IDF_TARGET_ESP32C61=y
CONFIG_ESP_HOSTED_IDF_SLAVE_TARGET="esp32c61"
```

## 验证

1. 串口出现 `Got IP: x.x.x.x`，记下该地址。
2. 上位机 TCP 连接 `<IP>:8888`，按 22 字节帧头解析，与 S3 版协议相同。
3. 不开上位机也会执行电机自检（正转一圈）；连上后下发 `CTRL` 帧可定位角度。
4. 回环播放：MIC1 → 左声道，MIC2 → 右声道。

## 常见问题

- **WiFi 一直连不上，日志无断连原因**：多半是没选 slave target，
  `esp_wifi_remote` 链接了 dummy stub。检查 menuconfig 的 C6/C61 选项。
- **ESP-Hosted 初始化失败 / SDIO 超时**：协处理器没有烧 slave 固件，或 SDIO 引脚与
  实物不符。引脚在 `sdkconfig.defaults` 的 `CONFIG_ESP_HOSTED_PRIV_SDIO_PIN_*`。
- **电机只嗡嗡不转**：5V 供电不足或相序错误；把 `STEP_US_CRUISE` 调到 1500~2000。
- **ES7210 无应答**：先看启动日志里的 I2C 扫描结果，再核对 `board_config.h` 的
  SDA/SCL 和 `BOARD_ES7210_I2C_ADDR`。
- 本工程未启用 PSRAM（本应用不需要）；若底板 PSRAM 型号不同，请勿照搬其他工程配置。
