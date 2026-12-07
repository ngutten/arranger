"""Live-path tests: drive the engine's real-time callback with no audio device.

`render` (offline) bypasses the live path entirely — command queue, schedule
swap on the audio thread, setup restore, graph retirement, loop wrap all live
only in AudioEngine::process_block, which until now ran only inside the
PortAudio callback. The `pump` / `driver_start` protocol commands run that
same process_block headlessly, and `engine_stats` reports what it did
(blocks, hot graph swaps, node instances created/destroyed, timings).

These are the harness for design_docs/graph-live-editing.md (P0), and the
acceptance tests for P2: set_graph adopts unchanged node instances, so a
structural edit during playback doesn't cut held notes.
"""
import array
import base64
import json
import math
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from standalone.arranger_engine import AudioServer, AudioEngineConfig  # noqa: E402
import standalone.core.binding_engine  # noqa: F401,E402  (loads dynamic plugins)

SR = 48000.0
BLOCK = 512


def _send(server, req):
    resp = json.loads(server.handle(json.dumps(req)))
    assert resp.get("status") == "ok", resp
    return resp


def _pcm(resp):
    a = array.array("f")
    a.frombytes(base64.b64decode(resp["data"]))
    return a


def _rms(a):
    return math.sqrt(sum(x * x for x in a) / max(1, len(a)))


def _server():
    cfg = AudioEngineConfig()
    cfg.enable_audio = False
    cfg.sample_rate = SR
    cfg.block_size = BLOCK
    return AudioServer(cfg)


def _graph(extra_fx=False, synth_type="builtin.wind_instrument", synth_params=None):
    """track_source -> synth [-> reverb] -> mixer (the app's real shape)."""
    synth = {"id": "synth", "type": synth_type}
    if synth_params:
        synth["params"] = synth_params
    nodes = [
        {"id": "track_t1", "type": "track_source"},
        synth,
        {"id": "mixer", "type": "mixer", "channel_count": 1},
    ]
    conns = [{"from_node": "track_t1", "from_port": "events_out",
              "to_node": "synth", "to_port": "events_in"}]
    src = "synth"
    if extra_fx:
        nodes.append({"id": "fx", "type": "builtin.reverb"})
        for ch in ("L", "R"):
            conns.append({"from_node": "synth", "from_port": f"audio_out_{ch}",
                          "to_node": "fx", "to_port": f"audio_in_{ch}"})
        src = "fx"
    for ch in ("L", "R"):
        conns.append({"from_node": src, "from_port": f"audio_out_{ch}",
                      "to_node": "mixer", "to_port": f"audio_in_{ch}_0"})
    return {"cmd": "set_graph", "bpm": 120, "nodes": nodes, "connections": conns}


def _sustained_note(server, beats=16.0):
    _send(server, {"cmd": "set_schedule", "events": [
        {"beat": 0.0, "type": "note_on", "node_id": "track_t1",
         "channel": 0, "pitch": 60, "velocity": 110},
        {"beat": beats, "type": "note_off", "node_id": "track_t1",
         "channel": 0, "pitch": 60, "velocity": 0},
    ]})


def _stats(server):
    return _send(server, {"cmd": "engine_stats"})["stats"]


def test_pump_runs_the_live_path():
    """play -> pump advances the transport and produces the scheduled note."""
    s = _server()
    _send(s, _graph())
    _sustained_note(s)
    before = _stats(s)["blocks"]
    _send(s, {"cmd": "play"})
    audio = _pcm(_send(s, {"cmd": "pump", "blocks": 40}))
    pos = _send(s, {"cmd": "get_position"})
    assert pos["playing"]
    # 40 blocks of 512 @ 48k, 120 bpm = 0.853 beats
    assert abs(pos["beat"] - 40 * BLOCK / SR * 2.0) < 1e-3
    assert _stats(s)["blocks"] - before == 40
    assert _rms(audio[len(audio) // 2:]) > 1e-3, "note through track_source should sound"


def test_driver_thread_and_capture():
    """The threaded driver plays in real time and records what it played."""
    s = _server()
    _send(s, _graph())
    _sustained_note(s)
    _send(s, {"cmd": "driver_start", "realtime": True, "capture": True})
    with pytest.raises(AssertionError):      # pump refuses while a callback is live
        _send(s, {"cmd": "pump", "blocks": 1})
    _send(s, {"cmd": "play"})
    time.sleep(0.3)
    _send(s, {"cmd": "driver_stop"})
    cap = _send(s, {"cmd": "take_capture"})
    assert cap["frames"] > 0.15 * SR
    assert _rms(_pcm(cap)) > 1e-3
    assert _send(s, {"cmd": "get_position"})["beat"] > 0.3


def test_structural_edit_keeps_sustained_voice():
    """Adding a reverb while a note sustains must not restart the synth."""
    s = _server()
    _send(s, _graph())
    _sustained_note(s)
    _send(s, {"cmd": "play"})
    before = _pcm(_send(s, {"cmd": "pump", "blocks": 60}))
    created_before = _stats(s)["nodes_created"]

    _send(s, _graph(extra_fx=True))
    after = _pcm(_send(s, {"cmd": "pump", "blocks": 60}))
    st = _stats(s)

    # Only the reverb should be new; synth / source / mixer adopted.
    assert st["nodes_created"] - created_before == 1, st["last_set_graph"]
    tail = _rms(before[len(before) // 2:])
    assert _rms(after[len(after) // 2:]) > 0.3 * tail, "held note was cut by the rebuild"


def test_adoption_rules():
    """Payload value changes reach adopted nodes; real changes still rebuild."""
    s = _server()
    _send(s, _graph(synth_params={"gain": 1.0}))
    _sustained_note(s)
    _send(s, {"cmd": "play"})
    loud = _pcm(_send(s, {"cmd": "pump", "blocks": 40}))
    assert _rms(loud[len(loud) // 2:]) > 1e-3

    # Only a control-port value changed: nothing rebuilt, but the new value
    # is applied to the live instance.
    _send(s, _graph(synth_params={"gain": 0.0}))
    last = _stats(s)["last_set_graph"]
    assert (last["nodes_adopted"], last["nodes_created"]) == (3, 0), last
    quiet = _pcm(_send(s, {"cmd": "pump", "blocks": 40}))
    assert _rms(quiet[len(quiet) // 2:]) < 1e-5, "gain=0 from the payload was not applied"

    # Different instrument: the synth is rebuilt, and so is the track source
    # (it holds a pointer to the synth); the mixer is still adopted.
    _send(s, _graph(synth_type="builtin.subtractive_synth"))
    last = _stats(s)["last_set_graph"]
    rebuilt = sorted(n["id"] for n in last["nodes"] if not n["adopted"])
    assert rebuilt == ["synth", "track_t1"], last["nodes"]


def test_render_sees_schedule_sent_while_callback_live():
    """Export right after an edit, with the callback running (the app keeps its
    stream open): render must use the NEW schedule. The audio thread now owns
    schedule installation while a callback is live; render_offline parks the
    callback and installs any still-pending schedule itself."""
    s = _server()
    _send(s, _graph())
    _send(s, {"cmd": "driver_start", "realtime": True})
    try:
        for beats in (4.0, 8.0, 2.0):
            _sustained_note(s, beats=beats)
            r = _send(s, {"cmd": "render", "format": "raw_f32"})
            expect = int((beats * 0.5 + 1.0) * SR)     # 120 bpm + 1 s tail
            assert abs(r["frames"] - expect) <= BLOCK, (beats, r["frames"], expect)
        assert _stats(s)["driver"]["running"], "render must resume the callback"
    finally:
        _send(s, {"cmd": "driver_stop"})


# ---------------------------------------------------------------------------
# P3: graph builds run on a worker; commands after a "pending" set_graph are
# ordered after it.
# ---------------------------------------------------------------------------

def _async_server(wait_ms=0):
    cfg = AudioEngineConfig()
    cfg.enable_audio = False
    cfg.sample_rate = SR
    cfg.block_size = BLOCK
    cfg.graph_build_wait_ms = wait_ms     # 0: every build goes to the background
    return AudioServer(cfg)


@pytest.mark.parametrize("gain", [1.0, 0.0])
def test_commands_after_pending_graph_apply_to_new_graph(gain):
    """set_schedule and set_param sent while the graph is still building must
    land on the NEW graph: the note plays through its track source, and the
    knob value reaches its synth (gain=0 silences it)."""
    s = _async_server()
    resp = json.loads(s.handle(json.dumps(_graph())))
    assert resp["status"] == "pending", resp
    _sustained_note(s, beats=2.0)                       # deferred until published
    _send(s, {"cmd": "set_param", "node_id": "synth",
              "param_id": "gain", "value": gain})       # replayed after publish
    pcm = _pcm(_send(s, {"cmd": "render", "format": "raw_f32"}))   # waits
    peak = max(abs(x) for x in pcm)
    if gain:
        assert peak > 0.05, "deferred schedule never reached the new graph"
    else:
        assert peak < 1e-4, "set_param during the build was lost"


def test_background_build_error_is_reported_once():
    s = _async_server()
    bad = {"cmd": "set_graph", "bpm": 120,
           "nodes": [{"id": "x", "type": "no.such.plugin"},
                     {"id": "mixer", "type": "mixer"}], "connections": []}
    assert json.loads(s.handle(json.dumps(bad)))["status"] == "pending"
    _send(s, {"cmd": "prerender"})                      # waits for the build
    first = _send(s, {"cmd": "get_position"})
    assert "no.such.plugin" in first.get("graph_error", ""), first
    assert "graph_error" not in _send(s, {"cmd": "get_position"})


def _slow_server(delay_ms):
    cfg = AudioEngineConfig()
    cfg.enable_audio = False
    cfg.sample_rate = SR
    cfg.block_size = BLOCK
    cfg.graph_build_wait_ms = 20                  # the app's default
    cfg.graph_build_test_delay_ms = delay_ms      # build "loads a model"
    return AudioServer(cfg)


def test_slow_build_does_not_block_the_caller():
    """A build that takes 300 ms (a model load) returns "pending" at once, and
    the UI's polling (get_position + meters, set_param) stays responsive."""
    s = _slow_server(300)
    s.handle(json.dumps(_graph()))                      # first build ...
    _send(s, {"cmd": "prerender"})                      # ... waited out
    g = _graph(extra_fx=True)
    t0 = time.perf_counter()
    resp = json.loads(s.handle(json.dumps(g)))
    t_set = time.perf_counter() - t0
    assert resp["status"] == "pending", resp
    assert t_set < 0.1, f"set_graph blocked {t_set*1000:.0f} ms"
    worst, polls = 0.0, 0
    while True:
        t0 = time.perf_counter()
        pos = _send(s, {"cmd": "get_position"})
        _send(s, {"cmd": "set_param", "node_id": "synth", "param_id": "gain", "value": 1.0})
        worst = max(worst, time.perf_counter() - t0)
        polls += 1
        if not pos["graph_pending"]:
            break
        time.sleep(0.01)
    assert polls > 10, "the build finished too fast to prove anything"
    assert worst < 0.03, f"polling blocked {worst*1000:.0f} ms during the build"
    assert _stats(s)["last_set_graph"]["nodes_adopted"] == 3


def test_knob_moved_during_slow_build_reaches_new_node():
    """With the callback running, a set_param sent mid-build is drained against
    the OLD graph (where the new node doesn't exist yet) and would be lost; the
    engine replays it after publishing. gain=0 must silence the new synth."""
    s = _slow_server(300)
    base = {"cmd": "set_graph", "bpm": 120, "connections": [],
            "nodes": [{"id": "track_t1", "type": "track_source"},
                      {"id": "mixer", "type": "mixer", "channel_count": 1}]}
    s.handle(json.dumps(base))
    _send(s, {"cmd": "prerender"})                      # wait for the first build
    _send(s, {"cmd": "driver_start", "realtime": True})
    try:
        assert json.loads(s.handle(json.dumps(_graph())))["status"] == "pending"
        _sustained_note(s, beats=2.0)
        _send(s, {"cmd": "set_param", "node_id": "synth", "param_id": "gain", "value": 0.0})
        time.sleep(0.05)                                # callback drains it mid-build
        assert _stats(s)["build_busy"], "build ended before the window closed"
        pcm = _pcm(_send(s, {"cmd": "render", "format": "raw_f32"}))
        assert max(abs(x) for x in pcm) < 1e-4, "knob moved during the build was lost"
    finally:
        _send(s, {"cmd": "driver_stop"})
