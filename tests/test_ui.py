"""The after-game page, the status card's words and preview pictures of HDR videos."""
import os
import shutil
import subprocess
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication, QMainWindow  # noqa: E402

from clipvault.core import ffmpeg as ff  # noqa: E402
from clipvault.ui import widgets as W  # noqa: E402
from clipvault.ui.main_window import MainWindow  # noqa: E402
from clipvault.ui.review_view import ReviewView  # noqa: E402
from clipvault.ui.theme import palette  # noqa: E402


class Lib:
    def __init__(self, *ids):
        self.items = {i: {"id": i, "path": f"{i}.mp4", "kind": "clip", "game": "G", "created": time.time()} for i in ids}

    def get(self, i):
        return self.items.get(i)

    def trash(self, ids):
        for i in ids:
            self.items[i]["trashed_at"] = 1


@pytest.fixture
def review():
    app = QApplication.instance() or QApplication([])
    W.P.update(palette("ynzie"))
    lib = Lib("s", "a", "b")
    win = QMainWindow()
    win.trash = lib.trash
    view = ReviewView(types.SimpleNamespace(library=lib))
    win.setCentralWidget(view)
    view.closed = []
    view.done.connect(lambda: view.closed.append(1))
    view.keep = (app, win)
    return view


def _data(*ids):
    return {"game": "G", "start": 0, "end": 60, "items": list(ids), "session": "s"}


def test_after_game_page_stays_while_something_is_left(review):
    assert review.load(_data("s", "a", "b"))
    review._delete_session()
    assert not review.closed and review.sess.isHidden() and not review.clips.isHidden()


def test_after_game_page_closes_when_nothing_is_left(review):
    review.load(_data("s"))
    review._delete_session()
    assert review.closed == [1]


def test_delete_all_closes_the_after_game_page(review):
    review.load(_data("s", "a", "b"))
    review._delete_all()
    assert review.closed == [1]
    assert not review.load(_data("s", "a", "b"))  # ...and it doesn't come back empty


def _status(tmp_path, state, game=None, long=None, **cfg):
    from clipvault.core.config import Config
    c = Config(tmp_path / "s.json")
    for k, v in cfg.items():
        c.set("recording." + k, v)
    rec = types.SimpleNamespace(state=state, game=game, long=long)
    ctl = types.SimpleNamespace(cfg=c, recorder=rec, games=types.SimpleNamespace(current=game))
    return MainWindow._status(types.SimpleNamespace(ctl=ctl))


def test_status_says_plainly_if_it_is_recording(tmp_path):
    assert _status(tmp_path, "idle", mode="auto") == ("idle", "Not recording", "", "Starts by itself when you open a game.")
    kind, head, game, hint = _status(tmp_path, "buffering", "Halo", clip_seconds=60)
    assert (kind, head, game) == ("rec", "Recording", "Halo") and "save the last minute" in hint
    long = types.SimpleNamespace(start=time.time() - 65, game="Halo")
    status = _status(tmp_path, "buffering", "Halo", long)
    assert status[1] == "Recording  1:05" and "saves a clip" in status[3]
    assert _status(tmp_path, "error", "Halo")[1] == "Not recording"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_hdr_white_is_white_in_previews(tmp_path):
    if not ff.has_filter("zscale"):
        pytest.skip("this ffmpeg has no zscale")
    Image = pytest.importorskip("PIL.Image")
    src = tmp_path / "hdr.mkv"  # PQ code for 203 nits (normal white) = 58 %: 64 + .58 * 876
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x180:r=10:d=1,format=yuv420p10le,"
                    "geq=lum=573:cb=512:cr=512,setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc:range=tv",
                    "-c:v", "ffv1", str(src)], check=True)
    hdr = ff.hdr_transfer(ff.probe(str(src)))
    assert hdr == "smpte2084"
    out = tmp_path / "t.jpg"
    subprocess.run(ff.thumbnail_command(str(src), out, 0.2, hdr), check=True)
    r, g, b = Image.open(out).convert("RGB").getpixel((100, 100))
    assert min(r, g, b) > 235  # (148 = the grey, washed-out look)


def test_settings_text_is_never_cut_off_on_big_windows(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QLabel
    from clipvault.ui import settings_view as sv
    from clipvault.ui.widgets import Card
    app = QApplication.instance() or QApplication([])
    scroll, page = sv.page_scaffold("Title", "Sub", "film")
    card = Card("Card")
    card.add_row("Row", "word " * 60, None)
    page.addWidget(card)
    scroll.show()
    for width in range(900, 1400, 50):
        scroll.resize(width, 700)
        for _ in range(5):
            app.processEvents()
        for lab in scroll.findChildren(QLabel):
            if lab.wordWrap():
                assert lab.height() >= lab.heightForWidth(lab.width()) - 1, width
        assert card.width() <= sv.CardColumns.ONE_MAX or scroll.width() >= sv.CardColumns.TWO_MIN
    scroll.close()
