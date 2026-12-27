cmake_minimum_required(VERSION 3.16)
project(power_logger LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()

add_executable(logger logger.cpp)
target_include_directories(logger PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
target_compile_options(logger PRIVATE -Wall -Wextra)
# zlib: gzopen, gzwrite and gzclose
find_package(ZLIB REQUIRED)
target_link_libraries(logger PRIVATE ZLIB::ZLIB)

# Prints CLOCK_MONOTONIC_RAW next to CLOCK_MONOTONIC.
add_executable(clock_test clock_test.cpp)
target_compile_options(clock_test PRIVATE -Wall -Wextra)

# macOS has no <linux/gpio.h>. Point the compiler, and so the IDE, at a copy of the Pi's headers.
if(APPLE)
    target_compile_options(logger PRIVATE
            --target=aarch64-linux-gnu "--sysroot=$ENV{HOME}/.local/share/linux-sysroot")
endif()

# The pigpio version. Only built where the pigpio library is installed (the Pi).
find_library(PIGPIO_LIBRARY pigpio)
find_path(PIGPIO_INCLUDE_DIR pigpio.h)
if(PIGPIO_LIBRARY AND PIGPIO_INCLUDE_DIR)
    find_package(Threads REQUIRED)
    add_executable(logger_pigpio logger_pigpio.cpp)
    target_include_directories(logger_pigpio PRIVATE ${CMAKE_CURRENT_SOURCE_DIR} ${PIGPIO_INCLUDE_DIR})
    target_compile_options(logger_pigpio PRIVATE -Wall -Wextra)
    target_link_libraries(logger_pigpio PRIVATE ${PIGPIO_LIBRARY} Threads::Threads)
else()
    message(STATUS "pigpio not found; skipping logger_pigpio")
endif()
