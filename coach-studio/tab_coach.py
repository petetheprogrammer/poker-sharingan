"""Read shared desktop tables through the verified-hand and solver pipeline."""
import os
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
import rebet
from poker_history import BettingRound, next_pending

from live_stats import TableFacts, matches_table, table_facts
from pinned_rebet import BottomLeftFeed, CardsOnly
from rebet_betting import RebetHistory, has_free_fold, wager_actions
from rebet_recovery import FlopRecovery, blind_label, check_blinds
from screen_share import GameWindow, SourceClosed
from verified_live import MAX_DECISION_PREVIEW_LAG, WORKER_ERRORS, VerifiedCoach
from web_share import CLOSED, FRESH_FOR, WebShare
from wide_cards import WideCards, crop, find_felt
from wide_table import TableReader, card_backs

# Keep a verified betting round across a short obscured screen. The preview
# and any recommendation still expire immediately when the feed is lost.
HAND_GAP_SECONDS = 6.
WAGER_VERBS = {"bet": "Bet", "raise": "Raised to", "call": "Called"}


def wager_label(kind, total, added):
    amount = added if kind == "call" else total
    return f"{WAGER_VERBS[kind]} {rebet.show_amount(amount)}"


def same_chips(history, table):
    """Require the same seats and balances, allowing bets to enter the pot."""
    state = history.round
    if (not state or table.board_count not in (state.board_count, state.board_count + 1)
            or table.dealer != history.seats[history.dealer] or not table.hero_verified
            or tuple(s.position for s in table.seats) != history.seats):
        return False
    swept = table.board_count != state.board_count
    if table.pot != sum(state.before) + (sum(state.current) if swept else 0):
        return False
    for i, seat in enumerate(table.seats):
        folded = i in state.folded
        if (seat.away or seat.waiting or not seat.dealt or seat.stack is None or seat.stack <= 0
                or seat.stack != history.starts[i] - state.before[i] - state.current[i]
                or seat.wager != (0 if swept else state.current[i])
                or (seat.move == "fold") != folded
                or (seat.cards_visible and not seat.cards_dimmed) == folded):
            return False
    return True


def recover_stars_wagers(history, table, total):
    """Use same-hand stacks and the displayed total to fill unreadable chip labels."""
    state = history.round
    seats = table.seats
    if (not state or table.pot is not None or total is None or not table.hero_verified
            or table.board_count != state.board_count or table.acting is None
            or table.dealer != history.seats[history.dealer]
            or tuple(seat.position for seat in seats) != history.seats
            or any(seat.stack is None or seat.stack < 0 or seat.away or seat.waiting for seat in seats)
            or all(seat.wager is not None for seat in seats)):
        return table
    paid = tuple(start - before - seat.stack
                 for start, before, seat in zip(history.starts, state.before, seats))
    if (sum(state.before) + sum(paid) != total
            or any(amount < previous or (seat.wager is not None and seat.wager != amount)
                   for seat, amount, previous in zip(seats, paid, state.current))
            or any(paid[i] != state.current[i] for i in state.folded)
            or (table.hero_turn and table.call_amount != min(seats[0].stack, max(paid) - paid[0]))):
        return table
    pot = sum(state.before) if state.board_count else sum(history.blinds)
    return replace(table, pot=pot, seats=tuple(
        replace(seat, wager=wager) if seat.wager is None else seat
        for seat, wager in zip(seats, paid)
    ))


def recover_stars_stack(history, table):
    """Reconcile missing or dimmed balances with a verified opening and wagers."""
    state = history.round
    seats = table.seats
    if (not state or state.board_count != table.board_count or not table.hero_turn
            or table.dealer != history.seats[history.dealer]
            or tuple(s.position for s in seats) != history.seats
            or table.pot not in ((0, sum(history.blinds)) if not state.board_count else (sum(state.before),))
            or any(s.wager is None or s.wager < 0 for s in seats)):
        return table
    missing = {i for i, seat in enumerate(seats) if seat.stack is None}
    # Multiple missing readings are only usable on dimmed, previously
    # dealt seats whose chips have not moved. The live balances still
    # provide independent checks on the round.
    dimmed = {i for i, seat in enumerate(seats)
              if i and seat.cards_dimmed and not seat.cards_visible and not seat.acting
              and seat.wager == state.current[i] and not (seat.away or seat.waiting)}
    stacks = tuple(start - before - seat.wager
                   for start, before, seat in zip(history.starts, state.before, seats))
    # The small dimmed digits can produce a plausible but incorrect read.
    # Only reconcile one conflicting balance on a fold with no new chips out.
    conflicting = {i for i, seat in enumerate(seats)
                   if seat.stack is not None and seat.stack != stacks[i]}
    repairs = missing | conflicting
    if not repairs or len(conflicting) > 1:
        return table
    if (conflicting or len(repairs) > 1) and (
            not repairs <= dimmed or len(seats) - len(repairs) < 2):
        return table
    if (min(stacks) < 0 or any(s.wager < state.current[i] for i, s in enumerate(seats))
            or table.call_amount != min(stacks[0], max(s.wager for s in seats) - seats[0].wager)):
        return table
    return replace(table, seats=tuple(
        replace(seat, stack=stacks[i],
                move="fold" if i in dimmed and stacks[i] > 0 and not seat.move else seat.move)
        if i in repairs else seat
        for i, seat in enumerate(seats)
    ))


def open_tab(url):
    """Ask Chrome to open the local permission page in the user's usual browser window."""
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(key)
        if root:
            app = Path(root) / "Google/Chrome/Application/chrome.exe"
            if app.is_file():
                subprocess.Popen([str(app), "--new-tab", url], creationflags=subprocess.CREATE_NO_WINDOW)
                return
    os.startfile(url)


def decode(jpeg):
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    if image is None:
        raise ValueError("Unreadable video")
    return cv2.cvtColor(image, cv2.COLOR_BGR2RGB)


def signature(rgb, layout):
    """Only compare regions that could revoke the current decision."""
    bounds = (layout.hole, layout.board, getattr(layout, "controls", None) or (.12, .825, .88, 1.))
    return tuple(cv2.resize(crop(rgb, box)[:, :, 1], (160, 54), interpolation=cv2.INTER_AREA)
                 for box in bounds)


def current_street(feed, table):
    """Price an exact new street even if the previous betting sequence was missed.

    Use the verified starting stacks and the collected pot to account for
    every chip. Never append guessed earlier bets to the model history.
    The state-based calculator only needs this street's betting round.
    """
    history = feed.history
    old = history.round
    positions = history.seats
    if (old is None or not positions or positions[0] != 0
            or table.board_count not in (3, 4, 5) or table.board_count <= old.board_count
            or not table.hero_turn or table.acting != 0 or not table.hero_verified
            or table.call_amount is None or table.visible_raise is None or not table.pot
            or table.dealer != positions[history.dealer] or feed.awaiting_deal
            or feed._blind_conflict or feed._payment_conflict or 0 in feed.folds
            or feed.seen_dealt - set(positions)):
        return None
    seen = {s.position: s for s in table.seats}
    if (any(p not in seen for p in positions)
            or any(s.position not in positions and (s.dealt or s.wager != 0) for s in table.seats)):
        return None
    seats = tuple(seen[p] for p in positions)
    folded = frozenset(i for i, p in enumerate(positions) if p in feed.folds)
    if not old.folded <= folded or len(seats) - len(folded) < 2:
        return None
    for i, s in enumerate(seats):
        if (s.stack is None or s.stack <= 0 or s.wager is None or s.wager < 0
                or s.acting != (i == 0) or s.away or s.waiting
                or (i in folded and (s.wager or (s.cards_visible and not s.cards_dimmed)))
                or (i not in folded and (not s.cards_visible or s.cards_dimmed))):
            return None
    current = tuple(s.wager for s in seats)
    limits = tuple(s.stack + s.wager for s in seats)
    before = tuple(start - left for start, left in zip(history.starts, limits))
    prior = tuple(a + b for a, b in zip(old.before, old.current))
    active = frozenset(range(len(seats))) - folded
    # A missed fold must still be marked at that seat. Its balance must
    # prove no additional chips went in, and the unpaid amount must put
    # the fold on a closed street, before any of the current bets.
    if (sum(before) != table.pot or any(before[i] != prior[i] for i in folded)
            or any(seats[i].move != "fold" or before[i] >= before[0] for i in folded - old.folded)
            or any(before[i] < prior[i] or before[i] != before[0] for i in active)
            or table.call_amount != min(seats[0].stack, max(current)-current[0])):
        return None
    first = next_pending(history.dealer, active, len(seats))
    start = BettingRound(table.board_count, before, (0,)*len(seats), active, first,
                         history.blinds[1], (), folded, limits)
    matched = start.match(current, 0, folded)
    if matched is None or 0 not in matched.pending:
        return None
    spot = rebet.ScreenSpot(feed.multiway_state(seats, matched), rebet.HOLE_BOUNDS,
                            rebet.community_bounds(table.board_count), table.board_count,
                            table.call_amount, table="rebet", amount_scale=100,
                            engine="poker_calculations", visible_raise=table.visible_raise)
    return spot if matches_table(spot) else None


class TabFeed(BottomLeftFeed):
    def __init__(self, faces, *, stars_blinds=None, spin=False):
        super().__init__(None, "You")
        self.stars_blinds = stars_blinds
        self.spin = spin
        self.previous_spin_hand = None
        self.sharingan_only = stars_blinds is not None
        if stars_blinds:
            from stars_table import StarsCards, StarsTableReader

            self.cards = StarsCards()
            self.table_reader = StarsTableReader(stars_blinds, spin=spin)
        else:
            self.cards = WideCards(faces)
            self.table_reader = TableReader()
        self.last_pair = ()
        self.blanks = 0
        self.last_spot = None
        self.last_count = None
        self.guard = None
        self.cards_only = False
        self.note = ""
        self.observation = None
        self.manual_blinds = None

    def set_blinds(self, blinds):
        if self.manual_blinds == blinds:
            return
        if self.paused:
            self.clear()
        self.verified_board = self.previous_read = None
        if self.flop_recovery.inferred_manual and blinds != self.flop_recovery.inferred_manual:
            # An opening that depended on the old input must be proved again.
            # Retain the actual seat, fold and bet observations for this hand.
            self.history = RebetHistory()
            self.flop_recovery.inferred_manual = None
            self.street_events = type(self.street_events)(
                event for event in self.street_events if event[1] != "Preflop" or "Inferred" not in event[2])
        self.manual_blinds = blinds
        self.flop_recovery.candidate = None
        self.last_spot = self.guard = self.spot = self.decision_frame = None
        self.scenarios = ()

    def clear(self):
        super().clear()
        self.flop_recovery = FlopRecovery()
        self.verified_board = self.previous_read = None
        self.paused = False
        self.wager_round = None
        self.wager_labels = {}
        self.last_stars_table = None
        self.observed_wagers = {}
        self.stars_pair = ()

    def _label_calls(self, previous):
        if not self.stars_blinds:
            super()._label_calls(previous)
            return
        if self.history.round == self.wager_round:
            return
        self.wager_round = self.history.round
        names = [self.label(position) for position in self.history.seats]
        self.wager_labels = {
            (street, names[seat], rebet.show_amount(total)):
                wager_label(kind, total, added)
            for street, seat, total, kind, added in wager_actions(self.history)
            if names.count(names[seat]) == 1
        }

    def observe_stars_wager(self, hand, table):
        """Label a single visible payment when its actor, price and stack agree."""
        previous = self.last_stars_table
        self.last_stars_table = (hand, table) if hand else None
        if not previous or not hand or hand != previous[0]:
            return
        old = previous[1]
        if (old.board_count is None or old.board_count != table.board_count
                or old.pot is None or old.pot != table.pot or old.acting == table.acting):
            return
        seats = {s.position: s for s in table.seats}
        before = {s.position: s for s in old.seats}
        if seats.keys() != before.keys() or any(s.wager is None for s in (*old.seats, *table.seats)):
            return
        changed = [pos for pos in seats if seats[pos].wager != before[pos].wager]
        if changed != [old.acting]:
            return
        position = changed[0]
        start, end = before[position], seats[position]
        added = end.wager - start.wager
        if (end.move in ("check", "fold") or not start.cards_visible or added <= 0
                or start.stack is None or end.stack != start.stack - added):
            return
        price = max(s.wager for s in old.seats)
        if old.board_count == 0:
            price = max(price, self.stars_blinds[1])
        if end.wager > price:
            kind = "raise" if price else "bet"
        elif end.wager == price or end.stack == 0:
            kind = "call"
        else:
            return
        key = old.board_count, self.label(position), rebet.show_amount(end.wager)
        self.observed_wagers[key] = wager_label(kind, end.wager, added)

    def timeline_events(self):
        if not self.stars_blinds:
            return tuple(self.street_events)
        events = []
        for street, name, move in self.street_events:
            verb, _, amount = move.partition(" ")
            if amount and verb in ("Committed", "Bet", "Raised", "Called"):
                key = street, name, amount
                label = self.wager_labels.get(key) or self.observed_wagers.get(key)
                if label:
                    move = label
                elif verb == "Committed":
                    move = f"Wager {amount}"
                elif verb == "Raised":
                    move = f"Raised to {amount}"
                elif verb == "Called":
                    move = f"Called ({amount} total)"
            events.append((street, name, move))
        return tuple(events)

    @property
    def events(self):
        return tuple((name, move) for _, name, move in self.timeline_events())

    def pause_history(self, layout):
        """Retain a recent, verified hand on the same layout."""
        self.spot = self.decision_frame = self.last_spot = self.guard = None
        self.scenarios = ()
        if (not self.verified_board or self.verified_board[0] != layout
                or time.monotonic() - self.verified_board[1] > HAND_GAP_SECONDS
                or 0 in self.folds or self.awaiting_deal):
            return False
        self.paused = True
        self.previous_read = self.frame_faces = self.fold_candidate = self.visible_candidate = None
        self.flop_recovery.candidate = None
        return True

    def wait_for_stars_frame(self, table, note):
        """Hide the decision while retaining the verified betting round."""
        self.spot = self.decision_frame = self.last_spot = self.guard = None
        self.frame_faces = self.hole_view = None
        self.scenarios = ()
        self.facts = TableFacts()
        self.my_turn = False
        self.note = note
        self.status = f"Rebet • {note}"
        return self.activity(table)

    def record_table(self, rgb, view, read, table):
        try:
            from observer import snapshot
            self.observation = snapshot(self, rgb, view, read, table)
        except (ImportError, OSError, ValueError, TypeError, AttributeError, ArithmeticError, LookupError, cv2.error):
            # A failed optional observation must not clear a verified turn.
            self.observation = None

    def recover_flop(self, table, read):
        result = self.flop_recovery.confirm(self, table, read)
        if result is None:
            return
        history = result.history
        self.start_hand(result.opening, verified=history)
        self.seen_dealt.update(history.seats)
        self.folds.update(history.seats[i] for i in history.round.folded)
        # The posts were inferred. Keep them separate from observed events
        # and clear them from the per-street wager display.
        self.last_wagers.clear()
        self.street_events.clear()
        small, big = map(rebet.show_amount, history.blinds)
        live = len(history.seats) - len(history.round.folded)
        extra = {3: "", 4: " · Flop checked through", 5: " · Flop and turn checked through"}
        summary = f"Inferred · {live} to flop · {small}/{big} blinds" + extra[table.board_count]
        self.street_events.appendleft((0, "Preflop", summary))

    def observe(self, jpeg, layout, *, record=False):
        self.observation = None
        observed_table = None
        rgb = decode(jpeg)
        if rgb.shape[:2] != (layout.height, layout.width):
            raise ValueError("Waiting for the updated layout")
        if self.stars_blinds:
            from stars_table import stars_view

            self.view = view = stars_view(rgb, spin=self.spin)
        else:
            self.view = view = find_felt(rgb) if layout.automatic else layout
        self.guard = None
        if view is None:
            self.flop_recovery.candidate = self.last_spot = None
            self.pause_history(layout)
            return None
        read = self.cards.read(rgb, view)
        stars = None
        same_stars_hand = False
        if self.stars_blinds:
            previous_hand = self.table_reader.identified_hand
            stars = self.table_reader.read(rgb, view, read)
            hand = self.table_reader.hand
            if self.previous_spin_hand:
                if hand in (None, self.previous_spin_hand):
                    return self.wait_for_stars_frame(stars, "Blinds changed · Waiting for the next deal.")
                self.previous_spin_hand = None
            same_stars_hand = bool(hand and hand == previous_hand)
            if hand and hand != previous_hand:
                self.clear()
                self.last_pair = ()
                self.last_spot = self.last_count = None
                self.blanks = 0
        if self.paused and not self.pause_history(layout):
            self.clear()
        if self.stars_blinds and self.history.round and previous_hand:
            if not hand:
                return self.wait_for_stars_frame(stars, "Checking the hand number · Waiting for the table header.")
            if self.stars_pair and read.hole and read.hole != self.stars_pair:
                return self.wait_for_stars_frame(stars, "Checking your cards · Waiting for the confirmed pair.")
            if same_stars_hand and (read.note or read.count is None or read.count < self.history.round.board_count
                                    or (self.verified_board
                                        and read.board[:len(self.verified_board[2].board)] != self.verified_board[2].board)):
                return self.wait_for_stars_frame(stars, "Checking the board · Waiting for the cards to settle.")
            if same_stars_hand and stars.dealer not in (None, self.history.seats[self.history.dealer]):
                return self.wait_for_stars_frame(stars, "Checking the button · Waiting for the dealer marker.")
            if same_stars_hand and not read.hole and stars.seats[0].move != "fold":
                return self.wait_for_stars_frame(stars, "Reading your cards · Waiting for both faces.")
        if self.verified_board and read.count != 0 and not same_stars_hand:
            # Losing a corner or getting one contrary rank must hide the
            # move immediately, without splitting a confirmed deal in two.
            if (not read.hole or (not self.paused and read.hole != self.last_pair)):
                if self.pause_history(layout):
                    # Our cards can disappear just as opponents show theirs.
                    # Keep the independent public recorder running during the gap.
                    if record and not read.hole:
                        self.record_table(rgb, view, read, self.table_reader.read(rgb, view, read))
                    return None
        if read.hole:
            if self.last_pair and read.hole != self.last_pair and not same_stars_hand:
                self.clear()
                self.last_spot = self.last_count = None
            if same_stars_hand and self.last_pair == read.hole:
                self.stars_pair = read.hole
            self.last_pair = read.hole
            self.blanks = 0
        else:
            self.blanks += 1
            if self.blanks == 3 and self.last_pair and not (same_stars_hand and self.history.round):
                self.clear()
                self.last_pair = ()
                self.last_spot = self.last_count = None

        self.note = read.note
        if not self.stars_blinds and not read.hole and any(card_backs(crop(rgb, view.hole))):
            self.note = "Cards are face down · Waiting for face-up cards at the bottom center seat."
        self.cards_only = bool(layout.opponents and not layout.seats)
        if self.cards_only:
            self.flop_recovery.candidate = None
            table = CardsOnly(read.count, bool(read.hole), "Live odds")
            self.observe_table(table, jpeg)
            self.facts = TableFacts(layout.opponents)
            self.status = "Rebet • Live odds · Using the opponent count set on the sharing page."
            rows = (("Source", "Shared tab"), ("Opponents", str(layout.opponents)))
        else:
            table = observed_table = stars if stars is not None else self.table_reader.read(rgb, view, read)
            if self.stars_blinds:
                if same_stars_hand:
                    table = recover_stars_wagers(self.history, table, self.table_reader.displayed_total)
                    if table is not observed_table:
                        self.table_reader.total = self.table_reader.displayed_total
                self.observe_stars_wager(self.table_reader.hand, table)
                if same_stars_hand and self.table_reader.total is not None:
                    table = recover_stars_stack(self.history, table)
            if self.paused:
                previous = self.verified_board[2]
                if (read.note or self.table_reader.error or read.hole != previous.hole
                        or read.board[:len(previous.board)] != previous.board
                        or not (same_stars_hand or same_chips(self.history, table))):
                    self.clear()
                self.paused = False
            board = self.flop_recovery.board
            if board and read.board and read.board[:len(board)] != board:
                # Never transfer the inferred opening to a different board.
                self.note = "Checking the board · Waiting for the original board."
                table = CardsOnly(read.count, bool(read.hole), "Checking the board")
                observed_table = None
            elif len(table.seats) < 2:
                table = CardsOnly(read.count, bool(read.hole), "Counting seats")
            automatic = (layout.automatic and isinstance(table, rebet.Table) and not self.table_reader.error)
            self._blind_conflict = False
            if self.manual_blinds and isinstance(table, rebet.Table):
                table, self._blind_conflict = check_blinds(table, self.manual_blinds)
                if table.board_count and self.flop_recovery.posts not in (None, self.manual_blinds):
                    self._blind_conflict = True
                if self.history.seats and self.history.blinds != self.manual_blinds:
                    self._blind_conflict = True
            if automatic and not self.stars_blinds and table.board_count in (3, 4, 5) and not self.history.seats:
                self.recover_flop(table, read)
            else:
                self.flop_recovery.candidate = None
            rows = self.observe_table(table, jpeg)
            if (automatic and not self.stars_blinds and table.board_count == 0
                    and table.acting is not None and not self.history.seats):
                self.flop_recovery.opening(table, self.manual_blinds)
            if isinstance(table, rebet.Table):
                if self.manual_blinds and self.history.seats and self.history.blinds != self.manual_blinds:
                    self._blind_conflict = True
                if not self.sharingan_only and not self.spot and table.hero_turn and not read.note:
                    self.spot = current_street(self, table)
                    if self.spot:
                        self.decision_frame = jpeg
                        self.status = "Rebet • Your turn"
                        self.facts = table_facts(self, table)
                        rows = tuple((label, "Poker-Calculations · Verified current street"
                                      if label == "Engine" else value) for label, value in rows)
                self.visible_facts(table)
                if table.hero_turn and not self.spot:
                    if self.sharingan_only and has_free_fold(self.history.round):
                        self.status = "Rebet • Waiting for the next deal · SHARINGAN-2 cannot replay this fold."
                    elif table.call_amount is None:
                        self.status = "Rebet • Reading your buttons · Waiting for a clear Check or Call amount."
                    elif table.pot is None:
                        if not self.stars_blinds or self.table_reader.displayed_total is None:
                            self.status = "Rebet • Reading the pot · Waiting for the chips to settle."
                        elif any(s.wager is None for s in table.seats):
                            self.status = "Rebet • Reading bets · Waiting for a clear wager amount."
                        else:
                            self.status = "Rebet • Checking the pot · The displayed total and visible bets differ."
                    elif any(s.stack is None for s in table.seats):
                        self.status = "Rebet • Reading stacks · Checking the player balances again."
                    elif self.flop_recovery.candidate:
                        self.status = "Rebet • Checking the table · Confirming the pot, blinds and seats again."
                    elif not self.history.seats and table.board_count:
                        if not self.manual_blinds and not self.flop_recovery.posts:
                            self.status = "Rebet • Live odds · Earlier bets missing. Set the blinds to check the pot."
                        else:
                            self.status = "Rebet • Live odds · The earlier bets could not be verified."
                elif not table.hero_turn and self.facts.visible_only and self.facts.call is None:
                    self.status = "Rebet • Waiting for your turn · Showing card odds while tracking visible hands."
                if 0 in self.folds:
                    # ReBet keeps the faces up under a hand-strength badge
                    # after a fold. A bad corner must not replace that status.
                    self.note = ""
                    self.status = "Rebet • Hand folded · Watching for the next deal."
                    self.facts = TableFacts()
                    self.hole_view = self.spot = self.decision_frame = None
                elif not self.facts.opponents and read.hole and not table.hero_turn:
                    self.status = "Rebet • Waiting for your turn · Counting seats. Keep all active hands visible."
                if self.table_reader.error:
                    self.status = "Rebet • Live odds · " + self.table_reader.error
                elif self._blind_conflict:
                    self.spot = self.decision_frame = None
                    self.scenarios = ()
                    self.facts = TableFacts(self.facts.opponents, visible_only=True)
                    self.status = ("Rebet • Blinds disagree · Check " + blind_label(self.manual_blinds)
                                   + " in Blinds or choose Auto.")
                elif "bottom-left" in self.status:
                    self.status = self.status.replace("bottom-left", "bottom center")
                if self.stars_blinds and rows and self.table_reader.total is not None:
                    street = rebet.STREET_NAMES.get(table.board_count, "Reading cards")
                    rows = (("Rebet", f"{street} · Pot {rebet.show_amount(self.table_reader.total)}"),
                            *rows[1:])
            # A possible turn must reproduce the same legal spot, cards and
            # controls on two separate captures before entering the solver.
            key = (self.activity_hand, self.spot.key, read) if self.spot and not read.note else None
            if key is None or key != self.last_spot:
                if key:
                    self.status = "Rebet • Verifying your turn · Checking the price again."
                self.spot = self.decision_frame = None
            if self.spot:
                if self.stars_blinds:
                    from stars_table import turn_pixels

                    self.guard = view, turn_pixels(rgb, spin=self.spin)
                else:
                    self.guard = view, signature(rgb, view)
            self.last_spot = key
            # The live verifier consumes frame_faces. Keep just the last
            # card identities here, independent of that one-frame image.
            if (automatic and not read.note and (read.count in (3, 4, 5) or (same_stars_hand and read.count == 0))
                    and not (self._blind_conflict or self._payment_conflict or self._turn_conflict)
                    and self.history.round and self.history.round.board_count == read.count
                    and (same_stars_hand and self.stars_pair == read.hole and bool(read.hole)
                         or same_chips(self.history, table))):
                if self.previous_read == read:
                    self.verified_board = layout, time.monotonic(), read
                self.previous_read = read
            else:
                self.previous_read = None
        if self.hole_view and read.hole:
            self.hole_view = view.hole, ()
        if self.note:
            self.status = "Rebet • " + self.note
            if " · " not in self.note:
                self.status += " · Keep the card corners fully visible."
            self.spot = self.decision_frame = None
            self.facts = TableFacts()
        if not self.last_pair:
            # Until we see a face-up pair, the bottom seat may be a spectator's
            # view of another player. Continue tracking opening bets internally.
            rows = tuple(("Bottom seat" if label == "You" else label, value) for label, value in rows or ())
        count = self.activity_board[0]
        self.activity_board = count, view.board if count else None
        self.frame_faces = jpeg, count, read.hole, read.board
        if record:
            self.record_table(rgb, view, read, observed_table)
        return rows or (("Source", "Shared tab"),)

    def visible_facts(self, table):
        # A missing timer or an unreadable stack doesn't hide otherwise clear
        # card backs. Without an exact betting state, only show showdown odds.
        active = frozenset(s.position for s in table.seats if s.cards_visible
                           and not (s.cards_dimmed or s.away or s.waiting or s.position in self.folds))
        previous, self.last_count = self.last_count, active
        if (self.facts.opponents is None and active == previous and 0 in active and len(active) >= 2
                and not (self.seen_dealt - self.folds - active) and not self.awaiting_deal):
            self.facts = TableFacts(len(active)-1, visible_only=True)


class TabCoach(VerifiedCoach):
    IDLE_PREVIEW_LAG = FRESH_FOR
    spin = False
    CHECKING_PREVIEW = "Rebet • Checking the table · Reading the latest cards and controls."

    def __init__(self, saved=None, *, source=None, blinds=None):
        self.manual_blinds = blinds
        self.blind_revision = 0
        self.share = WebShare(saved) if source is None else source
        self.screen_source = source is not None
        self.stars_blinds = getattr(source, "stars_blinds", None)
        self.spin = bool(getattr(source, "spin", False))
        self.table_name = ("PokerStars on FanDuel · Spin & Go" if self.spin
                           else "PokerStars on FanDuel" if self.stars_blinds
                           else "Rebet (Chrome)" if source is None else "Rebet (Screen)")
        self.guard = None
        self.view = None
        self.recorder = None
        self.memory_error = ""
        self.auto_fold = self.fold_hand = None
        self.window_actions = self.execution_turn = None
        if isinstance(getattr(source, "target", None), GameWindow):
            from window_actions import WindowActions

            self.window_actions = WindowActions(source.target, stars=bool(self.stars_blinds), spin=self.spin)
            source.inspect_window_action = self.inspect_window_action
            if self.stars_blinds:
                from stars_auto_fold import StarsAutoFold

                self.auto_fold = StarsAutoFold(source.target, spin=self.spin)
                source.inspect_stars_frame = self.inspect_stars_frame
        try:
            super().__init__(self.share.frames)
        except Exception:
            self.share.close()
            raise

    def set_blinds(self, blinds):
        with self.change:
            if self.manual_blinds == blinds:
                return
            self.manual_blinds = blinds
            self.blind_revision += 1
            self.disarm_window_action()
            # Reject work still running at the old stakes, but keep the
            # capture, observed actions and recorder on this same hand.
            self.latest_frame = self.guard = self.view = None
            self.clear_analysis("Rebet • Checking the blinds · Waiting for a fresh table read.")
            self.change.notify_all()

    def arm_auto_fold(self, armed):
        with self.change:
            if self.auto_fold is not None:
                self.auto_fold.arm(armed)
                if armed:
                    self.disarm_window_action()

    def disarm_window_action(self):
        if getattr(self, "window_actions", None) is not None:
            self.window_actions.arm(False)
            self.execution_turn = None

    def arm_window_action(self, armed):
        with self.change:
            if self.window_actions is not None:
                self.execution_turn = None
                self.window_actions.arm(armed)
                if armed and self.auto_fold is not None:
                    self.auto_fold.arm(False)

    def invalidate(self, message):
        with self.change:
            self.execution_turn = None
            if getattr(self, "auto_fold", None) is not None:
                self.auto_fold.reset()
            if self.window_actions is not None:
                self.window_actions.cancel_countdown()
                if self.share.closed or message == CLOSED:
                    self.disarm_window_action()
                elif self.window_actions.armed:
                    # The share still owns the same window. A capture gap
                    # revokes the current turn but preserves the toggle.
                    self.window_actions.status = "Paused while the shared window is unreadable"
            super().invalidate(message)

    def inspect_window_action(self, jpeg, size, layout, captured):
        with self.change:
            player, turn = self.window_actions, self.execution_turn
            if (not player.armed or self.stop.is_set() or self.share.closed
                    or self.share.layout is not layout):
                player.cancel_countdown()
                return
            if not self.current_code or not self.guard or self.card_notice:
                player.cancel_countdown()
                if player.sent:
                    player.status = f"Sent {player.sent[2][1].capitalize()}. Waiting for the next verified turn"
                else:
                    player.status = "Waiting for a verified turn"
                return
            if not self.decision:
                player.cancel_countdown()
                player.status = "Waiting for the engine"
                return
            if (turn is None or tuple(map(tuple, self.decision.get("screen_cards", ())))
                    != (self.hole_cards, self.confirmed_board)):
                player.cancel_countdown()
                player.status = "Waiting for confirmed cards and buttons"
                return
            try:
                player.inspect(decode(jpeg), size, captured, turn, self.decision)
            except (SourceClosed, OSError, ValueError, RuntimeError, cv2.error):
                self.disarm_window_action()

    def inspect_stars_frame(self, rgb, captured):
        with self.change:
            fold = self.auto_fold
            if not fold.armed or self.stop.is_set() or self.share.closed:
                return
            if (not self.fold_hand or not self.current_code or not self.guard or self.card_notice
                    or not 0 <= captured - self.analyzed_at <= MAX_DECISION_PREVIEW_LAG):
                fold.reset("Sent Fold. Waiting for the next verified turn"
                           if fold.clicked_hand else "Waiting for a verified Fold")
                return
            action = (self.decision or {}).get("action") or {}
            try:
                fold.inspect(rgb, captured, self.fold_hand, self.revision, self.guard, action.get("type"))
            except (SourceClosed, OSError, cv2.error):
                fold.reset()

    def remember_players(self, enabled):
        if self.stars_blinds:
            return
        if enabled and not self.recorder and not self.stop.is_set():
            try:
                from observer import Recorder
                self.recorder = Recorder(self.table_name)
                self.memory_error = ""
            except (ImportError, RuntimeError, OSError):
                self.memory_error = "Player memory unavailable · Check the local installation"
        elif not enabled and self.recorder:
            worker, self.recorder = self.recorder, None
            worker.close(discard=True)

    def observed_actions(self):
        """Resolve labels at display time, leaving the replay and solver untouched."""
        with self.change:
            rows, worker = self.actions, self.recorder
            latest = worker.latest if worker else None
            # hole_hand follows the live feed even after our own cards disappear.
            if (not rows or not latest or not latest.labels or worker.manual or worker.drop
                    or latest.key is not self.hole_hand or latest.generation != self.stream_generation
                    or not 0 <= self.analyzed_at - latest.captured <= FRESH_FOR):
                return rows
            labels = dict(latest.labels)
            return tuple((labels.get(label, label), labels.get(value, value) if label == "To act" else value)
                         for label, value in rows)

    def close(self):
        with self.change:
            self.disarm_window_action()
            super().close()
        self.share.close()
        if self.recorder:
            worker, self.recorder = self.recorder, None
            worker.close()

    def receive(self, frames):
        try:
            super().receive(frames)
        finally:
            if not self.stop.is_set():
                self.invalidate(CLOSED)
            self.share.close()

    def preview_turn(self, jpeg, count):
        if not self.guard:
            return False
        layout, old = self.guard
        try:
            rgb = decode(jpeg)
            if rgb.shape[:2] != (layout.height, layout.width):
                return False
            if self.stars_blinds:
                from stars_table import same_turn_pixels, turn_pixels

                return same_turn_pixels(old, turn_pixels(rgb, spin=self.spin))
            current = signature(rgb, layout)
        except (ValueError, cv2.error):
            return False
        return all(np.mean(cv2.absdiff(a, b) > 26) < .012 for a, b in zip(old, current))

    def snapshot(self):
        frame, decision, status, hole = super().snapshot()
        if self.stars_blinds:
            status = status.replace("Rebet", "PokerStars").replace("ReBet", "PokerStars")
        return frame, decision, status, hole

    def track_activity(self, reader, actions, jpeg):
        changed = super().track_activity(reader, actions, jpeg)
        if self.stars_blinds and reader is not None and actions is not None and self.current_activity:
            self.activity_events = reader.timeline_events()
        return changed

    def watch(self, frames, review_image):
        previous = generation = reader = None
        spin_level = None
        while True:
            with self.change:
                self.change.wait_for(lambda: self.stop.is_set() or (
                    self.latest_frame is not None and self.latest_frame is not previous))
                if self.stop.is_set():
                    return
                previous = self.latest_frame
                jpeg, serial, captured = previous
                layout = self.share.layout
                blinds, blind_revision = self.manual_blinds, self.blind_revision
                player = self.window_actions
                prepare_move = player is not None and player.armed
            if not layout:
                continue
            if self.spin and not layout.tournament_blinds:
                continue
            if self.spin and spin_level != layout.tournament_level:
                old_hand = reader.table_reader.identified_hand if reader else None
                reader = TabFeed(self.faces, stars_blinds=layout.tournament_blinds, spin=True)
                reader.previous_spin_hand = old_hand
                spin_level, generation = layout.tournament_level, serial
            if generation != serial:
                # A ScreenShare instance has one fixed target. A reconnected
                # Chrome share may be a different table, even at the same size.
                if not (self.screen_source and reader and reader.pause_history(layout)):
                    reader = TabFeed(self.faces, stars_blinds=layout.tournament_blinds or self.stars_blinds,
                                     spin=self.spin)
                generation = serial
            reader.set_blinds(layout.tournament_blinds or blinds or self.stars_blinds)
            try:
                recorder = getattr(self, "recorder", None)
                rows = reader.observe(jpeg, layout, record=True) if recorder else reader.observe(jpeg, layout)
                error = ""
            except (cv2.error, RuntimeError, *WORKER_ERRORS) as exc:
                # A damaged frame or a decoder failure must invalidate the
                # result immediately, even if the following JPEG is identical.
                rows = None
                error = type(exc).__name__
            prepared_turn = None
            if prepare_move and rows and reader.spot and reader.guard and not reader.flop_recovery.board:
                try:
                    hand = reader.table_reader.hand if self.stars_blinds else reader.activity_hand
                    prepared_turn = player.prepare(
                        decode(jpeg), reader.spot, hand, reader.history.round, reader.history.blinds,
                        reader.guard[0], getattr(reader.table_reader, "views", ()), captured,
                        verified_buttons=getattr(reader.table_reader, "verified_buttons", ()))
                except (cv2.error, RuntimeError, *WORKER_ERRORS):
                    pass  # An unreadable execution control never blocks ordinary advice.
            with self.change:
                if self.stop.is_set():
                    return
                if (serial != self.stream_generation or self.share.layout is not layout
                        or blind_revision != self.blind_revision):
                    continue
                if recorder and recorder is self.recorder:
                    recorder.submit(reader.observation if not error else None, serial, captured, manual=not layout.automatic)
                self.analyzed_at = captured
                self.execution_turn = None
                self.guard = reader.guard
                self.view = reader.view if rows else None
                if rows is None:
                    if not error and reader.paused and reader.pause_history(layout):
                        self.clear_analysis("Rebet • Checking the cards and chips after a brief interruption.")
                        continue
                    reader = None
                    generation = None
                    self.track_activity(None, None, jpeg)
                    detail = ("Unreadable tab frame · " + error + ". Waiting for a fresh frame." if error else
                              "Looking for Rebet · Show the whole green table and the ReBet logo.")
                    self.clear_analysis("Rebet • " + detail)
                    continue
                self.actions = tuple(rows)
                watching = reader.cards_only or not reader.last_pair
                self.track_activity(None if watching else reader, rows, jpeg)
                if self.current_activity:
                    self.current_activity["table"] = self.table_name
                    latest = recorder.latest if recorder and recorder is self.recorder else None
                    if latest and latest.key is reader.activity_hand and latest.generation == serial:
                        self.current_activity["player_ref"] = latest.ref
                self.track_hole_cards(reader, None, reader.hole_view, jpeg, time.monotonic())
                if reader.note:
                    self.card_notice = reader.note
                    self.odds_key = self.odds_pending = self.odds = None
                if reader.cards_only:
                    self.checks = (("Your cards", "Confirmed" if self.hole_cards else "Waiting", bool(self.hole_cards)),
                                   ("Board", "Confirmed" if not self.card_notice else "Checking", not self.card_notice),
                                   ("Opponents", str(layout.opponents) + " selected", True),
                                   ("Mode", "Card odds only", True))
                else:
                    self.checks = tuple((a, b.replace("bottom left", "your seat"), c) for a, b, c in self.checks)
                    if self.hole_cards and self.facts.visible_only:
                        self.checks = self.checks[:2] + (
                            ("Opponents", f"{self.facts.opponents} visible", True),
                            ("Betting", "Price confirmed" if self.facts.call is not None else "Odds only",
                             self.facts.call is not None))
                spot = reader.spot if self.hole_cards and not self.card_notice else None
                code = spot.key if spot else ""
                if spot and prepare_move and player.armed:
                    self.execution_turn = prepared_turn
                if self.auto_fold is not None:
                    self.fold_hand = reader.table_reader.hand if spot and reader.guard else None
                if code and code == self.current_code:
                    continue
                if player is not None:
                    player.cancel_countdown()
                self.current_code = code
                self.revision += 1
                self.pending = self.decision = None
                self.status = reader.status
                if spot:
                    self.status = "Rebet • Calculating your move"
                    self.pending = self.revision, spot, jpeg, time.monotonic()
                    self.change.notify_all()

