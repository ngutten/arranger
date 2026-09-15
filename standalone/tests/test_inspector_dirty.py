"""Inspector dirty-check: TrackPanel.refresh() must be a no-op when nothing it
DISPLAYS changed, and must rebuild when displayed data actually changes.

This guards the fix for the pervasive right-panel flicker — the inspector used
to tear down and rebuild every widget on every state.notify() (adding a note,
playback, …), which is what flickered.  Now refresh() gates on a signature of
the state it renders from.

Run: QT_QPA_PLATFORM=offscreen python -m pytest standalone/tests/test_inspector_dirty.py
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication  # noqa: E402

from standalone.state import AppState, Track, Pattern, Note, Placement  # noqa: E402
from standalone.ui.track_panel import TrackPanel  # noqa: E402


def _count_section_renders(tp):
    """Wrap each section renderer to count how many times it actually runs."""
    counts = {}
    for name in ('_render_track_settings', '_render_sf2_info',
                 '_render_placement_settings', '_render_beat_kit',
                 '_render_automation_tracks'):
        counts[name] = 0
        orig = getattr(tp, name)
        def make(n, o):
            def wrapped(*a, **k):
                counts[n] += 1
                return o(*a, **k)
            return wrapped
        setattr(tp, name, make(name, orig))
    return counts


class _StubApp:
    def __init__(self):
        self.state = AppState()
        self.sel_graph_node = None      # explicit: not in node-params mode

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _panel_with_selection():
    host = _StubApp()
    s = host.state
    t = Track(id=s.new_id(), name='Flute', channel=0, volume=100)
    s.tracks.append(t)
    pat = Pattern(id=s.new_id(), name='P', length=4.0,
                  notes=[Note(pitch=60, start=0.0, duration=1.0, velocity=100)],
                  color='#8af')
    s.patterns.append(pat)
    pl = Placement(id=s.new_id(), track_id=t.id, pattern_id=pat.id,
                   time=0.0, repeats=1)
    s.placements.append(pl)
    s.sel_trk = t.id
    s.sel_pl = pl.id
    tp = TrackPanel(None, host)
    # Count real rebuilds by wrapping the body.
    tp._body_calls = 0
    orig = tp._refresh_body
    def counting(*a, **k):
        tp._body_calls += 1
        return orig(*a, **k)
    tp._refresh_body = counting
    return tp, s, t, pat, pl


def test_unrelated_change_does_not_rebuild(qapp):
    tp, s, t, pat, pl = _panel_with_selection()
    tp.refresh()
    assert tp._body_calls == 1, "first refresh should build"
    # Adding a note changes nothing the inspector displays.
    pat.notes.append(Note(pitch=64, start=1.0, duration=1.0, velocity=90))
    tp.refresh()
    tp.refresh()
    assert tp._body_calls == 1, "inspector rebuilt on an unrelated (note) change"


def test_track_edit_rebuilds(qapp):
    tp, s, t, pat, pl = _panel_with_selection()
    tp.refresh()
    assert tp._body_calls == 1
    t.volume = 40                      # a field the Track Settings section shows
    tp.refresh()
    assert tp._body_calls == 2, "inspector did not rebuild on a displayed change"


def test_selection_change_rebuilds(qapp):
    tp, s, t, pat, pl = _panel_with_selection()
    tp.refresh()
    t2 = Track(id=s.new_id(), name='Drum', channel=9, volume=100)
    s.tracks.append(t2)
    s.sel_trk = t2.id
    tp.refresh()
    assert tp._body_calls == 2, "inspector did not rebuild on a selection change"


def test_add_placement_rebuilds_only_placement_section(qapp):
    """Per-section gating: selecting/adding a placement rebuilds ONLY the
    Placement section, not track settings / soundfont / kit / automation."""
    tp, s, t, pat, pl0 = _panel_with_selection()
    # start with no placement selected so adding one is a real pl change
    s.sel_pl = None
    tp.refresh(force=True)
    counts = _count_section_renders(tp)
    pl = Placement(id=s.new_id(), track_id=t.id, pattern_id=pat.id,
                   time=0.0, repeats=1)
    s.placements.append(pl)
    s.sel_pl = pl.id
    tp.refresh()
    assert counts['_render_placement_settings'] == 1, "placement section didn't rebuild"
    assert counts['_render_track_settings'] == 0, "track section rebuilt needlessly"
    assert counts['_render_beat_kit'] == 0, "beat kit rebuilt needlessly"
    assert counts['_render_automation_tracks'] == 0, "automation rebuilt needlessly"


def test_switching_placements_updates_in_place(qapp):
    """Selecting a different melodic placement (same structure) must UPDATE the
    existing widgets, not rebuild the section — that rebuild is the reflow that
    visibly reorders the panel on every placement change."""
    tp, s, t, pat, pl0 = _panel_with_selection()
    pl_a = Placement(id=s.new_id(), track_id=t.id, pattern_id=pat.id,
                     time=0.0, repeats=1, transpose=0)
    pl_b = Placement(id=s.new_id(), track_id=t.id, pattern_id=pat.id,
                     time=4.0, repeats=2, transpose=3)
    s.placements += [pl_a, pl_b]
    builds = {'n': 0}
    updates = {'n': 0}
    ob, ou = tp._build_placement_melodic, tp._update_placement_melodic
    tp._build_placement_melodic = lambda *a, **k: (builds.update(n=builds['n']+1), ob(*a, **k))[1]
    tp._update_placement_melodic = lambda *a, **k: (updates.update(n=updates['n']+1), ou(*a, **k))[1]
    s.sel_pl = pl_a.id
    tp.refresh()
    assert builds['n'] == 1, "first melodic placement should build the section once"
    # Switch to another melodic placement — same structure.
    s.sel_pl = pl_b.id
    tp.refresh()
    assert builds['n'] == 1, "switching placements rebuilt the section (should update in place)"
    assert updates['n'] >= 1, "switching placements did not update values"
    # The values now reflect pl_b.
    assert tp._pl_repeats_spin.value() == 2
    assert tp._pl_shift_spin.value() == 3


def test_switching_tracks_updates_in_place(qapp):
    """Selecting a different instrument track (same structure) must UPDATE the
    Track Settings widgets, not rebuild the section — that rebuild is the reflow
    behind the track-selection flicker."""
    tp, s, t, pat, pl0 = _panel_with_selection()
    t2 = Track(id=s.new_id(), name='Drum2', channel=1, volume=40)
    s.tracks.append(t2)
    builds = {'n': 0}
    ob = tp._build_track_instrument
    tp._build_track_instrument = lambda *a, **k: (builds.update(n=builds['n']+1), ob(*a, **k))[1]
    s.sel_trk = t.id
    tp.refresh()
    assert builds['n'] == 1, "first instrument track should build the section once"
    s.sel_trk = t2.id
    tp.refresh()
    assert builds['n'] == 1, "switching tracks rebuilt the section (should update in place)"
    assert tp._trk_name.text() == 'Drum2'
    assert tp._trk_vol.value() == 40


def test_force_rebuilds(qapp):
    tp, s, t, pat, pl = _panel_with_selection()
    tp.refresh()
    tp.refresh(force=True)
    assert tp._body_calls == 2, "force=True should rebuild regardless of signature"


if __name__ == "__main__":
    app = QApplication.instance() or QApplication([])
    test_unrelated_change_does_not_rebuild(app)
    test_track_edit_rebuilds(app)
    test_selection_change_rebuilds(app)
    test_force_rebuilds(app)
    print("OK: inspector dirty-check")
