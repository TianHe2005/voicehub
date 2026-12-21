idf_component_register(SRCS "stepper_28byj48.c" "mic_stream_uart.c"
                       PRIV_REQUIRES esp_driver_i2s esp_driver_i2c esp_driver_gpio esp_timer esp_driver_uart
                       INCLUDE_DIRS
)
