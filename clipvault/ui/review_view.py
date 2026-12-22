"""Post-game review: shown right after a game closes — keep, delete or clip what you just recorded."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFrame, QSizePolicy)

from .widgets import P, icon
from .library_view import Grid, human_dur, human_size


class ReviewView(QWidget):
    open_item = Signal(dict)
    done = Signal()

    def __init__(self, ctl):
        super().__init__()
        self.ctl = ctl
        self.data: dict | None = None
        self.session: dict | None = None
        v = QVBoxLayout(self)
        v.setContentsMargins(28, 22, 28, 18)
        v.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(2)
        self.title = QLabel()
        self.title.setObjectName("h1")
        self.sub = QLabel()
        self.sub.setObjectName("muted")
        self.sub.setWordWrap(True)
        col.addWidget(self.title)
        col.addWidget(self.sub)
        head.addLayout(col, 1)
        self.b_del_all = QPushButton(" Delete all")
        self.b_del_all.setObjectName("danger")
        self.b_del_all.setIcon(icon("trash", P["danger"]))
        self.b_del_all.clicked.connect(self._delete_all)
        head.addWidget(self.b_del_all, 0, Qt.AlignVCenter)
        done = QPushButton(" Keep and close")
        done.setObjectName("primary")
        done.setIcon(icon("check", P["on_accent"]))
        done.clicked.connect(self.done.emit)
        head.addWidget(done, 0, Qt.AlignVCenter)
        v.addLayout(head)

        # session card
        self.sess = QFrame()
        self.sess.setObjectName("card")
        self.sess.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        sh = QHBoxLayout(self.sess)
        sh.setContentsMargins(14, 14, 18, 14)
        sh.setSpacing(18)
        self.thumb = QLabel()
        self.thumb.setFixedSize(320, 180)
        self.thumb.setStyleSheet("background: #000; border-radius: 10px;")
        self.thumb.setAlignment(Qt.AlignCenter)
        sh.addWidget(self.thumb)
        info = QVBoxLayout()
        info.setSpacing(6)
        k = QLabel("WHOLE GAME")
        k.setStyleSheet(f"color: {P['rec']}; font-weight: 800; font-size: 8.5pt; letter-spacing: 1px;")
        info.addWidget(k)
        self.s_title = QLabel()
        self.s_title.setObjectName("h2")
        info.addWidget(self.s_title)
        self.s_meta = QLabel()
        self.s_meta.setObjectName("muted")
        self.s_meta.setWordWrap(True)
        info.addWidget(self.s_meta)
        info.addStretch(1)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.b_clip = QPushButton(" Watch && make clips")
        self.b_clip.setObjectName("primary")
        self.b_clip.setIcon(icon("cut", P["on_accent"]))
        self.b_clip.clicked.connect(self._open_session)
        self.b_fav = QPushButton(" Favorite")
        self.b_fav.setIcon(icon("star"))
        self.b_fav.clicked.connect(self._fav_session)
        self.b_del = QPushButton(" Delete")
        self.b_del.setObjectName("danger")
        self.b_del.setIcon(icon("trash", P["danger"]))
        self.b_del.clicked.connect(self._delete_session)
        for b in (self.b_clip, self.b_fav, self.b_del):
            btns.addWidget(b)
        btns.addStretch(1)
        info.addLayout(btns)
        sh.addLayout(info, 1)
        v.addWidget(self.sess)

        # clips
        self.clips = QWidget()
        cv = QVBoxLayout(self.clips)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(6)
        ch = QHBoxLayout()
        self.c_title = QLabel()
        self.c_title.setObjectName("h2")
        ch.addWidget(self.c_title)
        ch.addStretch(1)
        self.b_del_sel = QPushButton()
        self.b_del_sel.setObjectName("danger")
        self.b_del_sel.setIcon(icon("trash", P["danger"]))
        self.b_del_sel.clicked.connect(self._delete_selected)
        ch.addWidget(self.b_del_sel)
        cv.addLayout(ch)
        self.grid = Grid()
        self.grid.itemDoubleClicked.connect(lambda li: self.grid.item_dict(li) and self.open_item.emit(self.grid.item_dict(li)))
        self.grid.itemSelectionChanged.connect(self._selection)
        cv.addWidget(self.grid, 1)
        v.addWidget(self.clips, 1)
        self.fill = QWidget()  # (takes the clips' place, so the session card stays at the top)
        v.addWidget(self.fill, 1)

    def load(self, data: dict) -> bool:
        """Show what was recorded in the game that just closed. False when there's nothing left of it."""
        self.data = data
        self.grid.clearSelection()
        self.grid.set_check_mode(False)
        dur = (data.get("end") or data["start"]) - data["start"]
        self.title.setText(f"{data['game']}: your recordings are saved")
        self.sub.setText(f"Played {human_dur(dur)}. Delete what you don't want, or just close this. "
                         "Deleted videos stay in Trash for a while.")
        return self.refresh()

    def _left(self) -> tuple[dict | None, list[dict]]:
        """(session, clips) of this game that haven't been deleted."""
        lib, data = self.ctl.library, self.data or {"items": []}
        live = [i for i in (lib.get(x) for x in dict.fromkeys(data["items"])) if i and not i.get("trashed_at")]
        sess = next((i for i in live if i["id"] == data.get("session")), None)
        return sess, [i for i in live if i is not sess]

    def refresh(self) -> bool:
        """Show what's left now (after a delete, an undo, a finished thumbnail)."""
        sess, clips = self._left()
        self.session = sess
        self.sess.setVisible(bool(sess))
        if sess:
            from ..core.library import nice_title
            self.s_title.setText(nice_title(sess))
            n = len(sess.get("bookmarks") or [])
            self.s_meta.setText(f"{human_dur(sess.get('duration', 0))} · {human_size(sess.get('size', 0))}"
                                + (f" · {n} bookmark{'s' if n != 1 else ''}" if n else ""))
            self.s_meta.setToolTip(sess["path"])
            pm = QPixmap(sess.get("thumb") or "")
            if not pm.isNull():
                self.thumb.setPixmap(pm.scaled(320, 180, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
            else:
                self.thumb.setText("Making a preview…")
            self._sync_session_buttons()
        self.grid.set_items(clips)
        self.c_title.setText("1 clip or screenshot" if len(clips) == 1 else f"{len(clips)} clips and screenshots")
        self.clips.setVisible(bool(clips))
        self.fill.setVisible(not clips)
        self.b_del_all.setVisible(len(clips) + bool(sess) > 1)
        self._selection()
        return bool(sess or clips)

    def _selection(self):
        n = len(self.grid.selectedItems())
        self.b_del_sel.setText(f" Delete {n} selected")
        self.b_del_sel.setVisible(n > 0)

    def _sync_session_buttons(self):
        s = self.ctl.library.get(self.session["id"]) if self.session else None
        if not s:
            return
        self.b_fav.setText(" Favorited" if s.get("favorite") else " Favorite")
        self.b_fav.setIcon(icon("star_on" if s.get("favorite") else "star", "#ffd54a" if s.get("favorite") else None))

    def _open_session(self):
        if self.session:
            self.open_item.emit(self.ctl.library.get(self.session["id"]) or self.session)

    def _fav_session(self):
        s = self.ctl.library.get(self.session["id"])
        if s:
            self.ctl.library.update(s["id"], favorite=not s.get("favorite"))
            self._sync_session_buttons()

    def _trash(self, ids: list[str]):
        if not ids:
            return
        self.window().trash(ids)  # (with an Undo: no "are you sure" on top of this)
        if not self.refresh():
            self.done.emit()  # nothing left to decide: don't leave an empty page behind

    def _delete_session(self):
        self._trash([self.session["id"]] if self.session else [])

    def _delete_selected(self):
        self._trash([li.data(Qt.UserRole) for li in self.grid.selectedItems()])

    def _delete_all(self):
        sess, clips = self._left()
        self._trash([i["id"] for i in clips + ([sess] if sess else [])])
