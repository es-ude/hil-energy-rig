# rig_marker: firmware side of the ODT energy rig protocol (INTERFACE-419.md).
# Pico backend when built inside a pico-sdk project, host backend otherwise.
add_library(rig_marker STATIC rig_marker.c)
target_include_directories(rig_marker PUBLIC ${CMAKE_CURRENT_LIST_DIR})
target_compile_features(rig_marker PUBLIC c_std_11)
if(TARGET pico_stdlib)
    target_sources(rig_marker PRIVATE rig_hw_pico.c)
    target_link_libraries(rig_marker PUBLIC pico_stdlib hardware_gpio hardware_uart hardware_clocks)
else()
    target_sources(rig_marker PRIVATE rig_hw_host.c)
endif()
