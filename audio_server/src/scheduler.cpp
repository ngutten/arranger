// scheduler.cpp
#include "scheduler.h"
#include "nlohmann/json.hpp"
#include <algorithm>
#include <stdexcept>
#include <map>

using json = nlohmann::json;

// ---------------------------------------------------------------------------
// Schedule::from_json
// ---------------------------------------------------------------------------

std::unique_ptr<Schedule> Schedule::from_json(const std::string& j_str, std::string& err) {
    json j;
    try { j = json::parse(j_str); }
    catch (const std::exception& e) {
        err = std::string("Schedule JSON parse error: ") + e.what();
        return nullptr;
    }

    auto sched = std::make_unique<Schedule>();

    for (auto& je : j.value("events", json::array())) {
        SchedEvent evt;
        evt.beat     = je.value("beat", 0.0);
        evt.channel  = static_cast<uint8_t>(je.value("channel", 0));
        evt.pitch    = static_cast<uint8_t>(je.value("pitch", 0));
        evt.velocity = static_cast<uint8_t>(je.value("velocity", 0));
        evt.value    = je.value("value", 0.0f);
        evt.node_id  = je.value("node_id", "");
        evt.lyric    = je.value("lyric", "");
        evt.port_id  = je.value("port_id", "");

        // Setup events from the Python client have beat = -1 (program/volume
        // changes that must fire before any note-ons). Clamp to 0.0 so they
        // fire at the start of the arrangement rather than being skipped.
        if (evt.beat < 0.0) evt.beat = 0.0;

        std::string type_str = je.value("type", "note_on");
        if      (type_str == "note_on")  evt.type = EventType::NoteOn;
        else if (type_str == "note_off") evt.type = EventType::NoteOff;
        else if (type_str == "program")  evt.type = EventType::Program;
        else if (type_str == "volume")   evt.type = EventType::Volume;
        else if (type_str == "pan")      evt.type = EventType::Pan;
        else if (type_str == "bend")     evt.type = EventType::Bend;
        else if (type_str == "control")    evt.type = EventType::Control;
        else if (type_str == "note_tune")  evt.type = EventType::NoteTune;
        else if (type_str == "note_attr")  evt.type = EventType::NoteAttr;
        else {
            err = "Unknown event type: " + type_str;
            return nullptr;
        }

        sched->events_.push_back(evt);
        if (evt.beat > sched->total_length_) sched->total_length_ = evt.beat;
    }

    // Sort: beat ascending, then priority (off/bend/prog before on)
    auto priority = [](EventType t) -> int {
        switch (t) {
            case EventType::NoteOff:  return 0;
            case EventType::Bend:     return 1;
            case EventType::Program:  return 1;
            case EventType::Volume:   return 1;
            case EventType::Pan:      return 1;
            case EventType::Control:  return 1;
            case EventType::NoteTune: return 1;
            case EventType::NoteAttr: return 1;   // before NoteOn so it latches first
            case EventType::NoteOn:   return 2;
            default:                  return 1;
        }
    };

    std::stable_sort(sched->events_.begin(), sched->events_.end(),
        [&](const SchedEvent& a, const SchedEvent& b) {
            if (a.beat != b.beat) return a.beat < b.beat;
            return priority(a.type) < priority(b.type);
        });

    sched->index_setup_events();
    return sched;
}

static bool is_setup_type(EventType t) {
    return t == EventType::Program || t == EventType::Volume ||
           t == EventType::Pan     || t == EventType::Bend;
}

void Schedule::index_setup_events() {
    setup_idx_.clear();
    setup_next_.clear();
    std::map<std::tuple<std::string, uint8_t, EventType>, size_t> last_pos;
    for (size_t i = 0; i < events_.size(); ++i) {
        const auto& e = events_[i];
        if (!is_setup_type(e.type)) continue;
        auto key = std::make_tuple(e.node_id, e.channel, e.type);
        auto it = last_pos.find(key);
        if (it != last_pos.end()) setup_next_[it->second] = static_cast<int32_t>(setup_idx_.size());
        last_pos[key] = setup_idx_.size();
        setup_idx_.push_back(static_cast<uint32_t>(i));
        setup_next_.push_back(-1);
    }
}

// ---------------------------------------------------------------------------
// Schedule::get_setup_events_before
// ---------------------------------------------------------------------------

std::vector<SchedEvent> Schedule::get_setup_events_before(double beat) const {
    std::vector<SchedEvent> setup;
    
    // Track the most recent setup event for each (node_id, channel, type) tuple
    std::map<std::tuple<std::string, uint8_t, EventType>, SchedEvent> latest;
    
    for (const auto& e : events_) {
        // Include events up to and including the specified beat
        if (e.beat > beat) break;
        
        if (e.type == EventType::Program ||
            e.type == EventType::Volume ||
            e.type == EventType::Pan ||
            e.type == EventType::Bend) {
            auto key = std::make_tuple(e.node_id, e.channel, e.type);
            latest[key] = e;
        }
    }
    
    for (const auto& [key, evt] : latest) {
        setup.push_back(evt);
    }
    
    return setup;
}

// ---------------------------------------------------------------------------
// Dispatcher
// ---------------------------------------------------------------------------

Schedule* Dispatcher::swap_schedule(Schedule* next) {
    // Store in pending_ atomically. Returns the old pending (may be null).
    Schedule* old = pending_.exchange(next, std::memory_order_acq_rel);
    return old;
}

Dispatcher::Dispatcher() {
    // Sized so the audio thread never grows these in practice.
    active_.reserve(1024);
    survivors_.reserve(1024);
}

Dispatcher::~Dispatcher() {
    delete pending_.exchange(nullptr, std::memory_order_acq_rel);
    delete current_;
}

bool Dispatcher::check_pending(Schedule*& retired) {
    retired = nullptr;
    Schedule* pending = pending_.exchange(nullptr, std::memory_order_acq_rel);
    if (!pending) return false;

    retired  = current_;
    current_ = pending;
    idx_     = 0;
    reindex(0.0);  // reindex from current beat (seek will have been sent separately)
    return true;
}

void Dispatcher::dispatch(double start_beat, double end_beat, Graph* graph) {
    if (!current_ || !graph) return;
    const auto& evts = current_->events();

    while (idx_ < evts.size()) {
        const auto& e = evts[idx_];
        // Setup events (beat < 0) were rewritten to beat 0.0 by Schedule::from_json.
        // Any that slipped through with negative beat are forwarded at beat 0.
        double effective_beat = e.beat < 0.0 ? 0.0 : e.beat;
        if (effective_beat >= end_beat) break;
        if (effective_beat >= start_beat) {
            Node* node = graph->find_node(e.node_id);
            if (node) {
                switch (e.type) {
                    case EventType::NoteOn:
                        node->note_on(e.channel, e.pitch, e.velocity);
                        active_.push_back({e.node_id, e.channel, e.pitch});
                        break;
                    case EventType::NoteOff:
                        node->note_off(e.channel, e.pitch);
                        for (auto it = active_.begin(); it != active_.end(); ++it) {
                            if (it->node_id == e.node_id &&
                                it->channel == e.channel &&
                                it->pitch   == e.pitch) {
                                active_.erase(it);
                                break;
                            }
                        }
                        break;
                    case EventType::Program:
                        node->program_change(e.channel, e.velocity /*bank*/, e.pitch /*prog*/);
                        break;
                    case EventType::Volume:
                        node->channel_volume(e.channel, e.pitch);
                        break;
                    case EventType::Pan:
                        node->channel_pan(e.channel, e.pitch);
                        break;
                    case EventType::Bend:
                        node->pitch_bend(e.channel, e.pitch | (e.velocity << 7));
                        break;
                    case EventType::Control:
                        if (!e.port_id.empty())
                            node->set_param(e.port_id, e.value);
                        else
                            node->push_control(e.beat, e.value);
                        break;
                    case EventType::NoteTune:
                        node->note_tune(e.channel, e.pitch, e.value);
                        break;
                    case EventType::NoteAttr:
                        node->note_attr(e.channel, e.pitch, e.port_id, e.value);
                        break;
                }
            }
        }
        idx_++;
    }
}

void Dispatcher::seek(double beat) {
    // Also handle any all_notes_off externally before calling seek.
    // The caller silences all nodes around a seek, so drop the active set too.
    active_.clear();
    reindex(beat);
}

void Dispatcher::collect_orphaned_notes(double beat, std::vector<ActiveNote>& out) {
    if (!current_) { return; }
    const auto& evts = current_->events();

    survivors_.clear();   // capacity kept: no allocation on the audio thread
    for (const auto& an : active_) {
        // Will the new schedule release this note?  Look for a future NoteOff
        // (effective beat >= playhead) matching node/channel/pitch.  Past
        // note_offs were skipped by reindex() and won't fire, so they don't count.
        bool releasable = false;
        for (const auto& e : evts) {
            if (e.type != EventType::NoteOff) continue;
            double effective_beat = e.beat < 0.0 ? 0.0 : e.beat;
            if (effective_beat < beat) continue;
            if (e.node_id == an.node_id &&
                e.channel == an.channel &&
                e.pitch   == an.pitch) {
                releasable = true;
                break;
            }
        }
        if (releasable) survivors_.push_back(an);
        else            out.push_back(an);
    }
    active_.swap(survivors_);
}

double Dispatcher::arrangement_length() const {
    return current_ ? current_->total_length_beats() : 0.0;
}

void Dispatcher::reindex(double beat) {
    if (!current_) { idx_ = 0; return; }
    const auto& evts = current_->events();
    // Skip setup events (beat < 0), then binary-search for beat position
    idx_ = 0;
    for (size_t i = 0; i < evts.size(); ++i) {
        if (evts[i].beat >= beat) { idx_ = i; return; }
    }
    idx_ = evts.size();
}

void Dispatcher::apply_setup_events(const std::vector<SchedEvent>& events, Graph* graph, double current_beat) {
    if (!graph) return;
    
    for (const auto& e : events) {
        Node* node = graph->find_node(e.node_id);
        if (!node) continue;
        
        switch (e.type) {
            case EventType::Program:
                node->program_change(e.channel, e.velocity /*bank*/, e.pitch /*prog*/);
                break;
            case EventType::Volume:
                node->channel_volume(e.channel, e.pitch);
                break;
            case EventType::Pan:
                node->channel_pan(e.channel, e.pitch);
                break;
            case EventType::Bend:
                node->pitch_bend(e.channel, e.pitch | (e.velocity << 7));
                break;
            default:
                break;
        }
    }
    
    skip_setup_at(current_beat);
}

static void apply_setup_event(Node* node, const SchedEvent& e) {
    switch (e.type) {
        case EventType::Program:
            node->program_change(e.channel, e.velocity /*bank*/, e.pitch /*prog*/);
            break;
        case EventType::Volume:
            node->channel_volume(e.channel, e.pitch);
            break;
        case EventType::Pan:
            node->channel_pan(e.channel, e.pitch);
            break;
        case EventType::Bend:
            node->pitch_bend(e.channel, e.pitch | (e.velocity << 7));
            break;
        default:
            break;
    }
}

void Dispatcher::restore_setup(Graph* graph, double current_beat) {
    if (!graph || !current_) return;
    const auto& evts = current_->events();
    const auto& idx  = current_->setup_indices();
    const auto& next = current_->setup_next_same();
    for (size_t k = 0; k < idx.size(); ++k) {
        const SchedEvent& e = evts[idx[k]];
        if (e.beat > current_beat) break;           // setup events are in beat order
        // Superseded by a later event for the same (node, channel, type)
        // that is also at/before the playhead? Then skip this one.
        if (next[k] >= 0 && evts[idx[next[k]]].beat <= current_beat) continue;
        if (Node* node = graph->find_node(e.node_id)) apply_setup_event(node, e);
    }
    skip_setup_at(current_beat);
}

void Dispatcher::skip_setup_at(double current_beat) {
    // After applying setup events, advance the dispatcher index past all setup
    // events at the current beat position so dispatch() doesn't re-fire them.
    // This is critical when starting playback from beat 0 where setup events live.
    if (!current_) return;
    
    const auto& evts = current_->events();
    
    // Skip past all setup-type events at the current beat
    while (idx_ < evts.size()) {
        const auto& e = evts[idx_];
        if (e.beat > current_beat) break;
        if (e.beat == current_beat &&
            (e.type == EventType::Program ||
             e.type == EventType::Volume ||
             e.type == EventType::Pan ||
             e.type == EventType::Bend)) {
            idx_++;
        } else if (e.beat < current_beat) {
            idx_++;
        } else {
            break;
        }
    }
}
