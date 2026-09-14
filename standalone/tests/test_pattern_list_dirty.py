"""Pattern-list dirty-check: PatternList.refresh() rebuilds its item widgets, so
it must skip when nothing it DISPLAYS changed (adding/editing notes mutates
Pattern.notes, which the list does not show) and rebuild on displayed changes
(rename, add pattern, selection, expand/collapse).

Part of the editor-side flicker fix.  Run:
    QT_QPA_PLATFORM=offscreen python -m pytest standalone/tests/test_pattern_list_dirty.py
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication  # noqa: E402

from standalone.state import AppState, Track, Pattern, Note  # noqa: E402
from standalone.ui.pattern_list import PatternList  # noqa: E402


class _StubApp:
    def __init__(self):
        self.state = AppState()

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _list_with_pattern():
    host = _StubApp()
    s = host.state
    pat = Pattern(id=s.new_id(), name='P', length=4.0,
                  notes=[Note(pitch=60, start=0.0, duration=1.0, velocity=100)],
                  color='#8af')
    s.patterns.append(pat)
    s.sel_pat = pat.id
    pl = PatternList(None, host)
    pl._render_calls = 0
    orig = pl._render_patterns
    def counting():
        pl._render_calls += 1
        return orig()
    pl._render_patterns = counting
    return pl, s, pat


def test_add_note_does_not_rebuild_list(qapp):
    pl, s, pat = _list_with_pattern()
    pl.refresh()
    assert pl._render_calls == 1
    # Adding a note within the pattern length shows nowhere in the list.
    pat.notes.append(Note(pitch=64, start=1.0, duration=1.0, velocity=90))
    pl.refresh()
    pl.refresh()
    assert pl._render_calls == 1, "pattern list rebuilt on a note edit"


def test_rename_rebuilds_list(qapp):
    pl, s, pat = _list_with_pattern()
    pl.refresh()
    pat.name = 'Renamed'
    pl.refresh()
    assert pl._render_calls == 2, "pattern list did not rebuild on rename"


def test_add_pattern_rebuilds_list(qapp):
    pl, s, pat = _list_with_pattern()
    pl.refresh()
    s.patterns.append(Pattern(id=s.new_id(), name='Q', length=4.0, notes=[],
                              color='#f8a'))
    pl.refresh()
    assert pl._render_calls == 2, "pattern list did not rebuild on new pattern"


if __name__ == "__main__":
    app = QApplication.instance() or QApplication([])
    test_add_note_does_not_rebuild_list(app)
    test_rename_rebuilds_list(app)
    test_add_pattern_rebuilds_list(app)
    print("OK: pattern-list dirty-check")
