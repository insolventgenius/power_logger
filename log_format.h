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
    uint64_t start_monotonic_ns; // sample clock at the same moment (see Sample)
};

// Sample times are CLOCK_MONOTONIC_RAW (never NTP-slewed) in recordings made
// after the 2026-12-20 fix; earlier recordings used CLOCK_MONOTONIC, whose NTP
// slew shows up as ~30 mHz steps in the measured frequency. Readers only use
// differences from start_monotonic_ns, so both read the same way.
struct Sample {
    uint64_t monotonic_ns;       // when the pin was actually read
    uint8_t  level;              // 0 or 1
    uint8_t  reserved[7];        // zero; makes the padding explicit
};

static_assert(sizeof(FileHeader) == 40);
static_assert(sizeof(Sample) == 16);
