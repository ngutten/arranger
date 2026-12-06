"""Undo covers every edit by default, including the signal graph.

Boots the real App offscreen: the old bugs lived in the seams (allow-listed
notify sources drifting out of date, graph edits never reaching undo, history
surviving New/Open), which a stub app can't exercise.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def app_window(tmp_path_factory):
    qapp = QApplication.instance() or QApplication([])
    import standalone.app as app_mod
    app_mod.AUTOSAVE_PATH = tmp_path_factory.mktemp("cfg") / "autosave.json"
    w = app_mod.App()
    yield w, qapp
    w.autosave_timer.stop()


def test_destructive_ops_are_undoable_without_eating_prior_edit(app_window):
    w, _ = app_window
    from standalone.ops import tracks as trk_ops
    st = w.state
    w._reset_undo()
    st.bpm = 111.0
    st.notify('ts')
    n = len(st.tracks)
    trk_ops.delete_track(st, st.tracks[0].id)   # notify('delete_track')
    assert len(st.tracks) == n - 1
    w.do_undo()
    assert len(st.tracks) == n
    assert st.bpm == 111.0   # the edit BEFORE the delete survives


def test_continuous_drag_is_one_step_and_selection_is_not_a_step(app_window):
    w, _ = app_window
    st = w.state
    w._reset_undo()
    st.master_gain = 1.0
    for i in range(10):
        st.master_gain = 1.0 + 0.01 * (i + 1)
        st.notify('master')
    st.sel_pat = st.patterns[0].id
    st.notify('sel_pat')
    w.do_undo()
    assert st.master_gain == 1.0
    assert not w.undo_stack.can_undo()


def test_graph_structure_and_knob_edits_undo(app_window):
    w, qapp = app_window
    from standalone.graph_editor.graph_model import GraphNode
    w.set_workspace('graph')
    qapp.processEvents()
    gw = w._graph_editor_window
    cv = gw._canvas
    w._reset_undo()
    n = len(w.state.signal_graph.nodes)

    w.state.signal_graph.add_node(
        GraphNode(node_type='sine', node_id='undo_t', x=0, y=0))
    gw._do_live_push()                       # what the debounce timer runs
    cv._on_node_param_changed('undo_t', 'gain', 0.3)
    cv._on_node_param_changed('undo_t', 'gain', 0.4)   # same drag

    w.do_undo()                               # knob drag -> default
    assert 'gain' not in w.state.signal_graph.get_node('undo_t').params
    w.do_undo()                               # node add
    assert len(w.state.signal_graph.nodes) == n
    assert cv.model is w.state.signal_graph
    w.do_redo()
    assert w.state.signal_graph.get_node('undo_t') is not None
    w.set_workspace('arrange')


def test_new_project_resets_history(app_window):
    w, _ = app_window
    w.state.bpm = 77.0
    w.state.notify('ts')
    assert w.undo_stack.can_undo()
    w.new_project(confirm=False)
    assert not w.undo_stack.can_undo()
    assert w.state._project_path is None   # Save must not hit the template
