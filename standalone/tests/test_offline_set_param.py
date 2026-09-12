"""Regression test: set_param is applied during OFFLINE render.

set_param() enqueues a command onto the engine's cmd_queue_, which is normally
drained by the live audio thread in process_block().  The offline render loop
(AudioEngine::render_offline) calls graph->process() directly and never runs
process_block, so before the fix any set_param issued before an offline render
was silently dropped — headless render/auditioning always used descriptor
defaults.

This test drives the in-process protocol headlessly and asserts that setting
`gain` to 0 yields silence while the default gain yields sound.  gain=0 is used
deliberately: 0 * signal == 0 regardless of the master makeup/limiter or any
timbre change, so the assertion has teeth and is not confounded by level
normalisation.

Mutation check: revert the cmd_queue_ drain in render_offline() and the
gain=0 render becomes audible → this test goes RED.

Usage:
    python -m standalone.tests.test_offline_set_param
    pytest standalone/tests/test_offline_set_param.py
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from standalone.arranger_engine import AudioServer, AudioEngineConfig  # noqa: E402
import standalone.core.binding_engine  # noqa: F401,E402  (loads dynamic plugins)


def _send(server, req):
    return json.loads(server.handle(json.dumps(req)))


def _peak_abs(server):
    resp = _send(server, {"cmd": "render", "format": "raw_f32"})
    raw = base64.b64decode(resp["data"])
    n = len(raw) // 4
    import array
    a = array.array("f")
    a.frombytes(raw[: n * 4])
    return max((abs(x) for x in a), default=0.0)


def _render_peak(gain):
    cfg = AudioEngineConfig()
    cfg.sample_rate = 48000.0
    cfg.block_size = 512
    server = AudioServer(cfg)
    # A known-stable synth so the test doesn't depend on any one instrument.
    _send(server, {
        "cmd": "set_graph", "bpm": 120,
        "nodes": [
            {"id": "synth", "type": "builtin.wind_instrument"},
            {"id": "mixer", "type": "mixer", "channel_count": 1},
        ],
        "connections": [
            {"from_node": "synth", "from_port": "audio_out_L",
             "to_node": "mixer", "to_port": "audio_in_L_0"},
            {"from_node": "synth", "from_port": "audio_out_R",
             "to_node": "mixer", "to_port": "audio_in_R_0"},
        ],
    })
    _send(server, {"cmd": "set_param", "node_id": "synth",
                   "param_id": "gain", "value": float(gain)})
    _send(server, {"cmd": "set_bpm", "bpm": 120})
    _send(server, {"cmd": "set_schedule", "events": [
        {"beat": 0.0, "type": "note_on", "node_id": "synth",
         "channel": 0, "pitch": 60, "velocity": 110},
        {"beat": 2.0, "type": "note_off", "node_id": "synth",
         "channel": 0, "pitch": 60, "velocity": 0},
    ]})
    _send(server, {"cmd": "prerender"})
    return _peak_abs(server)


def test_offline_set_param_applies():
    loud = _render_peak(1.0)
    silent = _render_peak(0.0)
    assert loud > 0.05, f"default-gain render should be audible (peak={loud:.4f})"
    assert silent < 1e-4, (
        f"gain=0 must silence the offline render (peak={silent:.4f}); "
        "set_param is not being applied during render_offline"
    )


if __name__ == "__main__":
    test_offline_set_param_applies()
    print("OK: set_param is applied during offline render")
