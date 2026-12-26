"""Read only visible opponent nameplates and exposed card faces.

The ordinary balance, turn and hero-card recognizers never take inputs
from these reads. A scored card uses the existing local Rebet glyphs.
"""

from __future__ import annotations

import asyncio
import io
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from poker_now import load_phone_ocr
from wide_cards import WideCards, crop, white_regions
from wide_table import seat_views


@dataclass(frozen=True)
class Patch:
    index: int
    name: np.ndarray | None
    fan: np.ndarray | None
    back: bool
    dim: bool
    confirm_only: bool = False


def name_line(plate, *, lit=False):
    """Find the complete name despite slight drift of the estimated felt.
    Avoid passing the adjacent avatar or the stack through to OCR."""
    if not plate.size or min(plate.shape[:2]) < 12:
        return None
    gray = cv2.cvtColor(plate, cv2.COLOR_RGB2GRAY)
    H, W = gray.shape
    h, w = round(H * 22 / 28), round(W * 121 / 137)
    y, x = round(H * 4 / 28), round(W * 8 / 137)
    if lit and x:
        # The orange turn ring can reach the edge of the name crop. Mask
        # only its color in the outer margins, preserving clipped white text.
        r, g, b = cv2.split(plate)
        ring = (r >= 147) & (cv2.subtract(r, g) > 24) & (cv2.subtract(r, b) > 56)
        ring[:, x:-x] = False
        gray[ring] = 0
    # Inspect the outer margin too. A thin first letter can fall entirely
    # outside the original estimate, leaving a plausible shorter username.
    left, top, width, height = cv2.boundingRect((gray > 130).astype(np.uint8))
    if (
        left == 0
        or top == 0
        or left + width >= W
        or top + height >= H
        or not 12 <= width < w - 1
        or not 5 <= height <= 0.85 * h
    ):
        return None
    x = max(0, min(W - w, min(left - 2, max(x, left + width + 2 - w))))
    y = max(0, min(H - h, min(top - 2, max(y, top + height + 2 - h))))
    name = gray[y : y + h, x : x + w]
    if np.mean(name < 62) < 0.52 or np.count_nonzero(name > 135) < 9:
        return None
    return name


def patches(rgb, view, seats=None):
    """Detach tiny plate and face crops so a queue never holds full video."""
    if not hasattr(view, "box"):
        return ()
    out = []
    for seat in seats if seats is not None else seat_views(rgb, view, False):
        if seat.index == 0:
            continue
        plate = crop(rgb, seat.name_box)
        name = name_line(plate, lit=seat.lit)
        confirm_only = False
        fan = crop(rgb, seat.face_box)
        # White face detection is independent of the card-back color test.
        # A red suit or a winning badge can cover part of a valid hand.
        if (
            fan.size
            and cv2.countNonZero(cv2.inRange(fan, (181, 181, 181), (255, 255, 255)))
            > 0.16 * fan.shape[0] * fan.shape[1]
        ):
            fan = fan.copy()
            if name is None and plate.size and min(plate.shape[:2]) >= 12:
                # A reveal graphic can cross the outer plate margin while
                # leaving the entire username intact. This crop may match
                # an existing name mask but must never create a new name.
                h, w = plate.shape[:2]
                x, y = round(w * 8 / 137), round(h * 4 / 28)
                center = plate[y:y + round(h * 22 / 28), x:x + round(w * 121 / 137)]
                name = cv2.cvtColor(center, cv2.COLOR_RGB2GRAY)
                confirm_only = True
        else:
            fan = None
        if name is not None or fan is not None:
            out.append(Patch(seat.index, name, fan, seat.visible, seat.dim, confirm_only))
    return tuple(out)


PLACEHOLDER = re.compile(
    r"(?:invite|empty|waiting|away|fold(?:ed)?|check(?:ed)?|bet|raise|call|all[ -]?in|"
    r"sit(?:ting)?[ -]?out|seat *\d+|player *\d*|you|rebet|dealer|stand|winner|reserved|"
    r"join|open|balance|sitting|muck|show|leave|add chips)",
    re.IGNORECASE,
)


def clean_name(raw):
    value = unicodedata.normalize("NFC", raw.strip())
    if (
        not 3 <= len(value) <= 30
        or PLACEHOLDER.fullmatch(value)
        or not any(c.isalpha() for c in value)
        or ".." in value
        or re.fullmatch(r"[\w][\w .'-]*[\w]", value) is None
    ):
        return ""
    return value


def text_mask(tile):
    return cv2.resize(tile, (120, 22), interpolation=cv2.INTER_AREA)


def similar(a, b, *, name=False):
    if a is None or b is None:
        return False
    # Allow a small displacement from felt fitting. The test uses text pixels
    # instead of averaging over the typically empty part of the nameplate.
    a = cv2.copyMakeBorder(a, 2, 2, 3, 3, cv2.BORDER_REPLICATE)
    _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED))
    if score < 0.91 or not name:
        return score >= 0.91
    # A near-identical handle may differ by one digit. Require a fresh OCR
    # vote if even a small cluster of ink changes after alignment.
    difference = cv2.absdiff(a[y : y + b.shape[0], x : x + b.shape[1]], b)
    strong = (difference > 100).astype(np.uint8)
    return cv2.boxFilter(strong, -1, (8, 11), normalize=False).max() < 5


def vertical_stem(image, text, pos):
    """Check for the flag of a 1 versus the unadorned stem of a lowercase L.

    Use this only to arbitrate exact OCR alternatives. An unclear stem, or
    more than one possible component, leaves the spelling unresolved.
    """
    if image.shape[0] < 16:
        return ""
    ink = (image > 120).astype(np.uint8)
    x0, _, w, h = cv2.boundingRect(ink)
    if not w or h < 7:
        return ""
    target = x0 + (pos + 0.5) * w / len(text)
    possible = []
    for left, top, width, height, pixels in cv2.connectedComponentsWithStats(ink)[2][
        1:
    ]:
        if (
            abs(left + width / 2 - target) > max(0.78 * h, 1.14 * w / len(text))
            or height < 0.82 * h
            or width > 0.55 * height
        ):
            continue
        f = ink[top : top + height, left : left + width]
        top_width = np.max(f[: max(1, height // 3)].sum(axis=1))
        shaft = np.median(f[height // 2 :].sum(axis=1))
        if shaft >= 1 and top_width >= 1.55 * shaft and width >= 0.36 * height:
            possible.append("1")
        elif (
            top_width <= 1.22 * shaft
            and pixels >= width * height * 0.80
            and width <= 0.37 * height
        ):
            possible.append("l")
    return possible[0] if len(possible) == 1 else ""


@lru_cache(maxsize=1)
def plate_font():
    return ImageFont.truetype("arialbd.ttf", 13)


def glyph_score(tile, word):
    """Independent check for high-contrast lookalikes using the whole line.
    A different font or a clipped string must not supply a correction."""
    font = plate_font()
    img = Image.new("L", (round(font.getlength(word)) + 12, 22), 22)
    ImageDraw.Draw(img).text((6, 11), word, fill=255, anchor="lm", font=font)
    scale = round(tile.shape[1] / 121, 1)
    if scale != 1:
        img = img.resize(
            (round(img.width * scale), round(img.height * scale)),
            Image.Resampling.LANCZOS,
        )
    ink = np.array(img)
    left, top, w, h = cv2.boundingRect((ink > 118).astype(np.uint8))
    _, _, width, height = cv2.boundingRect((tile > 118).astype(np.uint8))
    if (
        not w
        or not h
        or abs(w - width) > max(1.75, width * 0.03)
        or abs(h - height) > 2
    ):
        return 0.0
    roi = ink[max(0, top - 2) : top + h + 2, max(0, left - 2) : left + w + 2]
    search = cv2.copyMakeBorder(tile, 4, 4, 6, 6, cv2.BORDER_CONSTANT, value=22)
    if search.shape[1] < roi.shape[1] or search.shape[0] < roi.shape[0]:
        return 0.0
    return float(cv2.matchTemplate(search, roi, cv2.TM_CCOEFF_NORMED).max())


def verify_word(tile, name):
    # OCR often repeats one systematic substitution at every zoom. Only
    # change an exact optical alternative with a near pixel-for-pixel fit.
    # Never look up another stored player or learn a spelling from results.
    swaps = {"1": "l", "l": "1", "I": "1", "0": "o", "o": "0", "O": "0", " ": "_"}
    runs = list(re.finditer(r"1+|l+|I+|0+|o+|O+| +", name))
    if not runs or not name.isascii():
        return name
    choices = [(glyph_score(tile, name), name)]
    for run in runs:
        i, j = run.span()
        option = name[:i] + swaps[name[i]] * (j - i) + name[j:]
        choices.append((glyph_score(tile, option), option))
    (score, best), (second, _) = sorted(choices, reverse=True)[:2]
    if best != name and score - second > 0.08:
        if score >= 0.975:
            return best
        if score >= 0.855:
            return ""
    return "" if " " in name else name


def consensus(tile, samples):
    """Never coalesce lookalike accounts by approximate string distance."""
    votes = Counter(v for v in map(clean_name, samples) if v)
    if not votes:
        return ""
    name, count = votes.most_common(1)[0]
    if len(votes) > 1:
        for other in votes:
            if other == name or len(other) != len(name):
                continue
            differences = [i for i in range(len(name)) if name[i] != other[i]]
            if len(differences) == 1 and {
                name[differences[0]],
                other[differences[0]],
            } <= {"l", "1", "I"}:
                k = differences[0]
                match = vertical_stem(tile, name, k)
                if not match or match not in (name[k], other[k]):
                    return ""
                selected = name[:k] + match + name[k + 1 :]
                if votes[selected] and count + votes[other] >= 3:
                    return selected
                return ""
    if count < 3 or any(n >= count - 1 for v, n in votes.items() if v != name):
        return ""
    # Reject internally inconsistent single readings even if the backend
    # made the same error at every zoom. Never silently change the handle.
    for i in range(1, len(name) - 1):
        if name[i] in "1l" and name[i - 1].isalpha() and name[i + 1].isalpha():
            stem = vertical_stem(tile, name, i)
            if stem and stem != name[i]:
                return ""
    return verify_word(tile, name)


class NameReader:
    """Batch names at multiple optical scales, away from the price OCR."""

    def __init__(self):
        self.ocr = load_phone_ocr()
        self.font = ImageFont.truetype("arialbd.ttf", 36)

    def read(self, fields, retry=()):
        if not fields:
            return {}
        if len(fields) > 4:
            keys = list(fields)
            return {
                k: v
                for start in range(0, len(keys), 4)
                for k, v in self.read(
                    {i: fields[i] for i in keys[start : start + 4]}, retry
                ).items()
            }
        tiles = []
        for key, im in fields.items():
            # A third failed read of identical pixels adds no information.
            # Retry a sharpened copy. All shape checks still use the original.
            if key in retry:
                im = cv2.addWeighted(
                    im, 1.5, cv2.GaussianBlur(im, (3, 3), 0.8), -0.5, 0
                )
            for scale in (3, 4, 5, 5, 6):
                h, w = im.shape
                zoom = min(scale, 155 / h, 990 / w)
                resized = cv2.resize(
                    im, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_CUBIC
                )
                tiles.append((key, resized))
        width = max(im.shape[1] for _, im in tiles) + 215
        height = sum(im.shape[0] + 26 for _, im in tiles)
        sheet = Image.new("L", (width, height), 0)
        pen = ImageDraw.Draw(sheet)
        boxes = []
        top = 13
        for idx, (key, tile) in enumerate(tiles):
            end = top + tile.shape[0]
            if idx % 5 != 3:
                pen.text(
                    (8, (top + end) // 2), "Name", fill=255, font=self.font, anchor="lm"
                )
            sheet.paste(Image.fromarray(tile), (168, top))
            boxes.append((key, top, end, []))
            top = end + 26
        data = io.BytesIO()
        sheet.save(data, "PNG", compress_level=1)
        rows = asyncio.run(self.ocr(data.getvalue()))
        for item in rows:
            x, y, _, bottom = item["bounds"]
            if x * width < 136:
                continue
            for _, a, b, words in boxes:
                if a <= (y + bottom) * height / 2 < b:
                    words.append((x, item["text"].strip()))
                    break
        readings = {k: [] for k in fields}
        for key, _, _, words in boxes:
            if len(words) == 1:
                readings[key].append(words[0][1])
        return {k: consensus(fields[k], samples) for k, samples in readings.items()}


class SeatReader:
    """Evidence belongs to the current visible plate, never to a seat alone."""

    def __init__(self, faces=None):
        self.faces = WideCards(faces)
        self.text = None
        self.reset()

    def reset(self):
        self.labels = {}
        self.stable = {}
        self.pending = {}
        self.attempts = {}
        self.blocked = set()
        self.last = {}

    def resolve(self, views):
        needed = {}
        fresh = {}
        for p in views:
            key = p.index
            if key in self.blocked or p.name is None:
                continue
            previous = self.labels.get(key)
            mask = text_mask(p.name)
            if p.confirm_only:
                if key in self.stable and similar(previous, mask, name=True):
                    fresh[key] = self.stable[key]
                continue
            if previous is not None and similar(previous, mask, name=True):
                if key in self.stable:
                    fresh[key] = self.stable[key]
                    continue
                if self.attempts.get(key, 0) >= 5:
                    continue
            else:
                self.labels[key] = mask
                self.attempts[key] = 0
                self.pending.pop(key, None)
                # An unreadable changed plate suspends attribution immediately.
                self.stable.pop(key, None)
            needed[key] = p.name
        if needed:
            if self.text is None:
                self.text = NameReader()
            retry = {key for key in needed if self.attempts.get(key, 0) >= 2}
            names = self.text.read(needed, retry)
            for key in needed:
                self.attempts[key] = self.attempts.get(key, 0) + 1
                word = names.get(key)
                if not word:
                    self.pending.pop(key, None)
                    continue
                old, n = self.pending.get(key, ("", 0))
                n = n + 1 if old == word else 1
                self.pending[key] = (word, n)
                if n >= 2:
                    if self.last.get(key, word) != word:
                        self.blocked.add(key)
                        self.stable.pop(key, None)
                    else:
                        self.last[key] = self.stable[key] = fresh[key] = word
        named = Counter(v.casefold() for v in self.stable.values())
        for key, word in tuple(self.stable.items()):
            if named[word.casefold()] > 1:
                self.blocked.add(key)
                self.stable.pop(key, None)
                fresh.pop(key, None)
        return fresh

    def pair(self, fan):
        if fan is None:
            return ()
        # The hero and opponent fans share the same corner artwork. Reject
        # plaques and unrelated white regions extending into the crop.
        parts = [
            r
            for r in white_regions(fan, max(50, fan.shape[0] * fan.shape[1] * 0.015))
            if r[2] >= 13 and r[3] >= 14
        ]
        if not 1 <= len(parts) <= 2:
            return ()
        width = fan.shape[1]
        x0 = min(x for x, *_ in parts)
        x1 = max(x + w for x, _, w, _, _ in parts)
        if (
            not 0.49 * width <= x1 - x0 <= 0.88 * width
            or abs(x1 + x0 - width) > 0.22 * width
            or sum(row[4] for row in parts) < 0.17 * width * fan.shape[0]
        ):
            return ()
        pair = self.faces.holes(fan)
        if pair or len(parts) != 1:
            return pair
        # At enlarged zoom the bright rim can add several pixels to
        # the fan's width without changing the printed corner size.
        x, y, w, h, _ = parts[0]
        if w < 88 or not 1.7 <= w / h <= 2.4:
            return ()
        found = []
        for dx, dy, tilt in ((.116, .176, -13), (.605, .121, 13)):
            cx, cy = x + dx * w, y + dy * w
            nominal = self.faces.corner(fan, cx, cy, tilt, w / 198)
            votes = {nominal} if nominal else set()
            for factor in (.98, .96):
                hits = [self.faces.corner(fan, cx + a, cy + b, tilt, w / 198 * factor)
                        for a, b in ((0, 0), (0, -.5), (0, .5), (-.5, 0), (.5, 0))]
                votes.update(c for c in hits if c)
                if len(votes) != 1 or hits.count(None) > 2:
                    return ()
            found.append(votes.pop())
        return tuple(found) if found[0] != found[1] else ()


def card_strip(patch):
    """Return the card rectangle, excluding the name and balance below it.
    Accept a bright pair even if the rank recognizer cannot classify it."""
    if not patch.index or patch.dim or patch.back or patch.fan is None:
        return None
    fan = patch.fan
    h, w = fan.shape[:2]
    # Only consider the part above the seat plate. No labels or balances.
    area = fan[: round(0.85 * h), round(0.065 * w) : round(0.935 * w)]
    parts = [
        r
        for r in white_regions(area, max(70, h * w * 0.04))
        if r[2] > 0.12 * w and r[3] > 0.18 * h
    ]
    if not 1 <= len(parts) <= 2 or sum(r[4] for r in parts) < 0.16 * h * w:
        return None
    left = min(r[0] for r in parts)
    right = max(r[0] + r[2] for r in parts)
    top = min(r[1] for r in parts)
    bottom = max(r[1] + r[3] for r in parts)
    if (
        not 0.41 * w < right - left < 0.87 * w
        or not 1.12 < (right - left) / (bottom - top) < 3.3
    ):
        return None
    return area[max(0, top - 2) : bottom + 2, max(0, left - 2) : right + 2].copy()


class RevealSample:
    """One explicit local calibration request. No default image persistence."""

    def __init__(self, folder, start):
        self.folder = folder
        self.start = start
        self.previous = {}
        self.seen = {}
        self.first = None

    def observe(self, views, captured):
        if captured < self.start:
            return False
        previous, self.previous = self.previous, {}
        for patch in views:
            part = card_strip(patch)
            if part is None:
                continue
            mask = text_mask(cv2.cvtColor(part, cv2.COLOR_RGB2GRAY))
            self.previous[patch.index] = mask
            if similar(previous.get(patch.index), mask):
                self.seen[patch.index] = part
                if self.first is None:
                    self.first = captured
        # Give the second hand a moment to flip. Keep a single confirmed
        # pair if the other player mucks.
        return len(self.seen) >= 2 or (
            self.first is not None and captured - self.first >= 1.0
        )

    def save(self):
        if not self.seen:
            return None
        parts = list(self.seen.values())
        sheet = Image.new(
            "RGB",
            (sum(p.shape[1] + 8 for p in parts), max(p.shape[0] for p in parts) + 8),
        )
        x = 4
        for part in parts:
            sheet.paste(Image.fromarray(part), (x, 4))
            x += part.shape[1] + 8
        self.folder.mkdir(parents=True, exist_ok=True)
        from uuid import uuid4

        path = self.folder / ("reveal-" + uuid4().hex[:12] + ".png")
        with path.open("xb") as f:
            sheet.save(f, "PNG")
        return path
