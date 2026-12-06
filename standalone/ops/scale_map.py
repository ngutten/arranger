"""Scale-aware placement transposition.

A placement can transform its pattern's pitches in three composable ways,
applied in this order:

1. **Degree shift** (``Placement.degree_shift``, signed): move every note by
   N steps *of the pattern's scale*. +2 in C major turns C-E-G into E-G-B —
   a diatonic third up, i.e. a harmony line from the same pattern. Negative
   values go down.
2. **Mode remap** (``Placement.target_scale``; None = keep the pattern's
   scale): scale degree i of the pattern's scale becomes degree i of the
   target scale, in the same root. C major -> C minor turns E/A/B into
   Eb/Ab/Bb. Scales of different sizes (e.g. major -> pentatonic) can't map
   degree-for-degree, so the note snaps to the nearest target-scale tone
   (ties go down).
3. **Chromatic shift** — the existing key change + manual semitone transpose
   (``AppState.compute_transpose``).

Notes outside the pattern's scale keep their chromatic offset above the
scale tone just below them (so a C# in C major, degree-shifted +1, becomes
D#). Everything is a pure function of the note: deterministic, no guessing.
"""
from __future__ import annotations

from typing import Callable

from ..state import SCALES, note_pc


def _degree_of(pc_rel: int, intervals) -> tuple[int, int]:
    """(degree index, chromatic offset) of a pitch class relative to the root."""
    best = 0
    for i, iv in enumerate(intervals):
        if iv <= pc_rel:
            best = i
    return best, pc_rel - intervals[best]


def _snap_to_scale(pitch: int, root_pc: int, intervals) -> int:
    """Nearest pitch in the scale (ties resolve downward)."""
    pcs = {(root_pc + iv) % 12 for iv in intervals}
    for d in range(7):
        for cand in (pitch - d, pitch + d):
            if cand % 12 in pcs:
                return cand
    return pitch


def map_pitch(pitch: int, root: str, src_scale: str, degree_shift: int = 0,
              dst_scale: str | None = None) -> int:
    """Apply degree shift + mode remap to one pitch (no chromatic transpose)."""
    src = SCALES.get(src_scale, SCALES['major'])
    dst = SCALES.get(dst_scale, src) if dst_scale else src
    root_pc = note_pc(root)

    rel = pitch - root_pc
    octave, pc_rel = divmod(rel, 12)
    deg, chrom = _degree_of(pc_rel, src)

    n = len(src)
    absdeg = octave * n + deg + degree_shift
    o2, d2 = divmod(absdeg, n)

    if len(dst) == n:
        return root_pc + o2 * 12 + dst[d2] + chrom
    # Different-size scale: shift within the source scale, then conform.
    shifted = root_pc + o2 * 12 + src[d2] + chrom
    return _snap_to_scale(shifted, root_pc, dst)


def key_shift_dir(from_key: str, to_key: str, direction: str = 'up') -> int:
    """Semitone shift between keys. 'up' (legacy, 0..11), 'down' (-11..0) or
    'nearest' (-5..+6)."""
    up = (note_pc(to_key) - note_pc(from_key)) % 12
    if direction == 'down':
        return up - 12 if up else 0
    if direction == 'nearest':
        return up - 12 if up > 6 else up
    return up


def pitch_mapper(root: str, src_scale: str, degree_shift: int,
                 dst_scale: str | None, transpose: int) -> Callable[[int], int]:
    """Build pitch -> pitch for a placement. Plain addition when no modal
    transform is active (so existing placements are bit-for-bit unchanged)."""
    modal = bool(degree_shift) or (dst_scale and dst_scale != src_scale)
    if not modal:
        return lambda p: max(0, min(127, p + transpose))

    def f(p: int) -> int:
        return max(0, min(127, map_pitch(p, root, src_scale, degree_shift,
                                         dst_scale) + transpose))
    return f
