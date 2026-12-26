"""Use Rebet's fixed bottom-left player position independently of label OCR."""
import re
from dataclasses import dataclass, replace

import rebet

from live_stats import TableFacts, table_facts
from precompute import forecasts
from rebet_betting import RebetHistory, call_payments, has_free_fold, skipped_folds, verified_spot
from rebet_faces import FaceReader
from rebet_recovery import in_progress, obscured_post, replay, visible_price


def _lines(rows):
    return [rebet.TextLine(row["text"].strip(), *row["bounds"])
            for row in rows if isinstance(row.get("text"), str) and len(row.get("bounds", ())) == 4]


def _read_table(image, rows, name):
    table = rebet.read_table(image, rows, name)
    if table is None:
        return table
    # read_table returns a table only if seat 0 exists and an opponent is present.
    # The seat's position establishes who we are. A turn still needs the highlight
    # and the actual controls. Never infer a stack, call amount or player count.
    hero = table.seats[0]
    turn = (table.acting == 0 and hero.dealt and hero.move != "fold"
            and not hero.away and not hero.waiting)
    lines = _lines(rows) if turn else ()
    call = rebet.available_call(lines) if turn else None
    can_raise = None
    if call is not None:
        can_raise = bool(re.search(r"\b(?:RAISE|BET|ALL[ -]IN)\b", rebet.turn_controls(lines)))
    return replace(table, hero_verified=True, hero_turn=turn, call_amount=call,
                   visible_raise=can_raise)


def _missing_blind(table):
    """One undetected post at a full, untouched eight-seat opening."""
    if (table is None or table.board_count != 0 or not table.hero_verified
            or table.pot not in rebet.KNOWN_BLINDS or table.dealer not in range(8)
            or table.acting != (table.dealer + 3) % 8
            or tuple(s.position for s in table.seats) != tuple(range(8))
            or table.hero_turn != (table.acting == 0)):
        return None
    small, big = rebet.KNOWN_BLINDS[table.pot]
    expected = {(table.dealer + 1) % 8: small, (table.dealer + 2) % 8: big}
    missing = None
    for s in table.seats:
        if (not s.dealt or not s.cards_visible or s.cards_dimmed or s.away or s.waiting
                or s.move or s.move_amount is not None or s.stack is None or s.stack <= 0
                or s.acting != (s.position == table.acting)):
            return None
        post = expected.get(s.position, 0)
        if s.wager != post:
            if missing is not None or s.wager != 0 or not post:
                return None
            missing = s.position, post
    if table.hero_turn and table.call_amount != min(big, table.seats[0].stack):
        return None
    return missing


def _conflicting_payment(history, table):
    """Detect chips arriving a frame before or after their stack changes."""
    state = history.round
    if state is None or state.board_count != table.board_count:
        return None
    for s in table.seats:
        if s.stack is None or s.position not in history.seats:
            continue
        i = history.seats.index(s.position)
        paid = history.starts[i] - state.before[i] - s.stack
        # An obscured chip can be recovered from a stack delta. A different
        # positive amount is contrary evidence and must survive verification.
        if paid < state.current[i] or (s.wager and s.wager != paid):
            return s, paid
        if (s.move in ("raise", "bet", "call", "all in") and s.move_amount is not None
                and (s.move_amount > paid or (paid > state.current[i] and s.move_amount not in (
                    paid, paid - state.current[i], paid - max(state.current))))):
            return s, paid
        if paid > state.current[i] and (s.move == "check" or (
                s.move in ("raise", "bet") and paid <= max(state.current))):
            return s, paid
    return None


def _matched_turn(feed, table):
    """A legal replay must actually have reached the highlighted seat."""
    history = feed.history
    state = history.round
    if (state is None or state.actor != 0 or state.board_count != table.board_count
            or 0 not in state.pending or not table.hero_verified or not table.hero_turn
            or table.acting != 0 or not table.seats[0].cards_visible
            or table.seats[0].away or table.seats[0].waiting or table.seats[0].cards_dimmed
            or sum(s.acting for s in table.seats) != 1 or not table.seats[0].acting):
        return False
    visible = {s.position: s for s in table.seats}
    for i, pos in enumerate(history.seats):
        if (pos in feed.folds) != (i in state.folded):
            return False
        s = visible.get(pos)
        if s is None and i in state.folded:
            continue
        if (not s or s.stack != state.limits[i] - state.current[i]
                or (s.wager and s.wager != state.current[i])
                or (i not in state.folded and not s.dealt and s.stack)):
            return False
    return table.call_amount == min(table.seats[0].stack, max(state.current) - state.current[0])


@dataclass(frozen=True)
class CardsOnly:
    board_count: int | None
    visible: bool
    status: str


def _cards_only(image, rows):
    hero = rebet.SEATS[0]
    avatar = rebet.inside(_lines(rows), hero.x, hero.avatar_y, .095, .023)
    markers = {line.text.casefold().rstrip(".…") for line in avatar}
    visible, _ = rebet.card_visibility(image, 0, hero)
    if "fold" in markers:
        status = "Hand folded · Watching for the next deal."
    elif markers & rebet.INACTIVE:
        status = "Sitting out"
    elif "waiting" in markers:
        status = "Waiting to be dealt in"
    elif visible:
        return CardsOnly(rebet.board_cards(image), True,
                         "Reading the table · Waiting for chip counts before showing advice.")
    else:
        status = "Waiting for cards · Watching the bottom-left seat."
    return CardsOnly(None, False, status)


class BottomLeftFeed(rebet.RebetFeed):
    """Used only after the live reader identifies the Rebet portrait layout."""

    _blind_conflict = False
    sharingan_only = False

    def label(self, position):
        return "You" if position == 0 else super().label(position)

    def clear(self):
        super().clear()
        self.history = RebetHistory()
        self._post_candidate = None
        self._replay = None
        self._recovered_post = None
        self._payment_conflict = False
        self._turn_conflict = False
        self.visible_candidate = None
        self.fold_candidate = None
        self.frame_faces = None
        self.my_turn = False
        self.scenarios = ()
        self.facts = TableFacts()
        self.status = "Rebet • Watching the bottom-left seat"

    async def read_frame(self, jpeg, image):
        self.frame_faces = None
        self._blind_conflict = False
        rows = await self.ocr(jpeg)
        table = _read_table(image, rows, self.hero_name)
        bounds, folds = rebet.needs_reread(table, image, self.folds)
        opening = (table is not None and table.board_count == 0
                   and (not self.history.seats or self.street != 0 or self.dealer != table.dealer))
        missing = _missing_blind(table) or (obscured_post(table) if opening else None)
        conflict = _conflicting_payment(self.history, table) if table and not opening else None
        if conflict:
            seat, paid = conflict
            if paid > 0 and seat.wager and seat.wager != paid:
                layout = rebet.SEATS[seat.position]
                x, y = layout.wager_x, layout.wager_y
                bounds.append((x - .052, y - .018, x + .052, y + .018))
            else:
                conflict = None
        if missing and opening:
            layout = rebet.SEATS[missing[0]]
            x, y = layout.wager_x, layout.wager_y
            bounds.append((x - .052, y - .018, x + .052, y + .018))
        if bounds or folds:
            extra = await rebet.reread_regions(image, bounds, self.ocr, fold_labels=folds)
            if extra:
                rows = rows + extra
                table = _read_table(image, rows, self.hero_name)
                if conflict and table:
                    # Merging two different amounts makes the OCR reader
                    # report a blank. Accept a correction only if the zoom
                    # independently agrees with the verified stack delta.
                    seat, paid = conflict
                    layout = rebet.SEATS[seat.position]
                    labels = rebet.inside(_lines(extra), layout.wager_x, layout.wager_y, .052, .018)
                    amounts = {rebet.amount(line.text) for line in labels} - {None}
                    value = paid if amounts == {paid} else seat.wager
                    table = self._with_wager(table, (seat.position, value))
        missing = missing or _missing_blind(table) or (obscured_post(table) if opening else None)
        if missing:
            # Zero can mean "no chip found", an actual 0.00, or conflicting
            # labels. Only recover the first case, even after the crop pass.
            layout = rebet.SEATS[missing[0]]
            labels = rebet.inside(_lines(rows), layout.wager_x, layout.wager_y, .052, .018)
            self._blind_conflict = any(rebet.amount(line.text) not in (None, missing[1]) for line in labels)
        if table and not self.history.seats and in_progress(table):
            lines = _lines(rows)
            for seat in table.seats:
                if seat.wager is None:
                    layout = rebet.SEATS[seat.position]
                    labels = rebet.inside(lines, layout.wager_x, layout.wager_y, .052, .018)
                    if any(rebet.amount(line.text) is not None for line in labels):
                        self._blind_conflict = True
        if table is None:
            table = _cards_only(image, rows)
        # Read the already decoded frame on the reader thread. Avoid decoding
        # the entire phone a second time under the UI's condition lock.
        visible = table.visible if isinstance(table, CardsOnly) else table.seats[0].cards_visible
        if visible:
            if not hasattr(self, "_faces"):
                self._faces = FaceReader()
            try:
                hole = self._faces.holes(image)
                board = self._faces.board(image, table.board_count) if hole and table.board_count else ()
                self.frame_faces = jpeg, table.board_count, hole, board
            except (OSError, ValueError):
                pass
        return table

    def visible_count(self, table):
        """Show repeated visible odds without authorizing a move or a solve."""
        if (not self.hole_view or table.board_count is None or self.awaiting_deal
                or table.acting is None or len(table.seats) < 2):
            return None
        active = set()
        for s in table.seats:
            if s.position in self.folds or s.away or s.waiting:
                continue
            if not s.cards_visible or s.cards_dimmed:
                return None
            active.add(s.position)
        if (0 not in active or table.acting not in active or not 2 <= len(active) <= 8
                or not self.seen_dealt - self.folds <= active
                or not set(self.history.seats) - self.folds <= active):
            return None
        price = visible_price(table, active, self.folds) if not self.history.seats else None
        return table.board_count, frozenset(active), price

    def confirm_deal(self, table):
        previous, self._post_candidate = self._post_candidate, None
        earlier, self._replay = self._replay, None
        if self._blind_conflict:
            return
        if in_progress(table):
            if self.pending_deal:
                # A genuine early read takes precedence over reconstruction.
                self.track_pending_deal(table, repeated=False)
                if self.history.seats:
                    return
            recovered = replay(self, table)
            if recovered:
                if earlier and earlier.key == recovered.key:
                    self.start_hand(recovered.opening, verified=recovered.history)
                    self._recovered_post = recovered.post
                    self.seen_dealt.update(self.history.seats)
                    for i in self.history.round.folded:
                        pos = self.history.seats[i]
                        self.folds.add(pos)
                        self.last_moves[pos] = "fold"
                        self.add_event(self.label(pos), "Folded")
                    self.add_event("Preflop", "Caught up from the table")
                else:
                    self._replay = recovered
            return
        missing = _missing_blind(table)
        if (missing and not self.pending_deal and not self.folds and not self.last_moves
                and all(table.seats[i].wager == paid for i, paid in self.last_wagers.items())):
            self._post_candidate = (table.dealer, table.pot, missing,
                                    tuple((s.stack, s.wager) for s in table.seats))
            if previous == self._post_candidate:
                corrected = self._with_wager(table, missing)
                opening = rebet.opening_blinds(corrected, self.seen_dealt)
                if opening and self.seen_dealt == set(range(8)):
                    self.start_hand(opening)
                    self._recovered_post = missing
            return
        super().confirm_deal(table)
        # The shared reader can verify the blinds from a provisional history.
        if self.pending_deal and not isinstance(self.pending_deal[1], RebetHistory):
            opening, _ = self.pending_deal
            history = RebetHistory()
            history.start(rebet.opening_sample(opening))
            self.pending_deal = opening, history

    @staticmethod
    def _with_wager(table, wager):
        pos, amount = wager
        return replace(table, seats=tuple(replace(s, wager=amount) if s.position == pos else s
                                          for s in table.seats))

    def verify_wagers(self, table):
        self._payment_conflict = _conflicting_payment(self.history, table) is not None
        if self._payment_conflict:
            return table
        table = super().verify_wagers(table)
        if (self._recovered_post and table.board_count == 0 and not self._blind_conflict
                and table.pot == sum(self.history.blinds)
                and table.dealer in (None, self.history.seats[self.history.dealer])):
            pos, amount = self._recovered_post
            # Keep lookahead in sync only while this exact post remains in place.
            if any(s.position == pos and s.wager == 0 and s.stack == self.history.starts[pos] - amount
                   for s in table.seats):
                return self._with_wager(table, self._recovered_post)
        return table

    def read_actions(self, table):
        if not self._payment_conflict and not self._blind_conflict:
            super().read_actions(table)

    def activity(self, table):
        rows = super().activity(table)
        if self.sharingan_only:
            return tuple((name, value) for name, value in rows
                         if name != "Engine" or value.startswith("SHARINGAN-2"))
        if not has_free_fold(self.history.round):
            return rows
        return tuple((name, value.replace("SHARINGAN-2", "Poker-Calculations")
                      if name == "Engine" else value) for name, value in rows)

    def _label_calls(self, previous):
        # A chip pile is a street total. Only change the matching observation
        # once the legal replay identifies a call, including late catch-up.
        if not any(move.startswith("Committed ") for _, _, move in self.street_events):
            return
        labels = [self.label(pos) for pos in self.history.seats]
        calls = {}
        for street, seat, total, added in call_payments(self.history.round, previous):
            name = labels[seat]
            if labels.count(name) == 1:
                calls[street, name, f"Committed {rebet.show_amount(total)}"] = f"Called {rebet.show_amount(added)}"
        if calls:
            for i, event in enumerate(self.street_events):
                if event in calls:
                    self.street_events[i] = (*event[:2], calls[event])

    def track(self, table, jpeg):
        if self._blind_conflict or self._payment_conflict:
            # An opening can be verified before a conflicting label appears.
            # Wait for a clean frame before proposing or preparing a move.
            self.fold_candidate = None
            return
        proof = skipped_folds(self, table)
        if proof and proof != self.fold_candidate:
            self.fold_candidate = proof
            return
        if proof:
            for pos in proof[2]:
                if pos not in self.folds:
                    self.folds.add(pos)
                    self.last_moves[pos] = "fold"
                    self.add_event(self.label(pos), "Folded (inferred)")
        self.fold_candidate = None
        if table.board_count is not None:
            for index, pos in enumerate(self.history.seats):
                if pos in self.folds:
                    self.history.fold_street.setdefault(index, table.board_count)
        previous = self.history.round
        super().track(table, jpeg)
        if self.spot and not _matched_turn(self, table):
            # The wide-table fallback can price a snapshot without reconciling
            # intervening actions. Never authorize a move from that alone.
            self.spot = self.decision_frame = None
            self._turn_conflict = True
            return
        self._label_calls(previous)
        if len(set(self.history.seats) - self.folds) < 2:
            self.spot = self.decision_frame = None
            return
        if self.spot:
            self.spot = verified_spot(self, self.spot, table.visible_raise, sharingan_only=self.sharingan_only)
            if not self.spot:
                self.decision_frame = None
        elif not table.hero_turn and not self.awaiting_deal and 0 not in self.folds:
            self.scenarios = tuple(sorted(forecasts(self, table, sharingan_only=self.sharingan_only),
                                          key=lambda s: s.engine != "sharingan"))
        self.facts = table_facts(self, table)

    def observe_table(self, table, jpeg):
        previous, self.visible_candidate = self.visible_candidate, None
        self._payment_conflict = self._turn_conflict = False
        if (self._replay and isinstance(table, rebet.Table) and table.board_count == 3
                and table.dealer == self.dealer and not self.pending_deal):
            # One late preflop frame followed immediately by the flop. The
            # ordinary provisional tracker must reconcile the collected pot,
            # stacks and new action before promoting it to a real history.
            self.pending_deal = self._replay.opening, self._replay.history
        if (not isinstance(table, rebet.Table) or table.board_count != 0
                or table.acting is None or table.pot is None or self.history.seats):
            self._post_candidate = None
            self._replay = None
        self.my_turn = False
        self.scenarios = ()
        self.facts = TableFacts()
        if isinstance(table, CardsOnly):
            self.fold_candidate = None
            # Missing labels do not move the seat. Discard the last turn and
            # pass only current visible cards to the two-frame verifier.
            super().observe_table(None, jpeg)
            self.status = "Rebet • " + table.status
            if table.visible and 0 in self.folds:
                self.status = "Rebet • Hand folded · Watching for the next deal."
            elif table.visible and not self.awaiting_deal:
                self.hole_view = rebet.HOLE_BOUNDS, rebet.HOLE_QUADS
                count = table.board_count
                self.activity_board = count, rebet.community_bounds(count)
            return None
        actions = super().observe_table(table, jpeg)
        if table is None or not table.hero_turn or not self.seen_dealt <= set(self.history.seats):
            self.fold_candidate = None
        if table is not None:
            self.my_turn = table.hero_turn and 0 not in self.folds
            if self.facts.opponents is None and not self.spot:
                self.visible_candidate = self.visible_count(table)
                if self.visible_candidate and previous == self.visible_candidate:
                    pot, call = previous[2][:2] if previous[2] else (None, None)
                    self.facts = TableFacts(len(previous[1]) - 1, pot, call, visible_only=True)
        if table is None:
            self.status = "Rebet • Waiting for a clear table view"
        elif 0 in self.folds and not self.hole_view:
            self.status = "Rebet • Hand folded · Watching for the next deal."
        elif self.history.seats and len(set(self.history.seats) - self.folds) < 2:
            self.hole_view = None
            self.status = "Rebet • Hand over · Watching for the next deal."
        elif self._payment_conflict:
            self.status = "Rebet • Checking the chips · A bet and a stack disagree. Reading them again."
        elif self._turn_conflict:
            self.status = "Rebet • Confirming action · Waiting for the last bet or fold to match your turn."
        elif self.fold_candidate and table.hero_turn:
            self.status = "Rebet • Checking folds · Confirming chip counts on the next frame."
        elif table.seats[0].stack is None and self.hole_view:
            self.status = "Rebet • Reading your chip count · Watching the bottom-left seat."
        elif self._replay and not self.history.seats:
            self.status = "Rebet • Catching up · Confirming the bets and folds on the next frame."
        elif self.facts.visible_only and self.facts.call is not None:
            self.status = "Rebet • Live odds · Current bets confirmed. Earlier bets are unknown."
        elif self.my_turn and not self.history.seats and table.call_amount is not None:
            if table.dealer is None:
                self.status = "Rebet • Reading the button · Looking for the dealer to confirm action order."
            else:
                self.status = "Rebet • Reading the bets · Matching the chips and folds to your turn."
        return actions
