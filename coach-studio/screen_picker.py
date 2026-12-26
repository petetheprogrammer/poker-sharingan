"""A local source chooser. No previews or screen reads until the user selects a source."""
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QDialog, QPushButton
from ui import (QApplication, QColor, QPainter, QPen, Qt, button, font, heading, label,
                layout, mark, panel, row, scroll, QWidget)
from screen_share import Display, game_windows


class AreaPicker(QDialog):
    def __init__(self, display):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setWindowTitle("Select the game area")
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setStyleSheet("QDialog { background: transparent; }")
        self.setCursor(Qt.CrossCursor)
        self.start = None
        self.area = QRect()
        self.scale = display.scale
        self.notice = ""
        self.winId()
        self.windowHandle().setScreen(display.screen)
        self.setGeometry(display.geometry)
        display.screen.destroyed.connect(self.reject)
        display.screen.geometryChanged.connect(self.reject)

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(4, 10, 19, 125))
        if not self.area.isEmpty():
            p.setCompositionMode(QPainter.CompositionMode_Source)
            p.fillRect(self.area, QColor(0, 0, 0, 1))
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)
            p.setPen(QPen(QColor("#64e8bd"), 3))
            p.drawRect(self.area.adjusted(1, 1, -1, -1))
        width = min(550, self.width()-24)
        card = QRect((self.width()-width)//2, 20, width, 70)
        if self.area.intersects(card):
            card.moveBottom(self.height()-20)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor("#10151d"))
        p.setPen(QColor("#33514c"))
        p.drawRoundedRect(card, 12, 12)
        p.setPen(QColor("#64e8bd"))
        p.setFont(font(16, True))
        size = self.size_text()
        p.drawText(card.adjusted(0, 6, 0, -32), Qt.AlignCenter,
                   self.notice or (size + "   ·   Release to share" if size else "Drag around the whole game"))
        p.setPen(QColor("#e1eeef"))
        p.setFont(font(13))
        p.drawText(card.adjusted(0, 33, 0, -6), Qt.AlignCenter,
                   "Include the ReBet logo, table and buttons. Press Esc to cancel.")
        p.end()

    def size_text(self):
        if self.area.isEmpty():
            return ""
        return f"{round(self.area.width()*self.scale)} × {round(self.area.height()*self.scale)}"

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.reject()
        elif event.button() == Qt.LeftButton:
            self.start = event.position().toPoint()
            self.area = QRect()
            self.notice = ""
            self.update()

    def mouseMoveEvent(self, event):
        if self.start is not None:
            end = event.position().toPoint()
            x, y = min(self.start.x(), end.x()), min(self.start.y(), end.y())
            width, height = abs(end.x()-self.start.x())+1, abs(end.y()-self.start.y())+1
            self.area = QRect(x, y, width, height).intersected(self.rect())
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self.start is None:
            return
        self.mouseMoveEvent(event)
        self.start = None
        if self.area.width()*self.scale < 640 or self.area.height()*self.scale < 320:
            self.notice = "Draw a larger area, at least 640 × 320 pixels"
        elif self.area.width() < self.area.height():
            self.notice = "Draw a wide area around the table"
        else:
            self.accept()
        self.update()


class ScreenPicker(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Share screen")
        self.setFixedWidth(568)
        self.target = None
        self.crop = False
        outer = layout(self, gap=12, inset=20)
        outer.addLayout(heading("monitor", "Share with Coach"))
        outer.addWidget(label("Choose the game window, a whole display or an area you draw.", "dim"))
        sources = QWidget()
        cards = layout(sources, gap=8)
        windows = game_windows()
        displays = QApplication.screens()
        for window in windows:
            detail = window.label if window.blinds else "Pauses when you leave the poker tab"
            box = self.card(cards, "browser", window.name, detail)
            box.addWidget(button("Share window", lambda w=window: self.choose(w), kind="primary"))
        if not windows:
            hint = label("Open a PokerStars table or activate the ReBet poker tab, then reopen this picker.",
                         "small", True)
            outer.addWidget(hint)
        for i, screen in enumerate(displays, 1):
            display = Display.select(screen, i)
            w = round(display.geometry.width()*display.scale)
            h = round(display.geometry.height()*display.scale)
            detail = f"{w} × {h}" + ("   ·   Coach is here" if parent.screen() == screen else "")
            box = self.card(cards, "monitor", f"Screen {i}   ·   {screen.name()}", detail)
            box.addWidget(button("Select area", lambda d=display: self.choose(d, True),
                                 tip=f"Draw a game area on screen {i}"))
            box.addWidget(button("Share display", lambda d=display: self.choose(d), kind="primary",
                                 tip=f"Share all of screen {i}"))
        if len(windows)+len(displays) > 4:
            view = scroll(sources)
            view.setFixedHeight(312)
            outer.addWidget(view)
        else:
            outer.addWidget(sources)
        bottom = row(12)
        bottom.addWidget(label("Local, read-only capture. Everything in the selected area is visible to Coach. "
                               "No audio. Use Stop sharing to end it.", "dim", True), 1)
        bottom.addWidget(button("Cancel", self.reject))
        outer.addLayout(bottom)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)

    def card(self, cards, icon, name, detail):
        tile = panel()
        tile.setFixedHeight(76)
        box = layout(tile, True, 9, (14, 10, 12, 10))
        box.addWidget(mark(icon))
        description = layout(gap=2)
        title = label(name, "bold")
        title.setMinimumWidth(0)
        title.setToolTip(name)
        title.setText(title.fontMetrics().elidedText(name, Qt.ElideRight, 268))
        description.addWidget(title)
        description.addWidget(label(detail, "small"))
        box.addLayout(description, 1)
        cards.addWidget(tile)
        return box

    def choose(self, target, crop=False):
        self.target, self.crop = target, crop
        self.accept()


def choose_screen(parent):
    dialog = ScreenPicker(parent)
    try:
        if dialog.exec() != QDialog.Accepted:
            return None
        target = dialog.target
        if isinstance(target, Display):
            if target.screen not in QApplication.screens() or target.screen.geometry() != target.geometry:
                raise ValueError("Display changed. Please choose your screen again.")
            if dialog.crop:
                picker = AreaPicker(target)
                try:
                    if picker.exec() != QDialog.Accepted:
                        return None
                    return Display(target.screen, target.geometry, target.scale, picker.area,
                                   target.label + " · Area")
                finally:
                    picker.deleteLater()
        return target
    finally:
        dialog.deleteLater()
