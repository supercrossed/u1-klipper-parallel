// lanecore - portable lane motor controller core
//
// Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
//
// This file may be distributed under the terms of the GNU GPLv3 license.
#include "lanecore.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { M_IDLE = 0, M_MOVE, M_SEEK };

struct chan {
    struct lanecore_channel_cfg cfg;
    int32_t step_pos;       // steps
    double pos;             // mm (commanded, continuous)
    double v;               // mm/s signed
    double target;          // mm
    double vmax, accel;     // active limits
    double seek_speed;      // final approach speed
    double seek_switch;     // position where the slow approach starts
    int dir_sign;           // direction of the active request
    int mode;
    int32_t rid;
    int sensor;             // sensor index for seeks (-1 = host XTRIG)
    int trigger;            // trigger state
    double offset;          // move past the trigger point
    int triggered;
    int stop_requested;
    int last_dir;
    int enabled;
};

struct sens {
    int raw, state;
    uint32_t change_us;
};

static struct chan chans[LANECORE_MAX_CHANNELS];
static struct sens sensors[LANECORE_MAX_SENSORS];
static int nchan, nsens;
static uint32_t debounce;
static uint32_t last_us;
static int have_last;

void
lanecore_init(int channels, const struct lanecore_channel_cfg *cfg,
              int nsensors, uint32_t debounce_us)
{
    memset(chans, 0, sizeof(chans));
    memset(sensors, 0, sizeof(sensors));
    nchan = channels > LANECORE_MAX_CHANNELS ? LANECORE_MAX_CHANNELS
                                             : channels;
    nsens = nsensors > LANECORE_MAX_SENSORS ? LANECORE_MAX_SENSORS
                                            : nsensors;
    debounce = debounce_us;
    for (int i = 0; i < nchan; i++) {
        chans[i].cfg = cfg[i];
        chans[i].sensor = -1;
        chans[i].last_dir = -1;
    }
    for (int i = 0; i < nsens; i++)
        sensors[i].raw = sensors[i].state = hal_read_sensor(i);
    have_last = 0;
}

static void
sendf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

#include <stdarg.h>
static void
sendf(const char *fmt, ...)
{
    char buf[128];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    hal_send_line(buf);
}

static void
finish(struct chan *c, int ch, const char *result)
{
    if (c->mode != M_IDLE)
        sendf("DONE %ld %s %.3f", (long)c->rid, result, c->pos);
    c->mode = M_IDLE;
    c->v = 0.;
    c->target = c->pos;
}

static void
retarget(struct chan *c, double target, double speed)
{
    c->target = target;
    c->vmax = speed;
    c->seek_switch = target;   // no further speed changes
}

static void
note_trigger(struct chan *c)
{
    if (c->triggered)
        return;
    c->triggered = 1;
    double tgt = c->pos + c->dir_sign * c->offset;
    retarget(c, tgt, c->seek_speed > 0. ? c->seek_speed : c->vmax);
}

// Advance one channel by dt seconds
static void
chan_update(struct chan *c, int ch, double dt)
{
    if (c->mode == M_IDLE)
        return;
    double vmax = c->vmax;
    // Slow approach for seeks once past the switch point
    if (c->mode == M_SEEK && !c->triggered
        && (c->pos - c->seek_switch) * c->dir_sign >= 0.)
        vmax = c->seek_speed;
    double d = c->target - c->pos;
    double a = c->accel;
    double s = d > 0. ? 1. : (d < 0. ? -1. : 0.);
    double vs = c->v * s;          // speed towards the target
    double stop_d = c->v * c->v / (2. * a);
    double want;
    if (s == 0. || vs < 0.) {
        // At target or moving away: decelerate towards zero
        want = 0.;
    } else if (stop_d >= fabs(d)) {
        want = 0.;                 // must decelerate now
    } else {
        want = s * vmax;
    }
    if (c->stop_requested)
        want = 0.;
    double dv = a * dt;
    if (c->v < want)
        c->v = (c->v + dv > want) ? want : c->v + dv;
    else if (c->v > want)
        c->v = (c->v - dv < want) ? want : c->v - dv;
    double np = c->pos + c->v * dt;
    // Do not cross the target when arriving
    if (!c->stop_requested && s != 0. && (c->target - np) * s < 0.
        && fabs(c->v) <= dv * 2. + 1e-9) {
        np = c->target;
        c->v = 0.;
    }
    c->pos = np;
    // Emit steps
    int32_t want_steps = (int32_t)lround(c->pos * c->cfg.steps_per_mm);
    while (c->step_pos != want_steps) {
        int fwd = want_steps > c->step_pos;
        if (fwd != c->last_dir) {
            hal_dir(ch, fwd);
            c->last_dir = fwd;
        }
        hal_step(ch);
        c->step_pos += fwd ? 1 : -1;
    }
    // Completion
    if (c->stop_requested && fabs(c->v) < 1e-9) {
        c->stop_requested = 0;
        finish(c, ch, "stopped");
        return;
    }
    if (fabs(c->target - c->pos) < 0.5 / c->cfg.steps_per_mm
        && fabs(c->v) < 1e-6) {
        c->pos = c->target;
        if (c->mode == M_SEEK)
            finish(c, ch, c->triggered ? "triggered" : "not_triggered");
        else
            finish(c, ch, "ok");
    }
}

void
lanecore_update(uint32_t now_us)
{
    if (!have_last) {
        last_us = now_us;
        have_last = 1;
        return;
    }
    uint32_t delta = now_us - last_us;
    if (!delta)
        return;
    last_us = now_us;
    double dt = delta * 1e-6;
    if (dt > 0.01)
        dt = 0.01;
    // Sensors (debounced)
    for (int i = 0; i < nsens; i++) {
        struct sens *s = &sensors[i];
        int raw = hal_read_sensor(i);
        if (raw != s->raw) {
            s->raw = raw;
            s->change_us = now_us;
        }
        if (s->raw != s->state && now_us - s->change_us >= debounce) {
            s->state = s->raw;
            sendf("EV %d %d", i, s->state);
            for (int ch = 0; ch < nchan; ch++) {
                struct chan *c = &chans[ch];
                if (c->mode == M_SEEK && c->sensor == i
                    && s->state == c->trigger)
                    note_trigger(c);
            }
        }
    }
    for (int ch = 0; ch < nchan; ch++)
        chan_update(&chans[ch], ch, dt);
}

static double
clampd(double v, double lo, double hi)
{
    return v < lo ? lo : (v > hi ? hi : v);
}

static void
start(struct chan *c, int ch, int mode, long rid, double dist, double speed,
      double accel)
{
    if (c->mode != M_IDLE)
        finish(c, ch, "cancelled");
    if (!c->enabled) {
        hal_enable(ch, 1);
        c->enabled = 1;
    }
    c->mode = mode;
    c->rid = rid;
    c->triggered = 0;
    c->stop_requested = 0;
    c->vmax = clampd(speed, 0.1, c->cfg.max_velocity);
    c->accel = clampd(accel, 1., c->cfg.max_accel);
    c->target = c->pos + dist;
    c->seek_switch = c->target;
    c->dir_sign = dist >= 0. ? 1 : -1;
}

void
lanecore_handle_line(const char *line, uint32_t now_us)
{
    char cmd[16];
    if (sscanf(line, "%15s", cmd) != 1)
        return;
    if (!strcmp(cmd, "HELLO")) {
        sendf("HELLO lanecopro %s %d %d", LANECORE_VERSION, nchan, nsens);
        return;
    }
    if (!strcmp(cmd, "PING")) {
        sendf("PONG");
        return;
    }
    long rid;
    int ch;
    if (!strcmp(cmd, "MOVE")) {
        double dist, speed, accel;
        if (sscanf(line, "%*s %ld %d %lf %lf %lf", &rid, &ch, &dist, &speed,
                   &accel) != 5 || ch < 0 || ch >= nchan) {
            sendf("ERR %ld bad MOVE", rid);
            return;
        }
        start(&chans[ch], ch, M_MOVE, rid, dist, speed, accel);
        sendf("OK %ld", rid);
        return;
    }
    if (!strcmp(cmd, "SEEK")) {
        double dist, speed, sspeed, window, offset, accel;
        int sensor, trig;
        if (sscanf(line, "%*s %ld %d %lf %lf %lf %lf %d %d %lf %lf", &rid,
                   &ch, &dist, &speed, &sspeed, &window, &sensor, &trig,
                   &offset, &accel) != 10 || ch < 0 || ch >= nchan
            || sensor >= nsens) {
            sendf("ERR %ld bad SEEK", rid);
            return;
        }
        struct chan *c = &chans[ch];
        start(c, ch, M_SEEK, rid, dist, speed, accel);
        c->sensor = sensor;
        c->trigger = trig;
        c->offset = offset;        // negative: stop before the sensor
        c->seek_speed = clampd(sspeed, 0.1, c->cfg.max_velocity);
        double w = fabs(window) < fabs(dist) ? fabs(window) : fabs(dist);
        c->seek_switch = c->target - c->dir_sign * w;
        sendf("OK %ld", rid);
        if (sensor >= 0 && sensors[sensor].state == trig)
            note_trigger(c);
        return;
    }
    if (sscanf(line, "%*s %d", &ch) != 1 || ch < 0 || ch >= nchan) {
        sendf("ERR 0 bad command");
        return;
    }
    struct chan *c = &chans[ch];
    if (!strcmp(cmd, "XTRIG")) {
        if (c->mode == M_SEEK)
            note_trigger(c);
    } else if (!strcmp(cmd, "STOP")) {
        if (c->mode != M_IDLE)
            c->stop_requested = 1;
    } else if (!strcmp(cmd, "ENABLE")) {
        int on = 1;
        sscanf(line, "%*s %*d %d", &on);
        hal_enable(ch, on);
        c->enabled = on;
    } else if (!strcmp(cmd, "STATUS")) {
        int bits = 0;
        for (int i = 0; i < nsens && i < 31; i++)
            bits |= sensors[i].state << i;
        sendf("ST %d %d %.3f %d", ch, c->mode != M_IDLE, c->pos, bits);
    } else if (!strcmp(cmd, "SETPOS")) {
        double p = 0.;
        sscanf(line, "%*s %*d %lf", &p);
        if (c->mode == M_IDLE) {
            c->pos = c->target = p;
            c->step_pos = (int32_t)lround(p * c->cfg.steps_per_mm);
        }
    } else {
        sendf("ERR 0 unknown %s", cmd);
    }
}

double
lanecore_position_mm(int ch)
{
    return chans[ch].pos;
}

int
lanecore_busy(int ch)
{
    return chans[ch].mode != M_IDLE;
}
