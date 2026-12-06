"""Control Source's automation-track dropdown is current whenever opened,
so wiring works whether the node or the automation track was created first."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402


def test_dropdown_lists_tracks_created_after_it():
    QApplication.instance() or QApplication([])
    from standalone.state import AppState, AutomationTrack
    from standalone.graph_editor.param_widgets import AutomationTrackCombo
    s = AppState()
    combo = AutomationTrackCombo.create(s, 0)          # node built first
    s.automation_tracks.append(AutomationTrack(id=7, name='Sweep'))
    combo.showPopup()
    combo.hidePopup()
    assert [combo.itemText(i) for i in range(combo.count())] == \
        ['(No automation track)', 'Sweep']
    combo.setCurrentIndex(1)
    s.automation_tracks.clear()                       # track deleted later
    combo.repopulate()
    assert combo.currentData() == 7 and 'missing' in combo.currentText()
