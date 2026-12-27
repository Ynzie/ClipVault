"""Main window: sidebar, status, hotkey bar, pages, tray."""
from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QSize, QRectF, QMimeData, QUrl
from PySide6.QtGui import QIcon, QPixmap, QPainter, QColor, QFont, QAction, QLinearGradient, QPainterPath
from PySide6.QtWidgets import (QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QStackedWidget,
                               QSystemTrayIcon, QMenu, QApplication, QFrame, QProgressBar, QButtonGroup, QScrollArea,)

from ..core import share
from ..core.config import APP_NAME
from . import widgets as W
from .theme import palette, stylesheet, _mix
from .widgets import icon, kbd
from .library_view import LibraryView, human_size, human_dur, nice_title, reveal
from .editor_view import EditorView
from .settings_view import SettingsView
from .review_view import ReviewView

log = logging.getLogger("clipvault")


def promote_tray_icon() -> bool:
    """Set IsPromoted for ClipVault.exe's entry under HKCU\\Control Panel\\NotifyIconSettings (Windows 11)."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False
    import winreg
    tail = "\\" + Path(sys.executable).name.lower()
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\NotifyIconSettings")
    except OSError:
        return False
    found = False
    with root:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            try:
                with winreg.OpenKey(root, sub, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                    path, _ = winreg.QueryValueEx(k, "ExecutablePath")
                    if str(path).lower().replace("/", "\\").endswith(tail):
                        winreg.SetValueEx(k, "IsPromoted", 0, winreg.REG_DWORD, 1)
                        found = True
            except OSError:
                continue
    return found


def app_icon(p: dict, size=256, recording=False) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    g = QPainter(pm)
    g.setRenderHint(QPainter.Antialiasing)
    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0, QColor(p["accent"]))
    grad.setColorAt(1, QColor(p["accent2"]))
    path = QPainterPath()
    path.addRoundedRect(QRectF(size * .06, size * .06, size * .88, size * .88), size * .22, size * .22)
    g.fillPath(path, grad)
    # vault ring + play triangle
    g.setPen(Qt.NoPen)
    g.setBrush(QColor("#0b0b10"))
    g.drawEllipse(QRectF(size * .22, size * .22, size * .56, size * .56))
    tri = QPainterPath()
    tri.moveTo(size * .44, size * .37)
    tri.lineTo(size * .64, size * .5)
    tri.lineTo(size * .44, size * .63)
    tri.closeSubpath()
    g.fillPath(tri, QColor(p["accent"]))
    if recording:  # a red dot in the corner: one look at the taskbar tells you
        g.setBrush(QColor("#0b0b10"))
        g.drawEllipse(QRectF(size * .52, size * .52, size * .48, size * .48))
        g.setBrush(QColor(p["rec"]))
        g.drawEllipse(QRectF(size * .58, size * .58, size * .36, size * .36))
    g.end()
    return QIcon(pm)


class _TopBar(QWidget):
    """The hotkey buttons along the top. On a narrow window the last ones go instead of all overlapping."""

    def __init__(self):
        super().__init__()
        self.entries: list[QWidget] = []

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        m = self.layout().contentsMargins()
        room = self.width() - m.left() - m.right() - 150  # (150: the mic state on the right)
        gap = self.layout().spacing()
        for b in self.entries:
            room -= b.width() + gap
            b.setVisible(room >= 0)


class MainWindow(QMainWindow):
    def __init__(self, ctl, start_hidden=False):
        super().__init__()
        self.ctl = ctl
        self._overlay = None
        W.init_invoker()
        # native title bars (this window and every dialog) painted in the theme's colors: no seam at the top
        W.style_new_windows(QApplication.instance())
        self.setWindowTitle(APP_NAME)
        self.resize(1560, 940)
        self.setMinimumSize(1100, 680)
        self._quitting = False
        self._sharing = False
        self._sdr_job = None
        self._tray_hint_shown = False
        self._build()
        W.style_title_bar(self, W.P["panel"])  # same color as the sidebar and top bar
        self.tray = QSystemTrayIcon(app_icon(W.P), self)
        self._build_tray()
        self.tray.show()
        QTimer.singleShot(8000, self._check_updates)
        # ClipVault usually runs for days in the tray: keep looking, not just at startup
        self._update_pending = None
        self._upd_timer = QTimer(self, interval=3 * 3600 * 1000, timeout=self._check_updates)
        self._upd_timer.start()
        self._upd_nag = QTimer(self, interval=5 * 60 * 1000, timeout=self._announce_update)  # waits out a game
        self.tray.messageClicked.connect(self._tray_message_clicked)
        if not ctl.cfg.get("app.tray_promoted", False):
            QTimer.singleShot(3000, self._promote_tray)
        ctl.bridge.event.connect(self._on_event)
        self._hk_timer = QTimer(self, singleShot=True, interval=200, timeout=self._rebuild_topbar)
        ctl.cfg.on_change(lambda k, v: (k.startswith("hotkeys") or k == "recording.clip_alt_seconds") and W.ui_call(self._hk_timer.start))
        self._tick = QTimer(self, interval=1000, timeout=self._update_status)
        self._tick.start()
        self._behind = False   # the library changed while the window was hidden
        self._lib_refresh = QTimer(self, singleShot=True, interval=600, timeout=self._refresh_library)
        self._update_status()

    # ------------------------------------------------------------------ build
    def _build(self, page: str = "library"):
        # Theme change = rebuild. Throw the old screen away *first* (nothing of it is on the call stack: the
        # theme click is deferred to here), so restyling the app only touches a near-empty window instead of
        # two full copies of the UI; and keep painting off until the new screen is ready (no flash/glitch).
        self.setUpdatesEnabled(False)
        self._shown = None  # (what the status area shows now: nothing, it's new)
        old = self.takeCentralWidget()
        if old is not None:
            import shiboken6
            old.hide()
            shiboken6.delete(old)
        W.P.clear()
        W.P.update(palette(self.ctl.cfg.get("theme")))
        QApplication.instance().setStyleSheet(stylesheet(W.P))
        self.setWindowIcon(app_icon(W.P))
        root = QWidget()
        root.setObjectName("root")
        h = QHBoxLayout(root)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        h.addWidget(self._sidebar())
        right = W.GlowPane()  # pages sit on a soft glow that's low in the window; the top bar stays plain
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(0)
        self._right_layout = rv
        self.topbar = self._topbar()
        rv.addWidget(self.topbar)
        self.stack = QStackedWidget()
        self.library = LibraryView(self.ctl)
        self.editor = EditorView(self.ctl)
        self.settings = SettingsView(self.ctl)
        self.review = ReviewView(self.ctl)
        for w in (self.library, self.editor, self.settings, self.review):
            self.stack.addWidget(w)
        self.library.open_item.connect(self.open_editor)
        self.editor.back.connect(lambda: self.show_page("library"))
        self.editor.open_item.connect(self.open_editor)
        self.review.open_item.connect(self.open_editor)
        self.review.done.connect(lambda: self.show_page("library"))
        self.settings.theme_changed.connect(self._retheme)
        rv.addWidget(self.stack, 1)
        h.addWidget(right, 1)
        self.setCentralWidget(root)
        self.toast_w = W.Toast(root)
        W.glow_primary_buttons(root)  # RGB Studio-style glow under the accent buttons
        self.show_page(page)
        self._refresh_counts()
        self.setUpdatesEnabled(True)

    def _retheme(self, key):
        # runs from the theme button's click: do the rebuild once that click has fully returned
        QTimer.singleShot(0, self._do_retheme)

    def _do_retheme(self):
        self.editor.shutdown()  # detach the video engine before its window is destroyed
        self.settings._hold_audio(False)
        self._build("settings")
        W.style_title_bar(self, W.P["panel"])  # same color as the sidebar and top bar
        self.settings.show_page("look")
        self._update_status()  # (and the tray icon)

    def _sidebar(self) -> QWidget:
        P = W.P
        sb = QWidget()
        sb.setObjectName("sidebar")
        sb.setFixedWidth(262)
        v = QVBoxLayout(sb)
        v.setContentsMargins(14, 16, 14, 14)
        v.setSpacing(4)
        brand = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(app_icon(P).pixmap(30, 30))
        brand.addWidget(logo)
        name = QLabel("ClipVault")
        name.setObjectName("brand")
        brand.addWidget(name)
        brand.addStretch(1)
        v.addLayout(brand)
        v.addSpacing(10)

        # status card (keeps its height: on a short window the lists below scroll instead)
        card = self.status_card = QFrame()
        card.setObjectName("status")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(14, 12, 14, 12)
        cv.setSpacing(6)
        row = QHBoxLayout()
        self.dot = QLabel("●")
        self.state_lbl = QLabel("Waiting for game")
        self.state_lbl.setStyleSheet("font-weight: 700; font-size: 11.5pt;")
        row.addWidget(self.dot)
        row.addWidget(self.state_lbl, 1)
        cv.addLayout(row)
        grow = QHBoxLayout()
        self.game_lbl = QLabel()
        self.game_lbl.setObjectName("muted")
        grow.addWidget(self.game_lbl, 1)
        self.notgame_btn = QPushButton("Not a game?")
        self.notgame_btn.setObjectName("ghost")
        self.notgame_btn.setToolTip("ClipVault mistook this app for a game — stop recording it and never detect it again")
        self.notgame_btn.clicked.connect(self._confirm_not_a_game)
        grow.addWidget(self.notgame_btn)
        cv.addLayout(grow)
        self.hint_lbl = QLabel()
        self.hint_lbl.setObjectName("muted")
        self.hint_lbl.setStyleSheet("font-size: 9pt;")
        self.hint_lbl.setWordWrap(True)
        cv.addWidget(self.hint_lbl)
        cv.addSpacing(4)
        btns = QHBoxLayout()
        btns.setSpacing(6)
        self.buf_btn = QPushButton()
        self.buf_btn.clicked.connect(self.ctl.toggle_buffer)
        self.long_btn = QPushButton()
        self.long_btn.clicked.connect(self.ctl.recorder.toggle_long_recording)
        for b in (self.buf_btn, self.long_btn):
            b.setStyleSheet("padding-left: 8px; padding-right: 8px;")
        btns.addWidget(self.buf_btn, 1)
        btns.addWidget(self.long_btn, 1)
        cv.addLayout(btns)
        v.addWidget(card)
        v.addSpacing(6)

        # everything below scrolls when the window is short or there are many games
        side_scroll = QScrollArea()
        side_scroll.setWidgetResizable(True)
        side_scroll.setFrameShape(QFrame.NoFrame)
        side_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        side_scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        sw = QWidget()
        sv = QVBoxLayout(sw)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(4)
        sec = QLabel("LIBRARY")
        sec.setObjectName("section")
        sv.addWidget(sec)
        self.nav_group = QButtonGroup(self)
        self.nav_btns = {}
        for key, label, g in (("all", "All media", "library"), ("clips", "Clips", "film"), ("sessions", "Long recordings", "rec"),
                              ("screenshots", "Screenshots", "image"), ("favorites", "Favorites", "star"),
                              ("bookmarked", "Bookmarked", "flag"), ("linked", "Linked", "folder"),
                              ("trash", "Trash", "trash")):
            b = QPushButton(f"  {label}")
            b.setObjectName("nav")
            b.setCheckable(True)
            b.setIcon(icon(g, P["muted"]))
            b.setIconSize(QSize(16, 16))
            b.clicked.connect(lambda _=False, k=key: self._nav(k))
            self.nav_group.addButton(b)
            self.nav_btns[key] = b
            sv.addWidget(b)
        sec = QLabel("GAMES")
        sec.setObjectName("section")
        sv.addSpacing(6)
        sv.addWidget(sec)
        self.games_box = QVBoxLayout()
        self.games_box.setSpacing(2)
        sv.addLayout(self.games_box)
        sec2 = QLabel("ALBUMS")
        sec2.setObjectName("section")
        sv.addSpacing(6)
        sv.addWidget(sec2)
        self.albums_box = QVBoxLayout()
        self.albums_box.setSpacing(2)
        sv.addLayout(self.albums_box)
        new_album = QPushButton("  New album")
        new_album.setObjectName("nav")
        new_album.setIcon(icon("add", P["muted"]))
        new_album.clicked.connect(self._new_album)
        sv.addWidget(new_album)
        sv.addStretch(1)
        side_scroll.setWidget(sw)
        v.addWidget(side_scroll, 1)
        sb_set = QPushButton("  Settings")
        sb_set.setObjectName("nav")
        sb_set.setCheckable(True)
        sb_set.setIcon(icon("settings", P["muted"]))
        sb_set.clicked.connect(lambda: self.show_page("settings"))
        self.nav_group.addButton(sb_set)
        self.nav_btns["settings"] = sb_set
        v.addWidget(sb_set)
        v.addSpacing(6)
        st = QLabel("PC STORAGE")
        st.setObjectName("section")
        v.addWidget(st)
        self.storage_bar = QProgressBar()
        self.storage_bar.setFixedHeight(6)
        self.storage_bar.setRange(0, 1000)
        v.addWidget(self.storage_bar)
        self.storage_lbl = QLabel()
        self.storage_lbl.setObjectName("faint")
        v.addWidget(self.storage_lbl)
        return sb

    def _topbar(self) -> QWidget:
        tb = _TopBar()
        tb.setObjectName("topbar")
        tb.setFixedHeight(54)
        h = QHBoxLayout(tb)
        h.setContentsMargins(22, 0, 22, 0)
        h.setSpacing(18)
        hk = self.ctl.cfg.get("hotkeys")
        rec = self.ctl.recorder
        alt_s = int(self.ctl.cfg.get("recording.clip_alt_seconds", 300))
        alt_lbl = f"{alt_s // 60} min clip" if alt_s >= 60 else f"{alt_s} s clip"
        for combo, label, fn in ((hk["clip"], "Clip", rec.clip),
                                 (hk.get("clip_alt", ""), alt_lbl, lambda: rec.clip(alt_s)),
                                 (hk["long_recording"], "Long recording", rec.toggle_long_recording),
                                 (hk["bookmark"], "Bookmark", rec.bookmark), (hk["screenshot"], "Screenshot", rec.screenshot)):
            if not combo:
                continue
            b = QPushButton()
            b.setObjectName("ghost")
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(f"{label} (click to trigger now)")
            bl = QHBoxLayout(b)
            bl.setContentsMargins(6, 0, 6, 0)
            bl.setSpacing(6)
            for part in combo.split("+"):
                bl.addWidget(kbd(part))
            t = QLabel(label)
            t.setObjectName("muted")
            bl.addWidget(t)
            for w in b.findChildren(QLabel):
                w.ensurePolished()  # (measure with the real font)
            b.setFixedWidth(bl.sizeHint().width())
            b.setFixedHeight(34)
            b.clicked.connect(fn)
            h.addWidget(b)
            tb.entries.append(b)
        h.addStretch(1)
        self.mic_ind = QLabel()
        self.mic_ind.setObjectName("muted")
        h.addWidget(self.mic_ind)
        return tb

    def _rebuild_topbar(self):
        old = self.topbar
        self.topbar = self._topbar()
        self._right_layout.replaceWidget(old, self.topbar)
        old.deleteLater()

    def _promote_tray(self):
        """Windows 11 tucks new tray icons behind the ^ arrow. Put ours on the taskbar - once, so if you
        hide it again later, it stays hidden."""
        try:
            if promote_tray_icon():
                self.ctl.cfg.set("app.tray_promoted", True)
                self.tray.hide()  # re-add the icon so Explorer applies the change now
                self.tray.show()
        except Exception:
            pass

    def _build_tray(self):
        m = QMenu()
        m.addAction("Open ClipVault", self.bring_up)
        m.addSeparator()
        self.t_buf = m.addAction("Start recording", self.ctl.toggle_buffer)
        self.t_long = m.addAction("Start long recording", self.ctl.recorder.toggle_long_recording)
        m.addAction("Save clip now", self.ctl.recorder.clip)
        m.addSeparator()
        m.addAction("Quit", self.quit)
        self.tray.setContextMenu(m)
        self.tray.activated.connect(lambda r: self.bring_up() if r in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None)

    def _confirm_not_a_game(self):
        name = self.ctl.games.current
        if not name:
            return
        if W.ask(self, f"{name} isn't a game?", "ClipVault stops recording it now and ignores it from now on. You can "
                 "undo this in Settings → Recording → Games, under \"Never a game\".", "Not a game") \
                and self.ctl.games.current == name:
            self.ctl.not_a_game()

    # ------------------------------------------------------------------ navigation
    def _nav(self, key):
        self.library.set_view(key)
        self.show_page("library")
        self.nav_btns[key].setChecked(True)

    def show_page(self, page):
        w = {"library": self.library, "editor": self.editor, "settings": self.settings, "review": self.review}[page]
        if page != "editor" and self.stack.currentWidget() is self.editor:
            self.editor.leave()  # stop + release the file (so it can be moved/deleted)
        self.stack.setCurrentWidget(w)
        if page == "settings":
            self.nav_btns["settings"].setChecked(True)
        elif page == "library":
            self.nav_btns.get(self.library.view, self.nav_btns["all"]).setChecked(True)
            self.library.refresh()
            QTimer.singleShot(0, self.library.repaint_grid)  # after the video surface is gone

    def _new_album(self):
        from PySide6.QtWidgets import QInputDialog
        name, ok = QInputDialog.getText(self, "New album", "Album name:")
        if ok and name.strip():
            name = self.ctl.library.create_album(name)
            self.library.set_view("album:" + name)
            self.show_page("library")
            self.toast("Album created", "Right-click clips (or tick several) → Add to album")

    def _album_ctx(self, btn, pos, name):
        from PySide6.QtWidgets import QInputDialog
        m = QMenu(self)

        def rename():
            new, ok = QInputDialog.getText(self, "Rename album", "Album name:", text=name)
            if ok and new.strip() and self.ctl.library.rename_album(name, new):
                if self.library.view == "album:" + name:
                    self.library.set_view("album:" + " ".join(new.split())[:60])

        def delete():
            if W.ask(self, f"Delete the album “{name}”?", "The clips in it stay in your library, only the album goes.",
                     "Delete album"):
                self.ctl.library.delete_album(name)
                if self.library.view == "album:" + name:
                    self._nav("all")
        m.addAction("Rename…", rename)
        m.addAction("Delete album", delete)
        m.exec(btn.mapToGlobal(pos))

    def open_editor(self, item):
        self.ctl.library.mark_seen([item["id"]])
        if item["kind"] == "screenshot":
            from PySide6.QtGui import QDesktopServices
            from PySide6.QtCore import QUrl
            QDesktopServices.openUrl(QUrl.fromLocalFile(item["path"]))
            return
        self.show_page("editor")
        self.editor.load(item)

    def bring_up(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def toast(self, title, sub="", error=False, action=None, ms=0):
        if self.ctl.cfg.get("alerts.toast", True) or error or action or ms:
            self.toast_w.show_msg(title, sub, error, action, ms)

    def copy_for_discord(self, items: list[dict]):
        """Put copies on the clipboard that play for everyone and fit Discord's upload limit."""
        if self._sharing:
            self.toast("Still working on the last one", "It's ready in a moment", ms=4000)
            return
        self._sharing = True
        limit, lib = float(self.ctl.cfg.get("app.discord_mb", 10)), self.ctl.library
        self.toast("Getting it ready for Discord…", "You can keep using ClipVault", ms=3_600_000)

        def work():
            files, err = [], ""
            try:
                for it in items:
                    hdr = "" if it["kind"] == "screenshot" else lib._transfer(it)
                    files.append(it["path"] if it["kind"] == "screenshot"
                                 else str(share.make(it, limit, hdr, lib._white() if hdr else 203.0)))
            except share.TooLong:
                err = f"It's too long to fit in {limit:.0f} MB. Open it, cut out the best part and share that."
            except Exception as e:
                log.exception("copy for Discord failed")
                err = str(e)[:160]
            W.ui_call(lambda: done(files, err))

        def done(files, err):
            self._sharing = False
            if err:
                self.toast("Couldn't make a Discord copy", err, error=True, ms=8000)
                return
            md = QMimeData()
            md.setUrls([QUrl.fromLocalFile(f) for f in files])
            QApplication.clipboard().setMimeData(md)
            self.toast("Ready for Discord", "Click your chat and press Ctrl+V", ms=8000)
        threading.Thread(target=work, daemon=True, name="Discord").start()

    def normal_color_copy(self, items: list[dict]):
        """HDR videos -> new library items in normal colors, for apps that don't understand HDR."""
        if self._sharing:
            self.toast("Still working on the last one", "Try again when it's ready", ms=4000)
            return
        self._sharing = True
        lib, job = self.ctl.library, share.SdrCopy()
        self._sdr_job = job
        items = [dict(i) for i in items]

        def show(n, part):
            if self._sdr_job is job and not job.cancelled:
                self.toast(f"Making a normal-color copy… {part * 100:.0f}%",
                           f"{n + 1} of {len(items)}" if len(items) > 1 else "You can keep using ClipVault",
                           action=("Cancel", job.cancel), ms=3_600_000)
        show(0, 0)

        def work():
            made, err = [], ""
            try:
                for n, it in enumerate(items):
                    title = f"{nice_title(it)} (normal color)"
                    name = "".join(c for c in f"{Path(it['path']).stem} (normal color)" if c not in '<>:"/\\|?*')
                    folder = lib.folder(it["kind"], it.get("game"))
                    out, k = folder / f"{name}.mp4", 2
                    while out.exists():
                        out, k = folder / f"{name} {k}.mp4", k + 1
                    last = [0.0]

                    def progress(p, n=n, last=last):
                        if time.time() - last[0] > 1:
                            last[0] = time.time()
                            W.ui_call(lambda: show(n, p))
                    job.make(it["path"], out, lib._transfer(it) or "smpte2084", lib._white(), progress)
                    made.append(lib.add(out, it["kind"], it.get("game"), title=title, session_id=it.get("session_id"),
                                        bookmarks=[dict(b) for b in it.get("bookmarks") or []], hdr="tonemap", seen=True))
            except share.Cancelled:
                pass
            except Exception as e:
                log.exception("normal-color copy failed")
                err = str(e)[:160]
            W.ui_call(lambda: done(made, err))

        def done(made, err):
            self._sharing, self._sdr_job = False, None
            if err:
                self.toast("Couldn't make the copy", err, error=True, ms=8000)
            elif made:
                self.toast("Normal-color copy saved" if len(made) == 1 else f"{len(made)} normal-color copies saved",
                           "Use this one in After Effects and other apps",
                           action=("Show in folder", lambda: reveal(made[-1]["path"])), ms=12000)
            else:
                self.toast("Cancelled", "Nothing was saved", ms=3000)
        threading.Thread(target=work, daemon=True, name="Normal color").start()

    def trash(self, ids: list[str]):
        """Move to trash. No "are you sure": it can be undone, right there or later from Trash."""
        ids = [i for i in ids if self.ctl.library.get(i)]
        if ids:
            self.ctl.library.trash(ids)
            self.toast("Moved to trash" if len(ids) == 1 else f"Moved {len(ids)} to trash", "Changed your mind?",
                       action=("Undo", lambda: self.ctl.library.restore(ids)))

    # ------------------------------------------------------------------ status
    def _status(self) -> tuple[str, str, str, str]:
        """(kind, headline, game line, what to do) for the status card, in plain words."""
        r, cfg = self.ctl.recorder, self.ctl.cfg
        game = self.ctl.games.current or r.game
        key, long_key = cfg.get("hotkeys.clip"), cfg.get("hotkeys.long_recording")
        secs = int(cfg.get("recording.clip_seconds", 60))
        press = f"Press {key}" if key else "Click Clip at the top"
        length = f"{secs} seconds" if secs < 60 else "minute" if secs == 60 else f"{secs / 60:g} minutes"
        if r.long:
            does = "bookmarks a moment" if cfg.get("recording.session_key", "clip") == "bookmark" else "saves a clip"
            auto = bool(self.ctl.games.current and cfg.get("recording.full_session") and cfg.get("recording.mode") != "manual")
            return ("rec", f"Recording  {human_dur(time.time() - r.long.start)}", r.game or r.long.game,
                    f"Saving everything{' until you close the game' if auto else ''}." + (f" {key} {does}." if key else ""))
        if r.state == "buffering":
            return "rec", "Recording", r.game or "Your screen", f"{press} to save the last {length}."
        if r.state == "starting":
            return "wait", "Starting…", game or "", ""
        if r.state == "error":
            return "error", "Not recording", game or "", "Something went wrong. Press Start to try again."
        if cfg.get("recording.mode") == "auto" and not game:
            return "idle", "Not recording", "", "Starts by itself when you open a game."
        return "idle", "Not recording", game or "", f"Press Start, or {long_key} to record everything." if long_key \
            else "Press Start to record."

    def _update_status(self):
        P = W.P
        r = self.ctl.recorder
        kind, head, game, hint = self._status()
        self.state_lbl.setText(head)
        self.game_lbl.setText(f"🎮 {game}" if game and game != "Your screen" else game)
        self.game_lbl.setVisible(bool(game))
        self.hint_lbl.setText(hint)
        self.hint_lbl.setVisible(bool(hint))
        self.notgame_btn.setVisible(bool(self.ctl.games.current))
        details = (r.last_error if kind == "error" else r.status_line if kind == "rec" else "") or ""
        if details != self.status_card.toolTip():
            self.status_card.setToolTip(details)
        buffering = r.state in ("buffering", "starting")
        shown = (kind, buffering, bool(r.long))
        if shown != self._shown:  # (new icons and restyling cost real time on a slow PC: not every second)
            self._shown = shown
            col = {"rec": P["rec"], "wait": P["warn"], "error": P["warn"]}.get(kind)
            self.dot.setStyleSheet(f"color: {col or P['faint']}; font-size: 13pt;")
            self.status_card.setStyleSheet(
                f"QFrame#status {{ background: {_mix(P['panel'], col, .10) if col else P['panel2']}; border-radius: 12px; "
                f"border: 1px solid {_mix(P['panel'], col, .5) if col else P['border']}; }}")
            # one obvious button at a time: while everything is being recorded, that's "stop and save"
            self.buf_btn.setVisible(not r.long)
            self.buf_btn.setText(" Stop" if buffering else " Start")
            self.buf_btn.setIcon(icon("stop" if buffering else "play"))
            self.buf_btn.setToolTip("Stop recording" if buffering else "Keep the last minutes ready, so you can save a clip")
            self.long_btn.setText("Stop and save" if r.long else "Record all")
            self.long_btn.setToolTip("Save the recording now" if r.long else "One long video from now until you stop it")
            self.long_btn.setObjectName("rec" if r.long else "")
            self.long_btn.style().unpolish(self.long_btn)
            self.long_btn.style().polish(self.long_btn)
            self.t_buf.setText("Stop recording" if buffering else "Start recording")
            self.t_long.setText("Stop and save the long recording" if r.long else "Record all (long recording)")
            self.tray.setIcon(app_icon(P, recording=kind == "rec"))
        tip = f"ClipVault — {self.state_lbl.text()}" + (f" · {r.game}" if r.game else "")
        if tip != self.tray.toolTip():
            self.tray.setToolTip(tip)
        mic = self.ctl.audio.mic
        if mic and mic.error and r.state == "buffering":
            self.mic_ind.setText("🎙 Mic: not working")
            self.mic_ind.setToolTip(mic.error)
            self.mic_ind.setStyleSheet(f"color: {P['warn']};")
        elif mic and mic.gate is not None and r.state == "buffering":
            self.mic_ind.setToolTip("")
            on = mic.gate.is_open
            self.mic_ind.setText("🎙 Mic: hearing you" if on else "🎙 Mic: quiet")
            self.mic_ind.setStyleSheet(f"color: {P['ok'] if on else P['faint']};")
        else:
            self.mic_ind.setText("")

    def _refresh_counts(self):
        c = self.ctl.library.counts()
        labels = {"all": "All media", "clips": "Clips", "sessions": "Long recordings", "screenshots": "Screenshots",
                  "favorites": "Favorites", "bookmarked": "Bookmarked", "linked": "Linked", "trash": "Trash"}
        for k, l in labels.items():
            n = c.get(k, 0)
            self.nav_btns[k].setText(f"  {l}" + (f"   ·  {n}" if n else ""))
        while self.games_box.count():
            w = self.games_box.takeAt(0).widget()
            if w:
                w.deleteLater()
        for g, n, key in self.ctl.library.games()[:8]:
            b = QPushButton()
            b.setObjectName("nav")
            # long names ("Call of Duty: Modern Warfare 2019") get an ellipsis so the count stays visible
            b.setText(f"  {b.fontMetrics().elidedText(g, Qt.ElideRight, 118)}   ·  {n}")
            b.setIcon(icon("game", W.P["muted"]))
            b.setToolTip(g)
            b.clicked.connect(lambda _=False, g=g, key=key: (self.library.set_view("all", key, g), self.show_page("library")))
            self.games_box.addWidget(b)
        while self.albums_box.count():
            w = self.albums_box.takeAt(0).widget()
            if w:
                w.deleteLater()
        for name, n in self.ctl.library.albums():
            b = QPushButton()
            b.setObjectName("nav")
            b.setText(f"  {b.fontMetrics().elidedText(name, Qt.ElideRight, 118)}" + (f"   ·  {n}" if n else ""))
            b.setIcon(icon("folder", W.P["muted"]))
            b.setToolTip(name)
            b.setContextMenuPolicy(Qt.CustomContextMenu)
            b.customContextMenuRequested.connect(lambda pos, b=b, name=name: self._album_ctx(b, pos, name))
            b.clicked.connect(lambda _=False, name=name: (self.library.set_view("album:" + name), self.show_page("library")))
            self.albums_box.addWidget(b)
        threading.Thread(target=self._measure, daemon=True).start()  # (asks the disk: a sleeping one takes seconds)

    def _measure(self):
        try:
            u = self.ctl.library.usage()
        except Exception:
            return
        W.ui_call(lambda: self._show_storage(u))

    def _show_storage(self, u):
        d = u["disk"]
        if d["total"]:
            self.storage_bar.setValue(int(d["used"] / d["total"] * 1000))
        linked = f" · {human_size(u['linked'])} linked" if u.get("linked") else ""
        self.storage_lbl.setText(f"{human_size(u['library'])} in ClipVault{linked} · {human_size(d['free'])} free")

    def showEvent(self, e):
        super().showEvent(e)
        if self._behind:
            QTimer.singleShot(0, self._refresh_library)

    def _refresh_library(self):
        self._behind = not self.isVisible()
        if self._behind:  # in the tray, usually with a game running: catch up when the window is opened
            return
        self._refresh_counts()
        if self.stack.currentWidget() is self.library:
            self.library.refresh()
        elif self.stack.currentWidget() is self.review:
            self.review.refresh()

    # ------------------------------------------------------------------ events
    def _on_event(self, name, payload):
        if name == "library_changed":
            if payload and self.isVisible() and self.stack.currentWidget() is self.library:
                self.library.update_item(payload)
            self._lib_refresh.start()
        elif name == "scan_state":
            self.library.set_scanning(bool(payload))
            if not payload and self.stack.currentWidget() is self.settings:
                self.settings._refresh_storage()
        elif name == "toast":
            self.toast(*payload)
        elif name == "overlay":
            self.show_overlay(payload)
        elif name == "error":
            self.toast("Something went wrong", str(payload)[:160], error=True)
            if not self.isVisible():
                self.tray.showMessage("ClipVault", str(payload)[:200], QSystemTrayIcon.Warning, 5000)
        elif name in ("state", "status", "game", "long_recording"):
            self._update_status()
        elif name == "review":
            if not self.review.load(payload):
                return  # everything from that game is already gone: nothing to ask
            self.show_page("review")
            if payload.get("defer"):  # you're already in another game — don't steal focus
                self.tray.showMessage("ClipVault", f"{payload['game']} session ready to review",
                                      QSystemTrayIcon.Information, 4000)
            else:
                self.bring_up()

    # ------------------------------------------------------------------ window lifecycle
    def closeEvent(self, e):
        if not self._quitting and self.ctl.cfg.get("app.close_to_tray", True):
            e.ignore()
            self.editor.player.pause()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage("ClipVault is still running", "Recording continues in the tray. Right-click the icon to quit.",
                                      QSystemTrayIcon.Information, 3500)
            return
        self.quit()
        e.accept()

    def show_overlay(self, msg: dict, force: bool = False):
        """In-game pop-up — skipped while you're looking at ClipVault itself (the toast covers that)."""
        cfg = self.ctl.cfg
        if not force and (not cfg.get("app.overlay", True) or (self.isVisible() and self.isActiveWindow())):
            return
        if self._overlay is None:
            from .overlay import GameOverlay
            self._overlay = GameOverlay()
        self._overlay.show_msg(msg.get("kind", "clip"), msg.get("title", ""), msg.get("sub", ""), msg.get("screen"),
                               cfg.get("app.overlay_pos", "top-right"))

    def restart_for_update(self):
        self._relaunch = True
        self.quit()

    def _check_updates(self):
        from ..core import updater
        if not updater.can_update() or not self.ctl.cfg.get("app.auto_update_check", True):
            return
        import threading

        def work():
            try:
                info = updater.check()
            except Exception:
                return  # offline: the next check (in a few hours) tries again
            if info["available"] and not info["failed_before"]:
                W.ui_call(lambda: self._have_update(info))
        threading.Thread(target=work, daemon=True, name="UpdateCheck").start()

    def _have_update(self, info: dict):
        self.settings.show_update(info)
        if self.ctl.cfg.get("app.update_notified") == info["sha"]:
            return  # already told you about this one
        self._update_pending = info
        self._announce_update()

    def _announce_update(self):
        info = self._update_pending
        if info is None:
            self._upd_nag.stop()
            return
        if self.ctl.games.current or self.ctl.recorder.long:
            self._upd_nag.start()  # don't pop up over a game: try again once it's over
            return
        self._upd_nag.stop()
        self._update_pending = None
        self.ctl.cfg.set("app.update_notified", info["sha"])
        msg = f"ClipVault {info['version']} is ready — {info['message']}"[:200]
        if self.isVisible() and not self.isMinimized():
            self.toast("Update available", f"ClipVault {info['version']} — Settings → Advanced")
        else:  # in the tray: a Windows notification, click it to open the Updates card
            self._tray_opens_updates = True
            self.tray.showMessage("Update available", msg + "\nClick to update.", QSystemTrayIcon.Information, 15000)

    def _tray_message_clicked(self):
        if getattr(self, "_tray_opens_updates", False):
            self._tray_opens_updates = False
            self.bring_up()
            self.show_page("settings")
            self.settings.show_page("advanced")

    def quit(self):
        """Hide right away, finish saving any session/clip in the background, then exit."""
        if self._quitting:
            return
        self._quitting = True
        if self._sdr_job is not None:
            self._sdr_job.cancel()
        if self._overlay is not None:
            self._overlay.close()
        relaunch = getattr(self, "_relaunch", False)
        busy = self.ctl.recorder.long or self.ctl.recorder.busy()
        if busy:
            self.tray.showMessage("ClipVault", "Restarting — your recording finishes saving after the update" if relaunch
                                  else "Saving your recording before closing…", QSystemTrayIcon.Information, 4000)
        self.editor.shutdown()
        self.hide()
        import threading
        done = threading.Event()
        threading.Thread(target=lambda: (self.ctl.shutdown(defer=relaunch), done.set()), daemon=True).start()

        def poll():
            if done.is_set():
                self.tray.hide()
                if getattr(self, "_relaunch", False):
                    import subprocess
                    import os
                    # (PYINSTALLER_RESET_ENVIRONMENT: start as a fresh copy of the app, not as a child of this one)
                    subprocess.Popen([sys.executable, "--after-update"], close_fds=True,
                                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))
                QApplication.instance().quit()
            else:
                QTimer.singleShot(200, poll)
        poll()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.toast_w.isVisible():
            self.toast_w.move(self.centralWidget().width() - self.toast_w.width() - 24,
                              self.centralWidget().height() - self.toast_w.height() - 24)
