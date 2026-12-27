
#include "log_format.h"

#include <errno.h>
#include <fcntl.h>
#include <iostream>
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

constexpr int64_t ratio = 1'000'000'000; //(ratio) 1 second = 1,000,000,000 nanoseconds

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
    std::string output_directory = std::string(argv[1]);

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
        file object in another process. Here, file doesn't necessarily mean something on disk, though it could,
        it just means any struct you can do I/O on that's exposed by the kernel: GPIO pins, keyboards,
        actual disk files, etc.

        First, we get the fd of the gpio controller. Arg 1 of open() is a real path, but it is not a file
        with data stored on disk. /dev/gpiochip0 is a "character device" node: a filesystem entry holding two
        numbers (major, minor) that tell the kernel which driver and which device it stands for. open() on it
        connects our fd to the GPIO driver, and we then talk to the driver with ioctl() on that fd.
    */

    const int gpio_chip_fd = open("/dev/gpiochip0", O_RDONLY | O_CLOEXEC);
    if (gpio_chip_fd < 0) {
        perror("/dev/gpiochip0");
        return 1;
    }

    // Ask for line 17 as a pulled-down input, with an event on both edges.
    /*This declares a variable of the struct type gpio_v2_line_request (from linux/gpio.h). The {} sets every
     field to 0. */
    gpio_v2_line_request gpio_line_request{};

    /*offsets is an array with 64 slots, one per line we want. A "line" is one GPIO pin, and its "offset" is its
     number on this chip. We only fill slot 0.*/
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
    // The gpio line 17 has its own fd (gpio_line_request.fd), so we can free the controller now that we have an fd for the line
    close(gpio_chip_fd);
    const int gpio_line_file_descriptor = gpio_line_request.fd;

    // We're going to wait for interrupts for rising/falling edges from the OS instead of polling the pin.
    // Nothing is recorded until the first edge arrives, so the level is always one an event reported.
    uint8_t current_level = 0;  // set by each edge event

    int io_error = 0;  // 0 = good, otherwise the errno value of the I/O failure; stops the loop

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
    struct sigaction stop_action{}; //struct keyword here bc it clashes with a fn name in linux
    stop_action.sa_handler = request_stop;
    sigaction(SIGINT, &stop_action, nullptr);
    sigaction(SIGTERM, &stop_action, nullptr);

    /*
     * Timing explained
     * The system clock uses NTP: Network Time Protocol which nudges the system clock periodically to sync with network time globally.
     * If we use the systime, one of those nudges may make a zero cross look earlier/later than it actually was. So we need to use the
     * pi's internal clock which is based on a little quartz stone that vibrates at some rhythm. It's not perfect, it drifts ~1s a day but its
     * not going to drift much between gpio events. The gpio event does in fact come with a timestamp so we don't have to track that ourselves,
     * nor would we want to because our methodology here involves sleeping in poll() until the kernel has a GPIO event for us,
     * which means that the time the thread takes to wake up would be cooked into our measurement. The issue with the timestamp that the gpio header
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

     * So we need some way to approximate how what the CLOCK_MONOTONIC_RAW  read at the time of the gpio event. Obviously dedicated hardware
     * would be the best thing, but we don't have that. The solution I have come up with is to keep the CLOCK_MONOTONIC_RAW and
     * CLOCK_MONOTONIC timestamps everytime the thread wakes up, figure out that difference, which gives us the accum drift from boot until now,
     * and then we do that calc again on the next wake. Now that we have the accum drift at two points in time, we can solve for the
     * incremental drift between the last wakeup and this one and use that as a factor in our calc so that we can get the timestamp
     * closer to what the raw reading was.
     */
    // Carried from one wake to the next, to see how fast NTP is moving delta_ns (raw minus ntp).
    long int prev_delta_ns = 0;  // 0 = no previous wake yet
    long int prev_ntp_now_sec = 0;
    long int prev_ntp_now_ns = 0;


    while (io_error == 0 && !stop_requested) {
        // Start a new recording file: on the first pass, then every hour on the hour.
        timespec monotonic_now{};
        clock_gettime(CLOCK_MONOTONIC, &monotonic_now);

        // Sleep until the pin changes, or for one second.
        const int ready = poll(&gpio_watch, 1, 1000); //returns 0 for no event (1s expired) and 1 for a new event
        if (ready < 0) {
            // Interrupted by a signal: go back
            if (errno == EINTR) continue;
            io_error = errno;  // saved first: perror() may change errno
            perror("waiting for GPIO events");
            break;
        }

        // CLOCK_MONOTONIC is the NTP corrected clock and CLOCK_MONOTONIC_RAW is the uncorrected clock. Both count upwards starting at boot
        timespec raw_now;
        clock_gettime(CLOCK_MONOTONIC_RAW, &raw_now);
        long int raw_now_sec = raw_now.tv_sec;
        long int raw_now_ns = raw_now.tv_nsec;
        timespec ntp_now;
        clock_gettime(CLOCK_MONOTONIC, &ntp_now);
        long int ntp_now_sec = ntp_now.tv_sec;
        long int ntp_now_ns = ntp_now.tv_nsec;
        // CLOCK_REALTIME is the system clock that counts up from 1970, not boot
        timespec wall_clock;
        clock_gettime(CLOCK_REALTIME, &wall_clock);
        long int wall_clock_s = wall_clock.tv_sec;
        long int wall_clock_ns = wall_clock.tv_nsec;

        long int delta_sec = raw_now_sec - ntp_now_sec;
        long int delta_ns = delta_sec * ratio + (raw_now_ns - ntp_now_ns); //returns a nominal drift value for the entirety of the computer's uptime
        long int incremental_change = prev_delta_ns - delta_ns; //compares that large nominal value to the prev thread's wakeup to get an incremental drift value
        if (prev_delta_ns == 0) {
            incremental_change = 0;  // first wake: nothing to compare with
        }

        uint64_t newest_record_ns = 0;
        if (ready == 0 && last_event_number == 0) {
            // No edge yet, so there is no level to record.
        } else if (ready == 0) {
            // Quiet for a second: record that the level has not changed.
            newest_record_ns = raw_now_sec * ratio + raw_now_ns;
            //todo: write state to disk
        } else {
            gpio_v2_line_event events[64];//an array of events to consume multiple if they exist in the kernel's que
            const ssize_t bytes_read = read(gpio_line_file_descriptor, events, sizeof(events)); //consumes the que
            if (bytes_read < static_cast<ssize_t>(sizeof(events[0]))) {
                if (bytes_read < 0 && errno == EINTR) {
                    continue;
                }
                // A short read is a failure too, but it does not set errno.
                io_error = bytes_read < 0 ? errno : EIO;
                perror("reading GPIO events");
                break;
            }

            const size_t event_count = bytes_read / sizeof(events[0]);
            // Time since the previous wake: the period incremental_change built up over.
            long int current_ntp_time_minus_prev_ntp_wake_time = (ntp_now_sec - prev_ntp_now_sec) * ratio + (ntp_now_ns - prev_ntp_now_ns);
            if (io_error == 0) {
                for (size_t i = 0; i < event_count; ++i) {
                    if (events[i].line_seqno > last_event_number + 1) {
                        fprintf(stderr, "lost %u GPIO events\n", events[i].line_seqno - last_event_number - 1);
                    }
                    //events for GPIO line 17 are tracked by an incremented integer "line sequence number"
                    last_event_number = events[i].line_seqno; //refers to the GPIO line 17 that we requested. Technically we could have requested multiple lines.
                    current_level = events[i].id == GPIO_V2_LINE_EVENT_RISING_EDGE; //0 or 1
                    // The kernel stamps each edge on CLOCK_MONOTONIC (the ntp clock).
                    // since_now_ns is negative: the edge happened before the clocks were read.
                    long int timestamp_minus_current_ntp_time = events[i].timestamp_ns - (ntp_now_sec * ratio + ntp_now_ns);
                    // The part of incremental_change that falls between the edge and now. Multiply before
                    // dividing, because in integers incremental_change / ntp_elapsed_ns alone would be 0.
                    long int correction_ns = incremental_change * timestamp_minus_current_ntp_time / current_ntp_time_minus_prev_ntp_wake_time;
                    newest_record_ns = events[i].timestamp_ns + delta_ns - correction_ns;
                }
            }
        }

        prev_delta_ns = delta_ns;
        prev_ntp_now_sec = ntp_now_sec;
        prev_ntp_now_ns = ntp_now_ns;

    }

    // -----------------------------------------------------------------------
    // Shutdown
    // -----------------------------------------------------------------------
    close(gpio_line_file_descriptor);
    if (io_error != 0) fprintf(stderr, "logging stopped because of an error\n");
    return io_error;
}
