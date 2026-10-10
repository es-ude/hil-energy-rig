cmake_minimum_required(VERSION 3.13)

# Beispiel-Firmwares fuer die Rig-Pfade, die der Selbsttest nicht erreicht
# (examples/README.md). Ein Build je DUT:
#   cmake -S examples -B examples/build/rp2040 -G Ninja -DPICO_SDK_PATH=... -DPICO_BOARD=pico
#   cmake -S examples -B examples/build/rp2350 -G Ninja -DPICO_SDK_PATH=... -DPICO_BOARD=pico2
set(PICO_BOARD pico CACHE STRING "Board type")

include(${PICO_SDK_PATH}/external/pico_sdk_import.cmake)

project(rig_examples C CXX ASM)
set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)

pico_sdk_init()

# rig_marker aus dem Firmware-Baum, nach pico_sdk_init() (Pico-Backend).
add_subdirectory(../firmware/rig_marker rig_marker)

foreach(fw rig_no_end rig_no_start)
    add_executable(${fw} ${fw}.c)
    target_link_libraries(${fw} pico_stdlib rig_marker)
    # Geflasht wird die .elf per openocd/SWD; stdio bleibt aus, die UART
    # gehoert dem Protokoll und die USB-Buchse des Pico bleibt leer.
    pico_enable_stdio_usb(${fw} 0)
    pico_enable_stdio_uart(${fw} 0)
endforeach()
