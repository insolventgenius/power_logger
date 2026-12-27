#pragma once

#include <chrono>
#include <cstdlib>
#include <stdint.h>
#include <time.h>
#include <stdio.h>

#define RECORD_COUNT 4096

struct PowerLogRecord {
    long int record_timestamp_ntp; //wall clock
    int event_type; //0 = none, GPIO_V2_LINE_EVENT_RISING_EDGE = 1, GPIO_V2_LINE_EVENT_FALLING_EDGE = 2,
    long long record_timestamp_adj; //adjusted using raw clock
};

struct PowerLogFile {
    long int start_timestamp; //wall clock; unix epoch; in nanoseconds
    PowerLogRecord records[RECORD_COUNT];
    int index;
};

static_assert(sizeof(PowerLogFile) == 40);
static_assert(sizeof(PowerLogRecord) == 16);