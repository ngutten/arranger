"""Standard expression-lane vocabulary — the continuous sibling of NoteAttr.

The pattern expression sidecar (see design_docs/expression-sidecar.md) carries
named lanes that drive instrument controls.  Two are special-cased in the UI:
the Tier-1 universal ``expression`` lane (the primary continuous control, 0..1)
and the discrete ``coup`` event lane.  This module is the **Tier-2 secondary
vocab**: named continuous lanes that map to a synth control PORT, each with a
sensible default value range so a normalised 0..1 curve sweeps the musically
useful span rather than the port's full technical range.

Binding is by name (P3 wire): the lane key == the control port id it drives, so
a lane a target synth doesn't declare is a silent no-op (patterns stay portable).
The per-lane range is stored on the lane dict (``min``/``max``) and is editable;
this registry only supplies the DEFAULT range when a lane is first created.
"""

# key == synth control port id.  (min, max) = default musical range the 0..1
# curve is scaled into at emit time.
STANDARD_CURVE_LANES = [
    {'key': 'bow_position',  'display': 'Bow Position',  'min': 0.11, 'max': 0.20},
    {'key': 'brightness',    'display': 'Brightness',    'min': 0.0,  'max': 1.0},
    {'key': 'vibrato_depth', 'display': 'Vibrato Depth', 'min': 0.0,  'max': 0.30},
    {'key': 'bow_force',     'display': 'Bow Force',     'min': 0.30, 'max': 1.0},
    # Wind-instrument overblow: a continuous air-speed gesture; sweeping the
    # curve past ~0.5 cracks the note into the upper register.  Full 0..1 span.
    {'key': 'overblow',      'display': 'Overblow',      'min': 0.0,  'max': 1.0},
]

_BY_KEY = {d['key']: d for d in STANDARD_CURVE_LANES}


def default_range(key):
    """(min, max) default for a Tier-2 lane, or (0.0, 1.0) for anything else
    (e.g. the Tier-1 'expression' wheel, which is inherently 0..1)."""
    d = _BY_KEY.get(key)
    return (d['min'], d['max']) if d else (0.0, 1.0)


def is_ranged_lane(key):
    """True for Tier-2 lanes that expose an editable min/max range."""
    return key in _BY_KEY


def preview_control_ports(state):
    """Control-input port ids reachable on the pattern-preview render path.

    Preview (``ops.playback.build_pattern_preview``) plays the selected pattern
    on the selected track, so the synth(s) that would actually *consume* an
    expression lane are those downstream of ``track_<sel_trk>`` in the signal
    graph.  Binding is by name (a lane key == the control port id it drives), so
    this set is exactly the expression lanes that render path can hear — the
    piano-roll uses it to decide which lanes to offer contextually.

    Returns an empty set when nothing is resolvable (no graph, no track
    selected, or a walk/descriptor error); callers then fall back to showing
    only lanes that already carry content, so existing data is never hidden.
    """
    try:
        from .binding_engine import _instrument_nodes_for_track
        from ..graph_editor.graph_model import PortType
    except Exception:
        return set()
    sg = getattr(state, 'signal_graph', None)
    trk = getattr(state, 'sel_trk', None)
    if sg is None or trk is None:
        return set()
    ports = set()
    for nid in _instrument_nodes_for_track(state, trk):
        node = sg.get_node(nid)
        if node is None:
            continue
        try:
            pdefs = node.ports()
        except Exception:
            continue
        for p in pdefs:
            if p.ptype == PortType.CONTROL and not p.is_output:
                ports.add(p.port_id)
    return ports
