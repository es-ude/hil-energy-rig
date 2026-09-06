# rig_marker: firmware side of the ODT energy rig protocol (INTERFACE-419.md).
# Pico backend when built inside a pico-sdk project, host backend otherwise.
add_library(rig_marker STATIC rig_marker.c)
target_include_directories(rig_marker PUBLIC ${CMAKE_CURRENT_LIST_DIR})
target_compile_features(rig_marker PUBLIC c_std_11)
# The selection is order-sensitive: pico_stdlib only exists after pico_sdk_init().
# Resolved earlier (e.g. FetchContent before the SDK), a Pico build would silently
# get the host backend, so refuse instead of guessing.
if(DEFINED PICO_SDK_PATH AND NOT TARGET pico_stdlib)
    message(FATAL_ERROR "rig_marker: add_subdirectory(rig_marker) must come after pico_sdk_init() (PICO_SDK_PATH is set but pico_stdlib does not exist yet)")
endif()
if(TARGET pico_stdlib)
    message(STATUS "rig_marker backend: pico")
    target_sources(rig_marker PRIVATE rig_hw_pico.c)
    target_link_libraries(rig_marker PUBLIC pico_stdlib hardware_gpio hardware_uart hardware_clocks)
else()
    message(STATUS "rig_marker backend: host")
    target_sources(rig_marker PRIVATE rig_hw_host.c)
endif()
