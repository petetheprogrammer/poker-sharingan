"""View-only by default. Touch uses the original per-gesture screen verification."""
import io
from math import ceil
from threading import Event
from time import monotonic
from panels import *
from fast_equity import SAMPLES, library
from insights import demo_summary, summary
from live_stats import calculate_batch
from showdown import LiveOdds
from tab_coach import TabCoach, open_tab
from rebet_recovery import blind_label, parse_blinds
from screen_picker import choose_screen
from screen_share import Display, ScreenShare, STARTING, HIDDEN, SLOW
from web_share import Layout, PAUSED, STALE, FRESH_FOR
from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QDialog, QLineEdit, QStackedWidget
from PySide6.QtGui import QRadialGradient
import live as backend


def practice_frames(stop):
    for frame in e.demo_frames(stop):
        yield frame
        if stop.wait(6):
            break


def practice_data(jpeg):
    with e.Image.open(io.BytesIO(jpeg)) as img:
        qr = backend.zxingcpp.read_barcodes(img.convert("L"), formats=backend.zxingcpp.BarcodeFormat.QRCode)
    return backend.read_hand_qr(qr[0].text) if qr else None


class Preview(QWidget):
    def __init__(self, live):
        super().__init__()
        self.live = live
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(196, 275)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        self.setAccessibleName("Phone preview")
        self.reset()

    def reset(self, msg="Waiting for iPhone"):
        self.zoom = 100
        self.table = False
        self.pan = None
        self.fx = self.fy = .5
        self.msg = msg
        self.jpeg, self.demo = None, None
        self.pix = QPixmap()
        self.bounds = QRectF()
        self.updateGeometry()
        if hasattr(self.live, "preview"):
            self.live.update_zoom()
            self.live.host.arrange()
        self.update()

    def present(self, jpeg, demo=False, table=False):
        old_size = self.pix.size()
        if demo:
            self.demo = practice_data(jpeg)
        elif not self.pix.loadFromData(jpeg, "BMP" if jpeg.startswith(b"BM") else "JPEG"):
            self.reset("Frame unavailable")
            return
        self.jpeg = jpeg
        if self.pix.size() != old_size or self.table != table or demo:
            self.table = table
            value = self.live.host.settings.value(self.zoom_key(), 110 if table else 100, int)
            self.fx = self.fy = .5
            self.set_zoom(100 if demo else value, save=False)
        self.update()

    def zoom_key(self):
        return "preview/tableZoom" if self.table else "preview/phoneZoom"

    def image_size(self):
        host = self.live.host
        aspect = (self.pix.width() / self.pix.height() if not self.pix.isNull()
                  else 376/610 if self.demo else 960/2080)
        h = min(host.height(), (host.width()-620)/aspect) * self.zoom / 100
        return h * aspect, h

    def sizeHint(self):
        width, _ = self.image_size()
        return QSize(min(ceil(width), self.live.host.width()-620), 275)

    def image_rect(self):
        w, h = self.image_size()
        return QRectF((self.width()-w)*self.fx, (self.height()-h)*self.fy, w, h)

    def set_zoom(self, value, save=True):
        if save and (self.demo or not self.jpeg):
            return
        self.live.cancel_touch()
        self.pan = None
        self.zoom = min(200, max(100, value))
        if self.zoom == 100:
            self.fx = self.fy = .5
        if save:
            self.live.host.settings.setValue(self.zoom_key(), self.zoom)
        self.live.host.arrange()
        self.live.update_zoom()
        self.bounds = QRectF()
        self.update()

    def shift(self, dx, dy):
        w, h = self.image_size()
        if w > self.width() + 1:
            self.fx = max(0., min(1., self.fx - dx/(w-self.width())))
        if h > self.height() + 1:
            self.fy = max(0., min(1., self.fy - dy/(h-self.height())))
        self.bounds = QRectF()
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect())
        p.fillRect(r, QColor("#080d13"))
        if self.demo:
            self.draw_demo(p)
        elif self.jpeg:
            # Keep the full destination rectangle, including the clipped edges,
            # so touch always maps back to the original phone frame.
            self.bounds = self.image_rect()
            p.drawPixmap(self.bounds, self.pix, QRectF(self.pix.rect()))
        else:
            self.draw_empty(p, r)
        p.end()

    def draw_empty(self, p, r):
        mid = r.height() / 2
        scale = min(1.18, r.width()/350, r.height()/540)
        p.save()
        p.translate(r.width()/2, mid-43*scale)
        p.scale(scale, scale)
        glow = QRadialGradient(QPointF(0, 0), 244)
        glow.setColorAt(0, QColor("#123b37"))
        glow.setColorAt(1, QColor("#080d13"))
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(), 244, 244)
        p.setBrush(Qt.NoBrush)
        for radius, opacity in ((96, 49), (119, 29), (142, 18), (165, 10)):
            p.setPen(QPen(QColor(102, 232, 186, opacity), 1))
            p.drawEllipse(QPointF(), radius, radius)
        surface = QLinearGradient(-42, -80, 42, 80)
        surface.setColorAt(0, QColor("#194745"))
        surface.setColorAt(1, QColor("#0c191f"))
        p.setPen(QPen(QColor("#588681"), 2))
        p.setBrush(surface)
        p.drawRoundedRect(QRectF(-42, -80, 84, 160), 16, 16)
        p.setBrush(QColor("#070e14"))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(QRectF(-14, -73, 28, 7), 4, 4)
        p.setBrush(QColor("#6c9c96"))
        p.drawRoundedRect(QRectF(-14, 71, 28, 2), 1, 1)
        p.drawPixmap(-20, -20, logo(40))
        p.restore()
        y = mid + 61*scale
        text(p, QRectF(0, y, r.width(), 29), self.msg, 18, "#e1eeef", True, Qt.AlignCenter)
        text(p, QRectF(0, y+31, r.width(), 23), "USB  ·  Screen Mirroring", 13, "#98b2bb", False, Qt.AlignCenter)

    def draw_demo(self, p):
        data = self.demo
        turn = bool(data["board"])
        scale = min(self.width()/376, self.height()/610)
        p.translate((self.width()-376*scale)/2, (self.height()-610*scale)/2)
        p.scale(scale, scale)
        text(p, QRectF(0, 16, 376, 24), "PRACTICE TABLE     /     " + ("02" if turn else "01"),
             13, "#79dcc0", True, Qt.AlignCenter)
        r = QRectF(37, 74, 302, 454)
        p.setPen(QPen(QColor("#354458"), 11))
        grad = QLinearGradient(30, 40, 350, 560)
        grad.setColorAt(0, QColor("#106354"))
        grad.setColorAt(1, QColor("#0a302d"))
        p.setBrush(grad)
        p.drawRoundedRect(r, 150, 150)
        p.setPen(QPen(QColor("#509b83"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r.adjusted(13, 13, -13, -13), 140, 140)
        text(p, QRectF(0, 216, 376, 30), "Pot   " + ("750" if turn else "150"), 18, "#fbfffd", True, Qt.AlignCenter)
        for i in range(5):
            card(p, 79+45*i, 264, 38, 52, data["board"][i] if i < len(data["board"]) else "")
        text(p, QRectF(0, 331, 376, 25), "50 / 100     •     NO LIMIT", 12, "#9acad0", True, Qt.AlignCenter)
        for i, (x, y) in enumerate(((188, 520), (55, 405), (55, 165), (188, 77), (321, 165), (321, 405))):
            rect = QRectF(x-49, y-24, 98, 48)
            p.setBrush(QColor("#14202a"))
            p.setPen(QPen(QColor("#64e8bd" if i == 0 else "#354957"), 2))
            p.drawRoundedRect(rect, 12, 12)
            who = ["You", "Seat 1", "Seat 2", "Dealer", "Small blind", "Big blind"][i]
            last = (["Raised 250", "Folded", "Folded", "Folded", "Folded", "Bet 200"] if turn else
                    ["To act", "10,000", "10,000", "10,000", "Posted 50", "Posted 100"])[i]
            if turn and not i:
                last = "To act"
            text(p, QRectF(x-49, y-22, 98, 20), who, 13, "#f0f7fc", True, Qt.AlignCenter)
            text(p, QRectF(x-49, y-1, 98, 20), last, 12, "#80debb" if i == 0 else "#b1c1d7", False, Qt.AlignCenter)
        for i, key in enumerate(data["hole_cards"]):
            card(p, 136+i*55, 419, 49, 65, key)
        text(p, QRectF(0, 567, 376, 25), "Demo hands rotate every 10 seconds", 13, "#93a5b9", False, Qt.AlignCenter)

    def position(self, event, clamp=False):
        r, pt = self.bounds, event.position()
        if r.isEmpty() or (not clamp and not r.contains(pt)):
            return None
        return tuple(max(0, min(1, value)) for value in
                     ((pt.x()-r.x())/r.width(), (pt.y()-r.y())/r.height()))

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton and self.zoom > 100 and not self.live.touch:
            self.pan = event.position()
        elif event.button() == Qt.LeftButton and self.pan is None:
            self.live.press(self.position(event))

    def mouseMoveEvent(self, event):
        if self.pan is not None:
            delta = event.position() - self.pan
            self.pan = event.position()
            self.shift(delta.x(), delta.y())
        elif self.live.touch and (pos := self.position(event, True)):
            self.live.touch.move(pos)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.RightButton:
            self.pan = None
        elif event.button() == Qt.LeftButton and self.live.touch:
            self.live.touch.release(self.position(event, True))

    def wheelEvent(self, event):
        if self.live.touch or self.demo or not self.jpeg or self.pan is not None:
            return
        step = event.angleDelta().y()
        if event.modifiers() & Qt.ControlModifier and step:
            self.set_zoom(self.zoom + (10 if step > 0 else -10))
        else:
            self.shift(event.angleDelta().x() / 2, step / 2)

    def resizeEvent(self, event):
        self.bounds = QRectF()
        self.pan = None
        self.live.cancel_touch()

    def focusOutEvent(self, event):
        self.pan = None
        self.live.cancel_touch()


class Shortcut(QPushButton):
    def __init__(self, icon, name, description, action, tone):
        super().__init__()
        self.icon_name, self.name, self.description, self.tone = icon, name, description, tone
        self.clicked.connect(lambda: action())
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(67)
        self.setAccessibleName(name)
        self.setToolTip(description)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width()
        p.setPen(Qt.NoPen)
        if self.underMouse() or self.hasFocus():
            p.setBrush(QColor(C["hover"]))
            p.drawRoundedRect(QRectF(self.rect()), 10, 10)
        tint = QColor(C[self.tone])
        tint.setAlpha(25)
        p.setBrush(tint)
        p.drawRoundedRect(QRectF(6, 13, 41, 41), 12, 12)
        p.drawPixmap(16, 23, glyph(self.icon_name, C[self.tone], 21))
        text(p, QRectF(60, 9, w-80, 24), self.name, 15, C["ink"], True)
        text(p, QRectF(60, 33, w-70, 23), self.description, 13, C["dim"])
        p.drawPixmap(w-21, 15, glyph("next", C["muted"], 15))
        p.end()


class BlindDialog(QDialog):
    """Desktop ReBet stakes for this Coach session."""

    def __init__(self, parent, current):
        super().__init__(parent)
        self.setWindowTitle("ReBet blinds")
        self.setFixedWidth(450)
        self.value = current
        body = layout(self, gap=13, inset=20)
        body.addWidget(label("Table blinds", "title"))
        body.addWidget(label("Set the stakes for screen and tab sharing. Coach will check them "
                             "against visible posts. Restarting Coach returns to Auto.", "dim", True))
        presets = row(8)
        for pair in ((25, 50), (50, 100), (250, 500)):
            preset = button(blind_label(pair), lambda value=pair: self.fill(value))
            preset.setAutoDefault(False)
            presets.addWidget(preset, 1)
        body.addLayout(presets)
        fields = row(12)
        self.small, self.big = QLineEdit(), QLineEdit()
        for name, field in (("Small blind", self.small), ("Big blind", self.big)):
            col = layout(gap=5)
            caption = label(name, "bold")
            caption.setBuddy(field)
            field.setAccessibleName(name)
            field.setMinimumHeight(37)
            col.addWidget(caption)
            col.addWidget(field)
            fields.addLayout(col, 1)
        body.addLayout(fields)
        self.error = label("", "alert", True)
        self.error.hide()
        body.addWidget(self.error)
        bottom = row(8)
        self.auto_button = button("Use Auto", self.automatic)
        bottom.addWidget(self.auto_button)
        bottom.addStretch()
        bottom.addWidget(button("Cancel", self.reject))
        self.apply_button = button("Apply blinds", self.apply, kind="primary")
        bottom.addWidget(self.apply_button)
        body.addLayout(bottom)
        for control in self.findChildren(QPushButton):
            control.setAutoDefault(False)
        self.apply_button.setDefault(True)
        self.fill(current or (25, 50))
        self.small.setFocus()
        self.small.selectAll()

    def fill(self, values):
        self.error.hide()
        for field, value in zip((self.small, self.big), values):
            field.setText(f"{value//100}.{value%100:02d}")

    def automatic(self):
        self.value = None
        self.accept()

    def apply(self):
        try:
            self.value = parse_blinds(self.small.text(), self.big.text())
        except ValueError as exc:
            self.error.setText(str(exc))
            self.error.show()
            self.adjustSize()
            return
        self.accept()


class Live(QWidget):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self.session = self.touch = None
        self.enabling = None
        self.await_status_until = 0
        self.touch_generation = None
        self.demo = False
        self.web = False
        self.screen_input = None
        self.manual_blinds = None
        self.saved_layout = None
        self.demo_stats = self.demo_key = None
        self.feedback_until = 0
        self.pending = []
        self.retry = 0
        info = layout(self, gap=12)
        self.preview = Preview(self)
        self.preview.hide()
        bar = row(6)
        self.screen_button = button("Share screen", self.select_screen, "monitor", "primary",
                                    tip="Share a window, display or area with Coach")
        bar.addWidget(self.screen_button)
        self.share = button("Share tab", self.toggle_tab, "browser", "normal",
                            tip="Share a Chrome tab with Coach")
        bar.addWidget(self.share)
        self.unlock = button("Enable touch", icon="lock", kind="normal",
                             tip="Enable manual taps and drags on this iPhone")
        self.unlock.setCheckable(True)
        self.unlock.toggled.connect(self.update_touch)
        self.unlock.clicked.connect(self.toggle_touch)
        bar.addWidget(self.unlock)
        self.auto_fold = button("Auto-fold off", tip="Fold after a two-second countdown when Coach recommends it")
        self.auto_fold.setCheckable(True)
        self.auto_fold.toggled.connect(self.toggle_auto_fold)
        self.auto_fold.hide()
        bar.addWidget(self.auto_fold)
        self.auto_play = button("Auto-play off", tip="Execute verified recommendations in this shared window")
        self.auto_play.setCheckable(True)
        self.auto_play.toggled.connect(self.toggle_auto_play)
        self.auto_play.hide()
        bar.addWidget(self.auto_play)
        self.pause = button("Pause", self.toggle, "pause")
        bar.addWidget(self.pause)
        self.zoom_hint = label("", "dim")
        self.zoom_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        bar.addWidget(self.zoom_hint, 1)
        self.smaller = button(icon="minus", action=lambda: self.preview.set_zoom(self.preview.zoom-10),
                              tip="Zoom out")
        self.percent = label("100%", "bold")
        self.percent.setFixedWidth(50)
        self.percent.setAlignment(Qt.AlignCenter)
        self.bigger = button(icon="plus", action=lambda: self.preview.set_zoom(self.preview.zoom+10),
                             tip="Zoom in")
        self.fit = button("Fit", lambda: self.preview.set_zoom(100), tip="Show the full preview")
        self.fit.setFixedWidth(49)
        self.full = button("Full screen", host.toggle_fullscreen, "expand", tip="Toggle full screen · F11")
        for widget in (self.smaller, self.percent, self.bigger, self.fit, self.full):
            bar.addWidget(widget)
        info.addLayout(bar)
        self.update_zoom()
        self.hero = Recommendation("Live coach")
        info.addWidget(self.hero)
        self.stack = QStackedWidget()
        info.addWidget(self.stack, 1)
        welcome = QWidget()
        grid = layout(welcome, horizontal=True, gap=15)
        recent = panel()
        col = layout(recent, gap=6, inset=(15, 11, 12, 13))
        top = heading("history", "Recent decisions")
        top.addWidget(button("View all", lambda: self.host.go(1), kind="link"))
        col.addLayout(top)
        self.hands = hand_list()
        self.hands.itemClicked.connect(self.open_hand)
        self.hands.itemActivated.connect(self.open_hand)
        col.addWidget(self.hands, 1)
        self.empty = label("Completed hands will show up here.", "dim", True)
        col.addWidget(self.empty)
        grid.addWidget(recent, 11)
        quick = panel()
        options = layout(quick, gap=4, inset=(14, 17, 14, 14))
        options.addLayout(heading("bolt", "Quick start"))
        options.addSpacing(4)
        for idx, parts in enumerate((
                ("play", "Try live demo", "Watch two example hands", lambda: self.start(True), "accent"),
                ("book", "Practice saved hands", "Choose a move, then compare", self.host.practice, "gold"))):
            if idx:
                options.addWidget(rule())
            options.addWidget(Shortcut(*parts))
        options.addStretch()
        native = library() is not None
        self.engine_note = label(
            f"CPU odds   ·   {SAMPLES:,} simulations" if native else "CPU odds   ·   8,192 simulations", "accent")
        self.engine_detail = label(
            "Exact heads-up equity from the flop onward." if native else
            "Using the fallback calculator for all table sizes.", "small", True)
        options.addWidget(self.engine_note)
        options.addWidget(self.engine_detail)
        options.addSpacing(6)
        self.summary = panel("well")
        stats = layout(self.summary, True, 6, (8, 12, 8, 12))
        self.figures = []
        for title in ("Hands", "Decisions", "Starred"):
            value = label("", "title")
            caption = label(title, "dim")
            group = layout(gap=3)
            for line in (value, caption):
                line.setAlignment(Qt.AlignCenter)
                group.addWidget(line)
            self.figures.append(value)
            stats.addLayout(group, 1)
        options.addWidget(self.summary)
        grid.addWidget(scroll(quick), 9)
        self.stack.addWidget(welcome)
        play = QWidget()
        active = layout(play, gap=12)
        self.odds = LiveOdds()
        active.addWidget(self.odds)
        lower = row(15)
        active.addLayout(lower, 1)
        self.mix = Mix()
        self.feed = Feed()
        lower.addWidget(self.mix, 10)
        lower.addWidget(self.feed, 11)
        self.stack.addWidget(play)
        self.feedback = label("", "dim", True)
        self.feedback.setMinimumHeight(22)
        self.feedback.setMaximumHeight(42)
        footer = row(10)
        self.blind_button = button("Blinds · Auto", self.choose_blinds,
                                   tip="Set ReBet blinds for screen or Chrome tab sharing")
        footer.addWidget(self.blind_button)
        footer.addWidget(self.feedback, 1)
        self.timing = label("", "small")
        self.timing.setToolTip("Read measures frame arrival through table recognition. "
                               "Live and Prepared measure the time after verification to calculate or match a move.")
        self.timing_at = 0
        self.timing_move = None
        footer.addWidget(self.timing)
        info.addLayout(footer)
        self.player_memory = label("", "small", True)
        self.player_memory.setToolTip("Current hand and session totals. Hands save on the next deal or "
                                      "when sharing stops. Open History for player profiles and settings.")
        self.player_memory.hide()
        info.addWidget(self.player_memory)
        self.timer = QTimer(self)
        self.timer.setInterval(25)
        self.timer.timeout.connect(self.poll)
        self.last = None
        self.shown = None

    @property
    def sharing(self):
        return self.web or self.screen_input is not None

    def sync_preview(self):
        visible = self.host.page() == 0 and (self.demo or self.unlock.isChecked())
        if visible == (not self.preview.isHidden()):
            return
        self.preview.setVisible(visible)
        self.shown = None
        if visible:
            self.update_zoom()
            self.host.arrange()
        else:
            self.preview.reset()

    def update_zoom(self):
        zoom = self.preview.zoom
        visible = not self.preview.isHidden() and not self.demo
        ready = visible and bool(self.preview.jpeg)
        for control in (self.smaller, self.percent, self.bigger, self.fit):
            control.setVisible(visible)
        self.percent.setText(f"{zoom}%" if ready else "Fit")
        self.smaller.setEnabled(ready and zoom > 100)
        self.bigger.setEnabled(ready and zoom < 200)
        self.fit.setEnabled(ready and zoom > 100)
        self.percent.setToolTip("Scroll or right-drag to pan. Ctrl+scroll to zoom.")
        self.zoom_hint.setText("Scroll or right-drag to pan" if ready and zoom > 100 and self.width() >= 800 else "")

    def resizeEvent(self, event):
        self.fit_toolbar()
        compact = self.height() < 695
        self.engine_note.setVisible(not compact)
        self.engine_detail.setVisible(not compact)
        self.hero.setFixedHeight(226 if compact else 264)
        self.odds.setFixedHeight(85 if compact else 96)

    def fit_toolbar(self):
        narrow = self.width() < 940
        self.full.setText("" if narrow else " Exit full screen" if self.host.isFullScreen() else " Full screen")
        self.full.setFixedWidth(38 if narrow else 153)
        self.screen_button.setText(" Change source" if self.screen_input else " Share screen")
        self.share.setText("" if self.width() < (650 if self.sharing else 695)
                           else " Use iPhone" if self.sharing else " Share tab")
        self.update_touch()
        self.update_zoom()
        self.pause.setText(" Stop sharing" if self.sharing else " End demo" if self.demo else
                           " Pause" if self.session else " Resume")
        self.pause.setToolTip(self.pause.text().strip())

    def open_hand(self, item):
        ident = item.data(Qt.UserRole)["id"]
        self.host.go(1)
        self.host.archive.open_id(ident)

    def recent(self):
        history = self.host.archive.items
        counts = (len(history), sum(rec.get("decisions", 0) for rec in history),
                  sum(rec["star"] for rec in history))
        for field, value in zip(self.figures, counts):
            field.setText(f"{value:,}")
        items = [it for it in history if it["action"]]
        self.hands.clear()
        self.empty.setVisible(not items)
        for rec in items:
            add_hand(self.hands, {**rec, "stage":rec["decision_street"]})

    def feedback_msg(self, msg):
        self.feedback.setText(msg)
        self.feedback.setToolTip(msg)
        self.feedback_until = monotonic() + 4

    def choose_blinds(self):
        if self.screen_input and self.screen_input.spin:
            self.feedback_msg("Spin & Go blinds follow the tournament level.")
            return
        dialog = BlindDialog(self.host, self.manual_blinds)
        try:
            if dialog.exec() == QDialog.Accepted:
                self.set_blinds(dialog.value)
        finally:
            dialog.deleteLater()

    def set_blinds(self, blinds):
        if self.manual_blinds == blinds:
            return
        self.manual_blinds = blinds
        self.blind_button.setText("Blinds · " + blind_label(blinds))
        self.blind_button.setAccessibleName(self.blind_button.text())
        if self.sharing and self.session:
            self.session.set_blinds(blinds)
            self.last = None
            self.poll()
        self.feedback_msg("ReBet blinds · " + blind_label(blinds))

    def update_touch(self):
        if not self.unlock.isChecked():
            self.cancel_touch()
        self.unlock.setText("" if self.width() < 800 else " Enabling…" if self.enabling else
                            " Touch on" if self.unlock.isChecked() else " Enable touch")
        self.unlock.setProperty("glyph", "unlock" if self.unlock.isChecked() else "lock")
        paint_icon(self.unlock)
        self.preview.setCursor(Qt.PointingHandCursor if self.unlock.isChecked() else Qt.ArrowCursor)

    def lock_touch(self):
        if self.enabling:
            self.enabling.set()
            self.enabling = None
            self.await_status_until = 0
            self.update_touch()
        self.unlock.setChecked(False)
        self.cancel_touch()

    def toggle_touch(self, checked):
        if not checked:
            return self.feedback_msg("Touch off in Coach. PhoneUse input stays on.")
        session = self.session
        latest = session.latest_frame if session else None
        if not latest or monotonic() - latest[2] > 2 or self.demo or self.sharing or self.host.page() != 0:
            self.lock_touch()
            return self.feedback_msg("Connect your iPhone and open Live table first.")
        issue = session.phone_input_status()
        if issue == "":
            self.touch_generation = session.stream_generation
            return self.feedback_msg("Touch on. Click to tap or drag to swipe.")
        self.unlock.setChecked(False)
        if issue != "Input off":
            return self.feedback_msg(issue or "Waiting for PhoneUse input status.")

        # The shared input switch belongs to PhoneUse. Never request agent
        # permission or make the preview interactive before live status agrees.
        request = self.enabling = Event()
        self.touch_generation = session.stream_generation
        self.unlock.setEnabled(False)
        self.update_touch()
        self.feedback_msg("Turning on manual input in PhoneUse…")

        def finished(ok, result):
            if self.enabling is not request or self.session is not session:
                return
            if not ok:
                self.lock_touch()
                self.feedback_msg(result)
            else:
                self.await_status_until = monotonic() + 3
            self.poll()

        self.host.work(lambda: e.enable_phone_input(request), finished)

    def sync_touch(self, jpeg, issue):
        ready = bool(self.session and jpeg and not self.demo and not self.sharing
                     and self.host.page() == 0)
        if (self.enabling or self.unlock.isChecked()) and (
                not ready or self.session.stream_generation != self.touch_generation):
            self.lock_touch()
            self.feedback_until = 0
        if self.enabling:
            if issue not in ("", "Input off"):
                self.lock_touch()
                self.feedback_msg(issue or "Touch unavailable. Check your phone connection.")
            elif self.await_status_until and issue == "":
                self.enabling = None
                self.await_status_until = 0
                self.unlock.setChecked(True)
                self.feedback_msg("Touch on. Click to tap or drag to swipe.")
            elif self.await_status_until and monotonic() >= self.await_status_until:
                self.lock_touch()
                self.feedback_msg("PhoneUse hasn't confirmed input. Click Enable touch to try again.")
        elif issue != "" and self.unlock.isChecked():
            self.lock_touch()
            self.feedback_msg(issue or "Touch unavailable.")
        self.unlock.setEnabled(ready and self.enabling is None)

    def cancel_touch(self):
        if self.touch:
            self.touch.cancel()

    def press(self, point):
        session = self.session
        if not (self.unlock.isChecked() and point and self.preview.jpeg and session) or self.touch or self.demo or self.sharing:
            return
        with session.change:
            if not session.latest_frame or monotonic() - session.latest_frame[2] > 2:
                self.lock_touch()
                return self.feedback_msg("Touch paused. Waiting for fresh video.")
        issue = session.phone_input_status()
        if issue is None or issue:
            return self.feedback_msg(issue or "Phone input is unavailable.")
        touch = self.touch = e.PhoneTouch(point, self.preview.jpeg, session.stop)

        def sent(ok, value):
            if self.touch is touch:
                self.touch = None
            if session is self.session and value:
                self.feedback_msg("Touch sent" if ok else value)
        self.host.work(touch.send, sent)

    def toggle(self):
        if self.session and not self.demo:
            self.stop()
        else:
            self.start()

    def toggle_auto_fold(self, armed):
        if getattr(self.session, "auto_fold", None) is not None:
            self.session.arm_auto_fold(armed)
        if armed:
            self.auto_play.setChecked(False)
        self.auto_fold.setText("Auto-fold on" if armed else "Auto-fold off")

    def toggle_auto_play(self, armed):
        if getattr(self.session, "window_actions", None) is not None:
            self.session.arm_window_action(armed)
        if armed:
            self.auto_fold.setChecked(False)
        self.auto_play.setText("Auto-play on" if armed else "Auto-play off")

    def toggle_tab(self):
        if self.sharing:
            self.start()
            return
        self.saved_layout = Layout.restore(self.host.settings.value("chrome/layout", "", str))
        try:
            session = TabCoach(self.saved_layout, blinds=self.manual_blinds)
        except (OSError, ValueError, RuntimeError):
            self.feedback_msg("Couldn't start tab sharing. Check the local Coach installation.")
            return
        self.begin_share(session)
        try:
            open_tab(session.share.url)
        except OSError:
            self.stop()
            self.feedback_msg("Couldn't open Chrome. Start Chrome and click Share tab again.")

    def select_screen(self):
        self.auto_play.setChecked(False)
        self.cancel_touch()
        try:
            target = choose_screen(self.host)
            if target is None:
                return
            source = ScreenShare(target)
            session = TabCoach(source=source, blinds=self.manual_blinds)
        except (OSError, ValueError, RuntimeError):
            self.feedback_msg("Couldn't start screen sharing. Check the selected display and try again.")
            return
        self.begin_share(session, source)

    def begin_share(self, session, source=None):
        if self.session:
            self.stop()
        self.web = source is None
        self.screen_input = source
        self.session = session
        if hasattr(session, "remember_players") and hasattr(self.host.archive, "remember"):
            session.remember_players(self.host.archive.remember.isChecked())
        self.lock_touch()
        self.unlock.hide()
        self.auto_fold.setVisible(getattr(session, "auto_fold", None) is not None)
        self.auto_play.setVisible(getattr(session, "window_actions", None) is not None)
        self.share.setProperty("glyph", "phone")
        self.share.setToolTip("Stop sharing and reconnect to iPhone")
        self.share.setAccessibleName(self.share.toolTip())
        paint_icon(self.share)
        self.hero.caption = "Screen share" if source else "Chrome tab"
        self.pause.setProperty("glyph", "stop")
        paint_icon(self.pause)
        self.fit_toolbar()
        self.feedback_until = 0
        self.shown = self.last = None
        self.poll()
        self.timer.start(25)

    def remember_layout(self):
        layout = self.session.share.accepted
        if layout and layout != self.saved_layout:
            self.saved_layout = layout
            self.host.settings.setValue("chrome/layout", layout.encode())

    def start(self, demo=False, review=None):
        if self.session:
            self.stop()
        self.demo = demo
        self.hero.caption = "Demo decision" if demo else "Live coach"
        self.pause.setProperty("glyph", "stop" if demo else "pause")
        paint_icon(self.pause)
        self.preview.reset("Starting demo" if demo else "Waiting for iPhone")
        self.session = e.LiveCoach(practice_frames if demo else e.phone_frames, infer=e.live_decision, review_image=review)
        self.fit_toolbar()
        self.shown = self.last = None
        self.feedback_until = 0
        self.poll()
        self.timer.start(25)

    def stop(self):
        self.host.move_overlay.dismiss()
        self.timer.stop()
        self.auto_play.setChecked(False)
        self.auto_play.hide()
        self.auto_fold.setChecked(False)
        self.auto_fold.hide()
        self.lock_touch()
        if self.sharing:
            if self.web:
                self.remember_layout()
            self.web = False
            self.screen_input = None
            self.unlock.show()
            self.share.setProperty("glyph", "browser")
            self.share.setToolTip("Share a Chrome tab with Coach")
            self.share.setAccessibleName(self.share.toolTip())
            paint_icon(self.share)
        if self.session:
            self.session.close()
        self.save(force=True)
        self.session = None
        self.demo = False
        self.demo_key = self.demo_stats = None
        self.shown = self.last = None
        self.hero.caption = "Live coach"
        self.pause.setProperty("glyph", "play")
        paint_icon(self.pause)
        self.fit_toolbar()
        self.sync_preview()
        self.feedback_until = 0
        self.poll()
        if self.pending:
            self.timer.start(1000)
        else:
            self.timer.setInterval(25)

    def save(self, force=False):
        if self.session:
            completed = self.session.take_completed_activity()
            if completed:
                self.pending.extend(completed)
                del self.pending[:-e.HISTORY_LIMIT]
        if self.pending and (force or self.retry < monotonic()):
            try:
                self.host.archive.prepare()
                e.activity_archive.save_hands(self.pending)
            except (e.sqlite3.Error, OSError):
                self.retry = monotonic()+3
                self.feedback_msg("History is busy. Retrying the save…")
            else:
                self.pending.clear()
                self.host.archive.refresh()

    def demo_numbers(self, hand):
        key = tuple(hand["hole_cards"]), tuple(hand["board"])
        if key != self.demo_key:
            self.demo_key, self.demo_stats = key, None
            session = self.session

            def show(ok, stats):
                if ok and session is self.session and self.demo_key == key:
                    self.demo_stats = stats

            self.host.work(lambda: calculate_batch([], *key, odds=True)[1], show)
        return demo_summary(hand, self.demo_stats)

    def poll(self):
        session = self.session
        if self.sharing:
            if self.web:
                self.remember_layout()
            if session.share.closed:
                note = (self.screen_input.reason if self.screen_input else
                        "Sharing ended. Click Share tab to reconnect or Resume for iPhone.")
                self.stop()
                self.feedback_msg(note)
                return
        confirmed_board = ()
        info = read_ms = move = None
        checks = ()
        table = False
        stalled = False
        if session:
            with session.change:
                jpeg, decision, msg, hole = session.snapshot()
                table = session.rebet_active
                if hole:
                    confirmed_board = session.confirmed_board
                if table and jpeg:
                    read_ms = session.read_ms
                    if msg != session.CHECKING_PREVIEW and "clear table view" not in msg:
                        checks = session.checks
                    if hole and not session.card_notice:
                        info = summary(session.facts, session.odds, session.position)
                    if decision and session.solve_ms is not None:
                        move = session.was_prepared, session.solve_ms
                actions = session.observed_actions()
                if table and actions and hasattr(session, "wide_engine"):
                    actions = session.wide_engine.activity(actions, decision)
                issue = session.phone_input_status()
                if (not self.demo and jpeg and session.latest_frame
                        and monotonic() - session.latest_frame[2] > (FRESH_FOR if self.sharing else 2)):
                    stalled = True
                    jpeg = decision = actions = info = move = read_ms = None
                    hole = confirmed_board = checks = ()
                    msg = SLOW if self.screen_input else STALE if self.web else "Video paused. Waiting for a fresh frame from PhoneUse."
        else:
            jpeg, decision, msg, hole, actions, issue = None, None, "Mirroring paused.", (), None, None
        self.save()
        player = getattr(session, "window_actions", None)
        if player:
            with QSignalBlocker(self.auto_play):
                self.auto_play.setChecked(player.armed)
                self.auto_play.setText("Auto-play on" if player.armed else "Auto-play off")
            hint = player.status or "Execute verified recommendations in this shared window"
            if self.auto_play.toolTip() != hint:
                self.auto_play.setToolTip(hint)
        fold = getattr(session, "auto_fold", None)
        mode, control = ("Auto-play", player) if player and player.armed else ("Auto-fold", fold)
        automation = (mode, control.status) if control and control.armed and control.status else None
        recorder = getattr(session, "recorder", None)
        status = getattr(session, "memory_error", "")
        if recorder:
            status = "Player memory needs automatic layout" if recorder.manual else recorder.status
            if recorder.sample_status:
                status += " · " + recorder.sample_status
        if status and self.player_memory.text() != status:
            self.player_memory.setText(status)
        self.player_memory.setVisible(bool(status))
        if hasattr(self.host, "archive"):
            self.host.archive.update_sample(recorder)
        if read_ms is None:
            self.timing.clear()
            self.timing_at = 0
        elif monotonic() >= self.timing_at or move != self.timing_move:
            timing = f"Read {read_ms:.0f} ms"
            if move:
                source = "Prepared" if move[0] else "Live"
                elapsed = "<1" if move[1] < 1 else f"{move[1]:.0f}"
                timing += f"   ·   {source} {elapsed} ms"
            self.timing.setText(timing)
            self.timing_move = move
            self.timing_at = monotonic()+.5
        if not session and not self.pending:
            self.timer.stop()
        self.sync_touch(jpeg, issue)
        self.sync_preview()
        if not self.preview.isHidden() and (jpeg is not self.shown or (jpeg and table != self.preview.table)):
            if jpeg:
                self.preview.present(jpeg, self.demo, table)
            else:
                self.preview.reset("Starting demo" if self.demo else "Waiting for iPhone")
            self.shown = jpeg
        if self.demo and self.preview.demo and jpeg:
            current_demo = self.preview.demo
            info = self.demo_numbers(current_demo)
            if decision and e.get_cards(decision) != (current_demo["hole_cards"], current_demo["board"]):
                decision = None
        overlay = decision if jpeg and not self.demo and self.host.overlay_toggle.isChecked() else None
        self.host.move_overlay.present(
            overlay, display_capture=isinstance(getattr(self.screen_input, "target", None), Display)
        )
        hint = "Enable manual taps and drags on the iPhone"
        if self.enabling:
            hint = "Waiting for PhoneUse to confirm manual input…"
        elif self.unlock.isChecked():
            hint = "Turn off touch in Coach. PhoneUse input stays on."
        elif issue == "Input off" and jpeg:
            hint = "Click Enable touch to turn on manual input in PhoneUse and Coach."
        elif issue and jpeg:
            hint = f"{issue} in PhoneUse."
        elif self.demo:
            hint = "The practice table is read-only."
        elif not jpeg:
            hint = "Waiting for iPhone video."
        if self.unlock.toolTip() != hint:
            self.unlock.setToolTip(hint)
            self.unlock.setAccessibleName(hint)
        status = "Demo" if self.demo else ("Video paused" if stalled else
                 "iPhone connected" if jpeg else "Connecting" if session else "Paused")
        if self.screen_input:
            status = "Screen shared" if jpeg else "Screen paused" if msg in (HIDDEN, SLOW) else "Screen active"
        elif self.web:
            status = "Chrome connected" if jpeg else "Video paused" if msg in (STALE, PAUSED) else "Tab setup"
        caption = "●  " + status if jpeg else status
        if self.host.state.text() != caption:
            self.host.state.setText(caption)
            self.host.state.setObjectName("chip" if jpeg else "dim")
            self.host.state.style().unpolish(self.host.state)
            self.host.state.style().polish(self.host.state)
            self.host.state.updateGeometry()
        if automation and actions is not None:
            actions = (*actions, automation)
        stamp = (id(decision), msg, hole, confirmed_board, actions, bool(jpeg), self.demo,
                 id(self.preview.demo), info, checks)
        table_status = msg.startswith(("Rebet", "PokerStars"))
        if self.last != stamp:
            self.last = stamp
            active = actions is not None or bool(decision) or bool(hole) or self.demo or table_status or self.sharing
            self.stack.setCurrentIndex(1 if active else 0)
            title, reason = e.idle_message(msg, bool(jpeg), bool(session), actions)
            display = list(actions or [])
            stage = ""
            board = list(confirmed_board)
            if self.demo and self.preview.demo:
                demo = self.preview.demo
                board = demo["board"]
                stage = e.BY_COUNT[len(board)]
                names = {"post_sb":"Small blind", "post_bb":"Big blind", "bet":"Bet", "raise":"Raise to"}
                for step in reversed(demo["history"]):
                    verb = names.get(step["type"], step["type"].capitalize())
                    display.append((f"Seat {step['seat']}" if step["seat"] else "You",
                                    verb+(" "+str(step["to"]) if "to" in step else "")))
            elif actions and actions[0][0] == "Rebet":
                stage = actions[0][1].partition(" · ")[0]
                if self.screen_input and self.screen_input.stars_blinds:
                    display[0] = ("PokerStars", display[0][1])
            if self.sharing:
                self.hero.caption = "Top engine move" if decision else "Screen share" if self.screen_input else "Chrome tab"
                if decision and self.screen_input and self.screen_input.spin:
                    self.hero.caption = "Top engine move · Chip EV"
                if self.screen_input and not jpeg:
                    game = "PokerStars" if self.screen_input.stars_blinds else "ReBet"
                    title = "Sharing paused" if msg in (HIDDEN, SLOW) else f"Looking for {game}"
                    reason = msg if msg != STARTING else "Reading the selected source."
                    display = [("Source", self.screen_input.target.label), ("Mode", "Read-only")]
                elif not jpeg:
                    title = "Sharing paused" if msg in (STALE, PAUSED) else "Choose your game tab"
                    reason = msg if msg in (STALE, PAUSED) else "Select the Rebet tab in Chrome, then click Start Coach."
                    display = [("1", "Choose game tab"), ("2", "Confirm the layout"), ("3", "Start Coach")]
                elif not table_status and not decision:
                    title, reason = "Reading the table", msg
                if hole and not stage and info:
                    stage = e.BY_COUNT.get(len(board), "")
            self.odds.show_stats(info, e.BY_COUNT.get(len(board), stage))
            self.hero.update_hand(decision, title, reason, e.valid(hole, (2,)), board, stage, info)
            if active:
                explanation = reason if not checks or "Checking" in title or "Waiting for your turn" not in title else ""
                if self.sharing and checks:
                    explanation = ""
                self.mix.populate(decision, explanation, info, checks, stage)
                self.feed.populate(display, keep=True)
        if monotonic() >= self.feedback_until:
            note = msg if decision or self.demo or table_status or msg.startswith("Poker Now") else (
                hint if jpeg and issue else
                "Click Enable touch to control your iPhone." if jpeg and not self.unlock.isChecked()
                else "Click or drag inside the preview to send a touch." if jpeg else
                "Connect via USB or enable Screen Mirroring in PhoneUse." if session else
                  "You can still review saved hands in History.")
            if self.screen_input:
                layout = self.screen_input.layout
                if self.screen_input.spin and layout and layout.tournament_blinds:
                    small, big = (value // 100 for value in layout.tournament_blinds)
                    note = f"Spin & Go · Level {layout.tournament_level} · {small:,}/{big:,} chips · Read-only"
                else:
                    note = f"{self.screen_input.target.label}   ·   Local screen capture. Keep the whole table visible."
                if automation:
                    note = " · ".join(automation)
            elif self.web:
                note = ("To change regions or the opponent count, use Edit layout on the sharing page."
                        if jpeg else msg if msg in (STALE, PAUSED) else
                        "Keep the sharing page open. Only your chosen tab is shared.")
            if self.feedback.text() != note:
                self.feedback.setText(note)
                self.feedback.setToolTip(note)
