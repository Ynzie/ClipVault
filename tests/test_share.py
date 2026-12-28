"""Copy for Discord: plays for everyone (H.264, SDR) and fits the limit."""
import shutil
import subprocess

import pytest

from clipvault.core import ffmpeg as ff
from clipvault.core import share

MB = 1024 * 1024
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _clip(path, codec, seconds=4, extra=(), vf="null"):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=640x360:r=30:d={seconds},noise=alls=40:allf=t,{vf}",
                    "-f", "lavfi", "-i", f"sine=f=440:d={seconds}", "-c:v", codec, "-preset", "ultrafast", "-crf", "20", *extra,
                    "-c:a", "aac", str(path)], check=True, stderr=subprocess.DEVNULL)
    return {"id": "x", "path": str(path)}


@pytest.fixture(autouse=True)
def appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "app"))


def test_plan_uses_less_picture_for_longer_clips():
    assert share.plan(10, 1440, 60, 10 * MB)[2:] == (1080, 60)
    assert share.plan(60, 1440, 60, 10 * MB)[2:] == (720, 30)
    assert share.plan(60, 1440, 60, 50 * MB)[2:] == (1080, 60)
    assert share.plan(10, 480, 30, 10 * MB)[2:] == (480, 30)  # never made bigger than it was
    with pytest.raises(share.TooLong):
        share.plan(3600, 1080, 60, 10 * MB)


@needs_ffmpeg
def test_hevc_becomes_h264_within_the_limit(tmp_path):
    item = _clip(tmp_path / "it's a clip.mp4", "libx265", extra=("-tag:v", "hvc1", "-x265-params", "log-level=0"))
    out = share.make(item, 0.25)  # (noise: the hardest case for the size)
    v = share._video(ff.probe(str(out)))
    assert (v["codec_name"], v["pix_fmt"]) == ("h264", "yuv420p")
    assert out.stat().st_size <= MB / 4 and out.name == "it's a clip.mp4"
    assert (tmp_path / "it's a clip.mp4").exists() and not list(out.parent.glob(".*.part.mp4"))


@needs_ffmpeg
def test_a_clip_that_already_plays_everywhere_is_used_as_it_is(tmp_path):
    item = _clip(tmp_path / "a.mp4", "libx264", 1, ("-pix_fmt", "yuv420p"))
    assert str(share.make(item, 50)) == item["path"]


def _hdr_clip(path, white):
    """Two seconds of `white` nits in PQ, with two audio tracks, at an uneven frame rate."""
    m1, m2, c1, c2, c3 = .1593017578, 78.84375, .8359375, 18.8515625, 18.6875
    n = (white / 10000) ** m1
    y = round(64 + 876 * ((c1 + c2 * n) / (1 + c3 * n)) ** m2)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=black:s=320x180:r=60:d=2",
                    "-f", "lavfi", "-i", "sine=f=440:d=2", "-f", "lavfi", "-i", "sine=f=880:d=2", "-map", "0", "-map", "1", "-map", "2",
                    "-vf", f"format=yuv420p10le,geq=lum={y}:cb=512:cr=512,select='mod(n,5)',"
                    "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc:range=tv", "-fps_mode", "vfr",
                    "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=0", "-c:a", "aac", str(path)],
                   check=True, stderr=subprocess.DEVNULL)


@needs_ffmpeg
def test_normal_color_copy_of_an_hdr_clip(tmp_path):
    src, out, seen = tmp_path / "hdr.mp4", tmp_path / "copy.mp4", []
    _hdr_clip(src, 203)
    share.SdrCopy().make(str(src), out, "smpte2084", 203, seen.append)
    info = ff.probe(str(out))
    v = share._video(info)
    assert (v["codec_name"], v["pix_fmt"], v["color_transfer"], v["avg_frame_rate"]) == ("h264", "yuv420p", "bt709", "60/1")
    assert sum(s["codec_type"] == "audio" for s in info["streams"]) == 2
    px = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-frames:v", "1", "-vf", "scale=1:1", "-pix_fmt", "gray",
                         "-f", "rawvideo", "-"], capture_output=True).stdout[0]
    assert px > 210  # white is white (as it is, it would be a mid grey), whatever range the gray comes out in
    assert seen and src.exists() and not list(tmp_path.glob("*.part"))


@needs_ffmpeg
def test_cancelled_copy_leaves_nothing_behind(tmp_path):
    src, out = tmp_path / "hdr.mp4", tmp_path / "copy.mp4"
    _hdr_clip(src, 203)
    job = share.SdrCopy()
    with pytest.raises(share.Cancelled):
        job.make(str(src), out, "smpte2084", 203, lambda p: job.cancel())
    assert [p.name for p in tmp_path.glob("*.mp4*")] == ["hdr.mp4"]


@needs_ffmpeg
def test_saved_hevc_clips_have_the_label_other_apps_expect(tmp_path):
    ts, lst, out, cut = tmp_path / "a.ts", tmp_path / "l.txt", tmp_path / "o.mp4", tmp_path / "cut.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=2", "-f", "lavfi", "-i", "sine=d=2",
                    "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=0", "-c:a", "aac", str(ts)],
                   check=True, stderr=subprocess.DEVNULL)
    lst.write_text(f"file '{ts.as_posix()}'\n")
    assert ff.run(ff.concat_command(lst, out, hevc=True)).returncode == 0
    assert ff.run(ff.export_command(str(out), str(cut), 0, 1.5, precise=False, hevc=True)).returncode == 0
    for f in (out, cut):
        assert share._video(ff.probe(str(f)))["codec_tag_string"] == "hvc1"
        r = ff.run([ff.ffmpeg_path(), "-v", "error", "-i", str(f), "-f", "null", "-"])
        assert r.returncode == 0 and not r.stderr


# ------------------------------------------------- recordings whose sound stops before the picture does

def _half_silent(path, seconds=20, sound=5):
    """What a recording looks like when its sound ended early: three tracks, all shorter than the picture."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=320x180:r=30:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=f=440:d={sound}:r=48000", "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "1:a",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac", str(path)], check=True)
    return str(path)


@needs_ffmpeg
@pytest.mark.parametrize("kw", [{}, {"keep_separate": True}, {"audio_mix": [(2, 1.0)]}, {"audio_reencode": True}])
def test_a_cut_from_a_part_without_sound_starts_with_its_picture(tmp_path, kw):
    src, out = _half_silent(tmp_path / "a.mp4"), str(tmp_path / "o.mp4")
    r = ff.export_clip(src, out, 14, 18, precise=False, **kw)
    info = ff.probe(out)
    assert r.returncode == 0 and ff.empty_lead(info) == 0 and ff.sound_seconds(info) < 0.1
    assert 3.9 < float(info["format"]["duration"]) < 5.1


@needs_ffmpeg
def test_a_cut_with_sound_keeps_all_of_it(tmp_path):
    src, out = _half_silent(tmp_path / "a.mp4", sound=20), str(tmp_path / "o.mp4")
    ff.export_clip(src, out, 14.5, 18, precise=False)
    info = ff.probe(out)
    assert ff.empty_lead(info) == 0 and ff.sound_seconds(info) > 3.9  # (from the picture before 14.5 on)


@needs_ffmpeg
def test_discord_copy_repairs_a_clip_that_starts_with_nothing(tmp_path):
    src, bad = _half_silent(tmp_path / "a.mp4"), tmp_path / "bad.mp4"
    subprocess.run(ff.export_command(src, str(bad), 14, 18, precise=False), check=True)  # (what 1.1.26 saved)
    assert ff.empty_lead(ff.probe(str(bad))) > 5
    out = share.make({"id": "x", "path": str(bad)}, 10)
    info = ff.probe(str(out))
    assert out != bad and ff.empty_lead(info) == 0 and 3.9 < float(info["format"]["duration"]) < 5.1


@needs_ffmpeg
def test_clip_key_saves_a_part_without_sound(tmp_path):
    import types
    from clipvault.core import recorder as R
    src, ts, out = _half_silent(tmp_path / "a.mp4"), tmp_path / "c.ts", tmp_path / "o.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "14", "-t", "4", "-i", src, "-map", "0", "-c", "copy", "-f", "mpegts",
                    str(ts)], check=True)
    rec = R.Recorder.__new__(R.Recorder)
    plan = types.SimpleNamespace(audio_titles=["Mixed", "Game", "Mic"], hdr_mode="", encoder="libx264")
    assert rec._concat([f"file '{ts.as_posix()}'"], out, plan)
    assert 3.9 < float(ff.probe(str(out))["format"]["duration"]) < 5.1
