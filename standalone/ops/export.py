"""Export operations — MIDI, WAV, MP3."""

import threading

from ..core.midi import create_midi
from ..core.audio import render_fluidsynth, render_basic, wav_to_mp3


def _get_sf2_path(sf2):
    """Extract path from SF2Info or dict."""
    if not sf2:
        return None
    if hasattr(sf2, 'path'):
        return sf2.path
    if isinstance(sf2, dict):
        return sf2.get('path')
    return None


def _build_tempo_map_for_midi(state):
    """Build a list of (beat, bpm) tuples from the tempo automation track.

    Returns None if no tempo track exists.
    """
    tempo_track = state.find_tempo_track()
    if not tempo_track:
        return None

    from ..core.curve_utils import interpolate_curve

    placements = sorted(
        [ap for ap in state.automation_placements if ap.track_id == tempo_track.id],
        key=lambda ap: ap.time
    )
    if not placements:
        return None

    points = [(0.0, float(state.bpm))]
    for ap in placements:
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
                norm = interpolate_curve(curve_points, t, pattern.length, 0.0)
                norm = max(0.0, min(1.0, norm))
                bpm = pattern.min_value + norm * (pattern.max_value - pattern.min_value)
                bpm = max(20.0, min(300.0, bpm))
                points.append((offset + t, round(bpm, 2)))
    return points


def export_midi(state):
    """Build arrangement and return MIDI bytes."""
    arr = state.build_arrangement()
    tempo_map = _build_tempo_map_for_midi(state)
    return create_midi(arr, tempo_map=tempo_map)


def export_musicxml(state):
    """Return MusicXML bytes for the arrangement."""
    from .export_musicxml import create_musicxml
    return create_musicxml(state)


ENGINE_FALLBACK_WARNING = (
    "The audio engine could not render this arrangement, so it was exported "
    "with the plain FluidSynth/basic renderer instead. The file will NOT "
    "sound like playback: graph synths, effects and expression are missing.")


def render_wav(state, engine=None, warnings=None):
    """Render arrangement to WAV bytes.

    Tries engine offline rendering first, then fluidsynth, then basic.
    Returns WAV bytes or None. If an engine was supplied but its render
    failed, a message is appended to ``warnings`` (when given) — the fallback
    renderers don't know about the signal graph, so the result differs from
    what the user hears.
    """
    arr = state.build_arrangement()
    midi = create_midi(arr)

    # Engine offline render (guarantees preview == export)
    if engine:
        wav = engine.render_offline_wav()
        if wav:
            return wav
        if warnings is not None:
            warnings.append(ENGINE_FALLBACK_WARNING)

    # Fluidsynth fallback
    sf2_path = _get_sf2_path(state.sf2)
    if sf2_path:
        wav = render_fluidsynth(midi, sf2_path)
        if wav:
            return wav

    # Basic synth fallback
    return render_basic(arr)


def render_mp3(state, engine=None, warnings=None):
    """Render arrangement to MP3 bytes, or None if ffmpeg unavailable."""
    wav = render_wav(state, engine, warnings)
    if wav is None:
        return None
    return wav_to_mp3(wav)


def stem_list(state):
    """Tracks that get a stem: currently audible (mute/solo respected) and
    with at least one placement. [(('track'|'beat', id), name), ...]"""
    any_solo = (any(t.solo for t in state.tracks) or
                any(bt.solo for bt in state.beat_tracks))
    out = []
    for t in state.tracks:
        if (not t.mute and (t.solo or not any_solo)
                and any(p.track_id == t.id for p in state.placements)):
            out.append((('track', t.id), t.name))
    for bt in state.beat_tracks:
        if (not bt.mute and (bt.solo or not any_solo)
                and any(p.track_id == bt.id for p in state.beat_placements)):
            out.append((('beat', bt.id), bt.name))
    return out


def _safe_filename(name):
    import re
    s = re.sub(r'[^A-Za-z0-9._ -]+', '_', name).strip(' .')
    return s or 'track'


def render_stems(state, engine, out_dir, fmt='wav', progress=None):
    """Write one file per audible track into ``out_dir`` (NN_name.wav/mp3),
    all the full arrangement length. Requires the graph engine (stems come
    from the real signal chain). Returns (written_paths, errors)."""
    import os
    if engine is None or not hasattr(engine, 'render_stems'):
        return [], ['Stem export needs the audio engine (graph) backend.']
    stems = stem_list(state)
    if not stems:
        return [], ['No audible tracks with placements to export.']
    wavs = engine.render_stems([s for s, _ in stems], progress=progress)
    written, errors = [], []
    os.makedirs(out_dir, exist_ok=True)
    for i, ((_, name), wav) in enumerate(zip(stems, wavs), start=1):
        if wav is None:
            errors.append(f'{name}: render failed')
            continue
        data, ext = wav, 'wav'
        if fmt == 'mp3':
            data = wav_to_mp3(wav)
            ext = 'mp3'
            if data is None:
                errors.append(f'{name}: ffmpeg not available for MP3')
                continue
        path = os.path.join(out_dir, f'{i:02d}_{_safe_filename(name)}.{ext}')
        with open(path, 'wb') as f:
            f.write(data)
        written.append(path)
    return written, errors


def render_and_play_async(state, player):
    """Render an arrangement dict and play it in a background thread.
    
    Used for pattern/beat previews. `player` is an AudioPlayer instance.
    """
    arr = state.build_arrangement()
    sf2_path = _get_sf2_path(state.sf2)

    def work():
        midi = create_midi(arr)
        wav = None
        if sf2_path:
            wav = render_fluidsynth(midi, sf2_path)
        if wav is None:
            wav = render_basic(arr)
        if wav:
            player.play_async(wav)

    threading.Thread(target=work, daemon=True).start()
