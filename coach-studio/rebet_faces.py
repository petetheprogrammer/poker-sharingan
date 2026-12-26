"""Read the visible corner glyphs on the Rebet portrait layout.

Only median rank and suit masks from local board thumbnails are retained.
A low score, occlusion, or ambiguous result is an unknown card.
"""
import base64
import io
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import cv2
import numpy as np
from activity_archive import ARCHIVE_PATH
from PIL import Image
from rebet import community_bounds, screen_region

RANKS = "23456789TJQKA"
SUITS = "cdhs"
MASKS = Path(__file__).with_name("rebet-glyphs.npz")
# Nominal rank centres, with room for movement when the seat is highlighted.
CORNERS = ((210, 1524, 19), (260, 1578, 50))


def build_masks(archive=ARCHIVE_PATH):
    groups = defaultdict(list)
    with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as db:
        for (blob,) in db.execute("SELECT activity FROM hands WHERE table_name='Rebet' ORDER BY id"):
            hand = json.loads(blob)
            view = hand.get("board_view")
            if not view or view.get("count") not in (3, 4, 5):
                continue
            boards = [d["result"]["screen_cards"][1] for d in hand["decisions"]
                      if d["result"].get("screen_cards")]
            board = max(boards, key=len, default=[])
            if not board:
                continue
            count = view["count"]
            with Image.open(io.BytesIO(base64.b64decode(view["jpeg"]))) as img:
                green = np.asarray(img.convert("RGB").resize((110 * count, 161)))[:, :, 1]
            for i, code in enumerate(board[:count]):
                x = i * 110 + 28
                ink = 255 - green[18:73, x-16:x+16]
                if np.median(ink) > 45 or len(code) != 2:
                    continue
                groups[code[0]].append(ink[:27])
                groups[code[1]].append(ink[28:53, 3:-3])
    if any(len(groups[key]) < 3 for key in RANKS + SUITS):
        raise ValueError("Insufficient examples to recognize the full deck.")
    return {k: np.median(groups[k], axis=0).astype(np.uint8) for k in RANKS + SUITS}


class FaceReader:
    def __init__(self, masks=None):
        if masks is None:
            with np.load(MASKS, allow_pickle=False) as data:
                masks = {k: data[k] for k in RANKS + SUITS}
        self.masks = masks
        self.fine_suits = {s: cv2.resize(masks[s], None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                           for s in SUITS}

    def best(self, patch, keys, threshold, separation, masks=None):
        candidates = []
        for code in keys:
            mask = (self.masks if masks is None else masks)[code]
            if patch.shape[0] < mask.shape[0] or patch.shape[1] < mask.shape[1]:
                return None
            match = cv2.matchTemplate(patch, mask, cv2.TM_CCOEFF_NORMED)
            _, score, _, pos = cv2.minMaxLoc(match)
            candidates.append((score, code, pos))
        candidates.sort(reverse=True)
        score, code, pos = candidates[0]
        if score < threshold or score - candidates[1][0] < separation:
            return None
        return code, pos

    def fine_suit(self, area, separation=.012):
        fine = cv2.resize(area, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        match = self.best(fine, SUITS, .95, separation, self.fine_suits)
        if match:
            name, (fx, fy) = match
            return name, (fx // 2, fy // 2)
        return None

    @staticmethod
    def ink_color(pixels):
        red, green, blue = np.median(pixels, axis=0)
        if green <= 130 and red >= max(green, blue) + 70:
            return "red"
        if max(red, green, blue) <= 110:
            return "black"
        return None

    def isolated_suit(self, region, center_x, rank_color):
        """Retry only when the symbol is distinct from ink entering at an edge.

        The Rebet seat graphic can reach inside the lower left of the match
        window even when the whole suit is visible. Locate the ink directly
        below the rank, without using a candidate suit to decide what to keep.
        """
        if not rank_color or region.shape[0] < 29 or region.shape[1] < 30:
            return None
        area = 255 - region[:, :, 1]
        _, labels, stats, _ = cv2.connectedComponentsWithStats((area >= 118).astype(np.uint8))
        # The disconnected border must actually be present. Never erase
        # internal marks to break a tie between two otherwise similar suits.
        edge = np.unique(np.concatenate((labels[0], labels[-1], labels[:, 0], labels[:, -1])))
        border = np.isin(labels, edge[edge != 0])
        if np.count_nonzero(border) < 8:
            return None
        if border[16, center_x]:
            # Anti-aliased pixels can bridge the two shapes. In that case the
            # ink matching the rank must still form its own complete symbol.
            if rank_color == "black":
                core = np.max(region, axis=2) <= 60
            else:
                red = region[:, :, 0].astype(np.int16)
                core = (area >= 118) & (red - np.max(region[:, :, 1:], axis=2) >= 70)
            _, labels, stats, _ = cv2.connectedComponentsWithStats(core.astype(np.uint8))
        center = labels[16, center_x]
        if not center:
            return None
        x, y, w, h, size = stats[center]
        if (x <= 0 or y <= 0 or x+w >= area.shape[1] or y+h >= area.shape[0]
                or not 13 <= w <= 24 or not 15 <= h <= 24 or not 125 <= size <= 335):
            return None
        # Retain the anti-aliased perimeter of the symbol, including its stem.
        kernel = np.ones((3, 3), np.uint8)
        nearby = cv2.dilate((labels == center).astype(np.uint8), kernel)
        clutter = cv2.dilate(border.astype(np.uint8), kernel)
        clean = area.copy()
        clean[(clutter != 0) & (nearby == 0)] = 0
        result = self.fine_suit(clean, separation=.018)
        if not result:
            return None
        code, (sx, sy) = result
        if abs(sx + 13 - center_x) > 2 or abs(sy - 4) > 2:
            return None
        if (code in "dh") != (rank_color == "red"):
            return None
        return result

    def corner(self, tile, *, seat=False):
        ink = 255 - tile[:, :, 1]
        # Leave room for the suit beneath the rank on both board and seat tiles.
        result = self.best(ink[:-28], RANKS, .89, .022)
        if not result:
            return None
        rank, (x, y) = result
        face = tile[y:y+27, x:x+32]
        # Folded cards are dimmed. Never auto-brighten them into active cards.
        if np.median(face[:, :, 1]) < 190:
            return None
        left, top = max(x-2, 0), y+24
        area = ink[top:y+58, left:x+34]
        suit = self.best(area, SUITS, .88, .012)
        if not suit:
            # A half-pixel shift can make clubs and spades almost tie. Match
            # on a finer grid, with a stricter score and the same margin.
            suit = self.fine_suit(area)
        if not suit and seat:
            rank_color = self.ink_color(face[self.masks[rank] > 160])
            suit = self.isolated_suit(tile[top:y+58, left:x+34], x + 16 - left, rank_color)
        if not suit:
            return None
        code, (sx, sy) = suit
        mark = tile[top+sy:top+sy+25, left+sx:left+sx+26]
        center = mark[self.masks[code] > 160]
        if self.ink_color(center) != ("red" if code in "dh" else "black"):
            return None
        return rank + code

    def holes(self, image):
        area = screen_region(image, (140/960, 1430/2080, 384/960, 1730/2080))
        return self.holes_in_crop(area)

    def holes_in_crop(self, area):
        if area.size != (244, 300):
            area = area.resize((244, 300), Image.Resampling.BILINEAR)
        rgb = np.asarray(area.convert("RGB"))
        cards = []
        for cx, cy, angle in CORNERS:
            x, y = cx - 140, cy - 1430
            matrix = cv2.getRotationMatrix2D((x, y), angle, 110/120)
            # The highlight lifts both cards. Rotation also moves the second
            # rank to the left, where the old crop could clip its first stroke.
            matrix[:, 2] += [44-x, 46-y]
            tile = cv2.warpAffine(rgb, matrix, (88, 106))
            key = self.corner(tile, seat=True)
            if key is None or key in cards:
                return ()
            cards.append(key)
        return tuple(cards)

    def board_in_crop(self, area, count):
        if count not in (3, 4, 5):
            return ()
        data = np.asarray(area.convert("RGB").resize((110*count, 161)))
        cards = []
        for i in range(count):
            x = i*110
            key = self.corner(data[:86, x:x+64])
            if key is None or key in cards:
                return ()
            cards.append(key)
        return tuple(cards)

    def board(self, image, count):
        if count not in (3, 4, 5):
            return ()
        return self.board_in_crop(screen_region(image, community_bounds(count)), count)
