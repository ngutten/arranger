"""P5 — piano-roll expression-lane editor (ExpressionLaneWidget).

The Lane dropdown gains a '✦ Expression' entry; picking it swaps the bottom
velocity strip for a continuous curve editor bound to Pattern.expression[lane].
Left-click adds a breakpoint (grabbed for click-drag), drag moves it, right-click
deletes it, and each gesture persists once via state.notify('expression_edit') —
the source the P3 engine wire and the undo stack both key on.  In variation mode
the strip is read-only (per-variation expression transforms are a later phase).

These tests drive the widget's data path directly (no grid paint) through a stub
host, so they fail if add/delete, the single-notify-per-edit contract, the
variation read-only guard, or the lane visibility toggle regress.

Run: QT_QPA_PLATFORM=offscreen python -m pytest standalone/tests/test_expression_lane_ui.py
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402

from standalone.state import AppState, Track, Pattern, Note  # noqa: E402
import standalone.core.binding_engine  # noqa: F401,E402  (loads plugins → lane opts)
from standalone.ui.piano_roll import PianoRoll  # noqa: E402
from standalone.graph_editor import graph_model as gm  # noqa: E402
from standalone.graph_editor.graph_model import (  # noqa: E402
    GraphModel, GraphNode, GraphConnection)
import json  # noqa: E402
from standalone.arranger_engine import AudioServer, AudioEngineConfig  # noqa: E402


class _StubApp:
    """Minimal host: a real AppState + no-op callbacks for the toolbar wiring."""
    def __init__(self):
        self.state = AppState()

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module", autouse=True)
def _descriptors(qapp):
    """Populate graph_model's descriptor cache from the live engine, exactly as
    BindingEngine does at startup.  Contextual lane offering reads the render
    path's control PORTS, so a node's ports() must resolve to a real descriptor.
    Autouse so every lane test sees the same synth vocabulary the app does."""
    srv = AudioServer(AudioEngineConfig())
    resp = json.loads(srv.handle(json.dumps({"cmd": "list_registered_plugins"})))
    gm.set_plugin_descriptors(resp.get("plugins", []))


def _wire_synth(s, track, synth='builtin.bowed_string'):
    """Give ``track`` a signal-graph render path through ``synth`` so the piano
    roll's contextual lane gate resolves that synth's control ports.  Mirrors
    the real routing: track_source --MIDI--> instrument.events_in."""
    sg = s.signal_graph or GraphModel()
    src_id = f"track_{track.id}"
    inst_id = f"{synth.split('.')[-1]}_node"
    sg.add_node(GraphNode(node_type='track_source', node_id=src_id))
    sg.add_node(GraphNode(node_type=synth, node_id=inst_id))
    sg.connections.append(GraphConnection(
        from_node=src_id, from_port='events_out',
        to_node=inst_id, to_port='events_in'))
    s.signal_graph = sg
    return inst_id


def _make_roll(points, lane_data='expr:curve:expression', expression=None,
               synth='builtin.bowed_string'):
    host = _StubApp()
    s = host.state
    s.bpm = 120.0
    t = Track(id=s.new_id(), name='HG', channel=0)
    s.tracks.append(t)
    s.sel_trk = t.id
    # Route the track through a synth so the contextual lane gate offers that
    # synth's expression lanes even before any curve is drawn.  Tests that want
    # to exercise the *gate* itself pass synth=None (no expressive render path).
    if synth is not None:
        _wire_synth(s, t, synth)
    if expression is None:
        expression = {'expression': {'kind': 'curve', 'points': points}}
    pat = Pattern(id=s.new_id(), name='Drone', length=4.0,
                  notes=[Note(pitch=55, start=0.0, duration=4.0, velocity=100)],
                  color='#8a2be2', expression=expression)
    s.patterns.append(pat)
    s.sel_pat = pat.id
    s.sel_variation = None

    pr = PianoRoll(None, host)
    pr.resize(900, 500)
    pr.expr_widget.resize(820, 50)
    idx = pr.lane_cb.findData(lane_data)
    pr.lane_cb.setCurrentIndex(idx)
    pr._on_lane_change(idx)
    return pr, s, pat


def _points(pat):
    return (pat.expression.get('expression') or {}).get('points') or []


def _press(w, x, y, btn=Qt.LeftButton):
    w.mousePressEvent(QMouseEvent(QMouseEvent.Type.MouseButtonPress,
                                  QPoint(x, y), btn, btn, Qt.NoModifier))


def _release(w, x, y, btn=Qt.LeftButton):
    w.mouseReleaseEvent(QMouseEvent(QMouseEvent.Type.MouseButtonRelease,
                                    QPoint(x, y), btn, btn, Qt.NoModifier))


def test_dropdown_offers_expression_lane(qapp):
    pr, s, pat = _make_roll([[0.0, 0.2], [4.0, 0.8]])
    assert pr.lane_cb.findData('expr:curve:expression') >= 0
    assert pr._is_expr_lane()
    # Toggle: expression strip replaces the velocity strip.
    assert pr.expr_widget.isVisibleTo(pr)
    assert not pr.vel_widget.isVisibleTo(pr)


def test_lane_switch_toggles_strips(qapp):
    pr, s, pat = _make_roll([[0.0, 0.2], [4.0, 0.8]])
    vi = pr.lane_cb.findData('velocity')
    pr.lane_cb.setCurrentIndex(vi)
    pr._on_lane_change(vi)
    assert not pr._is_expr_lane()
    assert pr.vel_widget.isVisibleTo(pr)
    assert not pr.expr_widget.isVisibleTo(pr)


def test_click_adds_breakpoint_and_notifies_once(qapp):
    pr, s, pat = _make_roll([[0.0, 0.2], [4.0, 0.8]])
    fired = []
    s.on_change(lambda src: fired.append(src))
    ew = pr.expr_widget
    x = int(2.0 * pr.BW)
    _press(ew, x, 25)
    _release(ew, x, 25)
    pts = _points(pat)
    assert len(pts) == 3
    beats = [round(p[0], 3) for p in pts]
    assert beats == sorted(beats)  # kept sorted by beat
    assert 2.0 in beats
    assert fired == ['expression_edit']  # exactly one persist per add


def test_right_click_deletes_breakpoint(qapp):
    pr, s, pat = _make_roll([[0.0, 0.2], [2.0, 0.5], [4.0, 0.8]])
    ew = pr.expr_widget
    # Delete the middle point at its actual screen position.
    x = int(2.0 * pr.BW)
    y = ew._value_to_y(0.5)
    _press(ew, x, y, Qt.RightButton)
    beats = [round(p[0], 3) for p in _points(pat)]
    assert 2.0 not in beats
    assert len(beats) == 2


def test_variation_mode_is_read_only(qapp):
    pr, s, pat = _make_roll([[0.0, 0.2], [4.0, 0.8]])
    pr._is_variation_mode = lambda: True  # force variation mode
    before = len(_points(pat))
    ew = pr.expr_widget
    _press(ew, int(1.0 * pr.BW), 25)
    _release(ew, int(1.0 * pr.BW), 25)
    assert len(_points(pat)) == before  # no edit while a variation is open


def test_added_value_reflects_click_height(qapp):
    pr, s, pat = _make_roll([[0.0, 0.2], [4.0, 0.8]])
    ew = pr.expr_widget
    x = int(1.0 * pr.BW)
    y_top = ew._value_to_y(0.9)
    _press(ew, x, y_top)
    _release(ew, x, y_top)
    added = [p for p in _points(pat) if round(p[0], 3) == 1.0][0]
    assert added[1] == pytest.approx(0.9, abs=0.05)


def _events(pat):
    return (pat.expression.get('coup_trigger') or {}).get('events') or []


def test_coup_lane_offered_and_is_event_kind(qapp):
    pr, s, pat = _make_roll([], lane_data='expr:events:coup_trigger',
                            expression={})
    assert pr.lane_cb.findData('expr:events:coup_trigger') >= 0
    assert pr._is_expr_lane()
    assert pr._active_expr_kind == 'events'
    assert pr._active_expr_lane == 'coup_trigger'
    assert pr.expr_widget.isVisibleTo(pr)


def test_coup_click_adds_event_marker(qapp):
    pr, s, pat = _make_roll([], lane_data='expr:events:coup_trigger',
                            expression={})
    fired = []
    s.on_change(lambda src: fired.append(src))
    ew = pr.expr_widget
    x = int(2.0 * pr.BW)
    _press(ew, x, 20)
    _release(ew, x, 20)
    evs = _events(pat)
    assert len(evs) == 1
    assert round(evs[0][0], 3) == 2.0
    assert evs[0][1] > 0.0                       # a positive strength
    assert pat.expression['coup_trigger']['kind'] == 'events'
    assert fired == ['expression_edit']


def test_coup_right_click_deletes_marker(qapp):
    pr, s, pat = _make_roll(
        [], lane_data='expr:events:coup_trigger',
        expression={'coup_trigger': {'kind': 'events',
                                     'events': [[1.0, 0.8], [3.0, 0.6]]}})
    ew = pr.expr_widget
    _press(ew, int(1.0 * pr.BW), ew._value_to_y(0.8), Qt.RightButton)
    beats = [round(e[0], 3) for e in _events(pat)]
    assert 1.0 not in beats and len(beats) == 1


def test_curve_and_coup_lanes_coexist_on_one_pattern(qapp):
    pr, s, pat = _make_roll(
        [], lane_data='expr:events:coup_trigger',
        expression={'expression': {'kind': 'curve', 'points': [[0.0, 0.3], [4.0, 0.9]]}})
    # Adding a coup must not disturb the existing continuous wheel curve.
    ew = pr.expr_widget
    _press(ew, int(2.0 * pr.BW), 20)
    _release(ew, int(2.0 * pr.BW), 20)
    assert len(_events(pat)) == 1
    assert pat.expression['expression']['points'] == [[0.0, 0.3], [4.0, 0.9]]


def test_tier2_lane_offered_with_range_spinboxes(qapp):
    pr, s, pat = _make_roll([], lane_data='expr:curve:bow_position',
                            expression={})
    assert pr.lane_cb.findData('expr:curve:bow_position') >= 0
    assert pr._ranged_expr_active()
    # default range comes from the registry
    assert pr._active_expr_range == (0.11, 0.20)
    assert pr.expr_min_sb.isVisibleTo(pr) and pr.expr_max_sb.isVisibleTo(pr)
    assert pr.expr_min_sb.value() == pytest.approx(0.11, abs=1e-6)
    assert pr.expr_max_sb.value() == pytest.approx(0.20, abs=1e-6)


def test_tier2_expression_lane_has_no_range_ui(qapp):
    pr, s, pat = _make_roll([[0.0, 0.5]], lane_data='expr:curve:expression')
    assert not pr._ranged_expr_active()
    assert not pr.expr_min_sb.isVisibleTo(pr)


def test_tier2_added_point_stores_range_on_lane(qapp):
    pr, s, pat = _make_roll([], lane_data='expr:curve:bow_position',
                            expression={})
    ew = pr.expr_widget
    x = int(2.0 * pr.BW)
    _press(ew, x, 20)
    _release(ew, x, 20)
    lane = pat.expression['bow_position']
    assert lane['kind'] == 'curve'
    assert lane['min'] == pytest.approx(0.11, abs=1e-6)
    assert lane['max'] == pytest.approx(0.20, abs=1e-6)
    assert len(lane['points']) == 1


def test_tier2_range_spinbox_updates_existing_lane(qapp):
    pr, s, pat = _make_roll(
        [], lane_data='expr:curve:bow_position',
        expression={'bow_position': {'kind': 'curve', 'min': 0.11, 'max': 0.20,
                                     'points': [[0.0, 0.5]]}})
    # switching to the lane should load its stored range
    assert pr._active_expr_range == (0.11, 0.20)
    fired = []
    s.on_change(lambda src: fired.append(src))
    pr.expr_max_sb.setValue(0.30)
    assert pat.expression['bow_position']['max'] == pytest.approx(0.30, abs=1e-6)
    assert 'expression_edit' in fired


def _make_variation_roll(lane_data='expr:curve:expression',
                         expression=None):
    from standalone.ops.variations import create_variation
    if expression is None:
        expression = {'expression': {'kind': 'curve',
                                     'points': [[0.0, 0.3], [4.0, 0.9]]}}
    pr, s, pat = _make_roll([], lane_data=lane_data, expression=expression)
    var = create_variation(s, pat.id)
    s.sel_variation = var.id
    pr.refresh()
    # reselect the lane so the toolbar picks variation mode
    idx = pr.lane_cb.findData(lane_data)
    pr.lane_cb.setCurrentIndex(idx)
    pr._on_lane_change(idx)
    return pr, s, pat, var


def test_variation_shows_transform_controls_not_range(qapp):
    pr, s, pat, var = _make_variation_roll('expr:curve:bow_position',
        expression={'bow_position': {'kind': 'curve', 'min': 0.11, 'max': 0.20,
                                     'points': [[0.0, 0.5]]}})
    assert pr._is_variation_mode()
    # transform spinboxes shown, min/max hidden
    assert pr.expr_gain_sb.isVisibleTo(pr)
    assert pr.expr_shift_sb.isVisibleTo(pr)
    assert not pr.expr_min_sb.isVisibleTo(pr)
    # identity defaults
    assert pr.expr_gain_sb.value() == pytest.approx(1.0)
    assert pr.expr_shift_sb.value() == pytest.approx(0.0)


def test_variation_transform_spinbox_writes_diff(qapp):
    pr, s, pat, var = _make_variation_roll()
    fired = []
    s.on_change(lambda src: fired.append(src))
    pr.expr_gain_sb.setValue(1.5)
    assert var.expression.get('expression', {}).get('gain') == pytest.approx(1.5)
    assert 'expression_edit' in fired
    # editing points is disabled in variation mode (transform-only)
    ew = pr.expr_widget
    n_before = len(pat.expression['expression']['points'])
    _press(ew, int(2.0 * pr.BW), 20)
    _release(ew, int(2.0 * pr.BW), 20)
    assert len(pat.expression['expression']['points']) == n_before


def test_variation_identity_transform_is_dropped(qapp):
    pr, s, pat, var = _make_variation_roll()
    pr.expr_gain_sb.setValue(1.5)
    assert 'expression' in var.expression
    pr.expr_gain_sb.setValue(1.0)  # back to identity
    assert 'expression' not in var.expression  # clean inherit again


def test_variation_velocity_scalar_ui(qapp):
    pr, s, pat, var = _make_variation_roll()
    # velocity scalar spinboxes are shown in variation mode (any lane)
    assert pr.var_vel_gain_sb.isVisibleTo(pr)
    assert pr.var_vel_off_sb.isVisibleTo(pr)
    assert pr.var_vel_gain_sb.value() == pytest.approx(1.0)
    fired = []
    s.on_change(lambda src: fired.append(src))
    pr.var_vel_gain_sb.setValue(1.2)
    pr.var_vel_off_sb.setValue(10.0)
    assert var.vel_gain == pytest.approx(1.2)
    assert var.vel_offset == pytest.approx(10.0)
    assert 'note_edit' in fired


def test_variation_velocity_hidden_on_base_pattern(qapp):
    pr, s, pat = _make_roll([[0.0, 0.5]], lane_data='expr:curve:expression')
    assert not pr._is_variation_mode()
    assert not pr.var_vel_gain_sb.isVisibleTo(pr)


# --------------------------------------------------------------------------
# Contextual lane offering — a synth-specific lane appears only when the
# preview render path declares its control port, OR the pattern already
# carries content in it.  New plugin-specific lanes get this for free.
# --------------------------------------------------------------------------

def test_hg_lanes_hidden_when_render_path_is_non_expressive(qapp):
    """A fluidsynth render path declares no control ports, so the hurdy-gurdy
    lanes (bow_position/brightness/coup, and the universal expression) are not
    offered — the reported bug (HG lanes cluttering every synth) is fixed."""
    pr, s, pat = _make_roll([], expression={}, synth='builtin.fluidsynth')
    assert pr.lane_cb.findData('velocity') >= 0            # always present
    for missing in ('expr:curve:expression', 'expr:events:coup_trigger',
                    'expr:curve:bow_position', 'expr:curve:brightness',
                    'expr:curve:vibrato_depth', 'expr:curve:bow_force'):
        assert pr.lane_cb.findData(missing) < 0, missing


def test_hg_lanes_shown_when_render_path_is_bowed_string(qapp):
    """The bowed_string render path declares all of them, so every lane shows
    even before any curve is drawn."""
    pr, s, pat = _make_roll([], expression={}, synth='builtin.bowed_string')
    for present in ('expr:curve:expression', 'expr:events:coup_trigger',
                    'expr:curve:bow_position', 'expr:curve:brightness',
                    'expr:curve:vibrato_depth', 'expr:curve:bow_force'):
        assert pr.lane_cb.findData(present) >= 0, present


def test_wind_instrument_offers_only_its_own_lanes(qapp):
    """Generality: wind_instrument declares brightness + vibrato_depth but not
    bow_position/bow_force/coup — so it gets exactly those lanes, no HG-only
    ones.  This is the "plugin-specific lanes for other synths" path."""
    pr, s, pat = _make_roll([], expression={}, synth='builtin.wind_instrument')
    assert pr.lane_cb.findData('expr:curve:brightness') >= 0
    assert pr.lane_cb.findData('expr:curve:vibrato_depth') >= 0
    assert pr.lane_cb.findData('expr:curve:overblow') >= 0   # wind declares it
    assert pr.lane_cb.findData('expr:curve:bow_position') < 0
    assert pr.lane_cb.findData('expr:curve:bow_force') < 0
    assert pr.lane_cb.findData('expr:events:coup_trigger') < 0


def test_overblow_lane_hidden_on_non_wind_synth(qapp):
    """Overblow is wind-specific: the bowed_string render path doesn't declare
    an 'overblow' control port, so the lane isn't offered there."""
    pr, s, pat = _make_roll([], expression={}, synth='builtin.bowed_string')
    assert pr.lane_cb.findData('expr:curve:overblow') < 0


def test_lane_with_content_shown_despite_unsupported_render_path(qapp):
    """A lane that already carries content is always offered, so a pattern
    authored on a hurdy-gurdy and later routed to a non-expressive synth never
    loses access to its drawn data."""
    pr, s, pat = _make_roll(
        [], expression={'bow_position': {'kind': 'curve', 'min': 0.11,
                                         'max': 0.20, 'points': [[0.0, 0.5]]}},
        synth='builtin.fluidsynth')
    # bow_position has content → offered; brightness (empty, unsupported) → not.
    assert pr.lane_cb.findData('expr:curve:bow_position') >= 0
    assert pr.lane_cb.findData('expr:curve:brightness') < 0


def test_lane_set_re_derives_on_synth_swap(qapp):
    """The dropdown rebuild signature folds in the render-path ports, so
    swapping the track's synth re-offers the right lanes on the next refresh."""
    pr, s, pat = _make_roll([], expression={}, synth='builtin.fluidsynth')
    assert pr.lane_cb.findData('expr:curve:bow_position') < 0
    # Repoint the track at a bowed_string render path and refresh.
    s.signal_graph = None
    _wire_synth(s, s.find_track(s.sel_trk), 'builtin.bowed_string')
    pr.refresh()
    assert pr.lane_cb.findData('expr:curve:bow_position') >= 0


if __name__ == "__main__":
    app = QApplication.instance() or QApplication([])
    test_dropdown_offers_expression_lane(app)
    test_lane_switch_toggles_strips(app)
    test_click_adds_breakpoint_and_notifies_once(app)
    test_right_click_deletes_breakpoint(app)
    test_variation_mode_is_read_only(app)
    test_added_value_reflects_click_height(app)
    test_coup_lane_offered_and_is_event_kind(app)
    test_coup_click_adds_event_marker(app)
    test_coup_right_click_deletes_marker(app)
    test_curve_and_coup_lanes_coexist_on_one_pattern(app)
    print("OK: expression-lane UI behaviour")
