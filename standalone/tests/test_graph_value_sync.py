"""Knob values sync by set_param; only structural graph changes rebuild.

Before: mark_dirty hashed the whole set_graph payload including knob values,
so a knob tweak followed by ANY edit during playback rebuilt every plugin
(cut voices, lost tails, model reloads). See design_docs/graph-live-editing.md P1.
"""
import array
import base64

from standalone.state import AppState, Track, Pattern, Note, Placement


def _engine_with_graph():
    from standalone.core.binding_engine import BindingEngine
    from standalone.graph_editor import GraphModel
    s = AppState()
    s.master_limiter = False
    s.tracks.append(Track(id=1, name='t'))
    s.patterns.append(Pattern(id=2, name='p', length=4, color='#fff',
                              notes=[Note(69, 0, 2, velocity=110)]))
    s.placements.append(Placement(id=3, track_id=1, pattern_id=2))
    e = BindingEngine(s)
    s.signal_graph = GraphModel.make_default(s, '')
    synth = next(n for n in s.signal_graph.nodes if n.node_type == 'sine')
    e.mark_dirty()
    return s, e, synth


def _peak(e):
    e.mark_dirty()
    resp = e._send({"cmd": "render", "format": "raw_f32"})
    a = array.array("f")
    a.frombytes(base64.b64decode(resp["data"]))
    return max((abs(x) for x in a), default=0.0)


def test_value_change_does_not_rebuild_but_structure_does():
    s, e, synth = _engine_with_graph()
    n0 = e._graph_rebuilds
    synth.params['gain'] = 0.4            # knob value (control port)
    e.mark_dirty()
    s.bpm = 97.0                          # tempo edit
    e.mark_dirty()
    synth.x += 50                          # layout only
    e.mark_dirty()
    assert e._graph_rebuilds == n0
    from standalone.graph_editor.graph_model import GraphNode
    s.signal_graph.add_node(GraphNode(node_type='sine', node_id='extra', x=0, y=0))
    e.mark_dirty()                          # new node = structure
    assert e._graph_rebuilds == n0 + 1


def test_value_reaches_engine_without_rebuild():
    # gain=0 must silence the render: proves the set_param diff path (not a
    # rebuild) is what carries the value, and that export sees it.
    s, e, synth = _engine_with_graph()
    loud = _peak(e)
    n0 = e._graph_rebuilds
    synth.params['gain'] = 0.0
    quiet = _peak(e)
    assert e._graph_rebuilds == n0
    assert loud > 0.01 and quiet < 1e-6
    del synth.params['gain']               # back to default (e.g. undo)
    assert _peak(e) > 0.01
    assert e._graph_rebuilds == n0
