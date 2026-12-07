"""In-process audio engine via pybind11 bindings.

Drop-in replacement for ServerEngine. Identical external API so app.py
needs no changes beyond backend selection.

The _send() method accepts the same command dicts that ServerEngine sends
over IPC and routes them through ServerHandler::handle() in-process.
JSON serialisation still occurs (memory-to-memory), which is negligible
for the payload sizes involved and keeps a single dispatch table in C++.

The position poll thread is gone: current_beat and is_playing are direct
reads via handle("get_position"), called from the existing QTimer path in
app.py rather than a background thread.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Optional

from pathlib import Path

from ..arranger_engine import AudioServer, AudioEngineConfig, load_plugin_library
from .settings import Settings

# ---------------------------------------------------------------------------
# Graph builder
# ---------------------------------------------------------------------------

def _build_graph(state, sf2_path: Optional[str]) -> dict:
    """Build the default track_source graph for the current session state.

    All melodic tracks and beat tracks each get a track_source node.
    All sources fan into one shared synth (fluidsynth if sf2_path, else sine),
    which feeds the mixer.
    """
    nodes = []
    connections = []

    all_track_ids = (
        [t.id for t in state.tracks] +
        [bt.id for bt in state.beat_tracks]
    )

    for tid in all_track_ids:
        nodes.append({"id": f"track_{tid}", "type": "track_source"})
        connections.append({
            "from_node": f"track_{tid}", "from_port": "events_out",
            "to_node":   "synth",        "to_port":   "events_in",
        })

    # Per-instrument source nodes for split-routed beat instruments
    for inst in state.beat_kit:
        if inst.split_routing:
            nid = f"beat_inst_{inst.id}"
            nodes.append({"id": nid, "type": "track_source"})
            connections.append({
                "from_node": nid, "from_port": "events_out",
                "to_node":   "synth", "to_port": "events_in",
            })

    synth_node = {"id": "synth", "type": "fluidsynth" if sf2_path else "sine"}
    if sf2_path:
        synth_node["sf2_path"] = sf2_path
    nodes.append(synth_node)
    nodes.append({"id": "mixer", "type": "mixer", "channel_count": 1})

    connections += [
        {"from_node": "synth", "from_port": "audio_out_L",
         "to_node":   "mixer", "to_port":   "audio_in_L_0"},
        {"from_node": "synth", "from_port": "audio_out_R",
         "to_node":   "mixer", "to_port":   "audio_in_R_0"},
    ]

    return {"cmd": "set_graph", "bpm": state.bpm, "nodes": nodes, "connections": connections}


# ---------------------------------------------------------------------------
# Schedule builder: moved to core/schedule.py (one builder for playback,
# export, stems, previews and the fallback engine). Names kept for callers.
# ---------------------------------------------------------------------------
from .schedule import (server_events as _build_server_schedule,  # noqa: E402,F401
                       _instrument_nodes_for_track)               # noqa: F401


def _build_tempo_map(state) -> list:
    """Build a tempo map from the tempo automation track.

    Returns a list of {"beat": float, "bpm": float} dicts for the C++ engine.
    Empty list if no tempo track exists.
    """
    tempo_track = state.find_tempo_track()
    if not tempo_track:
        return []

    from ..core.curve_utils import interpolate_curve

    # Collect all placements on the tempo track, sorted by time
    placements = sorted(
        [ap for ap in state.automation_placements if ap.track_id == tempo_track.id],
        key=lambda ap: ap.time
    )
    if not placements:
        return []

    tempo_points = []
    # Emit initial BPM at beat 0 (before first placement)
    tempo_points.append({"beat": 0.0, "bpm": float(state.bpm)})

    for ap in placements:
        pattern = state.find_automation_pattern(ap.pattern_id)
        if not pattern or not pattern.points:
            continue

        curve_points = [(p.time, p.value, p.curve) for p in pattern.points]
        repeats = ap.repeats or 1

        for rep in range(repeats):
            offset = ap.time + rep * pattern.length
            # Sample at 16 points per beat
            num_samples = max(16, int(pattern.length * 16))
            for i in range(num_samples + 1):
                t = (i / num_samples) * pattern.length if num_samples > 0 else 0.0
                norm_value = interpolate_curve(curve_points, t, pattern.length, 0.0)
                norm_value = max(0.0, min(1.0, norm_value))
                bpm_value = pattern.min_value + norm_value * (pattern.max_value - pattern.min_value)
                # Clamp BPM to reasonable range
                bpm_value = max(20.0, min(300.0, bpm_value))
                tempo_points.append({"beat": offset + t, "bpm": round(bpm_value, 2)})

    return tempo_points


# ---------------------------------------------------------------------------
# Dynamic plugin loader
# ---------------------------------------------------------------------------
# Loads arranger_plugin_*.so from the plugins/ directory adjacent to the
# project root (i.e. sibling of standalone/ and audio_server/).
# Called once at module import so all plugins are registered before any
# AudioServer is constructed.

def _promote_engine_symbols() -> None:
    # Re-open arranger_engine.so with RTLD_GLOBAL so its symbols (PluginRegistry,
    # PluginBuffers map methods, etc.) are visible to subsequently dlopen'd plugins.
    # Python imports extension modules with RTLD_LOCAL by default, which hides them.
    # RTLD_NOLOAD|RTLD_GLOBAL promotes an already-loaded library without reloading it.
    import ctypes
    RTLD_GLOBAL = getattr(ctypes, 'RTLD_GLOBAL', None)
    if RTLD_GLOBAL is None:
        return  # Windows — not needed, symbol visibility works differently
    RTLD_NOLOAD = 0x4  # Linux value; not exposed in ctypes constants
    import importlib.util
    spec = (importlib.util.find_spec("standalone.arranger_engine") or
            importlib.util.find_spec("arranger_engine"))
    if spec and spec.origin:
        ctypes.CDLL(spec.origin, RTLD_NOLOAD | RTLD_GLOBAL)


def _load_plugins_dir() -> None:
    plugins_dir = Path(__file__).resolve().parent.parent.parent / "plugins"
    if not plugins_dir.is_dir():
        return

    # Promote arranger_engine.so symbols to global table before loading plugins,
    # so PluginRegistry::add(), PluginBuffers::*Map::get() etc. resolve correctly.
    _promote_engine_symbols()

    patterns = ["arranger_plugin_*.so", "arranger_plugin_*.dll", "arranger_plugin_*.dylib"]
    for pattern in patterns:
        for path in sorted(plugins_dir.glob(pattern)):
            ok, plugin_id, error = load_plugin_library(str(path))
            if ok:
                print(f"[BindingEngine] loaded plugin: {plugin_id}")
            else:
                print(f"[BindingEngine] failed to load {path.name}: {error}")

_load_plugins_dir()


def _control_input_ports(node_type: str):
    """Ids of a plugin's control INPUT ports, or None if unknown."""
    from ..graph_editor.graph_model import get_plugin_descriptor
    desc = get_plugin_descriptor(node_type)
    if not desc:
        return None
    return {p.get("id") for p in desc.get("ports", [])
            if p.get("type") == "control" and p.get("role") == "input"}


def _control_port_default(node_type: str, key: str):
    from ..graph_editor.graph_model import get_plugin_descriptor
    for p in (get_plugin_descriptor(node_type) or {}).get("ports", []):
        if p.get("id") == key and isinstance(p.get("default"), (int, float)):
            return float(p["default"])
    return None


def split_graph_payload(payload: dict):
    """Split a set_graph payload into (structure, values).

    values: {(node_id, param): float} for numeric params that are control
    INPUT ports of the node's plugin. The engine applies those at activate()
    via set_param, so changing one only needs a set_param — not a rebuild
    that throws away voices, tails and loaded models.
    structure: everything else (ids, types, connections, string config,
    channel_count, numeric params a plugin reads only in configure()).
    Unknown node types keep ALL params in structure (safe: rebuild).
    bpm is dropped from structure: mark_dirty sends set_bpm separately.
    """
    values = {}
    nodes = []
    for n in payload.get("nodes", []):
        n2 = dict(n)
        params = n.get("params")
        if params:
            ports = _control_input_ports(n.get("type", ""))
            kept = {}
            for k, v in params.items():
                if (ports is not None and k in ports
                        and isinstance(v, (int, float)) and not isinstance(v, bool)):
                    values[(n["id"], k)] = float(v)
                else:
                    kept[k] = v
            if kept:
                n2["params"] = kept
            else:
                n2.pop("params", None)   # {} and absent mean the same
        nodes.append(n2)
    structure = {k: v for k, v in payload.items() if k not in ("nodes", "bpm")}
    structure["nodes"] = nodes
    return structure, values


class BindingEngine:

    def __init__(self, state, settings: Optional[Settings] = None):
        self.state    = state
        self.settings = settings or Settings()

        cfg = AudioEngineConfig()
        cfg.sample_rate = self.settings.sample_rate
        cfg.block_size  = self.settings.block_size

        self._server = AudioServer(cfg)
        self._sf2_path: Optional[str] = None
        self._graph_loaded             = False
        self._graph_track_ids          = frozenset()
        self._last_graph_hash          = ""   # hash of graph STRUCTURE
        self._last_param_values: dict  = {}   # (node_id, port) -> float sent
        self._graph_rebuilds           = 0    # set_graph sends (observability)
        self.graph_pending             = False  # engine still building a graph
        self._send_lock                = threading.Lock()

        # Cache playing state so is_playing doesn't need a round-trip every call.
        self._is_playing   = False
        self._current_beat = 0.0
        self._current_bpm  = 120.0
        self._master_meter = {"peak_l": 0.0, "peak_r": 0.0, "rms_l": 0.0,
                              "rms_r": 0.0, "gr": 1.0, "valid": False,
                              "channels": []}

        # Populate graph editor plugin descriptors
        resp = self._send({"cmd": "list_registered_plugins"})
        if resp and resp.get("status") == "ok":
            try:
                from ..graph_editor.graph_model import set_plugin_descriptors
                set_plugin_descriptors(resp.get("plugins", []))
            except ImportError:
                pass

    # ------------------------------------------------------------------
    # Core IPC-compatible dispatch
    # ------------------------------------------------------------------

    def _send(self, request: dict) -> Optional[dict]:
        with self._send_lock:
            try:
                return json.loads(self._server.handle(json.dumps(request)))
            except Exception as e:
                print(f"[BindingEngine] handle() error: {e}")
                return None

    # ------------------------------------------------------------------
    # Graph / soundfont  (mirrors ServerEngine exactly)
    # ------------------------------------------------------------------

    def _current_track_ids(self) -> frozenset:
        ids = ([t.id for t in self.state.tracks] +
               [bt.id for bt in self.state.beat_tracks])
        for inst in self.state.beat_kit:
            if inst.split_routing:
                ids.append(f"beat_inst_{inst.id}")
        return frozenset(ids)

    def _graph_payload(self) -> dict:
        if self.state.signal_graph is not None:
            return self.state.signal_graph.to_server_dict(bpm=self.state.bpm)
        return _build_graph(self.state, self._sf2_path)

    def _send_graph(self, payload: dict):
        """Send a full set_graph and remember its structure hash + values."""
        import hashlib
        structure, values = split_graph_payload(payload)
        resp = self._send(payload)
        # "pending": a heavy node (model / soundfont) is still loading on the
        # engine's build worker. The engine orders later commands after it
        # (schedule installs once it's live; params are replayed), so treat it
        # as sent. A late failure comes back via get_position's graph_error.
        if resp is not None and resp.get("status") == "pending":
            self.graph_pending = True
            resp = dict(resp, status="ok")
        if resp is not None and resp.get("status") == "ok":
            self._graph_rebuilds += 1
            self._last_graph_hash = hashlib.md5(
                json.dumps(structure, sort_keys=True).encode()).hexdigest()
            self._last_param_values = values
        return resp

    def load_sf2(self, sf2_path: str) -> bool:
        self._sf2_path = sf2_path
        if self.state.signal_graph is not None:
            for node in self.state.signal_graph.nodes:
                if node.node_type == "fluidsynth" and node.is_default_synth:
                    node.params["sf2_path"] = sf2_path
        resp = self._send_graph(self._graph_payload())
        ok = resp is not None and resp.get("status") == "ok"
        if ok:
            self._graph_loaded    = True
            self._graph_track_ids = self._current_track_ids()
        return ok

    def _ensure_graph(self):
        current = self._current_track_ids()
        if not self._graph_loaded or current != self._graph_track_ids:
            if self.state.signal_graph is not None:
                self.state.signal_graph.sync_track_sources(self.state, self._sf2_path)
            resp = self._send_graph(self._graph_payload())
            if resp and resp.get("status") == "ok":
                self._graph_loaded    = True
                self._graph_track_ids = current

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def mark_dirty(self):
        if self.state.signal_graph is not None:
            self.state.signal_graph.sync_track_sources(self.state, self._sf2_path)
            self.state.signal_graph.sync_pattern_sources(self.state)

        payload = self._graph_payload()
        # Only a STRUCTURAL change (nodes, types, wiring, config) rebuilds the
        # graph: a rebuild recreates every plugin instance (cut voices, lost
        # reverb tails, ONNX reloads). Knob values that are control ports go
        # out as set_param diffs instead — so tweaking a knob while looping and
        # then editing a note no longer rebuilds everything.
        import hashlib
        structure, values = split_graph_payload(payload)
        graph_hash = hashlib.md5(
            json.dumps(structure, sort_keys=True).encode()).hexdigest()

        if graph_hash != self._last_graph_hash:
            resp = self._send_graph(payload)
            if resp is None or resp.get("status") != "ok":
                print(f"[BindingEngine] set_graph failed: {resp}")
                return
            self._graph_loaded    = True
            self._graph_track_ids = self._current_track_ids()
        else:
            for (nid, key), v in values.items():
                if self._last_param_values.get((nid, key)) != v:
                    self.set_param(nid, key, v)
            # A key that disappeared means "back to the plugin default"
            # (e.g. undo past the first tweak): send the descriptor default,
            # or rebuild if we can't know it.
            gone = set(self._last_param_values) - set(values)
            if gone:
                types = {n["id"]: n.get("type", "") for n in payload.get("nodes", [])}
                for nid, key in gone:
                    d = _control_port_default(types.get(nid, ""), key)
                    if d is None:
                        self._last_graph_hash = ""
                        return self.mark_dirty()
                    self.set_param(nid, key, d)
                    self._last_param_values.pop((nid, key), None)

        self._send({"cmd": "set_bpm", "bpm": self.state.bpm})

        # Build and send tempo map from tempo automation track
        tempo_map = _build_tempo_map(self.state)
        self._send({"cmd": "set_tempo_map", "map": tempo_map})

        # Adjust all programming beats to just after the current beat to make sure they re-fire
        events = _build_server_schedule(self.state)

        self._send({"cmd": "set_schedule",
                    "events": events})

    def play(self):
        self.mark_dirty()
        self._send({"cmd": "prerender"})
        self._send({"cmd": "play"})
        self._is_playing = True

    def stop(self):
        self._send({"cmd": "stop"})
        self._is_playing = False

    def seek(self, beat: float):
        self._send({"cmd": "seek", "beat": beat})
        self._current_beat = beat

    def set_loop(self, start: Optional[float], end: Optional[float]):
        if start is not None and end is not None:
            self._send({"cmd": "set_loop", "start": start, "end": end,
                        "enabled": True})
        else:
            self._send({"cmd": "set_loop", "enabled": False})

    @property
    def current_beat(self) -> float:
        # Poll on demand rather than in a background thread.
        # Called from app.py's QTimer (~30fps) so the overhead is negligible.
        resp = self._send({"cmd": "get_position"})
        if resp and resp.get("status") == "ok":
            self._current_beat = resp.get("beat", self._current_beat)
            self._is_playing   = resp.get("playing", self._is_playing)
            self._current_bpm  = resp.get("bpm", self._current_bpm)
            m = resp.get("meter")
            if m:
                self._master_meter = m
            self.graph_pending = bool(resp.get("graph_pending", False))
            gerr = resp.get("graph_error")
            if gerr:
                # A background build failed after set_graph said "pending":
                # forget the structure hash so the next mark_dirty resends.
                print(f"[BindingEngine] set_graph failed: {gerr}")
                self._last_graph_hash = ""
        return self._current_beat

    @property
    def master_meter(self) -> dict:
        """Latest master-bus meter from the last get_position poll.

        Keys: peak_l, peak_r, rms_l, rms_r (linear), gr (gain reduction),
        valid (bool).  Polled lazily via current_beat by app.py's QTimer.
        """
        return self._master_meter

    # ------------------------------------------------------------------
    # Master section controls (terminal "mixer" node)
    # ------------------------------------------------------------------

    def set_master_gain(self, gain: float):
        """Linear makeup gain. Applied live now and persisted for export."""
        self.state.master_gain = max(0.0, float(gain))
        self.set_param("mixer", "master_gain", self.state.master_gain)

    def set_master_limiter(self, enabled: bool):
        self.state.master_limiter = bool(enabled)
        self.set_param("mixer", "limiter_enabled", 1.0 if enabled else 0.0)

    def set_master_ceiling_db(self, ceiling_db: float):
        self.state.master_ceiling_db = float(ceiling_db)
        self.set_param("mixer", "limiter_threshold", 10.0 ** (float(ceiling_db) / 20.0))

    @property
    def current_bpm(self) -> float:
        return self._current_bpm

    @property
    def is_playing(self) -> bool:
        return self._is_playing

    # ------------------------------------------------------------------
    # Note preview
    # ------------------------------------------------------------------

    def play_single_note(self, pitch: int, velocity: int = 100,
                         channel: int = 0, duration: float = 0.5,
                         track_id=None):
        self._ensure_graph()
        node_id = self._source_node_for(track_id, channel)
        self._send({"cmd": "note_on", "node_id": node_id,
                    "channel": channel, "pitch": pitch, "velocity": velocity})
        def _off():
            time.sleep(duration)
            self._send({"cmd": "note_off", "node_id": node_id,
                        "channel": channel, "pitch": pitch})
        threading.Thread(target=_off, daemon=True).start()

    def all_notes_off(self, track_id=None):
        if track_id is not None:
            self._send({"cmd": "all_notes_off", "node_id": f"track_{track_id}"})
        else:
            self._send({"cmd": "all_notes_off"})

    def set_channel_program(self, channel: int, bank: int, program: int):
        pass  # handled by beat=-1 setup events in the schedule

    def _source_node_for(self, track_id, channel: int) -> str:
        if track_id is not None:
            if isinstance(track_id, str) and track_id.startswith("beat_inst_"):
                return track_id
            return f"track_{track_id}"
        for t in self.state.tracks:
            if (t.channel & 0x0F) == channel:
                return f"track_{t.id}"
        for bt in self.state.beat_tracks:
            return f"track_{bt.id}"
        return "track_default"

    # ------------------------------------------------------------------
    # Parameters and node data
    # ------------------------------------------------------------------

    def set_param(self, node_id: str, param_id: str, value: float):
        self._send({"cmd": "set_param", "node_id": node_id,
                    "param_id": param_id, "value": value})
        # Remember what the engine has, so mark_dirty doesn't resend it.
        self._last_param_values[(node_id, param_id)] = float(value)

    def get_node_data(self, node_id: str, port_id: str = "history") -> list:
        resp = self._send({"cmd": "get_node_data", "node_id": node_id,
                           "port_id": port_id})
        if not resp or resp.get("status") != "ok":
            return []
        try:
            return json.loads(resp.get("data", "[]"))
        except Exception:
            return []

    # ------------------------------------------------------------------
    # Offline render
    # ------------------------------------------------------------------

    def render_offline_wav(self) -> Optional[bytes]:
        import base64
        self.mark_dirty()
        self._send({"cmd": "prerender"})
        resp = self._send({"cmd": "render", "format": "wav"})
        if resp is None or resp.get("status") != "ok":
            return None
        try:
            return base64.b64decode(resp["data"])
        except Exception as e:
            print(f"[BindingEngine] render decode error: {e}")
            return None

    def render_stems(self, stems, progress=None) -> list:
        """Render one WAV per stem, all the length of the full mix.

        stems: list of ('track', id) / ('beat', id). Each stem renders that
        track alone through the real graph (same synths, effects, master
        section) using a filtered schedule, with duration pinned to the full
        arrangement so the files line up sample-for-sample. Returns a list of
        WAV bytes (None for a failed stem). Restores the full schedule after.
        """
        import base64
        self.mark_dirty()                       # graph + tempo + full schedule
        full = _build_server_schedule(self.state)
        # Same rule as the engine's Schedule::total_length_ (max event beat).
        length = max((float(e["beat"]) for e in full), default=0.0)
        out = []
        try:
            for i, stem in enumerate(stems):
                if progress:
                    progress(i, len(stems))
                events = _build_server_schedule(self.state, only=stem)
                self._send({"cmd": "set_schedule", "events": events})
                self._send({"cmd": "prerender"})
                resp = self._send({"cmd": "render", "format": "wav",
                                   "duration_beats": length})
                if resp is None or resp.get("status") != "ok":
                    out.append(None)
                    continue
                out.append(base64.b64decode(resp["data"]))
        finally:
            self._send({"cmd": "set_schedule", "events": full})
        return out

    def render_arr_wav(self, arr: dict) -> Optional[bytes]:
        """Render an arrangement dict for preview via the server engine.

        Unlike render_offline_wav(), this takes an arbitrary arrangement dict
        (as produced by build_pattern_preview) rather than rebuilding from
        AppState.  This lets pattern previews use the server's per-note tuning
        (note_tune events / fluid_synth_tune_notes) instead of the MIDI
        pitch-bend approximation used by the offline FluidSynth subprocess.

        Uses the real signal graph so previews route through the same synth
        chain the user has configured (samplers, effects, etc.) rather than
        falling back to a hardcoded FluidSynth-only graph.

        Thread-safe: uses _send_lock.  Marks graph dirty after rendering so
        the next play() or note preview restores the real graph and schedule.
        """
        import base64

        bpm = float(arr.get("bpm", 120.0))

        # Ensure the real graph is loaded so previews use the user's synth
        # chain (sampler plugins, effects, etc.).
        self._ensure_graph()

        # Previews carry events from core.schedule (the playback builder run
        # on a synthetic placement); see ops.playback.build_pattern_preview.
        events = arr.get("events")
        if not events:
            return None

        self._send({"cmd": "set_bpm", "bpm": bpm})
        self._send({"cmd": "set_schedule", "events": events})
        resp = self._send({"cmd": "render", "format": "wav"})

        # Mark graph dirty so the next play() / ensure_graph() rebuilds the
        # schedule from AppState.
        self._last_graph_hash = ""

        if resp is None or resp.get("status") != "ok":
            return None
        try:
            return base64.b64decode(resp["data"])
        except Exception as e:
            print(f"[BindingEngine] preview render decode error: {e}")
            return None

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def shutdown(self):
        self.all_notes_off()
        # AudioServer destructor closes the PortAudio stream.
        self._server = None

    def ensure_instrument(self):
        self._ensure_graph()

    @property
    def is_connected(self) -> bool:
        return self._server is not None
