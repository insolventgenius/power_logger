// Samples a GPIO pin at a fixed interval and writes raw structs to disk.
//
// Usage:
//   ./logger <output file>      [interval_us]                 one file, never rotated
//   ./logger <output directory> [interval_us] [rotate_s]      new file every rotate_s
//
// interval_us defaults to 1000. In directory mode, files are named by their UTC
// start time (20261216T230000Z.bin) and a new one starts on every multiple of
// rotate_s of wall-clock time (default 3600: on the hour). Sampling continues
// across a rotation without skipping a slot.
//
// Environment: PWRLOG_GPIO_LINE overrides the GPIO line (default 17), for testing.
#include "log_format.h"

#include <cerrno>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fcntl.h>
#include <linux/gpio.h>
#include <string>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

constexpr const char* kGpioChipPath = "/dev/gpiochip0";
constexpr unsigned int kDefaultGpioLineOffset = 17;  // BCM GPIO17, header pin 11
constexpr uint64_t kNanosecondsPerSecond = 1'000'000'000;

// Two clocks, for two different jobs:
//
// kTimestampClock stamps samples (and the header's start_monotonic_ns). It must
// be CLOCK_MONOTONIC_RAW: it runs straight off the crystal and is never slewed.
// CLOCK_MONOTONIC is slewed by NTP (up to 500 ppm) while correcting drift, and
// since grid frequency is computed from the spacing of these timestamps, a
// 500 ppm slew shows up as a ~30 mHz step in the measured frequency.
//
// kSchedulingClock times the sleeps and rotations. clock_nanosleep() does not
// accept CLOCK_MONOTONIC_RAW, so scheduling stays on CLOCK_MONOTONIC. Slew there
// only nudges *when* a sample is taken; the timestamp records when it really was.
// Never compare a value from one clock with a value from the other.
constexpr clockid_t kTimestampClock = CLOCK_MONOTONIC_RAW;
constexpr clockid_t kSchedulingClock = CLOCK_MONOTONIC;

// Command-line defaults and limits.
constexpr long int kDefaultIntervalMicroseconds = 1000;
constexpr long int kMinIntervalMicroseconds = 50;
constexpr long int kMaxIntervalMicroseconds = 1'000'000;
constexpr long int kDefaultRotateSeconds = 3600;
constexpr long int kMaxRotateSeconds = 7 * 86400;  // one week

// ---------------------------------------------------------------------------
// Shutdown handling
// ---------------------------------------------------------------------------

// Cleared by the signal handler; the sampling loop exits when it goes to 0.
volatile std::sig_atomic_t keep_running = 1;

void handle_stop_signal(int signal_number) {
    (void)signal_number;
    keep_running = 0;
}

// ---------------------------------------------------------------------------
// Time helpers
// ---------------------------------------------------------------------------

// Returns the current time of the given clock, in nanoseconds.
uint64_t read_clock_ns(clockid_t clock_id) {
    timespec time_now{};
    clock_gettime(clock_id, &time_now);
    return static_cast<uint64_t>(time_now.tv_sec) * kNanosecondsPerSecond + time_now.tv_nsec;
}

// Returns the monotonic-clock time at which wall-clock time next reaches a
// multiple of rotate_seconds. Rotation is scheduled on the monotonic clock so
// the loop's comparison is unaffected by wall-clock adjustments after this call.
uint64_t next_rotation_monotonic_ns(uint64_t rotate_seconds) {
    const uint64_t realtime_now_ns = read_clock_ns(CLOCK_REALTIME);
    const uint64_t monotonic_now_ns = read_clock_ns(kSchedulingClock);
    const uint64_t rotate_period_ns = rotate_seconds * kNanosecondsPerSecond;
    // Next multiple of the period strictly after "now" on the wall clock.
    const uint64_t next_boundary_realtime_ns = (realtime_now_ns / rotate_period_ns + 1) * rotate_period_ns;
    // Translate "time until that boundary" onto the monotonic clock.
    return monotonic_now_ns + (next_boundary_realtime_ns - realtime_now_ns);
}

// ---------------------------------------------------------------------------
// GPIO
// ---------------------------------------------------------------------------

// Requests a single GPIO line as a pulled-down input.
// Returns the line's file descriptor, or -1 on failure (after printing why).
int open_gpio_input_line(unsigned int line_offset) {
    const int chip_fd = open(kGpioChipPath, O_RDONLY | O_CLOEXEC);
    if (chip_fd < 0) {
        std::perror(kGpioChipPath);
        return -1;
    }

    gpio_v2_line_request line_request{};
    line_request.offsets[0] = line_offset;
    line_request.num_lines = 1;
    line_request.config.flags = GPIO_V2_LINE_FLAG_INPUT | GPIO_V2_LINE_FLAG_BIAS_PULL_DOWN;
    std::strncpy(line_request.consumer, "power_logger", sizeof(line_request.consumer) - 1);

    const int ioctl_result = ioctl(chip_fd, GPIO_V2_GET_LINE_IOCTL, &line_request);
    if (ioctl_result < 0) std::perror("requesting GPIO line");

    // The line has its own fd (line_request.fd), so the chip fd is no longer needed.
    close(chip_fd);
    return ioctl_result < 0 ? -1 : line_request.fd;
}

// ---------------------------------------------------------------------------
// Files
// ---------------------------------------------------------------------------

bool is_directory(const char* path) {
    struct stat path_info{};
    return stat(path, &path_info) == 0 && S_ISDIR(path_info.st_mode);
}

// Builds "<directory>/<UTC time now>.bin", e.g. dir/20261216T230000Z.bin.
std::string make_timestamped_file_path(const std::string& directory) {
    // Not time(): it reads a coarse clock that can still show the previous second
    // right at a rotation boundary.
    const time_t unix_seconds = static_cast<time_t>(read_clock_ns(CLOCK_REALTIME) / kNanosecondsPerSecond);
    tm utc_time{};
    gmtime_r(&unix_seconds, &utc_time);
    char file_name[32];
    std::strftime(file_name, sizeof(file_name), "%Y%m%dT%H%M%SZ.bin", &utc_time);
    return directory + "/" + file_name;
}

// Creates a new recording file and writes its header; the header is also
// returned through out_header. Returns nullptr on failure (after printing why).
// Mode "x" means an existing file is never overwritten.
std::FILE* open_recording_file(const std::string& file_path, uint64_t interval_ns, FileHeader& out_header) {
    std::FILE* file = std::fopen(file_path.c_str(), "wbx");
    if (!file) {
        std::perror(file_path.c_str());
        return nullptr;
    }

    out_header = FileHeader{};
    std::memcpy(out_header.magic, "PWRLOG1", 8);  // 7 characters + terminating NUL
    out_header.header_size = sizeof(FileHeader);
    out_header.record_size = sizeof(Sample);
    out_header.interval_ns = interval_ns;
    // Both clocks are recorded so readers can map sample times to wall-clock time.
    // start_monotonic_ns is on kTimestampClock, the same clock as the samples.
    out_header.start_realtime_ns = read_clock_ns(CLOCK_REALTIME);
    out_header.start_monotonic_ns = read_clock_ns(kTimestampClock);

    // Flush immediately so the header is on disk even if we die before the first flush.
    if (std::fwrite(&out_header, sizeof(out_header), 1, file) != 1 || std::fflush(file) != 0) {
        std::perror(file_path.c_str());
        std::fclose(file);
        return nullptr;
    }
    return file;
}

}  // namespace

int main(int argc, char** argv) {
    // -----------------------------------------------------------------------
    // Parse and validate command-line arguments
    // -----------------------------------------------------------------------
    if (argc < 2 || argc > 4) {
        std::fprintf(stderr, "usage: %s <output file | output dir> [interval_us] [rotate_s]\n", argv[0]);
        return 1;
    }
    const char* output_path = argv[1];

    const long int interval_us = argc >= 3 ? std::strtol(argv[2], nullptr, 10) : kDefaultIntervalMicroseconds;
    if (interval_us < kMinIntervalMicroseconds || interval_us > kMaxIntervalMicroseconds) {
        std::fprintf(stderr, "interval_us must be between 50 and 1000000\n");
        return 1;
    }
    const uint64_t sample_interval_ns = static_cast<uint64_t>(interval_us) * 1000;

    // A directory as the output path turns on rotation.
    const bool rotation_enabled = is_directory(output_path);
    const bool rotate_arg_given = argc == 4;
    const long int rotate_seconds = rotate_arg_given ? std::strtol(argv[3], nullptr, 10) : kDefaultRotateSeconds;
    if (rotate_arg_given && !rotation_enabled) {
        std::fprintf(stderr, "rotate_s needs an output directory\n");
        return 1;
    }
    if (rotate_seconds < 1 || rotate_seconds > kMaxRotateSeconds) {
        std::fprintf(stderr, "rotate_s must be between 1 and 604800\n");
        return 1;
    }

    // -----------------------------------------------------------------------
    // Open the GPIO line and the first recording file
    // -----------------------------------------------------------------------
    unsigned int gpio_line_offset = kDefaultGpioLineOffset;
    if (const char* line_override = std::getenv("PWRLOG_GPIO_LINE")) {
        gpio_line_offset = std::strtoul(line_override, nullptr, 10);
    }
    const int gpio_line_fd = open_gpio_input_line(gpio_line_offset);
    if (gpio_line_fd < 0) return 1;

    const std::string output_directory = rotation_enabled ? output_path : "";
    FileHeader current_header{};
    std::FILE* current_file = open_recording_file(
        rotation_enabled ? make_timestamped_file_path(output_directory) : output_path,
        sample_interval_ns, current_header);
    if (!current_file) return 1;
    bool no_errors = true;  // set false on any I/O failure; stops the loop

    std::signal(SIGINT, handle_stop_signal);
    std::signal(SIGTERM, handle_stop_signal);

    // -----------------------------------------------------------------------
    // Sampling loop
    // -----------------------------------------------------------------------
    // All times are in nanoseconds. next_sample_due_ns and next_rotation_due_ns
    // are on kSchedulingClock; sample.monotonic_ns and last_flush_ns are on
    // kTimestampClock. The first sample is due now, right after the header.
    uint64_t next_sample_due_ns = read_clock_ns(kSchedulingClock);
    uint64_t last_flush_ns = current_header.start_monotonic_ns;
    // With rotation off, the deadline is "never".
    uint64_t next_rotation_due_ns = rotation_enabled ? next_rotation_monotonic_ns(rotate_seconds) : UINT64_MAX;

    while (keep_running && no_errors) {
        // Sleep until an absolute deadline (not a relative delay) so that timing
        // error does not accumulate from one sample to the next.
        const timespec wake_time{static_cast<time_t>(next_sample_due_ns / kNanosecondsPerSecond),
                                 static_cast<long int>(next_sample_due_ns % kNanosecondsPerSecond)};
        const int sleep_result = clock_nanosleep(kSchedulingClock, TIMER_ABSTIME, &wake_time, nullptr);
        // Interrupted by a signal: go back and recheck keep_running.
        if (sleep_result == EINTR) continue;

        // Read the pin. mask = 1 selects line 0 of our one-line request.
        gpio_v2_line_values line_values{};
        line_values.mask = 1;
        if (ioctl(gpio_line_fd, GPIO_V2_LINE_GET_VALUES_IOCTL, &line_values) < 0) {
            std::perror("reading GPIO line");
            no_errors = false;
            break;
        }

        // Stamp the sample with the time it was actually taken, not the time it
        // was scheduled for, so scheduling jitter is visible in the data.
        Sample sample{};
        sample.monotonic_ns = read_clock_ns(kTimestampClock);
        sample.level = line_values.bits & 1;
        no_errors = std::fwrite(&sample, sizeof(sample), 1, current_file) == 1;

        // Flush once a second so a power cut loses little.
        if (sample.monotonic_ns - last_flush_ns >= kNanosecondsPerSecond) {
            no_errors = no_errors && std::fflush(current_file) == 0;
            last_flush_ns = sample.monotonic_ns;
        }

        // Rotate right after a sample, so the next slot lands in the new file.
        if (no_errors && read_clock_ns(kSchedulingClock) >= next_rotation_due_ns) {
            FileHeader new_header{};
            std::FILE* new_file = open_recording_file(make_timestamped_file_path(output_directory),
                                                      sample_interval_ns, new_header);
            if (new_file) {
                if (std::fclose(current_file) != 0) std::perror("closing finished recording");
                current_file = new_file;
                current_header = new_header;
            } else {
                // Keep logging to the old file rather than lose samples.
                std::fprintf(stderr, "rotation failed; continuing in the current file\n");
            }
            // Schedule the next rotation whether or not this one succeeded.
            next_rotation_due_ns = next_rotation_monotonic_ns(rotate_seconds);
        }

        // Schedule the next sample. If we fell behind, skip the missed slots
        // instead of reading in a burst.
        next_sample_due_ns += sample_interval_ns;
        const uint64_t time_after_sample_ns = read_clock_ns(kSchedulingClock);
        if (next_sample_due_ns <= time_after_sample_ns) {
            const uint64_t missed_slots = (time_after_sample_ns - next_sample_due_ns) / sample_interval_ns + 1;
            next_sample_due_ns += missed_slots * sample_interval_ns;
        }
    }

    // -----------------------------------------------------------------------
    // Shutdown
    // -----------------------------------------------------------------------
    if (std::fclose(current_file) != 0) no_errors = false;
    close(gpio_line_fd);
    if (!no_errors) std::fprintf(stderr, "logging stopped because of an error\n");
    return no_errors ? 0 : 1;
}
