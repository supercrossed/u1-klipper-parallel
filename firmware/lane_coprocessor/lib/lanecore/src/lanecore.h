// lanecore - portable lane motor controller core
//
// Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
//
// This file may be distributed under the terms of the GNU GPLv3 license.
//
// Hardware independent part of the lane coprocessor firmware:
//   * line protocol (see docs/Parallel_Coprocessor.md)
//   * online trapezoid motion per channel (re-targetable at any time)
//   * sensor polling with debounce, sensor or host (XTRIG) stopped seeks
//
// The HAL (Arduino main.cpp, or the host test harness) provides the
// functions declared at the bottom and calls lanecore_update() as often as
// possible (every 20-100us) plus lanecore_handle_line() for every
// received line.
#ifndef LANECORE_H
#define LANECORE_H

#include <stdint.h>

#define LANECORE_VERSION "1"
#define LANECORE_MAX_CHANNELS 8
#define LANECORE_MAX_SENSORS 16

struct lanecore_channel_cfg {
    float steps_per_mm;     // microsteps per mm of filament
    float max_velocity;     // mm/s (safety clamp)
    float max_accel;        // mm/s^2 (safety clamp)
};

void lanecore_init(int channels, const struct lanecore_channel_cfg *cfg,
                   int sensors, uint32_t debounce_us);
void lanecore_update(uint32_t now_us);
void lanecore_handle_line(const char *line, uint32_t now_us);

// Introspection (tests / status)
double lanecore_position_mm(int ch);
int lanecore_busy(int ch);

// ---- HAL hooks (implemented by the platform) ----
void hal_step(int ch);                  // one step pulse
void hal_dir(int ch, int forward);      // set direction (1 = forward)
void hal_enable(int ch, int on);        // driver enable
int hal_read_sensor(int idx);           // raw sensor state (1 = triggered)
void hal_send_line(const char *line);   // send one protocol line (no \n)

#endif
