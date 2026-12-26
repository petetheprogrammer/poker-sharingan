"""Execute an enabled Coach decision through a verified foreground window."""

import re
from dataclasses import dataclass
from math import ceil
from time import monotonic

import cv2
import numpy as np

from stars_table import (
    ACTION_BUTTONS,
    canonical,
    live_button,
    same_turn_pixels,
    turn_pixels,
)
from stars_table import (
    amount as stars_amount,
)
from wide_table import NUMBER, TextReader, _numbers, action_regions, money
from window_capture import ACTION_DELAY_SECONDS, click_client
from window_capture import user as window_api

CLICK_WINDOW = 0.22
MAX_TURN_FRAME_AGE = 0.55


@dataclass(frozen=True)
class Control:
    kind: str
    amount: int | None
    box: tuple[int, int, int, int]


def read_label(label, box, state, big, *, stars=False, spin=False):
    """Translate the visible label to the action and its exact table price."""
    label = " ".join(label.upper().split())
    if label in ("FOLD", "CHECK"):
        return Control(label.lower(), None, box)
    match = re.fullmatch(r"(CALL|ALL[ -]IN|RAISE TO|BET) (.+)", label)
    if not match:
        # ReBet's preflop buttons spell out both the total in BB and the
        # corresponding chip amount. Require those two reads to agree.
        preset = re.fullmatch(r"RAISE ([234])\s*BB (" + NUMBER + ")", label)
        if preset and not stars and state.board_count == 0:
            sized = money(preset[2])
            if sized == int(preset[1]) * big:
                return Control("raise", sized, box)
        # An unopened postflop pot has no distinction between an
        # opening bet and raise-to. Confirm a visible percent against
        # the pot when OCR recognizes the multiplier badge.
        if not stars and state.board_count and not max(state.current):
            preset = re.fullmatch(
                r"RAISE (25|33|50|66|67|75|100|125|150)(?:%|0/0) (" + NUMBER + ")",
                label,
            )
            if preset:
                sized = money(preset[2])
                if (
                    sized
                    and abs(sized * 100 - sum(state.before) * int(preset[1])) <= 100
                ):
                    return Control("raise", sized, box)
            direct = re.fullmatch(r"RAISE (" + NUMBER + ")", label)
            if direct and (sized := money(direct[1])):
                return Control("raise", sized, box)
        return None
    verb, price = match.groups()
    if stars:
        sized = stars_amount(price, big, spin=spin)
    else:
        sized = money(price) if re.fullmatch(NUMBER, price) else None
    if not sized:
        return None
    if verb == "ALL-IN" or verb == "ALL IN":
        if state.limits and sized == state.limits[0] - state.current[0]:
            if max(state.current) >= state.limits[0]:
                return Control("call", sized, box)
            if not state.current[0]:
                return Control("raise", state.limits[0], box)
        return None
    if verb == "BET" and max(state.current):
        return None
    return Control("call" if verb == "CALL" else "raise", sized, box)


def piece(rgb, box):
    x, y, width, height = box
    return rgb[y : y + height, x : x + width]


def pixels(box, width, height):
    x, y, right, bottom = (
        round(v * s) for v, s in zip(box, (width, height, width, height))
    )
    return x, y, right - x, bottom - y


def same_pixels(reference, current):
    return (
        reference.shape == current.shape
        and reference.size
        and np.count_nonzero(np.any(cv2.absdiff(reference, current) > 32, axis=2))
        <= max(4, reference.shape[0] * reference.shape[1] // 2000)
    )


def history(actions):
    return tuple((step["seat"], step["type"], step.get("to")) for step in actions)


@dataclass(frozen=True)
class Turn:
    hand: object
    state: object
    spot: object
    captured: float
    shape: tuple
    controls: tuple
    checks: tuple
    stars_guard: object = None


class WindowActions:
    def __init__(self, target, *, stars=False, spin=False):
        self.target = target
        self.stars = stars
        self.spin = spin
        self.armed = False
        self.status = ""
        self.sent = None
        self.reader = None
        self.countdown = None

    def cancel_countdown(self):
        self.countdown = None

    def arm(self, enabled):
        self.armed = bool(enabled)
        self.cancel_countdown()
        self.status = "Waiting for a verified recommendation" if enabled else ""

    def prepare(
        self,
        rgb,
        spot,
        hand,
        state,
        blinds,
        view,
        seats,
        captured,
        *,
        verified_buttons=(),
    ):
        if (
            state is None
            or hand is None
            or state.actor != 0
            or state.board_count != spot.board_count
            or len(state.actions) < 2
            or state.actions[0]["type"] != "post_sb"
            or state.actions[1]["type"] != "post_bb"
            or not state.limits
        ):
            return None
        height, width = rgb.shape[:2]
        image = canonical(rgb) if self.stars else rgb
        if self.stars:
            guard = turn_pixels(image, spin=self.spin)
            if guard is None:
                return None
            boxes = tuple(
                (left, 670, right - left, 46)
                for left, right in ACTION_BUTTONS
                if live_button(image, left, right)
            )
            allowed = tuple(
                ("fold",)
                if left == ACTION_BUTTONS[0][0]
                else ("call", "check")
                if left == ACTION_BUTTONS[1][0]
                else ("raise",)
                if live_button(image, *ACTION_BUTTONS[1])
                else ("call",)
                for left, _, _, _ in boxes
            )
            public = ()
        else:
            regions = action_regions(image, wager_buttons=True)
            if not regions:
                return None
            fold, price, _, presets = regions
            boxes = (fold, price, *presets)
            allowed = (("fold",), ("call", "check"), *(("raise",) for _ in presets))
            pot = view.box(0, 36 + 43 * view.piece, 196 * view.piece, 42 * view.piece)
            public = (
                view.hole,
                view.board,
                pot,
                *(box for seat in seats for box in (seat.plate, seat.wager)),
            )
            public = tuple(pixels(box, width, height) for box in public)
            guard = None
        # PokerStars already verified these labels and the call price
        # during the main table read. Reuse that evidence for basic moves.
        known = (
            {
                ACTION_BUTTONS[index][0]: (verb, amount)
                for index, verb, amount in verified_buttons
            }
            if self.stars
            else {}
        )
        patches = {}
        for i, box in enumerate(boxes):
            if box[0] in known:
                continue
            patch = piece(image, box)
            split = 23 if self.stars else round(0.46 * box[3])
            for floor in (90, 128):
                patches[i, floor, "full"] = _numbers(patch, floor=floor)
                if (self.stars and i > 0) or (not self.stars and i > 1):
                    patches[i, floor, "verb"] = _numbers(patch[:split], floor=floor)
                    patches[i, floor, "price"] = _numbers(patch[split:], floor=floor)
        if patches and self.reader is None:
            self.reader = TextReader()
        words = self.reader.read(patches) if patches else {}
        controls = []
        for i, box in enumerate(boxes):
            if box[0] in known:
                kind, amount = known[box[0]]
                if kind in allowed[i]:
                    controls.append(Control(kind, amount, box))
                continue
            claims = []
            for floor in (90, 128):
                labels = (
                    words.get((i, floor, "full"), ""),
                    words.get((i, floor, "verb"), "")
                    + " "
                    + words.get((i, floor, "price"), ""),
                )
                found = {
                    control
                    for label in labels
                    if (
                        (
                            control := read_label(
                                label,
                                box,
                                state,
                                blinds[1],
                                stars=self.stars,
                                spin=self.spin,
                            )
                        )
                        is not None
                        and control.kind in allowed[i]
                    )
                }
                if len(found) != 1:
                    break
                claims.append(found.pop())
            if len(claims) == 2 and claims[0] == claims[1]:
                controls.append(claims[0])
        checks = tuple((box, piece(image, box).copy()) for box in public)
        checks += tuple((c.box, piece(image, c.box).copy()) for c in controls)
        return Turn(
            hand, state, spot, captured, (height, width), tuple(controls), checks, guard
        )

    def inspect(self, fresh, client_size, captured, turn, decision):
        previous = self.countdown
        self.cancel_countdown()
        if not self.armed or turn is None or not decision:
            return
        move = decision.get("action") or {}
        kind = move.get("type")
        state, spot = turn.state, turn.spot
        paid = state.current[0]
        current = max(state.current)
        if (
            spot.call_amount != min(current, state.limits[0]) - paid
            or paid >= state.limits[0]
        ):
            return
        if kind == "raise":
            amount = move.get("to")
            if (
                spot.visible_raise is not True
                or type(amount) is not int
                or amount <= current
                or state.apply(amount) is None
            ):
                return
        elif kind == "call":
            amount = spot.call_amount
            if (
                amount <= 0
                or move.get("added") != amount
                or state.apply(paid + amount) is None
            ):
                return
        elif (kind == "check" and spot.call_amount == 0) or (
            kind == "fold" and spot.call_amount > 0
        ):
            amount = None
        else:
            return
        if (
            ACTION_DELAY_SECONDS
            and window_api.GetForegroundWindow() != self.target.hwnd
        ):
            self.status = "Bring the shared table to the foreground"
            return
        deadline = captured + CLICK_WINDOW
        now = monotonic()
        if (
            not 0 <= captured - turn.captured <= MAX_TURN_FRAME_AGE
            or now >= deadline
            or not self.target.showing()
        ):
            self.status = "Waiting for a fresh table frame"
            return
        timeline = history(state.actions)
        if self.sent and self.sent[0] == turn.hand:
            _, previous, expected = self.sent
            n = len(previous)
            if (
                len(timeline) <= n
                or timeline[:n] != previous
                or timeline[n] != expected
            ):
                self.status = "Waiting for the table to record the last action"
                return
        width, height = client_size
        if fresh.shape[:2] != turn.shape:
            self.status = "Waiting for matching window size"
            return
        image = canonical(fresh) if self.stars else fresh
        if self.stars and not same_turn_pixels(
            turn.stars_guard, turn_pixels(image, spin=self.spin)
        ):
            self.status = "Waiting for the cards and price to match"
            return
        matches = [c for c in turn.controls if (c.kind, c.amount) == (kind, amount)]
        if len(matches) != 1:
            self.status = (
                "No exact bet or raise button. Play this move manually."
                if kind == "raise"
                else f"Waiting for a clear {kind.capitalize()} button"
            )
            return
        if not all(same_pixels(ref, piece(image, box)) for box, ref in turn.checks):
            self.status = "Waiting for the table and buttons to match"
            return
        x, y, w, h = matches[0].box
        sh, sw = image.shape[:2]
        if self.stars:
            point = (round((x + w / 2) * width / sw), round((y + h / 2) * height / sh))
        else:
            factor = min(1.0, 2560 / width, 1600 / height)
            scaled_height = round(height * factor)
            crop_top = scaled_height - sh
            if sw != round(width * factor) or crop_top not in (
                0,
                round(scaled_height * 0.10),
            ):
                return
            point = (
                round((x + w / 2) / factor),
                round((y + h / 2 + crop_top) / factor),
            )
        if not (0 <= point[0] < width and 0 <= point[1] < height):
            return
        if ACTION_DELAY_SECONDS:
            # Use the latest verified frame throughout. The countdown never
            # schedules a click against the image that started it.
            proposal = (
                turn.hand,
                state,
                tuple(map(tuple, decision.get("screen_cards", ()))),
                matches[0],
                client_size,
                point,
            )
            if (
                previous is not None
                and proposal == previous[0]
                and 0 < captured - previous[2] <= MAX_TURN_FRAME_AGE
            ):
                ready_at = previous[1]
            else:
                ready_at = now + ACTION_DELAY_SECONDS
            if captured < ready_at or now < ready_at:
                self.countdown = proposal, ready_at, captured
                remaining = max(0.1, ceil((ready_at - now) * 10) / 10)
                self.status = f"{kind.capitalize()} in {remaining:.1f} s"
                return
        if click_client(self.target.hwnd, client_size, point, deadline):
            verb = "bet" if kind == "raise" and not current else kind
            self.sent = (
                turn.hand,
                timeline,
                (0, verb, amount if kind == "raise" else None),
            )
            self.status = "Sent " + kind.capitalize() + ". Waiting for the table."
        elif window_api.GetForegroundWindow() != self.target.hwnd:
            self.status = "Bring the shared table to the foreground"
        else:
            self.status = "Waiting for the shared button to be unobstructed"
