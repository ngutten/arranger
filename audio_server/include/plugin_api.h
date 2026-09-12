#pragma once
// plugin_api.h
// ==========================================================================
// Arranger Audio Server — Plugin API
// ==========================================================================
//
// This is the ONLY header a plugin needs to include. It defines the complete
// contract between a plugin and the audio engine.
//
// To create a plugin:
//   1. #include "plugin_api.h"
//   2. Subclass Plugin, implement descriptor() and process().
//   3. Call REGISTER_PLUGIN(MyPlugin) in your .cpp file.
//
// The engine discovers registered plugins at startup and makes them available
// in the signal graph.
//
// Threading model:
//   - descriptor(), configure(), read_monitor(), get/set_graph_data()
//     are called on the MAIN thread.
//   - activate() and deactivate() are called on the MAIN thread (never while
//     process() is running).
//   - process() and all event methods (note_on, etc.) are called on the
//     AUDIO thread. They must not allocate, lock, or do I/O.
//
// ==========================================================================

#include <string>
#include <vector>
#include <map>
#include <memory>
#include <functional>
#include <cstdint>

// ==========================================================================
// Port and control types
// ==========================================================================

/// What kind of signal flows through a port.
enum class PluginPortType {
    AudioMono,      ///< float[block_size] — single audio channel
    AudioStereo,    ///< Convenience: engine allocates L+R mono buffers.
                    ///< Plugin sees left/right pointers in PluginBuffers.
    Event,          ///< MIDI-style event stream (note on/off, CC, pitch bend, etc.)
    Control,        ///< Single float per block (control rate).
    Pattern,        ///< A complete pattern snapshot delivered each block.
                    ///< Contains beat-relative note events with channel/program info.
                    ///< Populated once at graph activation from a PatternSourceNode;
                    ///< contents are stable (no per-block reallocation on audio thread).
};

/// How the frontend should present a Control port.
enum class ControlHint {
    Continuous,     ///< 0..1 knob or slider (default)
    Toggle,         ///< Bool-like: 0 or 1 — checkbox / switch
    Integer,        ///< Integer in [min, max] — stepped slider or spinbox
    Categorical,    ///< One-of-N — dropdown / combobox
    Radio,          ///< One-of-N — radio buttons (few mutually exclusive choices)
    Meter,          ///< Read-only output — VU meter, level indicator
    GraphEditor,    ///< Complex editor — EQ curve, envelope, breakpoint function
};

/// The role of a port within the signal graph.
enum class PortRole {
    Input,          ///< User-driven: the user connects or adjusts this.
    Output,         ///< Plugin-driven: audio/event/control output to route.
    Sidechain,      ///< Secondary input (e.g. compressor key signal).
    Monitor,        ///< Read-only output for display only (level meter, etc.).
                    ///< Not routable in the signal graph.
};

// ==========================================================================
// Port descriptor
// ==========================================================================

/// Fully describes one port of a plugin.
struct PortDescriptor {
    std::string   id;             ///< Machine-readable, stable across versions.
    std::string   display_name;   ///< Human-readable label.
    std::string   doc;            ///< Tooltip / help text (may be empty).
    PluginPortType type;
    PortRole      role;

    // --- Control-specific metadata (ignored for Audio/Event/Pattern ports) ---

    ControlHint   hint          = ControlHint::Continuous;
    float         default_value = 0.0f;
    float         min_value     = 0.0f;
    float         max_value     = 1.0f;
    float         step          = 0.0f;   ///< 0 = continuous; >0 = stepped

    /// For Categorical / Radio hints: display label for each integer value.
    std::vector<std::string> choices;

    /// For GraphEditor hint: identifies the editor type.
    std::string   graph_type;

    /// Whether this port should show as a connectable port in the graph editor
    /// by default.
    bool          show_port_default = true;
};

// ==========================================================================
// Non-port configuration parameters
// ==========================================================================

enum class ConfigType {
    String,
    FilePath,
    DirPath,
    Integer,
    Float,
    Bool,
    Categorical,
};

struct ConfigParam {
    std::string   id;
    std::string   display_name;
    std::string   doc;
    ConfigType    type;
    std::string   default_value;
    std::string   file_filter;
    bool          save_mode = false;
    bool          advanced  = false;  // hidden by default in the UI
    std::vector<std::string> choices;
};

// ==========================================================================
// Plugin descriptor
// ==========================================================================

/// Named bundle of port values, presented as a dropdown in the UI.
/// When the user picks a preset, each listed port value is written into
/// the node's params — the plugin itself never sees the preset concept.
struct Preset {
    std::string name;
    std::map<std::string, float> port_values;
};

/// Declares a per-note attribute the plugin consumes (see note_attr_latch.h).
/// Advertised so the UI can offer an editing lane and the right control type.
/// Composition is implied by `hint`:
///   Continuous  -> the attr value MULTIPLIES the bound param (neutral 1.0).
///   Categorical -> the attr value OVERRIDES the bound param (one-of choices).
struct NoteAttrDecl {
    std::string id;            ///< Matches Note.attrs key / NoteAttr port_id.
    std::string display_name;
    std::string doc;
    ControlHint hint          = ControlHint::Continuous;
    float       default_value = 1.0f;   ///< Neutral value (1.0 for multipliers).
    float       min_value     = 0.25f;
    float       max_value     = 4.0f;
    std::vector<std::string> choices;   ///< Labels for Categorical attrs.
};

/// The standard "attack" attribute: a multiplier on the synth's configured
/// attack, shared by every ADSR-based synth.  Range is symmetric in log space
/// around the neutral 1.0 (×0.125 .. ×8).
inline NoteAttrDecl standard_attack_attr() {
    return NoteAttrDecl{
        "attack", "Attack",
        "Per-note multiplier on the instrument's attack time (1.0 = unchanged).",
        ControlHint::Continuous, 1.0f, 0.125f, 8.0f, {}
    };
}

/// Standard config param for re-targeting note attributes onto the slots a
/// synth consumes (name-based binding + optional remap).  Format: a comma list
/// of "src:dst" rules, e.g. "swell:attack" feeds a 'swell' lane into 'attack'.
inline ConfigParam standard_attr_remap_param() {
    ConfigParam cp;
    cp.id            = "attr_remap";
    cp.display_name  = "Attr Remap";
    cp.doc           = "Re-target note attributes, e.g. 'swell:attack'. "
                       "Comma-separated src:dst rules.";
    cp.type          = ConfigType::String;
    cp.default_value = "";
    cp.advanced      = true;
    return cp;
}

/// The standard "expression" control input: the ONE universal continuous
/// expression lane (Tier 1).  Every expressive synth maps it to its PRIMARY
/// continuous control — wind->breath, bowed->bow/wheel speed, didge->loudness.
/// Neutral 1.0 when unconnected so note-driven playback is unchanged; a
/// connected control source (or a pattern expression lane) drives it 0..1 over
/// time.  Synths should read the per-sample control buffer when present for
/// smooth gestures.  See design_docs/expression-sidecar.md.
inline PortDescriptor standard_expression_input() {
    PortDescriptor p;
    p.id            = "expression";
    p.display_name  = "Expression";
    p.doc           = "Universal continuous expression (0=none .. 1=full). Drives "
                      "the instrument's primary dynamic control; 1.0 when unconnected.";
    p.type          = PluginPortType::Control;
    p.role          = PortRole::Input;
    p.hint          = ControlHint::Continuous;
    p.default_value = 1.0f;
    p.min_value     = 0.0f;
    p.max_value     = 1.0f;
    return p;
}

struct PluginDescriptor {
    std::string   id;
    std::string   display_name;
    std::string   category;
    std::string   doc;
    std::string   author;
    int           version = 1;

    std::vector<PortDescriptor>  ports;
    std::vector<ConfigParam>     config_params;
    std::vector<Preset>          presets;
    std::vector<NoteAttrDecl>    note_attrs;   ///< Per-note attributes consumed.
};

// ==========================================================================
// Process-time data structures
// ==========================================================================

struct PluginProcessContext {
    int    block_size;
    float  sample_rate;
    float  bpm;
    double beat_position;
    double beats_per_sample;

    bool   is_playing         = false;
    bool   transport_started  = false;
    bool   transport_stopped  = false;
};

struct MidiEvent {
    int      frame;
    uint8_t  status;
    uint8_t  data1;
    uint8_t  data2;
    uint8_t  channel;
};

// ==========================================================================
// Pattern data structures
// ==========================================================================

/// One note event within a pattern, with full instrument identity.
///
/// beat and duration are relative to the pattern's own time base (beat 0 =
/// pattern start).  channel and program carry the original instrument
/// assignment so plugins can route to the correct synth channel downstream.
/// program == -1 means unspecified (use whatever the downstream synth has).
struct PatternNote {
    double  beat;        ///< Onset in pattern-local beats.
    double  duration;    ///< Duration in pattern-local beats.
    uint8_t channel;     ///< MIDI channel (instrument identity).
    uint8_t pitch;       ///< MIDI note number.
    uint8_t velocity;    ///< MIDI velocity 1-127.
    int     program;     ///< MIDI program number, or -1 if unspecified.
    int     bank;        ///< MIDI bank, or -1 if unspecified.
    std::string lyric;   ///< Optional lyric syllable (for singing synthesis).
};

/// A complete pattern snapshot delivered via a Pattern port.
///
/// This is stable, heap-allocated data that lives for the lifetime of the
/// graph.  The plugin receives a const pointer to it each process() call;
/// it must NOT be mutated on the audio thread.
struct PatternData {
    std::vector<PatternNote> notes;
    double length_beats  = 0.0;   ///< Total pattern length (for looping/phase).
    int    subdivision   = 0;     ///< Steps per beat (beat patterns); 0 = melodic.
    bool   is_beat_pattern = false;
};

/// Pattern port buffer — wraps a pointer to the immutable pattern data.
/// The pointer is null until a PatternSourceNode is connected.
struct PatternPortBuffer {
    const PatternData* pattern = nullptr;  ///< null if no pattern connected.
};

// ==========================================================================
// DLL export/import macros for Windows
// ==========================================================================

#ifdef AS_PLATFORM_WINDOWS
    #ifdef AS_PLUGIN_DYNAMIC
        // Plugin DLLs import these symbols from the host executable
        #define AS_API __declspec(dllimport)
    #else
        // Host executable exports these symbols for plugin DLLs
        #define AS_API __declspec(dllexport)
    #endif
#else
    // Linux/macOS: no special annotations needed
    #define AS_API
#endif

// ==========================================================================
// PluginBuffers
// ==========================================================================

struct AudioPortBuffer {
    float* left   = nullptr;
    float* right  = nullptr;
    int    frames  = 0;
};

struct ControlPortBuffer {
    float  value           = 0.0f;     // block-rate summary (always valid)
    float* samples         = nullptr;  // per-sample buffer (block_size floats, valid when non-null)
    int    frames          = 0;        // number of valid samples (== block_size when active)
    bool   samples_written = false;    // set by producer after writing per-sample data
};

struct EventPortBuffer {
    const std::vector<MidiEvent>* events = nullptr;
    std::vector<MidiEvent>*       output_events = nullptr;
};

/// All port buffers for a plugin, keyed by port ID.
struct PluginBuffers {
    struct AudioMap {
        AS_API AudioPortBuffer* get(const std::string& id);
        AS_API const AudioPortBuffer* get(const std::string& id) const;
        std::vector<std::pair<std::string, AudioPortBuffer>> entries;
    } audio;

    struct ControlMap {
        AS_API ControlPortBuffer* get(const std::string& id);
        AS_API const ControlPortBuffer* get(const std::string& id) const;
        std::vector<std::pair<std::string, ControlPortBuffer>> entries;
    } control;

    struct EventMap {
        AS_API EventPortBuffer* get(const std::string& id);
        AS_API const EventPortBuffer* get(const std::string& id) const;
        std::vector<std::pair<std::string, EventPortBuffer>> entries;
    } events;

    /// Pattern port buffers, keyed by PortDescriptor::id.
    struct PatternMap {
        AS_API PatternPortBuffer* get(const std::string& id);
        AS_API const PatternPortBuffer* get(const std::string& id) const;
        std::vector<std::pair<std::string, PatternPortBuffer>> entries;
    } patterns;
};

// ==========================================================================
// Plugin base class
// ==========================================================================

class Plugin {
public:
    virtual ~Plugin() = default;

    virtual PluginDescriptor descriptor() const = 0;

    virtual void activate(float sample_rate, int max_block_size) {}
    virtual void deactivate() {}
    virtual void configure(const std::string& key, const std::string& value) {}

    virtual void process(const PluginProcessContext& ctx, PluginBuffers& buffers) = 0;

    virtual void note_on (int channel, int pitch, int velocity) { (void)channel; (void)pitch; (void)velocity; }
    virtual void note_off(int channel, int pitch) { (void)channel; (void)pitch; }
    virtual void all_notes_off(int channel = -1) { (void)channel; }
    virtual void pitch_bend(int channel, int value) { (void)channel; (void)value; }
    virtual void program_change(int channel, int bank, int program) { (void)channel; (void)bank; (void)program; }
    virtual void control_change(int channel, int cc, int value) { (void)channel; (void)cc; (void)value; }

    /// Track fader (MIDI CC7) and pan (MIDI CC10), broadcast from the track's
    /// track_source to every synth it drives.
    ///
    /// CONTRACT: a plugin that produces audio from notes MUST honor these as a
    /// per-channel output gain / balance, or the track volume and pan controls
    /// will SILENTLY do nothing — the defaults below are no-ops, there is no
    /// error.  Apply per channel, since one plugin instance can be shared by
    /// several tracks on distinct MIDI channels, and apply continuously (the
    /// value can change while a note sustains).  Conventionally CC7 maps to
    /// amplitude via the GM curve gain = (volume/127)^2.
    ///
    /// Plugins built on synth_common.h's VoiceManager get this for free by
    /// forwarding to set_channel_volume()/set_channel_pan() and multiplying
    /// each voice by voice_amp() when summing (see the builtin synths).
    virtual void channel_volume(int channel, int volume) { (void)channel; (void)volume; }
    virtual void channel_pan(int channel, int pan) { (void)channel; (void)pan; }
    virtual void note_tune(int channel, int note, float semitones) { (void)channel; (void)note; (void)semitones; }

    /// Per-note attribute, delivered just before the matching note_on.
    /// `id` names the attribute (e.g. "attack", "excitation").  The plugin
    /// should stash it (keyed by channel,pitch) and latch it onto the voice
    /// triggered by the following note_on.  See note_attr_latch.h.
    virtual void note_attr(int channel, int note, const std::string& id, float value) {
        (void)channel; (void)note; (void)id; (void)value;
    }

    virtual void on_transport_stop() {}

    /// Called during graph setup whenever a pattern_source is connected to
    /// this plugin.  The full PatternData (including per-note lyrics) is
    /// available here, before activate() runs, so the plugin can pre-render
    /// anything it needs.  Default implementation is a no-op.
    virtual void on_pattern_connected(const PatternData& /*pd*/) {}

    /// Called from the main thread (in AudioEngine::set_schedule()) once for
    /// each NoteOn event that carries a non-empty lyric, in beat order.
    /// beat:           absolute arrangement beat of the note.
    /// lyric:          lyric syllable text.
    /// pitch:          MIDI note number (0-127), or -1 if unavailable.
    /// duration_beats: duration in beats (from paired NoteOff), or 0.0 if
    ///                 unavailable or no matching NoteOff was found.
    ///
    /// The plugin should accumulate note data for rendering.
    /// Called AFTER activate() — espeak (or other synth) is ready.
    virtual void push_lyric(double /*beat*/, const std::string& /*lyric*/,
                            int /*pitch*/ = -1,
                            double /*duration_beats*/ = 0.0) {}

    /// Called from the main thread after all push_lyric() calls for a given
    /// schedule have been delivered.  The plugin should finalize and publish
    /// its pre-rendered phoneme sequence so the audio thread can read it.
    virtual void on_schedule_loaded() {}

    /// Called from the main thread before playback starts (or before offline
    /// render).  The audio thread is guaranteed NOT to be running during this
    /// call.  Plugins that need heavy pre-computation (e.g. neural synthesis)
    /// should do it here rather than in process() or on_schedule_loaded().
    ///
    /// The engine calls prerender() after on_schedule_loaded() but before the
    /// transport starts.  It is NOT called on every set_schedule — only when
    /// explicitly requested (e.g. before play, before offline render).
    /// This means graph edits while stopped do NOT trigger prerender.
    ///
    /// Plugins should cache their render output and use prerender() to check
    /// whether the cache is still valid (e.g. by hashing note data).
    virtual void prerender() {}

    /// Called from the main thread before prerender() to provide the current
    /// BPM.  Useful for computing frame durations from beat durations.
    virtual void set_bpm(float /*bpm*/) {}

    /// Called from the audio thread when the transport seeks to a new beat
    /// position.  The plugin should reposition its phoneme cursor so that
    /// the next note_on plays the phoneme for the note at or after beat.
    virtual void on_seek(double /*beat*/) {}

    virtual float read_monitor(const std::string& port_id) { (void)port_id; return 0.0f; }
    virtual std::string get_graph_data(const std::string& port_id) { (void)port_id; return "{}"; }
    virtual void set_graph_data(const std::string& port_id, const std::string& json) { (void)port_id; (void)json; }
};

// ==========================================================================
// Plugin registration
// ==========================================================================

using PluginFactory = std::unique_ptr<Plugin>(*)();

struct PluginRegistration {
    std::string   id;
    PluginFactory factory;
};

class PluginRegistry {
public:
    AS_API static void add(PluginRegistration* reg);
    AS_API static const std::vector<PluginRegistration*>& all();
    AS_API static std::unique_ptr<Plugin> create(const std::string& id);
    AS_API static const PluginDescriptor* find_descriptor(const std::string& id);
};

#define REGISTER_PLUGIN(PluginClass)                                       \
    static ::PluginRegistration _plugin_reg_##PluginClass = [] {           \
        auto tmp = std::make_unique<PluginClass>();                        \
        ::PluginRegistration reg;                                          \
        reg.id = tmp->descriptor().id;                                     \
        reg.factory = []() -> std::unique_ptr<Plugin> {                    \
            return std::make_unique<PluginClass>();                         \
        };                                                                 \
        return reg;                                                        \
    }();                                                                   \
    static bool _plugin_init_##PluginClass =                               \
        (::PluginRegistry::add(&_plugin_reg_##PluginClass), true)

#ifdef AS_PLUGIN_DYNAMIC
#  undef REGISTER_PLUGIN
#  define REGISTER_PLUGIN(PluginClass)  /* suppressed: register_plugin() handles it */
#  define REGISTER_PLUGIN_DYNAMIC(PluginClass)                             \
    extern "C" void register_plugin(::PluginRegistry* /*registry*/) {     \
        static ::PluginRegistration _dyn_reg = [] {                        \
            auto tmp = std::make_unique<PluginClass>();                    \
            ::PluginRegistration reg;                                      \
            reg.id = tmp->descriptor().id;                                 \
            reg.factory = []() -> std::unique_ptr<Plugin> {                \
                return std::make_unique<PluginClass>();                     \
            };                                                             \
            return reg;                                                    \
        }();                                                               \
        ::PluginRegistry::add(&_dyn_reg);                                  \
    }
#else
#  define REGISTER_PLUGIN_DYNAMIC(PluginClass)  /* no-op in static build */
#endif
