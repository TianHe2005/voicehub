idf_component_register(SRCS "app_main.c"
                       "es7210_dual.c"
                       PRIV_REQUIRES esp_driver_i2s esp_driver_i2c esp_driver_gpio
                                     esp_driver_usb_serial_jtag esp_timer
                       INCLUDE_DIRS ".")
