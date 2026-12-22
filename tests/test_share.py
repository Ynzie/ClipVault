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
