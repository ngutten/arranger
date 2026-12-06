"""Save / autosave behaviour that protects the user's project file."""
import json
import os
import stat

from standalone.state import AppState
from standalone.ops import project_io


def test_autosave_never_redirects_save_path(tmp_path):
    s = AppState()
    song = tmp_path / 'song.json'
    project_io.save_project(s, str(song))
    project_io.load_project(s, str(song))

    auto = tmp_path / 'cfg' / 'autosave.json'
    text = project_io.write_autosave(s, str(auto))
    assert auto.exists()
    # The bug: autosave used save_project and hijacked the current path.
    assert s._project_path == str(song)

    # Unchanged project -> no rewrite; changed -> rewritten.
    mtime = auto.stat().st_mtime_ns
    assert project_io.write_autosave(s, str(auto), text) == text
    assert auto.stat().st_mtime_ns == mtime
    s.bpm = 97.0
    project_io.write_autosave(s, str(auto), text)
    assert json.loads(auto.read_text())['bpm'] == 97.0


def test_save_is_atomic_and_keeps_file_mode(tmp_path):
    s = AppState()
    song = tmp_path / 'song.json'
    song.write_text('old')
    os.chmod(song, 0o644)
    project_io.save_project(s, str(song))
    assert stat.S_IMODE(song.stat().st_mode) == 0o644
    assert 'patterns' in json.loads(song.read_text())   # complete, valid JSON
    assert [p.name for p in tmp_path.iterdir()] == ['song.json']  # no temp left
