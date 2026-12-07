"""Playback helpers — note preview, pattern preview, loop management.

Functions here take engine/player/state as explicit arguments.
QTimer-based playhead animation stays in app.py since it's UI wiring.
"""

import threading

from ..state import Track
from ..core.midi import create_midi
from ..core.audio import (
    render_fluidsynth, render_basic,
    generate_preview_tone, render_sample,
)
from .export import _get_sf2_path


def play_note(state, engine, player, pitch, velocity, track_id=None):
    """Play a single note preview, using track instrument if available."""
    channel = 0
    if track_id:
        t = state.find_track(track_id)
        if t:
            channel = t.channel

    # Use engine if available
    if engine:
        engine.play_single_note(pitch, velocity, channel, duration=0.5,
                                track_id=track_id)
        return

    # Legacy fallback
    bank, program = 0, 0
    if track_id:
        t = state.find_track(track_id)
        if t:
            bank, program = t.bank, t.program

    sf2_path = _get_sf2_path(state.sf2)
    if sf2_path:
        try:
            wav = render_sample(sf2_path, bank, program, pitch, velocity,
                                duration=0.5, channel=channel)
            if wav:
                player.play_async(wav)
                return
        except Exception:
            pass
    wav = generate_preview_tone(pitch, velocity, 0.3)
    player.play_async(wav)


def play_beat_hit(state, engine, player, inst_id):
    """Play a single beat instrument hit."""
    inst = state.find_beat_instrument(inst_id)
    if not inst:
        return

    # Use engine if available
    if engine:
        bt = next(iter(state.beat_tracks), None)
        if bt is not None:
            track_id = f"beat_inst_{inst.id}" if inst.split_routing else bt.id
            if inst.channel != 9:
                engine.set_channel_program(inst.channel, inst.bank, inst.program)
            engine.play_single_note(inst.pitch, inst.velocity,
                                    inst.channel, duration=0.5,
                                    track_id=track_id)
            return
        # No beat track yet (pattern being edited before placement) —
        # fall through to legacy path below.

    # Legacy fallback
    sf2_path = _get_sf2_path(state.sf2)
    if sf2_path:
        wav = render_sample(sf2_path, inst.bank, inst.program, inst.pitch,
                            inst.velocity, duration=0.5, channel=inst.channel)
        if wav:
            player.play_async(wav)
            return

    wav = generate_preview_tone(inst.pitch, inst.velocity, 0.3)
    player.play_async(wav)


def build_pattern_preview(state):
    """Build an arrangement dict for previewing the selected melodic pattern.
    
    Returns the arrangement dict, or None if nothing to preview.
    """
    pat = state.find_pattern(state.sel_pat)
    if not pat or not pat.notes:
        return None

    t = state.find_track(state.sel_trk)
    if not t:
        t = Track(id='preview', name='Preview', channel=0,
                  bank=0, program=0, volume=100)

    inst = {
        'name': t.name, 'channel': t.channel,
        'bank': t.bank, 'program': t.program,
        'volume': t.volume,
        'node_id': f"track_{t.id}",
    }

    notes = [{'pitch': n.pitch, 'start': n.start, 'duration': n.duration,
              'velocity': n.velocity,
              **({'bend': n.bend} if n.bend else {})} for n in pat.notes]

    tracks = [{
        **inst,
        'placements': [{
            'pattern': {'notes': notes, 'length': pat.length},
            'time': 0, 'transpose': 0, 'repeats': 1,
        }]
    }]

    # The engine renders these (playback's own builder on a synthetic
    # placement); 'tracks' above only feeds the no-engine fallback renderers.
    from ..core.schedule import pattern_preview_events
    return {'bpm': state.bpm, 'tsNum': state.ts_num,
            'tsDen': state.ts_den, 'tracks': tracks,
            'events': pattern_preview_events(state)}


def build_beat_pattern_preview(state):
    """Build an arrangement dict for previewing the selected beat pattern.
    
    Returns the arrangement dict, or None if nothing to preview.
    """
    pat = state.find_beat_pattern(state.sel_beat_pat)
    if not pat or not pat.grid:
        return None

    bt = next(iter(state.beat_tracks), None)
    tracks = []
    for inst in state.beat_kit:
        grid = pat.grid.get(inst.id)
        if not grid:
            continue
        notes = []
        for step_idx, vel in enumerate(grid):
            if vel > 0:
                step_pos = step_idx / pat.subdivision
                notes.append({
                    'pitch': inst.pitch,
                    'start': step_pos,
                    'duration': 0.25,
                    'velocity': vel,
                })
        if notes:
            node_id = (f"beat_inst_{inst.id}" if inst.split_routing
                       else (f"track_{bt.id}" if bt else "preview_track"))
            tracks.append({
                'name': inst.name, 'channel': inst.channel,
                'bank': inst.bank, 'program': inst.program,
                'volume': 100,
                'node_id': node_id,
                'placements': [{
                    'pattern': {'notes': notes, 'length': pat.length},
                    'time': 0, 'transpose': 0, 'repeats': 1,
                }]
            })

    if not tracks:
        return None

    from ..core.schedule import beat_pattern_preview_events
    return {'bpm': state.bpm, 'tsNum': state.ts_num,
            'tsDen': state.ts_den, 'tracks': tracks,
            'events': beat_pattern_preview_events(state)}


def render_and_play_arr(arr, sf2_path, player, engine=None):
    """Render an arrangement dict and play via player in a background thread.

    When an engine (BindingEngine) is supplied, the server's in-process
    FluidSynth renderer is used.  This preserves per-note pitch bends (via
    note_tune / fluid_synth_tune_notes) which the external fluidsynth
    subprocess cannot reproduce.  Falls back to the MIDI-export path when no
    engine is available.
    """
    def work():
        if engine is not None:
            wav = engine.render_arr_wav(arr)
            if wav:
                player.play_async(wav)
            return
        midi = create_midi(arr)
        wav = None
        if sf2_path:
            wav = render_fluidsynth(midi, sf2_path)
        if wav is None:
            wav = render_basic(arr)
        if wav:
            player.play_async(wav)

    threading.Thread(target=work, daemon=True).start()


def sync_loop_to_engine(state, engine):
    """Push current loop state to the engine."""
    if not engine:
        return
    if state.looping and state.loop_end is not None:
        ls = state.loop_start if state.loop_start is not None else 0.0
        engine.set_loop(ls, state.loop_end)
    else:
        engine.set_loop(None, None)


def compute_arrangement_length(state):
    """Compute the length in beats of the full arrangement.
    
    Wraps engine.compute_arrangement_length but falls back to manual
    calculation if engine module isn't available.
    """
    try:
        from ..core.engine import compute_arrangement_length as _cal
        return _cal(state)
    except ImportError:
        pass

    # Manual fallback
    max_beat = 0
    for pl in state.placements:
        pat = state.find_pattern(pl.pattern_id)
        if pat:
            max_beat = max(max_beat, pl.time + pat.length * (pl.repeats or 1))
    for bp in state.beat_placements:
        pat = state.find_beat_pattern(bp.pattern_id)
        if pat:
            max_beat = max(max_beat, bp.time + pat.length * (bp.repeats or 1))
    for ap in state.automation_placements:
        pat = state.find_automation_pattern(ap.pattern_id)
        if pat:
            max_beat = max(max_beat, ap.time + pat.length * (ap.repeats or 1))
    return max_beat
