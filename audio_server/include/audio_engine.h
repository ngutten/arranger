#pragma once
// audio_engine.h
// Owns the PortAudio stream, the signal graph, and the event dispatcher.
//
// Threading model mirrors the Python engine exactly:
//   Main thread: set_graph(), set_schedule(), play/stop/seek, set_param()
//   Audio thread: callback only — reads graph + dispatcher, never allocates

#include <portaudio.h>
#include "graph.h"
#include "scheduler.h"
#include <memory>
#include <atomic>
#include <string>
#include <functional>
#include <mutex>
#include <vector>
#include <thread>
#include <chrono>
#include <condition_variable>

struct AudioEngineConfig {
    float sample_rate  = 44100.0f;
    int   block_size   = 512;
    int   output_device = -1;    // -1 = default
    // When false, the engine never touches the audio hardware: PortAudio is not
    // initialized and no stream can be opened. Offline/headless rendering
    // (render_offline) is pure DSP and works fully in this mode — use it for
    // tests and headless renders so a busy audio device (another process, a
    // browser tab) can't interfere. Live playback requires this true.
    bool  enable_audio = true;
    // set_graph builds on a worker thread and waits up to this long for the
    // result. Faster builds (nearly all: unchanged nodes are adopted) return
    // "ok" as before; a slower one (loading a model / soundfont) returns
    // "pending" and finishes in the background. 0 = always background
    // (tests); negative = always wait.
    int   graph_build_wait_ms = 20;
    // Tests only: the build worker sleeps this long before each build, to
    // hold a "build in progress" window open deterministically (a real model
    // load is only slow the first time — the OS caches the files).
    int   graph_build_test_delay_ms = 0;
};

// Piecewise-constant tempo map: holds BPM at each beat position.
// Between points, BPM is constant at the last point's value.
struct TempoPoint { double beat; float bpm; };

struct TempoMap {
    std::vector<TempoPoint> points;  // sorted by beat

    bool empty() const { return points.empty(); }

    // Return BPM at the given beat (last point at or before beat).
    // Falls back to fallback_bpm if before the first point or map is empty.
    float bpm_at(double beat, float fallback_bpm) const {
        if (points.empty()) return fallback_bpm;
        // Binary search for last point <= beat
        // std::upper_bound finds first point > beat, then we go back one
        auto it = std::upper_bound(points.begin(), points.end(), beat,
            [](double b, const TempoPoint& tp) { return b < tp.beat; });
        if (it == points.begin()) return fallback_bpm;
        --it;
        return it->bpm;
    }

    // Advance from start_beat by 'frames' samples, integrating the
    // piecewise-constant tempo curve.  Returns the end beat.
    double advance(double start_beat, int frames, float sample_rate,
                   float fallback_bpm) const {
        if (points.empty()) {
            double bps = fallback_bpm / 60.0 / sample_rate;
            return start_beat + frames * bps;
        }
        double beat = start_beat;
        int remaining = frames;
        while (remaining > 0) {
            float bpm = bpm_at(beat, fallback_bpm);
            double bps = bpm / 60.0 / sample_rate;
            // Find next tempo change after current beat
            auto it = std::upper_bound(points.begin(), points.end(), beat,
                [](double b, const TempoPoint& tp) { return b < tp.beat; });
            if (it != points.end()) {
                // How many samples until the next tempo point?
                double beats_to_next = it->beat - beat;
                int samples_to_next = static_cast<int>(beats_to_next / bps);
                if (samples_to_next <= 0) samples_to_next = 1;
                if (samples_to_next <= remaining) {
                    beat += samples_to_next * bps;
                    remaining -= samples_to_next;
                    continue;
                }
            }
            // Consume all remaining samples at current BPM
            beat += remaining * bps;
            remaining = 0;
        }
        return beat;
    }

    // Integrate tempo from beat 0 to target_beat and return seconds.
    double beat_to_seconds(double target_beat, float fallback_bpm) const {
        if (target_beat <= 0.0) return 0.0;
        if (points.empty()) return target_beat * 60.0 / fallback_bpm;
        double seconds = 0.0;
        double prev_beat = 0.0;
        float cur_bpm = fallback_bpm;
        for (auto& tp : points) {
            if (tp.beat >= target_beat) break;
            if (tp.beat > prev_beat) {
                seconds += (tp.beat - prev_beat) * 60.0 / cur_bpm;
                prev_beat = tp.beat;
            }
            cur_bpm = tp.bpm;
        }
        // Remaining segment
        seconds += (target_beat - prev_beat) * 60.0 / cur_bpm;
        return seconds;
    }
};

class AudioEngine {
public:
    explicit AudioEngine(const AudioEngineConfig& cfg = {});
    ~AudioEngine();

    // Not copyable or movable — owns a PortAudio stream.
    AudioEngine(const AudioEngine&) = delete;
    AudioEngine& operator=(const AudioEngine&) = delete;

    // -----------------------------------------------------------------------
    // Setup (main thread)
    // -----------------------------------------------------------------------

    // Open the PortAudio stream. Call before play().
    // Returns error string on failure, empty on success.
    std::string open();

    // Close stream and free resources.
    void close();

    // True when a callback is running: a PortAudio stream or the headless
    // live driver (start_driver).
    bool is_open() const { return callback_live(); }

    // -----------------------------------------------------------------------
    // Headless live path (tests / observability — no audio hardware)
    // -----------------------------------------------------------------------
    // The live path (process_block: command queue, schedule swaps, setup
    // restore, loop wrap, graph retirement) normally only runs inside the
    // PortAudio callback, so nothing but a human with speakers exercised it.
    // These drive the SAME process_block without a device.

    // Start a thread that calls process_block() like the audio callback.
    // realtime=true paces it at block cadence (sleep_until); false runs as
    // fast as possible (stress tests). capture=true records the output
    // (interleaved stereo, capped at ~10 minutes) for take_capture().
    // Fails if a real PortAudio stream is open.
    std::string start_driver(bool realtime, bool capture);
    void        stop_driver();
    bool        driver_running() const { return driver_running_.load(std::memory_order_acquire); }
    // Return and clear the captured interleaved-stereo output.
    std::vector<float> take_capture();

    // Run n blocks of process_block() synchronously on the calling thread and
    // return the interleaved stereo output. Deterministic: use for tests that
    // need exact block boundaries. Returns empty if a callback is live.
    std::vector<float> pump(int n_blocks);

    // True while the calling thread is inside process_block (the audio
    // callback, the headless driver, or pump). For RT-safety checks.
    static bool in_audio_callback();

    // Counters / timings as a JSON object string (see engine_stats in
    // protocol.h). reset_window zeroes the per-window block timing stats.
    std::string stats_json(bool reset_window);

    // -----------------------------------------------------------------------
    // Graph management (main thread)
    // -----------------------------------------------------------------------

    // Parse graph JSON, build nodes, activate, swap in atomically — on the
    // graph-build worker. Returns error string on failure, "" when published,
    // or GRAPH_PENDING when the build is still running after
    // cfg.graph_build_wait_ms. While a build is pending:
    //   set_schedule  -> installed (with lyric delivery) after the publish
    //   set_param     -> applied now AND replayed after the publish
    //   prerender / render / set_node_config / pump -> wait for the build
    //   get_node_data -> "[]";  transport-stop callbacks -> deferred
    // A newer set_graph replaces a queued (not yet started) one.
    static constexpr const char* GRAPH_PENDING = "pending";
    std::string set_graph(const std::string& graph_json);
    // Block until no graph build or deferred delivery is outstanding.
    void wait_for_build();
    bool build_busy();
    // One-shot: error from a background build that finished after its
    // set_graph returned GRAPH_PENDING ("" if none).
    std::string take_async_graph_error();

    // -----------------------------------------------------------------------
    // Schedule management (main thread)
    // -----------------------------------------------------------------------

    std::string set_schedule(const std::string& schedule_json);

    // -----------------------------------------------------------------------
    // Transport (main thread — thread-safe)
    // -----------------------------------------------------------------------

    void play();
    void prerender();
    void stop();
    void seek(double beat);
    void set_loop(double start, double end);   // call with (0,0) to disable
    void disable_loop();
    void set_bpm(float bpm) { bpm_.store(bpm, std::memory_order_relaxed); }
    void set_tempo_map(TempoMap map);
    float current_bpm() const;

    // Latest master-bus meter (peak/RMS/gain-reduction).  {valid=false} if the
    // graph has no terminal mixer node yet.
    MeterSnapshot master_meter() const;

    // Per-mixer-input-channel meters (one per stereo input pair). Empty if the
    // graph has no terminal mixer node.
    std::vector<MeterSnapshot> channel_meters() const;

    // Poll for pending transport callbacks (on_transport_stop etc.).
    // Call from any main-thread entry point; no-op if nothing is pending.
    void poll();

    double current_beat() const { return current_beat_.load(std::memory_order_relaxed); }
    bool   is_playing()   const { return playing_.load(std::memory_order_relaxed); }

    // -----------------------------------------------------------------------
    // Parameter control (main thread — forwarded to graph atomically)
    // -----------------------------------------------------------------------

    void set_param(const std::string& node_id, const std::string& param, float value);

    // -----------------------------------------------------------------------
    // Preview note injection (main thread — bypasses schedule/transport)
    // -----------------------------------------------------------------------
    // These route to TrackSourceNode::preview_note_on/off, which are
    // thread-safe and queue events for the next audio block.

    // node_id should be a track_source node (e.g. "track_abc").
    // If empty, routes to the first track_source found (convenience fallback).
    void preview_note_on (const std::string& node_id, int channel, int pitch, int velocity);
    void preview_note_off(const std::string& node_id, int channel, int pitch);
    // Silence all preview notes on the given source node (or all if node_id is empty).
    void preview_all_notes_off(const std::string& node_id);
    // Live MIDI control-change injection (e.g. mod wheel → DDSP custom driver).
    // Routed to the source node's downstream synths via control_change().
    void preview_control_change(const std::string& node_id, int channel, int cc, int value);

    // -----------------------------------------------------------------------
    // Live node reconfiguration (main thread)
    // -----------------------------------------------------------------------
    // Update mutable config on an existing processor node without rebuilding
    // the graph. Supported keys by type — see protocol.h / API spec.
    // Returns error string on failure, empty on success.
    std::string set_node_config(const std::string& node_id, const std::string& config_json);

    /// Retrieve plugin graph/monitor data.  port_id is passed to Plugin::get_graph_data().
    /// Returns the JSON string returned by the plugin, or "[]" if node not found.
    std::string get_node_data(const std::string& node_id, const std::string& port_id);

    // -----------------------------------------------------------------------
    // Offline render (main thread — blocking, uses same graph+schedule)
    // -----------------------------------------------------------------------

    // Returns interleaved stereo float32 PCM.
    // Renders until arrangement_length + tail_seconds.
    // duration_beats overrides arrangement_length when > 0 (useful for graphs
    // with no scheduled events, e.g. an LFO with no note data).
    std::vector<float> render_offline(float tail_seconds = 1.0f,
                                      double duration_beats = 0.0);

    // Convenience: returns WAV file bytes.
    std::vector<uint8_t> render_offline_wav(float tail_seconds = 1.0f,
                                            double duration_beats = 0.0);

    float sample_rate() const { return cfg_.sample_rate; }
    int   block_size()  const { return cfg_.block_size;  }

    float bpm() const { return bpm_.load(std::memory_order_relaxed); }

private:
    AudioEngineConfig cfg_;
    void* stream_ = nullptr;  // PaStream* — opaque to avoid PortAudio header in API

    // Graph — swapped atomically. Audio thread reads active_graph_.
    //
    // Retirement protocol
    // -------------------
    // graph_epoch_ is incremented by the audio thread at the END of every
    // process_block() call (after graph->process() returns).  set_graph()
    // records the epoch before storing the new graph pointer, then waits
    // until the epoch advances before destroying the old graph.  This
    // guarantees the audio thread has completed at least one full block with
    // the new graph (and therefore is no longer inside any old-graph code)
    // before we free the retiring graph.
    std::unique_ptr<Graph>       pending_graph_;
    std::atomic<Graph*>          active_graph_  { nullptr };
    std::unique_ptr<Graph>       owned_graph_;
    std::unique_ptr<Graph>       retiring_graph_;
    mutable std::mutex           graph_mutex_;   // const meter readers lock it too
    std::atomic<uint64_t>        graph_epoch_   { 0 };

    // Dispatcher — lives on audio thread
    Dispatcher dispatcher_;

    // Transport state (written by audio thread, readable from main)
    std::atomic<double> current_beat_ { 0.0 };
    std::atomic<bool>   playing_      { false };

    // Loop range: written by the main thread, read by the audio thread through
    // a seqlock (no allocation, no lock on the audio side). The reader copies
    // into active_loop_ only when it gets a consistent snapshot of a newer seq.
    struct LoopState { double start = 0; double end = 0; bool enabled = false; };
    std::atomic<uint32_t>    loop_seq_      { 0 };      // odd while being written
    std::atomic<double>      loop_start_    { 0.0 };
    std::atomic<double>      loop_end_      { 0.0 };
    std::atomic<bool>        loop_enabled_  { false };
    std::mutex               loop_write_mutex_;
    uint32_t                 loop_seen_seq_ = 0;        // audio thread only
    LoopState                active_loop_;              // audio thread only
    void publish_loop(double start, double end, bool enabled);
    void poll_loop();                                   // audio thread

    // Command queue: single-consumer ring (the callback, or the main thread
    // when no callback is live). Producers serialize on cmd_mutex_ and write
    // into preallocated slots; the consumer never locks and never frees.
    enum class Cmd { Play, Stop, Seek, AllNotesOff, SetParam };
    struct CmdEntry {
        Cmd         cmd = Cmd::Play;
        double      arg = 0.0;
        std::string node_id;
        std::string param;
        float       value = 0.0f;
    };
    static constexpr size_t  CMD_RING = 4096;
    std::vector<CmdEntry>    cmd_ring_;                 // CMD_RING slots
    std::atomic<size_t>      cmd_head_ { 0 };           // next slot to write
    std::atomic<size_t>      cmd_tail_ { 0 };           // next slot to read
    std::mutex               cmd_mutex_;                // producers only
    void push_cmd(Cmd c, double arg, const std::string* node_id,
                  const std::string* param, float value);
    void apply_cmd(const CmdEntry& ce);                 // consumer side
    size_t drain_cmds();                                // consumer side

    // Schedules replaced by the audio thread are handed here and freed on the
    // main thread (drain_retired), never deleted inside the callback.
    static constexpr size_t  RETIRE_SLOTS = 64;
    std::atomic<Schedule*>   retired_sched_[RETIRE_SLOTS] {};
    void retire_schedule(Schedule* s);                  // audio thread
    void drain_retired();                               // main thread
    // check_pending from the main thread: only legal when no callback is live.
    void adopt_pending_schedule_main();

    std::vector<Dispatcher::ActiveNote> orphans_;      // audio-thread scratch

    // Set from graph JSON or set_bpm(); read by the callback + render.
    std::atomic<float> bpm_ { 120.0f };
    // Piecewise-constant tempo automation; empty = use bpm_.
    // Published like the graph: the main thread builds a new map, swaps the
    // atomic pointer, waits for the audio thread to finish a block
    // (graph_epoch_), then frees the old one. Readers load the pointer ONCE
    // per block via tempo(). Never mutate a published map in place.
    std::atomic<const TempoMap*> tempo_map_ { nullptr };
    std::unique_ptr<const TempoMap> owned_tempo_;
    std::mutex tempo_write_mutex_;
    const TempoMap& tempo() const {
        static const TempoMap kEmpty;
        const TempoMap* p = tempo_map_.load(std::memory_order_acquire);
        return p ? *p : kEmpty;
    }

    // Transport edge detection — audio thread only, no atomics needed.
    bool  prev_playing_  = false;

    // Set by the audio thread when it transitions playing→stopped; cleared by
    // drain_transport_callbacks() on the main thread after calling
    // on_transport_stop() on all plugin adapters.
    std::atomic<bool> transport_stop_pending_ { false };

    // Set by set_graph() or play() to trigger setup event restoration on the
    // audio thread at the next block.
    std::atomic<bool> setup_restore_pending_ { false };

    // Call on_transport_stop() on all plugins in the current graph.
    // Must be called from the main thread only.
    void drain_transport_callbacks();

    // Heap-allocated scratch buffers for the PortAudio callback.
    // Allocated in open() to avoid the 32 KB stack overflow that two
    // MAX_BLOCK_SIZE float arrays would cause in an 8 KB ALSA callback stack.
    std::vector<float> scratch_L_;
    std::vector<float> scratch_R_;

    void send_cmd(Cmd c, double arg = 0.0);
    void send_param_cmd(const std::string& node_id, const std::string& param, float value);

    // PortAudio callback — static trampoline
    static int pa_callback(
        const void* input, void* output,
        unsigned long frames,
        const PaStreamCallbackTimeInfo* time_info,
        PaStreamCallbackFlags status_flags,
        void* user_data
    );

    // process_block = timing/counters wrapper around process_block_inner.
    void process_block(float* out_L, float* out_R, int frames);
    void process_block_inner(float* out_L, float* out_R, int frames);

    bool callback_live() const {
        return stream_ != nullptr || driver_running_.load(std::memory_order_acquire);
    }

    // --- Graph build worker (P3) ---
    // build_mutex_ guards every build_* / deferred_* / async_error_ field.
    // Invariant: while build_busy_ is true the MAIN thread makes no plugin
    // calls (the worker may be configuring/activating new instances, or
    // delivering lyrics), so plugin lifecycle calls never run concurrently.
    std::string build_and_publish(const std::string& graph_json);   // worker
    void build_worker_loop();
    void ensure_build_worker();
    void stop_build_worker();
    std::thread              build_thread_;
    std::mutex               build_mutex_;
    std::condition_variable  build_cv_;        // -> worker
    std::condition_variable  build_done_cv_;   // -> waiters
    std::string              build_job_;
    bool                     build_job_ready_ = false;
    bool                     build_busy_      = false;
    bool                     build_stop_      = false;
    uint64_t                 build_submitted_ = 0;   // seq of latest job
    uint64_t                 build_done_seq_  = 0;   // seq of last finished job
    std::string              build_done_err_;
    std::string              async_error_;
    std::unique_ptr<Schedule> deferred_sched_;
    struct DeferredParam { std::string node_id, param; float value; };
    std::vector<DeferredParam> deferred_params_;
    void deliver_schedule(std::unique_ptr<Schedule> sched);   // lyric push + swap

    // --- Headless driver ---
    void driver_loop();
    std::thread              driver_thread_;
    std::atomic<bool>        driver_running_  { false };
    bool                     driver_realtime_ = true;
    std::atomic<bool>        capture_on_      { false };
    std::mutex               capture_mutex_;
    std::vector<float>       capture_;
    std::vector<float>       driver_L_, driver_R_;

    // --- Observability (engine_stats / ARRANGER_ENGINE_DEBUG=1) ---
    // Audio-thread-written counters are relaxed atomics: a handful of
    // increments + two clock reads per block, cheap enough to leave on.
    bool                     debug_log_ = false;      // [ENGDBG] lines to stderr
    std::atomic<uint64_t>    st_blocks_          { 0 };
    std::atomic<uint64_t>    st_block_ns_sum_    { 0 };   // window
    std::atomic<uint64_t>    st_block_ns_max_    { 0 };   // window
    std::atomic<uint64_t>    st_window_blocks_   { 0 };
    std::atomic<uint64_t>    st_overruns_        { 0 };   // block took > its duration
    std::atomic<uint64_t>    st_hot_swaps_       { 0 };   // graph replaced while playing
    std::atomic<uint64_t>    st_orphan_releases_ { 0 };   // notes cut by schedule swap
    std::atomic<uint64_t>    st_schedule_swaps_  { 0 };   // swaps taken on audio thread
    std::atomic<uint64_t>    st_params_applied_  { 0 };   // SetParam drained
    std::atomic<uint64_t>    st_set_graph_calls_ { 0 };
    Graph*                   st_last_graph_ = nullptr;   // audio thread only
    // Separate window for the periodic [ENGDBG] print so it doesn't disturb
    // engine_stats windows.
    std::atomic<uint64_t>    dbg_block_ns_max_   { 0 };
    uint64_t                 dbg_last_blocks_    = 0;
    uint64_t                 dbg_last_overruns_  = 0;
    std::chrono::steady_clock::time_point dbg_last_print_ {};
    // Last set_graph breakdown (main thread only, under graph_mutex_).
    std::string              last_set_graph_json_ = "null";
};
