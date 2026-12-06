"""Pattern selection is exclusive; right-click deletes every track kind."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def test_pattern_selection_slots_are_exclusive():
    from standalone.state import AppState
    s = AppState()
    s.sel_variation = 5
    s.sel_auto_pat = 9          # used to leave sel_variation set -> click
    assert (s.sel_pat, s.sel_variation, s.sel_beat_pat, s.sel_auto_pat) == \
        (None, None, None, 9)   # placed the VARIATION instead
    s.sel_pat = 3
    assert s.sel_auto_pat is None
    s.sel_beat_pat = None       # clearing one never clears the others
    assert s.sel_pat == 3


@pytest.fixture(scope="module")
def app_window(tmp_path_factory):
    QApplication.instance() or QApplication([])
    import standalone.app as app_mod
    app_mod.AUTOSAVE_PATH = tmp_path_factory.mktemp("cfg") / "autosave.json"
    w = app_mod.App()
    yield w
    w.autosave_timer.stop()


def test_right_click_label_deletes_automation_track(app_window):
    from standalone.state import AutomationTrack
    w = app_window
    s = w.state
    at = AutomationTrack(id=s.new_id(), name='Auto')
    s.automation_tracks.append(at)
    s.notify('automation_track_dialog')
    labels = w.arrangement.labels if hasattr(w.arrangement, 'labels') else None
    if labels is None:
        from standalone.ui.arrangement import TrackLabelsWidget
        labels = w.arrangement.findChild(TrackLabelsWidget)
    row = len(s.tracks) + len(s.beat_tracks)          # first automation row
    y = row * w.arrangement.TH + 5
    labels._on_track_click(y)
    assert s.sel_auto_trk == at.id
    labels._on_track_right_click(y)
    assert s.find_automation_track(at.id) is None
    w.do_undo()
    assert s.find_automation_track(at.id) is not None
