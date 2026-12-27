//
// Created by steve on 12/26/26.
//

#include <cstdio>
#include <ctime>
#include <iomanip>
#include <iostream>
#include <ostream>
#include <stdio.h>
#include <unistd.h>

int main() {
    long int prev_delta_ns = 0;
    long int drift = 0;
    while (1) {
        sleep(1);
        timespec raw_now;
        clock_gettime(CLOCK_MONOTONIC_RAW, &raw_now);
        long int raw_now_sec = raw_now.tv_sec;
        long int raw_now_ns = raw_now.tv_nsec;
        timespec ntp_now;
        clock_gettime(CLOCK_MONOTONIC, &ntp_now);
        long int ntp_now_sec = ntp_now.tv_sec;
        long int ntp_now_ns = ntp_now.tv_nsec;

        long int delta_sec = raw_now_sec - ntp_now_sec;
        long int delta_ns = delta_sec * 1000000000L + (raw_now_ns - ntp_now_ns);
        long int incremental_change = prev_delta_ns - delta_ns;
        if (prev_delta_ns != 0) {
            drift += incremental_change;
        }

        std::cout << std::setfill('0')
             << "raw: {" << raw_now_sec << "." << std::setw(9) << raw_now_ns << "}"
             << " ntp: {" << ntp_now_sec << "." << std::setw(9) << ntp_now_ns << "} "
            << " Δ: {" << delta_ns <<  " ns} "
            << " incremental drift: {" << incremental_change << "} "
            << " drift: {" << drift << "} "
        << std::endl;

        prev_delta_ns = delta_ns;
    }
}
