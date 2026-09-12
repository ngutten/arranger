"""P0 safety net for the pattern expression-sidecar feature.

These tests establish the serialization baseline BEFORE any schema change and
must keep passing after the `expression` field is added to Pattern/Variation
(P1). They guard the two risks called out in design_docs/expression-sidecar.md:
old save files must keep loading, and rich states (patterns + variations +
placements) must round-trip unchanged.

Run: pytest standalone/tests/test_expression_compat.py
"""
import json
from standalone.state import (
    AppState, Track, Pattern, Note, Placement, Variation,
)


def _rich_state():
    s = AppState()
    s.bpm = 132.0
    t = Track(id=s.new_id(), name="Strings", channel=0)
    s.tracks.append(t)
    p = Pattern(
        id=s.new_id(), name="Motif", length=4.0,
        notes=[
            Note(pitch=60, start=0.0, duration=1.0, velocity=100,
                 bend=[[0.0, 1.5], [0.5, -0.5]]),
            Note(pitch=64, start=1.0, duration=1.0, velocity=80,
                 tags={'chord_root': {'quality': 'maj'}}),
        ],
        color="#123456", key="C", scale="major",
    )
    s.patterns.append(p)
    v = Variation(
        id=s.new_id(), name="Motif v2", parent_id=p.id, color="#654321",
        deletions=[p.notes[0].note_id],
    )
    s.variations.append(v)
    s.placements.append(Placement(
        id=s.new_id(), track_id=t.id, pattern_id=p.id, time=0.0, repeats=2))
    s.placements.append(Placement(
        id=s.new_id(), track_id=t.id, pattern_id=v.id, time=8.0,
        is_variation=True))
    return s, p, v


def test_rich_state_roundtrip():
    """Patterns + variations + placements survive a full JSON round-trip.

    This is the baseline P1 must not regress."""
    s, p, v = _rich_state()
    s2 = AppState()
    s2.load_json(s.to_json())
    assert s2.bpm == 132.0
    assert len(s2.patterns) == 1
    assert len(s2.variations) == 1
    assert len(s2.placements) == 2
    p2 = s2.patterns[0]
    assert len(p2.notes) == 2
    assert p2.notes[0].bend == [[0.0, 1.5], [0.5, -0.5]]
    assert p2.notes[1].tags == {'chord_root': {'quality': 'maj'}}
    v2 = s2.variations[0]
    assert v2.parent_id == p.id
    assert v2.deletions == [p.notes[0].note_id]
    assert any(pl.is_variation for pl in s2.placements)


def test_load_tolerates_missing_expression():
    """An 'old' save (no expression field anywhere) must load cleanly and yield
    empty/absent expression. Guards P1's additive-field change."""
    s, _, _ = _rich_state()
    d = json.loads(s.to_json())
    # Simulate a pre-feature file: strip any expression keys if present.
    for pd in d.get('patterns', []):
        pd.pop('expression', None)
    for vd in d.get('variations', []):
        vd.pop('expression', None)
    s2 = AppState()
    s2.load_json(json.dumps(d))
    assert len(s2.patterns) == 1
    assert len(s2.variations) == 1
    # After P1, Pattern/Variation should expose an (empty) expression mapping.
    p2 = s2.patterns[0]
    assert getattr(p2, 'expression', {}) == {}


def test_expression_roundtrip():
    """P1: expression lanes on Pattern and per-lane diffs on Variation survive a
    round-trip; empty expression is omitted from the serialized form."""
    s, p, v = _rich_state()
    p.expression = {
        "expression": {"kind": "curve", "points": [[0.0, 0.0], [2.0, 1.0], [4.0, 0.3]]},
        "coup": {"kind": "events", "events": [[0.5, 1.0], [1.25, 1.0], [2.0, 1.0]]},
    }
    v.expression = {"expression": {"gain": 1.4, "offset": 0.0, "shift": 0.25}}
    s2 = AppState()
    s2.load_json(s.to_json())
    p2 = s2.patterns[0]
    v2 = s2.variations[0]
    assert p2.expression["expression"]["points"] == [[0.0, 0.0], [2.0, 1.0], [4.0, 0.3]]
    assert p2.expression["coup"]["events"] == [[0.5, 1.0], [1.25, 1.0], [2.0, 1.0]]
    assert v2.expression["expression"]["gain"] == 1.4
    assert v2.expression["expression"]["shift"] == 0.25
    # Empty expression must not bloat the serialized form.
    empty = Pattern(id=1, name="e", length=1.0, notes=[], color="#000")
    assert 'expression' not in empty.to_dict()


def test_expression_load_isolation():
    """from_dict copies the expression dict (mutation isolation, like tags)."""
    src = {"expression": {"expression": {"kind": "curve", "points": [[0, 0]]}}}
    p = Pattern.from_dict({'id': 1, 'name': 'p', 'length': 1.0, 'notes': [],
                           'color': '#000', **src})
    p.expression.pop('expression')
    assert 'expression' in src['expression']  # input dict untouched
