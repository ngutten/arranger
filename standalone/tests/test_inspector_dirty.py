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
    def counting():
        tp._body_calls += 1
        return orig()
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
