#pragma once
// scheduler.h
// Converts a sorted list of beat-timed events into per-block node dispatches.
//
// The schedule is built on the main thread from JSON and swapped atomically,
// exactly mirroring the Python engine's build_schedule / _pending_schedule
// pattern. The audio thread calls dispatch() once per block.

#include <vector>
#include <string>
#include <atomic>
#include <memory>
#include "graph.h"

// ---------------------------------------------------------------------------
// Event types (mirror protocol.h / Python engine constants)
// ---------------------------------------------------------------------------

enum class EventType : uint8_t {
    NoteOn      = 0,
    NoteOff     = 1,
    Program     = 2,   // pitch=program, velocity=bank
    Volume      = 3,   // pitch=volume
    Bend        = 4,   // pitch=14-bit bend value (8192=center)
    Control     = 5,   // value=normalized 0..1, delivered to control_source node
    NoteTune    = 6,   // per-note pitch offset; channel=ch, pitch=note, value=semitones (float)
    NoteAttr    = 7,   // per-note attribute; channel=ch, pitch=note, port_id=attr id, value=float.
                       // Latched at note-on by the consuming synth (see note_attr_latch.h).
    Pan         = 8,   // pitch=pan (0..127, 64=center)
};

struct SchedEvent {
    double    beat;
    EventType type;
    uint8_t   channel;
    uint8_t   pitch;
    uint8_t   velocity;
    float     value;       // used by Control events
    std::string node_id;   // target node
    std::string lyric;     // NoteOn only: per-note lyric syllable for singing plugins
    std::string port_id;   // Control events only: if non-empty, value is delivered via
                           // set_param(port_id, value) instead of push_control(). Used
                           // to automate a specific named parameter on a node (e.g.,
                           // mixer gain_N) without wiring a control_source.
};

// ---------------------------------------------------------------------------
// Schedule
// ---------------------------------------------------------------------------

class Schedule {
public:
    // Build from JSON EventBatch. Returns nullptr on parse error.
    static std::unique_ptr<Schedule> from_json(
        const std::string& json,
        std::string& error_out
    );

    // Sorted event list (by beat, then type priority: off < bend/prog < on).
    const std::vector<SchedEvent>& events() const { return events_; }

    double total_length_beats() const { return total_length_; }

    // Extract all setup-type events (program, volume, bend) up to a given beat.
    // Used to restore channel state after a graph swap. Allocates: main
    // thread / tests only. The audio thread uses Dispatcher::restore_setup.
    std::vector<SchedEvent> get_setup_events_before(double beat) const;

    // Setup events (program/volume/pan/bend) in schedule order, and for each
    // the position (in setup_idx) of the next setup event with the same
    // (node, channel, type), or -1. Built in from_json so the audio thread
    // can find "the latest value at beat X" without a map.
    const std::vector<uint32_t>& setup_indices() const { return setup_idx_; }
    const std::vector<int32_t>&  setup_next_same() const { return setup_next_; }

private:
    std::vector<SchedEvent> events_;
    double total_length_ = 0.0;
    std::vector<uint32_t>   setup_idx_;
    std::vector<int32_t>    setup_next_;
    void index_setup_events();
};

// ---------------------------------------------------------------------------
// Dispatcher
// ---------------------------------------------------------------------------
// Lives on the audio thread. Holds a reference to the current schedule
// and dispatches events to nodes in the graph.

class Dispatcher {
public:
    Dispatcher();
    ~Dispatcher();   // frees current + pending (callbacks must be stopped)
    Dispatcher(const Dispatcher&) = delete;
    Dispatcher& operator=(const Dispatcher&) = delete;

    // Swap in a new schedule (called from main thread; atomic pointer swap).
    // Returns the previous PENDING schedule (never seen by the audio thread),
    // which the caller deletes.
    Schedule* swap_schedule(Schedule* next);

    // Install a pending schedule, if any. Returns true if a swap occurred and
    // hands back the replaced schedule in `retired` (never deletes it: the
    // audio thread must not free). Ownership rule: exactly ONE thread calls
    // this at a time — the callback while one is live, else the main thread.
    bool check_pending(Schedule*& retired);

    // Dispatch all events in [start_beat, end_beat) to graph nodes.
    void dispatch(double start_beat, double end_beat, Graph* graph);

    // Seek: reindex to the given beat position.
    void seek(double beat);

    // Total arrangement length from current schedule (0 if no schedule).
    double arrangement_length() const;

    // Apply setup events immediately (called after graph swap during playback)
    void apply_setup_events(const std::vector<SchedEvent>& events, Graph* graph, double current_beat);

    // Allocation-free equivalent of
    //   apply_setup_events(current_schedule()->get_setup_events_before(beat), graph, beat)
    // for the audio thread.
    void restore_setup(Graph* graph, double current_beat);

    // Access current schedule (for extracting setup events)
    const Schedule* current_schedule() const { return current_; }

    // A note that has been note_on'd but not yet note_off'd by dispatch().
    struct ActiveNote { std::string node_id; uint8_t channel; uint8_t pitch; };

    // After a schedule swap, find sounding notes that the *new* schedule will
    // never release — i.e. there is no future NoteOff at/after `beat` for that
    // (node, channel, pitch).  Such notes are orphaned (e.g. their track was
    // muted, so its events were dropped) and would hang forever.  Returns them
    // and removes them from the active set so the caller can note_off() each.
    void collect_orphaned_notes(double beat, std::vector<ActiveNote>& out);

    // Forget all sounding notes — call when notes are silenced outside dispatch
    // (stop, seek, end-of-arrangement all-notes-off) so the active set stays in
    // sync and a later swap doesn't try to release already-dead notes.
    void clear_active() { active_.clear(); }

private:
    std::atomic<Schedule*>   pending_  { nullptr };
    Schedule*                current_  { nullptr };
    size_t                   idx_      { 0 };
    std::vector<ActiveNote>  active_;

    std::vector<ActiveNote>  survivors_;   // scratch for collect_orphaned_notes

    void reindex(double beat);
    void skip_setup_at(double current_beat);
};
