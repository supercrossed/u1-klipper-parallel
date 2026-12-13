// Lane coprocessor board configuration - EDIT FOR YOUR WIRING
//
// Each channel drives one lane stepper (STEP/DIR/EN on a TMC2209 or
// similar).  Sensors are plain switches / optical sensors (1 = filament
// present / triggered after inversion).
#ifndef LANE_CONFIG_H
#define LANE_CONFIG_H

#define SERIAL_BAUD 115200
#define SENSOR_DEBOUNCE_US 2000
#define STEP_PULSE_US 2

#define NUM_CHANNELS 2
#define NUM_SENSORS 4

#if defined(ARDUINO_ARCH_RP2040)
// Raspberry Pi Pico / RP2040 defaults
static const int PIN_STEP[NUM_CHANNELS] = {2, 6};
static const int PIN_DIR[NUM_CHANNELS]  = {3, 7};
static const int PIN_EN[NUM_CHANNELS]   = {4, 8};
static const int PIN_SENSOR[NUM_SENSORS] = {10, 11, 12, 13};
#elif defined(CONFIG_IDF_TARGET_ESP32S3)
// ESP32-S3 defaults (GPIO 22-25 do not exist, 26-37 are used by the flash)
static const int PIN_STEP[NUM_CHANNELS] = {4, 7};
static const int PIN_DIR[NUM_CHANNELS]  = {5, 15};
static const int PIN_EN[NUM_CHANNELS]   = {6, 16};
static const int PIN_SENSOR[NUM_SENSORS] = {10, 11, 12, 13};
#else
// ESP32 defaults.  GPIO 34-39 have no internal pull-up: do not use them
// for plain switches.  ESP32-WROVER modules: 16 and 17 are used by PSRAM.
static const int PIN_STEP[NUM_CHANNELS] = {25, 32};
static const int PIN_DIR[NUM_CHANNELS]  = {26, 33};
static const int PIN_EN[NUM_CHANNELS]   = {27, 14};
static const int PIN_SENSOR[NUM_SENSORS] = {16, 17, 18, 19};
#endif

static const bool INVERT_DIR[NUM_CHANNELS] = {false, false};
static const bool EN_ACTIVE_LOW = true;          // TMC drivers: EN low = on
static const bool SENSOR_ACTIVE_LOW[NUM_SENSORS] = {true, true, true, true};
static const bool SENSOR_PULLUP = true;

// steps per mm = (full steps * microsteps) / rotation_distance
// e.g. 200 * 16 / 22.6 = 141.6 for a BMG style drive gear
static const float STEPS_PER_MM[NUM_CHANNELS] = {141.6f, 141.6f};
static const float MAX_VELOCITY[NUM_CHANNELS] = {150.f, 150.f};  // mm/s
static const float MAX_ACCEL[NUM_CHANNELS]    = {3000.f, 3000.f};// mm/s^2

#endif
