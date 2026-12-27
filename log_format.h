#pragma once

#include <chrono>
#include <cstdlib>
#include <stdint.h>
#include <time.h>
#include <stdio.h>

//this number needs to be sufficiently large. When the buffer fills up, it writes to disk.
//so it other words it controls the timing and our files are only serialized into minute-specific names
//~128 records == 1 second
#define RECORD_COUNT 128 * 60 * 5

struct PowerLogRecord {
    int64_t record_timestamp_ntp; //wall clock; unix epoch; in nanoseconds. For axis labels, not for measuring
    int event_type; //0 = none, GPIO_V2_LINE_EVENT_RISING_EDGE = 1, GPIO_V2_LINE_EVENT_FALLING_EDGE = 2,
    int64_t record_timestamp_adj; //raw clock; since boot; in nanoseconds. Use this one for measuring
};

struct PowerLogFile {
    int64_t file_creation_timestamp; //wall clock; unix epoch; in seconds
    PowerLogRecord records[RECORD_COUNT];
    int index;
};

static_assert(sizeof(PowerLogFile) == 921'616); //~.92MB
static_assert(sizeof(PowerLogRecord) == 24);