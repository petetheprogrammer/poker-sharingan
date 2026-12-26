import ctypes
import sys

from ui import *
from showdown import details, out_cards
from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QListWidget, QListWidgetItem, QStyledItemDelegate, QStyle


OVERLAY_FLAGS = Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
OVERLAY_HEIGHT = 50


def clamp_position(point, area, size):
    return QPoint(
        max(area.left(), min(point.x(), area.right() + 1 - size.width())),
        max(area.top(), min(point.y(), area.bottom() + 1 - size.height())),
    )


def overlay_geometry(area, anchor, width):
    size = QSize(width, OVERLAY_HEIGHT)
    point = (anchor - QPoint(width // 2, OVERLAY_HEIGHT // 2) if anchor is not None else
             QPoint(area.right() + 1 - width - 16, area.center().y() - OVERLAY_HEIGHT // 2))
    return QRect(clamp_position(point, area, size), size)


def capture_affinity(widget, exclude, applied):
    if sys.platform != "win32":
        return applied
    hwnd = int(widget.winId())
    desired = (hwnd, exclude)
    if desired != applied:
        value = 0x11 if exclude else 0
        if ctypes.windll.user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), ctypes.c_uint32(value)):
            return desired
    return applied


class OverlayPlacement(QWidget):
    """A distinct native window keeps Windows hit testing enabled for drags."""

    positioned = Signal(QPoint)

    def __init__(self):
        super().__init__(None, OVERLAY_FLAGS)
        self.setWindowTitle("Move Sharingan Coach Overlay")
        self.setAccessibleName("Drag the move overlay. Release to save or press Escape to cancel.")
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.SizeAllCursor)
        self.drag_start = None
        self.affinity = None

    def set_capture_affinity(self, exclude):
        self.affinity = capture_affinity(self, exclude, self.affinity)

    def begin(self, area, anchor, exclude):
        self.setGeometry(overlay_geometry(area, anchor, min(208, area.width())))
        self.set_capture_affinity(exclude)
        self.show()
        self.set_capture_affinity(exclude)
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def move_with_pointer(self, point):
        screen = QApplication.screenAt(point)
        if screen is not None:
            start, origin = self.drag_start
            self.move(clamp_position(origin + point - start, screen.availableGeometry(), self.size()))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_start = event.globalPosition().toPoint(), self.pos()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.drag_start is not None:
            self.move_with_pointer(event.globalPosition().toPoint())
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.drag_start is not None:
            self.move_with_pointer(event.globalPosition().toPoint())
            _, origin = self.drag_start
            self.drag_start = None
            if self.pos() != origin:
                anchor = self.pos() + QPoint(self.width() // 2, self.height() // 2)
                self.hide()
                self.positioned.emit(anchor)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
            event.accept()
        else:
            super().keyPressEvent(event)

    def hideEvent(self, event):
        self.drag_start = None
        super().hideEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#0d171e"))
        bounds = QRectF(.5, .5, self.width() - 1, self.height() - 1)
        painter.setPen(QPen(QColor("#88e7ca"), 1))
        painter.drawRect(bounds)
        text(painter, bounds.adjusted(8, 4, -8, -21), "Drag to move", 15, "#f4fefc", True, Qt.AlignCenter)
        text(painter, bounds.adjusted(8, 23, -8, -4), "Release to save   ·   Esc to cancel",
             11, "#a0cfbf", False, Qt.AlignCenter)


class MoveOverlay(QWidget):
    """Show the verified live move in a permanently click-through window."""

    position_changed = Signal(QPoint)
    ACTION_COLORS = {
        "fold": ("#441b24", "#ff828d"),
        "call": ("#132a49", "#86c5ff"),
        "raise": ("#3f3013", "#ffdc6c"),
    }

    def __init__(self, anchor=None):
        flags = OVERLAY_FLAGS | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus
        super().__init__(None, flags)
        self.setWindowTitle("Sharingan Coach Move Overlay")
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)
        self.anchor = anchor
        self.move_kind = ""
        self.move_text = ""
        self.font_size = 22
        self.display_capture = False
        self.affinity = None
        self.placement = OverlayPlacement()
        self.placement.positioned.connect(self.save_placement)

    def target_area(self):
        screen = QApplication.screenAt(self.anchor) if self.anchor is not None else None
        if screen is not None:
            return screen.availableGeometry(), self.anchor
        screen = min(QApplication.screens(),
                     key=lambda s: (s.geometry().left(), s.geometry().top()), default=None)
        return (screen.availableGeometry() if screen else None), None

    def present(self, decision, *, display_capture=False):
        self.display_capture = display_capture
        if self.placement.isVisible():
            self.placement.set_capture_affinity(display_capture)
            return
        action = decision.get("action") if decision else None
        if not action:
            self.hide()
            return
        area, anchor = self.target_area()
        if area is None:
            self.hide()
            return
        move_kind = action["type"]
        move_text = e.action_text(decision)
        font_size = 22
        limit = max(54, min(315, area.width() - 32))
        width = QFontMetrics(font(font_size, True)).horizontalAdvance(move_text) + 36
        while width > limit and font_size > 14:
            font_size -= 1
            width = QFontMetrics(font(font_size, True)).horizontalAdvance(move_text) + 36
        width = min(limit, max(114, width))
        if (self.move_kind, self.move_text, self.font_size) != (move_kind, move_text, font_size):
            self.move_kind, self.move_text, self.font_size = move_kind, move_text, font_size
            self.setAccessibleName("Suggested move " + move_text)
            self.update()
        geometry = overlay_geometry(area, anchor, width)
        if self.geometry() != geometry:
            self.setGeometry(geometry)
        self.affinity = capture_affinity(self, display_capture, self.affinity)
        if not self.isVisible():
            self.show()

    def begin_placement(self):
        if self.placement.isVisible():
            self.placement.raise_()
            self.placement.activateWindow()
            return
        area, anchor = self.target_area()
        if area is not None:
            self.hide()
            self.placement.begin(area, anchor, self.display_capture)

    def dismiss(self):
        self.placement.hide()
        self.hide()

    def save_placement(self, anchor):
        self.anchor = anchor
        self.position_changed.emit(anchor)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        bounds = QRectF(.5, .5, self.width() - 1, self.height() - 1)
        fill, accent = self.ACTION_COLORS.get(self.move_kind, ("#0d171e", None))
        background = QColor(fill)
        background.setAlpha(180)
        border = QColor(accent or "#88e7ca")
        border.setAlpha(173)
        painter.setBrush(background)
        painter.setPen(QPen(border, 1))
        painter.drawRoundedRect(bounds, 12, 12)
        painter.setFont(font(self.font_size, True))
        painter.setPen(QColor(accent or "#f4fefc"))
        content = bounds.adjusted(14, 0, -14, 0)
        display = painter.fontMetrics().elidedText(self.move_text, Qt.ElideRight, int(content.width()))
        painter.drawText(content, Qt.AlignCenter, display)


class Recommendation(QWidget):
    def __init__(self, caption):
        super().__init__()
        self.caption = caption
        self.setMinimumWidth(340)
        self.setFixedHeight(264)
        self.update_hand()
        self.emblem = vector(f'<path d="{SPADE}" stroke="#98ffdc" stroke-width=".15" fill="#7cfbd4"/>', 200)
        self.back = logo(37)

    def deck_art(self, p, width):
        """Fan of card backs for the idle table."""
        for dx, dy, angle, tint in ((-71, 13, -18, "#317565"), (0, -1, 0, "#499b80"),
                                     (70, 12, 17, "#72d7ac")):
            p.save()
            p.translate(width-165+dx, 127+dy)
            p.rotate(angle)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 17, 22, 70))
            p.drawRoundedRect(QRectF(-50, -69, 112, 158), 11, 11)
            base = QRectF(-56, -79, 112, 158)
            gradient = QLinearGradient(-56, -79, 55, 79)
            gradient.setColorAt(0, QColor("#215b51"))
            gradient.setColorAt(1, QColor("#102e33"))
            p.setBrush(gradient)
            p.setPen(QPen(QColor(tint), 1.6))
            p.drawRoundedRect(base, 11, 11)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(tint), .7))
            p.drawRoundedRect(base.adjusted(6, 6, -6, -6), 7, 7)
            p.setPen(QPen(QColor(116, 231, 189, 40), .8))
            for side in (-1, 1):
                for n in range(-108, 109, 12):
                    left, right = max(-49, -72-n), min(49, 72-n)
                    p.drawLine(left, side*(left+n), right, side*(right+n))
            p.setBrush(QColor("#154037"))
            p.setPen(QPen(QColor(tint), 1))
            p.drawEllipse(QPointF(0, 0), 31, 31)
            p.drawPixmap(-18, -18, self.back)
            p.restore()

    def update_hand(self, result=None, title="Ready to analyze", detail="", hole=None, board=None, stage="", info=None):
        self.result = result or {}
        self.info = info or {}
        self.title = e.action_text(result) if result else title
        self.hole, self.board = e.get_cards(self.result) if result else (hole or [], board or [])
        self.stage = self.result.get("street", stage).capitalize()
        self.badge = self.stage
        if result:
            source = e.SOURCES.get(result.get("source"), "SHARINGAN-2")
            parts = [source]
            call = (result.get("legal", {}).get("call") or {}).get("added")
            if call and not self.info.get("call"):
                parts.append(e.currency(call, result.get("amount_scale", 1)) + " to call")
            if result.get("dealt_in"):
                parts.append(f"{result['dealt_in']} dealt in")
            note = result.get("history_note") or (result.get("fallback_reason") or "").replace("_", " ")
            if note:
                parts.append(note)
            detail = "   ·   ".join(parts)
        self.made, self.best = e.best_five(self.hole, self.board)
        self.board_plays = bool(self.best and set(self.best) == set(self.board))
        self.detail = detail
        hand_tip = "Board plays" if self.board_plays else self.made
        self.setToolTip("\n".join(filter(None, (self.title, self.detail, hand_tip))))
        self.setAccessibleName(" ".join([self.caption, self.title, self.detail, *self.hole, *self.board]))
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        r = QRectF(.5, .5, w-1, h-1)
        path = QPainterPath()
        path.addRoundedRect(r, 18, 18)
        p.setClipPath(path)
        grad = QLinearGradient(0, h, w, 0)
        for where, color in ((0, "#102525"), (.55, "#103831"), (1, "#165649")):
            grad.setColorAt(where, QColor(color))
        p.fillPath(path, grad)
        p.setPen(QPen(QColor(136, 255, 223, 20), 1))
        for radius in range(82, 368, 24):
            p.drawEllipse(QPointF(w-60, 18), radius*1.24, radius)
        compact = h < 250
        empty = (not self.result and not self.hole and not self.board and not self.stage
                 and self.caption == "Live coach" and self.title in
                 ("Live view paused", "Waiting for iPhone", "Ready for a hand", "Waiting for a table"))
        idle_art = empty and w >= 850
        if idle_art:
            self.deck_art(p, w)
        else:
            p.save()
            p.setOpacity(.046)
            p.translate(w-89, 72)
            p.rotate(14)
            p.drawPixmap(-100, -100, self.emblem)
            p.restore()
        p.setPen(QPen(QColor("#24544a"), 1))
        p.drawPath(path)
        m = 25 if w >= 650 else 19
        action = self.result.get("action") or {}
        tone = {"fold": "#ffacb6", "call": "#acdcff", "check": "#88f8cb",
                "raise": "#ffda91", "all_in": "#ffda91"}.get(action.get("type"), "#f6fffd")
        caption = self.caption.upper()
        p.drawPixmap(m, 18, glyph("bolt" if self.result else "live", "#75efca", 17))
        text(p, QRectF(m+24, 12, w-175, 28), caption, 12, "#83efce", True)
        badge = self.badge
        if self.info.get("position"):
            badge = "   ·   ".join(filter(None, [self.info["position"], badge]))
        if badge:
            size = max(75, QFontMetrics(font(13, True)).horizontalAdvance(badge)+29)
            box = QRectF(w-m-size, 13, size, 27)
            p.setBrush(QColor(150, 255, 220, 26))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(box, 13, 13)
            text(p, box, badge, 13, "#b4f9df", True, Qt.AlignCenter)
        end_x = w-325 if idle_art else w-m
        split = h - (100 if compact else 117)
        scale = self.info.get("scale", 100)
        numbers = []
        if self.info.get("pot") is not None:
            numbers.append(("POT", e.currency(self.info["pot"], scale)))
            if self.info.get("call") is not None:
                numbers.append(("TO CALL", e.currency(self.info["call"], scale)))
        num_width = 0
        if numbers:
            num_width = max(80, max(QFontMetrics(font(19, True)).horizontalAdvance(v)+21 for _, v in numbers))
            if end_x-m-num_width*len(numbers) < 300:
                num_width = 0
            else:
                for i, (name, value) in enumerate(reversed(numbers)):
                    x = end_x - num_width*(i+1)
                    text(p, QRectF(x, 50, num_width, 16), name, 11, "#b1d2ca", True, Qt.AlignRight)
                    text(p, QRectF(x, 65, num_width, 25), value, 19, "#f1fff9", True, Qt.AlignRight)
        space = end_x - m - num_width*len(numbers)
        px = (39 if compact else 46) if self.result else 34
        while px > 20 and QFontMetrics(font(px, True)).horizontalAdvance(self.title) > space:
            px -= 1
        text(p, QRectF(m-1, 38 if compact else 40, space, 53), self.title, px, tone, True)
        y = 88 if compact else 96
        p.setFont(font(13 if compact else 14))
        p.setPen(QColor("#c2e0d9"))
        p.drawText(QRectF(m, y, end_x-m, split-y-1), Qt.TextWordWrap | Qt.AlignTop, self.detail)
        p.setPen(QColor(214, 255, 249, 42))
        p.drawLine(m, split, end_x, split)
        if empty:
            # A clear connection path is more useful here than seven empty slots.
            steps = ("Mirror iPhone", "Open Rebet", "Watch from the blinds")
            if self.title == "Live view paused":
                steps = ("Resume watching", "Open the table", "Watch from the blinds")
            elif self.title in ("Ready for a hand", "Waiting for a table"):
                steps = ("Phone connected", "Open the table", "Watch from the blinds")
            span = (end_x-m)/3
            for i, name in enumerate(steps):
                x, y = m + span*i, (split+h)/2
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(140, 245, 204, 27))
                circle = QRectF(x, y-13, 26, 26)
                p.drawEllipse(circle)
                text(p, circle, str(i+1), 13, "#97ffdc", True, Qt.AlignCenter)
                text(p, QRectF(x+35, y-17, span-36, 34), name, 13, "#d4eee8", True)
            p.end()
            return
        gap = 7 if w > 475 else 4
        width = min(43 if compact else 50, int((w-2*m-5*gap-22)/7))
        ch = width * 1.32
        start = m + 2*width + gap + min(44, max(20, (w-2*m-5*gap-7*width)*.3))
        y = split + (4 if compact else 7)
        text(p, QRectF(m, y, start-m-4, 21), "YOUR CARDS", 11, "#b3d4cb", True)
        text(p, QRectF(start, y, w-start-m, 21), "BOARD", 11, "#b3d4cb", True)
        for seq, n, x in ((self.hole, 2, m), (self.board, 5, start)):
            for i in range(n):
                key = seq[i] if i < len(seq) else ""
                left = x+(width+gap)*i
                top = y+(23 if compact else 26)
                card(p, left, top, width, ch, key)
                if len(self.board) > 3 and key in self.best:
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor("#70edc1"))
                    p.drawRoundedRect(QRectF(left+4, top+ch+5, width-8, 3), 1.5, 1.5)
        if self.made:
            end = start+width*5+4*gap
            free = w-end-m-12
            label = "BOARD PLAYS" if self.board_plays else "BEST FIVE" if self.best else "STARTING HAND"
            if free > QFontMetrics(font(17, True)).horizontalAdvance(self.made)+8 and free >= 116:
                text(p, QRectF(end+12, y+29, free, 20), label, 11, "#b3d4cb", True, Qt.AlignRight)
                text(p, QRectF(end+12, y+49, free, 26), self.made, 17, "#85f0cd", True, Qt.AlignRight)
            else:
                made = ("Board plays · " if self.board_plays else "")+self.made
                text(p, QRectF(start+48, y, w-m-start-48, 21), made, 12, "#85f0cd", True, Qt.AlignRight)
        p.end()


class Frequency(QWidget):
    def __init__(self, name, value, verb):
        super().__init__()
        self.name, self.value, self.verb = name, value, verb
        self.setFixedHeight(41)
        self.setToolTip(name)
        self.setAccessibleName(name + (f" {value:.1%}" if value is not None else ""))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width()
        color = C[{"fold": "red", "check": "blue", "call": "blue"}.get(self.verb, "accent")]
        text(p, QRectF(0, 0, w-68, 26), self.name, 14, C["ink"], True)
        if self.value is not None:
            freq = "<0.1%" if 0 < self.value < .001 else f"{self.value:.1%}"
            text(p, QRectF(w-68, 0, 68, 26), freq, 14, color, True, Qt.AlignRight)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(C["edge"]))
            p.drawRoundedRect(QRectF(0, 30, w, 6), 3, 3)
            p.setBrush(QColor(color))
            p.drawRoundedRect(QRectF(0, 30, max(2, w*self.value), 6), 3, 3)
        p.end()


class DataLine(QWidget):
    def __init__(self, title, value, ready=None):
        super().__init__()
        self.title, self.value, self.ready = title, value, ready
        self.setFixedHeight(30)
        self.setToolTip(title+"  ·  "+value)
        self.setAccessibleName(title+" "+value)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width()
        x = 0
        if self.ready is not None:
            if self.ready:
                p.drawPixmap(0, 7, glyph("check", C["accent"], 16))
            else:
                p.setPen(QPen(QColor(C["muted"]), 1.4))
                p.drawEllipse(QPointF(8, 15), 3.5, 3.5)
            x = 22
        width = min(w*.45, QFontMetrics(font(13)).horizontalAdvance(self.title)+x+5)
        text(p, QRectF(x, 0, width-x, 30), self.title, 13, C["dim"])
        tone = "accent" if self.ready else "ink" if self.ready is None else "gold"
        text(p, QRectF(width, 0, w-width, 30), self.value, 13, C[tone], True, Qt.AlignRight)
        p.end()


class Mix(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("panel")
        box = layout(self, gap=7, inset=(18, 11, 14, 13))
        bar = row(8)
        bar.addWidget(mark("mix"))
        self.heading = label("", "title")
        bar.addWidget(self.heading)
        bar.addStretch()
        self.toggle = button("Details", self.switch, kind="link")
        bar.addWidget(self.toggle)
        box.addLayout(bar)
        self.body = QWidget()
        self.items = layout(self.body, gap=3, inset=(0, 0, 6, 0))
        self.area = scroll(self.body)
        box.addWidget(self.area, 1)
        self.last = None
        self.extra = False
        self.populate(None)

    def switch(self):
        self.extra = not self.extra
        self.render()

    def populate(self, result, hint="Frequencies appear after a decision.", info=None, checks=(), stage=""):
        stage = (result or {}).get("street", stage).capitalize()
        current = (result, hint, info, checks, stage)
        if self.last == current:
            return
        # Keep a chosen details view through late odds and activity updates.
        if not self.last or self.last[0] is not result or self.last[-1] != stage:
            self.extra = False
        self.last = current
        self.render()

    def render(self):
        result, hint, info, checks, stage = self.last
        while self.items.count():
            item = self.items.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self.area.verticalScrollBar().setValue(0)
        opts = list(e.strategy(result)) if result else []
        rows = details(info, stage)
        can_switch = bool(rows and (opts or checks and not result))
        self.toggle.setVisible(can_switch)
        self.toggle.setText(("Strategy" if opts else "Checks") if self.extra else "Details")
        if opts and not (can_switch and self.extra):
            self.heading.setText("Strategy mix")
            for option in opts:
                self.items.addWidget(Frequency(*option))
            self.items.addWidget(label("Frequencies show how often the strategy chooses each move.", "small", True))
        elif checks and not result and not (can_switch and self.extra):
            self.heading.setText("Hand checks")
            for row in checks:
                self.items.addWidget(DataLine(*row))
            if hint:
                self.items.addWidget(label(hint, "dim", True))
        elif rows:
            self.heading.setText("Hand details")
            for row in rows:
                self.items.addWidget(DataLine(*row))
            if info.get("outs"):
                self.items.addWidget(label(out_cards(info), "accent", True))
                self.items.addWidget(label("Draw outs can still lose at showdown.", "small", True))
            if info.get("trials"):
                self.items.addWidget(label("Odds assume random opponents and exclude future bets and fees.",
                                           "small", True))
        else:
            self.heading.setText("Strategy mix" if result else "Hand checks")
            if result:
                hint = "The calculator supplied a single move. No frequencies were returned."
            self.items.addWidget(label(hint, "dim", True))
        self.items.addStretch()
        self.body.adjustSize()


class Feed(QFrame):
    def __init__(self, title="Table activity"):
        super().__init__()
        self.setObjectName("panel")
        box = layout(self, gap=9, inset=(18, 14, 14, 14))
        bar = heading("pulse", title)
        self.tag = label("", "small")
        bar.addWidget(self.tag)
        box.addLayout(bar)
        self.list = QListWidget()
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.setSelectionMode(QListWidget.NoSelection)
        self.list.setFocusPolicy(Qt.NoFocus)
        self.delegate = FeedRow(self.list)
        self.list.setItemDelegate(self.delegate)
        box.addWidget(self.list)
        self.last = None

    def populate(self, rows, keep=False):
        rows = tuple(tuple(r) for r in rows) or (("", "Waiting for activity"),)
        if rows == self.last:
            return
        pos = self.list.verticalScrollBar().value()
        count = self.list.count()
        self.last = rows
        self.list.clear()
        for r in rows:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, r)
            cards = r[3] if len(r) > 3 else ()
            description = "   ".join((r[0], *cards, r[1])).strip()
            item.setToolTip(description)
            item.setData(Qt.AccessibleTextRole, description)
            self.list.addItem(item)
        if keep and pos:
            self.list.doItemsLayout()
            self.list.verticalScrollBar().setValue(pos+(len(rows)-count)*35)
        else:
            self.list.scrollToTop()


class FeedRow(QStyledItemDelegate):
    highlighted = "You"

    @staticmethod
    def name_width(row, width):
        if len(row) > 3:
            return max(50, min(width*.38, 166, width-26*len(row[3])-6))
        return min(width*.42, 145) if row[0] else 0

    def sizeHint(self, option, index):
        return QSize(180, 35)

    def paint(self, p, opt, index):
        row = index.data(Qt.UserRole)
        a, b, *heading = row
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(opt.rect).adjusted(0, 1, -5, -1)
        x, y, w, h = r.getRect()
        if len(heading) > 1:
            cards = heading[1]
            col = self.name_width(row, w)
            key = "accent" if a == self.highlighted else "ink"
            text(p, QRectF(x, y, col-5, h), a, 13, C[key], True)
            for i, key in enumerate(cards):
                card(p, x+col+26*i, y+2, 22, 29, key, False)
            offset = col + len(cards)*26 + 5
            if b and w-offset > 20:
                text(p, QRectF(x+offset, y, w-offset, h), b, 13, C["dim"])
        elif heading and heading[0]:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(C["tint"]))
            p.drawRoundedRect(r, 6, 6)
            text(p, r.adjusted(9, 0, -5, 0), a, 13, C["accent"], True)
        else:
            p.setPen(QColor(C["line"]))
            p.drawLine(r.bottomLeft(), r.bottomRight())
            col = self.name_width(row, w)
            key = "accent" if a in (self.highlighted, "Coach") else "dim"
            text(p, QRectF(x, y, col-4, h), a, 13, C[key], True)
            text(p, QRectF(x+col, y, w-col, h), b, 13, C["ink"])
        p.restore()


class HandRow(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(230, 66)

    def paint(self, p, opt, index):
        rec = index.data(Qt.UserRole)
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(opt.rect).adjusted(0, 1, -3, -1)
        x, y, w, h = r.getRect()
        active = opt.state & QStyle.State_Selected
        if active or opt.state & QStyle.State_MouseOver:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(C["tint" if active else "hover"]))
            p.drawRoundedRect(r, 9, 9)
        else:
            p.setPen(QColor(C["line"]))
            p.drawLine(r.bottomLeft(), r.bottomRight())
        if rec["cards"]:
            for i in range(2):
                card(p, x+9+i*33, y+12, 29, 39, rec["cards"][i], False)
        else:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(C["soft"]))
            p.drawRoundedRect(QRectF(x+9, y+12, 62, 39), 6, 6)
            p.drawPixmap(int(x+28), int(y+20), glyph("pulse", C["muted"], 23))
        name = rec["table"]
        if rec.get("star"):
            name = "★  " + name
        if rec.get("note"):
            name += "  •"
        text(p, QRectF(x+85, y+6, w-104, 25), name+"   ·   "+rec["stage"], 14,
             C["accent" if active else "ink"], True)
        stamp = rec["stamp"]
        if rec.get("shown"):
            stamp = f'{rec["shown"]} shown   ·   ' + stamp
        text(p, QRectF(x+85, y+30, w-105, 25), stamp, 12, C["accent" if rec.get("shown") else "dim"])
        if w >= 400 and rec["action"]:
            text(p, QRectF(x+241, y, w-274, h), rec["action"], 14, C["accent"], True, Qt.AlignRight)
        p.drawPixmap(round(x+w-24), round(y+24), glyph("next", C["muted"], 16))
        p.restore()


def hand_list():
    view = QListWidget()
    view.setMouseTracking(True)
    view.setItemDelegate(HandRow(view))
    view.setUniformItemSizes(True)
    view.setVerticalScrollMode(QListWidget.ScrollPerPixel)
    view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    view.setCursor(Qt.PointingHandCursor)
    return view


def add_hand(view, rec):
    item = QListWidgetItem()
    item.setData(Qt.UserRole, rec)
    shown = f'{rec["shown"]} shown' if rec.get("shown") else ""
    item.setToolTip("  ·  ".join(filter(None, (rec["stamp"], rec["action"], shown, rec.get("note")))))
    view.addItem(item)
