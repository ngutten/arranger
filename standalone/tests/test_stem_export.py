"""Stem export: one file per audible track, full length, through the real graph.

Parts are kept non-overlapping in time so the check is exact even through
the default graph's shared, saturating sine synth (tanh on the summed voices
— overlapping parts in one shared nonlinear synth can't sum exactly).
"""
import io
import os
import wave

import numpy as np

from standalone.state import AppState, Track, Pattern, Note, Placement
from standalone.ops import export as ex


def _pcm(b):
    w = wave.open(io.BytesIO(b))
    return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.int64)


def test_stems_align_sum_to_mix_and_respect_mute(tmp_path):
    from standalone.core.binding_engine import BindingEngine
    s = AppState()
    s.master_limiter = False          # keep the chain linear
    s.tracks += [Track(id=1, name='Lead/1', channel=0),
                 Track(id=2, name='Bass', channel=1),
                 Track(id=3, name='Muted', channel=2, mute=True)]
    s.patterns += [Pattern(id=10, name='a', length=4, color='#f00',
                           notes=[Note(72, 0, 1, velocity=90)]),
                   Pattern(id=11, name='b', length=4, color='#0f0',
                           notes=[Note(40, 0, 2, velocity=90)])]
    s.placements += [Placement(id=20, track_id=1, pattern_id=10, time=0),
                     Placement(id=21, track_id=2, pattern_id=11, time=8),
                     Placement(id=22, track_id=3, pattern_id=10, time=4)]
    e = BindingEngine(s)
    mix = _pcm(e.render_offline_wav())

    written, errors = ex.render_stems(s, e, str(tmp_path), 'wav')
    assert errors == []
    assert [os.path.basename(p) for p in written] == ['01_Lead_1.wav', '02_Bass.wav']
    stems = [_pcm(open(p, 'rb').read()) for p in written]
    assert all(len(x) == len(mix) for x in stems)      # line up in a DAW
    assert all(np.abs(x).max() > 500 for x in stems)   # each actually sounds
    assert np.abs(sum(stems) - mix).max() <= 2         # int16 rounding only
    # The full schedule is restored afterwards.
    assert np.array_equal(_pcm(e.render_offline_wav()), mix)
