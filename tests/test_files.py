"""Settings/library files that got damaged, and the ffmpeg command's audio timing."""
import json
import shutil
import time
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


def test_new_installs_record_h264_and_existing_ones_keep_their_codec(tmp_path):
    c = Config(tmp_path / "new.json")
    assert c.get("quality.codec") == "h264"
    for preset in ("low", "standard", "high", "ultra"):
        c.apply_preset(preset)
        assert c.get("quality.codec") == "h264"
    old = tmp_path / "old.json"  # (ClipVault always writes every setting)
    old.write_text(json.dumps({"cfg_version": 6, "quality": {"preset": "high", "codec": "hevc"}}))
    assert Config(old).get("quality.codec") == "hevc"


def test_pictures_too_wide_for_h264_on_a_graphics_card_use_hevc(tmp_path, monkeypatch):
    monkeypatch.setattr(ff, "encoder_works", lambda name, ten_bit=False: "nvenc" in name or name.startswith("lib"))
    assert ff.resolve_encoder("auto", "h264", width=2560) == ("nvenc", "h264_nvenc")
    assert ff.resolve_encoder("auto", "h264", width=5120) == ("nvenc", "hevc_nvenc")
    assert ff.resolve_encoder("cpu", "h264", width=5120) == ("cpu", "libx264")  # (no such limit there)
    c = Config(tmp_path / "s.json")

    def encoder(height):
        c.data["quality"]["height"] = height
        return ff.build_record_command(c, {"idx": 0, "w": 5120, "h": 1440}, [], tmp_path, 1000.0, None).encoder
    assert encoder(0) == "hevc_nvenc"
    assert encoder(1080) == "h264_nvenc"  # recorded smaller: it fits
    wide = ff.export_command("a.mp4", "b.mp4", 0, 1, precise=True, cfg=c, width=5120)
    tall = ff.export_command("a.mp4", "b.mp4", 0, 1, precise=True, cfg=c, width=5120, aspect="9:16")
    assert "hevc_nvenc" in wide and "h264_nvenc" in tall


def _recorder(tmp_path, monkeypatch, fps):
    """A real recording of a test picture at `fps` with two made-up sound sources."""
    import clipvault.core.recorder as R
    from clipvault.core import audio as A
    from clipvault.core.library import Library
    monkeypatch.setenv("CLIPVAULT_FAKE_AUDIO", "1")
    c = Config(tmp_path / "s.json")
    c.data["storage"]["folder"] = str(tmp_path / "v")
    c.data["quality"].update(encoder="cpu", codec="h264", fps=fps, height=360)
    ev = R.Events()
    return R.Recorder(c, Library(c, ev), A.AudioEngine(c), None, ev), R


def _wait(cond, secs):
    t = time.time()
    while not cond() and time.time() - t < secs:
        time.sleep(.1)
    return cond()


@pytest.mark.skipif(not shutil.which("ffmpeg") or ff.IS_WIN, reason="needs ffmpeg and the made-up picture")
def test_sound_keeps_up_with_a_slow_picture(tmp_path, monkeypatch):
    rec, _ = _recorder(tmp_path, monkeypatch, 1)  # (an almost still screen: ffmpeg used to stop taking sound)
    rec.start()
    try:
        assert _wait(lambda: rec.run and rec.run.feeders, 5)
        time.sleep(14)
        assert [f for f in rec.run.feeders if f.behind() > 1] == []
    finally:
        rec._stop.set()
        rec.stop()


@pytest.mark.skipif(not shutil.which("ffmpeg") or ff.IS_WIN, reason="needs ffmpeg and the made-up picture")
def test_recording_restarts_when_its_sound_breaks(tmp_path, monkeypatch):
    rec, R = _recorder(tmp_path, monkeypatch, 30)
    rec.start()
    try:
        assert _wait(lambda: rec.run and rec.run.feeders and rec.run.feeders[0].seconds() > 1, 8)
        first = rec.run
        first.feeders[0].stop()  # (gone, as after a broken pipe)
        first.feeders[0].join(3)
        first.started -= 30
        for _ in range(2):
            first.grow_check = 0
            with rec._lock:
                rec._check_stall(rec.run)
        assert rec.run is not first
        assert _wait(lambda: all(f.seconds() > 1 for f in rec.run.feeders), 8)
        again = rec.run
        again.feeders[0].stop()  # (not over and over)
        again.feeders[0].join(3)
        again.started -= 30
        for _ in range(3):
            again.grow_check = 0
            with rec._lock:
                rec._check_stall(rec.run)
        assert rec.run is again
    finally:
        rec._stop.set()
        rec.stop()


@pytest.mark.skipif(not shutil.which("ffmpeg") or ff.IS_WIN, reason="needs ffmpeg and the made-up picture")
def test_recording_works_where_the_extra_outputs_do_not(tmp_path, monkeypatch):
    monkeypatch.setattr(ff, "never_pause", lambda n: ["-map", "0:v", "-vf", "nosuchfilter", "-f", "null", "-"])
    rec, _ = _recorder(tmp_path, monkeypatch, 30)
    rec.start()
    try:
        assert _wait(lambda: rec._paced and rec.run and rec.run.feeders and rec.run.feeders[0].seconds() > 2, 20)
        assert not rec._force_cpu_path
    finally:
        rec._stop.set()
        rec.stop()


@pytest.mark.skipif(not shutil.which("ffmpeg") or ff.IS_WIN, reason="needs ffmpeg and the made-up picture")
def test_a_still_screen_does_not_split_the_recording(tmp_path, monkeypatch):
    rec, R = _recorder(tmp_path, monkeypatch, 30)
    rec.start()
    try:
        assert _wait(lambda: rec.run and rec.run.feeders and rec.run.feeders[0].seconds() > 2, 8)
        first, restarts = rec.run, []
        monkeypatch.setattr(rec, "_restart_capture", restarts.append)
        still = tmp_path / "still.mp4"  # (a file that doesn't grow)
        still.write_bytes(b"x")
        with rec._lock:
            monkeypatch.setattr(first, "session_part", still)
            for secs, n in ((600, 0), (1700, 0), (1900, 1)):
                first.grow_key, first.grow_at, first.grow_check = ("still.mp4", 1), time.time() - secs, 0
                first.started = time.time() - secs - 60
                rec._check_stall(first)
                assert len(restarts) == n and first.proc.poll() is None
            first.session_part = None
    finally:
        rec._stop.set()
        rec.stop()
