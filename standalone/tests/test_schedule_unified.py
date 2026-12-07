"""One schedule builder (core/schedule.py): previews and the fallback engine
must play what playback plays. Before, each had its own builder and features
landed in some but not others (previews dropped note attrs, lyrics and
expression; the beat preview used different note lengths and ignored the beat
track's volume; the fallback engine ignored mute/solo).
See design_docs/graph-live-editing.md P5.
"""
from standalone.state import (AppState, Track, Pattern, Note, Placement,
                              BeatTrack, BeatPattern, BeatPlacement, BeatInstrument)
from standalone.core import schedule
from standalone.core.engine import build_schedule, EVT_NOTE_ON

MUSICAL = {"note_on", "note_off", "note_attr", "note_tune", "control"}


def _state():
    s = AppState()
    s.tracks += [Track(id=1, name='lead', channel=0, program=73),
                 Track(id=2, name='muted', channel=1, mute=True)]
    pat = Pattern(id=10, name='lead', length=4, color='#fff', key='D', notes=[
        Note(62, 0, 1, 100, lyric='la', note_id=1),
        Note(66, 1, 1, 90, attrs={'attack': 2.0}, note_id=2),
        Note(69, 2, 1, 80, bend=[[0.0, 0.0], [1.0, 1.0]], note_id=3)])
    pat.expression = {'expression': {'kind': 'curve', 'points': [[0, 0.2], [4, 0.9]]}}
    s.patterns.append(pat)
    s.beat_kit.append(BeatInstrument(id=1, name='kick', pitch=36))
    s.beat_tracks.append(BeatTrack(id=30, name='drums', volume=50))
    s.beat_patterns.append(BeatPattern(id=31, name='bp', length=2, subdivision=4,
                                       color='#fff', grid={1: [100, 0, 0, 0, 80, 0, 0, 0]}))
    return s


def _musical(events):
    return sorted((e["type"], round(e["beat"], 6), e.get("pitch"), e.get("velocity"),
                   e.get("port_id", ""), e.get("lyric", ""), round(e.get("value", 0.0), 6))
                  for e in events if e["type"] in MUSICAL and e.get("node_id") != "mixer")


def test_pattern_preview_plays_what_playback_plays():
    s = _state()
    s.sel_pat, s.sel_trk = 10, 1
    preview = schedule.pattern_preview_events(s)

    # The same pattern placed at beat 0 on that track, through playback.
    s.placements.append(Placement(id=5, track_id=1, pattern_id=10, time=0, target_key='D'))
    playback = schedule.server_events(s, only=('track', 1))

    assert _musical(preview) == _musical(playback)
    kinds = {e["type"] for e in preview}
    assert {"note_attr", "note_tune", "control"} <= kinds          # attrs, bend, lane
    assert any(e.get("lyric") == "la" for e in preview)


def test_beat_preview_plays_what_playback_plays():
    s = _state()
    s.sel_beat_pat = 31
    preview = schedule.beat_pattern_preview_events(s)
    s.beat_placements.append(BeatPlacement(id=6, track_id=30, pattern_id=31, time=0))
    playback = schedule.server_events(s, only=('beat', 30))
    assert _musical(preview) == _musical(playback)
    assert sorted(e["velocity"] for e in preview if e["type"] == "note_on") == [40, 50]


def test_fallback_engine_honours_mute_and_beat_volume():
    s = _state()
    s.placements += [Placement(id=5, track_id=1, pattern_id=10, time=0),
                     Placement(id=7, track_id=2, pattern_id=10, time=0)]   # muted
    s.beat_placements.append(BeatPlacement(id=6, track_id=30, pattern_id=31, time=0))
    ons = [e for e in build_schedule(s) if e.event_type == EVT_NOTE_ON]
    assert {e.channel for e in ons} == {0, 9}, "muted track (channel 1) must not play"
    assert sorted(e.velocity for e in ons if e.channel == 9) == [40, 50]
