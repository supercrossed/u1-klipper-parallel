// Host test for lanecore (g++ -O2 test_lanecore.cpp ../lib/lanecore/src/lanecore.cpp)
#include "../lib/lanecore/src/lanecore.h"
#include <stdio.h>
#include <string.h>
#include <math.h>
#include <string>
#include <vector>

static long steps[2];
static int dirs[2] = {1, 1};
static double sensor_pos[2] = {300., 1e9};
static std::vector<std::string> lines;
static int fails;

void hal_step(int ch) { steps[ch] += dirs[ch] ? 1 : -1; }
void hal_dir(int ch, int f) { dirs[ch] = f; }
void hal_enable(int ch, int on) {}
int hal_read_sensor(int idx) {
    // sensor idx 0 watches channel 0 filament tip
    double tip = lanecore_position_mm(0);
    return idx == 0 ? (tip >= sensor_pos[0]) : 0;
}
void hal_send_line(const char *l) { lines.push_back(l); }

static uint32_t now;
static void run(double seconds) {
    for (double t = 0; t < seconds; t += 50e-6) {
        now += 50;
        lanecore_update(now);
    }
}
static std::string last_done() {
    for (int i = lines.size() - 1; i >= 0; i--)
        if (!lines[i].compare(0, 4, "DONE")) return lines[i];
    return "";
}
#define CHECK(c, ...) do { if (!(c)) { fails++; printf("FAIL: " __VA_ARGS__); printf("\n"); } else { printf("ok: " __VA_ARGS__); printf("\n"); } } while (0)

int main() {
    struct lanecore_channel_cfg cfg[2] = {{141.6f, 200.f, 5000.f},
                                          {141.6f, 200.f, 5000.f}};
    lanecore_init(2, cfg, 2, 2000);
    lanecore_handle_line("HELLO", now);
    CHECK(lines.back().find("HELLO lanecopro") == 0, "hello %s", lines.back().c_str());
    // Plain move
    lanecore_handle_line("MOVE 1 1 100 80 2000", now);
    run(3.);
    CHECK(last_done().find("DONE 1 ok") == 0, "move done: %s", last_done().c_str());
    CHECK(labs(steps[1] - lround(100 * 141.6)) <= 1, "move steps %ld", steps[1]);
    // Seek to sensor at 300mm, offset 5
    lanecore_handle_line("SEEK 2 0 500 120 10 40 0 1 5 3000", now);
    run(15.);
    std::string d = last_done();
    double pos = lanecore_position_mm(0);
    CHECK(d.find("DONE 2 triggered") == 0, "seek done: %s", d.c_str());
    CHECK(fabs(pos - 305.) < 0.5, "seek final pos %.3f", pos);
    CHECK(labs(steps[0] - lround(pos * 141.6)) <= 1, "seek steps match");
    // Seek that never triggers
    lanecore_handle_line("SEEK 3 1 50 80 10 10 1 1 0 2000", now);
    run(5.);
    CHECK(last_done().find("DONE 3 not_triggered") == 0, "no trigger: %s", last_done().c_str());
    // Host trigger (XTRIG)
    lanecore_handle_line("SEEK 4 1 400 100 20 50 -1 1 3 2000", now);
    run(1.0);
    double p_trig = lanecore_position_mm(1);
    lanecore_handle_line("XTRIG 1", now);
    run(5.);
    CHECK(last_done().find("DONE 4 triggered") == 0, "xtrig: %s", last_done().c_str());
    CHECK(lanecore_position_mm(1) > p_trig && lanecore_position_mm(1) < p_trig + 3.5 + 20.,
          "xtrig pos %.3f (trig at %.3f)", lanecore_position_mm(1), p_trig);
    // Stop mid move
    lanecore_handle_line("MOVE 5 1 1000 100 2000", now);
    run(1.0);
    lanecore_handle_line("STOP 1", now);
    run(2.0);
    CHECK(last_done().find("DONE 5 stopped") == 0, "stop: %s", last_done().c_str());
    CHECK(!lanecore_busy(1), "idle after stop");
    // Reverse park
    double p0 = lanecore_position_mm(0);
    lanecore_handle_line("MOVE 6 0 -200 100 3000", now);
    run(5.);
    CHECK(fabs(lanecore_position_mm(0) - (p0 - 200.)) < 0.01, "reverse pos %.3f", lanecore_position_mm(0));
    // Negative offset: stop before the sensor
    lanecore_handle_line("SEEK 7 0 500 120 10 40 0 1 -30 3000", now);
    run(15.);
    CHECK(last_done().find("DONE 7 triggered") == 0, "negative offset: %s", last_done().c_str());
    CHECK(fabs(lanecore_position_mm(0) - 270.) < 0.5, "stopped before the sensor %.3f", lanecore_position_mm(0));
    CHECK(labs(steps[0] - lround(lanecore_position_mm(0) * 141.6)) <= 1, "negative offset steps match");
    lanecore_handle_line("MOVE 8 0 -170 100 3000", now);
    run(5.);
    int evs = 0;
    for (auto &l : lines) if (!l.compare(0, 2, "EV")) evs++;
    CHECK(evs >= 2, "sensor events %d", evs);
    lanecore_handle_line("STATUS 0", now);
    CHECK(lines.back().find("ST 0 0") == 0, "status %s", lines.back().c_str());
    printf("%s (%d failures)\n", fails ? "FAILED" : "PASSED", fails);
    return fails ? 1 : 0;
}
