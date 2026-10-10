cmake_minimum_required(VERSION 3.13)

# Example firmwares (examples/README.md): a complete benchmark and the test
# firmwares for rig paths the selftest cannot reach. One build per DUT:
#   cmake -S examples -B examples/build/rp2040 -G Ninja -DPICO_SDK_PATH=... -DPICO_BOARD=pico
#   cmake -S examples -B examples/build/rp2350 -G Ninja -DPICO_SDK_PATH=... -DPICO_BOARD=pico2
set(PICO_BOARD pico CACHE STRING "Board type")

include(${PICO_SDK_PATH}/external/pico_sdk_import.cmake)

project(rig_examples C CXX ASM)
set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)

pico_sdk_init()

# rig_marker from the firmware tree, after pico_sdk_init() (Pico backend).
add_subdirectory(../firmware/rig_marker rig_marker)

foreach(fw bench_crc32 rig_no_end rig_no_start)
    add_executable(${fw} ${fw}.c)
    target_link_libraries(${fw} pico_stdlib rig_marker)
    # The .elf is flashed via openocd/SWD; stdio stays off, the UART belongs
    # to the protocol and the Pico's USB socket stays empty.
    pico_enable_stdio_usb(${fw} 0)
    pico_enable_stdio_uart(${fw} 0)
endforeach()
