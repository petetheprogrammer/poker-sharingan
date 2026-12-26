"""Fold after a visible countdown while the verified Stars turn is still open."""

from collections import deque
from math import ceil
from time import monotonic

import cv2
import numpy as np

from stars_table import (
    ACTION_BUTTONS,
    HEIGHT,
    SEATS,
    WIDTH,
    canonical,
    same_turn_pixels,
    timer_pixels,
    turn_pixels,
)
from window_capture import ACTION_DELAY_SECONDS, click_client
from window_capture import user as window_api


def clock_width(rgb):
    # The fill recedes from the left. The right tip stays at the same place
    # through the green, yellow and orange/red portions of the countdown.
    pixels = timer_pixels(rgb, SEATS[0])
    columns = np.flatnonzero(np.count_nonzero(pixels, axis=0) >= 3)
    if len(columns) < 2 or not 102 <= columns[-1] <= 107:
        return None
    width = int(columns[-1] - columns[0] + 1)
    return width if width == len(columns) else None


class FoldClock:
    def __init__(self):
        self.turn = None
        self.samples = deque()

    def clear(self):
        self.samples.clear()
        self.turn = None

    def observe(self, turn, captured, width):
        samples = self.samples
        if width is None:
            self.clear()
            return None
        if turn != self.turn or (
            samples
            and (
                not 0 < captured - samples[-1][0] <= 0.35 or width > samples[-1][1] + 1
            )
        ):
            samples.clear()
        self.turn = turn
        samples.append((captured, width))
        while captured - samples[0][0] > 2.25:
            samples.popleft()
        if len(samples) < 6 or captured - samples[0][0] < 1.0:
            return None

        times, widths = np.asarray(samples, dtype=float).T
        times -= times.mean()
        centered = widths - widths.mean()
        speed = -float(times @ centered / (times @ times))
        if not 2 <= speed <= 20 or np.max(np.abs(centered + times * speed)) > 1.35:
            return None
        # Allow a pixel for the tip and subpixel transitions at the fill edge.
        return (width + 1) / speed


class StarsAutoFold:
    def __init__(self, target, *, spin):
        self.target = target
        self.spin = spin
        self.armed = False
        self.clock = FoldClock()
        self.clicked_hand = None
        self.countdown = None
        self.status = ""

    def reset(self, status="Waiting for a verified Fold"):
        self.clock.clear()
        self.countdown = None
        self.status = status if self.armed else ""

    def arm(self, enabled):
        self.armed = bool(enabled)
        self.reset()

    def inspect(self, rgb, captured, hand, revision, guard, action):
        if hand == self.clicked_hand:
            return
        if (
            window_api.GetForegroundWindow() != self.target.hwnd
            or not self.target.showing()
        ):
            self.reset("Bring the shared table to the foreground")
            return
        view, signature = guard
        height, width = rgb.shape[:2]
        image = (
            rgb
            if (width, height) == (view.width, view.height)
            else cv2.resize(
                rgb, (view.width, view.height), interpolation=cv2.INTER_AREA
            )
        )
        image = canonical(image)
        if not same_turn_pixels(signature, turn_pixels(image, spin=self.spin)):
            self.reset("Waiting for matching cards and controls")
            return
        turn = hand, revision
        remaining = self.clock.observe(turn, captured, clock_width(image))
        if action != "fold":
            self.countdown = None
            self.status = "Waiting for a verified Fold"
            return

        now = monotonic()
        deadline = captured + 0.22
        if now >= deadline:
            self.reset("Waiting for a fresh verified turn")
            return
        active = self.countdown
        if active is None or active[0] != turn:
            if (
                remaining is not None
                and captured + remaining - now <= ACTION_DELAY_SECONDS + 0.16
            ):
                self.countdown = None
                self.status = "Too little time for the fold countdown"
                return
            self.countdown = active = turn, now + ACTION_DELAY_SECONDS

        ready_at = active[1]
        if captured < ready_at or now < ready_at:
            seconds = max(0.1, ceil((ready_at - now) * 10) / 10)
            self.status = f"Fold in {seconds:.1f} s"
            return
        if remaining is None:
            self.status = "Checking the turn timer"
            return
        deadline = min(deadline, captured + remaining - 0.16)
        if now >= deadline:
            self.countdown = None
            self.status = "Too little time to fold"
            return

        self.countdown = None
        left, right = ACTION_BUTTONS[0]
        point = (
            round((left + right) * width / (2 * WIDTH)),
            round(693 * height / HEIGHT),
        )
        if click_client(self.target.hwnd, (width, height), point, deadline):
            self.clicked_hand = hand
            self.status = "Sent Fold"
        else:
            self.status = "Waiting for the shared button to be unobstructed"
