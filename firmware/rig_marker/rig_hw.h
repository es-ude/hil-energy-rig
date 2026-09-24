/* Hardware seam of rig_marker: one implementation per platform. */
#ifndef RIG_HW_H
#define RIG_HW_H
#include <stddef.h>
#include <stdint.h>
#include "rig_marker.h"

void     rig_hw_init(const rig_config_t *cfg);     /* clock, UART, LED off, DWT */
void     rig_hw_chan_init(uint8_t pin_d0);         /* D0..D7 = pin_d0..pin_d0+7: output, low */
void     rig_hw_chan_put(uint8_t mask, uint8_t value); /* one register write */
uint64_t rig_hw_now_us(void);
uint32_t rig_hw_cycles(void);                      /* 0 when no cycle counter */
int      rig_hw_dwt_available(void);
uint32_t rig_hw_sys_clk_khz(void);                 /* the clock actually running */
const char *rig_hw_chip_name(void);
void     rig_hw_uart_write(const char *buf, size_t n);
#endif
