"""End-to-end verification of the wind instrument's continuous Overblow control.

Overblow is the expressive air-speed gesture (separate from Breath): sweeping it
up cracks a sounding note into the upper register — an octave on flute/brass/sax,
a 12th on the clarinet — with a breathy instability at the crossover.  It is
hysteretic (jump up past 0.55, drop below 0.45) so a curve hovering at the edge
doesn't flip-flop, and it composes with the discrete per-note Register.

Drives the C++ engine through the in-process protocol (the same path the app
uses) and measures the rendered pitch by autocorrelation — no numpy dependency.

Run: python -m standalone.tests.test_wind_overblow   (from repo root)
"""
import base64
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from standalone.arranger_engine import AudioServer, AudioEngineConfig  # noqa: E402
import standalone.core.binding_engine  # noqa: F401,E402  (side effect: load plugins)

SR = 44100.0
MODEL_FLUTE = 2


def make_server():
    cfg = AudioEngineConfig()
    cfg.sample_rate = SR
    cfg.block_size = 512
    return AudioServer(cfg)


def send(server, req):
    return json.loads(server.handle(json.dumps(req)))


def build(server):
    send(server, {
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


def setp(server, pid, value):
    send(server, {"cmd": "set_param", "node_id": "synth",
                  "param_id": pid, "value": value})


def left_channel(wav):
    """Left channel as a list of floats (handles a stereo interleaved WAV)."""
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE", "not a WAV"
    channels = struct.unpack_from("<H", wav, 22)[0]
    n = struct.unpack_from("<I", wav, 40)[0] // 2
    s = struct.unpack_from("<%dh" % n, wav, 44)
    return [float(x) for x in s[::channels]] if channels > 1 else [float(x) for x in s]


def render(server, model, overblow, pitch=60, dur=3.0, register=0):
    build(server)
    setp(server, "model", model)
    setp(server, "overblow", overblow)
    setp(server, "register", register)
    send(server, {"cmd": "set_bpm", "bpm": 120})
    send(server, {"cmd": "set_schedule", "events": [
        {"beat": 0.0, "type": "note_on", "node_id": "synth",
         "channel": 0, "pitch": pitch, "velocity": 110},
        {"beat": dur, "type": "note_off", "node_id": "synth",
         "channel": 0, "pitch": pitch, "velocity": 0},
    ]})
    send(server, {"cmd": "prerender"})
    resp = send(server, {"cmd": "render", "format": "wav"})
    return left_channel(base64.b64decode(resp.get("data") or resp.get("wav")))


def detect_period(sig, lo_hz=80.0, hi_hz=2000.0):
    """Fundamental period (in samples) of a steady window, by autocorrelation."""
    seg = sig[int(0.8 * SR):int(1.6 * SR)]
    mean = sum(seg) / len(seg)
    seg = [x - mean for x in seg]
    lo_lag = int(SR / hi_hz)
    hi_lag = int(SR / lo_hz)
    best_lag, best_corr = lo_lag, -1e30
    for lag in range(lo_lag, hi_lag):
        c = 0.0
        for i in range(0, len(seg) - lag, 4):   # stride 4 — plenty for a peak
            c += seg[i] * seg[i + lag]
        if c > best_corr:
            best_corr, best_lag = c, lag
    return best_lag


def hf_energy(sig):
    """High-frequency energy over a steady window, via a second-difference
    high-pass (isolates the breath-noise crack from the tonal harmonics better
    than a first difference)."""
    seg = sig[int(0.8 * SR):int(1.6 * SR)]
    return sum((seg[i] - 2 * seg[i - 1] + seg[i - 2]) ** 2
               for i in range(2, len(seg))) / len(seg)


def test_overblow_jumps_octave():
    """Flute: overblow swept up past the threshold halves the period (octave up)."""
    server = make_server()
    p_low = detect_period(render(server, MODEL_FLUTE, 0.0))
    p_high = detect_period(render(make_server(), MODEL_FLUTE, 0.7))
    ratio = p_low / p_high
    assert 1.8 < ratio < 2.2, \
        f"overblow did not jump an octave: low_period={p_low} high_period={p_high} ratio={ratio:.2f}"
    print(f"  wind overblow octave: period {p_low}->{p_high} (ratio {ratio:.2f}) ✓")


def test_overblow_hysteresis_band_holds_fundamental():
    """At 0.5 (inside the 0.45–0.55 band) a note that started low stays low —
    the hysteresis prevents a curve hovering at the edge from flip-flopping."""
    server = make_server()
    p_low = detect_period(render(server, MODEL_FLUTE, 0.0))
    p_mid = detect_period(render(make_server(), MODEL_FLUTE, 0.5))
    ratio = p_low / p_mid
    assert 0.85 < ratio < 1.15, \
        f"note should stay in fundamental at 0.5: low={p_low} mid={p_mid} ratio={ratio:.2f}"
    print(f"  wind overblow hysteresis: 0.5 holds fundamental (ratio {ratio:.2f}) ✓")


def test_overblow_crossover_cracks():
    """The crossover injects a breathy instability.  Compared at the SAME
    (fundamental) pitch — overblow=0.3 (crack≈0) vs 0.5 (crack≈max, but still
    below the hysteresis jump) — the crossover raises the HF turbulence."""
    quiet = hf_energy(render(make_server(), MODEL_FLUTE, 0.3))
    crack = hf_energy(render(make_server(), MODEL_FLUTE, 0.5))
    assert crack > 1.1 * quiet, \
        f"crossover added no crack: quiet={quiet:.0f} crack={crack:.0f}"
    print(f"  wind overblow crack: HF energy {quiet:.0f}->{crack:.0f} ✓")


def test_overblow_off_is_opt_in():
    """Overblow is off by default and deterministic; turning it up past the
    threshold changes the note (it is a real, separate gesture)."""
    a = render(make_server(), MODEL_FLUTE, 0.0)
    b = render(make_server(), MODEL_FLUTE, 0.0)
    assert a == b, "render not deterministic"
    up = render(make_server(), MODEL_FLUTE, 0.7)
    assert a != up, "overblow had no effect"
    print("  wind overblow off: deterministic, and sweeping up changes the note ✓")


if __name__ == "__main__":
    test_overblow_jumps_octave()
    test_overblow_hysteresis_band_holds_fundamental()
    test_overblow_crossover_cracks()
    test_overblow_off_is_opt_in()
    print("OK: wind overblow")
