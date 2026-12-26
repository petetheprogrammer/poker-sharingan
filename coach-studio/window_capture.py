"""Ask Windows to render the selected game window into a private, top-down bitmap."""
import ctypes
from ctypes import POINTER, byref, c_void_p
from ctypes import wintypes as wt
from time import monotonic

import cv2
import numpy as np

ACTION_DELAY_SECONDS = 2.0
PW_CLIENTONLY = 0x1
PW_RENDERFULLCONTENT = 0x2
user = ctypes.WinDLL("user32")
gdi = ctypes.WinDLL("gdi32")
gdi.CreateCompatibleDC.argtypes = [wt.HDC]
gdi.CreateCompatibleDC.restype = wt.HDC
gdi.CreateDIBSection.argtypes = [wt.HDC, c_void_p, wt.UINT, POINTER(c_void_p), wt.HANDLE, wt.DWORD]
gdi.CreateDIBSection.restype = wt.HBITMAP
gdi.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
gdi.SelectObject.restype = wt.HANDLE
gdi.DeleteObject.argtypes = [wt.HANDLE]
gdi.DeleteDC.argtypes = [wt.HDC]
user.GetClientRect.argtypes = [wt.HWND, POINTER(wt.RECT)]
user.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
user.GetForegroundWindow.restype = wt.HWND
user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user.GetAncestor.restype = wt.HWND
user.WindowFromPoint.argtypes = [wt.POINT]
user.WindowFromPoint.restype = wt.HWND
user.ClientToScreen.argtypes = [wt.HWND, POINTER(wt.POINT)]
user.GetCursorPos.argtypes = [POINTER(wt.POINT)]
user.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user.GetAsyncKeyState.argtypes = [ctypes.c_int]
user.GetAsyncKeyState.restype = ctypes.c_short


class MouseInput(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG), ("data", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("extra", ctypes.c_size_t)]


class Input(ctypes.Structure):
    # MouseInput is also the largest member of the Win32 INPUT union.
    _fields_ = [("kind", wt.DWORD), ("mouse", MouseInput)]


user.SendInput.argtypes = [wt.UINT, POINTER(Input), ctypes.c_int]
user.SendInput.restype = wt.UINT


def click_client(hwnd, size, location, deadline):
    """Click the captured client coordinate only while it is foreground and exposed."""
    if monotonic() >= deadline or user.GetForegroundWindow() != hwnd:
        return False
    if any(user.GetAsyncKeyState(button) < 0 for button in (1, 2, 4)):
        return False
    rect = wt.RECT()
    if not user.GetClientRect(hwnd, byref(rect)) or (rect.right, rect.bottom) != size:
        return False
    point = wt.POINT(*location)
    if not user.ClientToScreen(hwnd, byref(point)):
        return False
    if user.GetAncestor(user.WindowFromPoint(point), 2) != hwnd or monotonic() >= deadline:
        return False
    if not user.SetCursorPos(point.x, point.y):
        return False

    cursor = wt.POINT()
    current = wt.POINT(*location)
    if (not user.GetCursorPos(byref(cursor)) or not user.ClientToScreen(hwnd, byref(current))
            or (cursor.x, cursor.y) != (point.x, point.y) or (current.x, current.y) != (point.x, point.y)
            or not user.GetClientRect(hwnd, byref(rect)) or (rect.right, rect.bottom) != size
            or user.GetForegroundWindow() != hwnd or user.GetAncestor(user.WindowFromPoint(point), 2) != hwnd
            or any(user.GetAsyncKeyState(button) < 0 for button in (1, 2, 4)) or monotonic() >= deadline):
        return False
    down = Input(0, MouseInput(flags=0x0002))
    up = Input(0, MouseInput(flags=0x0004))
    inputs = (Input * 2)(down, up)
    sent = user.SendInput(2, inputs, ctypes.sizeof(Input))
    if sent == 1:
        user.SendInput(1, byref(up), ctypes.sizeof(Input))
    return bool(sent)


class BitmapHeader(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("width", wt.LONG), ("height", wt.LONG),
                ("planes", wt.WORD), ("bits", wt.WORD), ("compression", wt.DWORD),
                ("image_size", wt.DWORD), ("xppm", wt.LONG), ("yppm", wt.LONG),
                ("colors", wt.DWORD), ("used", wt.DWORD)]


def window_rgb(hwnd):
    """Copy only the client area of the chosen window into a new RGB array."""
    rect = wt.RECT()
    if not user.GetClientRect(hwnd, byref(rect)):
        return None
    w, h = rect.right, rect.bottom
    if w <= 0 or h <= 0 or w*h > 33_177_600:
        return None
    dc = gdi.CreateCompatibleDC(None)
    if not dc:
        raise OSError("Could not create capture surface")
    bitmap = old = None
    try:
        # A negative height preserves the top-left origin used by the reader.
        header = BitmapHeader(ctypes.sizeof(BitmapHeader), w, -h, 1, 32)
        pixels = c_void_p()
        bitmap = gdi.CreateDIBSection(dc, byref(header), 0, byref(pixels), None, 0)
        if not bitmap or not pixels.value:
            raise OSError("Could not allocate capture surface")
        old = gdi.SelectObject(dc, bitmap)
        if not old or not user.PrintWindow(hwnd, dc, PW_CLIENTONLY | PW_RENDERFULLCONTENT):
            return None
        gdi.GdiFlush()
        raw = (ctypes.c_ubyte * (w*h*4)).from_address(pixels.value)
        return cv2.cvtColor(np.frombuffer(raw, np.uint8).reshape(h, w, 4), cv2.COLOR_BGRA2RGB)
    finally:
        if old:
            gdi.SelectObject(dc, old)
        if bitmap:
            gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)
