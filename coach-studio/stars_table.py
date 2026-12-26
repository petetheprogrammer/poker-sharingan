"""Pixel reader for PokerStars on FanDuel cash and Spin & Go tables."""

import asyncio
import re
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from io import BytesIO
from itertools import pairwise
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from rebet import Seat, Table

from web_share import Layout
from wide_cards import Reading
from wide_table import TextReader

WIDTH, HEIGHT = 1024, 726


def box(left, top, right, bottom):
    return left / WIDTH, top / HEIGHT, right / WIDTH, bottom / HEIGHT


HOLE = box(440, 485, 585, 568)
BOARD = box(335, 269, 698, 365)
CONTROLS = box(650, 662, 1020, 725)
POT = (397, 244, 631, 270)
HAND_LABEL = (113, 41, 298, 67)
CASH_HAND_NUMBER = (210, 41, 289, 67)
HAND_ID = re.compile(r"\bID\s*[:;,.•]*\s*([0-9]{8,14})\b", re.IGNORECASE)
ACTION_BUTTONS = ((660, 773), (779, 894), (899, 1013))
FOLD_LABEL_INDEX = 2
TURN_CARD_CORNERS = (
    (449, 497, 472, 535),
    (516, 497, 539, 535),
    *((x + 1, 275, x + 24, 312) for x in (342, 413, 484, 555, 626)),
)


def stars_view(rgb, *, spin=False):
    h, w = rgb.shape[:2]
    if abs(w / h - WIDTH / HEIGHT) > 0.08:
        return None
    # The table rim, label areas and oval felt stay at the same relative
    # positions when the native table is resized.
    rgb16 = rgb[::3, ::3].astype(np.int16)
    red, green, blue = rgb16.transpose(2, 0, 1)
    felt = (green > red + 26) & ((green > blue + 24) if spin else (red > blue + 14))
    felt &= blue < 70

    def area(left, top, right, bottom):
        return np.mean(
            felt[
                round(top * h / HEIGHT / 3) : round(bottom * h / HEIGHT / 3),
                round(left * w / WIDTH / 3) : round(right * w / WIDTH / 3),
            ]
        )

    if (
        min(area(255, 315, 325, 412), area(705, 315, 770, 412)) < 0.82
        or area(340, 400, 685, 422) < 0.84
        or area(22, 310, 100, 419) > 0.08
        or area(922, 310, 1000, 419) > 0.08
    ):
        return None
    return Layout(w, h, HOLE, BOARD, 0, controls=CONTROLS, automatic=True)


def canonical(rgb):
    if rgb.shape[:2] == (HEIGHT, WIDTH):
        return rgb
    return cv2.resize(
        rgb,
        (WIDTH, HEIGHT),
        interpolation=(cv2.INTER_AREA if rgb.shape[1] > WIDTH else cv2.INTER_CUBIC),
    )


def tile(rgb, bounds):
    x, y, r, b = bounds
    return rgb[y:b, x:r]


def ink(rgb):
    if not rgb.size:
        return None
    # All suit hues have at least one dark channel against the white face.
    mask = (np.min(rgb, axis=2) < 131).astype(np.uint8)
    x, y, w, h = cv2.boundingRect(mask)
    if w < 3 or h < 5 or h < w * 0.4 or np.mean(mask[y : y + h, x : x + w]) < 0.14:
        return None
    return cv2.resize(
        mask[y : y + h, x : x + w].astype(np.float32),
        (18, 24),
        interpolation=cv2.INTER_AREA,
    )


def corner(rgb, x, y, w, h):
    rank = rgb[
        y + round(0.043 * h) : y + round(0.238 * h),
        x + round(0.060 * w) : x + round(0.304 * w),
    ]
    suit = rgb[
        y + round(0.238 * h) : y + round(0.420 * h),
        x + round(0.047 * w) : x + round(0.311 * w),
    ]
    return rank, suit


def suit_color(pixels):
    if not pixels.size:
        return None
    pixels = pixels.reshape(-1, 3).astype(np.int16)
    pigment = pixels[np.min(pixels, axis=1) < 115]
    if len(pigment) < 8:
        return None
    r, g, b = np.median(pigment, axis=0)
    if r > g + 58 and r > b + 58:
        return "h"
    if g > r + 43 and g > b + 43:
        return "c"
    if b > r + 58 and b > g + 48:
        return "d"
    if max(r, g, b) < 98 and max(r, g, b) - min(r, g, b) < 29:
        return "s"
    return None


def faces(
    rgb,
    bounds,
    *,
    minimum_width,
    minimum_height,
    maximum_width,
    maximum_height,
    white=208,
    fill=0.52,
):
    area = tile(rgb, bounds)
    mask = (np.min(area, axis=2) >= white).astype(np.uint8)
    x0, y0, _, _ = bounds
    return sorted(
        (x + x0, y + y0, w, h)
        for x, y, w, h, n in cv2.connectedComponentsWithStats(mask)[2][1:]
        if minimum_width <= w <= maximum_width
        and minimum_height <= h <= maximum_height
        and n >= fill * w * h
    )


class StarsCards:
    def __init__(self):
        path = Path(__file__).with_name("stars-ranks.npz")
        with np.load(path, allow_pickle=False) as archive:
            self.keys = archive["keys"]
            self.ranks = archive["masks"]
            self.suit_keys = archive["suit_keys"]
            self.suits = archive["suit_masks"]

    @staticmethod
    def glyph(mask, keys, samples, *, limit, margin):
        if mask is None:
            return None
        errors = np.mean(np.abs(samples - mask), axis=(1, 2))
        scores = sorted(
            (float(min(errors[keys == key])), str(key)) for key in set(keys)
        )
        if (
            len(scores) < 2
            or scores[0][0] > limit
            or scores[1][0] - scores[0][0] < margin
        ):
            return None
        return scores[0][1]

    def card(self, rgb, x, y, w, h):
        rank, suit = corner(rgb, x, y, w, h)
        color = suit_color(suit)
        if color is None or suit_color(rank) != color:
            return None
        if (
            self.glyph(ink(suit), self.suit_keys, self.suits, limit=0.22, margin=0.018)
            != color
        ):
            return None
        rank = self.glyph(ink(rank), self.keys, self.ranks, limit=0.18, margin=0.035)
        return rank + color if rank else None

    def board(self, rgb):
        regions = faces(
            rgb,
            (334, 271, 698, 364),
            minimum_width=61,
            minimum_height=84,
            maximum_width=67,
            maximum_height=91,
        )
        centers = (342, 413, 484, 555, 626)
        if not regions:
            # The corner remains light even when chips hide part of a face.
            # Return unknown instead of interpreting a covered board as preflop.
            corners = [tile(rgb, (x + 4, 278, x + 14, 305)) for x in centers]
            return (), None if any(
                np.mean(np.min(t, axis=2) >= 208) > 0.36 for t in corners
            ) else 0
        if len(regions) not in (3, 4, 5) or any(
            abs(x - expected) > 4 or abs(y - 273) > 4
            for (x, y, _, _), expected in zip(regions, centers)
        ):
            return (), None
        result = tuple(self.card(rgb, *face) for face in regions)
        return (result if all(result) and len(set(result)) == len(result) else ()), len(
            regions
        )

    def hole(self, rgb):
        # The nameplate covers the bottom of the two upright cards. Use the
        # known face aspect ratio for the rank/suit corners.
        regions = faces(
            rgb,
            (440, 484, 585, 568),
            minimum_width=60,
            minimum_height=64,
            maximum_width=67,
            maximum_height=78,
            white=235,
            fill=0.44,
        )
        if len(regions) != 2:
            return ()
        a, b = regions
        if (
            abs(a[1] - b[1]) > 3
            or abs(a[3] - b[3]) > 3
            or abs(a[0] - 446) > 4
            or abs(b[0] - 513) > 4
            or abs(a[1] - 494) > 4
        ):
            return ()
        pair = tuple(
            self.card(rgb, x, y, w, round(w * 88 / 65)) for x, y, w, _ in regions
        )
        return pair if all(pair) and pair[0] != pair[1] else ()

    def read(self, rgb, layout):
        rgb = canonical(rgb)
        # The deal animation can reverse the two cards as they settle.
        # Hand identity depends on the cards, regardless of their order.
        hole = tuple(sorted(self.hole(rgb)))
        board, count = self.board(rgb)
        if count is None or (count and not board) or set(hole) & set(board):
            return Reading(
                hole, (), count, "Checking the board · Waiting for clear card faces."
            )
        return Reading(hole, board, count)


def text_patch(rgb, bounds, *, floor=137):
    patch = tile(rgb, bounds)
    gray = np.min(patch, axis=2)
    mask = gray >= floor
    return np.where(
        mask, np.clip((gray.astype(np.int16) - floor) * 3 + 155, 0, 255), 0
    ).astype(np.uint8)


NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?"
PRICE = rf"(?:\$\s*{NUMBER}|{NUMBER}\s*BB)"
CHIPS = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
SPIN_PRICE = rf"(?:{NUMBER}\s*BB|{CHIPS}(?:\s+CHIPS?)?)"


def amount(text, big_blind, *, spin=False):
    text = text.upper().strip()
    match = re.fullmatch(SPIN_PRICE if spin else PRICE, text)
    if match is None:
        return None
    number = Decimal(re.search(NUMBER, text)[0].replace(",", ""))
    if not text.endswith("BB"):
        return int(number * 100)
    if not spin and big_blind > 100:
        return None
    # Cash labels can omit the fractional part beyond two BB decimals.
    # Accept the displayed label only if rounding or truncation leads to
    # the same single cent amount.
    unit = 100 if spin else 1
    units_per_blind = Decimal(big_blind) / unit
    displayed = number * units_per_blind
    half_tick = Decimal("0.005") * units_per_blind
    if not spin:
        first = (displayed - half_tick).to_integral_value(rounding=ROUND_CEILING)
        stop = (displayed + 2 * half_tick).to_integral_value(rounding=ROUND_CEILING)
        return int(first) if stop - first == 1 else None
    nearest = displayed.to_integral_value(rounding=ROUND_HALF_UP)
    error = abs(nearest - displayed)
    return int(nearest) * unit if error <= half_tick < 1 - error else None


@dataclass(frozen=True)
class SeatRegion:
    x: int
    top: int
    wager_x: int
    wager_y: int


# Clockwise from the preferred bottom seat. 'top' is the top of the nameplate.
SEATS = (
    SeatRegion(511, 567, 556, 468),
    SeatRegion(212, 514, 312, 462),
    SeatRegion(131, 213, 232, 277),
    SeatRegion(511, 129, 465, 227),
    SeatRegion(894, 213, 790, 277),
    SeatRegion(811, 514, 713, 462),
)
SPIN_SEATS = (0, 2, 4)


def live_button(rgb, left, right):
    area = tile(rgb, (left, 667, right, 720)).astype(np.int16)
    r, g, b = area.transpose(2, 0, 1)
    return bool(np.mean((r > 116) & (r - g > 70) & (r - b > 64)) > 0.7)


def turn_pixels(rgb, *, spin=False):
    """Track the visible evidence for a turn without hover and timer colors."""
    rgb = canonical(rgb)
    buttons = tuple(live_button(rgb, *bounds) for bounds in ACTION_BUTTONS)
    if not buttons[0] or not any(buttons[1:]):
        return None
    cards = tuple(tile(rgb, bounds).copy() for bounds in TURN_CARD_CORNERS)
    # Normally the middle button carries the price. When covered, the
    # right-hand All-in button instead carries the remaining stack to call.
    left, right = ACTION_BUTTONS[1 if buttons[1] else 2]
    wager_half_width = 44 if buttons[1] else 58
    text_bounds = (
        HAND_LABEL,
        POT,
        (663, 674, 771, 708),  # Fold
        (left + 2, 672, right - 3, 693),
        (left + 1, 693, right - 3, 716),
        *(
            (
                s.wager_x - wager_half_width,
                s.wager_y - 7,
                s.wager_x + wager_half_width,
                s.wager_y + 8,
            )
            for i, s in enumerate(SEATS)
            if not spin or i in SPIN_SEATS
        ),
    )
    labels = tuple(np.min(tile(rgb, bounds), axis=2) >= 151 for bounds in text_bounds)
    return buttons, cards, labels


def same_turn_pixels(before, after):
    if before is None or after is None or before[0] != after[0]:
        return False
    _, old_cards, old_labels = before
    _, new_cards, new_labels = after
    # A few edge pixels may vary after JPEG encoding. A glyph change or a
    # disappearing button is enough to require a fresh full read.
    return all(
        np.count_nonzero(np.any(cv2.absdiff(old, new) > 33, axis=2)) <= 5
        for old, new in zip(old_cards, new_cards)
    ) and all(
        np.count_nonzero(old != new)
        <= max(
            6 if index == FOLD_LABEL_INDEX else 3, 0.025 * np.count_nonzero(old | new)
        )
        for index, (old, new) in enumerate(zip(old_labels, new_labels))
    )


def back(rgb, region):
    # Two gray rectangles have a bright border above the nameplate and
    # a lighter interior than the empty area.
    roi = tile(rgb, (region.x - 27, region.top - 41, region.x + 28, region.top - 2))
    hi, lo = np.max(roi, axis=2), np.min(roi, axis=2)
    shade = (hi - lo <= 10) & (lo >= 49) & (hi < 107)
    pale = (lo > 163) & (hi - lo <= 31)
    return bool(np.mean(shade[15:36, 4:48]) >= 0.52 and np.sum(pale[1:36]) >= 33)


def timer_pixels(rgb, region):
    roi = tile(
        rgb, (region.x - 55, region.top + 44, region.x + 55, region.top + 54)
    ).astype(np.int16)
    red, green, blue = roi.transpose(2, 0, 1)
    return (
        ((red > 100) | (green > 100))
        & (blue < 78)
        & (np.maximum(red, green) > blue + 56)
    )


def time_bar(rgb, region):
    return bool(np.max(np.sum(timer_pixels(rgb, region), axis=1)) >= 23)


def dim_plate(rgb, region):
    roi = tile(
        rgb, (region.x - 51, region.top + 5, region.x + 52, region.top + 43)
    ).astype(np.int16)
    red, green, blue = roi.transpose(2, 0, 1)
    return np.mean((green > red + 8) & (blue > red + 14)) < 0.22


def dealer_position(rgb):
    area = tile(rgb, (122, 158, 902, 538))
    mask = cv2.inRange(area, (192, 168, 0), (255, 255, 82))
    candidates = [
        (x + 122 + w / 2, y + 158 + h / 2)
        for x, y, w, h, n in cv2.connectedComponentsWithStats(mask)[2][1:]
        if 23 <= w <= 34 and 16 <= h <= 27 and n > 230
    ]
    if len(candidates) != 1:
        return None
    x, y = candidates[0]
    # Seat markers are spaced around the inner rim. Near the center
    # chips may share the marker's yellow, so reject those positions.
    anchors = ((425, 502), (335, 491), (191, 279), (423, 185), (830, 279), (690, 491))
    distance, seat = min(
        ((x - a) ** 2 + (y - b) ** 2, i) for i, (a, b) in enumerate(anchors)
    )
    return seat if distance <= 34**2 else None


def preflop_wagers(seats, total, call, dealer, actor, blinds):
    """Recover a preflop wager from the opening or the verified Call price."""
    if total is None or total < sum(blinds) or dealer is None or len(seats) < 2:
        return seats
    hero = seats[0]
    wagers = [seat.wager for seat in seats]
    missing = [i for i, value in enumerate(wagers) if value is None]
    if not missing:
        return seats
    if total == sum(blinds) and all(
        seat.cards_visible and seat.stack for seat in seats
    ):
        positions = [seat.position for seat in seats]
        if dealer not in positions:
            return seats
        sb = (positions.index(dealer) + (len(seats) > 2)) % len(seats)
        bb = (sb + 1) % len(seats)
        posted = [0] * len(seats)
        posted[sb], posted[bb] = blinds
        if (
            actor != positions[(bb + 1) % len(seats)]
            or any(
                value is not None and value != post
                for value, post in zip(wagers, posted)
            )
            or any(not posted[i] for i in missing)
        ):
            return seats
        wagers = posted
    elif call is None or call < 0 or (hero.stack is not None and call >= hero.stack):
        return seats
    elif len(missing) == 1:
        # The displayed total determines the single missing wager. The Call
        # price below independently checks it even if the stack is unreadable.
        open_amount = total - sum(value for value in wagers if value is not None)
        if open_amount <= 0:
            return seats
        wagers[missing[0]] = open_amount
    elif len(missing) == len(seats) == 2 and hero.stack is not None:
        # At our first big-blind action the other seat has either matched
        # our post or raised. A small blind can face a raise over its post.
        paid, remainder = divmod(total - call, 2)
        expected = blinds[0 if dealer == hero.position else 1]
        if (
            remainder
            or (not call and dealer == hero.position)
            or not all(seat.cards_visible and seat.stack for seat in seats)
            or dealer not in (hero.position, seats[1].position)
            or paid != expected
        ):
            return seats
        wagers[:] = (paid, paid + call)
    else:
        return seats
    if call is not None and max(wagers) - wagers[0] != call:
        return seats
    return [replace(seat, wager=wager) for seat, wager in zip(seats, wagers)]


class StarsTableReader:
    def __init__(self, blinds, *, spin=False):
        self.blinds = blinds
        self.spin = spin
        self.text = None
        self.money = None
        self.low_contrast_money = None
        self.error = ""
        self.hand = None
        self.identified_hand = None
        self.hand_pixels = None
        self.hand_text = None
        self.dealt = set()
        self.displayed_total = None
        self.total = None
        self.verified_buttons = ()

    def read_hand(self, text, patch, visible):
        stamp = (patch >= 175).tobytes()
        if self.identified_hand and stamp == self.hand_pixels:
            key = self.identified_hand
        else:
            # OCR sometimes returns the number alone from this fixed header
            # region, including when the ID prefix is faint or grouped apart.
            match = HAND_ID.search(text)
            bare = re.fullmatch(r"[0-9]{10}", text.strip())
            key = match[1] if match else bare[0] if bare else None
        self.hand = key
        if key:
            if key != self.identified_hand:
                self.dealt.clear()
            self.identified_hand = key
            self.hand_pixels = stamp
            self.dealt.update(i for i, active in enumerate(visible) if active)

    def read(self, rgb, layout, cards):
        rgb = canonical(rgb)
        patches = {"hand": text_patch(rgb, HAND_LABEL)}
        amounts = {"pot": text_patch(rgb, POT)}
        seats = SPIN_SEATS if self.spin else range(len(SEATS))
        visible = [
            bool(cards.hole),
            *(
                i in seats and back(rgb, seat)
                for i, seat in enumerate(SEATS[1:], start=1)
            ),
        ]
        dim_plates = [
            not shown and dim_plate(rgb, seat) for shown, seat in zip(visible, SEATS)
        ]
        live_buttons = [live_button(rgb, left, right) for left, right in ACTION_BUTTONS]
        capped_layout = live_buttons == [True, False, True]
        wager_half_width = 58 if capped_layout else 44
        stack_bounds = [
            (seat.x - 58, seat.top + 25, seat.x + 58, seat.top + 46) for seat in SEATS
        ]
        wager_bounds = [
            (
                seat.wager_x - wager_half_width,
                seat.wager_y - 9,
                seat.wager_x + wager_half_width,
                seat.wager_y + 10,
            )
            for seat in SEATS
        ]
        for i in seats:
            s = SEATS[i]
            patches[i, "name"] = text_patch(
                rgb, (s.x - 63, s.top + 1, s.x + 63, s.top + 25)
            )
            amounts[i, "stack"] = text_patch(
                rgb, stack_bounds[i], floor=130 if visible[i] else 70
            )
            if dim_plates[i] and not self.spin:
                # Boost the dim digits without pulling an adjacent badge or
                # the rim of the nameplate into the same OCR line.
                tight = text_patch(
                    rgb, (s.x - 43, s.top + 27, s.x + 43, s.top + 45), floor=60
                )
                if not np.any(tight[:, (0, -1)]):
                    amounts[i, "stack"] = tight
            patches[i, "action"] = text_patch(
                rgb,
                (s.x - 62, s.top - 44, s.x + 62, s.top - 26),
                floor=93 if not visible[i] else 137,
            )
            amounts[i, "wager"] = text_patch(rgb, wager_bounds[i])
        for idx, ((left, right), active) in enumerate(
            zip(ACTION_BUTTONS, live_buttons)
        ):
            patches["fold" if idx == 0 else "price" if idx == 1 else "raise"] = (
                text_patch(rgb, (left, 670, right, 716)) if active else None
            )
            if idx == 1 and active:
                patches["call_label"] = text_patch(rgb, (left, 671, right, 693))
                amounts["call_amount"] = text_patch(rgb, (left, 692, right, 715))
            if idx == 2 and capped_layout:
                patches["all_in_label"] = text_patch(rgb, (left, 671, right, 693))
                amounts["all_in_amount"] = text_patch(rgb, (left, 692, right, 715))
        try:
            if self.text is None:
                self.text = TextReader()
                self.money = AmountReader(self.text.ocr, self.blinds[1], spin=self.spin)
            words = self.text.read(patches)
            money = self.money.read(amounts)
            self.error = ""
        except (ImportError, OSError, ValueError, RuntimeError, TimeoutError):
            words, money = {}, {}
            self.error = "Windows text recognition unavailable. Showing card odds only."
        if not self.error:
            unreadable = {
                (i, "stack"): text_patch(rgb, bounds, floor=105 if visible[i] else 60)
                for i, bounds in enumerate(stack_bounds)
                if i in seats
                and (visible[i] or dim_plates[i])
                and (i, "stack") not in money
            }
            unreadable.update(
                {
                    (i, "wager"): text_patch(rgb, bounds, floor=110)
                    for i, bounds in enumerate(wager_bounds)
                    if i in seats
                    and (i, "wager") not in money
                    and np.count_nonzero(amounts[i, "wager"]) >= 13
                }
            )
            if "pot" not in money and np.count_nonzero(amounts["pot"]) >= 13:
                unreadable["pot"] = text_patch(rgb, POT, floor=110)
            if unreadable:
                try:
                    if self.low_contrast_money is None:
                        self.low_contrast_money = AmountReader(
                            self.text.ocr, self.blinds[1], spin=self.spin
                        )
                    money = money | self.low_contrast_money.read(unreadable)
                except (ImportError, OSError, ValueError, RuntimeError, TimeoutError):
                    pass
        big = self.blinds[1]
        label = words.get("price", "").strip().upper()
        call_match = re.fullmatch(
            r"CALL\s+(" + (SPIN_PRICE if self.spin else PRICE) + ")", label
        )
        call = (
            0
            if label == "CHECK"
            else amount(call_match[1], big, spin=self.spin)
            if call_match
            else None
        )
        if words.get("call_label", "").strip().upper() == "CALL":
            price = money.get("call_amount")
            if call is None:
                call = price
            elif price is not None and price != call:
                call = None
        fold_button = (
            live_buttons[0] and words.get("fold", "").strip().upper() == "FOLD"
        )
        if not fold_button or not live_buttons[1]:
            call = None
        self.read_hand(words.get("hand", ""), patches["hand"], visible)
        if self.hand is None and np.count_nonzero(patches["hand"]) > 60:
            try:
                if self.hand_text is None:
                    self.hand_text = TextReader()
                header_tiles = {"hand": patches["hand"]}
                if not self.spin:
                    # The screenshot icon and ID label can merge in OCR.
                    header_tiles["number"] = text_patch(rgb, CASH_HAND_NUMBER)
                header = self.hand_text.read(header_tiles)
                number = re.sub(r"\s+", "", header.get("number", ""))
                self.read_hand(header.get("hand", ""), patches["hand"], visible)
                if self.hand is None:
                    self.read_hand(number, patches["hand"], visible)
            except (ImportError, OSError, ValueError, RuntimeError, TimeoutError):
                pass
        players = []
        for i in seats:
            s = SEATS[i]
            name = words.get((i, "name"), "")
            act = words.get((i, "action"), "").upper().strip()
            acting = bool(re.fullmatch(r"TIME\s*:?\s*\d+", name.upper())) or time_bar(
                rgb, s
            )
            stack = money.get((i, "stack"))
            wager = money.get((i, "wager"))
            if wager is None and np.count_nonzero(amounts[i, "wager"]) < 13:
                wager = 0
            move = {
                "FOLD": "fold",
                "CHECK": "check",
                "CALL": "call",
                "RAISE": "raise",
                "BET": "bet",
            }.get(act, "")
            if self.hand and act == "FOLD":
                self.dealt.add(i)
            # A seat seen with cards in this deal, whose plate has dimmed
            # and whose nonzero stack is still visible, has folded. The
            # replay checks its stack delta and position in the action.
            seen_dealt = self.hand is not None and i in self.dealt
            dimmed = seen_dealt and not acting and dim_plates[i]
            folded = act == "FOLD" or (dimmed and bool(stack) and wager is not None)
            if folded:
                move = "fold"
            if i or call is None:
                turn = acting
            else:
                turn = True
            # Keep the seat in the table when the dimmed stack is unreadable.
            # The verified betting ledger can then check the missing balance.
            dealt = visible[i] or folded or bool(wager) or dimmed
            if i and not (dealt or turn):
                continue
            players.append(
                Seat(
                    i,
                    "",
                    stack,
                    wager,
                    move,
                    None,
                    dealt,
                    False,
                    turn,
                    False,
                    visible[i],
                    folded or dimmed,
                )
            )
        # A short all-in call replaces the middle Call button. Confirm it
        # against the hero's balance and the price visible in the chip piles.
        cap = money.get("all_in_amount")
        hero = players[0]
        capped_call = (
            fold_button
            and not live_buttons[1]
            and live_buttons[2]
            and re.fullmatch(
                r"ALL[- ]IN", words.get("all_in_label", "").strip().upper()
            )
            and cap is not None
            and cap == hero.stack
            and cap > 0
            and all(s.wager is not None for s in players)
            and cap <= max(s.wager for s in players) - hero.wager
        )
        if capped_call:
            call = cap
            players[0] = replace(hero, acting=True)
        actors = [s.position for s in players if s.acting]
        actor = actors[0] if len(actors) == 1 else None
        hero_turn = bool(cards.hole and actor == 0 and call is not None)
        pot = money.get("pot")
        self.displayed_total = pot
        dealer = dealer_position(rgb)
        if cards.hole and cards.count == 0 and actor is not None and self.hand:
            players = preflop_wagers(
                players, pot, call if hero_turn else None, dealer, actor, self.blinds
            )
        wagers = [seat.wager for seat in players]
        # The Stars top label includes the current street commitments.
        # Coach's betting replay accepts the collected chips separately.
        self.total = None
        if pot is not None and all(value is not None for value in wagers):
            total = pot
            pot -= sum(wagers)
            if pot < 0 or (cards.count == 0 and (pot != 0 or total < sum(self.blinds))):
                pot = None
            else:
                self.total = total
                if cards.count == 0:
                    # The shared opening replay expects the forced posts
                    # as its preflop pot marker.
                    pot = sum(self.blinds)
        else:
            pot = None
        raise_visible = None
        if hero_turn and capped_call:
            raise_visible = False
        elif hero_turn:
            raise_label = words.get("raise", "").strip().upper()
            if live_buttons[2] and re.search(r"\b(?:BET|RA[I'1]SE)\b", raise_label):
                raise_visible = True
        self.verified_buttons = ()
        if hero_turn:
            self.verified_buttons = (
                (0, "fold", None),
                (2 if capped_call else 1, "call" if call else "check", call or None),
            )
        return Table(
            tuple(players),
            dealer,
            cards.count,
            pot,
            actor,
            hero_turn,
            call if hero_turn else None,
            bool(cards.hole),
            raise_visible,
        )


class AmountReader:
    """Strict OCR for the small isolated monetary labels on the table."""

    def __init__(self, ocr, big, *, spin=False):
        self.ocr, self.big = ocr, big
        self.spin = spin
        self.previous = None
        self.values = {}
        self.fonts = {
            h: ImageFont.truetype("arialbd.ttf", round(1.25 * h)) for h in (18, 22, 27)
        }

    def read(self, patches):
        tiles = {}
        for key, patch in patches.items():
            x, y, w, h = cv2.boundingRect((patch > 149).astype(np.uint8))
            if w >= 12 and 6 <= h <= 23:
                tiles[key] = patch[y : y + h, x : x + w]
        stamp = tuple((key, tile.shape, tile.tobytes()) for key, tile in tiles.items())
        if stamp == self.previous:
            return self.values
        if not tiles:
            return {}
        row_height = 51
        canvas = Image.new("L", (620, len(tiles) * len(self.fonts) * row_height + 8), 0)
        draw = ImageDraw.Draw(canvas)
        keys = []
        for key, tile in tiles.items():
            for height, font in self.fonts.items():
                top = row_height * len(keys) + 8
                draw.text((10, top), "Price:", font=font, fill=255, anchor="lt")
                left = round(draw.textlength("Price:", font=font)) + 21
                resized = cv2.resize(
                    tile,
                    None,
                    fx=height / tile.shape[0],
                    fy=height / tile.shape[0],
                    interpolation=cv2.INTER_CUBIC,
                )
                canvas.paste(Image.fromarray(resized), (left, top))
                draw.text(
                    (left + resized.shape[1] + 12, top),
                    "chips",
                    font=font,
                    fill=255,
                    anchor="lt",
                )
                keys.append(key)
        stream = BytesIO()
        canvas.save(stream, "PNG", compress_level=1)
        lines = {}
        for row in asyncio.run(self.ocr(stream.getvalue())):
            y = int(row["y"] * canvas.height // row_height)
            if 0 <= y < len(keys):
                lines.setdefault(y, []).append((row["x"], row["text"]))
        candidates = {}
        punctuation = {}
        for i, rows in lines.items():
            label = " ".join(text for _, text in sorted(rows))
            label = re.sub(r"(?<=\d)\s*\.\s*(?=\d)", ".", label)
            match = re.fullmatch(
                r"\s*Price\s*:\s*(.*?)\s*chips\s*", label, re.IGNORECASE
            )
            if not match:
                continue
            key = keys[i]
            if key not in punctuation:
                punctuation[key] = amount_punctuation(tiles[key])
            token = match[1]
            if not self.spin:
                token = confirm_cash_prefix(token, *punctuation[key])
            token = confirm_decimal(token, *punctuation[key], tiles[key].shape[0])
            # Reject a numeric read if its visible label still includes
            # extra glyphs such as a dropped "BB" suffix.
            if (
                self.spin
                and token
                and re.fullmatch(CHIPS, token)
                and len(punctuation[key][1]) != len(token.replace(",", ""))
            ):
                continue
            if token and (value := amount(token, self.big, spin=self.spin)) is not None:
                candidates.setdefault(key, []).append(value)
        # At least two scales must agree. A clipped decimal can otherwise turn
        # a 3.50 BB bet into 350 BB.
        values = {
            key: claims[0]
            for key, claims in candidates.items()
            if len(claims) >= 2 and len(set(claims)) == 1
        }
        self.previous, self.values = stamp, values
        return values


def amount_punctuation(tile):
    h, w = tile.shape
    parts = cv2.connectedComponentsWithStats((tile >= 175).astype(np.uint8))[2][1:]
    dots = tuple(
        (x, dw)
        for x, y, dw, dh, n in parts
        if 0.08 * w < x < 0.73 * w
        and y >= 0.66 * h
        and 1 <= dh <= 0.3 * h
        and dw <= 0.4 * h
        and n >= 2
    )
    glyphs = tuple(sorted((x, dw) for x, _, dw, dh, _ in parts if dh >= 0.65 * h))
    return dots, glyphs


def dot_between(dots, glyphs, digits, whole):
    if len(dots) != 1 or len(glyphs) != digits + 2:
        return False
    x, width = dots[0]
    left, left_width = glyphs[whole - 1]
    return left + left_width <= x and x + width <= glyphs[whole][0]


def confirm_cash_prefix(token, dots, glyphs):
    # The small cash labels can OCR $0.50 as SO.50 and $4 as S4.
    # Require a separate currency glyph and a matching decimal position.
    match = re.fullmatch(r"([$S])\s*(\d+|O)(?:\.(\d{2}))?", token)
    if not match:
        return token
    prefix, whole, fraction = match.groups()
    if prefix == "$" and whole != "O":
        return token
    if whole == "O" and fraction is None:
        return token
    if fraction is None:
        if not dots and len(glyphs) == len(whole) + 1:
            return f"${whole}"
    elif len(dots) == 1 and len(glyphs) == len(whole) + len(fraction) + 1:
        x, width = dots[0]
        left, left_width = glyphs[len(whole)]
        if left + left_width <= x and x + width <= glyphs[len(whole) + 1][0]:
            return f"${whole.replace('O', '0')}.{fraction}"
    return token


def confirm_decimal(token, dots, glyphs, height=None):
    if re.search(r"(?<=\d)\s+(?=\d)", token):
        # OCR can split a narrow leading 1 off the rest of a stack. Join
        # digits only in one BB label with matching geometry and decimal.
        compact = re.sub(r"(?<=\d)\s+(?=\d)", "", token)
        match = re.fullmatch(r"([0-9]{1,8})\.([0-9]{1,2})\s*BB", compact, re.IGNORECASE)
        if not match or not height:
            return None
        whole, fraction = match.groups()
        digits = len(whole) + len(fraction)
        if not dot_between(dots, glyphs, digits, len(whole)):
            return None
        if any(
            b - (a + width) > height for (a, width), (b, _) in pairwise(glyphs[:digits])
        ):
            return None
        return compact
    if not dots or "." in token:
        return token
    match = re.fullmatch(r"(\d{3,8})\s*BB", token, re.IGNORECASE)
    if not match:
        return None
    digits = match[1]
    # Accept a missing decimal only when the source has a dot between
    # the correct number of full-height digits, followed by the two Bs.
    if not dot_between(dots, glyphs, len(digits), len(digits) - 2):
        return None
    return f"{digits[:-2]}.{digits[-2:]} BB"
