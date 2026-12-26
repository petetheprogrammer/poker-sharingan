"""Observe public Rebet actions independently of the hero decision lifecycle.

Only small name and card patches cross the queue. The writer stores verified
facts and provenance locally. It never sends a profile back to the live feed.
"""

from __future__ import annotations

import copy
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

import cv2
from seat_read import RevealSample, SeatReader, card_strip, patches, similar, text_mask

STREETS = (0, 3, 4, 5)
READ_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
    ArithmeticError,
    ImportError,
    sqlite3.Error,
    subprocess.SubprocessError,
    cv2.error,
)


@dataclass(frozen=True)
class Frame:
    key: object
    views: tuple
    read: object
    table: object
    history: object
    folded: frozenset
    events: tuple
    conflict: bool = False


@dataclass(frozen=True)
class PlayerRead:
    """One hand's confirmed display labels, published together by the OCR worker."""

    key: object
    ref: str
    generation: int
    captured: float
    labels: tuple[tuple[str, str], ...]


def detached(history):
    if not history or not history.round:
        return None
    # BettingRound is immutable, and each successful observe replaces it.
    result = copy.copy(history)
    result.fold_street = dict(getattr(history, "fold_street", {}))
    return result


def opponent_patches(reader, rgb, view, read, table):
    seats = reader.table_reader.views if table else None
    # The desktop layout estimates its scale from the hero's face-up cards.
    # Preserve the last observed scale for opponent crops only while that
    # fan is hidden and the same felt is still in the same place.
    previous = getattr(reader, "_opponent_view", None)
    if read.hole or view.piece != 1:
        reader._opponent_view = view
    elif previous:
        if ((previous.width, previous.height) == (view.width, view.height)
                and abs(previous.scale - view.scale) < .01
                and max(abs(previous.x - view.x), abs(previous.y - view.y)) <= 4):
            if previous.piece != 1:
                return patches(rgb, replace(view, piece=previous.piece))
        else:
            reader._opponent_view = None
    fields = patches(rgb, view, seats)
    if (not previous and not read.hole and view.piece == 1
            and any(p.fan is not None for p in fields)):
        # Sharing may start at showdown. Require a full enlarged opponent
        # fan before using the enlarged layout without a hero observation.
        enlarged = replace(view, piece=103/93)
        candidate = patches(rgb, enlarged)
        for p in candidate:
            strip = card_strip(p)
            if strip is not None and 100 <= (strip.shape[1] - 4) / view.scale <= 107:
                reader._opponent_view = enlarged
                return candidate
    return fields


def snapshot(reader, rgb, view, read, table):
    if not hasattr(view, "box"):
        return None
    return Frame(
        reader.activity_hand,
        opponent_patches(reader, rgb, view, read, table),
        read,
        table,
        detached(reader.history),
        frozenset(reader.folds),
        tuple(reversed(reader.street_events)),
        bool(
            reader._payment_conflict or reader._blind_conflict or reader._turn_conflict
        ),
    )


def ordered(history, table, folded):
    """Require a balance and consistent wager for every live seat."""
    state = history.round
    if table is None or table.board_count not in STREETS or table.pot is None:
        return None
    if table.dealer not in (None, history.seats[history.dealer]):
        return None
    rows = {s.position: s for s in table.seats}
    remaining, bets = [], []
    for i, pos in enumerate(history.seats):
        row = rows.get(pos)
        if i in state.folded:
            paid = state.before[i] + state.current[i]
            stack = history.starts[i] - paid
            wager = state.current[i] if state.board_count == table.board_count else 0
            if row and row.stack not in (None, stack):
                return None
        elif (
            row and row.stack is not None and row.wager is not None and not row.waiting
        ):
            stack, wager = row.stack, row.wager
        else:
            return None
        if not 0 <= stack <= history.starts[i] or wager < 0:
            return None
        remaining.append(stack)
        bets.append(wager)
    return {
        "positions": history.seats,
        "small": history.blinds[0],
        "big": history.blinds[1],
        "dealer": history.dealer,
        "commitments": tuple(bets),
        "remaining": tuple(remaining),
        "board_count": table.board_count,
        "collected": table.pot if table.board_count else 0,
        "acting": history.seats.index(table.acting)
        if table.acting in history.seats
        else None,
        "folded": state.folded
        | {i for i, p in enumerate(history.seats) if p in folded},
    }


def finish_round(history, table, sample, revealed):
    """An idle timer alone proves nothing. Reconcile the final chips,
    visible folds and remaining action before closing a hand."""
    state = history.round
    if table.acting is not None or table.board_count < state.board_count:
        return None
    totals = tuple(
        start - left for start, left in zip(history.starts, sample["remaining"])
    )
    wanted = tuple(total - paid for total, paid in zip(totals, state.before))
    bets = sample["commitments"]
    if table.board_count == state.board_count:
        if bets != wanted and (any(bets) or sum(totals) != table.pot):
            return None
        allowed_pots = {sum(state.before), sum(totals)}
        if not state.board_count:
            allowed_pots.add(sum(history.blinds))
        if table.pot not in allowed_pots:
            return None
    elif any(bets) or sum(totals) != table.pot:
        return None
    closed = state.match(wanted, None, sample["folded"])
    if closed is None:
        return None
    left = len(history.seats) - len(closed.folded)
    if left > 1 and len(closed.active_seats()) > 1 and state.board_count != 5:
        return None
    # A check changes no chips. Never reconstruct it from a disappearing
    # timer, an old check label or a runout without a witnessed showdown.
    new = closed.actions[len(state.actions) :]
    if any(a["type"] == "check" for a in new) and not revealed:
        return None
    if (
        left > 1
        and bets != wanted
        and not revealed
        and any(a["type"] in ("raise", "bet", "call") for a in new)
    ):
        return None
    return closed


def same_deal(a, b):
    return (a.seats, a.dealer, a.blinds, a.starts) == (
        b.seats,
        b.dealer,
        b.blinds,
        b.starts,
    )


def opening_snapshot(f, history):
    """Only the initial eight-seat turn can establish this public prefix.

    The separate full-hand record still needs its own final chip checks.
    No cards, names or payouts are part of the returned witness.
    """
    table = f.table
    if (not history or not table or f.conflict or not f.history
            or f.read.count or table.board_count != 0 or table.acting != 0
            or not table.hero_turn or not table.hero_verified
            or table.call_amount is None or not same_deal(history, f.history)
            or tuple(history.seats) != tuple(range(8))
            or table.dealer != history.dealer or len(table.seats) != 8):
        return None
    state = history.round
    if (not state or state.board_count or state.actor != 0 or state != f.history.round
            or any(state.before) or state.folded != f.folded
            or history.blinds[0] * 2 != history.blinds[1]
            or min(history.blinds) <= 0 or table.pot not in (0, sum(history.blinds))
            or len(state.actions) > 9 or any(a.get("free") for a in state.actions)
            or any(a["seat"] == 0 for a in state.actions[2:])):
        return None
    rows = {s.position: s for s in table.seats}
    if set(rows) != set(range(8)) or any(r.waiting or r.away for r in rows.values()):
        return None
    for pos, paid in enumerate(state.current):
        r = rows[pos]
        if (r.stack != history.starts[pos] - paid or r.wager != paid
                or (pos not in state.folded and not r.dealt)
                or (pos not in state.folded and r.move == "fold")):
            return None
    price = min(rows[0].stack, max(state.current) - state.current[0])
    if table.call_amount != price or rows[0].stack <= 0:
        return None
    return state.actions


class Deal:
    """Keep the Coach replay through a lost hero crop, fold or spectator view."""

    def __init__(self, source, when):
        self.source = source
        self.at = when
        self.ref = "coach-" + uuid.uuid4().hex[:16]
        self.key = None
        self.dealer = None
        self.hole = ()
        self.hero_seen = set()
        self.board = ()
        self.pending_board = ()
        self.history = None
        self.complete = False
        self.continuous = True
        self.terminal = None
        self.candidate = {}
        self.shown = {}
        self.disputed = set()
        self.folded = set()
        self.dealt = set()
        self.timeline = []
        self.events = ()
        self.names = {}
        self.blocked = set()
        self.excluded = set()
        self.early_names = set()
        self.opening = self.pending_opening = None
        self.opening_disputed = False
        self.live_seen = set()

    def boundary(self, f):
        # A blank hero crop clears the live coach. Preserve the independent
        # history until positive evidence of a different deal arrives.
        table = f.table
        opening = f.read.count == 0
        if f.history and self.history and not same_deal(self.history, f.history):
            return True
        if (
            opening
            and table
            and table.dealer is not None
            and self.dealer is not None
            and table.dealer != self.dealer
        ):
            return True
        if opening and f.read.hole and self.hole and set(f.read.hole) != set(self.hole):
            return True
        if (
            opening
            and f.key is not self.key
            and (self.board or self.shown or self.complete)
        ):
            if (
                f.history
                and f.history.round.board_count == 0
                and len(f.history.round.actions) == 2
            ):
                return True
            if f.read.hole and any(p.back and not p.dim for p in f.views):
                return True
        return False

    def cards(self, f, reader):
        board = tuple(f.read.board)
        if board and len(board) == f.read.count and len(board) in STREETS:
            if board == self.pending_board and board[: len(self.board)] == self.board:
                self.board = board
            self.pending_board = board
        else:
            self.pending_board = ()
        if f.read.hole:
            self.hole = tuple(f.read.hole)
            self.hero_seen.update(self.hole)
        rows = {s.position: s for s in f.table.seats} if f.table else {}
        names = reader.resolve(f.views)
        # Reject a changed plate immediately. If jitter caused a retry,
        # the exact same verified spelling may return after two fresh reads.
        # SeatReader permanently blocks any confirmed replacement or duplicate.
        self.blocked = set(reader.blocked)
        self.excluded = self.blocked | (self.names.keys() - reader.stable.keys())
        self.names.update(names)
        self.live_seen.update(names)
        previous, self.candidate = self.candidate, {}
        for p in f.views:
            pos = p.index
            row = rows.get(pos)
            if not pos or pos in self.excluded or (row and (row.away or row.waiting)):
                continue
            if p.back or (row and row.dealt):
                self.dealt.add(pos)
            # A player may turn a folded hand face up before the next deal.
            # A dimmed or face-down fan is never evidence of that reveal.
            if p.dim or (pos in self.folded and p.back) or p.fan is None or p.name is None:
                continue
            if p.confirm_only and pos not in names:
                continue
            cards = tuple(reader.pair(p.fan))
            if len(cards) != 2 or len(set(cards)) != 2:
                continue
            mask = text_mask(p.name)
            self.candidate[pos] = (cards, mask)
            old = previous.get(pos)
            if (
                not old
                or cards != old[0]
                or not similar(old[1], mask)
                or pos not in names
            ):
                continue
            if pos in self.shown and self.shown[pos] != cards:
                self.disputed.add(pos)
            self.shown[pos] = cards
            self.dealt.add(pos)

    def verified_cards(self, *, for_history=False):
        # A pair already confirmed with a matching name can outlast the
        # plate during payout. A proven replacement or duplicate cannot.
        excluded = self.blocked if for_history else self.excluded | self.folded
        # Reject both claimants, including a collision discovered on a
        # later street. Do not resolve a tie by the order of seat traversal.
        visible = {
            i: c
            for i, c in self.shown.items()
            if i not in self.blocked | self.disputed
        }
        counts = Counter(c for pair in visible.values() for c in pair)
        counts.update(self.hero_seen)
        counts.update(self.board)
        return {
            i: pair
            for i, pair in visible.items()
            if i not in excluded and all(counts[c] == 1 for c in pair)
        }

    def activity(self, f):
        events = f.events
        if events != self.events:
            # A confirmed opening replaces the provisional chip reads. If
            # the main feed clears, match its new prefix against the last
            # recorded events so a stack label is not counted twice.
            if not self.history and events and events[0][1] == "New hand":
                self.timeline.clear()
            # A later frame can confirm the call behind a chip pile. Keep
            # the same event in place so the overlap below still matches.
            old = self.events
            if old and events[:len(old)] != old and tuple(self.timeline[-len(old):]) == old:
                for i, (before, after) in enumerate(zip(old, events)):
                    if before == after:
                        continue
                    if (before[:2] != after[:2] or not before[2].startswith("Committed ")
                            or not after[2].startswith("Called ")):
                        break
                    self.timeline[i - len(old)] = after
            offset = min(len(self.timeline), len(events))
            while offset and tuple(self.timeline[-offset:]) != events[:offset]:
                offset -= 1
            for row in events[offset:]:
                if len(self.timeline) < 128:
                    self.timeline.append(row)
                if "caught up" in row[2].lower() or "inferred" in row[2].lower():
                    self.continuous = False
            self.events = events
        if f.conflict:
            self.continuous = False
        if self.complete:
            return
        if f.history and not f.conflict:
            current = f.history.round
            if not self.history:
                self.history = detached(f.history)
                if current.board_count or len(current.actions) != 2:
                    self.continuous = False
            elif (
                current.actions[: len(self.history.round.actions)]
                == self.history.round.actions
            ):
                if current.board_count >= self.history.round.board_count:
                    self.history = detached(f.history)
            elif self.history.round.actions[: len(current.actions)] != current.actions:
                self.continuous = False
        h = self.history
        if not h or f.conflict:
            self.terminal = None
            return
        self.folded.update(h.seats[i] for i in h.round.folded)
        sample = ordered(h, f.table, self.folded)
        if not sample:
            self.terminal = None
            return
        for i in sample["folded"]:
            h.fold_street.setdefault(i, sample["board_count"])
        if sample["acting"] is not None:
            self.terminal = None
            # Continue with the same legal-action tracker when the main
            # feed has reset after a fold. No writes to live history.
            if sample["board_count"] >= h.round.board_count and (
                not f.history
                or h.round.actor != sample["acting"]
                or h.round.board_count != sample["board_count"]
            ):
                h.observe(sample)
            return
        end = finish_round(h, f.table, sample, self.verified_cards())
        if end is not None and self.terminal == end:
            h.round = end
            self.complete = True
            self.folded.update(h.seats[i] for i in end.folded)
        self.terminal = end

    def observe(self, f, reader):
        # The archive can follow a deal after the live reader resets. Only
        # reuse a label once its plate has been seen under the new live key.
        if self.key is not f.key:
            self.live_seen.clear()
        self.key = f.key
        self.folded.update(f.folded)
        if f.table:
            if f.table.dealer is not None and self.dealer is None:
                self.dealer = f.table.dealer
            self.folded.update(s.position for s in f.table.seats if s.move == "fold")
            self.dealt.update(
                s.position
                for s in f.table.seats
                if s.dealt and not (s.away or s.waiting)
            )
        self.cards(f, reader)
        if (
            f.read.count == 0
            and not self.shown
            and not self.complete
            and not self.terminal
        ):
            self.early_names.update(self.names)
        self.activity(f)
        try:
            self.observe_opening(f)
        except READ_ERRORS + (AttributeError,):
            # Optional research counts cannot interrupt an ordinary capture.
            self.opening = self.pending_opening = None
            self.opening_disputed = True

    def observe_opening(self, f):
        # The full deal can still be interrupted after this turn. A later
        # contradictory action during the opening voids this annotation.
        if self.opening and f.history and same_deal(self.history, f.history):
            sequence = f.history.round.actions
            n = min(len(sequence), len(self.opening))
            if sequence[:n] != self.opening[:n]:
                self.opening = None
                self.pending_opening = None
                self.opening_disputed = True
        if self.opening or self.opening_disputed or not self.continuous or f.read.count:
            self.pending_opening = None
            return
        actions = opening_snapshot(f, self.history)
        if actions and self.pending_opening and self.pending_opening[0] is f.key:
            if self.pending_opening[1] == actions:
                self.opening = actions
        self.pending_opening = (f.key, actions) if actions else None

    def live_labels(self):
        # Keep a confirmed name while a fold badge obscures its plate.
        # A changed or duplicate plate revokes even earlier rows immediately.
        eligible = (self.live_seen & self.dealt) - self.excluded
        return tuple(
            (f"Seat {pos + 1}", name)
            for pos, name in self.names.items()
            if pos and pos in eligible
        )

    def result(self):
        shown = self.verified_cards(for_history=True)
        h = self.history
        if h and not shown.keys() <= set(h.seats):
            # A missed seat invalidates the opening. Keep the visible cards
            # and seat timeline without inferring positions or betting rates.
            h = None
        seats = tuple(h.seats) if h else ()
        participants = set(seats) if seats else self.dealt
        names = {
            p: n
            for p, n in self.names.items()
            if p and p in participants and (p not in self.excluded or p in shown)
        }
        shown = {p: pair for p, pair in shown.items() if p in names}
        actions = []
        totals = None
        marks = {}
        if h:
            actions = [
                (seats[a["seat"]], a["type"], a.get("to")) for a in h.round.actions
            ]
            totals = tuple(a + b for a, b in zip(h.round.before, h.round.current))
            for i, pos in enumerate(seats):
                if pos in shown and totals[i] == h.starts[i]:
                    kind = next((k for p, k, _ in reversed(actions) if p == pos), "")
                    marks[pos] = {
                        "bet": "Shoved",
                        "raise": "Shoved",
                        "call": "Called all-in",
                    }.get(kind, "All-in")
        if not names or not (
            shown
            or len(actions) > 2
            or any(
                str(label).startswith("Seat ")
                and move.lower().startswith(
                    ("fold", "check", "call", "bet", "raise", "all-in")
                )
                for _, label, move in self.timeline
            )
        ):
            return None
        clean = bool(h and not any(a.get("free") for a in h.round.actions))
        complete = bool(
            clean and self.complete and len(self.board) >= h.round.board_count
        )
        # Folded reveals and late plate gaps are for review only.
        eligible = (
            complete and self.continuous and self.early_names.issuperset(names)
            and (self.folded | self.excluded).isdisjoint(shown)
        )
        return {
            "ref": self.ref,
            "at": self.at,
            "source": self.source,
            "seats": seats,
            "dealer": h.dealer if h else None,
            "blinds": h.blinds if h else (),
            "starts": h.starts if h else (),
            "totals": totals,
            "actions": actions,
            "confirmed_opening": (
                len(self.opening) if h and self.opening
                and h.round.actions[:len(self.opening)] == self.opening else None
            ),
            "board": self.board,
            "names": names,
            "shown": shown,
            "marks": marks,
            "complete": complete,
            "continuous": eligible,
            "timeline": list(self.timeline),
        }


# Public storage is imported only in the recorder. A missing research
# installation or an unavailable database cannot stop the live reader.
def backend():
    path = (
        Path(os.environ["LOCALAPPDATA"])
        / "PokerSharingan"
        / "eight-seat-tables"
        / "tools"
    )
    if not (path / "player_capture.py").is_file():
        raise FileNotFoundError("Player memory is not installed")
    if str(path) not in sys.path:
        sys.path.append(str(path))
    import player_capture

    return player_capture


class Tracker:
    def __init__(self, source, save, reader=None):
        self.source = source
        self.save = save
        self.reader = reader if reader is not None else SeatReader()
        self.deal = None
        self.generation = None
        self.last = None
        self.saved = self.reveals = self.samples = 0
        self.pending = None

    def flush(self):
        deal, self.deal = self.deal, None
        self.pending = None
        self.reader.reset()
        if deal:
            item = deal.result()
            if item:
                result = self.save(item)
                if result:
                    self.saved += 1
                    self.samples += bool(result["sample"])
                    self.reveals += result["reveals"]
                return result

    def push(self, f, generation, captured, when):
        if (
            self.last is not None
            and generation == self.generation
            and captured <= self.last
        ):
            return
        if self.deal and (generation != self.generation or captured - self.last > 6):
            if not self.deal.complete:
                self.deal.continuous = False
            self.flush()
        self.last, self.generation = captured, generation
        if self.deal and self.deal.boundary(f):
            self.flush()
        if self.deal and f.read.board and self.deal.board:
            common = min(len(f.read.board), len(self.deal.board))
            if f.read.board[:common] != self.deal.board[:common]:
                # One bad OCR read is neither a new board nor a new hand.
                if self.pending != f.read.board:
                    self.pending = f.read.board
                    return
                self.flush()
        self.pending = None
        if not self.deal:
            self.deal = Deal(self.source, when)
        self.deal.observe(f, self.reader)


class Recorder:
    """The sharing thread never waits for OCR, disk I/O or poker replays."""

    def __init__(self, source, *, save=None, reader=None):
        self.source = source
        self.frames = queue.Queue(maxsize=16)
        self.stop = threading.Event()
        self.drop = False
        self.latest = None
        self.manual = False
        self.error = ""
        self.status = "Player memory · Waiting for the table"
        self.store = None
        self.saved_ref = None
        self.sample = None
        self.sample_status = ""
        self.sample_lock = threading.Lock()
        self.discard = False
        self.thread = threading.Thread(
            target=self.run,
            args=(save, reader),
            name="Coach player memory",
            daemon=True,
        )
        self.thread.start()

    def write(self, hand):
        module = backend()
        if self.store is None:
            self.store = module.connect()
        saved = module.commit(self.store, hand)
        if saved:
            self.saved_ref = saved["ref"]
        return saved

    def submit(self, frame, generation, captured, *, manual=False):
        self.manual = manual
        if self.stop.is_set():
            return
        if frame is None:
            self.drop = True
            self.latest = None
            return
        try:
            self.frames.put_nowait(
                (frame, generation, captured, time.time(), self.drop)
            )
            self.drop = False
        except queue.Full:
            self.drop = True

    def toggle_sample(self, folder):
        with self.sample_lock:
            if self.sample:
                self.sample = None
                self.sample_status = ""
            elif not self.stop.is_set():
                self.sample = RevealSample(folder, time.monotonic())
                self.sample_status = "Waiting for a reveal"

    def record_sample(self, frame, captured, *, boundary=False):
        with self.sample_lock:
            sample = self.sample
            if not sample:
                return
            if boundary:
                sample.previous.clear()
            if (
                frame
                and not (boundary and sample.seen)
                and not sample.observe(frame.views, captured)
            ):
                return
            self.sample = None
            try:
                path = sample.save()
                self.sample_status = (
                    ("Card sample saved · " + path.name) if path else ""
                )
            except OSError:
                self.sample_status = "Could not save card sample"

    def close(self, discard=False):
        if discard:
            self.latest = None
        self.discard = discard
        self.stop.set()
        self.thread.join(timeout=2)

    def run(self, save, reader):
        try:
            tracker = Tracker(self.source, save or self.write, reader)
        except READ_ERRORS as exc:
            self.status = "Player memory unavailable · " + type(exc).__name__
            return
        while True:
            try:
                f, generation, captured, when, dropped = self.frames.get(timeout=0.1)
            except queue.Empty:
                if self.stop.is_set():
                    break
                continue
            try:
                if self.stop.is_set() and self.discard:
                    return
                if dropped and tracker.deal:
                    tracker.deal.continuous = False
                    tracker.deal.candidate.clear()
                    tracker.deal.terminal = None
                before = tracker.deal
                tracker.push(f, generation, captured, when)
                if self.sample:
                    self.record_sample(f, captured, boundary=before is not tracker.deal)
                deal = tracker.deal
                if deal:
                    if tracker.pending or deal.key is not f.key or self.discard:
                        self.latest = None
                    else:
                        self.latest = PlayerRead(
                            deal.key, deal.ref, generation, tracker.last, deal.live_labels()
                        )
                    n = len(set(deal.names).intersection(deal.dealt) - deal.excluded)
                    active = len(deal.verified_cards(for_history=True))
                    current = f" · {active} shown this hand" if active else ""
                    self.status = (
                        f"Players · {n} identified{current} · Saved {tracker.saved} "
                        f"{'hand' if tracker.saved == 1 else 'hands'}, {tracker.reveals} "
                        f"{'reveal' if tracker.reveals == 1 else 'reveals'}"
                        + self.error
                    )
            except READ_ERRORS as exc:
                # Only report an error class. No account names, crops or raw
                # database rows should be copied into logs.
                self.error = " · Missed read (" + type(exc).__name__ + ")"
                self.status = "Player memory" + self.error
                self.latest = None
                if tracker.deal:
                    tracker.deal.continuous = False
                    tracker.deal.candidate.clear()
                    tracker.deal.terminal = None
            finally:
                self.frames.task_done()
        if not self.discard:
            try:
                self.record_sample(None, 0)
                tracker.flush()
            except READ_ERRORS as exc:
                self.status = "Player save failed · " + type(exc).__name__
