"""Settings/library files that got damaged, and the ffmpeg command's audio timing."""
import json
from pathlib import Path

import pytest

from clipvault.core import ffmpeg as ff
from clipvault.core.config import Config, load_json


def test_damaged_settings_come_back_from_the_backup(tmp_path):
    p = tmp_path / "settings.json"
    c = Config(p)
    c.set("audio.mic_volume", 140)
    Config(p)  # the next start keeps a copy
    p.write_text("")  # power cut
    assert Config(p).get("audio.mic_volume") == 140
    assert (tmp_path / "settings.json.damaged").exists()


def test_damaged_without_a_backup_starts_fresh_but_keeps_the_file(tmp_path):
    p = tmp_path / "library.json"
    p.write_text('{"items": [{"id": "a", "pa')
    assert load_json(p) == {}
    assert (tmp_path / "library.json.damaged").read_text().startswith('{"items"')


def test_a_damaged_file_never_replaces_the_backup(tmp_path):
    p = tmp_path / "x.json"
    p.write_text(json.dumps({"n": 1}))
    load_json(p)
    p.write_text("\0\0\0")
    assert load_json(p) == {"n": 1}
    assert load_json(p) == {"n": 1}


def _command(tmp_path, offset=0, session=None):
    c = Config(tmp_path / "s.json")
    c.data["quality"].update(encoder="cpu", codec="h264")
    c.data["audio"]["sync_offset_ms"] = offset
    ins = [{"pipe": "a", "rate": 48000, "kind": "system"}, {"pipe": "b", "rate": 44100, "kind": "mic"}]
    return ff.build_record_command(c, {"idx": 0, "w": 1920, "h": 1080}, ins, tmp_path, 1000.0, None,
                                   session_out=session).args


def test_saved_audio_is_timed_by_counting_not_by_arrival(tmp_path):
    args = _command(tmp_path)
    assert not [a for a in args if "async" in a]  # (that's what turned late reads into silence + cuts)
    assert args[args.index("-bsf:a") + 1] == "setts=ts=(1.000000+(N-1)*1024/48000)/TB"


def test_sync_offset_moves_the_audio(tmp_path):
    args = _command(tmp_path, offset=-250)
    assert "(0.750000+" in args[args.index("-bsf:a") + 1]


def test_long_recordings_are_written_out_at_once(tmp_path):
    args = _command(tmp_path, session=Path("out.mp4"))
    assert args[args.index("-flush_packets") + 1] == "1"


def test_clip_key_saves_clips_for_everyone_once(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"cfg_version": 5, "recording": {"session_key": "bookmark"}}))
    c = Config(p)
    assert c.get("recording.session_key") == "clip"
    c.set("recording.session_key", "bookmark")  # chosen on purpose afterwards: it stays
    assert Config(p).get("recording.session_key") == "bookmark"


def test_clip_key_during_a_long_recording():
    from types import SimpleNamespace
    pytest.importorskip("PySide6.QtCore")
    from clipvault.app import Controller
    for mode, want in (("clip", ["clip"]), ("both", ["clip"]), ("bookmark", ["bookmark"])):
        did = []
        rec = SimpleNamespace(long=True, clip=lambda: did.append("clip"), bookmark=lambda: did.append("bookmark"))
        cfg = {"recording.session_key": mode}
        Controller._on_hotkey(SimpleNamespace(recorder=rec, cfg=SimpleNamespace(get=lambda k, d=None: cfg.get(k, d))), "clip")
        assert did == want
