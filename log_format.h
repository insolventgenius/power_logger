// On-disk layout: one FileHeader, then Sample records until end of file.
// Raw structs, native byte order (little-endian on both the Pi and x86).
#pragma once

#include <chrono>
#include <cstdlib>
#include <stdint.h>
#include <time.h>
#include <stdio.h>

struct FileHeader {
    char     file_type_signature[8];                 // "PWRLOG1\0"
    uint32_t header_size_bytes;                      // sizeof(FileHeader)
    uint32_t sample_size_bytes;                      // sizeof(Sample)
    uint64_t requested_sample_interval_ns;           // requested sampling interval
    uint64_t file_opened_system_time_unix_ns;        // system (wall-clock) time when the file was opened
    uint64_t file_opened_sample_clock_ns;            // sample clock at that same moment (see Sample)
};

// Sample times are CLOCK_MONOTONIC_RAW (never NTP-slewed) in recordings made
// after the 2026-12-20 fix; earlier recordings used CLOCK_MONOTONIC, whose NTP
// slew shows up as ~30 mHz steps in the measured frequency. Readers only use
// differences from file_opened_sample_clock_ns, so both read the same way.
struct Sample { //this needs to be
    uint64_t pin_read_sample_clock_ns;               // when the pin was actually read
    uint8_t  gpio_pin_level;                         // 0 or 1
    uint8_t  unused_padding[7];                      // zero; makes the padding explicit
};

static_assert(sizeof(FileHeader) == 40);
static_assert(sizeof(Sample) == 16);

/*The pi records 1ns ticks starting from zero at boot
 * using the quartz crystal onboard. Chrono syncs with the internet
 * to accel/decel the ticks in software. We'll timestamp using the internet
 * the start and then use the hardware ticks as an offset. We'll aim to
 * record for 1 min before writing to disk.
 */

struct PowerLogRecord {
    uint64_t systime_hw_offset; //in nanoseconds, 8 bytes
    uint8_t  gpio_pin_state; //1 byte
};

struct PowerLogFile {
    uint64_t systime_at_start; //sys clock via the internet's sync
    PowerLogRecord records[60000]; //1 min of 1ms spaced readings
};