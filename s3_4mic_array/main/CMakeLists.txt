idf_component_register(SRCS "app_main.c"
                       "localizer.c"
                       PRIV_REQUIRES esp_driver_i2s esp_driver_i2c esp_driver_gpio esp_timer
                       INCLUDE_DIRS ".")
