/* esp01s/test/sim_fetch.c's stand-ins for the SDK: FreeRTOS's types (a tick a millisecond) */
#pragma once
#include <stdint.h>
typedef uint32_t TickType_t;
typedef int BaseType_t;
typedef unsigned UBaseType_t;
typedef void *TaskHandle_t;
#define pdMS_TO_TICKS(ms) ((TickType_t)(ms))
