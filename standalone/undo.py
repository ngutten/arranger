"""Undo/redo system for the arranger.

Captures snapshots of AppState and allows undo/redo navigation.
"""

import copy
import json
from typing import Optional


class UndoStack:
    """Manages undo/redo history with snapshots."""
    
    def __init__(self, max_size: int = 100):
        self.max_size = max_size
        self.stack = []  # List of state snapshots
        self.pointer = -1  # Current position in stack (-1 = empty)
        
    def can_undo(self) -> bool:
        """Check if undo is available."""
        return self.pointer > 0
        
    def can_redo(self) -> bool:
        """Check if redo is available."""
        return self.pointer < len(self.stack) - 1
        
    def push(self, snapshot: dict):
        """Push a new snapshot onto the stack."""
        # Remove anything after current pointer (we branched)
        self.stack = self.stack[:self.pointer + 1]
        
        # Add new snapshot
        self.stack.append(snapshot)
        
        # Enforce max size
        if len(self.stack) > self.max_size:
            self.stack.pop(0)
        else:
            self.pointer += 1
            
    def undo(self) -> Optional[dict]:
        """Move back one step and return that snapshot."""
        if not self.can_undo():
            return None
        self.pointer -= 1
        return self.stack[self.pointer]
        
    def redo(self) -> Optional[dict]:
        """Move forward one step and return that snapshot."""
        if not self.can_redo():
            return None
        self.pointer += 1
        return self.stack[self.pointer]
        
    def clear(self):
        """Clear all history."""
        self.stack = []
        self.pointer = -1

    def top(self) -> Optional[dict]:
        """Snapshot at the current pointer (the state we'd return to)."""
        return self.stack[self.pointer] if self.pointer >= 0 else None

    def replace_top(self, snapshot: dict):
        """Overwrite the current entry (coalesces a continuous drag into one
        undo step). Also discards any redo branch, like push()."""
        if self.pointer < 0:
            self.push(snapshot)
            return
        self.stack = self.stack[:self.pointer + 1]
        self.stack[self.pointer] = snapshot


def capture_state(state) -> dict:
    """Capture a serializable snapshot of AppState.
    
    Only captures the parts we want to undo/redo:
    - patterns, tracks, placements, variations
    - beat_kit, beat_patterns, beat_tracks, beat_placements
    - automation_patterns, automation_tracks, automation_placements
    - bpm, snap, ts_num, ts_den
    - master section (gain / limiter / ceiling)
    - the signal graph (nodes, params, connections, layout)

    Does NOT capture:
    - selection state (sel_pat, sel_trk, etc.)
    - playback state (playing, playhead, etc.)
    - sf2 (too large, handled separately)
    """
    return {
        'bpm': state.bpm,
        'snap': state.snap,
        'ts_num': state.ts_num,
        'ts_den': state.ts_den,
        'patterns': copy.deepcopy([p.to_dict() for p in state.patterns]),
        'tracks': copy.deepcopy([t.to_dict() for t in state.tracks]),
        'placements': copy.deepcopy([p.to_dict() for p in state.placements]),
        'beat_kit': copy.deepcopy([i.to_dict() for i in state.beat_kit]),
        'beat_patterns': copy.deepcopy([p.to_dict() for p in state.beat_patterns]),
        'beat_tracks': copy.deepcopy([t.to_dict() for t in state.beat_tracks]),
        'beat_placements': copy.deepcopy([p.to_dict() for p in state.beat_placements]),
        'automation_patterns': copy.deepcopy([p.to_dict() for p in state.automation_patterns]),
        'automation_tracks': copy.deepcopy([t.to_dict() for t in state.automation_tracks]),
        'automation_placements': copy.deepcopy([p.to_dict() for p in state.automation_placements]),
        'variations': copy.deepcopy([v.to_dict() for v in state.variations]),
        '_next_id': state._next_id,
        'master': {'gain': state.master_gain,
                   'limiter': state.master_limiter,
                   'ceiling_db': state.master_ceiling_db},
        'graph': (copy.deepcopy(state.signal_graph.to_dict())
                  if state.signal_graph is not None else None),
    }


def _graph_structure(gd: dict):
    """Everything about a serialized graph except params and layout."""
    nodes = sorted((n['node_id'], n['node_type']) for n in gd.get('nodes', []))
    conns = sorted(json.dumps(c, sort_keys=True) for c in gd.get('connections', []))
    return nodes, conns


def _port_default(node_type, key):
    """Descriptor default for a numeric control port, or None if unknown."""
    try:
        from .graph_editor.graph_model import get_plugin_descriptor
        desc = get_plugin_descriptor(node_type)
    except Exception:
        return None
    for port in (desc or {}).get('ports', []):
        if port.get('id') == key and isinstance(port.get('default'), (int, float)):
            return port['default']
    return None


def _restore_graph(state, gd):
    """Bring state.signal_graph back to the serialized graph ``gd``.

    Returns one of:
      None                      -- nothing to do (equal, or no graph info)
      ('params', [(node, key, value), ...], needs_push)
                                -- same structure; params/layout updated IN
                                   PLACE on the live model. The list holds the
                                   numeric params that changed, so the caller
                                   can push them with set_param instead of a
                                   full graph rebuild (keeps playback smooth).
                                   needs_push=True when some change can't go
                                   through set_param (non-numeric / unknown
                                   default) and the graph must be re-sent.
      ('replaced', None, True)        -- structure differed; a new GraphModel was
                                   installed and the caller must re-push it.
    """
    cur = state.signal_graph
    if gd is None or cur is None:
        return None   # snapshot predates graph creation: leave graph alone
    cur_d = cur.to_dict()
    if cur_d == gd:
        return None

    if _graph_structure(cur_d) == _graph_structure(gd):
        changed = []
        needs_push = False
        by_id = {n['node_id']: n for n in gd['nodes']}
        for node in cur.nodes:
            want = by_id[node.node_id]
            node.x, node.y = want.get('x', node.x), want.get('y', node.y)
            node.minimised = want.get('minimised', node.minimised)
            node.display_name = want.get('display_name', node.display_name)
            want_params = want.get('params', {})
            for k, v in want_params.items():
                if node.params.get(k) != v:
                    node.params[k] = copy.deepcopy(v)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        changed.append((node, k, v))
                    else:
                        needs_push = True
            # Params that didn't exist in the snapshot were set later (the
            # node was at its default). Drop them and send the default.
            for k in [k for k in node.params if k not in want_params]:
                del node.params[k]
                default = _port_default(node.node_type, k)
                if default is None:
                    needs_push = True
                else:
                    changed.append((node, k, default))
        return ('params', changed, needs_push)

    from .graph_editor import GraphModel
    from .ops.project_io import refresh_pattern_source_nodes
    state.signal_graph = GraphModel.from_dict(copy.deepcopy(gd))
    refresh_pattern_source_nodes(state)
    return ('replaced', None, True)


def restore_state(state, snapshot: dict):
    """Restore AppState from a snapshot.

    Preserves selection and playback state. Returns the graph-restore result
    (see _restore_graph) so the app can update the canvas / engine.
    """
    from .state import (Pattern, Track, Placement, BeatInstrument,
                       BeatPattern, BeatTrack, BeatPlacement,
                       AutomationPattern, AutomationTrack, AutomationPlacement,
                       Variation)
    
    state.bpm = snapshot['bpm']
    state.snap = snapshot['snap']
    state.ts_num = snapshot['ts_num']
    state.ts_den = snapshot['ts_den']
    
    state.patterns = [Pattern.from_dict(p) for p in snapshot['patterns']]
    state.tracks = [Track.from_dict(t) for t in snapshot['tracks']]
    state.placements = [Placement.from_dict(p) for p in snapshot['placements']]
    
    state.beat_kit = [BeatInstrument.from_dict(i) for i in snapshot['beat_kit']]
    state.beat_patterns = [BeatPattern.from_dict(p) for p in snapshot['beat_patterns']]
    state.beat_tracks = [BeatTrack.from_dict(t) for t in snapshot['beat_tracks']]
    state.beat_placements = [BeatPlacement.from_dict(p) for p in snapshot['beat_placements']]
    
    state.automation_patterns = [AutomationPattern.from_dict(p) for p in snapshot.get('automation_patterns', [])]
    state.automation_tracks = [AutomationTrack.from_dict(t) for t in snapshot.get('automation_tracks', [])]
    state.automation_placements = [AutomationPlacement.from_dict(p) for p in snapshot.get('automation_placements', [])]

    state.variations = [Variation.from_dict(v) for v in snapshot.get('variations', [])]

    state._next_id = snapshot['_next_id']

    m = snapshot.get('master')
    if m is not None:
        state.master_gain = m['gain']
        state.master_limiter = m['limiter']
        state.master_ceiling_db = m['ceiling_db']

    graph_result = _restore_graph(state, snapshot.get('graph'))

    # Clear selections that reference deleted objects
    if state.sel_pat and not state.find_pattern(state.sel_pat):
        state.sel_pat = None
    if state.sel_trk and not state.find_track(state.sel_trk):
        state.sel_trk = None
    if state.sel_pl and not state.find_placement(state.sel_pl):
        state.sel_pl = None
    if state.sel_beat_pat and not state.find_beat_pattern(state.sel_beat_pat):
        state.sel_beat_pat = None
    if state.sel_beat_trk and not state.find_beat_track(state.sel_beat_trk):
        state.sel_beat_trk = None
    if state.sel_beat_pl and not state.find_beat_placement(state.sel_beat_pl):
        state.sel_beat_pl = None
    if state.sel_auto_pat and not state.find_automation_pattern(state.sel_auto_pat):
        state.sel_auto_pat = None
    if state.sel_auto_trk and not state.find_automation_track(state.sel_auto_trk):
        state.sel_auto_trk = None
    if state.sel_auto_pl and not state.find_automation_placement(state.sel_auto_pl):
        state.sel_auto_pl = None
    if state.sel_variation and not state.find_variation(state.sel_variation):
        state.sel_variation = None

    return graph_result
