"""A copy of a clip that plays in Discord for everyone and fits its upload limit.

Recordings are HEVC by default: half the size, but Discord only plays it for people whose PC can decode it (the
rest see a file or a black box), and HDR looks washed out there. The copy is plain H.264 with SDR colors.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from . import ffmpeg as ff
from .config import app_data_dir

log = logging.getLogger("clipvault")
KEEP_DAYS = 2  # (the clipboard points at the file: it has to stay for a while after it's copied)


class TooLong(Exception):
    """Doesn't fit the limit at a watchable quality."""


def _video(info: dict) -> dict:
    return next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})


def _fps(v: dict) -> float:
    try:
        n, d = (v.get("avg_frame_rate") or "60/1").split("/")
        return float(n) / float(d) or 60.0
    except (ValueError, ZeroDivisionError):
        return 60.0


def plays_everywhere(info: dict, size: int, limit: int) -> bool:
    """Already fine as it is? (then there's nothing to convert)"""
    v = _video(info)
    return (v.get("codec_name") == "h264" and v.get("pix_fmt") in ("yuv420p", "yuvj420p")
            and not ff.hdr_transfer(info) and 0 < size <= limit)


def plan(duration: float, height: int, fps: float, limit: int) -> tuple[int, int, int, int]:
    """(video kbit/s, audio kbit/s, height, fps) that fit `limit` bytes. Raises TooLong."""
    total = limit * 8 * 0.93 / 1000 / max(duration, 0.5)  # (7 %: container and rate control wobble)
    audio = 128 if total > 1500 else 96 if total > 600 else 64
    video = int(min(total - audio, 12000))
    if video < 250:
        raise TooLong
    # fewer pixels and frames look better than the same number with too few bits each
    for need, h, f in ((6000, 1080, 60), (2500, 720, 60), (1200, 720, 30), (600, 480, 30), (0, 360, 30)):
        if video >= need:
            break
    return video, audio, min(h, height or h), int(min(f, round(fps) or f))


def command(src: str, out: Path, video: int, audio: int, height: int, fps: int, hdr: str = "", white: float = 203.0,
            hwaccel: bool = True) -> list[str]:
    pix = ff.picture_filter(f"fps={fps},scale=-2:{height // 2 * 2}:flags=bicubic", hdr, white, jpeg=False)
    return [ff.ffmpeg_path(), "-hide_banner", "-v", "error", "-y", *(["-hwaccel", "auto"] if hwaccel else []), "-i", src,
            "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1",  # (track 1 is the mix; Discord plays only one)
            "-vf", pix + ",scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
            # on the processor: every PC has it, and it looks clearly better than a GPU encoder at sizes this small
            "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-b:v", f"{video}k",
            "-maxrate", f"{int(video * 1.3)}k", "-bufsize", f"{video * 2}k", "-g", str(fps * 2),
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
            "-c:a", "aac", "-b:a", f"{audio}k", "-ac", "2", "-movflags", "+faststart", str(out)]


def folder() -> Path:
    d = app_data_dir() / "share"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _tidy(d: Path):
    for f in d.glob("*.mp4"):
        try:
            if f.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
                f.unlink()
        except OSError:
            pass  # still being uploaded


def make(item: dict, limit_mb: float, hdr: str = "", white: float = 203.0) -> Path:
    """The file to hand to Discord for a library item (takes a while: not on the UI thread)."""
    src = Path(item["path"])
    limit = int(limit_mb * 1024 * 1024)
    info = ff.probe(str(src))
    v = _video(info)
    if not v:
        raise RuntimeError("Can't read this video")
    if not hdr and plays_everywhere(info, src.stat().st_size, limit):
        return src
    duration = float(info.get("format", {}).get("duration") or 0)
    video, audio, height, fps = plan(duration, int(v.get("height") or 0), _fps(v), limit)
    d = folder()
    _tidy(d)
    out, tmp = d / f"{src.stem}.mp4", d / f".{item['id']}.part.mp4"
    try:
        hw = True
        for _ in range(4):
            r = ff.run(command(str(src), tmp, video, audio, height, fps, hdr, white, hw), timeout=3600, low_priority=True)
            size = tmp.stat().st_size if tmp.exists() else 0
            if r.returncode != 0 or not size:
                if not hw:
                    raise RuntimeError((r.stderr.strip().splitlines() or ["Couldn't convert it"])[-1])
                hw = False  # a graphics driver that can't decode this one: do it on the processor
            elif size > limit:
                video = int(video * limit / size * 0.95)
            else:
                tmp.replace(out)
                log.info("discord copy: %s, %d kbit/s %dp%d, %.1f MB", out.name, video, height, fps, size / 1048576)
                return out
        raise TooLong
    finally:
        tmp.unlink(missing_ok=True)
