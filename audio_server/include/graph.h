#pragma once
// graph.h
// Signal graph: nodes, ports, connections, and the evaluation order.

#include <string>
#include <vector>
#include <unordered_map>
#include <memory>
#include <functional>
#include <atomic>
#include <optional>
#include "plugin_api.h"   // PatternData, PatternNote

constexpr int MAX_BLOCK_SIZE = 4096;

// ---------------------------------------------------------------------------
// Port types
// ---------------------------------------------------------------------------

enum class PortType {
    AudioMono,
    Control,
    Midi,
};

struct PortBuffer {
    PortType type = PortType::AudioMono;
    float*   audio = nullptr;
    float    control = 0.0f;
    float*   control_buf = nullptr;       // raw pool buffer for control ports
    bool     control_per_sample = false;  // set if producer wrote per-sample data
};

// ---------------------------------------------------------------------------
// Node interface
// ---------------------------------------------------------------------------

struct ProcessContext {
    int   block_size;
    float sample_rate;
    float bpm;
    double beat_position;
    double beats_per_sample;

    bool  is_playing        = false;
    bool  transport_started = false;
    bool  transport_stopped = false;
};

// Master/channel meter snapshot, published by the audio thread and polled
// from the main thread (e.g. CMD_GET_POSITION).  Linear units; gain_reduction
// is the limiter's current gain (1.0 = no reduction, <1.0 = limiting).
struct MeterSnapshot {
    float peak_l = 0.0f, peak_r = 0.0f;
    float rms_l  = 0.0f, rms_r  = 0.0f;
    float gain_reduction = 1.0f;
    bool  valid = false;
};

// Process-wide count of Node instances ever constructed / destroyed.
// Observability only (engine_stats / ARRANGER_ENGINE_DEBUG): lets a test see
// whether a graph edit rebuilt a node or reused it. Embedded as a member of
// Node so no subclass constructor has to remember to count itself.
struct NodeLifetime {
    static std::atomic<uint64_t> created;
    static std::atomic<uint64_t> destroyed;
    NodeLifetime() { created.fetch_add(1, std::memory_order_relaxed); }
    NodeLifetime(const NodeLifetime&) : NodeLifetime() {}
    NodeLifetime& operator=(const NodeLifetime&) { return *this; }
    ~NodeLifetime() { destroyed.fetch_add(1, std::memory_order_relaxed); }
};

class Node {
    NodeLifetime lifetime_;
public:
    std::string id;

    struct PortDecl {
        std::string name;
        PortType    type;
        bool        is_output;
        float       default_value = 0.0f;
        float       min_value     = 0.0f;
        float       max_value     = 1.0f;
    };

    virtual ~Node() = default;

    virtual std::vector<PortDecl> declare_ports() const = 0;
    virtual void activate(float sample_rate, int max_block_size) {}
    virtual void deactivate() {}

    virtual void process(
        const ProcessContext& ctx,
        const std::vector<PortBuffer>& inputs,
        std::vector<PortBuffer>&       outputs
    ) = 0;

    virtual void set_param(const std::string& name, float value) {}

    virtual void note_on (int channel, int pitch, int velocity) {}
    virtual void note_off(int channel, int pitch) {}
    virtual void program_change(int channel, int bank, int program) {}
    virtual void pitch_bend(int channel, int value) {}
    virtual void channel_volume(int channel, int volume) {}
    virtual void channel_pan(int channel, int pan) {}   // pan 0..127, 64=center
    virtual void control_change(int channel, int cc, int value) {}  // generic MIDI CC
    virtual void note_tune(int channel, int note, float semitones) {}
    /// Per-note attribute, delivered just before the matching note_on.
    /// `id` names the attribute (e.g. "attack", "excitation"); the consuming
    /// node latches it onto the voice being triggered.  See note_attr_latch.h.
    virtual void note_attr(int channel, int note, const std::string& id, float value) {}
    virtual void all_notes_off(int channel = -1) {}
    virtual void push_control(double beat, float normalized_value) {}

    /// Called from main thread when a NoteOn lyric syllable should be
    /// pre-rendered.  TrackSourceNode fans this out to downstream nodes;
    /// PluginAdapterNode forwards it to the plugin.
    virtual void push_lyric(double beat, const std::string& lyric,
                            int pitch = -1, double duration_beats = 0.0) {}

    /// Called from main thread after all push_lyric() calls for a schedule.
    /// Signals the node to publish its pre-rendered phoneme sequence.
    virtual void on_schedule_loaded() {}

    /// Called from main thread before playback or offline render.
    /// Audio thread is guaranteed not running.  Heavy pre-computation goes here.
    virtual void prerender() {}

    /// Called from main thread before prerender() to provide the current BPM.
    virtual void set_bpm(float /*bpm*/) {}

    /// Called from audio thread on a transport seek.  The node should
    /// reposition any beat-indexed cursor to the note at or after beat.
    virtual void on_seek(double beat) {}

    /// Return the pattern data stored in this node, if it is a pattern source.
    /// Returns nullptr for all other node types.
    virtual const PatternData* get_pattern_data() const { return nullptr; }

    /// Publish the node's latest level meter.  Returns {valid=false} for nodes
    /// that don't meter (the default).  The master mixer overrides this.
    virtual MeterSnapshot read_meter() const { return {}; }

    /// Number of per-input-channel meters this node exposes (0 = none).
    virtual int meter_channel_count() const { return 0; }
    /// Per-input-channel meter snapshot.  ch in [0, meter_channel_count()).
    virtual MeterSnapshot read_channel_meter(int /*ch*/) const { return {}; }
};

// ---------------------------------------------------------------------------
// PatternSourceNode
// ---------------------------------------------------------------------------
// A source node that holds a complete PatternData snapshot.  It has no
// audio/control ports visible to the graph engine; its data is injected into
// downstream PluginAdapterNodes by Graph::activate() after the normal
// buffer-assignment pass.
//
// The pattern data is immutable once the node is created; it lives for the
// lifetime of the graph (which is fine — graphs are rebuilt on any change).

class PatternSourceNode final : public Node {
public:
    explicit PatternSourceNode(const std::string& node_id, PatternData data)
        : data_(std::move(data))
    {
        id = node_id;
    }

    std::vector<PortDecl> declare_ports() const override { return {}; }

    void process(const ProcessContext&,
                 const std::vector<PortBuffer>&,
                 std::vector<PortBuffer>&) override {}

    const PatternData* get_pattern_data() const override { return &data_; }

private:
    PatternData data_;
};

// ---------------------------------------------------------------------------
// Graph
// ---------------------------------------------------------------------------

struct Connection {
    std::string from_node;
    std::string from_port;
    std::string to_node;
    std::string to_port;
};

class BufferPool {
public:
    void allocate(int num_buffers, int block_size);
    float* get(int index);
    int    count() const { return static_cast<int>(buffers_.size()); }
private:
    std::vector<std::vector<float>> buffers_;
};

class Graph {
public:
    Graph()  = default;
    ~Graph();

    // Build a graph from JSON. With `prev` (the currently published graph),
    // nodes whose spec and node-held wiring are unchanged are ADOPTED: the new
    // graph shares the live instance instead of constructing a new one, so
    // voices, tails and loaded models survive a structural edit.
    //
    // Adopted nodes may be running on the audio thread (via prev) while this
    // graph is built, so from_json/activate never call anything on them
    // except const declare_ports(). Their control values are instead listed
    // in adopted_param_updates() for the caller to apply on the audio thread.
    // Only call with `prev` from the thread that owns graph publication.
    static std::unique_ptr<Graph> from_json(
        const std::string& json,
        std::string& error_out,
        const Graph* prev = nullptr
    );

    bool activate(float sample_rate, int max_block_size);
    void deactivate();

    void process(const ProcessContext& ctx);

    const float* output_L() const;
    const float* output_R() const;

    void set_param(const std::string& node_id, const std::string& param, float value);
    void notify_transport_stop();

    Node* find_node(const std::string& id) const;

    const std::vector<std::string>& eval_order() const { return eval_order_; }

    // Per-node construction cost of this graph, for engine_stats.
    // build_ms = make_node + configure() (where model files load);
    // activate_ms = activate() + initial set_param.
    struct NodeTiming {
        std::string id;
        std::string type;
        double build_ms    = 0.0;
        double activate_ms = 0.0;
        bool   adopted     = false;   // reused from the previous graph
    };
    const std::vector<NodeTiming>& node_timings() const { return timings_; }

    // Control-port values for adopted nodes (fresh-build semantics: payload
    // value, else the port default). Apply via the audio-thread command queue.
    struct ParamUpdate { std::string node_id, param; float value; };
    const std::vector<ParamUpdate>& adopted_param_updates() const { return adopted_updates_; }
    int adopted_count() const { return adopted_count_; }

private:
    std::vector<NodeTiming>                       timings_;   // parallel to nodes_
    std::vector<ParamUpdate>                      adopted_updates_;
    int                                           adopted_count_ = 0;

    struct NodeEntry {
        // Shared: an adopted node is owned by both the retiring and the new
        // graph until the old one is freed (main thread only).
        std::shared_ptr<Node>        node;
        std::vector<Node::PortDecl>  ports;
        std::vector<int>             input_buf_indices;
        std::vector<int>             output_buf_indices;
        std::unordered_map<std::string, float> init_params;
        std::string                  type;
        std::string                  spec;     // node JSON minus control-port values
        std::string                  wiring;   // node-held wiring signature
        bool                         adopted = false;
        // Per-block port buffer views, sized at activate() so process()
        // never allocates on the audio thread.
        std::vector<PortBuffer>      in_pb, out_pb;
    };

    std::vector<NodeEntry>                        nodes_;
    std::unordered_map<std::string, int>          node_index_;
    std::vector<Connection>                       connections_;
    std::vector<std::string>                      eval_order_;
    std::vector<int>                              eval_idx_;   // eval_order_ as nodes_ indices

    BufferPool                                    pool_;
    float*                                        output_L_ = nullptr;
    float*                                        output_R_ = nullptr;
    int                                           block_size_ = 0;
    bool                                          activated_ = false;

    bool topo_sort(std::string& error_out);
    void assign_buffers();

    /// After assign_buffers(), wire pattern source outputs into pattern
    /// input ports on downstream PluginAdapterNodes.
    void wire_pattern_ports();
};
