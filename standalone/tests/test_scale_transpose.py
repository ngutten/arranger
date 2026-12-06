"""Scale-aware placement transposition (degree shift, mode remap, key dir)."""
import json

from standalone.state import AppState, Track, Pattern, Note, Placement
from standalone.ops.scale_map import map_pitch, key_shift_dir


def test_degree_shift_up_and_down_in_key():
    # C major: +2 steps = diatonic third up; -2 = third down.
    assert [map_pitch(p, 'C', 'major', 2) for p in (60, 64, 67, 71)] == [64, 67, 71, 74]
    assert [map_pitch(p, 'C', 'major', -2) for p in (60, 64, 67)] == [57, 60, 64]
    # Out-of-scale note keeps its offset above the scale tone below it.
    assert map_pitch(61, 'C', 'major', 1) == 63          # C# -> D#
    # Other roots: D major, +1 step from F# (66) is G (67).
    assert map_pitch(66, 'D', 'major', 1) == 67


def test_mode_remap_same_root():
    up = {p: map_pitch(p, 'C', 'major', 0, 'minor') for p in (60, 62, 64, 65, 67, 69, 71)}
    assert up == {60: 60, 62: 62, 64: 63, 65: 65, 67: 67, 69: 68, 71: 70}
    # Different-size scale: conform to nearest tone (ties downward).
    assert map_pitch(65, 'C', 'major', 0, 'pentatonic') == 64   # F -> E
    assert map_pitch(71, 'C', 'major', 0, 'pentatonic') == 72   # B -> C


def test_key_direction():
    assert key_shift_dir('C', 'B', 'up') == 11
    assert key_shift_dir('C', 'B', 'down') == -1
    assert key_shift_dir('C', 'B', 'nearest') == -1
    assert key_shift_dir('C', 'F', 'nearest') == 5
    assert key_shift_dir('C', 'F#', 'nearest') == 6
    assert key_shift_dir('C', 'C', 'down') == 0


def _song(**pl_kw):
    s = AppState()
    s.tracks.append(Track(id=1, name='t'))
    s.patterns.append(Pattern(id=2, name='p', length=4, color='#fff',
                              key='C', scale='minor',
                              notes=[Note(60, 0, 1, note_id=10),
                                     Note(63, 1, 1, note_id=11)]))
    s.placements.append(Placement(id=3, track_id=1, pattern_id=2, **pl_kw))
    return s


def _sched_pitches(s):
    from standalone.core.binding_engine import _build_server_schedule
    return sorted(e['pitch'] for e in _build_server_schedule(s)
                  if e.get('type') == 'note_on')


def test_schedule_uses_degree_shift_and_old_files_unchanged():
    # C minor pattern, +2 steps: C->Eb (63), Eb->G (67).
    assert _sched_pitches(_song(degree_shift=2)) == [63, 67]
    # A v3 project stored targetScale='major' on a MINOR pattern but never
    # used it; loading must not start remapping old songs.
    s = _song()
    d = json.loads(s.to_json())
    d['v'] = 3
    d['placements'][0]['targetScale'] = 'major'
    s2 = AppState()
    s2.load_json(json.dumps(d))
    assert s2.placements[0].target_scale is None
    assert _sched_pitches(s2) == [60, 63]
    # Round-trip of the new fields.
    s3 = _song(degree_shift=-1, key_dir='nearest', target_scale='dorian')
    s4 = AppState()
    s4.load_json(s3.to_json())
    pl = s4.placements[0]
    assert (pl.degree_shift, pl.key_dir, pl.target_scale) == (-1, 'nearest', 'dorian')


def test_musicxml_includes_variation_placements():
    from standalone.ops.variations import create_variation
    from standalone.ops.export import export_musicxml
    s = _song()
    var = create_variation(s, 2)
    s.placements.append(Placement(id=s.new_id(), track_id=1, pattern_id=var.id,
                                  time=4, is_variation=True, degree_shift=1))
    xml = export_musicxml(s).decode() if isinstance(export_musicxml(s), bytes) \
        else export_musicxml(s)
    # Varied copy shifted +1 step in C minor: C->D, Eb->F.
    assert xml.count('<note') >= 4
    assert '<step>F</step>' in xml
