// server_handler.cpp
// JSON command dispatcher extracted from main.cpp.  No logic changes.

#include "server_handler.h"
#include "protocol.h"
#include "plugin_api.h"
#include "plugin_loader.h"

#include <iostream>

using json = nlohmann::json;

// ---------------------------------------------------------------------------
// Base64 encoder (for render response)
// ---------------------------------------------------------------------------

static const char B64[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static std::string base64_encode(const uint8_t* data, size_t len) {
    std::string out;
    out.reserve(((len + 2) / 3) * 4);
    for (size_t i = 0; i < len; i += 3) {
        uint32_t v = (uint32_t)data[i] << 16;
        if (i+1 < len) v |= (uint32_t)data[i+1] << 8;
        if (i+2 < len) v |= data[i+2];
        out += B64[(v >> 18) & 63];
        out += B64[(v >> 12) & 63];
        out += (i+1 < len) ? B64[(v >> 6) & 63] : '=';
        out += (i+2 < len) ? B64[v & 63]        : '=';
    }
    return out;
}

// ---------------------------------------------------------------------------
// ServerHandler
// ---------------------------------------------------------------------------

ServerHandler::ServerHandler(const AudioEngineConfig& cfg)
    : engine_(cfg) {}

std::string ServerHandler::handle(const std::string& req_str) {
    json resp;
    try {
        json req = json::parse(req_str);
        std::string cmd = req.value("cmd", "");
        resp = dispatch(cmd, req);
    } catch (const std::exception& e) {
        resp = {{"status", "error"}, {"message", e.what()}};
    }
    return resp.dump();
}

json ServerHandler::dispatch(const std::string& cmd, const json& req) {
    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_PING) {
        return {{"status", "ok"}, {"version", "0.1.0"},
                {"features", {
#ifdef AS_ENABLE_SF2
                    "fluidsynth",
#endif
                    "sine", "mixer", "control_source", "track_source",
                    "note_on", "note_off", "all_notes_off", "set_node_config"
                }}};
    }

    // -------------------------------------------------------------------
    // Note: CMD_SHUTDOWN is intentionally not handled here.
    // main.cpp handles it by setting g_shutdown; the binding path has no
    // process to shut down.  Unknown-command is the right response from
    // the binding, and main.cpp intercepts it before calling handle().

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_SET_GRAPH) {
        // Try to open the audio stream for live playback, but do not block
        // graph setup if it fails.  The graph is needed for offline rendering
        // even on headless systems where PortAudio has no output device.
        if (!engine_.is_open()) {
            std::string open_err = engine_.open();
            if (open_err.empty())
                stream_open_ = true;
            // Stream failure is non-fatal here: set_graph still proceeds so
            // render_offline_wav() works without audio hardware.
        }
        std::string err = engine_.set_graph(req.dump());
        // Still building (loading a model / soundfont) in the background:
        // the caller carries on; later commands are ordered after it.
        if (err == AudioEngine::GRAPH_PENDING) return {{"status", "pending"}};
        if (!err.empty()) return {{"status", "error"}, {"message", err}};
        return {{"status", "ok"}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_SET_SCHEDULE) {
        std::string err = engine_.set_schedule(req.dump());
        if (!err.empty()) return {{"status", "error"}, {"message", err}};
        return {{"status", "ok"}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_PLAY) {
        engine_.play();
        return {{"status", "ok"}};
    }
    if (cmd == protocol::CMD_PRERENDER) {
        engine_.prerender();
        return {{"status", "ok"}};
    }
    if (cmd == protocol::CMD_STOP) {
        engine_.stop();
        return {{"status", "ok"}};
    }
    if (cmd == protocol::CMD_SET_BPM) {
        engine_.set_bpm(req.value("bpm", 120.0f));
        return {{"status", "ok"}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_SEEK) {
        engine_.seek(req.value("beat", 0.0));
        return {{"status", "ok"}};
    }
    if (cmd == protocol::CMD_SET_LOOP) {
        if (req.value("enabled", true)) {
            engine_.set_loop(req.value("start", 0.0), req.value("end", 0.0));
        } else {
            engine_.disable_loop();
        }
        return {{"status", "ok"}};
    }
    if (cmd == protocol::CMD_SET_TEMPO_MAP) {
        TempoMap tmap;
        if (req.contains("map") && req["map"].is_array()) {
            for (auto& pt : req["map"]) {
                tmap.points.push_back({
                    pt.value("beat", 0.0),
                    pt.value("bpm", 120.0f)
                });
            }
        }
        engine_.set_tempo_map(std::move(tmap));
        return {{"status", "ok"}};
    }

    if (cmd == protocol::CMD_GET_POSITION) {
        engine_.poll();   // drain on_transport_stop() for natural arrangement-end
        MeterSnapshot m = engine_.master_meter();
        json channels = json::array();
        for (const auto& c : engine_.channel_meters()) {
            channels.push_back({{"peak_l", c.peak_l}, {"peak_r", c.peak_r},
                                {"rms_l",  c.rms_l},  {"rms_r",  c.rms_r}});
        }
        json resp = {{"status", "ok"},
                {"beat",    engine_.current_beat()},
                {"playing", engine_.is_playing()},
                {"bpm",     engine_.current_bpm()},
                {"meter",   {{"peak_l", m.peak_l}, {"peak_r", m.peak_r},
                             {"rms_l",  m.rms_l},  {"rms_r",  m.rms_r},
                             {"gr",     m.gain_reduction}, {"valid", m.valid},
                             {"channels", channels}}},
                {"graph_pending", engine_.build_busy()}};
        // A background graph build that failed after set_graph said "pending".
        std::string gerr = engine_.take_async_graph_error();
        if (!gerr.empty()) resp["graph_error"] = gerr;
        return resp;
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_SET_PARAM) {
        engine_.set_param(
            req.value("node_id", ""),
            req.value("param_id", ""),
            req.value("value", 0.0f)
        );
        return {{"status", "ok"}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_RENDER) {
        std::string fmt       = req.value("format", "wav");
        double duration_beats = req.value("duration_beats", 0.0);
        if (fmt == "wav") {
            auto wav = engine_.render_offline_wav(1.0f, duration_beats);
            if (wav.empty()) return {{"status", "error"}, {"message", "nothing to render"}};
            std::string b64 = base64_encode(wav.data(), wav.size());
            return {{"status", "ok"}, {"format", "wav"},
                    {"data", b64},
                    {"sample_rate", (int)engine_.sample_rate()},
                    {"channels", 2}};
        }
        if (fmt == "raw_f32") {
            auto pcm = engine_.render_offline(1.0f, duration_beats);
            if (pcm.empty()) return {{"status", "error"}, {"message", "nothing to render"}};
            std::string b64 = base64_encode(
                reinterpret_cast<const uint8_t*>(pcm.data()),
                pcm.size() * sizeof(float));
            return {{"status", "ok"}, {"format", "raw_f32"},
                    {"data", b64},
                    {"sample_rate", (int)engine_.sample_rate()},
                    {"channels", 2},
                    {"frames", (int)(pcm.size() / 2)}};
        }
        return {{"status", "error"}, {"message", "unknown format: " + fmt}};
    }

    // -------------------------------------------------------------------
    // Observability / headless live path
    if (cmd == protocol::CMD_ENGINE_STATS) {
        return {{"status", "ok"},
                {"stats", json::parse(engine_.stats_json(req.value("reset", false)))}};
    }
    if (cmd == protocol::CMD_DRIVER_START) {
        std::string err = engine_.start_driver(req.value("realtime", true),
                                               req.value("capture", false));
        if (!err.empty()) return {{"status", "error"}, {"message", err}};
        return {{"status", "ok"}};
    }
    if (cmd == protocol::CMD_DRIVER_STOP) {
        engine_.stop_driver();
        return {{"status", "ok"}};
    }
    if (cmd == protocol::CMD_TAKE_CAPTURE || cmd == protocol::CMD_PUMP) {
        std::vector<float> pcm;
        if (cmd == protocol::CMD_PUMP) {
            if (engine_.is_open())
                return {{"status", "error"},
                        {"message", "pump needs no live stream/driver running"}};
            pcm = engine_.pump(req.value("blocks", 1));
        } else {
            pcm = engine_.take_capture();
        }
        std::string b64 = base64_encode(
            reinterpret_cast<const uint8_t*>(pcm.data()), pcm.size() * sizeof(float));
        return {{"status", "ok"}, {"format", "raw_f32"}, {"data", b64},
                {"sample_rate", (int)engine_.sample_rate()}, {"channels", 2},
                {"frames", (int)(pcm.size() / 2)}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_NOTE_ON) {
        std::string node_id = req.value("node_id", "");
        int channel  = req.value("channel",  0);
        int pitch    = req.value("pitch",    60);
        int velocity = req.value("velocity", 100);
        if (!engine_.is_open()) {
            std::string err = engine_.open();
            if (!err.empty())
                return {{"status", "error"}, {"message", "stream: " + err}};
        }
        engine_.preview_note_on(node_id, channel, pitch, velocity);
        return {{"status", "ok"}};
    }

    if (cmd == protocol::CMD_NOTE_OFF) {
        std::string node_id = req.value("node_id", "");
        int channel = req.value("channel", 0);
        int pitch   = req.value("pitch",   60);
        engine_.preview_note_off(node_id, channel, pitch);
        return {{"status", "ok"}};
    }

    if (cmd == protocol::CMD_ALL_NOTES_OFF) {
        std::string node_id = req.value("node_id", "");
        engine_.preview_all_notes_off(node_id);
        return {{"status", "ok"}};
    }

    if (cmd == protocol::CMD_CONTROL_CHANGE) {
        std::string node_id = req.value("node_id", "");
        int channel = req.value("channel", 0);
        int cc      = req.value("cc",      1);
        int value   = req.value("value",   0);
        engine_.preview_control_change(node_id, channel, cc, value);
        return {{"status", "ok"}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_SET_NODE_CONFIG) {
        std::string node_id = req.value("node_id", "");
        if (node_id.empty())
            return {{"status", "error"}, {"message", "node_id required"}};
        json config = req.value("config", json::object());
        std::string err = engine_.set_node_config(node_id, config.dump());
        if (!err.empty()) return {{"status", "error"}, {"message", err}};
        return {{"status", "ok"}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_GET_NODE_DATA) {
        std::string node_id = req.value("node_id", "");
        std::string port_id = req.value("port_id", "history");
        if (node_id.empty())
            return {{"status", "error"}, {"message", "node_id required"}};
        std::string data = engine_.get_node_data(node_id, port_id);
        return {{"status", "ok"}, {"data", data}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_LIST_REGISTERED_PLUGINS) {
        json plugins = json::array();
        for (auto* reg : PluginRegistry::all()) {
            auto desc = PluginRegistry::find_descriptor(reg->id);
            if (!desc) continue;

            json jp;
            jp["id"]           = desc->id;
            jp["display_name"] = desc->display_name;
            jp["category"]     = desc->category;
            jp["doc"]          = desc->doc;
            jp["author"]       = desc->author;
            jp["version"]      = desc->version;

            json ports = json::array();
            for (auto& p : desc->ports) {
                json jport;
                jport["id"]           = p.id;
                jport["display_name"] = p.display_name;
                jport["doc"]          = p.doc;

                switch (p.type) {
                    case PluginPortType::AudioMono:   jport["type"] = "audio_mono"; break;
                    case PluginPortType::AudioStereo: jport["type"] = "audio_stereo"; break;
                    case PluginPortType::Event:       jport["type"] = "event"; break;
                    case PluginPortType::Control:     jport["type"] = "control"; break;
                    case PluginPortType::Pattern:     jport["type"] = "pattern"; break;
                }
                switch (p.role) {
                    case PortRole::Input:    jport["role"] = "input"; break;
                    case PortRole::Output:   jport["role"] = "output"; break;
                    case PortRole::Sidechain:jport["role"] = "sidechain"; break;
                    case PortRole::Monitor:  jport["role"] = "monitor"; break;
                }

                if (p.type == PluginPortType::Control) {
                    switch (p.hint) {
                        case ControlHint::Continuous:  jport["hint"] = "continuous"; break;
                        case ControlHint::Toggle:      jport["hint"] = "toggle"; break;
                        case ControlHint::Integer:     jport["hint"] = "integer"; break;
                        case ControlHint::Categorical: jport["hint"] = "categorical"; break;
                        case ControlHint::Radio:       jport["hint"] = "radio"; break;
                        case ControlHint::Meter:       jport["hint"] = "meter"; break;
                        case ControlHint::GraphEditor: jport["hint"] = "graph_editor"; break;
                    }
                    jport["default"] = p.default_value;
                    jport["min"]     = p.min_value;
                    jport["max"]     = p.max_value;
                    jport["step"]    = p.step;
                    jport["show_port_default"] = p.show_port_default;
                    if (!p.choices.empty())
                        jport["choices"] = p.choices;
                    if (!p.graph_type.empty())
                        jport["graph_type"] = p.graph_type;
                }

                ports.push_back(jport);
            }
            jp["ports"] = ports;

            json config_params = json::array();
            for (auto& cp : desc->config_params) {
                json jcp;
                jcp["id"]           = cp.id;
                jcp["display_name"] = cp.display_name;
                jcp["doc"]          = cp.doc;
                switch (cp.type) {
                    case ConfigType::String:      jcp["type"] = "string"; break;
                    case ConfigType::FilePath:    jcp["type"] = "filepath"; break;
                    case ConfigType::DirPath:     jcp["type"] = "dirpath"; break;
                    case ConfigType::Integer:     jcp["type"] = "integer"; break;
                    case ConfigType::Float:       jcp["type"] = "float"; break;
                    case ConfigType::Bool:        jcp["type"] = "bool"; break;
                    case ConfigType::Categorical: jcp["type"] = "categorical"; break;
                }
                jcp["default"] = cp.default_value;
                if (!cp.file_filter.empty())
                    jcp["file_filter"] = cp.file_filter;
                if (cp.save_mode)
                    jcp["save_mode"] = true;
                if (cp.advanced)
                    jcp["advanced"] = true;
                if (!cp.choices.empty())
                    jcp["choices"] = cp.choices;
                config_params.push_back(jcp);
            }
            jp["config_params"] = config_params;

            json note_attrs = json::array();
            for (auto& na : desc->note_attrs) {
                json jna;
                jna["id"]           = na.id;
                jna["display_name"] = na.display_name;
                jna["doc"]          = na.doc;
                switch (na.hint) {
                    case ControlHint::Categorical: jna["hint"] = "categorical"; break;
                    case ControlHint::Toggle:      jna["hint"] = "toggle";      break;
                    case ControlHint::Integer:     jna["hint"] = "integer";     break;
                    default:                       jna["hint"] = "continuous";  break;
                }
                jna["default"] = na.default_value;
                jna["min"]     = na.min_value;
                jna["max"]     = na.max_value;
                if (!na.choices.empty())
                    jna["choices"] = na.choices;
                note_attrs.push_back(jna);
            }
            jp["note_attrs"] = note_attrs;

            json presets = json::array();
            for (auto& ps : desc->presets) {
                json jps;
                jps["name"] = ps.name;
                json vals = json::object();
                for (auto& [k, v] : ps.port_values) {
                    vals[k] = v;
                }
                jps["values"] = vals;
                presets.push_back(jps);
            }
            jp["presets"] = presets;

            plugins.push_back(jp);
        }
        return {{"status", "ok"}, {"plugins", plugins}};
    }

    // -------------------------------------------------------------------
    if (cmd == protocol::CMD_LOAD_PLUGIN) {
        // {"cmd":"load_plugin","path":"/path/to/my_plugin.so"}
        // Loads a plugin shared library and registers its plugin(s).
        // Call before or between audio graph swaps — not while rendering.
        std::string path = req.value("path", "");
        if (path.empty())
            return {{"status", "error"}, {"message", "load_plugin: 'path' required"}};

        auto result = load_plugin_library(path);
        if (!result.ok)
            return {{"status", "error"}, {"message", result.error}};
        return {{"status", "ok"}, {"plugin_id", result.plugin_id}};
    }

    // -------------------------------------------------------------------
    return {{"status", "error"}, {"message", "unknown command: " + cmd}};
}
