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
