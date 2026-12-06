"""Project save/load operations, plus single-pattern import/export."""

import json
import logging
import os
import tempfile

logger = logging.getLogger(__name__)


def _atomic_write_text(path: str, text: str):
    """Write ``text`` to ``path`` via a temp file + rename, so a crash or
    full disk mid-write can never leave a truncated project behind."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.arranger-', suffix='.tmp', dir=d)
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        # mkstemp creates 0600; keep the existing file's mode, else the
        # normal umask default, so saves stay readable on a shared machine.
        try:
            mode = os.stat(path).st_mode & 0o777
        except FileNotFoundError:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_project(state, path: str):
    """Save project state to ``path`` and make it the current project path.

    Returns the JSON text written (callers use it as the 'clean' baseline for
    unsaved-change detection)."""
    text = state.to_json()
    _atomic_write_text(path, text)
    state._project_path = path
    return text


def write_autosave(state, path: str, last_text=None):
    """Write a recovery copy of the project WITHOUT touching
    ``state._project_path`` (autosave must never redirect the user's Save).

    Skips the write when the serialized project equals ``last_text``. Returns
    the text that is now on disk (pass it back as ``last_text`` next time)."""
    text = state.to_json()
    if text == last_text:
        return last_text
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    _atomic_write_text(path, text)
    return text


def refresh_pattern_source_nodes(state):
    """Regenerate _pattern_data for pattern source nodes in the signal graph.

    _pattern_data is intentionally not persisted (it could be stale after
    editing), so it's rebuilt from _pattern_id against the live state. Used
    after load and after an undo that replaces the graph model."""
    if state.signal_graph is None:
        return
    from standalone.graph_editor.graph_model import update_pattern_source_node
    for node in state.signal_graph.nodes:
        if node.node_type in ("pattern_source", "beat_pattern_source"):
            pat_id = node.params.get("_pattern_id")
            if pat_id is not None:
                update_pattern_source_node(node, pat_id, state)


def load_project(state, path: str, sf2_loader=None):
    """Load project state from JSON file.

    Args:
        state: AppState to load into
        path: Path to JSON file
        sf2_loader: Optional callable(path) to reload SF2 into engine.
                    Called with the sf2 path hint from the project file.

    Raises whatever json.loads or file I/O raises on bad input.
    """
    with open(path) as f:
        state.load_json(f.read())
    state._project_path = path

    refresh_pattern_source_nodes(state)

    if sf2_loader and hasattr(state, '_sf2_path_hint') and state._sf2_path_hint:
        try:
            sf2_loader(state._sf2_path_hint)
        except Exception:
            logger.exception("Failed to reload SF2 from project hint: %s",
                             state._sf2_path_hint)


# ---- Single-pattern import / export ----

def export_pattern(pat, path: str):
    """Write a single Pattern to a JSON file.

    Format is {'type': 'pattern', 'pattern': <Pattern.to_dict()>}.
    Raises on I/O error.
    """
    data = {'type': 'pattern', 'pattern': pat.to_dict()}
    with open(path, 'w') as f:
        json.dump(data, f, indent=2)


def export_beat_pattern(pat, path: str):
    """Write a single BeatPattern to a JSON file."""
    data = {'type': 'beat_pattern', 'pattern': pat.to_dict()}
    with open(path, 'w') as f:
        json.dump(data, f, indent=2)


def import_pattern(state, path: str):
    """Load a single Pattern from a JSON file into state.

    Assigns a fresh ID so it never collides with existing patterns.
    Returns the new Pattern, or raises ValueError if the file is the wrong type.
    Raises on I/O or JSON parse errors.
    """
    from ..state import Pattern, PALETTE
    with open(path) as f:
        data = json.load(f)
    if data.get('type') != 'pattern':
        raise ValueError(
            f"Expected a pattern file (type='pattern'), got type={data.get('type')!r}. "
            "Use 'Import Beat Pattern' for beat patterns."
        )
    d = data['pattern']
    d['id'] = state.new_id()
    # Pick a fresh color if the original one collides visually; simple approach:
    # keep original color, just assign new id.
    pat = Pattern.from_dict(d)
    state.patterns.append(pat)
    state.sel_pat = pat.id
    state.sel_beat_pat = None
    state.notify('pattern_dialog')
    return pat


def import_beat_pattern(state, path: str):
    """Load a single BeatPattern from a JSON file into state.

    Returns the new BeatPattern, raises ValueError for wrong type.
    """
    from ..state import BeatPattern
    with open(path) as f:
        data = json.load(f)
    if data.get('type') != 'beat_pattern':
        raise ValueError(
            f"Expected a beat pattern file (type='beat_pattern'), got type={data.get('type')!r}. "
            "Use 'Import Pattern' for melodic patterns."
        )
    d = data['pattern']
    d['id'] = state.new_id()
    pat = BeatPattern.from_dict(d)
    state.beat_patterns.append(pat)
    state.sel_beat_pat = pat.id
    state.sel_pat = None
    state.notify('beat_pattern_dialog')
    return pat
