// audio_engine.cpp
#include "audio_engine.h"
#include "synth_node.h"
#include "plugin_adapter.h"
#include "nlohmann/json.hpp"

#include <portaudio.h>
#include <cstdio>
#include <cstring>
#include <stdexcept>
#include <cassert>
#include <algorithm>
#include <cstdlib>
#include <chrono>
#include <thread>

#ifndef AS_PLATFORM_WINDOWS
#include <unistd.h>
#include <fcntl.h>
#else
#include <windows.h>
#endif

// WAV header writing (offline render)
#include <fstream>
#include <cstdint>

using json = nlohmann::json;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

static void write_u16le(std::vector<uint8_t>& buf, uint16_t v) {
    buf.push_back(v & 0xFF);
    buf.push_back((v >> 8) & 0xFF);
}
static void write_u32le(std::vector<uint8_t>& buf, uint32_t v) {
    buf.push_back(v & 0xFF);
    buf.push_back((v >> 8) & 0xFF);
    buf.push_back((v >> 16) & 0xFF);
    buf.push_back((v >> 24) & 0xFF);
}

static std::vector<uint8_t> make_wav(const std::vector<float>& pcm_interleaved,
                                      int sample_rate, int channels)
{
    // Convert f32 → s16
    size_t n_samples = pcm_interleaved.size();
    std::vector<int16_t> s16(n_samples);
    for (size_t i = 0; i < n_samples; ++i) {
        float v = std::max(-1.0f, std::min(1.0f, pcm_interleaved[i]));
        s16[i] = static_cast<int16_t>(v * 32767.0f);
    }

    std::vector<uint8_t> wav;
    uint32_t data_bytes = static_cast<uint32_t>(n_samples * 2);
    uint32_t file_size  = 36 + data_bytes;

    wav.reserve(8 + file_size);
    // RIFF chunk
    wav.insert(wav.end(), {'R','I','F','F'});
    write_u32le(wav, file_size);
    wav.insert(wav.end(), {'W','A','V','E'});
    // fmt chunk
    wav.insert(wav.end(), {'f','m','t',' '});
    write_u32le(wav, 16);
    write_u16le(wav, 1);  // PCM
    write_u16le(wav, static_cast<uint16_t>(channels));
    write_u32le(wav, static_cast<uint32_t>(sample_rate));
    write_u32le(wav, static_cast<uint32_t>(sample_rate * channels * 2));
    write_u16le(wav, static_cast<uint16_t>(channels * 2));
    write_u16le(wav, 16);
    // data chunk
    wav.insert(wav.end(), {'d','a','t','a'});
    write_u32le(wav, data_bytes);
    const uint8_t* ptr = reinterpret_cast<const uint8_t*>(s16.data());
    wav.insert(wav.end(), ptr, ptr + data_bytes);
    return wav;
}

// ---------------------------------------------------------------------------
// AudioEngine
// ---------------------------------------------------------------------------

AudioEngine::AudioEngine(const AudioEngineConfig& cfg) : cfg_(cfg) {
    // Preallocate everything the callback touches, so it never allocates.
    cmd_ring_.resize(CMD_RING);
    for (auto& ce : cmd_ring_) { ce.node_id.reserve(64); ce.param.reserve(64); }
    orphans_.reserve(1024);

    // Opt-in [ENGDBG] logging, mirrors ARRANGER_UI_DEBUG on the Python side.
    if (const char* e = std::getenv("ARRANGER_ENGINE_DEBUG"))
        debug_log_ = (*e && std::strcmp(e, "0") != 0);

    // Headless/offline: never touch the audio hardware. render_offline() is
    // pure DSP and needs no device; skipping Pa_Initialize avoids contention
    // with any other process holding the device.
    if (!cfg_.enable_audio) return;

    // Pa_Initialize probes all backends (ALSA, JACK, OSS, ...) and spews
    // warnings about missing/misconfigured devices to stderr. Suppress by
    // briefly redirecting stderr to /dev/null around the call.
#ifndef AS_PLATFORM_WINDOWS
    int saved_stderr = dup(STDERR_FILENO);
    int devnull = ::open("/dev/null", O_WRONLY);
    dup2(devnull, STDERR_FILENO);
    ::close(devnull);
#endif
    Pa_Initialize();
#ifndef AS_PLATFORM_WINDOWS
    dup2(saved_stderr, STDERR_FILENO);
    ::close(saved_stderr);
#endif
}

AudioEngine::~AudioEngine() {
    close();
    drain_retired();
    if (cfg_.enable_audio) Pa_Terminate();
}

std::string AudioEngine::open() {
    if (!cfg_.enable_audio) return "audio disabled (headless engine)";
    if (stream_) return {};  // already open

    PaStreamParameters out_params;
    out_params.device = cfg_.output_device == -1
        ? Pa_GetDefaultOutputDevice()
        : cfg_.output_device;
    if (out_params.device == paNoDevice)
        return "PortAudio: no output device found";

    out_params.channelCount              = 2;
    out_params.sampleFormat              = paFloat32;
    out_params.suggestedLatency          =
        Pa_GetDeviceInfo(out_params.device)->defaultLowOutputLatency;
    out_params.hostApiSpecificStreamInfo = nullptr;

    PaError err = Pa_OpenStream(
        reinterpret_cast<PaStream**>(&stream_),
        nullptr,
        &out_params,
        cfg_.sample_rate,
        cfg_.block_size,
        paClipOff,
        &AudioEngine::pa_callback,
        this
    );
    if (err != paNoError) {
        stream_ = nullptr;
        return std::string("PortAudio open error: ") + Pa_GetErrorText(err);
    }

    // Allocate scratch buffers on the heap so the audio callback doesn't
    // blow the 8 KB ALSA stack with 2×MAX_BLOCK_SIZE floats.
    // Use MAX_BLOCK_SIZE, not cfg_.block_size — PortAudio may deliver more
    // frames than the requested block size (it's a hint, not a guarantee).
    scratch_L_.resize(MAX_BLOCK_SIZE);
    scratch_R_.resize(MAX_BLOCK_SIZE);

    PaError start_err = Pa_StartStream(static_cast<PaStream*>(stream_));
    if (start_err != paNoError) {
        fprintf(stderr, "[AudioEngine] Pa_StartStream warning: %s\n",
                Pa_GetErrorText(start_err));
    }
    return {};
}

void AudioEngine::close() {
    stop();
    stop_build_worker();   // finish any in-flight build before teardown
    stop_driver();
    if (stream_) {
        PaError err;
        err = Pa_StopStream(static_cast<PaStream*>(stream_));
        if (err != paNoError)
            fprintf(stderr, "[AudioEngine] Pa_StopStream: %s\n", Pa_GetErrorText(err));
        err = Pa_CloseStream(static_cast<PaStream*>(stream_));
        if (err != paNoError)
            fprintf(stderr, "[AudioEngine] Pa_CloseStream: %s\n", Pa_GetErrorText(err));
        stream_ = nullptr;
    }
    drain_retired();   // callbacks are stopped: free what they handed back
    // Stop the audio thread from seeing either graph before we free them
    active_graph_.store(nullptr, std::memory_order_release);
    if (owned_graph_) {
        owned_graph_->deactivate();
        owned_graph_.reset();
    }
    if (retiring_graph_) {
        retiring_graph_->deactivate();
        retiring_graph_.reset();
    }
}

// ---------------------------------------------------------------------------
// Graph build worker (P3)
// ---------------------------------------------------------------------------

void AudioEngine::ensure_build_worker() {
    if (build_thread_.joinable()) return;
    {
        std::lock_guard<std::mutex> lk(build_mutex_);
        build_stop_ = false;
    }
    build_thread_ = std::thread([this] { build_worker_loop(); });
}

void AudioEngine::stop_build_worker() {
    if (!build_thread_.joinable()) return;
    wait_for_build();
    {
        std::lock_guard<std::mutex> lk(build_mutex_);
        build_stop_ = true;
    }
    build_cv_.notify_all();
    build_thread_.join();
}

std::string AudioEngine::set_graph(const std::string& graph_json) {
    // Cheap syntax check up front so a malformed payload still fails
    // synchronously even when the build would go to the background.
    try { (void)json::parse(graph_json); }
    catch (const std::exception& e) { return std::string("JSON parse error: ") + e.what(); }

    ensure_build_worker();
    st_set_graph_calls_.fetch_add(1, std::memory_order_relaxed);
    std::unique_lock<std::mutex> lk(build_mutex_);
    build_job_       = graph_json;     // replaces a queued, unstarted job
    build_job_ready_ = true;
    build_busy_      = true;
    const uint64_t seq = ++build_submitted_;
    build_cv_.notify_all();

    auto done = [&] { return build_done_seq_ >= seq; };
    if (cfg_.graph_build_wait_ms == 0) return GRAPH_PENDING;   // always background
    if (cfg_.graph_build_wait_ms < 0) {
        build_done_cv_.wait(lk, done);
    } else if (!build_done_cv_.wait_for(
                   lk, std::chrono::milliseconds(cfg_.graph_build_wait_ms), done)) {
        return GRAPH_PENDING;
    }
    // Finished in time: report its own result synchronously, as before
    // (and don't ALSO report it later through take_async_graph_error).
    if (build_done_seq_ != seq) return {};
    if (!build_done_err_.empty() && async_error_ == build_done_err_) async_error_.clear();
    return build_done_err_;
}

bool AudioEngine::build_busy() {
    std::lock_guard<std::mutex> lk(build_mutex_);
    return build_busy_;
}

void AudioEngine::wait_for_build() {
    std::unique_lock<std::mutex> lk(build_mutex_);
    build_done_cv_.wait(lk, [&] { return !build_busy_; });
}

std::string AudioEngine::take_async_graph_error() {
    std::lock_guard<std::mutex> lk(build_mutex_);
    std::string e;
    e.swap(async_error_);
    return e;
}

void AudioEngine::build_worker_loop() {
    std::unique_lock<std::mutex> lk(build_mutex_);
    for (;;) {
        build_cv_.wait(lk, [&] { return build_stop_ || build_busy_; });
        if (build_stop_) return;

        if (build_job_ready_) {
            // Build the LATEST graph (queued intermediate ones were replaced).
            std::string job = std::move(build_job_);
            build_job_ready_ = false;
            const uint64_t seq = build_submitted_;
            lk.unlock();
            if (cfg_.graph_build_test_delay_ms > 0)
                std::this_thread::sleep_for(
                    std::chrono::milliseconds(cfg_.graph_build_test_delay_ms));
            std::string err = build_and_publish(job);
            if (!err.empty())
                fprintf(stderr, "[AudioEngine] set_graph failed: %s\n", err.c_str());
            lk.lock();
            build_done_seq_ = seq;
            build_done_err_ = err;
            if (!err.empty()) async_error_ = err;   // cleared if set_graph reports it
            build_done_cv_.notify_all();
            continue;   // a newer job is built before deferred work is delivered
        }

        // The latest graph is published: now deliver what waited for it.
        if (deferred_sched_ || !deferred_params_.empty()) {
            auto sched  = std::move(deferred_sched_);
            auto params = std::move(deferred_params_);
            deferred_params_.clear();
            lk.unlock();
            if (sched) deliver_schedule(std::move(sched));
            // Replayed AFTER the payload-diff updates the build queued, so a
            // knob moved during the build keeps its latest value.
            for (auto& p : params) send_param_cmd(p.node_id, p.param, p.value);
            lk.lock();
            continue;   // more may have been deferred meanwhile
        }

        build_busy_ = false;
        build_done_cv_.notify_all();
    }
}

std::string AudioEngine::build_and_publish(const std::string& graph_json) {
    using clk = std::chrono::steady_clock;
    auto ms = [](clk::time_point a, clk::time_point b) {
        return std::chrono::duration<double, std::milli>(b - a).count(); };
    const uint64_t created_before   = NodeLifetime::created.load(std::memory_order_relaxed);
    const uint64_t destroyed_before = NodeLifetime::destroyed.load(std::memory_order_relaxed);

    const auto t0 = clk::now();
    std::string err;
    // owned_graph_ is only replaced by this worker (under graph_mutex_, so
    // main-thread readers that lock see a consistent pointer), so reading it
    // here unlocked is safe. Unchanged nodes are adopted from it (P2). The
    // build itself holds no engine lock: previews, meters and set_param stay
    // live while a model loads.
    auto g = Graph::from_json(graph_json, err, owned_graph_.get());
    if (!g) return err;
    const auto t_built = clk::now();

    if (!g->activate(cfg_.sample_rate, cfg_.block_size))
        return "Graph activation failed";
    const auto t_active = clk::now();

    // Adopted nodes are live on the audio thread: their changed control
    // values go through the command queue, never a direct set_param here.
    // (Drained against whichever graph is active; both hold the same node.)
    for (const auto& u : g->adopted_param_updates())
        send_param_cmd(u.node_id, u.param, u.value);

    // Extract BPM from graph JSON if present
    try {
        auto j = nlohmann::json::parse(graph_json);
        if (j.contains("bpm")) bpm_.store(j["bpm"].get<float>(), std::memory_order_relaxed);
    } catch (...) {}

    {
        std::lock_guard<std::mutex> lk(graph_mutex_);

        // --- Safe retirement ---
        // Record the epoch before we publish the new graph pointer.
        // Once the audio thread observes the new pointer it will increment
        // graph_epoch_ at the end of that block, so waiting for epoch+1
        // guarantees it is no longer executing any code from owned_graph_.
        uint64_t epoch_before = graph_epoch_.load(std::memory_order_acquire);

        retiring_graph_ = std::move(owned_graph_);
        owned_graph_    = std::move(g);
        active_graph_.store(owned_graph_.get(), std::memory_order_release);
        
        // Signal the audio thread to restore setup events at the next block
        setup_restore_pending_.store(true, std::memory_order_release);

        // Wait for the audio thread to complete at least one block with the
        // new graph.  The stream may not be open yet (first set_graph call),
        // in which case no callback will ever fire and we just free immediately.
        const auto t_swap = clk::now();
        if (callback_live()) {
            // Spin with a short yield — typically resolves in < 1 callback
            // period (~10 ms).  No busy-wait: sched_yield lets the audio
            // thread run.  Timeout after 500 ms to avoid deadlock if the
            // stream has stalled.
            constexpr int MAX_ITER = 5000;
            for (int i = 0; i < MAX_ITER; ++i) {
                if (graph_epoch_.load(std::memory_order_acquire) > epoch_before)
                    break;
#ifndef AS_PLATFORM_WINDOWS
                usleep(100);   // 0.1 ms
#else
                Sleep(1);
#endif
            }
        }

        const auto t_waited = clk::now();

        // Now safe to destroy the old graph: the audio thread has moved on.
        retiring_graph_.reset();

        // --- Observability: what did this rebuild cost? ---
        const uint64_t created   = NodeLifetime::created.load(std::memory_order_relaxed)   - created_before;
        const uint64_t destroyed = NodeLifetime::destroyed.load(std::memory_order_relaxed) - destroyed_before;
        const bool playing = playing_.load(std::memory_order_relaxed);
        json nodes = json::array();
        const Graph::NodeTiming* slowest = nullptr;
        for (const auto& t : owned_graph_->node_timings()) {
            nodes.push_back({{"id", t.id}, {"type", t.type}, {"adopted", t.adopted},
                             {"build_ms", t.build_ms}, {"activate_ms", t.activate_ms}});
            if (!slowest || t.build_ms + t.activate_ms > slowest->build_ms + slowest->activate_ms)
                slowest = &t;
        }
        json rec = {
            {"build_ms",      ms(t0, t_built)},
            {"activate_ms",   ms(t_built, t_active)},
            {"swap_wait_ms",  ms(t_swap, t_waited)},
            {"total_ms",      ms(t0, clk::now())},
            {"nodes_adopted",   owned_graph_->adopted_count()},
            {"params_queued",   owned_graph_->adopted_param_updates().size()},
            {"nodes_created",   created},
            {"nodes_destroyed", destroyed},
            {"while_playing", playing},
            {"nodes", nodes},
        };
        last_set_graph_json_ = rec.dump();
        if (debug_log_) {
            fprintf(stderr,
                "[ENGDBG] set_graph #%llu: %zu nodes, adopted %d, created %llu destroyed %llu, "
                "build %.1f ms + activate %.1f ms + swap-wait %.1f ms%s%s%s%s\n",
                (unsigned long long)st_set_graph_calls_.load(std::memory_order_relaxed),
                owned_graph_->node_timings().size(),
                owned_graph_->adopted_count(),
                (unsigned long long)created, (unsigned long long)destroyed,
                ms(t0, t_built), ms(t_built, t_active), ms(t_swap, t_waited),
                playing ? " WHILE PLAYING" : "",
                slowest ? " (slowest: " : "",
                slowest ? slowest->id.c_str() : "",
                slowest ? ")" : "");
        }
    }
    return {};
}

void AudioEngine::deliver_schedule(std::unique_ptr<Schedule> sched) {
    // Pre-deliver lyric syllables to singing plugins so they can pre-render
    // phonemes before playback starts.  NoteOn events with non-empty lyrics
    // are pushed in beat order to the target track_source node, which fans
    // them out to its downstream plugin nodes.
    //
    // Hold graph_mutex_ while traversing the graph so that a concurrent
    // set_graph() cannot destroy the graph (and its plugin nodes) while we
    // are still calling push_lyric()/on_schedule_loaded() on them.
    {
        std::lock_guard<std::mutex> lk(graph_mutex_);
        Graph* g = active_graph_.load(std::memory_order_acquire);
        if (g) {
            const auto& evts = sched->events();
            for (size_t i = 0; i < evts.size(); ++i) {
                const auto& evt = evts[i];
                if (evt.type == EventType::NoteOn) {
                    Node* n = g->find_node(evt.node_id);
                    if (!n) continue;

                    // Compute duration by scanning forward for the matching NoteOff
                    // (same node, channel, pitch).
                    double dur = 0.0;
                    for (size_t j = i + 1; j < evts.size(); ++j) {
                        const auto& e2 = evts[j];
                        if (e2.type == EventType::NoteOff &&
                            e2.node_id == evt.node_id &&
                            e2.channel == evt.channel &&
                            e2.pitch   == evt.pitch) {
                            dur = e2.beat - evt.beat;
                            break;
                        }
                    }
                    n->push_lyric(evt.beat, evt.lyric,
                                  static_cast<int>(evt.pitch), dur);
                }
            }
            // Signal end of lyric delivery so plugins can publish their sequences.
            for (const auto& nid : g->eval_order()) {
                if (Node* n = g->find_node(nid)) n->on_schedule_loaded();
            }
        }
    }

    drain_retired();
    // A schedule still pending was never seen by the audio thread: ours to free.
    delete dispatcher_.swap_schedule(sched.release());
}


std::string AudioEngine::set_schedule(const std::string& schedule_json) {
    std::string err;
    auto sched = Schedule::from_json(schedule_json, err);
    if (!sched) return err;

    // A graph build is in flight: the schedule targets the graph being built
    // (new track sources, new singers), so hand it to the build worker, which
    // delivers it right after publishing. A newer one replaces an older one.
    {
        std::lock_guard<std::mutex> lk(build_mutex_);
        if (build_busy_) {
            deferred_sched_ = std::move(sched);
            return {};
        }
    }

    deliver_schedule(std::move(sched));

    // With no callback running, install it now so arrangement_length() etc.
    // see it. With a callback live (playing OR stopped — the callback runs for
    // preview notes either way), the audio thread is the dispatcher's only
    // owner: it installs the schedule at the next block, where it can also
    // restore channel state and release notes orphaned by the swap. Doing it
    // here raced the callback (use-after-free on the old schedule).
    // render_offline() parks the callback and installs any pending one itself.
    adopt_pending_schedule_main();
    return {};
}

void AudioEngine::adopt_pending_schedule_main() {
    if (callback_live()) return;
    Schedule* retired = nullptr;
    dispatcher_.check_pending(retired);
    delete retired;
}

void AudioEngine::retire_schedule(Schedule* s) {
    if (!s) return;
    for (auto& slot : retired_sched_) {
        Schedule* expected = nullptr;
        if (slot.compare_exchange_strong(expected, s, std::memory_order_acq_rel))
            return;
    }
    // All slots full: the main thread hasn't drained in 64 swaps (it drains on
    // every set_schedule / get_position). Freeing here is the lesser evil.
    delete s;
}

void AudioEngine::drain_retired() {
    for (auto& slot : retired_sched_)
        delete slot.exchange(nullptr, std::memory_order_acq_rel);
}

void AudioEngine::play() {
    drain_transport_callbacks();  // flush any pending stop from previous run
    adopt_pending_schedule_main();  // no callback: install now; else next block does
    setup_restore_pending_.store(true, std::memory_order_release);  // restore channel state
    send_cmd(Cmd::Play);
}

void AudioEngine::prerender() {
    wait_for_build();   // plugin calls: never concurrent with a build
    // Call prerender() on all nodes in the active graph.
    // Called from the main thread before play() — the audio thread is
    // guaranteed not to be running (or at least not processing this graph).
    std::lock_guard<std::mutex> lk(graph_mutex_);
    Graph* g = active_graph_.load(std::memory_order_acquire);
    if (!g) return;

    // Forward BPM to all plugins so they can compute frame durations.
    float bpm = bpm_.load(std::memory_order_relaxed);
    for (const auto& nid : g->eval_order()) {
        if (Node* n = g->find_node(nid))
            n->set_bpm(bpm);
    }

    for (const auto& nid : g->eval_order()) {
        if (Node* n = g->find_node(nid)) n->prerender();
    }
}

void AudioEngine::stop() {
    send_cmd(Cmd::Stop);
    // Give the audio thread one block to process the Stop command and set
    // transport_stop_pending_.  Typical block is ~10 ms; 50 ms is safe.
#ifndef AS_PLATFORM_WINDOWS
    usleep(50000);
#else
    Sleep(50);
#endif
    drain_transport_callbacks();
}

void AudioEngine::seek(double beat) {
    // Update the reported position immediately so get_position reflects the
    // seek even without a running audio stream.  The command queue entry is
    // still needed for the audio thread to reindex the dispatcher and send
    // all_notes_off.
    current_beat_.store(beat, std::memory_order_relaxed);
    send_cmd(Cmd::Seek, beat);
}

void AudioEngine::set_loop(double start, double end) { publish_loop(start, end, true); }

void AudioEngine::disable_loop() { publish_loop(0.0, 0.0, false); }

void AudioEngine::publish_loop(double start, double end, bool enabled) {
    std::lock_guard<std::mutex> lk(loop_write_mutex_);
    const uint32_t seq = loop_seq_.load(std::memory_order_relaxed);
    loop_seq_.store(seq + 1, std::memory_order_relaxed);          // odd: writing
    std::atomic_thread_fence(std::memory_order_release);
    loop_start_.store(start, std::memory_order_relaxed);
    loop_end_.store(end, std::memory_order_relaxed);
    loop_enabled_.store(enabled, std::memory_order_relaxed);
    loop_seq_.store(seq + 2, std::memory_order_release);          // even: done
}

void AudioEngine::poll_loop() {
    const uint32_t s1 = loop_seq_.load(std::memory_order_acquire);
    if (s1 == loop_seen_seq_ || (s1 & 1u)) return;   // unchanged, or mid-write: next block
    LoopState ls;
    ls.start   = loop_start_.load(std::memory_order_relaxed);
    ls.end     = loop_end_.load(std::memory_order_relaxed);
    ls.enabled = loop_enabled_.load(std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_acquire);
    if (loop_seq_.load(std::memory_order_relaxed) != s1) return;  // torn: retry next block
    active_loop_   = ls;
    loop_seen_seq_ = s1;
}

void AudioEngine::set_tempo_map(TempoMap map) {
    // Sort by beat just in case
    std::sort(map.points.begin(), map.points.end(),
        [](const TempoPoint& a, const TempoPoint& b) { return a.beat < b.beat; });

    std::lock_guard<std::mutex> lk(tempo_write_mutex_);

    // Unchanged (the common case: mark_dirty re-sends the map on every edit)
    // -> nothing to publish, no wait.
    const TempoMap& cur = tempo();
    if (cur.points.size() == map.points.size() &&
        std::equal(cur.points.begin(), cur.points.end(), map.points.begin(),
                   [](const TempoPoint& a, const TempoPoint& b) {
                       return a.beat == b.beat && a.bpm == b.bpm; }))
        return;

    // The audio thread may be inside bpm_at()/advance() on the current map,
    // so publish a NEW object and retire the old one only after the callback
    // has completed a block (same scheme as set_graph). Previously this
    // move-assigned the vector in place: a use-after-free on any tempo edit
    // during playback.
    auto next = std::make_unique<const TempoMap>(std::move(map));
    uint64_t epoch_before = graph_epoch_.load(std::memory_order_acquire);
    tempo_map_.store(next.get(), std::memory_order_release);
    std::unique_ptr<const TempoMap> retiring = std::move(owned_tempo_);
    owned_tempo_ = std::move(next);
    if (callback_live() && retiring) {
        for (int i = 0; i < 5000; ++i) {   // <= ~500 ms, normally one block
            if (graph_epoch_.load(std::memory_order_acquire) > epoch_before)
                break;
#ifndef AS_PLATFORM_WINDOWS
            usleep(100);
#else
            Sleep(1);
#endif
        }
    }
    // retiring freed here
}

float AudioEngine::current_bpm() const {
    double beat = current_beat_.load(std::memory_order_relaxed);
    return tempo().bpm_at(beat, bpm_.load(std::memory_order_relaxed));
}

MeterSnapshot AudioEngine::master_meter() const {
    // The build worker may publish (and free the old graph) concurrently.
    std::lock_guard<std::mutex> lk(graph_mutex_);
    Graph* g = active_graph_.load(std::memory_order_acquire);
    if (!g) return {};
    // The terminal mixer node always serialises with id "mixer".
    Node* n = g->find_node("mixer");
    return n ? n->read_meter() : MeterSnapshot{};
}

std::vector<MeterSnapshot> AudioEngine::channel_meters() const {
    std::vector<MeterSnapshot> out;
    std::lock_guard<std::mutex> lk(graph_mutex_);
    Graph* g = active_graph_.load(std::memory_order_acquire);
    if (!g) return out;
    Node* n = g->find_node("mixer");
    if (!n) return out;
    int count = n->meter_channel_count();
    out.reserve(count);
    for (int i = 0; i < count; ++i) out.push_back(n->read_channel_meter(i));
    return out;
}

void AudioEngine::set_param(const std::string& nid, const std::string& param, float val) {
    // Enqueue so the audio thread applies this at the start of the next block,
    // avoiding a data race between this (IPC/main) thread and the audio thread
    // which may be simultaneously reading &pi.value inside lilv_instance_run().
    send_param_cmd(nid, param, val);
    // During a graph build, also replay it once the new graph is live: the
    // node may be one being built, or the build's payload values (queued for
    // adopted nodes) would otherwise land after this newer value.
    std::lock_guard<std::mutex> lk(build_mutex_);
    if (build_busy_) deferred_params_.push_back({nid, param, val});
}

void AudioEngine::send_cmd(Cmd c, double arg) {
    push_cmd(c, arg, nullptr, nullptr, 0.0f);
}

void AudioEngine::send_param_cmd(const std::string& node_id,
                                  const std::string& param, float value) {
    push_cmd(Cmd::SetParam, 0.0, &node_id, &param, value);
}

void AudioEngine::push_cmd(Cmd c, double arg, const std::string* node_id,
                           const std::string* param, float value) {
    std::lock_guard<std::mutex> lk(cmd_mutex_);
    for (int wait = 0;; ++wait) {
        const size_t h = cmd_head_.load(std::memory_order_relaxed);
        const size_t t = cmd_tail_.load(std::memory_order_acquire);
        if (h - t < CMD_RING) {
            // Slot strings keep their reserved capacity: assigning here (main
            // thread) may allocate for a long id, but the consumer only reads.
            CmdEntry& ce = cmd_ring_[h % CMD_RING];
            ce.cmd   = c;
            ce.arg   = arg;
            ce.value = value;
            if (node_id) ce.node_id.assign(*node_id); else ce.node_id.clear();
            if (param)   ce.param.assign(*param);     else ce.param.clear();
            cmd_head_.store(h + 1, std::memory_order_release);
            return;
        }
        // Full. With no callback running we are the consumer: apply now.
        if (!callback_live()) { drain_cmds(); continue; }
        if (wait > 5000) {   // ~0.5 s: the callback has stalled
            fprintf(stderr, "[AudioEngine] command queue full; dropping command\n");
            return;
        }
#ifndef AS_PLATFORM_WINDOWS
        usleep(100);
#else
        Sleep(1);
#endif
    }
}

size_t AudioEngine::drain_cmds() {
    size_t t = cmd_tail_.load(std::memory_order_relaxed);
    const size_t h = cmd_head_.load(std::memory_order_acquire);
    const size_t n = h - t;
    for (; t != h; ++t) apply_cmd(cmd_ring_[t % CMD_RING]);
    cmd_tail_.store(t, std::memory_order_release);
    return n;
}

void AudioEngine::apply_cmd(const CmdEntry& ce) {
    switch (ce.cmd) {
        case Cmd::Play:
            playing_.store(true, std::memory_order_relaxed);
            break;
        case Cmd::Stop: {
            playing_.store(false, std::memory_order_relaxed);
            Graph* g = active_graph_.load(std::memory_order_acquire);
            if (g) {
                // all notes off on all synth nodes
                for (auto& nid : g->eval_order()) {
                    auto* n = g->find_node(nid);
                    if (n) n->all_notes_off(-1);
                }
            }
            dispatcher_.clear_active();
            break;
        }
        case Cmd::Seek:
            dispatcher_.seek(ce.arg);
            current_beat_.store(ce.arg, std::memory_order_relaxed);
            {
                Graph* g = active_graph_.load(std::memory_order_acquire);
                if (g) for (auto& nid : g->eval_order()) {
                    auto* n = g->find_node(nid);
                    if (n) {
                        n->all_notes_off(-1);
                        n->on_seek(ce.arg);
                    }
                }
            }
            break;
        case Cmd::AllNotesOff: {
            Graph* g = active_graph_.load(std::memory_order_acquire);
            if (g) for (auto& nid : g->eval_order()) {
                auto* n = g->find_node(nid);
                if (n) n->all_notes_off(-1);
            }
            dispatcher_.clear_active();
            break;
        }
        case Cmd::SetParam: {
            Graph* g = active_graph_.load(std::memory_order_acquire);
            if (g) g->set_param(ce.node_id, ce.param, ce.value);
            st_params_applied_.fetch_add(1, std::memory_order_relaxed);
            break;
        }
    }
}

void AudioEngine::poll() {
    drain_transport_callbacks();

    // Periodic [ENGDBG] callback-health line, at most once a second, only
    // when blocks actually ran. poll() rides get_position, which the UI
    // polls continuously during playback.
    if (!debug_log_) return;
    auto now = std::chrono::steady_clock::now();
    if (now - dbg_last_print_ < std::chrono::seconds(1)) return;
    uint64_t blocks = st_blocks_.load(std::memory_order_relaxed);
    if (blocks == dbg_last_blocks_) return;
    uint64_t overruns = st_overruns_.load(std::memory_order_relaxed);
    double max_us = dbg_block_ns_max_.exchange(0, std::memory_order_relaxed) / 1000.0;
    double budget_us = 1e6 * cfg_.block_size / cfg_.sample_rate;
    fprintf(stderr, "[ENGDBG] callback: %llu blocks, max %.0f us (budget %.0f us), "
                    "%llu new overruns, playing=%d\n",
            (unsigned long long)(blocks - dbg_last_blocks_), max_us, budget_us,
            (unsigned long long)(overruns - dbg_last_overruns_),
            (int)playing_.load(std::memory_order_relaxed));
    dbg_last_blocks_   = blocks;
    dbg_last_overruns_ = overruns;
    dbg_last_print_    = now;
}

void AudioEngine::drain_transport_callbacks() {
    if (!transport_stop_pending_.load(std::memory_order_acquire))
        return;
    // on_transport_stop() is a plugin call: not during a graph build. Leave
    // it pending; a later poll() delivers it.
    if (build_busy()) return;
    if (!transport_stop_pending_.exchange(false, std::memory_order_acq_rel))
        return;
    // Prefer owned_graph_ (main-thread view) over active_graph_ to avoid the
    // atomic load and stay on the same thread as graph_mutex_.
    std::lock_guard<std::mutex> lk(graph_mutex_);
    if (owned_graph_) { owned_graph_->notify_transport_stop(); }
}

// ---------------------------------------------------------------------------
// Preview note injection
// ---------------------------------------------------------------------------

static TrackSourceNode* find_track_source(Graph* g, const std::string& node_id) {
    if (!g) return nullptr;
    if (!node_id.empty()) {
        return dynamic_cast<TrackSourceNode*>(g->find_node(node_id));
    }
    // Fallback: return the first track_source in eval order
    for (auto& nid : g->eval_order()) {
        auto* n = dynamic_cast<TrackSourceNode*>(g->find_node(nid));
        if (n) return n;
    }
    return nullptr;
}

void AudioEngine::preview_note_on(const std::string& node_id, int channel,
                                   int pitch, int velocity)
{
    std::lock_guard<std::mutex> lk(graph_mutex_);   // worker may retire the graph
    Graph* g = active_graph_.load(std::memory_order_acquire);
    auto* src = find_track_source(g, node_id);
    if (src) src->preview_note_on(channel, pitch, velocity);
}

void AudioEngine::preview_note_off(const std::string& node_id, int channel, int pitch) {
    std::lock_guard<std::mutex> lk(graph_mutex_);   // worker may retire the graph
    Graph* g = active_graph_.load(std::memory_order_acquire);
    auto* src = find_track_source(g, node_id);
    if (src) src->preview_note_off(channel, pitch);
}

void AudioEngine::preview_control_change(const std::string& node_id, int channel,
                                          int cc, int value)
{
    std::lock_guard<std::mutex> lk(graph_mutex_);   // worker may retire the graph
    Graph* g = active_graph_.load(std::memory_order_acquire);
    auto* src = find_track_source(g, node_id);
    if (src) src->preview_control_change(channel, cc, value);
}

void AudioEngine::preview_all_notes_off(const std::string& node_id) {
    std::lock_guard<std::mutex> lk(graph_mutex_);   // worker may retire the graph
    Graph* g = active_graph_.load(std::memory_order_acquire);
    if (!node_id.empty()) {
        auto* src = dynamic_cast<TrackSourceNode*>(g ? g->find_node(node_id) : nullptr);
        if (src) src->preview_all_notes_off();
        return;
    }
    // Silence all track_source nodes
    if (!g) return;
    for (auto& nid : g->eval_order()) {
        auto* src = dynamic_cast<TrackSourceNode*>(g->find_node(nid));
        if (src) src->preview_all_notes_off();
    }
}

// ---------------------------------------------------------------------------
// Live node reconfiguration
// ---------------------------------------------------------------------------

std::string AudioEngine::set_node_config(const std::string& node_id,
                                          const std::string& config_json)
{
    wait_for_build();   // configures the live plugin: not during a build
    // With the build worker idle, nothing can publish/retire until the main
    // thread (us) submits again, so the pointer stays valid below.
    Graph* g = active_graph_.load(std::memory_order_acquire);
    if (!g) return "no active graph";

    Node* node = g->find_node(node_id);
    if (!node) return "unknown node: " + node_id;

    nlohmann::json cfg;
    try { cfg = nlohmann::json::parse(config_json); }
    catch (const std::exception& e) { return std::string("config JSON error: ") + e.what(); }

    // PluginAdapterNode: route config changes through plugin->configure()
    if (auto* pa = dynamic_cast<PluginAdapterNode*>(node)) {
        for (auto& [key, val] : cfg.items()) {
            std::string str_val;
            if (val.is_string()) str_val = val.get<std::string>();
            else str_val = val.dump();
            pa->plugin()->configure(key, str_val);
        }
        return {};
    }

    // MixerNode: master_gain, channel_count
    if (auto* mx = dynamic_cast<MixerNode*>(node)) {
        if (cfg.contains("master_gain"))
            mx->set_param("master_gain", cfg["master_gain"].get<float>());
        // channel_count changes require a graph rebuild; flag as unsupported live
        if (cfg.contains("channel_count"))
            return "channel_count changes require a set_graph call";
        return {};
    }

#ifdef AS_ENABLE_LV2
    // LV2Node: named parameter updates — route through the command queue to
    // avoid a data race between this (IPC) thread and the audio thread which
    // may simultaneously read &pi.value inside lilv_instance_run().
    if (auto* lv = dynamic_cast<LV2Node*>(node)) {
        for (auto& [key, val] : cfg.items()) {
            if (key == "lv2_uri") return "lv2_uri changes require a set_graph call";
            send_param_cmd(node_id, key, val.get<float>());
        }
        return {};
    }
#endif

    return "node type does not support set_node_config";
}

std::string AudioEngine::get_node_data(const std::string& node_id,
                                        const std::string& port_id) {
    // Monitors poll this at UI rate: during a graph build, answer "no data"
    // instead of blocking (and instead of calling a plugin concurrently with
    // the worker's plugin calls).
    if (build_busy()) return "[]";
    // Access from main thread; use the mutex-guarded owned graph
    // rather than the atomic active_graph_ (which the audio thread reads).
    std::lock_guard<std::mutex> lk(graph_mutex_);
    Graph* g = owned_graph_.get();
    if (!g) return "[]";
    Node* node = g->find_node(node_id);
    if (!node) return "[]";
    auto* adapter = dynamic_cast<PluginAdapterNode*>(node);
    if (!adapter || !adapter->plugin()) return "[]";
    return adapter->plugin()->get_graph_data(port_id);
}

// ---------------------------------------------------------------------------
// PortAudio callback (audio thread)
// ---------------------------------------------------------------------------

int AudioEngine::pa_callback(const void* /*input*/, void* output,
                              unsigned long frames,
                              const PaStreamCallbackTimeInfo* /*time_info*/,
                              PaStreamCallbackFlags /*status_flags*/,
                              void* user_data)
{
    auto* self = static_cast<AudioEngine*>(user_data);
    float* out = static_cast<float*>(output);

    // Clamp: PortAudio may deliver more frames than requested block size.
    if (frames > MAX_BLOCK_SIZE) frames = MAX_BLOCK_SIZE;

    // Use pre-allocated heap buffers — stack arrays of MAX_BLOCK_SIZE floats
    // would blow the 8 KB ALSA callback stack.
    float* L = self->scratch_L_.data();
    float* R = self->scratch_R_.data();

    self->process_block(L, R, static_cast<int>(frames));

    // Interleave into PortAudio output buffer
    for (unsigned long i = 0; i < frames; ++i) {
        out[i*2    ] = L[i];
        out[i*2 + 1] = R[i];
    }
    return paContinue;
}

static thread_local bool tl_in_callback = false;
bool AudioEngine::in_audio_callback() { return tl_in_callback; }

void AudioEngine::process_block(float* L, float* R, int frames) {
    const auto t0 = std::chrono::steady_clock::now();
    tl_in_callback = true;
    process_block_inner(L, R, frames);
    tl_in_callback = false;
    const uint64_t ns = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - t0).count());

    // Single writer (this thread); a concurrent reset from stats_json() can
    // at worst lose one sample of the max — fine for diagnostics.
    st_blocks_.fetch_add(1, std::memory_order_relaxed);
    st_window_blocks_.fetch_add(1, std::memory_order_relaxed);
    st_block_ns_sum_.fetch_add(ns, std::memory_order_relaxed);
    if (ns > st_block_ns_max_.load(std::memory_order_relaxed))
        st_block_ns_max_.store(ns, std::memory_order_relaxed);
    if (ns > dbg_block_ns_max_.load(std::memory_order_relaxed))
        dbg_block_ns_max_.store(ns, std::memory_order_relaxed);
    const double budget_ns = 1e9 * frames / cfg_.sample_rate;
    if (static_cast<double>(ns) > budget_ns)
        st_overruns_.fetch_add(1, std::memory_order_relaxed);
}

void AudioEngine::process_block_inner(float* L, float* R, int frames) {
    // Commands, then loop range (both lock- and allocation-free).
    drain_cmds();
    poll_loop();

    // Check for pending schedule swap
    // (This thread is the dispatcher's sole owner while the callback runs.)
    Schedule* retired = nullptr;
    bool schedule_swapped = dispatcher_.check_pending(retired);
    if (retired) retire_schedule(retired);   // freed on the main thread
    if (schedule_swapped) st_schedule_swaps_.fetch_add(1, std::memory_order_relaxed);

    Graph* graph = active_graph_.load(std::memory_order_acquire);
    if (graph != st_last_graph_) {
        // A replaced graph while playing = every held voice, tail and model
        // state in the old instances is gone (until P2 adopts unchanged nodes).
        if (st_last_graph_ && graph && playing_.load(std::memory_order_relaxed))
            st_hot_swaps_.fetch_add(1, std::memory_order_relaxed);
        st_last_graph_ = graph;
    }

    // Restore channel setup state if:
    // 1. A schedule was just swapped during playback, OR
    // 2. setup_restore_pending_ is set (graph swap or play command)
    bool setup_needed = setup_restore_pending_.exchange(false, std::memory_order_acq_rel);
    if (schedule_swapped) {
        bool now_playing = playing_.load(std::memory_order_relaxed);
        if (now_playing) setup_needed = true;
    }
    
    if (setup_needed && graph)
        dispatcher_.restore_setup(graph, current_beat_.load(std::memory_order_relaxed));

    // Release notes left hanging by the swap: if the new schedule has no future
    // note_off for a still-sounding note (its track was muted, its placement
    // deleted, etc.), the note would otherwise sustain forever.  Most audible on
    // sustained instruments (DDSP/wind); decaying samples masked it by fading out.
    if (schedule_swapped && graph && playing_.load(std::memory_order_relaxed)) {
        double beat = current_beat_.load(std::memory_order_relaxed);
        orphans_.clear();                      // reserved: no allocation
        dispatcher_.collect_orphaned_notes(beat, orphans_);
        for (const auto& an : orphans_) {
            if (Node* n = graph->find_node(an.node_id))
                n->note_off(an.channel, an.pitch);
        }
        st_orphan_releases_.fetch_add(orphans_.size(), std::memory_order_relaxed);
    }

    bool now_playing = playing_.load(std::memory_order_relaxed);

    // Detect transport edges.  prev_playing_ is audio-thread-only state.
    bool just_started = now_playing  && !prev_playing_;
    bool just_stopped = !now_playing &&  prev_playing_;
    prev_playing_     = now_playing;

    if (just_stopped)
        transport_stop_pending_.store(true, std::memory_order_release);

    if (!now_playing || !graph) {
        // Still process graph (for preview notes) but without advancing beat
        if (graph) {
            double beat = current_beat_.load(std::memory_order_relaxed);
            float cur_bpm = tempo().bpm_at(beat, bpm_.load(std::memory_order_relaxed));
            double bps  = cur_bpm / 60.0 / cfg_.sample_rate;
            ProcessContext ctx { frames, cfg_.sample_rate, cur_bpm,
                                 beat, bps };
            graph->process(ctx);
            const float* gL = graph->output_L();
            const float* gR = graph->output_R();
            if (gL && gR) {
                std::memcpy(L, gL, frames * sizeof(float));
                std::memcpy(R, gR, frames * sizeof(float));
            } else {
                std::memset(L, 0, frames * sizeof(float));
                std::memset(R, 0, frames * sizeof(float));
            }
        } else {
            std::memset(L, 0, frames * sizeof(float));
            std::memset(R, 0, frames * sizeof(float));
        }
        graph_epoch_.fetch_add(1, std::memory_order_release);
        return;
    }

    // BPM: use tempo map if available, otherwise fixed bpm_
    double beat_pos = current_beat_.load(std::memory_order_relaxed);
    const TempoMap& tmap = tempo();   // load once: consistent for this block
    const float base_bpm = bpm_.load(std::memory_order_relaxed);
    float bpm = tmap.bpm_at(beat_pos, base_bpm);
    double bps      = bpm / 60.0 / cfg_.sample_rate;  // beats per sample
    double end_beat = tmap.advance(beat_pos, frames, cfg_.sample_rate, base_bpm);

    // Dispatch events to graph nodes
    dispatcher_.dispatch(beat_pos, end_beat, graph);

    // Process graph
    ProcessContext ctx { frames, cfg_.sample_rate, bpm, beat_pos, bps,
                         /*is_playing=*/true, just_started, /*transport_stopped=*/false };
    graph->process(ctx);

    const float* gL = graph->output_L();
    const float* gR = graph->output_R();
    if (gL && gR) {
        std::memcpy(L, gL, frames * sizeof(float));
        std::memcpy(R, gR, frames * sizeof(float));
    } else {
        std::memset(L, 0, frames * sizeof(float));
        std::memset(R, 0, frames * sizeof(float));
    }

    // Advance beat
    current_beat_.store(end_beat, std::memory_order_relaxed);

    // Loop / end-of-arrangement
    double arr_len = dispatcher_.arrangement_length();
    if (active_loop_.enabled) {
        if (end_beat >= active_loop_.end) {
            dispatcher_.seek(active_loop_.start);
            current_beat_.store(active_loop_.start, std::memory_order_relaxed);
        }
    } else if (arr_len > 0 && end_beat >= arr_len) {
        playing_.store(false, std::memory_order_relaxed);
        transport_stop_pending_.store(true, std::memory_order_release);
        if (graph) for (auto& nid : graph->eval_order()) {
            auto* n = graph->find_node(nid);
            if (n) n->all_notes_off(-1);
        }
        dispatcher_.clear_active();
        current_beat_.store(0.0, std::memory_order_relaxed);
    }

    // Signal to set_graph() that this block is complete and the audio thread
    // is no longer touching the graph pointer that was active at block start.
    graph_epoch_.fetch_add(1, std::memory_order_release);
}

// ---------------------------------------------------------------------------
// Offline render
// ---------------------------------------------------------------------------

std::vector<float> AudioEngine::render_offline(float tail_seconds, double duration_beats) {
    // Render what the user last asked for: let an in-flight build publish
    // (and its deferred schedule install) first.
    wait_for_build();

    // Grab current graph and build a fresh schedule-driven render.
    // This runs on the IPC thread.  The PortAudio callback also calls
    // graph->process() on the audio thread, so we must stop the stream for
    // the duration of this render to avoid a data race on the buffer pool.

    Graph* graph = active_graph_.load(std::memory_order_acquire);
    if (!graph) return {};

    // Park every callback FIRST: from here until resume_callbacks() the main
    // thread is the sole owner of the dispatcher, the graph and the command
    // queue. Pa_StopStream waits for the current callback to finish.
    bool stream_was_running = stream_ != nullptr;
    // The headless driver is a callback too: park it for the render.
    const bool driver_was_running = driver_running();
    const bool driver_was_realtime = driver_realtime_;
    const bool driver_was_capturing = capture_on_.load(std::memory_order_relaxed);
    if (driver_was_running) stop_driver();
    double saved_beat = current_beat_.load(std::memory_order_relaxed);
    if (stream_was_running) {
        PaError stop_err = Pa_StopStream(static_cast<PaStream*>(stream_));
        if (stop_err != paNoError)
            fprintf(stderr, "[AudioEngine] render_offline Pa_StopStream: %s\n",
                    Pa_GetErrorText(stop_err));
    }
    auto resume_callbacks = [&]() {
        if (stream_was_running) {
            dispatcher_.seek(saved_beat);
            current_beat_.store(saved_beat, std::memory_order_relaxed);
            PaError resume_err = Pa_StartStream(static_cast<PaStream*>(stream_));
            if (resume_err != paNoError)
                fprintf(stderr, "[AudioEngine] render_offline Pa_StartStream: %s\n",
                        Pa_GetErrorText(resume_err));
        }
        if (driver_was_running) {
            dispatcher_.seek(saved_beat);
            current_beat_.store(saved_beat, std::memory_order_relaxed);
            start_driver(driver_was_realtime, driver_was_capturing);
        }
    };

    // A schedule sent while the callback was live may still be pending.
    {
        Schedule* retired = nullptr;
        dispatcher_.check_pending(retired);
        delete retired;
        drain_retired();
    }

    // Apply queued parameter changes before rendering: the loop below calls
    // graph->process() directly and never runs process_block, so a set_param
    // issued before an offline render would otherwise be dropped. Transport
    // commands (Play/Stop/Seek/AllNotesOff) are put back for the live
    // callback, since the offline render drives its own transport.
    {
        std::vector<CmdEntry> keep;
        {
            size_t t = cmd_tail_.load(std::memory_order_relaxed);
            const size_t h = cmd_head_.load(std::memory_order_acquire);
            for (; t != h; ++t) {
                const CmdEntry& ce = cmd_ring_[t % CMD_RING];
                if (ce.cmd == Cmd::SetParam) apply_cmd(ce);
                else                         keep.push_back(ce);
            }
            cmd_tail_.store(t, std::memory_order_release);
        }
        for (auto& ce : keep)
            push_cmd(ce.cmd, ce.arg, &ce.node_id, &ce.param, ce.value);
    }

    float bpm     = bpm_.load(std::memory_order_relaxed);
    double length = (duration_beats > 0.0) ? duration_beats
                                            : dispatcher_.arrangement_length();
    if (length <= 0.0) { resume_callbacks(); return {}; }

    // Main thread is the only tempo writer and this runs on it, so the map
    // can't be retired underneath us here.
    const TempoMap& tmap = tempo();
    double total_seconds = tmap.empty()
        ? (length * 60.0 / bpm + tail_seconds)
        : (tmap.beat_to_seconds(length, bpm) + tail_seconds);
    int    total_frames  = static_cast<int>(total_seconds * cfg_.sample_rate);
    int    block         = cfg_.block_size;

    std::vector<float> output;
    output.reserve(total_frames * 2);

    dispatcher_.seek(0.0);

    double beat_pos = 0.0;
    int    frames_done = 0;

    while (frames_done < total_frames) {
        int n = std::min(block, total_frames - frames_done);
        float block_bpm = tmap.bpm_at(beat_pos, bpm);
        double bps      = block_bpm / 60.0 / cfg_.sample_rate;
        double end_beat = tmap.advance(beat_pos, n, cfg_.sample_rate, bpm);

        dispatcher_.dispatch(beat_pos, end_beat, graph);

        bool is_first = (frames_done == 0);
        bool is_last  = (frames_done + n >= total_frames);

        ProcessContext ctx { n, cfg_.sample_rate, block_bpm, beat_pos, bps,
                             /*is_playing=*/true,
                             /*transport_started=*/is_first,
                             /*transport_stopped=*/is_last };
        graph->process(ctx);

        const float* gL = graph->output_L();
        const float* gR = graph->output_R();
        if (gL && gR) {
            for (int i = 0; i < n; ++i) {
                output.push_back(gL[i]);
                output.push_back(gR[i]);
            }
        } else {
            output.insert(output.end(), n * 2, 0.0f);
        }

        beat_pos = end_beat;
        frames_done += n;
    }

    // Notify plugins that the render is done — safe here as we're on the
    // main thread and the PA stream is stopped for the render duration.
    graph->notify_transport_stop();

    // Resume the real-time callback, restoring beat position to pre-render
    // state so live playback isn't disrupted by the offline render scrub.
    resume_callbacks();

    return output;
}

std::vector<uint8_t> AudioEngine::render_offline_wav(float tail_seconds, double duration_beats) {
    auto pcm = render_offline(tail_seconds, duration_beats);
    if (pcm.empty()) return {};
    return make_wav(pcm, static_cast<int>(cfg_.sample_rate), 2);
}

// ---------------------------------------------------------------------------
// Headless live driver (tests / observability)
// ---------------------------------------------------------------------------

std::string AudioEngine::start_driver(bool realtime, bool capture) {
    if (stream_) return "a PortAudio stream is open; the headless driver would race it";
    stop_driver();
    driver_L_.assign(MAX_BLOCK_SIZE, 0.0f);
    driver_R_.assign(MAX_BLOCK_SIZE, 0.0f);
    driver_realtime_ = realtime;
    capture_on_.store(capture, std::memory_order_relaxed);
    driver_running_.store(true, std::memory_order_release);
    driver_thread_ = std::thread([this] { driver_loop(); });
    return {};
}

void AudioEngine::stop_driver() {
    driver_running_.store(false, std::memory_order_release);
    if (driver_thread_.joinable()) driver_thread_.join();
}

void AudioEngine::driver_loop() {
    using clk = std::chrono::steady_clock;
    const int frames = cfg_.block_size;
    const auto period = std::chrono::duration_cast<clk::duration>(
        std::chrono::duration<double>(frames / static_cast<double>(cfg_.sample_rate)));
    // ~10 minutes of interleaved stereo; beyond that capture silently stops.
    const size_t cap = static_cast<size_t>(cfg_.sample_rate) * 2 * 600;
    auto next = clk::now();
    while (driver_running_.load(std::memory_order_acquire)) {
        process_block(driver_L_.data(), driver_R_.data(), frames);
        if (capture_on_.load(std::memory_order_relaxed)) {
            std::lock_guard<std::mutex> lk(capture_mutex_);
            if (capture_.size() < cap) {
                for (int i = 0; i < frames; ++i) {
                    capture_.push_back(driver_L_[i]);
                    capture_.push_back(driver_R_[i]);
                }
            }
        }
        if (driver_realtime_) {
            next += period;
            std::this_thread::sleep_until(next);
        } else {
            std::this_thread::yield();
        }
    }
}

std::vector<float> AudioEngine::take_capture() {
    std::lock_guard<std::mutex> lk(capture_mutex_);
    std::vector<float> out;
    out.swap(capture_);
    return out;
}

std::vector<float> AudioEngine::pump(int n_blocks) {
    std::vector<float> out;
    if (callback_live() || n_blocks <= 0) return out;
    // pump IS the callback here; with no callback live the worker would free
    // a retiring graph immediately, so don't let one publish mid-pump.
    wait_for_build();
    const int frames = cfg_.block_size;
    std::vector<float> L(frames), R(frames);
    out.reserve(static_cast<size_t>(n_blocks) * frames * 2);
    for (int b = 0; b < n_blocks; ++b) {
        process_block(L.data(), R.data(), frames);
        for (int i = 0; i < frames; ++i) {
            out.push_back(L[i]);
            out.push_back(R[i]);
        }
    }
    return out;
}

std::string AudioEngine::stats_json(bool reset_window) {
    const uint64_t wblocks = reset_window
        ? st_window_blocks_.exchange(0, std::memory_order_relaxed)
        : st_window_blocks_.load(std::memory_order_relaxed);
    const uint64_t wsum = reset_window
        ? st_block_ns_sum_.exchange(0, std::memory_order_relaxed)
        : st_block_ns_sum_.load(std::memory_order_relaxed);
    const uint64_t wmax = reset_window
        ? st_block_ns_max_.exchange(0, std::memory_order_relaxed)
        : st_block_ns_max_.load(std::memory_order_relaxed);
    const uint64_t created   = NodeLifetime::created.load(std::memory_order_relaxed);
    const uint64_t destroyed = NodeLifetime::destroyed.load(std::memory_order_relaxed);

    json last;
    {
        std::lock_guard<std::mutex> lk(graph_mutex_);
        last = json::parse(last_set_graph_json_);
    }
    size_t captured = 0;
    {
        std::lock_guard<std::mutex> lk(capture_mutex_);
        captured = capture_.size() / 2;
    }
    json j = {
        {"blocks",           st_blocks_.load(std::memory_order_relaxed)},
        {"block_us_max",     wmax / 1000.0},
        {"block_us_avg",     wblocks ? (wsum / 1000.0) / wblocks : 0.0},
        {"block_budget_us",  1e6 * cfg_.block_size / cfg_.sample_rate},
        {"overruns",         st_overruns_.load(std::memory_order_relaxed)},
        {"hot_swaps",        st_hot_swaps_.load(std::memory_order_relaxed)},
        {"orphan_releases",  st_orphan_releases_.load(std::memory_order_relaxed)},
        {"schedule_swaps",   st_schedule_swaps_.load(std::memory_order_relaxed)},
        {"params_applied",   st_params_applied_.load(std::memory_order_relaxed)},
        {"set_graph_calls",  st_set_graph_calls_.load(std::memory_order_relaxed)},
        {"build_busy",       build_busy()},
        // Process-wide (all engines in this process).
        {"nodes_created",    created},
        {"nodes_destroyed",  destroyed},
        {"nodes_live",       created - destroyed},
        {"last_set_graph",   last},
        {"driver",           {{"running",  driver_running()},
                              {"realtime", driver_realtime_},
                              {"captured_frames", captured}}},
        {"stream_open",      stream_ != nullptr},
    };
    return j.dump();
}
