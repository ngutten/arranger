// test/test_live_stress.cpp
// Concurrency stress for the LIVE path (design_docs/graph-live-editing.md P0).
//
// Runs AudioEngine::process_block on the headless driver thread (no audio
// device, as fast as possible) while looping playback, and hammers every
// main-thread entry point the UI uses during "tweak while it plays":
// set_param, set_schedule, set_tempo_map, set_graph, seek, set_loop,
// preview notes, prerender, render_offline, meters, stats.
//
// A normal build checks it doesn't crash/hang and the transport keeps moving.
// The real value is a ThreadSanitizer build, which turns the audio-thread
// races listed in the plan into concrete reports:
//
//   cmake -S audio_server -B audio_server/build-tsan -DARRANGER_TSAN=ON \
//         -DCMAKE_BUILD_TYPE=RelWithDebInfo
//   cmake --build audio_server/build-tsan --target test_live_stress
//   audio_server/build-tsan/test_live_stress [seconds]
//
// Exits non-zero only on a functional failure; TSan reports (and its own
// exit code, 66 by default) are how races show up.

#include "audio_engine.h"
#include "nlohmann/json.hpp"

#include <cassert>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <new>
#include <random>
#include <string>
#include <thread>

using json = nlohmann::json;

// ---------------------------------------------------------------------------
// Count heap traffic on the audio (driver) thread. TSan can't see real-time
// hygiene problems (allocating / freeing inside the callback), so this binary
// replaces global new/delete and tallies calls made off the main thread while
// the hammer phase runs. Reported, not asserted, until P4 makes it zero.
// ---------------------------------------------------------------------------
static std::atomic<bool>     g_counting { false };
static std::atomic<uint64_t> g_rt_allocs { 0 };
static std::atomic<uint64_t> g_rt_frees  { 0 };

// Count only calls made INSIDE the audio callback (not the main thread, not
// the graph-build worker, not the driver loop's own bookkeeping).
static inline bool off_main() {
    return g_counting.load(std::memory_order_relaxed) &&
           AudioEngine::in_audio_callback();
}
void* operator new(std::size_t n) {
    if (off_main()) g_rt_allocs.fetch_add(1, std::memory_order_relaxed);
    if (void* p = std::malloc(n ? n : 1)) return p;
    throw std::bad_alloc();
}
void operator delete(void* p) noexcept {
    if (p && off_main()) g_rt_frees.fetch_add(1, std::memory_order_relaxed);
    std::free(p);
}
void operator delete(void* p, std::size_t) noexcept { operator delete(p); }

static std::string make_graph(bool two_voices) {
    json nodes = json::array({
        {{"id", "track_a"}, {"type", "track_source"}},
        {{"id", "synth_a"}, {"type", "sine"}},
        {{"id", "mixer"},   {"type", "mixer"}, {"channel_count", two_voices ? 2 : 1}},
    });
    json conns = json::array({
        {{"from_node", "track_a"}, {"from_port", "events_out"},
         {"to_node", "synth_a"},  {"to_port", "events_in"}},
        {{"from_node", "synth_a"}, {"from_port", "audio_out_L"},
         {"to_node", "mixer"},    {"to_port", "audio_in_L_0"}},
        {{"from_node", "synth_a"}, {"from_port", "audio_out_R"},
         {"to_node", "mixer"},    {"to_port", "audio_in_R_0"}},
    });
    if (two_voices) {
        nodes.push_back({{"id", "synth_b"}, {"type", "sine"}});
        conns.push_back({{"from_node", "track_a"}, {"from_port", "events_out"},
                         {"to_node", "synth_b"},  {"to_port", "events_in"}});
        conns.push_back({{"from_node", "synth_b"}, {"from_port", "audio_out_L"},
                         {"to_node", "mixer"},    {"to_port", "audio_in_L_1"}});
        conns.push_back({{"from_node", "synth_b"}, {"from_port", "audio_out_R"},
                         {"to_node", "mixer"},    {"to_port", "audio_in_R_1"}});
    }
    return json{{"bpm", 120}, {"nodes", nodes}, {"connections", conns}}.dump();
}

// Setup events only: the engine's per-block path (commands, loop wrap,
// dispatch, graph process) runs, but no synth voice is ever allocated.
static std::string make_noteless_schedule() {
    json ev = json::array();
    ev.push_back({{"beat", -1.0}, {"type", "volume"}, {"node_id", "track_a"},
                  {"channel", 0}, {"value", 100}});
    ev.push_back({{"beat", 3.99}, {"type", "pan"}, {"node_id", "track_a"},
                  {"channel", 0}, {"pitch", 64}});
    return json{{"events", ev}}.dump();
}

static std::string make_schedule(int variant) {
    json ev = json::array();
    for (int i = 0; i < 16; ++i) {
        double b = i * 0.25;
        int pitch = 60 + ((i * (variant + 1)) % 12);
        ev.push_back({{"beat", b}, {"type", "note_on"}, {"node_id", "track_a"},
                      {"channel", 0}, {"pitch", pitch}, {"velocity", 100}});
        ev.push_back({{"beat", b + 0.2}, {"type", "note_off"}, {"node_id", "track_a"},
                      {"channel", 0}, {"pitch", pitch}, {"velocity", 0}});
    }
    ev.push_back({{"beat", -1.0}, {"type", "volume"}, {"node_id", "track_a"},
                  {"channel", 0}, {"value", 100}});
    return json{{"events", ev}}.dump();
}

int main(int argc, char** argv) {
    const double seconds = argc > 1 ? std::atof(argv[1]) : 2.0;

    AudioEngineConfig cfg;
    cfg.enable_audio = false;
    cfg.sample_rate  = 48000.0f;
    cfg.block_size   = 256;
    // Every set_graph goes to the background build worker and returns
    // "pending", so deferred schedules / replayed params / worker publishes
    // all race the main thread and the callback.
    cfg.graph_build_wait_ms = 0;
    AudioEngine eng(cfg);

    {
        std::string r = eng.set_graph(make_graph(false));
        assert(r.empty() || r == AudioEngine::GRAPH_PENDING);
        eng.wait_for_build();
    }
    assert(eng.set_schedule(make_schedule(0)).empty());
    eng.set_loop(0.0, 4.0);
    assert(eng.start_driver(/*realtime=*/false, /*capture=*/false).empty());
    eng.play();

    // Engine-only phase: looping playback with no notes and no main-thread
    // traffic. Every heap call counted here is the engine allocating inside
    // the callback (P4 made this zero; it was ~2 per node per block).
    int engine_allocs_fail = 0;
    {
        eng.set_schedule(make_noteless_schedule());
        std::this_thread::sleep_for(std::chrono::milliseconds(50));  // swap installs
        g_rt_allocs.store(0); g_rt_frees.store(0);
        g_counting.store(true);
        std::this_thread::sleep_for(std::chrono::milliseconds(200));
        g_counting.store(false);
        std::printf("engine-only playback: %llu new / %llu delete on the audio thread "
                    "(must be 0)\n",
                    (unsigned long long)g_rt_allocs.load(), (unsigned long long)g_rt_frees.load());
        if (g_rt_allocs.load() || g_rt_frees.load()) engine_allocs_fail = 1;
        g_rt_allocs.store(0); g_rt_frees.store(0);
        eng.set_schedule(make_schedule(0));
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }

    // Quiet phase with notes: also counts the synth's own allocations (the
    // debug sine keeps voices in an unordered_map) — reported, not asserted.
    {
        uint64_t b0 = json::parse(eng.stats_json(false))["blocks"].get<uint64_t>();
        g_counting.store(true);
        std::this_thread::sleep_for(std::chrono::milliseconds(200));
        g_counting.store(false);
        uint64_t b1 = json::parse(eng.stats_json(false))["blocks"].get<uint64_t>();
        uint64_t n = b1 > b0 ? b1 - b0 : 1;
        std::printf("playback with notes: %llu blocks, %.2f new / %.2f delete per block "
                    "on the audio thread (synth voices)\n",
                    (unsigned long long)n, double(g_rt_allocs.load()) / n,
                    double(g_rt_frees.load()) / n);
        g_rt_allocs.store(0);
        g_rt_frees.store(0);
    }

    g_counting.store(true);
    std::mt19937 rng(1234);
    auto t_end = std::chrono::steady_clock::now() +
                 std::chrono::duration<double>(seconds);
    int ops[14] = {0};
    int iter = 0;
    while (std::chrono::steady_clock::now() < t_end) {
        int op = static_cast<int>(rng() % 14);
        ++ops[op];
        switch (op) {
            case 0: case 1: case 2:   // knob drags dominate in practice
                eng.set_param("synth_a", "gain", (rng() % 100) / 100.0f);
                break;
            case 3:
                eng.set_schedule(make_schedule(static_cast<int>(rng() % 3)));
                break;
            case 4: {
                TempoMap m;
                m.points = {{0.0, 120.0f}, {2.0, 90.0f + (rng() % 60)}};
                eng.set_tempo_map(std::move(m));
                break;
            }
            case 5:
                eng.set_graph(make_graph(rng() % 2));
                break;
            case 6:
                eng.seek((rng() % 16) * 0.25);
                break;
            case 7:
                if (rng() % 2) eng.set_loop(0.0, 2.0 + (rng() % 3));
                else           eng.disable_loop();
                break;
            case 8:
                eng.preview_note_on("track_a", 0, 72, 90);
                eng.preview_note_off("track_a", 0, 72);
                break;
            case 9:
                eng.prerender();
                break;
            case 10:
                (void)eng.master_meter();
                (void)eng.channel_meters();
                (void)eng.stats_json(false);
                eng.poll();
                break;
            case 11:
                if (iter % 20 == 0) (void)eng.render_offline(0.1f, 1.0);
                break;
            case 12:
                eng.play();             // also re-entered while already playing
                break;
            case 13:
                if (iter % 10 == 0) eng.stop();   // sleeps ~50 ms; keep rare
                break;
        }
        ++iter;
    }

    g_counting.store(false);
    const uint64_t rt_allocs = g_rt_allocs.load(), rt_frees = g_rt_frees.load();

    // Keep looping after the hammering: the transport must still move.
    eng.set_loop(0.0, 4.0);
    eng.play();
    json st0 = json::parse(eng.stats_json(false));
    double t0 = std::chrono::duration<double>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
    while (json::parse(eng.stats_json(false))["blocks"].get<uint64_t>()
               <= st0["blocks"].get<uint64_t>() + 50) {
        double now = std::chrono::duration<double>(
            std::chrono::steady_clock::now().time_since_epoch()).count();
        if (now - t0 > 5.0) {
            std::fprintf(stderr, "FAIL: driver stopped producing blocks\n");
            return 1;
        }
    }
    eng.stop_driver();

    json st = json::parse(eng.stats_json(false));
    std::printf("test_live_stress: %d main-thread ops over %.1fs; "
                "blocks=%llu set_graph=%llu hot_swaps=%llu schedule_swaps=%llu "
                "params_applied=%llu nodes_live=%llu\n",
                iter, seconds,
                (unsigned long long)st["blocks"].get<uint64_t>(),
                (unsigned long long)st["set_graph_calls"].get<uint64_t>(),
                (unsigned long long)st["hot_swaps"].get<uint64_t>(),
                (unsigned long long)st["schedule_swaps"].get<uint64_t>(),
                (unsigned long long)st["params_applied"].get<uint64_t>(),
                (unsigned long long)st["nodes_live"].get<uint64_t>());
    std::printf("audio-thread heap calls during hammer: %llu new, %llu delete "
                "(synth voices + seek/stop churn; informational)\n",
                (unsigned long long)rt_allocs, (unsigned long long)rt_frees);
    if (engine_allocs_fail) {
        std::fprintf(stderr, "FAIL: the engine allocated inside the audio callback\n");
        return 1;
    }
    if (st["blocks"].get<uint64_t>() == 0) {
        std::fprintf(stderr, "FAIL: no blocks processed\n");
        return 1;
    }
    std::printf("PASS\n");
    return 0;
}
