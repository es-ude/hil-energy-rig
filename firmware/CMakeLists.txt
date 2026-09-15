cmake_minimum_required(VERSION 3.13)

# DUT ist ein Pico 1 (RP2040). Fuer ein Pico 2 mit -DPICO_BOARD=pico2
# konfigurieren; PICO_PLATFORM leitet die SDK daraus ab.
set(PICO_BOARD pico CACHE STRING "Board type")

include(${PICO_SDK_PATH}/external/pico_sdk_import.cmake)

project(rig_selftest C CXX ASM)
set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)

pico_sdk_init()

# Protokollkern und Pico-Backend (rig_marker waehlt rig_hw_pico.c selbst,
# sobald pico_stdlib existiert -- also erst nach pico_sdk_init()).
add_subdirectory(rig_marker)

add_executable(rig_selftest rig_selftest.c)

target_link_libraries(rig_selftest pico_stdlib rig_marker)

# Wir flashen die .elf per openocd/SWD -- kein UF2, kein picotool noetig.
# stdio ueber USB waere hier ein Rig-Fehler: die USB-Buchse des Pico bleibt leer.
# Rechentyp des Messpunkts: -DRIG_WORK_INT=1 baut die Integer-Variante.
set(RIG_WORK_INT 0 CACHE STRING "1 = Integer-Arbeit statt Float")
target_compile_definitions(rig_selftest PRIVATE RIG_WORK_INT=${RIG_WORK_INT})
# Verdrahtungsabnahme der oberen Kanaele: -DRIG_SELFTEST_HI=1 -> GP6..GP9 auf D4..D7.
set(RIG_SELFTEST_HI 0 CACHE STRING "1 = Marker auf GP6..GP9 -> D4..D7")
target_compile_definitions(rig_selftest PRIVATE RIG_SELFTEST_HI=${RIG_SELFTEST_HI})

pico_enable_stdio_usb(rig_selftest 0)
pico_enable_stdio_uart(rig_selftest 0)
