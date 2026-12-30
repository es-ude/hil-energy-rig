cmake_minimum_required(VERSION 3.13)

# The DUT is a Pico 1 (RP2040). For a Pico 2 configure with -DPICO_BOARD=pico2;
# the SDK derives PICO_PLATFORM from it.
# RISC-V (RP2350 Hazard3): -DPICO_PLATFORM=rp2350-riscv -DPICO_BOARD=pico2 in a
# build directory of its own (switching the platform inside one is a CMake
# FATAL_ERROR), plus -DPICO_TOOLCHAIN_PATH=<dir> -DPICO_GCC_TRIPLE=riscv32-pico-elf.
set(PICO_BOARD pico CACHE STRING "Board type")

include(${PICO_SDK_PATH}/external/pico_sdk_import.cmake)

project(rig_selftest C CXX ASM)
set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)

pico_sdk_init()

# Protocol core and Pico backend (rig_marker selects rig_hw_pico.c itself
# as soon as pico_stdlib exists -- i.e. only after pico_sdk_init()).
add_subdirectory(rig_marker)

add_executable(rig_selftest rig_selftest.c)

target_link_libraries(rig_selftest pico_stdlib rig_marker)

# We flash the .elf via openocd/SWD -- no UF2, no picotool needed.
# stdio over USB would be a rig error here: the Pico's USB socket stays empty.
# Arithmetic type of the measurement point: -DRIG_WORK_INT=1 builds the integer variant.
set(RIG_WORK_INT 0 CACHE STRING "1 = integer work instead of float")
target_compile_definitions(rig_selftest PRIVATE RIG_WORK_INT=${RIG_WORK_INT})

pico_enable_stdio_usb(rig_selftest 0)
pico_enable_stdio_uart(rig_selftest 0)
