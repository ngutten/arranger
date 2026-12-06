"""Tempo map end-to-end through the engine (offline render length).

The tempo map is published to the audio thread by pointer swap (see
AudioEngine::set_tempo_map); this guards that replacing / re-sending /
clearing it still changes the render timeline correctly. 8 beats + 1 s tail.
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from standalone.arranger_engine import AudioServer, AudioEngineConfig  # noqa: E402
import standalone.core.binding_engine  # noqa: F401,E402


def test_tempo_map_replace_resend_clear():
    cfg = AudioEngineConfig()
    cfg.sample_rate = 48000.0
    cfg.block_size = 512
    s = AudioServer(cfg)

    def send(r):
        return json.loads(s.handle(json.dumps(r)))

    send({"cmd": "set_graph", "bpm": 120,
          "nodes": [{"id": "synth", "type": "builtin.sine"},
                    {"id": "mixer", "type": "mixer", "channel_count": 1}],
          "connections": [
              {"from_node": "synth", "from_port": "audio_out_L",
               "to_node": "mixer", "to_port": "audio_in_L_0"},
              {"from_node": "synth", "from_port": "audio_out_R",
               "to_node": "mixer", "to_port": "audio_in_R_0"}]})
    send({"cmd": "set_bpm", "bpm": 120})
    send({"cmd": "set_schedule", "events": [
        {"beat": 0, "type": "note_on", "node_id": "synth", "channel": 0,
         "pitch": 60, "velocity": 100},
        {"beat": 8, "type": "note_off", "node_id": "synth", "channel": 0,
         "pitch": 60, "velocity": 0}]})

    def secs():
        r = send({"cmd": "render", "format": "raw_f32"})
        return len(base64.b64decode(r["data"])) / 4 / 2 / 48000

    assert abs(secs() - 5.0) < 0.05                    # 8 beats @120 + tail
    ramp = [{"beat": 0, "bpm": 120}, {"beat": 4, "bpm": 60}]
    for _ in range(3):                                  # re-send = no-op path
        assert send({"cmd": "set_tempo_map", "map": ramp})["status"] == "ok"
    assert abs(secs() - 7.0) < 0.05                    # 2 s + 4 s + tail
    send({"cmd": "set_tempo_map", "map": [{"beat": 0, "bpm": 240}]})
    assert abs(secs() - 3.0) < 0.05
    send({"cmd": "set_tempo_map", "map": []})
    assert abs(secs() - 5.0) < 0.05
