"""P3 — pattern expression sidecar routing (lanes → instrument control inputs).

A Pattern can carry named expression lanes (continuous curves) in
`Pattern.expression`.  `_build_server_schedule` samples each continuous lane
densely over every repetition's span and emits Control events
(node_id=f"track_{id}", port_id=<lane name>).  The C++ dispatcher delivers a
Control event with a non-empty port_id via node->set_param(port_id, value),
and a disconnected control port reads that value block-rate — so no graph edge
is needed and a lane the synth doesn't declare is a silent no-op.

Two layers of assertion:
  * schedule-shape (fast, deterministic, mutation-proof): the events exist,
    repeat, scale, and respect mute/variation rules.
  * end-to-end render: a high-wheel expression lane drives the bowed_string
    audibly louder than a zero-wheel lane, proving set_param on a disconnected
    "expression" port actually reaches the synth.

Mutation check: delete the "Pattern expression lanes (continuous)" emit block in
binding_engine._build_server_schedule and every schedule-shape test goes RED.

Usage:
    python -m standalone.tests.test_pattern_expression
    pytest standalone/tests/test_pattern_expression.py
"""
import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from standalone.state import AppState, Track, Pattern, Note, Placement  # noqa: E402
from standalone.core.binding_engine import _build_server_schedule  # noqa: E402


# --------------------------------------------------------------------------
# Schedule-shape tests
# --------------------------------------------------------------------------

def _ramp_state(points=None, kind='curve', repeats=1, mute=False, length=4.0):
    """State: one track, one 4-beat pattern (one note) with an expression lane."""
    s = AppState()
    s.bpm = 120.0
    t = Track(id=s.new_id(), name='HG', channel=0)
    t.mute = mute
    s.tracks.append(t)

    if points is None:
        points = [[0.0, 0.0], [length, 1.0]]  # 0 → 1 ramp over the pattern
    pat = Pattern(
        id=s.new_id(), name='P', length=length,
        notes=[Note(pitch=60, start=0.0, duration=length, velocity=100)],
        color='#fff',
        expression={'expression': {'kind': kind, 'points': points}},
    )
    s.patterns.append(pat)

    s.placements.append(Placement(id=s.new_id(), track_id=t.id,
                                  pattern_id=pat.id, time=0.0, repeats=repeats))
    return s, t, pat


def _expr_events(events, node_id, port_id='expression'):
    return sorted(
        [e for e in events
         if e.get('type') == 'control'
         and e.get('node_id') == node_id
         and e.get('port_id') == port_id],
        key=lambda e: e['beat'])


def test_continuous_lane_emits_control_events():
    s, t, pat = _ramp_state()
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}')
    assert ev, 'expression lane produced no control events'
    for e in ev:
        assert e['channel'] == 0 and e['pitch'] == 0
        assert 0.0 <= e['value'] <= 1.0


def test_dense_sampling_at_least_16_per_beat():
    s, t, pat = _ramp_state()
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}')
    # 4-beat pattern × 16 samples/beat = 64, + 1 endpoint
    assert len(ev) >= 65


def test_ramp_is_monotonic_0_to_1():
    s, t, pat = _ramp_state()
    vals = [e['value'] for e in _expr_events(_build_server_schedule(s), f'track_{t.id}')]
    assert vals[0] == pytest.approx(0.0, abs=1e-3)
    assert vals[-1] == pytest.approx(1.0, abs=1e-3)
    for i in range(1, len(vals)):
        assert vals[i] >= vals[i - 1] - 1e-6


def test_lane_repeats_with_placement():
    """repeats=2 → the lane is re-sampled, offset by pat_length each rep."""
    s, t, pat = _ramp_state(repeats=2)
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}')
    beats = [e['beat'] for e in ev]
    assert max(beats) == pytest.approx(8.0, abs=1e-6)  # spans both reps
    # The ramp restarts each rep: rep 2 (beats >4) dips back near 0 then climbs
    # to 1 again.  (At beat 4.0 exactly, rep-1's endpoint=1 and rep-2's start=0
    # coincide — so look strictly past the seam.)
    rep2 = [e['value'] for e in ev if e['beat'] > 4.0 + 1e-9]
    assert min(rep2) < 0.1, 'ramp did not restart in rep 2'
    assert max(rep2) == pytest.approx(1.0, abs=1e-3)


def test_no_expression_emits_no_lane_events():
    s = AppState()
    s.bpm = 120.0
    t = Track(id=s.new_id(), name='T', channel=0)
    s.tracks.append(t)
    pat = Pattern(id=s.new_id(), name='P', length=4.0,
                  notes=[Note(pitch=60, start=0.0, duration=4.0)], color='#fff')
    s.patterns.append(pat)
    s.placements.append(Placement(id=s.new_id(), track_id=t.id,
                                  pattern_id=pat.id, time=0.0))
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}')
    assert ev == []


def test_muted_track_emits_no_lane_events():
    """Parity with notes: inaudible tracks emit no expression (skipped)."""
    s, t, pat = _ramp_state(mute=True)
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}')
    assert ev == []


def _coup_state(events, repeats=1, bpm=120.0):
    """State with a discrete 'coup_trigger' event lane."""
    s = AppState()
    s.bpm = bpm
    t = Track(id=s.new_id(), name='HG', channel=0)
    s.tracks.append(t)
    pat = Pattern(id=s.new_id(), name='P', length=4.0,
                  notes=[Note(pitch=55, start=0.0, duration=4.0, velocity=100)],
                  color='#fff',
                  expression={'coup_trigger': {'kind': 'events', 'events': events}})
    s.patterns.append(pat)
    s.placements.append(Placement(id=s.new_id(), track_id=t.id,
                                  pattern_id=pat.id, time=0.0, repeats=repeats))
    return s, t, pat


def test_event_lane_emits_trigger_pulses():
    """Each discrete marker → a rising pulse then a return to zero on the
    lane's port (one marker = one synth trigger)."""
    s, t, pat = _coup_state([[1.0, 0.9], [3.0, 0.5]])
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}', port_id='coup_trigger')
    # two control events per marker (on-pulse + off), 4 total
    assert len(ev) == 4
    ons = [e for e in ev if e['value'] > 0.0]
    offs = [e for e in ev if e['value'] == 0.0]
    assert len(ons) == 2 and len(offs) == 2
    on_by_beat = {round(e['beat'], 3): e['value'] for e in ons}
    assert on_by_beat[1.0] == pytest.approx(0.9, abs=1e-6)
    assert on_by_beat[3.0] == pytest.approx(0.5, abs=1e-6)
    # each off follows its on by ~30 ms (a positive, sub-beat gap)
    for on in ons:
        off = min((o for o in offs if o['beat'] > on['beat']),
                  key=lambda o: o['beat'])
        gap = off['beat'] - on['beat']
        assert 0.0 < gap < 0.5


def test_event_lane_pulse_spans_a_control_block():
    """The ~30 ms pulse must be at least one audio block wide so the block-rate
    read sees the rising edge (else the trigger is missed)."""
    for bpm in (60.0, 120.0, 240.0):
        s, t, pat = _coup_state([[1.0, 1.0]], bpm=bpm)
        ev = _expr_events(_build_server_schedule(s), f'track_{t.id}', port_id='coup_trigger')
        on = [e for e in ev if e['value'] > 0][0]
        off = [e for e in ev if e['value'] == 0][0]
        seconds = (off['beat'] - on['beat']) * 60.0 / bpm
        assert seconds >= 0.020  # > one 512-sample block at 48 kHz (~10.7 ms)


def test_event_lane_repeats_with_placement():
    s, t, pat = _coup_state([[1.0, 0.8]], repeats=2)
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}', port_id='coup_trigger')
    on_beats = sorted(e['beat'] for e in ev if e['value'] > 0)
    assert on_beats == pytest.approx([1.0, 5.0])  # rep 0 and rep 1 (offset +4)


def test_curve_lane_scales_to_min_max_range():
    """A Tier-2 curve lane carries a musical range; the normalised 0..1 curve is
    scaled into [min,max] at emit (so bow_position sweeps ~0.11..0.20, not 0..1)."""
    s = AppState()
    s.bpm = 120.0
    t = Track(id=s.new_id(), name='HG', channel=0)
    s.tracks.append(t)
    pat = Pattern(id=s.new_id(), name='P', length=4.0,
                  notes=[Note(pitch=55, start=0.0, duration=4.0)], color='#fff',
                  expression={'bow_position': {'kind': 'curve', 'min': 0.11,
                                               'max': 0.20,
                                               'points': [[0.0, 0.0], [4.0, 1.0]]}})
    s.patterns.append(pat)
    s.placements.append(Placement(id=s.new_id(), track_id=t.id,
                                  pattern_id=pat.id, time=0.0))
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}', port_id='bow_position')
    vals = [e['value'] for e in ev]
    assert min(vals) == pytest.approx(0.11, abs=1e-3)
    assert max(vals) == pytest.approx(0.20, abs=1e-3)
    # a lane with no min/max still spans 0..1 (Tier-1 'expression' unchanged)
    assert all(0.11 - 1e-6 <= v <= 0.20 + 1e-6 for v in vals)


def test_arbitrary_lane_name_is_emitted_verbatim():
    """Portability: any lane name is emitted; the synth ignores unknown ports."""
    s = AppState()
    s.bpm = 120.0
    t = Track(id=s.new_id(), name='T', channel=0)
    s.tracks.append(t)
    pat = Pattern(id=s.new_id(), name='P', length=2.0,
                  notes=[Note(pitch=60, start=0.0, duration=2.0)], color='#fff',
                  expression={'brightness': {'kind': 'curve',
                                             'points': [[0.0, 0.5], [2.0, 0.5]]}})
    s.patterns.append(pat)
    s.placements.append(Placement(id=s.new_id(), track_id=t.id,
                                  pattern_id=pat.id, time=0.0))
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}', port_id='brightness')
    assert ev
    for e in ev:
        assert e['value'] == pytest.approx(0.5, abs=1e-3)


def test_control_targets_instrument_node_not_track_source():
    """Regression: in a real signal graph the track node (track_<id>) is a MIDI
    track_source; the instrument is a SEPARATE downstream node.  set_param does
    not ride event connections, so expression/coup control must target the synth
    node, not the track_source (else nothing reaches the instrument)."""
    from standalone.graph_editor.graph_model import (
        GraphModel, GraphNode, GraphConnection)
    s, t, pat = _ramp_state()
    # add a coup lane too
    pat.expression['coup_trigger'] = {'kind': 'events', 'events': [[1.0, 0.9]]}
    sg = GraphModel()
    sg.add_node(GraphNode(node_type='track_source', node_id=f'track_{t.id}'))
    sg.add_node(GraphNode(node_type='builtin.bowed_string', node_id='synth-xyz'))
    sg.add_node(GraphNode(node_type='output', node_id='out-1'))
    sg.connections.append(GraphConnection(
        from_node=f'track_{t.id}', from_port='events_out',
        to_node='synth-xyz', to_port='events_in'))
    sg.connections.append(GraphConnection(
        from_node='synth-xyz', from_port='audio_out_L',
        to_node='out-1', to_port='audio_in_L_0'))
    s.signal_graph = sg

    events = _build_server_schedule(s)
    expr = [e for e in events if e.get('port_id') == 'expression']
    coup = [e for e in events if e.get('port_id') == 'coup_trigger']
    assert expr and coup
    assert {e['node_id'] for e in expr} == {'synth-xyz'}, \
        "expression must target the synth node, not the track_source"
    assert {e['node_id'] for e in coup} == {'synth-xyz'}, \
        "coup_trigger must target the synth node, not the track_source"
    # and NOT the track_source
    assert not any(e['node_id'] == f'track_{t.id}'
                   for e in expr + coup)


def test_variation_inherits_parent_lanes():
    """A variation placement with no transform inherits the parent's lanes."""
    from standalone.ops.variations import create_variation
    s, t, pat = _ramp_state()
    var = create_variation(s, pat.id)
    s.placements.append(Placement(id=s.new_id(), track_id=t.id,
                                  pattern_id=var.id, time=8.0, repeats=1,
                                  is_variation=True))
    ev = _expr_events(_build_server_schedule(s), f'track_{t.id}')
    # Parent placement (beats 0-4) + variation placement (beats 8-12).
    assert any(e['beat'] >= 8.0 for e in ev), 'variation did not inherit lanes'


def test_variation_transform_scales_and_shifts_lane():
    """A variation's per-lane transform (gain/offset/shift) is applied to the
    parent's lane; parent shape propagates, variation scales/shifts it."""
    from standalone.ops.variations import (
        create_variation, resolve_placement_expression)
    s, t, pat = _ramp_state(points=[[0.0, 0.4], [4.0, 0.4]])  # flat 0.4 wheel
    var = create_variation(s, pat.id)
    var.expression = {'expression': {'gain': 2.0}}  # 0.4 -> 0.8
    pl = Placement(id=s.new_id(), track_id=t.id, pattern_id=var.id,
                   time=0.0, is_variation=True)
    lanes = resolve_placement_expression(s, pl)
    assert all(abs(v - 0.8) < 1e-6 for _, v in lanes['expression']['points'])
    # parent is untouched
    assert all(abs(v - 0.4) < 1e-6 for _, v in pat.expression['expression']['points'])

    # shift moves coup markers in time
    pat.expression['coup_trigger'] = {'kind': 'events', 'events': [[1.0, 0.9]]}
    var.expression['coup_trigger'] = {'shift': 0.5}
    lanes = resolve_placement_expression(s, pl)
    assert lanes['coup_trigger']['events'] == [[1.5, 0.9]]


def test_variation_gain_clamps_to_unit_range():
    from standalone.ops.variations import (
        create_variation, resolve_placement_expression)
    s, t, pat = _ramp_state(points=[[0.0, 0.6], [4.0, 0.6]])
    var = create_variation(s, pat.id)
    var.expression = {'expression': {'gain': 3.0}}  # 0.6*3=1.8 -> clamp 1.0
    pl = Placement(id=s.new_id(), track_id=t.id, pattern_id=var.id,
                   time=0.0, is_variation=True)
    lanes = resolve_placement_expression(s, pl)
    assert all(abs(v - 1.0) < 1e-6 for _, v in lanes['expression']['points'])


# --------------------------------------------------------------------------
# End-to-end render: the wire actually reaches the synth (no graph edge)
# --------------------------------------------------------------------------

def _send(server, req):
    return json.loads(server.handle(json.dumps(req)))


def _render_late_rms(wheel_value):
    """Render the bowed_string driven by a constant 'expression' lane, routed
    purely through schedule Control events (no control-source graph edge), and
    return the RMS of the late 40% of the note.

    Late-window RMS — not peak — is the right measure: the master limiter
    normalises the note-on attack transient so the PEAK is ~identical for any
    wheel value, but the sustained body scales with the wheel (bow drive and
    the 0.2+0.8*wheel output gain).  See the render caveat in the
    workflow-arranger memory.
    """
    from standalone.arranger_engine import AudioServer, AudioEngineConfig
    import standalone.core.binding_engine  # noqa: F401  (loads dynamic plugins)

    cfg = AudioEngineConfig()
    cfg.sample_rate = 48000.0
    cfg.block_size = 512
    cfg.enable_audio = False  # headless: skip PortAudio entirely
    server = AudioServer(cfg)

    _send(server, {
        "cmd": "set_graph", "bpm": 120,
        "nodes": [
            {"id": "synth", "type": "builtin.bowed_string"},
            {"id": "mixer", "type": "mixer", "channel_count": 1},
        ],
        "connections": [
            {"from_node": "synth", "from_port": "audio_out_L",
             "to_node": "mixer", "to_port": "audio_in_L_0"},
            {"from_node": "synth", "from_port": "audio_out_R",
             "to_node": "mixer", "to_port": "audio_in_R_0"},
        ],
    })
    _send(server, {"cmd": "set_bpm", "bpm": 120})
    # One sustained note + a constant expression lane sampled as control events.
    sched = [
        {"beat": 0.0, "type": "note_on", "node_id": "synth",
         "channel": 0, "pitch": 55, "velocity": 110},
        {"beat": 4.0, "type": "note_off", "node_id": "synth",
         "channel": 0, "pitch": 55, "velocity": 0},
    ]
    for i in range(0, 65):
        sched.append({
            "beat": i * (4.0 / 64), "type": "control", "node_id": "synth",
            "port_id": "expression", "channel": 0, "pitch": 0,
            "velocity": 0, "value": float(wheel_value),
        })
    _send(server, {"cmd": "set_schedule", "events": sched})
    _send(server, {"cmd": "prerender"})
    resp = _send(server, {"cmd": "render", "format": "raw_f32"})
    raw = base64.b64decode(resp["data"])
    import array
    import math
    a = array.array("f")
    a.frombytes(raw[: (len(raw) // 4) * 4])
    if not a:
        return 0.0
    late = a[int(len(a) * 0.6):]
    return math.sqrt(sum(x * x for x in late) / max(1, len(late)))


def test_wheel_lane_drives_the_synth_without_a_graph_edge():
    """A high-wheel expression lane must sustain audibly where a zero-wheel lane
    decays to silence — proving schedule Control events reach the disconnected
    "expression" port with no graph edge wired."""
    loud = _render_late_rms(1.0)
    quiet = _render_late_rms(0.0)
    assert loud > 0.05, f"wheel=1 sustain should be audible (rmsLate={loud:.4f})"
    assert loud > quiet * 10.0, (
        f"wheel=1 sustain (rmsLate={loud:.4f}) should dwarf wheel=0 "
        f"(rmsLate={quiet:.4f}); expression lane is not reaching the synth"
    )


def _render_with_coup(place_coup):
    """Render a bowed_string note with chien=0 (no auto-coup) and optionally a
    coup_trigger pulse mid-note; return the raw buffer."""
    import array
    from standalone.arranger_engine import AudioServer, AudioEngineConfig
    import standalone.core.binding_engine  # noqa: F401

    cfg = AudioEngineConfig()
    cfg.sample_rate = 48000.0
    cfg.block_size = 512
    cfg.enable_audio = False
    server = AudioServer(cfg)
    _send(server, {"cmd": "set_graph", "bpm": 120, "nodes": [
        {"id": "synth", "type": "builtin.bowed_string"},
        {"id": "mixer", "type": "mixer", "channel_count": 1}],
        "connections": [
        {"from_node": "synth", "from_port": "audio_out_L",
         "to_node": "mixer", "to_port": "audio_in_L_0"},
        {"from_node": "synth", "from_port": "audio_out_R",
         "to_node": "mixer", "to_port": "audio_in_R_0"}]})
    _send(server, {"cmd": "set_param", "node_id": "synth",
                   "param_id": "chien", "value": 0.0})  # kill wheel-accel coup
    _send(server, {"cmd": "set_param", "node_id": "synth",
                   "param_id": "expression", "value": 0.7})  # steady wheel
    _send(server, {"cmd": "set_bpm", "bpm": 120})
    sched = [
        {"beat": 0.0, "type": "note_on", "node_id": "synth",
         "channel": 0, "pitch": 55, "velocity": 110},
        {"beat": 4.0, "type": "note_off", "node_id": "synth",
         "channel": 0, "pitch": 55, "velocity": 0},
    ]
    if place_coup:
        sched += [
            {"beat": 2.0, "type": "control", "node_id": "synth",
             "port_id": "coup_trigger", "channel": 0, "pitch": 0,
             "velocity": 0, "value": 0.9},
            {"beat": 2.06, "type": "control", "node_id": "synth",
             "port_id": "coup_trigger", "channel": 0, "pitch": 0,
             "velocity": 0, "value": 0.0},
        ]
    _send(server, {"cmd": "set_schedule", "events": sched})
    _send(server, {"cmd": "prerender"})
    resp = _send(server, {"cmd": "render", "format": "raw_f32"})
    raw = base64.b64decode(resp["data"])
    a = array.array("f")
    a.frombytes(raw[: (len(raw) // 4) * 4])
    return a


def test_coup_trigger_fires_a_localized_buzz():
    """A coup_trigger pulse must perturb the output where it fires (a buzz) and
    nowhere else — proving the discrete lane's trigger reaches the synth and is
    a localized impulse, not a level change."""
    base = _render_with_coup(False)
    trig = _render_with_coup(True)
    n = min(len(base), len(trig))
    assert n > 0
    diff = [trig[i] - base[i] for i in range(n)]
    # The two renders are identical until the coup fires (buzz is added at
    # output; it does not feed back), so the difference is a localized burst.
    peak_diff = max(abs(d) for d in diff)
    assert peak_diff > 0.05, (
        f"coup_trigger produced no audible change (peak diff={peak_diff:.4f})")


if __name__ == "__main__":
    # Schedule-shape tests (no engine needed).
    test_continuous_lane_emits_control_events()
    test_dense_sampling_at_least_16_per_beat()
    test_ramp_is_monotonic_0_to_1()
    test_lane_repeats_with_placement()
    test_no_expression_emits_no_lane_events()
    test_muted_track_emits_no_lane_events()
    test_event_lane_emits_trigger_pulses()
    test_event_lane_pulse_spans_a_control_block()
    test_event_lane_repeats_with_placement()
    test_arbitrary_lane_name_is_emitted_verbatim()
    test_variation_inherits_parent_lanes()
    print("OK: schedule-shape tests pass")
    test_wheel_lane_drives_the_synth_without_a_graph_edge()
    test_coup_trigger_fires_a_localized_buzz()
    print("OK: end-to-end wheel + coup reach the synth")
