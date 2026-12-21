idf_component_register(SRCS "stepper_28byj48.c" "mic_stream.c"
                       PRIV_REQUIRES esp_driver_i2s esp_driver_i2c esp_driver_gpio esp_timer esp_event
                                     nvs_flash esp_netif lwip esp_wifi esp_wifi_remote
                       INCLUDE_DIRS ".")
