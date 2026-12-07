"""One schedule builder: AppState -> engine event list.

Every consumer that needs "what plays when" gets it from here, so a feature
added to the arrangement can't exist in playback but not in preview / export:

  server_events(state)            live playback, WAV export, stems (C++ engine)
  pattern_preview_events(state)   the piano-roll "preview pattern" render
  beat_pattern_preview_events()   the beat-editor preview render
  sched_events(state)             the pure-Python fallback engine
  midi_arrangement(state)         MIDI export (an arrangement dict for
                                  core.midi.create_midi; shares the placement
                                  resolution below)

Previews are rendered by pushing a synthetic placement of the selected
pattern through server_events, so they get exactly the playback treatment
(note attrs, lyrics, bends, expression lanes, beat timing, master section).

This module has no dependency on the C++ extension.
"""

from __future__ import annotations

from .engine import _emit_note_tune_events, SchedEvent


# ---------------------------------------------------------------------------
# Schedule builder  (AppState  →  server set_schedule payload)
# ---------------------------------------------------------------------------
#
# We build the event list directly from AppState rather than converting the
# SchedEvent list from build_schedule(), because SchedEvent has no track_id
# field — the channel mapping is already collapsed by the time we get it back.
#
# Setup events (program, volume) are emitted with beat=-1.  The server clamps
# these to fire before any note-ons, matching build_schedule() semantics.
#
# Bend curves are emitted as "note_tune" events on the same (node_id, channel)
# as the note.  The FluidSynth plugin applies them per-note via
# fluid_synth_tune_notes, so no channel pool is needed.

def _instrument_nodes_for_track(state, track_id):
    """Node id(s) that a track's expression/coup CONTROL events must target.

    Notes reach the synth by MIDI fan-out through the track_source (the node
    ``track_<id>``), but set_param does NOT ride event connections — so control
    (the wheel / coup_trigger) has to target the instrument node itself.  Walk
    the signal graph from ``track_<id>`` along MIDI/event connections and return
    the reachable downstream nodes (synths and any event processors in between;
    the track_source itself excluded).  set_param on a node lacking the port is
    a silent no-op, so over-targeting is harmless.

    Falls back to ``["track_<id>"]`` when there is no signal graph (the default
    graph routes to a shared non-expressive synth anyway).

    NOTE: control is per-NODE, not per-channel.  If several expression-driven
    tracks fan into ONE shared synth node they will fight over its controls;
    an expressive part wants its own instrument node (the 1-track-1-synth case,
    e.g. a hurdy-gurdy, is the norm and works cleanly).
    """
    src = f"track_{track_id}"
    sg = getattr(state, 'signal_graph', None)
    if sg is None:
        return [src]
    try:
        from ..graph_editor.graph_model import PortType
    except Exception:
        return [src]
    reachable, seen, frontier = [], {src}, [src]
    while frontier:
        nid = frontier.pop()
        for c in sg.connections:
            if c.from_node != nid:
                continue
            if sg._port_type_for(c.from_node, c.from_port) != PortType.MIDI:
                continue  # follow only event connections, not audio
            if c.to_node in seen:
                continue
            seen.add(c.to_node)
            reachable.append(c.to_node)
            frontier.append(c.to_node)
    return reachable or [src]


def resolved_placements(state, placements=None):
    """The ONE place that decides what a melodic placement plays: yields
    (placement, track, notes, pattern_length, pitch_map) for every placement
    whose track exists and whose pattern / variation resolves. Notes are the
    variation-resolved pattern notes (pattern-relative); pitch_map applies
    transpose / key shift / scale-degree shift / mode remap."""
    from ..ops.variations import resolve_placement_notes
    for pl in (state.placements if placements is None else placements):
        t = state.find_track(pl.track_id)
        if not t:
            continue
        notes, pat_length, _key, _scale = resolve_placement_notes(state, pl)
        if notes is None:
            continue
        yield pl, t, notes, pat_length, state.placement_pitch_map(pl)


def beat_hits(bpat, grid, volume_pct):
    """(start_in_pattern, duration, velocity) for each hit of one instrument
    row: steps span the pattern evenly, notes last 80% of a step, and the
    beat track's volume (%) scales hit velocity (a beat track spans shared
    instrument channels, so it can't use CC7)."""
    step_dur = bpat.length / len(grid)
    scale = (volume_pct if volume_pct is not None else 100) / 100.0
    return [(i * step_dur, step_dur * 0.8, max(1, min(127, int(round(v * scale)))))
            for i, v in enumerate(grid) if v > 0]


def server_events(state, only=None, *, placements=None, beat_placements=None,
                  automation=True) -> list[dict]:
    """Convert AppState to a flat list of server event dicts.

    only: None for the normal mix, or ('track', id) / ('beat', id) to emit
    note events for that single track (a stem). Everything else — setup
    events, master section, automation, the graph — is unchanged, so a stem
    is exactly that track's contribution through the real signal chain.

    placements / beat_placements: render these instead of the arrangement's
    (previews pass one synthetic placement); automation=False drops the
    automation-track curves (they belong to the arrangement timeline).
    """
    events = []
    if placements is None:
        placements = state.placements
    if beat_placements is None:
        beat_placements = state.beat_placements

    # --- Master section setup (terminal "mixer" node) ---
    # Emitted as beat=-1 control events so they fire before any note-on and
    # apply identically in live playback and offline export (same dispatcher
    # path as per-track volume).  master_gain is linear makeup; the ceiling is
    # stored in dBFS and converted to the limiter's linear threshold.
    ceiling_db = float(getattr(state, 'master_ceiling_db', -1.0))
    for port_id, value in (
        ("master_gain",      float(getattr(state, 'master_gain', 1.0))),
        ("limiter_enabled",  1.0 if getattr(state, 'master_limiter', True) else 0.0),
        ("limiter_threshold", 10.0 ** (ceiling_db / 20.0)),
    ):
        events.append({
            "beat": -1, "type": "control", "node_id": "mixer",
            "port_id": port_id, "channel": 0, "pitch": 0,
            "velocity": 0, "value": value,
        })

    from ..ops.variations import resolve_placement_expression
    from ..core.curve_utils import interpolate_curve as _interp_expr

    # --- Melodic tracks ---
    # Solo overrides mute: if any track (melodic OR beat) is soloed, only
    # soloed tracks sound. Audibility is shared across both track types.
    any_solo = (any(getattr(t, 'solo', False) for t in state.tracks) or
                any(getattr(bt, 'solo', False) for bt in state.beat_tracks))
    for pl, t, notes, pat_length, pmap in resolved_placements(state, placements):

        node_id = f"track_{t.id}"
        ch = t.channel & 0x0F

        # Setup events: program, volume, pan fire before any note-ons (beat=-1).
        # These are emitted even for muted tracks so live un-muting is instant.
        events.append({
            "beat": -1, "type": "program",
            "node_id": node_id, "channel": ch,
            "pitch": t.program, "velocity": t.bank, "value": 0.0,
        })
        events.append({
            "beat": -1, "type": "volume",
            "node_id": node_id, "channel": ch,
            "pitch": t.volume, "velocity": 0, "value": 0.0,
        })
        pan_cc = max(0, min(127, int(round((getattr(t, 'pan', 0.0) + 1.0) * 0.5 * 127))))
        events.append({
            "beat": -1, "type": "pan",
            "node_id": node_id, "channel": ch,
            "pitch": pan_cc, "velocity": 0, "value": 0.0,
        })

        # Mute / solo: skip note events for inaudible tracks (export-correct).
        audible = (not getattr(t, 'mute', False)) and \
                  (getattr(t, 'solo', False) or not any_solo)
        if only is not None:
            audible = only == ('track', t.id)
        if not audible:
            continue

        # Pattern expression sidecar: lanes carried on the pattern, resolved
        # here so they repeat/vary WITH the placement.  Control targets the
        # INSTRUMENT node(s) downstream of the track_source (set_param doesn't
        # ride event connections).  See design_docs/expression-sidecar.md.
        expr_lanes = resolve_placement_expression(state, pl)
        expr_target_nodes = (_instrument_nodes_for_track(state, t.id)
                             if expr_lanes else [])
        reps = pl.repeats or 1
        for rep in range(reps):
            offset = pl.time + rep * pat_length
            for n in notes:
                p = pmap(n.pitch)
                v = max(1, min(127, n.velocity))
                on_beat  = offset + n.start
                off_beat = on_beat + n.duration

                note_on_evt = {
                    "beat": on_beat, "type": "note_on",
                    "node_id": node_id, "channel": ch,
                    "pitch": p, "velocity": v, "value": 0.0,
                }
                if n.lyric:
                    note_on_evt["lyric"] = n.lyric
                events.append(note_on_evt)
                events.append({
                    "beat": off_beat, "type": "note_off",
                    "node_id": node_id, "channel": ch,
                    "pitch": p, "velocity": 0, "value": 0.0,
                })

                # Per-note attributes — onset-latched; the scheduler sorts these
                # ahead of the note_on at the same beat so the synth latches them
                # before triggering the voice. port_id carries the attr id.
                for attr_id, attr_val in (n.attrs or {}).items():
                    events.append({
                        "beat": on_beat, "type": "note_attr",
                        "node_id": node_id, "channel": ch,
                        "pitch": p, "velocity": 0, "value": float(attr_val),
                        "port_id": attr_id,
                    })

                if n.bend:
                    # Emit per-note tune events — FluidSynth applies them
                    # per-note via fluid_synth_tune_notes (no channel pool needed).
                    tune_sched: list[SchedEvent] = []
                    _emit_note_tune_events(tune_sched, ch, p, on_beat, n.duration, n.bend)
                    for te in tune_sched:
                        events.append({
                            "beat": te.beat, "type": "note_tune",
                            "node_id": node_id, "channel": ch,
                            "pitch": p, "velocity": 0, "value": te.value,
                        })

            # --- Pattern expression lanes ---
            # Delivered as set_param control events on the INSTRUMENT node(s)
            # downstream of the track_source (port_id = lane name).  The synth
            # reads the matching control input block-rate (e.g. bowed_string
            # "expression" = wheel speed, "coup_trigger" = a coup); a lane a
            # synth doesn't declare is a silent set_param no-op, so patterns stay
            # portable.  No graph edge is needed: set_param on a disconnected
            # control port is read directly (plugin_adapter.cpp).  Curve lanes:
            # 16 samples/beat, smoothed by the synth's own slew.  Event lanes:
            # a brief trigger pulse per marker.
            for tgt_node in expr_target_nodes:
                for lane_name, lane in expr_lanes.items():
                    if not isinstance(lane, dict):
                        continue
                    kind = lane.get('kind', 'curve')
                    if kind == 'curve':
                        pts = lane.get('points') or []
                        if not pts:
                            continue
                        curve_points = [
                            (float(pt[0]), float(pt[1]),
                             pt[2] if len(pt) > 2 else 'linear')
                            for pt in pts
                        ]
                        # Curve values are normalised [0,1]; scale into the
                        # lane's musical range [min,max] (absent = 0..1, so the
                        # Tier-1 'expression' wheel is unchanged).
                        lo = float(lane.get('min', 0.0))
                        hi = float(lane.get('max', 1.0))
                        num_samples = max(16, int(pat_length * 16))
                        for i in range(num_samples + 1):
                            lt = (i / num_samples) * pat_length if num_samples > 0 else 0.0
                            norm = _interp_expr(curve_points, lt, pat_length, 0.0)
                            val = lo + norm * (hi - lo)
                            events.append({
                                "beat": offset + lt, "type": "control",
                                "node_id": tgt_node, "port_id": lane_name,
                                "channel": 0, "pitch": 0, "velocity": 0,
                                "value": float(val),
                            })
                    elif kind == 'events':
                        # Discrete markers (e.g. coups): each fires the synth's
                        # trigger input (port_id = lane name, e.g. 'coup_trigger')
                        # as a brief rising-then-falling pulse held for ~30 ms of
                        # real time (>= one control block) so the block-rate read
                        # sees the rising edge then the return to zero — one
                        # marker = one trigger.
                        evs = lane.get('events') or []
                        if not evs:
                            continue
                        bpm = getattr(state, 'bpm', 120.0) or 120.0
                        pulse_beats = max(1e-3, 0.030 * bpm / 60.0)  # ~30 ms
                        for ev in evs:
                            ebeat = float(ev[0])
                            strength = float(ev[1]) if len(ev) > 1 else 1.0
                            t0 = offset + ebeat
                            events.append({
                                "beat": t0, "type": "control",
                                "node_id": tgt_node, "port_id": lane_name,
                                "channel": 0, "pitch": 0, "velocity": 0,
                                "value": max(0.0, min(1.0, strength)),
                            })
                            events.append({
                                "beat": t0 + pulse_beats, "type": "control",
                                "node_id": tgt_node, "port_id": lane_name,
                                "channel": 0, "pitch": 0, "velocity": 0,
                                "value": 0.0,
                            })

    # --- Beat tracks ---
    for bp in beat_placements:
        bt   = state.find_beat_track(bp.track_id)
        bpat = state.find_beat_pattern(bp.pattern_id)
        if not bt or not bpat:
            continue

        # Mute/solo: a beat track spans multiple (often shared) instrument
        # channels, so volume is a per-hit velocity scale rather than CC7.
        bt_audible = (not getattr(bt, 'mute', False)) and \
                     (getattr(bt, 'solo', False) or not any_solo)
        if only is not None:
            bt_audible = only == ('beat', bt.id)
        if not bt_audible:
            continue

        reps = bp.repeats or 1

        for inst in state.beat_kit:
            grid = bpat.grid.get(inst.id)
            if not grid:
                continue
            ch = inst.channel & 0x0F
            node_id = f"beat_inst_{inst.id}" if inst.split_routing else f"track_{bt.id}"

            # GM convention: channel 9 drum kits live at bank 128 in most SF2
            # files, matching FluidSynthInstrument.set_program's remap logic.
            prog_bank = 128 if (ch == 9 and inst.bank == 0) else inst.bank
            events.append({
                "beat": -1, "type": "program",
                "node_id": node_id, "channel": ch,
                "pitch": inst.program, "velocity": prog_bank, "value": 0.0,
            })

            hits = beat_hits(bpat, grid, getattr(bt, 'volume', 100))
            for rep in range(reps):
                offset = bp.time + rep * bpat.length
                for start, dur, scaled_vel in hits:
                    on_beat  = offset + start
                    off_beat = on_beat + dur
                    events.append({
                        "beat": on_beat, "type": "note_on",
                        "node_id": node_id, "channel": ch,
                        "pitch": inst.pitch, "velocity": scaled_vel, "value": 0.0,
                    })
                    events.append({
                        "beat": off_beat, "type": "note_off",
                        "node_id": node_id, "channel": ch,
                        "pitch": inst.pitch, "velocity": 0, "value": 0.0,
                    })

    # --- Output-mixer gain automation ---
    # Automation tracks with target "output_gain:<N>" drive the output
    # mixer's gain_N parameter directly, bypassing the control_source
    # routing. Events carry a port_id so the C++ dispatcher delivers them
    # via set_param(port_id, value) on the "mixer" node.
    from ..core.curve_utils import interpolate_curve as _interp
    for auto_track in (state.automation_tracks if automation else []):
        target = (auto_track.target or '')
        if not target.startswith('output_gain:'):
            continue
        try:
            channel = int(target.split(':', 1)[1])
        except (ValueError, IndexError):
            continue
        port_id = f'gain_{channel}'
        for ap in state.automation_placements:
            if ap.track_id != auto_track.id:
                continue
            pattern = state.find_automation_pattern(ap.pattern_id)
            if not pattern or not pattern.points:
                continue
            curve_points = [(p.time, p.value, p.curve) for p in pattern.points]
            repeats = ap.repeats or 1
            for rep in range(repeats):
                offset = ap.time + rep * pattern.length
                num_samples = max(16, int(pattern.length * 16))
                for i in range(num_samples + 1):
                    t = (i / num_samples) * pattern.length if num_samples > 0 else 0.0
                    norm = _interp(curve_points, t, pattern.length, 0.0)
                    norm = max(0.0, min(1.0, norm))
                    scaled = pattern.min_value + norm * (pattern.max_value - pattern.min_value)
                    events.append({
                        "beat": offset + t, "type": "control",
                        "node_id": "mixer", "port_id": port_id,
                        "channel": 0, "pitch": 0, "velocity": 0,
                        "value": scaled,
                    })

    # --- Automation tracks ---
    # Iterate ControlSource nodes in the signal graph to find which automation
    # tracks are being used, then generate control events from their placements.
    if automation and state.signal_graph:
        from ..core.curve_utils import interpolate_curve
        
        for node in state.signal_graph.nodes:
            if node.node_type != 'control_source':
                continue
            
            # Get automation track ID from node params
            track_id = node.params.get('automation_track_id', 0)
            if track_id == 0:
                continue  # No track selected
            
            # Find the automation track
            auto_track = state.find_automation_track(track_id)
            if not auto_track:
                continue  # Track was deleted
            
            # Find all placements on this track
            for ap in state.automation_placements:
                if ap.track_id != track_id:
                    continue
                
                # Find the pattern
                pattern = state.find_automation_pattern(ap.pattern_id)
                if not pattern or not pattern.points:
                    continue
                
                # Generate control events from pattern
                repeats = ap.repeats or 1
                for rep in range(repeats):
                    offset = ap.time + rep * pattern.length
                    
                    # Convert points to tuples for interpolation
                    # Points are now stored normalized in [0, 1]
                    curve_points = [(p.time, p.value, p.curve) for p in pattern.points]
                    
                    # Dense sampling for smooth curves (16 samples per beat)
                    num_samples = max(16, int(pattern.length * 16))
                    for i in range(num_samples + 1):  # +1 to include endpoint
                        t = (i / num_samples) * pattern.length if num_samples > 0 else 0.0
                        
                        # Interpolate normalized value [0, 1]
                        # Default to 0.0 for normalized range
                        norm_value = interpolate_curve(curve_points, t, pattern.length, 0.0)
                        
                        # Clamp to [0, 1] just in case
                        norm_value = max(0.0, min(1.0, norm_value))
                        
                        # Scale to pattern's output range [min_value, max_value]
                        scaled_value = pattern.min_value + norm_value * (pattern.max_value - pattern.min_value)
                        
                        # Create control event with scaled value
                        events.append({
                            "beat": offset + t,
                            "type": "control",
                            "node_id": node.node_id,
                            "channel": 0,   # unused for control events
                            "pitch": 0,     # unused
                            "velocity": 0,  # unused
                            "value": scaled_value,  # scaled to [min_value, max_value]
                        })

    return events


# ---------------------------------------------------------------------------
# Previews: the selected pattern as one synthetic placement through the
# same builder, so a preview plays what the arrangement would play.
# ---------------------------------------------------------------------------

def pattern_preview_events(state):
    """Events for previewing the selected melodic pattern on the selected
    track (once, from beat 0), or None if there's nothing to preview.
    Mute/solo are ignored (you asked to hear it); automation is left out."""
    from ..state import Placement
    pat = state.find_pattern(state.sel_pat)
    if not pat or not pat.notes:
        return None
    t = state.find_track(state.sel_trk)
    if not t:
        return []                 # no track = no instrument to play it on
    pl = Placement(id=-1, track_id=t.id, pattern_id=pat.id, time=0, repeats=1,
                   target_key=pat.key)          # untransposed
    return server_events(state, only=('track', t.id), placements=[pl],
                         beat_placements=[], automation=False)


def beat_pattern_preview_events(state):
    """Events for previewing the selected beat pattern through the first
    beat track's routing, or None if there's nothing to preview."""
    from ..state import BeatPlacement
    pat = state.find_beat_pattern(state.sel_beat_pat)
    if not pat or not pat.grid:
        return None
    bt = next(iter(state.beat_tracks), None)
    if not bt:
        return []
    bp = BeatPlacement(id=-1, track_id=bt.id, pattern_id=pat.id, time=0, repeats=1)
    return server_events(state, only=('beat', bt.id), placements=[],
                         beat_placements=[bp], automation=False)


# ---------------------------------------------------------------------------
# Pure-Python fallback engine: same events, as SchedEvents (no node routing;
# control / pan events have no consumer there).
# ---------------------------------------------------------------------------

_SCHED_TYPES = {"note_on": 0, "note_off": 1, "program": 2, "volume": 3,
                "note_tune": 6, "note_attr": 7}


def sched_events(state) -> list:
    out = []
    for e in server_events(state):
        et = _SCHED_TYPES.get(e["type"])
        if et is None:
            continue
        out.append(SchedEvent(beat=e["beat"], event_type=et, channel=e["channel"],
                              pitch=e["pitch"], velocity=e["velocity"],
                              value=float(e.get("value", 0.0)),
                              attr=e.get("port_id", "") if et == 7 else ""))
    # by beat, then: note-offs, tune/bend/prog/vol/attr, note-ons
    order = {1: 0, 0: 2}
    out.sort(key=lambda ev: (ev.beat, order.get(ev.event_type, 1)))
    return out


# ---------------------------------------------------------------------------
# MIDI export: an arrangement dict for core.midi.create_midi, from the same
# placement resolution. The MIDI file is the score: muted / un-soloed tracks
# are kept (as before); expression lanes and automation curves have no MIDI
# form here and are not exported.
# ---------------------------------------------------------------------------

def midi_arrangement(state) -> dict:
    melodic = {t.id: {'name': t.name, 'channel': t.channel, 'bank': t.bank,
                      'program': t.program, 'volume': t.volume, 'pan': t.pan,
                      'placements': []} for t in state.tracks}
    for pl, t, notes, pat_length, pmap in resolved_placements(state):
        nds = []
        for n in notes:
            nd = n.to_dict()
            nd['pitch'] = pmap(n.pitch)
            nds.append(nd)
        melodic[t.id]['placements'].append({
            'pattern': {'notes': nds, 'length': pat_length},
            'time': pl.time,
            'transpose': 0,   # already applied per note (pmap)
            'repeats': pl.repeats or 1,
        })

    beat_tracks = []
    for inst in state.beat_kit:
        placements = []
        for bp in state.beat_placements:
            bt = state.find_beat_track(bp.track_id)
            pat = state.find_beat_pattern(bp.pattern_id) if bt else None
            grid = pat.grid.get(inst.id) if pat else None
            if not grid:
                continue
            hits = beat_hits(pat, grid, bt.volume)
            if not hits:
                continue
            placements.append({
                'pattern': {'notes': [{'pitch': inst.pitch, 'velocity': v,
                                       'start': st, 'duration': d}
                                      for st, d, v in hits],
                            'length': pat.length},
                'time': bp.time,
                'transpose': 0,
                'repeats': bp.repeats or 1,
            })
        if placements:
            beat_tracks.append({
                'name': inst.name, 'channel': inst.channel,
                'bank': inst.bank, 'program': inst.program,
                'volume': 100, 'placements': placements,
            })

    return {'bpm': state.bpm, 'tsNum': state.ts_num, 'tsDen': state.ts_den,
            'tracks': [melodic[t.id] for t in state.tracks] + beat_tracks}
