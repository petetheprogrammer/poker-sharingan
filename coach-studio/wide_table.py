"""Read visible desktop Rebet seats, stacks and action controls with local Windows OCR."""
import asyncio
from dataclasses import dataclass, replace
from decimal import Decimal
from io import BytesIO
import re

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from poker_now import load_phone_ocr
from rebet import Seat, Table
from wide_cards import crop


# Clockwise from the bottom center. Coordinates are in units of the felt,
# so moving the browser or adding a banner above the game doesn't move a seat.
# Each pair gives the center of the nameplate and the betting area inside it.
PLACES = (
    ((-9, 230), (0, 130)), ((-417, 177), (-270, 149)),
    ((-550, -10), (-392, 12)), ((-417, -222), (-297, -155)),
    ((-9, -252), (0, -156)), ((418, -222), (297, -155)),
    ((551, -10), (392, 12)), ((418, 177), (280, 149)),
)
# Centers at the compact desktop layout, where each seat is 66% of its
# full width. Positions between these anchors follow the measured fan.
COMPACT = (
    ((-6, 214), (0, 136)), ((-410, 162), (-311, 148)),
    ((-541, -10), (-450, 12)), ((-410, -205), (-335, -156)),
    ((-6, -241), (0, -158)), ((410, -205), (335, -156)),
    ((541, -10), (450, 12)), ((410, 162), (311, 148)),
)
# With the enlarged fan, the chips sit further inside the oval. These
# rectangles include the adjacent button but exclude the printed cards,
# pot and other seats. Dimensions are relative to the felt, not the screen.
ENLARGED = (
    ((-11, 224), (0, 114, 132, 34)), ((-408, 171), (-250, 140, 110, 102)),
    ((-539, -13), (-352, -6, 144, 108)), ((-408, -219), (-305, -145, 142, 110)),
    ((-11, -249), (0, -143, 146, 75)), ((408, -219), (305, -145, 142, 110)),
    ((539, -13), (339, -6, 144, 108)), ((408, 171), (250, 140, 110, 102)),
)
NUMBER = r"(?<![\w.,])\$?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(?![\w.,])"


def money(text):
    amounts = re.findall(NUMBER, text)
    if len(amounts) != 1 or len(amounts[0]) > 12 or re.match(r"0\d", amounts[0]):
        return None
    return int(Decimal(amounts[0].replace(",", ""))*100)


def controls(text):
    # A pre-action checkbox is visible even while an opponent is acting.
    text = " ".join(text.upper().split())
    if (not re.search(r"\bFOLD\b", text)
            or re.search(r"\b(OR|AUTO|SHOW|WAIT|ANY|MUCK)\b", text)
            or "CHECKORFOLD" in re.sub("[^A-Z]", "", text)):
        return None, None
    can_raise = bool(re.search(r"\b(RAISE|BET|ALL[ -]?IN)\b", text))
    if "CHECK" in text and "CALL" not in text:
        return 0, can_raise
    match = re.search(r"\bCALL\s*" + NUMBER, text)
    if match and "CHECK" not in text and text.count("CALL") == 1:
        value = money(match[1])
        if value:
            return value, can_raise
    return None, None


@dataclass(frozen=True)
class SeatView:
    index: int
    visible: bool
    dim: bool
    lit: bool
    plate: tuple
    wager: tuple
    badge: tuple
    name_box: tuple = ()
    face_box: tuple = ()


def card_backs(area):
    if not area.size:
        return False, False
    r, g, b = cv2.split(area)
    red = cv2.subtract(r, cv2.max(g, b)) > 36
    return bool(np.mean(red & (r >= 170)) > .215), bool(np.mean(red & (r < 157) & (r >= 69)) > .19)


def clock_lit(area):
    """Look for the orange countdown outside the permanent inner avatar ring."""
    if not area.size:
        return False
    avatar = cv2.resize(area, (82, 82))
    r, g, b = cv2.split(avatar)
    warm = (r >= 147) & (cv2.subtract(r, g) > 24) & (cv2.subtract(r, b) > 56)
    y, x = np.ogrid[:82, :82]
    # An avatar photo may have orange pixels within the circle. A live turn
    # must light the outer arc in multiple directions.
    arc = warm & (np.abs(np.hypot(y-40.5, x-40.5)-34) < 3.5)
    # JPEG subsampling thins the two-pixel arc, especially near timeout.
    # Require a wide span so a small orange icon can't qualify as a turn.
    _, _, w, h = cv2.boundingRect(arc.astype(np.uint8))
    return bool(np.count_nonzero(arc) > 46 and max(w, h) > 32 and min(w, h) > 12)


def seat_views(rgb, layout, hero):
    for i, (position, bet) in enumerate(PLACES):
        if hasattr(layout, "box"):
            p = layout.piece
            t = max(0., min(1., (1.-p)/.34))
            if t:
                position = tuple(a+(b-a)*t for a, b in zip(position, COMPACT[i][0]))
                bet = tuple(a+(b-a)*t for a, b in zip(bet, COMPACT[i][1]))
            if p > 1:
                position, wager_box = ENLARGED[i]
                wager = layout.box(*wager_box)
            else:
                # The two lower avatars intrude on the outer edge of the felt.
                wager = layout.box(*bet, (90 if i in (1, 7) else 132)*p, (38 if i == 0 else 82)*p)
            x, y = position
            sign = 1 if i < 5 else -1
            plate = layout.box(x+sign*35*p, y+10*p, 116*p, 25*p)
            badge = layout.box(x-sign*69*p, y, 82*p, 82*p)
            backs = layout.box(x+sign*35*p, y-60*p, 104*p, 56*p)
            # Standalone name line, separated from both the balance and the
            # avatar. The visible fan sits behind the top edge of the plate.
            name_box = layout.box(x+sign*35*p, y-16*p, 137*p, 28*p)
            face_box = layout.box(x+sign*35*p, y-63*p, 132*p, 74*p)
        else:
            if i >= len(layout.seats):
                break
            plate, wager = layout.seats[i]
            backs = badge = plate
            name_box = face_box = ()
        visible, dim = (bool(hero), False) if not i else card_backs(crop(rgb, backs))
        lit = clock_lit(crop(rgb, badge)) if hasattr(layout, "box") else False
        yield SeatView(i, visible, dim, lit, plate, wager, badge, name_box, face_box)


def _white_text(area):
    # White text on the felt is distinct from the colored chip artwork.
    if not area.size:
        return None
    gray = np.min(area, axis=2)
    return np.where(gray >= 128, 255, 0).astype(np.uint8)


def _hero_wager(rgb, layout, box):
    """Exclude only card edges that extend into the bottom seat's bet."""
    area = crop(rgb, box)
    if not area.size or not np.any(np.min(area[-1], axis=1) >= 128):
        return area
    # A lifted fan can put two small white tips in an otherwise empty
    # wager box. Follow them below the box to verify the full card face.
    # A separate chip, printed bet or unidentified mark must survive.
    left, top, right, _ = box
    extended = crop(rgb, (left, top, right, layout.hole[3]))
    _, labels, stats, _ = cv2.connectedComponentsWithStats(_white_text(extended))
    scale = layout.scale * layout.piece
    rows = area.shape[0]
    for i, (_, y, w, h, size) in enumerate(stats[1:], 1):
        if (0 < rows - y <= 10 * scale and 65 * scale <= w <= 125 * scale
                and y + h >= rows + 25 * scale and size > w * h * .4):
            clean = area.copy()
            clean[labels[:rows] == i] = 0
            return clean
    return area


def _numbers(area, floor=50):
    """Keep the gray edges of tiny digits, especially the decimal point."""
    if not area.size:
        return None
    gray = np.min(area, axis=2)
    return cv2.convertScaleAbs(cv2.subtract(gray, floor), alpha=1.33 if floor == 50 else 1.6)


def action_regions(rgb, *, wager_buttons=False):
    """Locate the Fold/Check/Call pair and nearby direct wager buttons."""
    h, w = rgb.shape[:2]
    offset = round(h * .81)
    r, g, b = cv2.split(rgb[offset:])

    def panels(mask):
        stats = cv2.connectedComponentsWithStats(mask.astype(np.uint8))[2]
        return [(x, y + offset, bw, bh) for x, y, bw, bh, size in stats[1:]
                if bw > .055*w and bh > .028*h and size > .52*bw*bh]

    reds = panels((r > 146) & (cv2.subtract(r, g) > 67) & (cv2.subtract(r, b) > 67))
    blues = panels((b > 132) & (cv2.subtract(b, r) > 70) & (cv2.subtract(b, g) > 41))
    for x, y, bw, bh in reds:
        for a, top, width, height in blues:
            if (abs(y-top) > bh*.1 or abs(bh-height) > bh*.12 or abs(bw-width) > bw*.16
                    or not .94*bw < a-x < 1.25*bw):
                continue
            greens = panels((g > 94) & (cv2.subtract(g, r) > 46) & (cv2.subtract(g, b) > 26))
            raise_visible = any(abs(gy-y) < bh*.12 and abs(gh-bh) < bh*.18
                                and .94*width < gx-a < 1.30*width for gx, gy, _, gh in greens)
            # Dark green interiors distinguish individual presets from the
            # bright frame around the entire group.
            presets = panels((g >= 65) & (g <= 152) & (cv2.subtract(g, r) > 46)
                             & (cv2.subtract(g, b) > 24)) if wager_buttons and raise_visible else []
            presets = tuple((gx, gy, gw, gh) for gx, gy, gw, gh in presets if (
                gx >= a + .92*width and abs(gy-y) < bh*.23
                and .48*bh < gh < 1.25*bh and gw < 1.3*width))
            return (x, y, bw, bh), (a, top, width, height), raise_visible, presets
    return None


def _action_bar(rgb):
    """Read the adjacent Fold and Check/Call buttons without the bet presets."""
    regions = action_regions(rgb)
    if regions is None:
        return None
    fold, price, can_raise, _ = regions
    fields = {}
    for label, (x, y, w, h) in (("fold", fold), ("price", price)):
        # Preserve the digit's gray edges after suppressing the colored fill.
        fields[label] = _numbers(rgb[y:y+h, x:x+w], floor=90)
    return fields, can_raise


# Tiny grayscale masks of the numerals in a single desktop chip, sampled
# at 18 x 11. Larger or unfamiliar amounts still go through the ordinary
# amount OCR and the per-seat stack-delta check.
_MARKS = {
    25: ("000000000000000001", "122100001222012222", "444310013443113432",
         "322420012334224332", "201420001233223333", "301420002332113224",
         "423421124432123234", "444312223444223443", "122101111222101221",
         "000000000000000001", "000000000000000012"),
    50: ("100000000000000000", "000000000000011000", "001333210000233321",
         "013433420001343321", "024311441001352210", "034200342001353331",
         "034200342001233343", "025311442111231244", "014433432332443343",
         "002444321332244431", "100111100111012111"),
    100: ("000000000000000000", "000000000000000000", "000000035420000000",
          "000000024430000000", "000000001330000000", "000000001331000000",
          "000000001331000000", "000000001331000000", "000000001331000000",
          "000000000110000000", "100000000000000001"),
    150: ("100000000000000000", "000000000001110000", "001342000024443100",
          "002453100035554200", "000143100034321000", "000133100135443200",
          "000143100022224310", "000133100122114410", "000133123223334310",
          "000022123223443200", "100011011011221001"),
    300: ("100000000000000001", "000000001110000000", "000000133331000000",
          "000000123452000000", "000000013531000000", "000000024531000000",
          "000000013342000000", "000000121153000000", "000000242353100000",
          "000000144441000001", "100000011210000001"),
}
_MARKS = {k: np.array([list(row) for row in rows], np.uint8) for k, rows in _MARKS.items()}


def _mark(chip, diameter):
    # The dealer's wordmark is a shallow horizontal stroke. Fractional
    # amounts are almost as wide, but span several more rows.
    core = chip[6:22, 6:24]
    _, py, pw, ph = cv2.boundingRect((core[3:13] < 130).astype(np.uint8))
    if diameter < 27.6 and core.mean() > 166:
        if pw >= 10 and 1 <= ph <= 5 and 2 <= py <= 6:
            return "dealer"
        # At a different scale the lettering can be gray enough to miss
        # that threshold. Check for a shallow band across the chip, with
        # the bright surface of the same column as its reference.
        label = chip[8:20, 6:24]
        dark = np.count_nonzero(label.max(axis=0) - label >= 52, axis=1)
        band = int(dark[3:10].max())
        if band >= 15 and np.count_nonzero(dark >= .7*band) <= 5 and dark[:3].max() <= 3:
            return "dealer"
    ink = cv2.subtract(211, chip[7:22, 5:25])
    matches = sorted((cv2.matchTemplate(ink, mark, cv2.TM_CCOEFF_NORMED).max(), amount)
                     for amount, mark in _MARKS.items())
    score, amount = matches[-1]
    lead = score - matches[-2][0]
    if amount in (25, 50):
        # Faint, longer prices can resemble the two fractional templates.
        # Require the filled strokes visible on the original chip artwork.
        if np.count_nonzero(ink > 80) < 30:
            return "unknown"
        if (score > .79 and lead > .12) or (diameter >= 27.6 and score > .75 and lead > .16):
            return amount
        return "unknown"
    if amount == 100:
        # Require the narrow stem of a 1 to span the center of the chip.
        _, y, w, h = cv2.boundingRect((chip[8:20, 8:22] < 145).astype(np.uint8))
        if (2 <= w <= 4 and 5 <= h <= 9 and 1 <= y <= 4 and score > .81
                and (lead > .12 or (diameter >= 27.6 and lead > .04))):
            return 100
        return "unknown"
    if amount == 300:
        # Faint numerals, especially 8, can correlate with the 3 template.
        if score > .88 and lead > .12 and np.count_nonzero(ink > 80) >= 12:
            return 300
        return "unknown"
    if score > .82 and lead > .12:
        return amount
    return "unknown"


def _chips(area, scale):
    gray = np.min(area, axis=2)
    shapes = cv2.connectedComponentsWithStats((gray > 134).astype(np.uint8))[2][1:]
    for x, y, w, h, size in shapes:
        if (19*scale <= w <= 34*scale and 17*scale <= h <= 33*scale
                and .76 < w/h < 1.36 and size > w*h*.38):
            chip = cv2.resize(gray[y:y+h, x:x+w], (30, 28))
            yield _mark(chip, w/scale), (x, y, w, h)


def chip_label(area, scale, *, pot=False):
    """Read a button and a wager independently, even at the same seat."""
    if not area.size:
        return False, None, None
    text = _white_text(area)
    r, g, b = cv2.split(area)
    clutter = (cv2.subtract(r, g) > 40) | (cv2.subtract(b, g) > 40)
    dealer, amounts = False, []
    for kind, (x, y, w, h) in _chips(area, scale):
        if kind == "dealer":
            dealer = True
        else:
            amounts.append(kind)
        margin = max(1, round(3*scale))
        region = np.s_[max(0,y-margin):y+h+margin, max(0,x-margin):x+w+margin]
        text[region] = 0
        clutter[region] = False
    _, labels, stats, _ = cv2.connectedComponentsWithStats(text)
    candidates = [i for i, (x, y, w, h, a) in enumerate(stats[1:], 1)
                  if 7*scale <= h <= 21*scale and 2*scale <= w <= 20*scale and a >= 12*scale**2]
    if candidates:
        x, y, w, h = cv2.boundingRect(np.isin(labels, candidates).astype(np.uint8))
        pad = max(2, round(5*scale))
        cut = np.s_[max(0,y-pad):y+h+pad, max(0,x-pad):x+w+pad]
        return dealer, None, _numbers(area[cut], 75) if pot else text[cut]
    if (pot or len(amounts) > 1 or "unknown" in amounts
            or np.count_nonzero(clutter | (text != 0)) > 55*scale**2):
        return dealer, None, None
    return dealer, amounts[0] if amounts else 0, None


class TextReader:
    """Batch only relevant crops for local OCR. Full tab images never enter the OCR sheet."""
    def __init__(self):
        self.ocr = load_phone_ocr()
        self.font = ImageFont.truetype("arialbd.ttf", 32)
        self.previous = None
        self.result = {}

    def read(self, regions):
        tiles = []
        for key, patch in regions.items():
            if patch is None or not patch.size:
                continue
            if key in ("buttons", "fold", "price"):
                # Keep the full label (including "OR FOLD") at a steady
                # OCR scale independent of the button's empty margins.
                x, y, width, height = cv2.boundingRect(patch)
                if not width or not height:
                    continue
                patch = cv2.copyMakeBorder(patch[y:y+height, x:x+width], 10, 10, 10, 10,
                                           cv2.BORDER_CONSTANT, value=0)
            h, w = patch.shape[:2]
            scale = min(2.8, 1100/w, 146/h)
            tile = cv2.resize(patch, (max(1, round(w*scale)), max(1, round(h*scale))), interpolation=cv2.INTER_CUBIC)
            tiles.append((key, tile))
        if not tiles:
            return {}
        image = Image.new("L", (max(t.shape[1] for _, t in tiles)+144,
                                sum(t.shape[0]+32 for _, t in tiles)+16), 0)
        pen = ImageDraw.Draw(image)
        start = 16
        blocks = []
        for key, tile in tiles:
            h, w = tile.shape[:2]
            # The Windows recognizer otherwise drops isolated one-digit amounts.
            pen.text((10, start+h/2), "Val", fill=255, font=self.font, anchor="lm")
            image.paste(Image.fromarray(tile), (100, start))
            blocks.append((key, start, start+h))
            start += h+32
        if self.previous and self.previous[0] == blocks and self.previous[1] == image:
            return self.result
        stream = BytesIO()
        image.save(stream, "PNG", compress_level=1)
        rows = asyncio.run(self.ocr(stream.getvalue()))
        parts = {}
        for item in rows:
            x0, y0, x1, y1 = item["bounds"]
            if x1*image.width < 95:
                continue
            y = (y0+y1)*image.height/2
            for key, a, b in blocks:
                if a <= y <= b:
                    value = re.sub(r"^val\s*", "", item["text"].strip(), flags=re.I)
                    if value:
                        parts.setdefault(key, []).append((x0, y0, value))
                    break
        self.previous = blocks, image
        self.result = {k: " ".join(val for _, _, val in sorted(v)) for k, v in parts.items()}
        return self.result


def _amount(value):
    """Stacks have a decimal point. A player name or seat index is never a stack."""
    value = re.sub(r"(?<=\d),(?=\d{2}\b)", ".", value)
    amounts = re.findall(r"(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}(?!\d)", value)
    return money(amounts[0]) if len(amounts) == 1 else None


def _amount_token(text):
    return money(text) if re.fullmatch(NUMBER, text.strip()) else None


class TableReader:
    def __init__(self):
        self.views = ()
        self.text = None
        self.retry = None
        self.price_retry = None
        self.error = ""

    def reread_call(self, area):
        """Recheck a blue CALL label whose trailing amount was dropped."""
        x, y, w, h = cv2.boundingRect(area)
        if not w or not h or not x or not y or x+w >= area.shape[1] or y+h >= area.shape[0]:
            return None
        label = area[y:y+h, x:x+w]
        patches = {}
        for height in (10, 13, 16, 19, 24):
            scale = height / h
            tile = cv2.resize(label, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            patches[height] = cv2.copyMakeBorder(tile, 10, 10, 10, 10, cv2.BORDER_CONSTANT, value=0)
        if self.price_retry is None:
            self.price_retry = TextReader()
        words = self.price_retry.read(patches)
        amounts = [money(value) for value in words.values() if re.fullmatch(r"CALL\s+" + NUMBER, value, re.I)]
        if len(amounts) >= 2 and len(set(amounts)) == 1 and amounts[0]:
            return amounts[0]
        return None

    def reread_amounts(self, fields, seats, words):
        """Recheck incomplete pot and balance reads at multiple scales."""
        retries = {}
        area = fields.get("pot")
        if area is not None and _amount_token(words.get("pot", "")) is None:
            binary = cv2.threshold(area, 110, 255, cv2.THRESH_BINARY)[1]
            retries["pot"] = (_amount_token, ((area, 18), (area, 24), (binary, 18), (binary, 24)))
        for s in seats:
            key = s.index, "stack"
            area = fields[key]
            if (area is not None and (s.visible or s.dim or s.lit)
                    and _amount(words.get(key, "")) is None):
                binary = cv2.threshold(area, 103, 255, cv2.THRESH_BINARY)[1]
                retries[key] = (_amount, ((area, 42), (binary, 32), (area, 28), (area, 22)))
        if not retries:
            return words
        patches = {}
        for key, (_, variants) in retries.items():
            for j, (tile, height) in enumerate(variants):
                factor = height / tile.shape[0]
                patches[key, j] = cv2.resize(tile, None, fx=factor, fy=factor,
                                             interpolation=cv2.INTER_CUBIC)
        if self.retry is None:
            self.retry = TextReader()
        extra = self.retry.read(patches)
        result = words.copy()
        for key, (parse, variants) in retries.items():
            reads = [extra.get((key, j), "") for j in range(len(variants))]
            valid = [(text, parse(text)) for text in reads]
            valid = [(text, value) for text, value in valid if value is not None]
            if len(valid) >= 2 and len({value for _, value in valid}) == 1:
                result[key] = valid[0][0]
        return result

    def read(self, rgb, layout, cards):
        auto = hasattr(layout, "box")
        p = layout.piece if auto else 1.
        scale = layout.scale*p if auto else max(.5, layout.width/1900)
        pot_box = layout.box(0, 36+43*p, 196*p, 42*p) if auto else layout.pot
        buttons = (0.12, .825, .88, 1.) if auto else layout.controls
        bar = _action_bar(rgb) if auto else None
        fields = {"pot": chip_label(crop(rgb, pot_box), scale, pot=True)[2]}
        fields.update(bar[0] if bar else {"buttons": _white_text(crop(rgb, buttons))})
        bets, dealers, seats = {}, [], []
        self.views = tuple(seat_views(rgb, layout, cards.hole))
        for seat in self.views:
            i = seat.index
            plate = crop(rgb, seat.plate)
            if auto and i and not (seat.visible or seat.dim or seat.lit):
                if not plate.size or np.mean(plate[:, :, 1] < 46) < .63:
                    continue
            seats.append(seat)
            bet_area = (_hero_wager(rgb, layout, seat.wager) if auto and i == 0 and cards.hole
                        else crop(rgb, seat.wager))
            dealer, bets[i], bet_text = chip_label(bet_area, scale)
            if auto and i in (0, 4) and not dealer:
                # At the end seats the button is beside the cards, outside
                # the narrow chip area. Avoid mixing it with the corner rank.
                if p > 1:
                    marker = layout.box(-57, 150, 43, 41) if i == 0 else layout.box(0, -184, 162, 68)
                else:
                    marker = layout.box(-53*p, 163+20*(1-p), 43*p, 41*p) if i == 0 else layout.box(0, -177, 162, 62)
                dealer = any(kind == "dealer" for kind, _ in _chips(crop(rgb, marker), scale))
            if dealer:
                dealers.append(i)
            fields[i, "bet"] = bet_text
            if auto and bets[i] is None and bet_text is None and bet_area.size:
                # After a check the chip spot contains a white CHECK badge.
                # Only that explicit word can clear an unknown amount.
                fields[i, "action"] = cv2.cvtColor(bet_area, cv2.COLOR_RGB2GRAY)
            fields[i, "stack"] = _numbers(plate) if auto else _white_text(plate)
            # Rebet keeps our faces up after a fold. The avatar switches to
            # an X and a FOLD label even though both corners are readable.
            if not auto or not seat.visible or seat.dim or (not i and not bar and not seat.lit):
                badge = crop(rgb, seat.badge)
                if auto:
                    h, w = badge.shape[:2]
                    badge = badge[round(.52*h):round(.78*h), round(.18*w):round(.82*w)]
                    if badge.size:
                        fields[i, "badge"] = cv2.resize(cv2.cvtColor(badge, cv2.COLOR_RGB2GRAY), (84, 32))
                else:
                    fields[i, "badge"] = _white_text(badge)
        try:
            if self.text is None:
                self.text = TextReader()
            words = self.text.read(fields)
            if auto:
                words = self.reread_amounts(fields, seats, words)
            self.error = ""
        except (ImportError, OSError, ValueError, RuntimeError, TimeoutError):
            words = {}
            self.error = "Windows text recognition unavailable. Showing card odds only."
        if bar:
            fold, price = words.get("fold", ""), words.get("price", "")
            call, _ = controls(fold + " " + price)
            if fold.strip().upper() == "FOLD" and price.strip().upper() == "CALL":
                try:
                    call = self.reread_call(fields["price"])
                except (ImportError, OSError, ValueError, RuntimeError, TimeoutError, cv2.error):
                    call = None  # Keep the main stack and pot reads.
            raise_visible = bar[1] if call is not None else None
        else:
            call, raise_visible = controls(words.get("buttons", ""))
        players = []
        for seat in seats:
            i = seat.index
            badge = words.get((i, "badge"), "").upper()
            stack = _amount(words.get((i, "stack"), ""))
            wager = bets[i] if bets[i] is not None else money(words.get((i, "bet"), ""))
            checked = wager is None and words.get((i, "action"), "").strip().upper() == "CHECK"
            if checked:
                wager = 0
            folded = seat.dim or bool(re.search(r"\bFOLD(?:ED)?\b", badge))
            away = bool(re.search(r"\b(?:AWAY|SITTING OUT|SIT OUT)\b", badge))
            # The small WAITING label often loses the dots on both I's.
            # Only tolerate those OCR substitutions on an empty card spot.
            waiting = "WAIT" in badge or bool(
                auto and i and not (seat.visible or seat.dim or seat.lit or folded)
                and wager == 0 and re.fullmatch(r"WA.T.N[GO0]", badge.replace(" ", "")))
            if (auto and i and stack is None and not (seat.visible or folded or seat.lit
                    or waiting or away or wager)):
                continue
            if "DEALER" in badge and i not in dealers:
                dealers.append(i)
            turn = seat.lit or (not auto and "YOUR TURN" in badge)
            if not auto and i and "TO ACT" in badge:
                turn = True
            active = not (folded or waiting or away) and (seat.visible or (not auto and i != 0))
            move = "fold" if folded else "check" if checked else ""
            players.append(Seat(i, "", stack, wager, move, None,
                                active or folded or bool(wager), away, turn, waiting,
                                active, folded))
        acting = [s.position for s in players if s.acting]
        # Some themes show the countdown only while other players are acting.
        # A live Fold / Call or Fold / Check set must agree with any highlight.
        if not acting and call is not None and cards.hole:
            acting = [0]
            players[0] = replace(players[0], acting=True)
        actor = acting[0] if len(acting) == 1 else None
        hero_turn = bool(actor == 0 and cards.hole and players[0].cards_visible)
        return Table(tuple(players), dealers[0] if len(dealers) == 1 else None,
                     cards.count, money(words.get("pot", "")), actor, hero_turn,
                     call if hero_turn else None, bool(cards.hole), raise_visible if hero_turn else None)

