// Lane coprocessor firmware (Arduino: ESP32 / ESP32-S3 / RP2040)
//
// Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
//
// This file may be distributed under the terms of the GNU GPLv3 license.
//
// Runs lane steppers on their own timeline, controlled by Klipper's
// [lane_coprocessor] module over USB serial.  The motion core runs in a
// tight loop (no floating point inside interrupts), the protocol is
// handled between motion updates.
#include <Arduino.h>
#include "config.h"
#include "lanecore.h"

static char linebuf[160];
static size_t linelen;

void hal_step(int ch) {
    digitalWrite(PIN_STEP[ch], HIGH);
    delayMicroseconds(STEP_PULSE_US);
    digitalWrite(PIN_STEP[ch], LOW);
}
void hal_dir(int ch, int forward) {
    bool level = forward ? true : false;
    if (INVERT_DIR[ch]) level = !level;
    digitalWrite(PIN_DIR[ch], level ? HIGH : LOW);
    delayMicroseconds(STEP_PULSE_US);
}
void hal_enable(int ch, int on) {
    bool level = on ? !EN_ACTIVE_LOW : EN_ACTIVE_LOW;
    digitalWrite(PIN_EN[ch], level ? HIGH : LOW);
}
int hal_read_sensor(int idx) {
    int v = digitalRead(PIN_SENSOR[idx]);
    return SENSOR_ACTIVE_LOW[idx] ? (v == LOW) : (v == HIGH);
}
void hal_send_line(const char *line) {
    Serial.println(line);
}

void setup() {
    Serial.begin(SERIAL_BAUD);
    struct lanecore_channel_cfg cfg[NUM_CHANNELS];
    for (int i = 0; i < NUM_CHANNELS; i++) {
        pinMode(PIN_STEP[i], OUTPUT);
        pinMode(PIN_DIR[i], OUTPUT);
        pinMode(PIN_EN[i], OUTPUT);
        digitalWrite(PIN_STEP[i], LOW);
        hal_enable(i, 0);
        cfg[i].steps_per_mm = STEPS_PER_MM[i];
        cfg[i].max_velocity = MAX_VELOCITY[i];
        cfg[i].max_accel = MAX_ACCEL[i];
    }
    for (int i = 0; i < NUM_SENSORS; i++)
        pinMode(PIN_SENSOR[i], SENSOR_PULLUP ? INPUT_PULLUP : INPUT);
    lanecore_init(NUM_CHANNELS, cfg, NUM_SENSORS, SENSOR_DEBOUNCE_US);
}

void loop() {
    // Motion first - keep the loop tight
    lanecore_update(micros());
    while (Serial.available()) {
        int c = Serial.read();
        if (c == '\n' || c == '\r') {
            if (linelen) {
                linebuf[linelen] = 0;
                lanecore_handle_line(linebuf, micros());
                linelen = 0;
            }
        } else if (linelen < sizeof(linebuf) - 1) {
            linebuf[linelen++] = (char)c;
        }
        lanecore_update(micros());
    }
}
