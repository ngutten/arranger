// bowed_string_plugin.cpp
// ==========================================================================
// Bowed String — physical modeling synthesizer (digital waveguide + bow)
// ==========================================================================
//
// Polyphonic, MIDI-driven bowed-string waveguide (violin/viola/cello/fiddle,
// and the substrate for the hurdy-gurdy / nyckelharpa drone-string family).
// Built on the McIntyre-Schumacher-Woodhouse nonlinear-exciter / string-loop
// formulation, with a static ("bow-table") friction curve as used by Perry
// Cook's STK `Bowed`.  This is the same skeleton as wind_instrument_plugin.cpp
// (a continuously-excited resonator loop) with the reed swapped for a bow:
//
//                          bow speed (wheel)
//                                |
//     nut  ==[ neck delay ]==>   v   <==[ bridge delay ]==  bridge
//       \___(reflect: -1)___[ BOW: friction(Δv) ]___(reflect: -loss)___/
//
// The string loop is SPLIT at the bow point into two delay segments whose
// lengths sum to one period; the bow taps the two traveling waves meeting
// there.  Because the split point is a control (`bow_position`), it colours
// the harmonics the way pick-position does on a plucked string.
//
// The friction is the crux (see the bow table below): at small bow-string
// relative velocity the bow "sticks" (coeff -> 1, capture), at large relative
// velocity it "slips" (coeff -> 0).  The stick/slip alternation is Helmholtz
// motion — the sawtooth-like string velocity that defines a bowed tone.
//
// For a hurdy-gurdy the bow is a rosined WHEEL: a constant-velocity bow shared
// across several strings.  That (shared wheel speed + a drone bank + the
// buzzing "chien" bridge) layers on top of this voice in later steps; here the
// bow speed is per-voice and gated by a note, so a single string plays like a
// bowed violin note.
//
// References:
//   McIntyre, Schumacher & Woodhouse, "On the oscillations of musical
//     instruments", JASA 74(5), 1983 — unified nonlinear-exciter / loop.
//   J.O. Smith III, "Physical Audio Signal Processing", CCRMA —
//     "Digital Waveguide Bowed String" (two-delay split, body filter).
//   P. Cook & G. Scavone, The Synthesis ToolKit in C++ (STK), `Bowed`,
//     `BowTable` — static friction curve  f = min(1, (|slope*Δv|+0.75)^-4).
//   S. Serafin, "The Sound of Friction", PhD thesis, Stanford 2004 — survey
//     of bow-string friction models (static / elasto-plastic / thermal).

#include "plugin_api.h"
#include "synth_common.h"

#include <algorithm>
#include <cmath>
#include <cstring>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

// ---------------------------------------------------------------------------
// Sizing
// ---------------------------------------------------------------------------

// Each delay segment: a full period fits in MAX_SEG at f0 down to ~11 Hz @ 96k.
static constexpr int MAX_SEG  = 8192;
static constexpr int SEG_MASK = MAX_SEG - 1;

// ---------------------------------------------------------------------------
// Per-voice waveguide / bow state
// ---------------------------------------------------------------------------

struct BowExt {
    // --- Two string delay segments (velocity waves), split at the bow ---
    float neck[MAX_SEG]   = {};   // nut  <-> bow
    float bridge[MAX_SEG] = {};   // bow  <-> bridge
    int   neck_w   = 0;
    int   bridge_w = 0;

    // First-order allpass fractional-delay state, one per segment.
    float neck_ap_z = 0.0f,   neck_ap_prev = 0.0f;
    float bridge_ap_z = 0.0f, bridge_ap_prev = 0.0f;
    float neck_delay   = 100.0f;  // current segment lengths in samples (slewed)
    float bridge_delay = 20.0f;

    // --- Bridge reflection loss (1-pole lowpass) ---
    float refl_z1 = 0.0f;

    // --- DC blocker + a single body-resonance biquad ---
    float dc_x1 = 0.0f, dc_y1 = 0.0f;
    float body_x1 = 0.0f, body_x2 = 0.0f, body_y1 = 0.0f, body_y2 = 0.0f;

    // --- Output tone low-pass (2-pole): darkens the radiated tone WITHOUT
    // touching the loop, so the string keeps oscillating cleanly (strong
    // Helmholtz/fundamental) while `brightness` shapes the timbre. ---
    float out_lp1 = 0.0f, out_lp2 = 0.0f;

    // Low-shelf cut state: the bridge-velocity output is square-ish (strong,
    // spiky fundamental, weak even harmonics).  A gentle low-shelf cut tames
    // the over-dominant fundamental so the spectrum reads as an even harmonic
    // series (distinct bands) rather than a blasting low end + haze.
    float shelf_lp = 0.0f;

    // --- Bow engagement envelope (analogous to the wind plugin's breath) ---
    float bow = 0.0f;          // current normalized bow engagement (0..1)
    float bow_target = 0.0f;   // attack/release target

    // --- Onset click: a short decaying noise burst injected into the string at
    // note-on, modelling the sharp wheel/bow-reversal transient that a real
    // hurdy-gurdy has at every attack (vs. a soft swell, which reads as breath). ---
    float click = 0.0f;

    // --- Per-voice bow-noise RNG and vibrato phase ---
    uint32_t rng = 13337u;
    float vib_phase = 0.0f;

    // Radiated friction-noise bed (wheel/rosin) — a lightly-coloured noise
    // state.  Real hurdy-gurdy/bowed tone sits on a dense broadband friction
    // bed between the harmonics; without it the clean harmonic spikes read as
    // brash/synthetic.  See the hurdy-gurdy reference measurements.
    float noise_lp = 0.0f;    // 1-pole low-passed white (pink-ish bed)
    float noise_hp = 0.0f;    // 1-pole state for a gentle high-pass (de-rumble)

    // Per-note multiplier on the bow-attack time (from the "attack" attr).
    float attack_mul = 1.0f;

    // Smoothed wheel (|expression|) for the DRIVE and loudness — a ~60 ms
    // low-pass so fast crank wiggles don't tremolo the drone (real drones hold
    // steady loudness); slow expression drifts still pass. The coup reads the
    // RAW expression derivative separately, so buzz accents stay sharp.
    float wheel_smooth = 1.0f;

    // Velocity-derived output gain.  A bowed string self-normalizes (the
    // Helmholtz limit-cycle amplitude is set by bow force/speed + the loop, not
    // by strike energy), so note velocity barely moves the steady level on its
    // own; map it to an explicit output gain (and a small brightness nudge) to
    // restore dynamics.
    float vel_gain = 1.0f;

    // Hysteretic stick/slip state.  A Schmitt-trigger memory band gives the bow
    // "stick-phase memory" (holds a clean single stick→slip cycle instead of
    // multiple-slipping) while keeping the injection bounded like the static
    // model (delta = dv*mu, mu in [0,1]) so it cannot DC-run-away.
    bool  stuck = false;

    float f0 = 440.0f;
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

static inline float xorshift_float(uint32_t& s) {
    s ^= s << 13; s ^= s >> 17; s ^= s << 5;
    return static_cast<float>(static_cast<int32_t>(s)) * (1.0f / 2147483648.0f);
}

// First-order allpass fractional read of `delay` samples from a ring buffer
// whose next write index is `w`.  Reads (and advances the allpass state) the
// most-recent-minus-`delay` sample; delay ~= floor + frac.  Mirrors the
// fractional-delay idiom in wind_instrument_plugin.cpp.
static inline float ap_read(const float* buf, int w, float delay,
                            float& apz, float& approv) {
    int   id = static_cast<int>(delay);
    float fr = delay - static_cast<float>(id);
    float a  = (1.0f - fr) / (1.0f + fr);
    int   rp = (w - id - 1) & SEG_MASK;
    float raw = buf[rp];
    float out = a * raw + approv - a * apz;
    apz = out; approv = raw;
    return out;
}

// Static bow friction curve (STK BowTable): coefficient in (0,1] applied to the
// bow-string relative velocity.  `slope` scales Δv (bow force: smaller slope =
// wider "stick" region = stickier/harder bow).  Sticks (~1) for small |Δv|,
// slips (->0) for large |Δv|.
static inline float bow_table(float dv, float slope) {
    float s = std::fabs(dv * slope) + 0.75f;
    s = std::pow(s, -4.0f);
    return s > 1.0f ? 1.0f : s;
}

// First-order DC blocker.
static inline float dc_block(float x, float& x1, float& y1, float R = 0.995f) {
    float y = x - x1 + R * y1;
    x1 = x; y1 = y;
    return y;
}

// ---------------------------------------------------------------------------
// Plugin
// ---------------------------------------------------------------------------

class BowedStringPlugin final : public Plugin {
public:
    PluginDescriptor descriptor() const override {
        PluginDescriptor d;
        d.id           = "builtin.bowed_string";
        d.display_name = "Bowed String";
        d.category     = "Synth";
        d.doc          = "Physical model (digital waveguide) of a bowed string "
                         "(violin/viola/cello/fiddle). MSW nonlinear-exciter "
                         "string loop with a static (STK-style) bow-friction "
                         "curve; the substrate for the hurdy-gurdy / nyckelharpa "
                         "drone-string family.";
        d.author       = "builtin";
        d.version      = 1;

        d.ports = {
            { "events_in", "Events In", "MIDI event input.",
              PluginPortType::Event, PortRole::Input },
            { "audio_out", "Audio Out", "Stereo audio output.",
              PluginPortType::AudioStereo, PortRole::Output },

            // Tier-1 universal expression -> the WHEEL: 0 = stopped, 1 = full
            // speed; drives bow velocity and dynamics. A brief ACCELERATION (an
            // upward bump) fires the chien buzz — that's how players "coup"
            // (a wheel-speed-up, not a reversal). Neutral 1.0 unconnected
            // (note-driven playback unchanged); connect a control source / pattern
            // lane to crank it.
            { "expression", "Expression (Wheel)",
              "The wheel: 0=stopped .. 1=full speed (drives dynamics). A brief "
              "upward acceleration fires the chien buzz. 1.0 when unconnected.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 1.0f, 0.0f, 1.0f },

            // --- Primary controls (visible on canvas) ---
            { "gain", "Gain", "Output level.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.6f, 0.0f, 2.0f },

            { "bow_speed", "Bow Speed", "Bow/wheel velocity (drives the exciter). "
              "~0.1-0.2 locks Helmholtz; too high overdrives to raucous.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.13f, 0.0f, 0.6f },

            { "bow_force", "Bow Force", "Bow pressure into the string "
              "(0=light & whistly/surface-sound, 1=heavy & sticky/rich). Too "
              "low starves the fundamental (multiple-slip); ~0.8 locks clean "
              "Helmholtz motion.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.82f, 0.0f, 1.0f },

            { "bow_position", "Bow Position", "Where the bow contacts the string "
              "(fraction from the bridge; low=sul ponticello/bright).",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.11f, 0.02f, 0.5f },

            { "bow_attack", "Bow Attack", "Time (s) for the bow to engage on note-on.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.03f, 0.001f, 1.0f },

            { "bow_release", "Bow Release", "Time (s) for the bow to lift on note-off.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.08f, 0.001f, 1.0f },

            { "brightness", "Brightness", "Bridge/string loss filter "
              "(0=dark/mellow, 1=bright/edgy).",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.5f, 0.0f, 1.0f },

            { "noise", "Bow Noise", "Scratch/rosin noise mixed into the bow.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.008f, 0.0f, 0.5f },

            { "friction_noise", "Friction Bed", "Radiated wheel/rosin friction "
              "noise (airy bed). Keep subtle — too much washes out the harmonic "
              "bands.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.12f, 0.0f, 1.0f },

            { "chien", "Chien (Buzz)", "Buzzing-bridge amount. A sharp rise in "
              "Expression (a wheel-speed 'coup') fires a percussive buzz — the "
              "hurdy-gurdy rhythm. 0 = off; needs Expression driven to sound.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.0f, 0.0f, 1.0f },

            // Discrete coup trigger: a rising edge fires ONE percussive buzz of
            // the given strength, directly — no wheel acceleration needed and
            // independent of the chien amount (so a placed coup always sounds,
            // even at full wheel speed). Driven by the pattern 'coup' event lane
            // as a brief pulse per marker. 0 when idle.
            { "coup_trigger", "Coup Trigger", "Rising edge fires one coup "
              "(buzz) of this strength, independent of wheel speed. Pulsed by "
              "the pattern coup lane. 0 when idle.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.0f, 0.0f, 1.0f },

            { "vibrato_rate", "Vibrato Rate", "Bow-speed vibrato frequency (Hz).",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 5.5f, 0.1f, 12.0f },

            { "vibrato_depth", "Vibrato Depth", "Bow-speed vibrato depth.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.03f, 0.0f, 0.5f },

            // --- Hidden / advanced ---
            { "body", "Body", "Body-resonance amount (radiated colour).",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.35f, 0.0f, 1.0f, 0.0f, {}, "", false },
            { "glide", "Glide", "Pitch glide slew (0=instant, 1=slow).",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Continuous, 0.05f, 0.0f, 1.0f, 0.0f, {}, "", false },
            // Friction model: 0=static bow table (STK, brighter/edgier),
            // 1=elasto-plastic hysteretic stick/slip (fuller, less "braapy" —
            // holds a clean single Helmholtz slip per period).
            { "friction_mode", "Friction Model", "0=static table, 1=elasto-plastic.",
              PluginPortType::Control, PortRole::Input,
              ControlHint::Toggle, 1.0f, 0.0f, 1.0f, 1.0f, {}, "", false },
        };

        d.presets = {
            { "Violin",      {{"bow_speed",0.14f},{"bow_force",0.80f},
                              {"bow_position",0.10f},{"brightness",0.55f},
                              {"friction_noise",0.20f}} },
            { "Cello",       {{"bow_speed",0.12f},{"bow_force",0.85f},
                              {"bow_position",0.09f},{"brightness",0.40f},
                              {"friction_noise",0.25f}} },
            { "Fiddle",      {{"bow_speed",0.15f},{"bow_force",0.78f},
                              {"bow_position",0.12f},{"brightness",0.60f},
                              {"friction_noise",0.25f},{"vibrato_depth",0.02f}} },
            // Hurdy-Gurdy: tuned by ear against real recordings (ngutten, 2026-09).
            // chien is a LOW sustained-buzz bed now that coups are placed
            // explicitly (pattern coup lane -> coup_trigger).  The old 0.45 bed
            // read as constant popping; ~0.065 is a natural rasp floor.
            // bow_position 0.145 sits the formant hump for a reedy low drone
            // (pitch-dependent — the hump tracks harmonic number, not Hz).
            { "Hurdy-Gurdy", {{"gain",0.6f},{"bow_speed",0.051f},{"bow_force",0.88f},
                              {"bow_position",0.145f},{"bow_attack",0.04f},
                              {"bow_release",0.144f},{"brightness",0.608f},
                              {"noise",0.0045f},{"friction_noise",0.096f},
                              {"vibrato_depth",0.06f},{"body",0.312f},{"glide",0.088f},
                              {"chien",0.065f}} },
        };

        d.note_attrs = {
            standard_attack_attr(),
        };
        d.config_params = { standard_attr_remap_param() };
        return d;
    }

    void activate(float sample_rate, int max_block_size) override {
        vm_.init(sample_rate, max_block_size);
    }

    void deactivate() override {
        for (auto& v : vm_.voices) v = {};
    }

    // -----------------------------------------------------------------------
    // Note / control handling
    // -----------------------------------------------------------------------

    void note_on(int channel, int pitch, int velocity) override {
        if (velocity == 0) { note_off(channel, pitch); return; }

        // The synth ADSR is only a gentle anti-click gate; the per-voice bow
        // envelope does the real onset/dynamics (like the wind plugin's breath).
        auto* v = vm_.trigger(channel, pitch, velocity,
                              /*attack*/ 0.001f, /*decay*/ 0.01f,
                              /*sustain*/ 1.0f,  /*release*/ 0.05f);
        if (!v) return;

        BowExt& e = v->ext;

        std::memset(e.neck, 0, sizeof(e.neck));
        std::memset(e.bridge, 0, sizeof(e.bridge));
        e.neck_w = e.bridge_w = 0;
        e.neck_ap_z = e.neck_ap_prev = 0.0f;
        e.bridge_ap_z = e.bridge_ap_prev = 0.0f;
        e.refl_z1 = 0.0f;
        e.stuck = false;
        e.dc_x1 = e.dc_y1 = 0.0f;
        e.body_x1 = e.body_x2 = e.body_y1 = e.body_y2 = 0.0f;
        e.vib_phase = 0.0f;

        e.f0 = pitch_to_freq(static_cast<float>(pitch));
        float total = std::clamp(vm_.sample_rate / e.f0 - 2.0f,
                                 8.0f, static_cast<float>(MAX_SEG - 4));
        e.neck_delay   = total * (1.0f - 0.13f);
        e.bridge_delay = total * 0.13f;

        // Velocity → bow engagement (harder notes bow harder).
        e.bow = 0.0f;
        e.bow_target = std::clamp(0.5f + 0.5f * v->velocity, 0.0f, 1.0f);

        // Onset click amplitude (velocity-scaled): the reversal transient.
        e.click = 1.8f * (0.5f + 0.5f * v->velocity);

        // Velocity -> output dynamics (self-normalizing string needs this).
        e.vel_gain = 0.22f + 0.78f * v->velocity;
        e.wheel_smooth = 1.0f;   // start at full (neutral) wheel

        e.rng = 13337u ^ (static_cast<uint32_t>(pitch) * 2654435761u)
                       ^ (static_cast<uint32_t>(velocity) * 40503u);

        if (const float* a = v->attrs.get("attack"))
            e.attack_mul = std::max(0.05f, *a);
        else
            e.attack_mul = 1.0f;
    }

    void note_off(int channel, int pitch) override {
        // Lift the bow; the voice frees itself once the string rings down.
        for (auto& v : vm_.voices) {
            if (v.active && v.channel == channel && v.pitch == pitch)
                v.ext.bow_target = 0.0f;
        }
        vm_.release_note(channel, pitch);
    }

    void note_attr(int channel, int note, const std::string& id, float value) override {
        vm_.set_pending_attr(channel, note, id.c_str(), value);
    }

    void configure(const std::string& key, const std::string& value) override {
        if (key == "attr_remap") vm_.configure_attr_remap(value);
    }

    void all_notes_off(int channel) override { vm_.all_notes_off(channel); }
    void note_tune(int channel, int note, float semitones) override { vm_.tune(channel, note, semitones); }
    void channel_volume(int channel, int volume) override { vm_.set_channel_volume(channel, volume); }
    void channel_pan(int channel, int pan) override { vm_.set_channel_pan(channel, pan); }

    // -----------------------------------------------------------------------
    // Audio processing
    // -----------------------------------------------------------------------

    void process(const PluginProcessContext& ctx, PluginBuffers& buffers) override {
        auto* out = buffers.audio.get("audio_out");
        if (!out) return;

        float* L = out->left;
        float* R = out->right ? out->right : out->left;
        const int   N  = ctx.block_size;
        const float sr = vm_.sample_rate;

        std::memset(L, 0, N * sizeof(float));
        if (out->right) std::memset(R, 0, N * sizeof(float));

        auto ctrl = [&](const char* id, float fb) -> float {
            auto* p = buffers.control.get(id);
            return p ? p->value : fb;
        };

        const float gain       = ctrl("gain", 0.6f);
        const float bow_speed  = ctrl("bow_speed", 0.25f);
        const float bow_force  = std::clamp(ctrl("bow_force", 0.5f), 0.0f, 1.0f);
        const float bow_pos    = std::clamp(ctrl("bow_position", 0.13f), 0.02f, 0.5f);
        const float bw_attack  = std::max(0.001f, ctrl("bow_attack", 0.03f));
        const float bw_release = std::max(0.001f, ctrl("bow_release", 0.08f));
        const float brightness = std::clamp(ctrl("brightness", 0.5f), 0.0f, 1.0f);
        const float noise_amt  = ctrl("noise", 0.02f);
        const float fric_noise = std::clamp(ctrl("friction_noise", 0.25f), 0.0f, 1.0f);
        const float chien      = std::clamp(ctrl("chien", 0.0f), 0.0f, 1.0f);
        const float vib_rate   = ctrl("vibrato_rate", 5.5f);
        const float vib_depth  = ctrl("vibrato_depth", 0.03f);
        const float body_amt   = std::clamp(ctrl("body", 0.35f), 0.0f, 1.0f);
        const float glide      = std::clamp(ctrl("glide", 0.05f), 0.0f, 1.0f);
        const bool  lugre      = ctrl("friction_mode", 1.0f) > 0.5f;

        // Tier-1 expression = the wheel. Read per-sample when a control source
        // is connected (smooth crank gestures); neutral 1.0 when unconnected.
        auto* expr_buf = buffers.control.get("expression");

        vm_.begin_block(N);

        // Bow-table slope from force: heavier force -> smaller slope -> wider
        // "stick" region (STK maps BowPressure to slope = 5 - 4*value).
        const float slope = 5.0f - 4.0f * bow_force;

        const float loop_gain = 0.992f;   // < 1.0 for stability; the bow re-injects

        // f0-RELATIVE filter shaping keeps harmonic RICHNESS consistent across
        // pitch.  Fixed-Hz cutoffs pass dozens of harmonics for low notes but
        // choke high notes down to a near-sine; scaling the cutoff with f0 keeps
        // roughly the same harmonic COUNT per note.  (loop_fc / out_fc are then
        // computed per-sample from the current f0 in the voice loop below.)
        const float loop_harmonics = 34.0f;                     // loop sustains ~this many
        const float out_harmonics  = 3.0f + brightness * 22.0f; // output keeps ~this many

        // Low-shelf cut (~200 Hz) to tame the over-dominant fundamental.
        const float shelf_c = 1.0f - std::exp(
            -2.0f * static_cast<float>(M_PI) * 200.0f / sr);

        const float rel_c   = 1.0f - std::exp(-1.0f / (bw_release * sr));
        const float vib_inc = 2.0f * static_cast<float>(M_PI) * vib_rate / sr;

        // Onset-click decay (~6 ms): a short broadband burst per note-on.
        const float click_decay = std::exp(-1.0f / (0.006f * sr));

        // Wheel smoothing (~60 ms) for drive/loudness — de-tremolos fast cranks.
        const float wheel_slew = 1.0f - std::exp(-1.0f / (0.06f * sr));

        // Body resonance biquad (fixed ~500 Hz, moderate Q) — a light nod to
        // the instrument body; mixed in by `body_amt`.
        const float bw0  = 2.0f * static_cast<float>(M_PI)
                         * std::min(500.0f, 0.45f * sr) / sr;
        const float brad = 0.92f;
        const float bc1  = 2.0f * brad * std::cos(bw0);
        const float bc2  = brad * brad;

        for (int vi = 0; vi < SYNTH_MAX_VOICES; ++vi) {
            auto& v = vm_.voices[vi];
            if (!v.active) continue;
            BowExt& e = v.ext;

            float gl, gr; vm_.voice_amp(v, gl, gr);

            // Per-voice bow-attack coefficient (scaled by the "attack" attr).
            const float atk_c = 1.0f - std::exp(
                -1.0f / (std::max(0.001f, bw_attack * e.attack_mul) * sr));

            for (int i = 0; i < N; ++i) {
                float amp = v.env.next();
                if (v.env.is_off()) { v.active = false; break; }

                // --- Bow engagement envelope ---
                e.bow += (e.bow_target - e.bow) *
                         ((e.bow_target > e.bow) ? atk_c : rel_c);

                // Free the voice once released and the string has rung down.
                if (e.bow_target <= 0.0f && e.bow < 1e-4f &&
                    std::fabs(e.refl_z1) < 1e-4f) {
                    v.active = false; break;
                }

                // Vibrato + rosin noise modulate the bow velocity.
                e.vib_phase += vib_inc;
                if (e.vib_phase > 2.0f * static_cast<float>(M_PI))
                    e.vib_phase -= 2.0f * static_cast<float>(M_PI);
                float vib   = vib_depth * std::sin(e.vib_phase);
                float scr   = noise_amt * xorshift_float(e.rng);

                // Wheel: expression (0..1) drives bow velocity and dynamics.
                // Per-sample when connected, else the neutral 1.0. Smoothed so
                // fast cranks don't tremolo the drone; the coup reads the raw
                // derivative separately for sharp accents.
                float expr = expr_buf
                    ? ((expr_buf->samples && expr_buf->samples_written)
                        ? expr_buf->samples[i] : expr_buf->value)
                    : 1.0f;
                expr = std::clamp(expr, 0.0f, 1.0f);
                e.wheel_smooth += wheel_slew * (expr - e.wheel_smooth);
                float wheel = e.wheel_smooth;   // smoothed: drive/loudness don't tremolo

                float bowv  = (e.bow * bow_speed * (1.0f + vib) + scr * e.bow) * wheel;

                // --- String tuning: split the period at the bow point ---
                float p  = VoiceManager<BowExt>::interpolated_pitch(v, i, N);
                float f0 = pitch_to_freq(p);
                e.f0 = f0;
                float total = std::clamp(sr / f0 - 2.0f,
                                         8.0f, static_cast<float>(MAX_SEG - 4));
                float nd = total * (1.0f - bow_pos);
                float bd = total * bow_pos;
                float slew = 0.5f * (1.0f - glide) + 0.0008f;
                e.neck_delay   += (nd - e.neck_delay) * slew;
                e.bridge_delay += (bd - e.bridge_delay) * slew;

                // --- Read the two traveling waves meeting at the bow ---
                float from_neck   = ap_read(e.neck, e.neck_w, e.neck_delay,
                                            e.neck_ap_z, e.neck_ap_prev);
                float from_bridge = ap_read(e.bridge, e.bridge_w, e.bridge_delay,
                                            e.bridge_ap_z, e.bridge_ap_prev);

                // Reflections: nut is rigid (invert); bridge inverts + loses HF.
                // The bridge loss cutoff scales with f0 (constant harmonic count)
                // so high notes aren't choked to a near-sine.
                float loop_fc = std::min(e.f0 * loop_harmonics, 0.45f * sr);
                float loop_c  = 1.0f - std::exp(
                    -2.0f * static_cast<float>(M_PI) * loop_fc / sr);
                e.refl_z1 += loop_c * (from_bridge - e.refl_z1);
                float bridge_refl = -loop_gain * e.refl_z1;
                float nut_refl    = -from_neck;

                // --- Bow: nonlinear friction on the relative velocity ---
                float string_vel = bridge_refl + nut_refl;
                float dv    = bowv - string_vel;
                float dvel;
                if (lugre) {
                    // Hysteretic stick/slip: while stuck the bow captures the
                    // string (high, near-constant coupling => a sustained stick
                    // ramp that injects strong low harmonics); it breaks into
                    // slip only once |dv| exceeds v_break, and re-catches only
                    // below the lower v_catch.  That Schmitt memory band prevents
                    // the multiple-slipping that flattens the static model's
                    // injection into high-harmonic spikes.  delta stays bounded
                    // (dv*mu, mu in [0,1]) so the loop cannot DC-run-away.
                    // Breakaway scales with bow speed (breakaway is relative to
                    // how fast the bow drives) so stick/slip locks robustly at
                    // any bow_speed instead of only low speeds.
                    const float v_break  = std::max(0.008f, 0.80f * bow_speed);
                    const float v_catch  = 0.40f * v_break;   // re-catch (hysteresis band)
                    const float mu_stick = 0.90f;             // stick coupling
                    float av = std::fabs(dv);
                    if (e.stuck) { if (av > v_break) e.stuck = false; }
                    else         { if (av < v_catch) e.stuck = true;  }
                    float mu = e.stuck ? mu_stick : bow_table(dv, slope);
                    dvel = dv * mu;
                } else {
                    float fr_c = bow_table(dv, slope);
                    dvel = dv * fr_c;
                }

                // Onset click: inject a short decaying noise burst into the
                // string (excites all modes → a sharp attack transient).
                // Deliberately NOT gated by expression, so note onsets stay
                // audible at low crank — this lets the sustained drone drift
                // under the melody with the wheel while the melody's attacks
                // still speak. (A more literal wheel would gate this too.)
                e.click *= click_decay;
                float ck = e.click * xorshift_float(e.rng);

                // Scatter back into the two segments.
                float to_neck   = std::clamp(bridge_refl + dvel + ck, -8.0f, 8.0f);
                float to_bridge = std::clamp(nut_refl + dvel + ck,    -8.0f, 8.0f);
                e.neck[e.neck_w] = to_neck;
                e.neck_w = (e.neck_w + 1) & SEG_MASK;
                e.bridge[e.bridge_w] = to_bridge;
                e.bridge_w = (e.bridge_w + 1) & SEG_MASK;

                // --- Output stage: radiated velocity at the bridge, DC-blocked,
                // with a light body resonance mixed in. ---
                float dry  = dc_block(from_bridge, e.dc_x1, e.dc_y1);
                float bres = dry + bc1 * e.body_y1 - bc2 * e.body_y2;
                e.body_y2 = e.body_y1; e.body_y1 = bres;
                float tone = dry + body_amt * 0.5f * bres;

                // Darken the radiated tone (brightness) with a 2-pole low-pass —
                // the loop stays bright so oscillation is clean; this shapes the
                // timbre.  Cutoff scales with f0 (constant harmonic count) so
                // brightness means the same thing on low and high notes.
                float out_fc = std::min(e.f0 * out_harmonics, 0.45f * sr);
                float out_c  = 1.0f - std::exp(
                    -2.0f * static_cast<float>(M_PI) * out_fc / sr);
                e.out_lp1 += out_c * (tone - e.out_lp1);
                e.out_lp2 += out_c * (e.out_lp1 - e.out_lp2);
                tone = e.out_lp2;

                // Gentle low-shelf cut: subtract part of the low band to even out
                // the fundamental spike (square-ish output over-weights H1).
                e.shelf_lp += shelf_c * (tone - e.shelf_lp);
                tone -= 0.45f * e.shelf_lp;

                // Radiated friction-noise bed: white -> gentle low-pass (pinkish,
                // tames hiss) -> gentle high-pass (de-rumble), gated by the bow
                // engagement so it fades in/out with the bow and tracks intensity.
                // Added AFTER the tone low-pass so the bed keeps its airiness.
                float wn = xorshift_float(e.rng);
                e.noise_lp += 0.06f * (wn - e.noise_lp);   // warm air, not hiss
                e.noise_hp += 0.002f * (e.noise_lp - e.noise_hp);
                // The heavy 1-pole LP loses level; compensate so the bed is a
                // substantial, warm airy texture rather than faint (or hissy).
                float bed = (e.noise_lp - e.noise_hp) * 4.2f * fric_noise * e.bow;

                float sig  = tone + bed;

                float sample = sig * amp * gain * e.vel_gain * (0.2f + 0.8f * wheel);
                L[i] += sample * gl;
                if (out->right) R[i] += sample * gr;
            }
        }

        // --- Coup / chien: the buzzing bridge. Two ways to fire it:
        //  (1) a sharp rise in the wheel signal (a drawn wheel surge), and
        //  (2) an explicit coup TRIGGER (a placed coup marker) — a rising edge
        //      on coup_trigger seeds the buzz envelope directly, scaled by its
        //      strength, independent of wheel speed and of the chien amount.
        // (2) is the ergonomic path: one marker = one reliable coup at any wheel
        // level. The buzz character (below) is identical for both. ---
        {
            const float coup_trig = ctrl("coup_trigger", 0.0f);
            if (coup_trig > 0.001f && coup_trigger_prev_ <= 0.001f) {
                // Rising edge: seed a sharp buzz onset that then decays (rel).
                coup_env_ = std::max(coup_env_,
                                     std::clamp(coup_trig, 0.0f, 1.0f) * 1.2f);
            }
            coup_trigger_prev_ = coup_trig;
        }

        if (chien > 0.0f || coup_env_ > 1e-4f) {
            bool any_active = false;
            for (int vi = 0; vi < SYNTH_MAX_VOICES; ++vi)
                if (vm_.voices[vi].active) { any_active = true; break; }

            // Accent triggers on a POSITIVE wheel acceleration (a "coup" is a
            // brief speed-up, not a reversal). Lower threshold when chien higher.
            const float accel_thresh = 6.0f * (1.0f - 0.6f * chien);   // d(expr)/dt
            const float atk = 1.0f - std::exp(-1.0f / (0.004f * sr));  // ~4 ms
            const float rel = 1.0f - std::exp(-1.0f / (0.15f * sr));   // ~150 ms
            const float flut_inc = 2.0f * static_cast<float>(M_PI) * 140.0f / sr;

            for (int i = 0; i < N; ++i) {
                float expr = expr_buf
                    ? ((expr_buf->samples && expr_buf->samples_written)
                        ? expr_buf->samples[i] : expr_buf->value)
                    : 1.0f;
                expr = std::clamp(expr, 0.0f, 1.0f);
                float wheel = expr;
                float d = (expr - coup_prev_expr_) * sr;   // wheel acceleration
                coup_prev_expr_ = expr;

                // A real chien buzzes CONTINUOUSLY while the wheel turns fast,
                // with the coups (brief POSITIVE accelerations) as accents on top
                // — so it isn't silent between cranks.
                float sustained = 0.4f * std::clamp((wheel - 0.3f) / 0.7f, 0.0f, 1.0f);
                float accent = d > accel_thresh
                    ? std::min(1.2f, (d - accel_thresh) * 0.08f) : 0.0f;
                float target = (sustained + accent) * chien;

                coup_env_ += (target - coup_env_) * (target > coup_env_ ? atk : rel);
                if (!any_active || coup_env_ < 1e-4f) continue;

                // The buzz is the string's TONE getting brightened/distorted by
                // the rattling bridge (matches hg3: a bright rasp that adds
                // broadband HF to the existing tone), gated by a fast flutter for
                // the rattle rhythm — organic and pitched, not a chiptune square
                // or white static.
                coup_flutter_ += flut_inc;
                if (coup_flutter_ > 2.0f * static_cast<float>(M_PI))
                    coup_flutter_ -= 2.0f * static_cast<float>(M_PI);
                float fl   = std::sin(coup_flutter_) > 0.0f ? 1.0f : 0.25f; // rattle gate
                float t    = 0.5f * (L[i] + (out->right ? R[i] : L[i]));    // tone
                // Brighten: strong saturation adds high harmonics; a 1-pole
                // high-pass on it tilts the rasp brighter (real chien sparkles up
                // top). coup_hp_ is the low-passed part we subtract out.
                float bright = std::tanh(6.0f * t) - 0.85f * t;
                coup_hp_ += 0.25f * (bright - coup_hp_);
                float bright_hf = bright + 1.3f * (bright - coup_hp_);  // HF-tilted
                float grit = 0.75f + 0.25f * xorshift_float(coup_rng_);
                float buzz = fl * grit * bright_hf * coup_env_ * 1.6f;
                L[i] += buzz;
                if (out->right) R[i] += buzz;
            }
        }

        // Safety soft-clip.
        for (int i = 0; i < N; ++i) {
            L[i] = std::tanh(L[i]);
            if (out->right) R[i] = std::tanh(R[i]);
        }
    }

private:
    VoiceManager<BowExt> vm_;

    // --- Coup / chien (the buzzing bridge) state, instrument-level ---
    // The trompette's loose bridge ("the dog") buzzes when the wheel is
    // accelerated sharply (the coup de poignet). We key it off the DERIVATIVE
    // of the expression (wheel) signal: a fast rise fires a short buzz burst.
    // One bridge → one buzz mixed into the output (not per-voice).
    float    coup_prev_expr_    = 1.0f;
    float    coup_trigger_prev_ = 0.0f;  // rising-edge detect for placed coups
    float    coup_env_       = 0.0f;   // buzz energy, decays after each coup
    float    coup_flutter_   = 0.0f;   // rattle oscillator phase
    float    coup_hp_        = 0.0f;   // 1-pole state for the buzz HF tilt
    uint32_t coup_rng_       = 0x9E3779B9u;
};

REGISTER_PLUGIN(BowedStringPlugin);
REGISTER_PLUGIN_DYNAMIC(BowedStringPlugin);
