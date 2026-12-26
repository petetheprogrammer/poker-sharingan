"""Read confirmed ReBet reveals without copying them into the Coach archive."""

from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from sqlite3 import Error as DatabaseError

import engine as e

# isort: split
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QLineEdit, QPushButton

from panels import Feed
from ui import button, label, layout, row

PAGE = 25
READ_ERRORS = (ImportError, OSError, DatabaseError, ValueError, KeyError, TypeError)


@dataclass(frozen=True)
class Reveals:
    stamp: str
    room: str
    board: tuple
    players: tuple

    def rows(self):
        if self.board:
            yield ("Board", "", False, self.board)
        for name, pair, mark in self.players:
            title = e.best_five(pair, self.board)[0]
            if mark and mark != "Shown":
                title = mark + " · " + title
            yield (name, title, False, pair)

    def keywords(self):
        return " ".join([*self.board, *(name + " " + " ".join(pair) + " " + "".join(pair)
                                     for name, pair, _ in self.players)]).casefold()


def unpack(cards, sizes):
    if not isinstance(cards, str) or len(cards) not in {2 * n for n in sizes}:
        return ()
    return tuple(e.valid([cards[i:i+2] for i in range(0, len(cards), 2)], sizes))


def load_reveals(*, refs=None, player="", page=0):
    """Read one page of whole deals, or just the recent hand references.

    The query is restricted to Coach captures. A player search keeps everyone
    who showed cards in the matching deal together, even across page breaks.
    """
    if refs is not None and not refs:
        return {}
    from observer import backend

    if refs is not None:
        condition = "h.ref IN (" + ",".join("?" for _ in refs) + ")"
        name_filter = ""
        params = tuple(refs)
        limit = ""
    else:
        condition = "1"
        name_filter = "AND instr(lower(p.name),lower(?)) > 0"
        params = (player.strip(), PAGE + 1, page * PAGE)
        limit = "LIMIT ? OFFSET ?"
    with backend().connect().connection() as db:
        if db is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coach_context'"
        ).fetchone():
            return {}
        rows = db.execute(f"""
            WITH chosen AS (
                SELECT h.id,h.ref,h.room,h.at,h.board
                FROM hands h JOIN coach_context c ON c.hand=h.id
                WHERE {condition} AND EXISTS (
                    SELECT 1 FROM seats p WHERE p.hand=h.id AND NOT p.hero
                    AND p.name IS NOT NULL AND length(p.cards)=4 {name_filter}
                )
                ORDER BY h.at DESC,h.id DESC {limit}
            )
            SELECT h.id,h.ref,h.room,h.at,h.board,s.name,s.cards,s.mark
            FROM chosen h JOIN seats s ON s.hand=h.id
            WHERE NOT s.hero AND s.name IS NOT NULL AND length(s.cards)=4
            ORDER BY h.at DESC,h.id DESC,s.seat
        """, params).fetchall()
    deals = {}
    for _, group in groupby(rows, key=lambda r: r["id"]):
        records = list(group)
        first = records[0]
        try:
            stamp = datetime.fromisoformat(first["at"]).astimezone().strftime("%b %d  ·  %I:%M:%S %p")
        except (ValueError, TypeError, OSError, OverflowError):
            continue
        board = unpack(first["board"], (3, 4, 5))
        players = tuple((r["name"], pair, r["mark"]) for r in records
                        if (pair := unpack(r["cards"], (2,))))
        if players:
            deals[first["ref"]] = Reveals(stamp, first["room"], board, players)
    return deals


def promote_reveals(rows, deal):
    """Keep the chronological actions. Replace the legacy text footer only
    while the backend still confirms that the capture exists."""
    if deal:
        for i, item in enumerate(rows):
            if len(item) == 3 and item[0] == "Exposed cards" and item[2]:
                return [("Shown cards", item[1], True), *deal.rows(), *rows[:i]]
    return rows


class ShownCards(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("ReBet shown cards")
        self.resize(710, 650)
        self.setMinimumSize(460, 360)
        box = layout(self, gap=12, inset=18)
        search = row(8)
        self.query = QLineEdit()
        self.query.setPlaceholderText("Find a player across all ReBet tables")
        self.query.setClearButtonEnabled(True)
        self.delay = QTimer(self, singleShot=True, interval=180)
        self.delay.timeout.connect(self.refresh)
        self.query.textChanged.connect(self.search)
        search.addWidget(self.query, 1)
        search.addWidget(button(action=self.refresh, icon="refresh", tip="Refresh shown cards"))
        box.addLayout(search)
        self.feed = Feed("Shown cards")
        box.addWidget(self.feed, 1)
        self.note = label("", "dim", True)
        box.addWidget(self.note)
        controls = row(8)
        self.newer = button("Newer", lambda: self.move_page(-1))
        self.older = button("Older", lambda: self.move_page(1))
        controls.addWidget(self.newer)
        controls.addWidget(self.older)
        controls.addStretch()
        controls.addWidget(button("Close", self.close))
        box.addLayout(controls)
        self.page = 0
        for control in self.findChildren(QPushButton):
            control.setAutoDefault(False)

    def search(self):
        self.page = 0
        self.delay.start()

    def move_page(self, step):
        self.page = max(0, self.page + step)
        self.refresh()

    def refresh(self):
        self.delay.stop()
        try:
            deals = list(load_reveals(player=self.query.text(), page=self.page).values())
        except READ_ERRORS:
            deals = []
            note = "Player history could not be read. Try refreshing."
            empty = "Player history unavailable"
        else:
            empty = "No matching reveals" if self.query.text() or self.page else "No saved reveals yet"
            note = ("Only confirmed pairs are included. A player may show cards without going to showdown. "
                    "A deal saves when the next hand starts or sharing stops.")
        visible = deals[:PAGE]
        self.newer.setEnabled(self.page > 0)
        self.older.setEnabled(len(deals) > PAGE)
        count = sum(len(d.players) for d in visible)
        unit = "deal" if len(visible) == 1 else "deals"
        self.feed.tag.setText(f"{len(visible)} {unit}  ·  {count} shown" if visible else "")
        rows = []
        for deal in visible:
            rows.append((deal.stamp + "    ·    " + deal.room, "", True))
            rows.extend(deal.rows())
        self.feed.populate(rows or [("", empty)])
        self.note.setText(note)
