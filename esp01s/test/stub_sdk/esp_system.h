#pragma once
#include <stdint.h>
#include "esp_err.h"
uint32_t esp_get_free_heap_size(void);
uint32_t esp_random(void);
void esp_restart(void);
