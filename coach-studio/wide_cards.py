"""Read Rebet's landscape cards from the visible pixels of a shared tab."""
from dataclasses import dataclass

import cv2
import numpy as np

from rebet_faces import FaceReader, RANKS, SUITS


@dataclass(frozen=True)
class Felt:
    """Positions relative to the green playing surface, independent of browser margins."""
    x: float
    y: float
    scale: float
    width: int
    height: int
    piece: float = 1.0
    hole_padding: float = 0.0

    def box(self, x, y, w, h):
        a, b = (self.x + x*self.scale)/self.width, (self.y + y*self.scale)/self.height
        dx, dy = w*self.scale/self.width, h*self.scale/self.height
        return max(0., a-dx/2), max(0., b-dy/2), min(1., a+dx/2), min(1., b+dy/2)

    @property
    def hole(self):
        # The 93-unit fan sits just to the right of the dealer marker and
        # below the bet. Keep both corners, with room for minor table shifts.
        return self.box(26*self.piece, 177-self.hole_padding/2, 134*self.piece, 66+self.hole_padding)

    @property
    def board(self):
        return self.box(0, -10, 468, 130)


def _has_wordmark(small, top, fw, fh):
    # A browser toolbar moves the entire page down. Anchor the search to
    # the felt and leave a gap for the top row of seats and their badges.
    bottom = top - round(.08*fh)
    if bottom <= 0:
        return False
    logo = small[:bottom, :small.shape[1]//4]
    orange = cv2.inRange(logo, (170, 52, 0), (255, 168, 105))
    minimum = max(10, fw*fh*.0003)
    if cv2.countNonZero(orange) < minimum:
        return False
    # Join nearby letters. A few toolbar icons can pass a raw pixel count
    # before JPEG and disappear afterwards, invalidating the same frame.
    kernel = np.ones((1, max(3, round(fw*.014))), np.uint8)
    joined = cv2.morphologyEx(orange, cv2.MORPH_CLOSE, kernel)
    for x, y, width, height, _ in cv2.connectedComponentsWithStats(joined)[2][1:]:
        if (.055*fw <= width <= .26*fw and 2.4*height <= width <= 10*height
                and cv2.countNonZero(orange[y:y+height, x:x+width]) >= minimum):
            return True
    return False


def find_felt(rgb):
    """The desktop table is a wide green oval below the orange wordmark."""
    h, w = rgb.shape[:2]
    if w < h or w < 640:
        return None
    step = max(1, w // 560)
    small = rgb[::step, ::step]
    r, g, b = cv2.split(small)
    green = cv2.subtract(g, cv2.max(r, b))
    mask = cv2.inRange(green, 23, 255)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    felt = max(contours, key=cv2.contourArea)
    x, y, fw, fh = cv2.boundingRect(felt)
    if (not 2.28 < fw/fh < 2.68 or fw*step < .36*w or fh*step < .28*h
            or cv2.contourArea(felt) < fw*fh*.60):
        return None
    if not _has_wordmark(small, y, fw, fh):
        return None
    scale = (fw*step/1151 + fh*step/466)/2
    # Rebet reduces the avatars, chips and hole cards as a window narrows.
    # The felt and community cards are scaled independently. Check the
    # fan width before applying this correction to another aspect ratio.
    cx, cy = (x+fw/2)*step, (y+fh/2)*step
    felt = Felt(cx, cy, scale, w, h)
    fan = white_regions(crop(rgb, felt.hole), max(75, 300*scale**2))
    ratio = w/(1920*scale)
    if .54 < ratio < .94 and any(1.65 < width/height < 2.55 and abs(width-93*scale*ratio) < 6*scale
                                  for _, _, width, height, _ in fan):
        return Felt(cx, cy, scale, w, h, ratio)
    # Browser zoom can lift the fan independently of the felt. Only extend
    # the top edge for a broad white face touching the crop boundary, so
    # ordinary hands still exclude the wager and dealer marker above them.
    clipped = [width for _, top, width, height, _ in fan
               if top <= 1 and 72*scale <= width <= 123*scale and 1.5 < width/height < 3.4]
    if clipped:
        # A 103-unit fan also identifies the enlarged ReBet seat and chip
        # layout. Keep the ordinary scale for other upward shifts.
        piece = 103/93 if len(clipped) == 1 and 100*scale <= clipped[0] <= 107*scale else 1.
        return Felt(cx, cy, scale, w, h, piece, hole_padding=18)
    return felt


def crop(rgb, box):
    h, w = rgb.shape[:2]
    x, y, r, b = (round(n*s) for n, s in zip(box, (w, h, w, h)))
    return rgb[y:b, x:r]


@dataclass(frozen=True)
class Reading:
    hole: tuple = ()
    board: tuple = ()
    count: int | None = None
    note: str = ""


def white_regions(area, minimum):
    if not area.size:
        return []
    mask = cv2.inRange(area, (181, 181, 181), (255, 255, 255))
    stats = cv2.connectedComponentsWithStats(mask)[2]
    return sorted(tuple(map(int, row)) for row in stats[1:] if row[4] >= minimum)


class WideCards:
    def __init__(self, faces=None):
        self.faces = faces or FaceReader()
        # Optical blur matters on the small tilted corner glyphs. Compare both
        # black suits on a half-pixel grid, since their stems differ by very little.
        self.soft = {key: cv2.GaussianBlur(mask, (7, 7), 1.0)
                     for key, mask in self.faces.masks.items()}
        self.fine = {k: cv2.resize(self.soft[k], None, fx=2, fy=2,
                                   interpolation=cv2.INTER_CUBIC) for k in RANKS + SUITS}
        self.last_hole = self.last_board = None

    def corner(self, rgb, x, y, angle, scale):
        if scale < .285:
            return None
        mat = cv2.getRotationMatrix2D((x, y), angle, 1/scale)
        mat[:, 2] += (32-x, 22-y)
        tile = cv2.warpAffine(rgb, mat, (64, 78), flags=cv2.INTER_CUBIC)
        ink = 255 - tile[:, :, 1]
        rank = self.faces.best(ink[2:42, 5:59], RANKS, .835, .053, self.soft)
        if not rank:
            # On a sharp tile the 5, 6 and 8 have very similar outlines.
            # Re-evaluate these on a finer grid with a higher absolute score.
            fine_rank = cv2.resize(ink[2:42, 5:59], None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            result = self.faces.best(fine_rank, RANKS, .926, .019, self.fine)
            if result:
                name, (fx, fy) = result
                rank = name, (round(fx/2), round(fy/2))
        if not rank:
            return None
        name, (rx, ry) = rank
        rx, ry = rx+5, ry+2
        if abs(rx-16) > 6 or abs(ry-8) > 6:
            return None
        patch = tile[ry:ry+27, rx:rx+32, 1]
        if np.median(patch[self.soft[name] < 32]) < 207:
            return None
        area = ink[ry+23:ry+58, rx-1:rx+33]
        fine = cv2.resize(area, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        result = self.faces.best(fine, SUITS, .89, .007, self.fine)
        if not result:
            return None
        suit, (sx, sy) = result
        if abs(sx-8) > 6 or abs(sy-8) > 7:
            return None
        x0, y0 = rx-1+round(sx/2), ry+23+round(sy/2)
        glyph = tile[y0:y0+25, x0:x0+26]
        center = glyph[self.soft[suit] > 148]
        red, green, blue = np.median(center, axis=0)
        if suit in "dh":
            if red < max(green, blue) + 45 or green > 145:
                return None
        elif max(red, green, blue) > 128:
            return None
        return name + suit

    def upright(self, area, row):
        x, y, w, h, _ = row
        return self.corner(area, x+w*.23, y+h*.155, 0, w/101)

    def tilted(self, area, x, y, angle, scale):
        face = self.corner(area, x, y, angle, scale)
        if face or not .28 <= scale < .49:
            return face
        # The suit can span just a handful of pixels on a compact table.
        # Retry subpixel alignment, requiring three agreeing reads and no
        # conflicting face rather than relaxing the glyph thresholds.
        nearby = [self.corner(area, x+dx, y+dy, angle, scale)
                  for dx, dy in ((0, -.7), (0, .7), (.7, 0), (-.7, 0))]
        names = set(nearby) - {None}
        if len(names) > 1:
            return None
        if nearby.count(None) <= 1:
            return next(iter(names))
        # Rounding the white edge to a whole pixel changes the inferred
        # scale and angle of a small fan. Sample nearby poses while keeping
        # the rank, suit and color thresholds the same.
        shifts = ((0, 0), (0, -.7), (0, .7), (.7, 0), (-.7, 0))
        poses = ((1.03, 0), (.97, 0), (1.04, 2), (1.04, -2))
        if scale < .33:
            poses += ((1.06, 2), (1.06, -2))
        agree = False
        for factor, delta in poses:
            readings = [self.corner(area, x+dx, y+dy, angle+delta, scale*factor)
                        for dx, dy in shifts]
            names.update(card for card in readings if card)
            if len(names) > 1:
                return None
            agree |= readings.count(None) <= 2
        return next(iter(names)) if agree else None

    def holes(self, area):
        regions = white_regions(area, max(75, area.shape[0]*area.shape[1]*.012))
        # A fan can be one connected region or two separated by a narrow seam.
        regions = [r for r in regions if r[2] >= 14 and r[3] >= 15]
        # A chip beside or above the fan can be cut by the crop boundary.
        # Only discard a small, separate marker outside one complete fan.
        fans = [r for r in regions if r[2] >= 54 and 1.20 < r[2]/r[3] < 2.75]
        if len(fans) == 1:
            left, top, width, _, _ = fans[0]

            def marker(row):
                x, y, w, h, _ = row
                if max(w, h) >= .39*width:
                    return False
                beside, above = x+w <= left, y+h <= top
                if (beside and x <= 1 and w <= h) or (above and y <= 1 and h <= w):
                    return True
                return (beside or above) and .85 < w/h < 1.25

            if all(r == fans[0] or marker(r) for r in regions):
                regions = fans
        if len(regions) == 2 and all(.63 < w/h < .81 for _, _, w, h, _ in regions):
            pair = tuple(self.upright(area, r) for r in regions)
        elif 1 <= len(regions) <= 2:
            left = min(x for x, *_ in regions)
            top = min(y for _, y, *_ in regions)
            width = max(x+w for x, _, w, _, _ in regions)-left
            height = max(y+h for _, y, _, h, _ in regions)-top
            if not 1.20 < width/height < 2.75 or width < 54:
                return ()
            pair = tuple(self.tilted(area, left+dx*width, top+dy*width, tilt, width/198)
                         for dx, dy, tilt in ((.116, .176, -13), (.605, .121, 13)))
        else:
            return ()
        return pair if all(pair) and pair[0] != pair[1] else ()

    def community(self, area):
        # Reject half-dealt streets, blank/covered faces and broken rows. A
        # failed read of a visible board must never be treated as preflop.
        regions = white_regions(area, max(38, area.shape[0]*area.shape[1]*.003))
        if not regions:
            return (), 0
        if len(regions) not in (3, 4, 5):
            return (), None
        x, y, w, h, _ = regions[0]
        if any(not .64 < width/height < .83 or abs(width-w) > .12*w
               or abs(top-y) > .1*h or size < width*height*.44
               for _, top, width, height, size in regions):
            return (), None
        gaps = [b[0]-a[0] for a, b in zip(regions, regions[1:])]
        if min(gaps) < .95*w or max(gaps)-min(gaps) > .14*w:
            return (), None
        board = tuple(self.upright(area, row) for row in regions)
        return (board if all(board) else ()), len(regions)

    def read(self, rgb, layout):
        area = crop(rgb, layout.hole)
        community = crop(rgb, layout.board)
        # The card crops often stay identical while clocks and stacks move.
        # Exact pixel equality can reuse a read without borrowing a card
        # across changes, occlusions or a new layout.
        if self.last_hole is None or not np.array_equal(self.last_hole[0], area):
            self.last_hole = area.copy(), self.holes(area)
        if self.last_board is None or not np.array_equal(self.last_board[0], community):
            self.last_board = community.copy(), self.community(community)
        hole = self.last_hole[1]
        board, count = self.last_board[1]
        if not hole:
            # Seeing a pair of white faces does not verify their symbols.
            if any(w >= 42 and 1.2 < w/h < 2.75 and size > .40*w*h
                   for _, _, w, h, size in white_regions(area, 150)):
                return Reading((), board, count, "Checking card corners · Enlarge the table so both ranks and suits are clear.")
            return Reading((), board, count, "Waiting for both cards")
        if count is None or count != len(board):
            return Reading(hole, (), count, "Checking the board")
        if len(set(hole+board)) != 2+count:
            return Reading(hole, (), None, "Duplicate card detected")
        return Reading(hole, board, count)

