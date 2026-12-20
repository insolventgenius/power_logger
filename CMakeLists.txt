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
