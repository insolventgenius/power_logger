#pragma once

#include <chrono>
#include <cstdlib>
#include <stdint.h>
#include <time.h>
#include <stdio.h>

//todo: come up with a file format.

struct PowerLogRecord {
    uint64_t systime_hw_offset; //in nanoseconds, 8 bytes
    uint8_t  gpio_pin_state; //1 byte
};

struct PowerLogFile {
    long int systime_at_start; //sys clock via the internet's sync
    PowerLogRecord records[60000]; //1 min of 1ms spaced readings
};

static_assert(sizeof(FileHeader) == 40);
static_assert(sizeof(Sample) == 16);