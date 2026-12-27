// On-disk layout: one FileHeader, then Sample records until end of file.
// Raw structs, native byte order (little-endian on both the Pi and x86).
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
    uint64_t systime_at_start; //sys clock via the internet's sync
    PowerLogRecord records[60000]; //1 min of 1ms spaced readings
};

static_assert(sizeof(FileHeader) == 40);
static_assert(sizeof(Sample) == 16);