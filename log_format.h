// On-disk layout: one FileHeader, then Sample records until end of file.
// Raw structs, native byte order (little-endian on both the Pi and x86).
#pragma once

#include <cstdint>

struct FileHeader {
    char     magic[8];           // "PWRLOG1\0"
    uint32_t header_size;        // sizeof(FileHeader)
    uint32_t record_size;        // sizeof(Sample)
    uint64_t interval_ns;        // requested sampling interval
    uint64_t start_realtime_ns;  // Unix time at start
    uint64_t start_monotonic_ns; // monotonic clock at the same moment
};

struct Sample {
    uint64_t monotonic_ns;       // when the pin was actually read
    uint8_t  level;              // 0 or 1
    uint8_t  reserved[7];        // zero; makes the padding explicit
};

static_assert(sizeof(FileHeader) == 40);
static_assert(sizeof(Sample) == 16);
