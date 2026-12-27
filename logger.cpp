/*
 * Timing explained
 * The system clock uses NTP: Network Time Protocol which nudges the system clock periodically to sync with network time globally.
 * If we use the systime, one of those nudges may make a zero cross look earlier/later than it actually was. So we need to use the
 * pi's internal clock which is based on a little quartz stone that vibrates at some rhythm. It's not perfect, it drifts ~1s a day but its
 * not going to drift much between gpio events. The gpio event does in fact come with a timestamp so we don't have to track that ourselves,
 * nor would we want to because our methodology here involves sleeping in poll() until the kernel has a GPIO event for us,
 * and we wouldn't want the time the thread took to wake to be in our measurement. The issue with the timestamp that the gpio header
 * reports is that it's the corrected NTP systime: __aligned_u64 timestamp_ns;
 * via gpio.h:
    struct gpio_v2_line_event {
	__aligned_u64 timestamp_ns;
	__u32 id;
	__u32 offset;
	__u32 seqno;
	__u32 line_seqno;
	__u32 padding[6];
};
 * So my idea to correct for this is to have a second sleepless thread running in the background that compares the NTP corrected time CLOCK_MONOTONIC
 * to CLOCK_MONOTONIC_RAW and then map one to the other. When I get the interrupt from the OS, we can use the CLOCK_MONOTONIC timestamp (timestamp_ns) as
 * the key for a CLOCK_MONOTONIC_RAW value which we can use to measure the time between zero cross signals.
 */
#include "log_format.h"

#include <errno.h>
#include <fcntl.h>
#include <iostream>
#include <limits.h>
#include <ostream>
#include <linux/gpio.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

constexpr uint64_t ratio = 1'000'000'000; //(ratio) 1 second = 1,000,000,000 nanoseconds

// Set by the signal handler, read by the main loop.
volatile sig_atomic_t stop_requested = 0;

void request_stop(int) {
    stop_requested = 1;
}

// Command-line arguments:
//   argv[0] = program's name
//   argv[1] = output dir for files
int main(int argc, char** argv) {
    if (argc != 2) {
        std::cerr << "logger only takes 1 argument: the output directory" << std::endl;
        return 1;
    }
    const char* output_directory = argv[1];
    const long int rotation_period_seconds = 3600;  // wtf does this do?

    // Linux I/O is done via file descriptors (fd)
    /*A file descriptor is an integer and it lives in a table (fd table) that is unique to each process on
     the computer. The int is an index of the array/table where the index's value is the I/O object.
     The kernel keeps one array for each process, and each slot holds a pointer to an open file object:
    your process's table (in kernel memory)
      [0] → keyboard / standard input
      [1] → standard output
      [2] → standard error
      [3] → GPIO line
      [4] → your recording file

        none of this is synchronized across processes so 3 in this process might have a different
        file object. Here file doesn't necessarily mean something on disk, though it could, it just means
        any struct you can do I/O on that's exposed by the kernel: GPIO pins, keyboards, actual disk files, etc.*/
    const int gpio_chip_fd = open("/dev/gpiochip0", O_RDONLY | O_CLOEXEC);
    if (gpio_chip_fd < 0) {
        perror("/dev/gpiochip0");
        return 1;
    }

    // Ask for line 17 as a pulled-down input, with an event on both edges.
    /*This declares a variable of the struct type gpio_v2_line_request (from linux/gpio.h). The {} sets every
     field to 0. It's a form we fill out: we write the fields we care about, then hand its address to the kernel.
     The kernel reads our fields and writes its answer into one more field of the same struct: .fd*/
    gpio_v2_line_request gpio_line_request{};

    /*offsets is an array with 64 slots, one per line we want. A "line" is one GPIO pin, and its "offset" is its
     number on this chip. We only fill slot 0. That slot number (not 17) is the bit number used later in
     initial_values.mask and initial_values.bits*/
    gpio_line_request.offsets[0] = 17;  // BCM GPIO17 trace runs to header pin 11
    gpio_line_request.num_lines = 1; //how many slots of offsets[] the kernel should read

    /*Each flag macro is a number with a single bit set, so | (bitwise or) packs several yes/no settings into
     one integer without them colliding:

        INPUT             0000 0000 0100   we read the pin, we don't drive it
        EDGE_RISING       0000 0001 0000   queue an event when it goes 0 → 1
        EDGE_FALLING      0000 0010 0000   queue an event when it goes 1 → 0
        BIAS_PULL_DOWN    0010 0000 0000   pull the pin to 0 when nothing is driving it
        all OR'd          0010 0011 0100*/
    gpio_line_request.config.flags = GPIO_V2_LINE_FLAG_INPUT | GPIO_V2_LINE_FLAG_BIAS_PULL_DOWN |
                                     GPIO_V2_LINE_FLAG_EDGE_RISING | GPIO_V2_LINE_FLAG_EDGE_FALLING;

    // Room for several seconds of edges in case a slow disk write delays us.
    /*This counts events, not bytes. It's the size of the queue in kernel memory where edges wait until we read()
     them. 1024 is the most the kernel will give; if the queue fills, the oldest event is thrown away*/
    gpio_line_request.event_buffer_size = 1024;

    /*A name tag so tools like gpioinfo can show who is using the pin. consumer is a 32 char array. strncpy copies
     at most 31 chars (size - 1), and the last one stays 0 (from the {} above) so the string is always terminated*/
    strncpy(gpio_line_request.consumer, "power_logger", sizeof(gpio_line_request.consumer) - 1);

    /*Sends the form to the kernel. Arg 1: the chip's fd. Arg 2: which operation we want. Arg 3: the address of
     our struct, so the kernel can read it and write into it. On success the kernel has set gpio_line_request.fd
     to a new file descriptor for this line, and edge detection is on. On failure (e.g. another program already
     has the pin) ioctl returns -1 and sets errno, which perror turns into a message*/
    if (ioctl(gpio_chip_fd, GPIO_V2_GET_LINE_IOCTL, &gpio_line_request) < 0) {
        perror("requesting GPIO line");
        return 1;
    }
    // The line has its own fd (gpio_line_request.fd), so the chip fd is no longer needed.
    close(gpio_chip_fd);
    const int gpio_line_file_descriptor = gpio_line_request.fd;

    // We're going to wait for interrupts for rising/falling edges from the OS instead of polling the pin.
    // This next section gets the level before the first edge.
    gpio_v2_line_values initial_values{};
    initial_values.mask = 1; //masks for the first (only) GPIO line we requested above

    // ioctl (io control) is a wrapper for all io in linux. So this check would exist if you where trying to
    // set up access to any file descriptor. It returns a negative number on fail (ex. its busy)
    //ioctl() operates on file descriptors based on the macro's value in the 2nd argument
    //the 2nd argument determines what the 3rd argument's type is. (uses [...] for argument 3) Because it's a wrapper
    //around any interface, argument 3 isn't known and totally depends on arguments 1 & 2. This is to make it easier
    //for people writing device drivers to have a generic interface for us to use.
    //GPIO_V2_LINE_GET_VALUES_IOCTL copies the pin's current state into initial_values address
    if (ioctl(gpio_line_file_descriptor, GPIO_V2_LINE_GET_VALUES_IOCTL, &initial_values) < 0) {
        perror("reading GPIO line"); //perror prints the actual error after the message we pass it
        return 1;
    }
    /*& [bitwise operator] compares two numbers bit by bit and keeps only the bits that are 1 in both.
     *The number 1 has only bit 0 (far right) set, so everything else is discarded:

        bits = 5     0101          bits = 4     0100
           1         0001             1         0001
        bits & 1     0001  → 1     bits & 1     0000  → 0

        initial_values.bits is a __u64 which is the kernel's uint64_t equivalent & they are both 8 byte
        ints so we can do bitwise operations on them safely.*/
    uint8_t current_level = initial_values.bits & 1; //set to either 1 or 0 depending on the kernel's response

    //todo: i will change all of this. I hate it
    FILE* current_file = nullptr;  // opened on the first pass of the loop
    uint64_t next_rotation_deadline_ns = 0;  // 0 = due immediately
    uint64_t last_flush_sample_clock_ns = 0;
    bool no_io_errors = true;  // set false on any I/O failure; stops the loop


    // this gpio_watch object is what the kernel sets to tell us something has changed.
    // "polling" is misleading here. POLLIN is a macro who's value is = 1 which means there is something interesting
    // to read.
    // happens. This gpio_watch.revents short int is what the kernel is going to write to when something interesting
    // happens. We set the file descriptor we want to watch in arg 1, what should wake the process from sleep in arg 2,
    // (a new poll | theres more macros in bits/poll.h that could be set to wake this program) and in argument 3 we
    // initialize it as any integer value. In our case, we're expecting .revents to return 1 (new poll event which
    // the POLLIN macro evaluates to), or 8 (error event which, the POLLERR macro evaluates to). While it *should
    // return one of the error codes, it can also return multiple. So it could xor 1 | 8 as 9 so, we'll need to
    // use a bitmask with bit to tease that out.
    pollfd gpio_watch{gpio_line_file_descriptor, POLLIN, 0};
    uint32_t last_event_number = 0;  // the kernel numbers this line's events from 1

    // On Ctrl+C (SIGINT) or SIGTERM, leave the loop so the recording is flushed and closed.
    // sa_flags stays 0 (no SA_RESTART), so a signal also cuts a sleeping poll() short.
    struct sigaction stop_action{};
    stop_action.sa_handler = request_stop;
    sigaction(SIGINT, &stop_action, nullptr);
    sigaction(SIGTERM, &stop_action, nullptr);

    // delta is CLOCK_MONOTONIC_RAW minus CLOCK_MONOTONIC. Each wake compares it with the previous wake's
    // to see how fast NTP is moving it. Take the first reading now so the first comparison is a real one.
    timespec raw_now{};
    clock_gettime(CLOCK_MONOTONIC_RAW, &raw_now);
    timespec ntp_now{};
    clock_gettime(CLOCK_MONOTONIC, &ntp_now);
    int64_t prev_delta_ns = static_cast<int64_t>(raw_now.tv_sec - ntp_now.tv_sec) * static_cast<int64_t>(ratio)
                            + (raw_now.tv_nsec - ntp_now.tv_nsec);
    int64_t prev_ntp_total_ns = static_cast<int64_t>(ntp_now.tv_sec) * static_cast<int64_t>(ratio) + ntp_now.tv_nsec;


    while (no_io_errors && !stop_requested) {
        // Start a new recording file: on the first pass, then every hour on the hour.
        timespec monotonic_now{};
        clock_gettime(CLOCK_MONOTONIC, &monotonic_now);
        const uint64_t monotonic_ns = static_cast<uint64_t>(monotonic_now.tv_sec) * ratio + monotonic_now.tv_nsec;

        if (monotonic_ns >= next_rotation_deadline_ns) {
            timespec system_now{};
            clock_gettime(CLOCK_REALTIME, &system_now);
            const uint64_t system_ns = (static_cast<uint64_t>(system_now.tv_sec) * ratio) + system_now.tv_nsec;
            timespec raw_now{};
            clock_gettime(CLOCK_MONOTONIC_RAW, &raw_now);
            const uint64_t raw_ns = (static_cast<uint64_t>(raw_now.tv_sec) * ratio) + raw_now.tv_nsec;

            // <output directory>/<UTC time>.bin, e.g. recordings/20261216T230000Z.bin
            tm utc_calendar_time{};
            gmtime_r(&system_now.tv_sec, &utc_calendar_time);
            char file_name[32];
            strftime(file_name, sizeof(file_name), "%Y%m%dT%H%M%SZ.bin", &utc_calendar_time);
            char file_path[PATH_MAX];
            snprintf(file_path, sizeof(file_path), "%s/%s", output_directory, file_name);

            FileHeader header{};
            memcpy(header.file_type_signature, "PWRLOG1", 8);  // 7 characters + terminating NUL
            header.header_size_bytes = sizeof(FileHeader);
            header.sample_size_bytes = sizeof(Sample);
            header.requested_sample_interval_ns = 0;  // 0 = one record per edge
            header.file_opened_system_time_unix_ns = system_ns;
            header.file_opened_sample_clock_ns = raw_ns;

            // Mode "x" means an existing file is never overwritten.
            FILE* new_file = fopen(file_path, "wbx");
            // Flush the header at once so it is on disk even if we die early.
            if (new_file && (fwrite(&header, sizeof(header), 1, new_file) != 1 || fflush(new_file) != 0)) {
                fclose(new_file);
                new_file = nullptr;
            }

            if (new_file) {
                const bool is_first_file = current_file == nullptr;
                if (!is_first_file && fclose(current_file) != 0) perror("closing finished recording");
                current_file = new_file;
                if (is_first_file) {
                    // Record the level we started with.
                    const Sample sample{raw_ns, current_level, {}};
                    no_io_errors = fwrite(&sample, sizeof(sample), 1, current_file) == 1;
                    last_flush_sample_clock_ns = raw_ns;
                }
            } else {
                perror(file_path);
                if (!current_file) {
                    no_io_errors = false;
                    break;
                }
                // Keep logging to the old file rather than lose data.
                fprintf(stderr, "rotation failed; continuing in the current file\n");
            }

            // Next hour boundary on the wall clock, expressed on the monotonic clock.
            const uint64_t rotation_period_ns = rotation_period_seconds * ratio;
            next_rotation_deadline_ns = monotonic_ns + (rotation_period_ns - system_ns % rotation_period_ns);
        }

        // Sleep until the pin changes, or for one second.
        const int ready = poll(&gpio_watch, 1, 1000);
        if (ready < 0) {
            // Interrupted by a signal: go back
            if (errno == EINTR) continue;
            perror("waiting for GPIO events");
            no_io_errors = false;
            break;
        }

        // Read both clocks on every wake, whether or not there are events.
        clock_gettime(CLOCK_MONOTONIC_RAW, &raw_now);
        const int64_t raw_now_sec = raw_now.tv_sec;
        const int64_t raw_now_ns = raw_now.tv_nsec;
        clock_gettime(CLOCK_MONOTONIC, &ntp_now);
        const int64_t ntp_now_sec = ntp_now.tv_sec;
        const int64_t ntp_now_ns = ntp_now.tv_nsec;

        const int64_t delta_sec = raw_now_sec - ntp_now_sec;
        const int64_t delta_ns = delta_sec * static_cast<int64_t>(ratio) + (raw_now_ns - ntp_now_ns);
        const int64_t incremental_change = prev_delta_ns - delta_ns;
        const int64_t ntp_total_ns = ntp_now_sec * static_cast<int64_t>(ratio) + ntp_now_ns;
        // Change in delta per nanosecond since the previous wake.
        const double delta_rate = -static_cast<double>(incremental_change) / (ntp_total_ns - prev_ntp_total_ns);

        uint64_t newest_record_ns = 0;
        if (ready == 0) {
            // Quiet for a second: record that the level has not changed.
            newest_record_ns = static_cast<uint64_t>(raw_now_sec) * ratio + raw_now_ns;
            const Sample sample{newest_record_ns, current_level, {}};
            no_io_errors = fwrite(&sample, sizeof(sample), 1, current_file) == 1;
        } else {
            gpio_v2_line_event events[64];
            const ssize_t bytes_read = read(gpio_line_file_descriptor, events, sizeof(events));
            if (bytes_read < static_cast<ssize_t>(sizeof(events[0]))) {
                if (bytes_read < 0 && errno == EINTR) continue;
                perror("reading GPIO events");
                no_io_errors = false;
                break;
            }

            const size_t event_count = static_cast<size_t>(bytes_read) / sizeof(events[0]);
            if (no_io_errors) {
                for (size_t i = 0; i < event_count; ++i) {
                    if (events[i].line_seqno > last_event_number + 1) {
                        fprintf(stderr, "lost %u GPIO events\n", events[i].line_seqno - last_event_number - 1);
                    }
                    last_event_number = events[i].line_seqno;
                    current_level = events[i].id == GPIO_V2_LINE_EVENT_RISING_EDGE; //0 or 1
                    // The kernel stamps each edge on CLOCK_MONOTONIC. Add the delta as it was at that moment
                    // to get the raw time. since_now is negative: the edge happened before the clocks were read.
                    const int64_t event_ntp_ns = static_cast<int64_t>(events[i].timestamp_ns);
                    const int64_t since_now = event_ntp_ns - ntp_total_ns;
                    const int64_t event_delta_ns = delta_ns + static_cast<int64_t>(delta_rate * since_now);
                    newest_record_ns = static_cast<uint64_t>(event_ntp_ns + event_delta_ns);
                    const Sample sample{newest_record_ns, current_level, {}};
                    no_io_errors = fwrite(&sample, sizeof(sample), 1, current_file) == 1;
                }
            }
        }

        prev_delta_ns = delta_ns;
        prev_ntp_total_ns = ntp_total_ns;

        // Flush once a second. This hands the data to the kernel, which writes
        // it to the card later, so a power cut can still lose about 30 seconds.
        if (newest_record_ns >= last_flush_sample_clock_ns + ratio) {
            no_io_errors = no_io_errors && fflush(current_file) == 0;
            last_flush_sample_clock_ns = newest_record_ns;
        }
    }

    // -----------------------------------------------------------------------
    // Shutdown
    // -----------------------------------------------------------------------
    if (current_file && fclose(current_file) != 0) no_io_errors = false;
    close(gpio_line_file_descriptor);
    if (!no_io_errors) fprintf(stderr, "logging stopped because of an error\n");
    return no_io_errors ? 0 : 1;
}
