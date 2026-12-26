"""Local, read-only screen input for the same verified reader used by Chrome."""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import PureWindowsPath
import re
from threading import Event
import time

import cv2
import numpy as np
from PySide6.QtCore import QObject, QRect, Signal, Slot, Qt
from PySide6.QtGui import QGuiApplication, QImage, QScreen

from web_share import FRESH_FOR, Layout
from wide_cards import find_felt


FPS = 8
STARTING = "Starting screen capture…"
LOOKING = "Keep the full green table, ReBet logo and action buttons visible."
HIDDEN = "Restore the game window and bring the ReBet poker tab to the front."
TOO_SMALL = "Enlarge the game or choose a wider area around the whole table."
STOPPED = "Screen sharing ended."
SLOW = "Waiting for a fresh screen capture."
GAME_TITLE = re.compile(r"^ReBet\s*[|·–-]\s*Poker\b", re.IGNORECASE)
STARS_TITLE = re.compile(
    r"^.+ \| NL Hold'em \| \$([0-9]+(?:\.[0-9]{1,2})?)/"
    r"\$([0-9]+(?:\.[0-9]{1,2})?)\s+v\.\d+(?:\.\d+)+$"
)
SPIN_TITLE = re.compile(
    r"^Spin & Go \$\d+(?:\.\d{1,2})? SNG (\d+) \| NL Hold'em \| "
    r"Level (\d+) \| (\d+(?:,\d{3})*)/(\d+(?:,\d{3})*)\s+v\.\d+(?:\.\d+)+$"
)


def _stars_blinds(title):
    match = STARS_TITLE.fullmatch(title)
    if not match:
        return None
    small, big = (int(Decimal(amount) * 100) for amount in match.groups())
    return (small, big) if 0 < small < big else None


def spin_level(title):
    match = SPIN_TITLE.fullmatch(title)
    if not match:
        return None
    ident, level, small, big = match.groups()
    small, big = (int(value.replace(",", "")) * 100 for value in (small, big))
    return (ident, int(level), (small, big)) if 0 < small < big and int(level) > 0 else None


class SourceClosed(Exception):
    """The original window or display is gone. Never switch to a different one."""


def _owner(hwnd):
    pid = wintypes.DWORD()
    tid = ctypes.windll.user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return pid.value, tid


def _caption(hwnd):
    text = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetWindowTextW(wintypes.HWND(hwnd), text, len(text))
    return text.value


def _stars_client(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    )
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    process = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return False
    name = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(name))
    try:
        if not kernel.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(size)):
            return False
        return tuple(part.casefold() for part in PureWindowsPath(name.value).parts[-3:]) == (
            "pokerstars on fanduel", "data", "pokerclient.exe"
        )
    finally:
        kernel.CloseHandle(process)


def _poker_title(hwnd):
    # Check the caption only. Never query page contents or other browser tabs.
    title = _caption(hwnd)
    return title if GAME_TITLE.match(title) else ""


@dataclass(frozen=True)
class GameWindow:
    hwnd: int
    owner: tuple
    name: str
    label: str = "ReBet window"
    blinds: tuple[int, int] | None = None
    spin_id: str | None = None

    def current_spin(self):
        level = spin_level(_caption(self.hwnd))
        return level if level and level[0] == self.spin_id else None

    def showing(self):
        if _owner(self.hwnd) != self.owner:
            raise SourceClosed("The game window closed. Click Share screen to choose another source.")
        user = ctypes.windll.user32
        handle = wintypes.HWND(self.hwnd)
        if not user.IsWindowVisible(handle) or user.IsIconic(handle):
            return False
        if self.spin_id:
            return bool(self.current_spin())
        return _caption(self.hwnd) == self.name if self.blinds else bool(_poker_title(self.hwnd))

    def grab(self):
        from window_capture import window_rgb

        if not self.showing():
            return None
        # Reject a tab switch or minimize during capture as well. Never fall
        # back to the desktop if the selected window is unavailable.
        level = self.current_spin() if self.spin_id else None
        image = window_rgb(self.hwnd)
        return image if self.showing() and (not self.spin_id or level == self.current_spin()) else None


def game_windows():
    """Offer visible ReBet tabs and Hold'em tables from the installed Stars client."""
    if os.name != "nt":
        return []
    user = ctypes.windll.user32
    windows = []
    clients = {}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        handle = wintypes.HWND(hwnd)
        if user.IsWindowVisible(handle) and not user.IsIconic(handle):
            title = _caption(hwnd)
            if GAME_TITLE.match(title):
                owner = _owner(hwnd)
                if owner[0] and owner[0] != os.getpid():
                    windows.append(GameWindow(hwnd, owner, title))
            else:
                spin = spin_level(title)
                blinds = spin[2] if spin else _stars_blinds(title)
                if not blinds:
                    return True
                owner = _owner(hwnd)
                pid = owner[0]
                if pid not in clients:
                    clients[pid] = bool(pid and pid != os.getpid() and _stars_client(pid))
                if clients[pid]:
                    label = "PokerStars on FanDuel · Spin & Go" if spin else "PokerStars on FanDuel"
                    windows.append(GameWindow(hwnd, owner, title, label, blinds, spin[0] if spin else None))
        return True

    user.EnumWindows(visit, 0)
    return windows


@dataclass(frozen=True)
class Display:
    screen: QScreen
    geometry: QRect
    scale: float
    area: QRect
    label: str

    @classmethod
    def select(cls, screen, number, area=None):
        geometry = screen.geometry()
        bounds = QRect(0, 0, geometry.width(), geometry.height())
        if area is not None and (area.isEmpty() or not bounds.contains(area)):
            raise ValueError("Keep the selection inside one display.")
        return cls(screen, geometry, screen.devicePixelRatio(), QRect(area) if area is not None else bounds,
                   f"Screen {number}" + (" · Area" if area is not None else ""))

    def grab(self):
        # QScreen coordinates are local, in logical pixels. Its returned image
        # already includes the physical pixels on a high-DPI display.
        if (self.screen not in QGuiApplication.screens() or self.screen.geometry() != self.geometry
                or self.screen.devicePixelRatio() != self.scale):
            raise SourceClosed("Display configuration changed. Choose your screen again.")
        image = self.screen.grabWindow(0, *self.area.getRect()).toImage()
        if image.isNull():
            return None
        return image.convertToFormat(QImage.Format_RGB888)


def screen_frame(rgb, *, stars=False, tournament=None):
    """Permit only a recognizable table into the Coach preview and reader."""
    h, w = rgb.shape[:2]
    factor = min(1., 2560/w, 1600/h)
    if factor < 1:
        rgb = cv2.resize(rgb, (round(w*factor), round(h*factor)), interpolation=cv2.INTER_AREA)
        h, w = rgb.shape[:2]
    if w < 640 or h < 320 or w < h:
        return None, TOO_SMALL
    if stars:
        from stars_table import stars_view

        if stars_view(rgb, spin=tournament is not None) is None:
            return None, "Waiting for the PokerStars table. Close any overlays."
    elif not find_felt(rgb):
        # A tall browser toolbar can put the logo below the upper search
        # region. Leave the original content scale and action bar intact.
        rgb = rgb[round(h*.10):]
        if not find_felt(rgb):
            return None, LOOKING
    h, w = rgb.shape[:2]
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    if stars:
        # The feed is local. A fast lossless bitmap preserves small stack
        # digits and decimal points that JPEG can alter.
        ok, buf = cv2.imencode(".bmp", bgr)
    else:
        ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 94])
    if not ok:
        raise ValueError("Could not encode the screen")
    level, blinds = tournament if tournament else (None, None)
    return buf.tobytes(), Layout(w, h, (), (), 0, automatic=True,
                                 tournament_blinds=blinds, tournament_level=level)


class ScreenShare(QObject):
    """One selected source, one capture at a time, no sockets or recordings."""

    request = Signal()

    def __init__(self, target):
        super().__init__()
        self.target = target
        self.stars_blinds = getattr(target, "blinds", None)
        self.spin = bool(getattr(target, "spin_id", None))
        self.inspect_stars_frame = self.inspect_window_action = None
        self.layout = None
        self.closed = False
        self.reason = STOPPED
        self._ready = Event()
        self._end = Event()
        self._image = None
        self.request.connect(self._capture_display, Qt.QueuedConnection)

    def close(self):
        self.closed = True
        self._end.set()
        self._ready.set()
        self._image = None
        self.layout = None

    @Slot()
    def _capture_display(self):
        # Qt requires QScreen/QPixmap access on the UI thread. Only a detached
        # QImage goes to the encoder, and the worker never queues a second grab.
        if self.closed:
            return
        try:
            self._image = self.target.grab()
        except (RuntimeError, OSError, SourceClosed) as exc:
            self.reason = str(exc) if isinstance(exc, SourceClosed) else "Display unavailable. Choose a screen again."
            self.close()
        finally:
            self._ready.set()

    def _read(self, stop):
        if isinstance(self.target, GameWindow):
            return self.target.grab(), "Restore the PokerStars table window." if self.stars_blinds else HIDDEN
        self._ready.clear()
        self.request.emit()
        while not self._ready.wait(.1):
            if self.closed or stop.is_set():
                return None, STOPPED
        image, self._image = self._image, None
        if image is None:
            return None, SLOW
        # A Qt row is padded to a multiple of four bytes.
        rows = np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), image.bytesPerLine())
        return rows[:, :3*image.width()].reshape(image.height(), image.width(), 3).copy(), ""

    def frames(self, stop):
        pause = STARTING
        last = None
        yield None, pause
        while not self.closed and not stop.is_set():
            started = time.monotonic()
            try:
                before = self.target.current_spin() if self.spin else None
                rgb, note = self._read(stop)
                captured = time.monotonic()
                if self.spin and (before is None or before != self.target.current_spin()):
                    rgb, note = None, "Verifying the new tournament blind level."
                jpeg, state = (
                    screen_frame(rgb, stars=bool(self.stars_blinds), tournament=before[1:] if before else None)
                    if rgb is not None else (None, note)
                )
            except SourceClosed as exc:
                self.reason = str(exc)
                return
            except (OSError, TypeError, ValueError, RuntimeError, cv2.error):
                self.reason = "Capture unavailable. Choose Share screen and try a different source."
                return
            now = time.monotonic()
            if self.closed or stop.is_set():
                return
            if jpeg is not None and now - started > .30:
                # Discard delayed images. A single slow grab should not break
                # an otherwise fresh hand. The move has its own shorter limit.
                if last is not None and now - last < FRESH_FOR:
                    continue
                jpeg, state = None, SLOW
            if jpeg is None:
                if state != pause:
                    self.layout = None
                    pause = state
                    yield None, pause
            else:
                # Object identity also fences off OCR finishing after a resize.
                if self.layout != state or (last is not None and now-last > FRESH_FOR):
                    self.layout = state
                    if not pause:
                        yield None, STARTING
                pause = None
                last = now
                if self.inspect_stars_frame is not None:
                    self.inspect_stars_frame(rgb, captured)
                if self.inspect_window_action is not None:
                    # Equal readings reuse the published layout until the
                    # capture changes. Pass that same object to the verifier.
                    self.inspect_window_action(jpeg, (rgb.shape[1], rgb.shape[0]), self.layout, captured)
                del rgb
                yield jpeg, ""
            self._end.wait(max(0., 1/FPS - (time.monotonic()-started)))
