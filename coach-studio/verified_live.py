"""Publish Rebet cards only while the same visible hand is confirmed."""
import subprocess
import time
from io import BytesIO
from threading import Thread

from bridge import LIVE_SEARCH_MS, LocalServiceError, decide
from live import MAX_DECISION_PREVIEW_LAG, LiveCoach
from PIL import Image
from poker_turn import ScreenSpot, decide_multiway
from rebet import (
    SEATS,
    RebetFeed,
    board_cards,
    card_visibility,
    looks_like_rebet,
    seat_outline,
)

from insights import missing_reason, position, readiness, summary
from live_stats import (
    Calculator,
    TableFacts,
    calculate_batch,
    matches_table,
    multiway_state,
)
from precompute import Lookahead, identity
from rebet_faces import FaceReader
from wide_engine import WideEngine


class UnverifiedTurn(LocalServiceError):
    """A conflicting screen needs new evidence, not a retry of the same request."""


WORKER_ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
                 AttributeError, IndexError, OverflowError)


def _preview_turn(jpeg, count):
    """The newer preview can revoke a move, never authorize one."""
    try:
        with Image.open(BytesIO(jpeg)) as image:
            image.draft("RGB", (max(1, image.width // 4), max(1, image.height // 4)))
            return (image.mode == "RGB" and looks_like_rebet(image)
                    and seat_outline(image, SEATS[0]) and card_visibility(image, 0, SEATS[0])[0]
                    and board_cards(image) == count)
    except (OSError, ValueError, TypeError, IndexError):
        return False


def _legal_model_action(spot, result):
    """Check the chosen action as well as the list of moves the model returned."""
    street = {0: "preflop", 3: "flop", 4: "turn", 5: "river"}[spot.board_count]
    if (not isinstance(result, dict) or result.get("source") == "fallback"
            or result.get("street", street) != street):
        return False
    legal, move = result.get("legal"), result.get("action")
    if not isinstance(legal, dict) or not isinstance(move, dict):
        return False
    cost = spot.call_amount
    call = legal.get("call")
    if cost:
        if (not isinstance(call, dict) or call.get("added") != cost or legal.get("check")):
            return False
    elif cost != 0 or legal.get("check") is not True or call:
        return False
    verb = move.get("type")
    if verb == "check":
        return cost == 0 and move.get("added", 0) == 0
    if verb == "fold":
        return cost > 0 and legal.get("fold") is True and move.get("added", 0) == 0
    if verb == "call":
        return (cost > 0 and move.get("added") == cost and move.get("to") == call.get("to"))
    limits, target = legal.get("raise"), move.get("to")
    return (verb == "raise" and spot.visible_raise is True and isinstance(limits, dict)
            and type(target) is int and type(limits.get("min_to")) is int
            and type(limits.get("max_to")) is int and 0 < limits["min_to"] <= target <= limits["max_to"])


def solve_rebet(spot, hole, board, *, worker=None):
    """Use the same confirmed faces for display, inference and the archive."""
    if (len(hole) != 2 or spot.board_count not in (0, 3, 4, 5) or len(board) != spot.board_count
            or len(set(hole + board)) != 2 + len(board)):
        raise UnverifiedTurn("Waiting for a clear view of your cards and the board.")
    hole, board = list(hole), list(board)
    if spot.engine == "poker_calculations":
        if not matches_table(spot):
            raise UnverifiedTurn("The pot or call amount did not match the visible bets.")
        if worker is not None:
            try:
                moves, _ = calculate_batch([spot], hole, board, worker=worker)
            except WORKER_ERRORS:
                # A worker may exit at the idle boundary. Keep the original
                # independent solver available for that turn.
                pass
            else:
                if not moves[0]:
                    raise UnverifiedTurn("The calculation did not match the available moves.")
                return moves[0]
        state = multiway_state(spot, hole, board)
        result = decide_multiway(state, spot.call_amount, spot.visible_raise)
    else:
        if spot.alternatives:
            raise UnverifiedTurn("Waiting for a verified betting history.")
        result = decide({**spot.request, "hole_cards": hole, "board": board})
        if not _legal_model_action(spot, result):
            raise UnverifiedTurn("The betting history did not match the available moves.")
    return {**result, "screen_cards": (hole, board), "amount_scale": spot.amount_scale}


def solve_wide(spot, hole, board, *, engine, worker, prepared):
    """Use a matched forecast only as the independent fallback for this turn."""
    cards = tuple(hole) + tuple(board)
    if (len(hole) != 2 or len(board) != spot.board_count or spot.board_count not in (0, 3, 4, 5)
            or len(set(cards)) != len(cards) or not matches_table(spot)):
        raise UnverifiedTurn("Waiting for matching cards and wagers.")
    try:
        result, note = engine.advise(spot, hole, board)
        if result and _legal_model_action(spot, result):
            return {**result, "screen_cards": (list(hole), list(board)),
                    "amount_scale": spot.amount_scale}, False
        if result:
            note = "Strategy mismatch"
    except (*WORKER_ERRORS, RuntimeError):
        note = "Strategy unavailable"
    if (prepared is not None and prepared.get("source") == "poker_calculations"
            and tuple(map(tuple, prepared.get("screen_cards", ()))) == (tuple(hole), tuple(board))):
        backup, reused = prepared, True
    else:
        backup, reused = solve_rebet(spot, hole, board, worker=worker), False
    return ({**backup, "fallback_reason": note} if note else backup), reused


class VerifiedCoach(LiveCoach):
    RETRY_DELAYS = (.25, .75)
    IDLE_PREVIEW_LAG = MAX_DECISION_PREVIEW_LAG
    CHECKING_PREVIEW = "Rebet • Waiting for a clear table view"
    preview_turn = staticmethod(_preview_turn)

    def __init__(self, *args, **kwargs):
        self.faces = FaceReader()
        self.ahead = Lookahead()
        self.preparer = None
        self.odds_worker = None
        self.projected_moves = Calculator()
        self.live_moves = Calculator()
        self.wide_engine = WideEngine()
        super().__init__(*args, **kwargs)

    def close(self):
        super().close()
        self.wide_engine.close()
        self.projected_moves.close()
        self.live_moves.close()

    def watch(self, frames, review_image):
        """Resume on fresh video if a damaged frame ends the shared read loop."""
        while not self.stop.is_set():
            try:
                super().watch(frames, review_image)
            except WORKER_ERRORS:
                # Some decoders signal bad input with an index or type error.
                pass
            with self.change:
                if self.stop.is_set():
                    return
                failed = self.latest_frame
                self.clear_analysis("Unreadable video frame. Waiting for fresh video.")
                self.change.notify_all()
                self.change.wait_for(lambda failed=failed: self.stop.is_set() or (
                    self.latest_frame is not None and self.latest_frame is not failed))
            # No extra capture threads or reconnects. Rate-limit bad streams.
            review_image = None
            if self.stop.wait(.05):
                return

    def reset_hole_cards(self, hand=None):
        self.ahead.plan(None)
        super().reset_hole_cards(hand)
        self.candidate = None
        self.interrupted = None
        self.deal_pair = ()
        self.board_lock = ()
        self.board_conflict = False
        self.confirmed_board = ()
        self.rebet_active = False
        self.card_notice = ""
        self.turn_key = self.retry_at = None
        self.retries = 0
        self.facts = TableFacts()
        self.position = ""
        self.checks = ()
        self.odds_key = self.odds_pending = self.odds = None
        self.odds_retries = 0
        self.read_ms = self.solve_ms = None
        self.was_prepared = False
        self._preview_packet = self._preview_blocked_at = None

    def update_faces(self, key, observed, board, board_count):
        """Called with self.change held, once per analyzed frame."""
        before = self.hole_cards, self.confirmed_board, self.candidate and self.candidate[2], self.board_conflict
        if key is not self.hole_hand or not self.rebet_active:
            self.reset_hole_cards(key)
            self.rebet_active = True
        if len(set(observed)) != 2 or len(observed) != 2:
            observed = ()
        # A deal may append a turn or river, never replace a verified card.
        # Keep the lock through an unreadable frame but hide all advice.
        self.board_conflict = bool(self.board_lock and observed and (
            (board_count is not None and board_count < len(self.board_lock))
            or (board and board[:len(self.board_lock)] != self.board_lock)))
        if self.board_conflict:
            board = ()
        candidate = (observed, board, board_count)
        last = self.candidate
        self.candidate = candidate
        self.hole_cards = observed if last and observed and last[0] == observed else ()
        clear = (self.hole_cards and board_count in (0, 3, 4, 5) and len(board) == board_count
                 and len(set(observed + board)) == 2 + len(board))
        self.confirmed_board = board if clear and last == candidate else ()
        if self.confirmed_board:
            self.board_lock = self.confirmed_board
        if before != (self.hole_cards, self.confirmed_board, board_count, self.board_conflict):
            # A betting-state key alone does not include the cards. Force a
            # new solve even if the seats, wagers and board count are unchanged.
            self.current_code = ""
            self.decision = self.pending = None
            self.revision += 1

    def track_hole_cards(self, reader, hand, view, jpeg, now):
        if hand is not None or not isinstance(reader, RebetFeed):
            if self.rebet_active or (hand is None and not view):
                self.reset_hole_cards()
            super().track_hole_cards(reader, hand, view, jpeg, now)
            return

        if view and reader.history.seats:
            self.wide_engine.warm(len(reader.history.seats))
        hole, board = (), ()
        count = reader.activity_board[0]
        cached = getattr(reader, "frame_faces", None)
        reader.frame_faces = None
        if view and cached and cached[0] is jpeg and cached[1] == count:
            hole, board = cached[2:]
        elif view:
            try:
                with Image.open(BytesIO(jpeg)) as img:
                    hole = self.faces.holes(img)
                    if hole and count:
                        board = self.faces.board(img, count)
            except (OSError, ValueError):
                hole = board = ()
        returning = "come back into view" in self.status
        same_hand = reader.activity_hand is self.hole_hand and not returning
        if returning:
            self.candidate = None
        # A single unreadable frame still hides the move. A full, fresh match
        # to the previously verified pair and board can resume immediately.
        # Losing the seat, a new deal or even one contrary read cancels this.
        if same_hand and view and self.interrupted == (hole, board, count):
            self.candidate = self.interrupted
        self.interrupted = None
        if (same_hand and view and not hole and self.hole_cards and not self.card_notice
                and count == len(self.confirmed_board)):
            self.interrupted = (self.hole_cards, self.confirmed_board, count)
        self.update_faces(reader.activity_hand, hole, board, count)
        self.card_notice = ""
        if self.hole_cards and self.deal_pair and self.hole_cards != self.deal_pair:
            # The dealer marker may have been hidden during a hand change.
            # Discard the old bets and let the feed verify the next opening.
            reader.clear()
            self.update_faces(reader.activity_hand, (), (), None)
            self.card_notice = "Verifying a new hand"
        elif view and not hole:
            self.card_notice = "Waiting for a clear view of both cards"
        elif view and not self.hole_cards:
            self.card_notice = "Verifying your cards"
        elif self.board_conflict:
            self.card_notice = "Checking the board · Earlier cards changed. Waiting for a matching read."
        elif self.hole_cards and count != 0 and not self.confirmed_board:
            self.card_notice = "Verifying the board"
        if self.hole_cards:
            self.deal_pair = self.hole_cards
        self.read_ms = (time.monotonic() - self.analyzed_at) * 1000
        ready = bool(self.hole_cards and not self.card_notice)
        self.facts = getattr(reader, "facts", TableFacts()) if ready else TableFacts()
        self.position = position(reader.history.dealer, len(reader.history.seats)) if (
            self.facts.opponents and not self.facts.visible_only) else ""
        turn = (reader.activity_hand, identity(reader.spot), self.hole_cards, self.confirmed_board) if (
            ready and reader.spot) else None
        if self.turn_key != turn:
            self.turn_key, self.retry_at, self.retries = turn, None, 0
            self.current_code = ""
        elif turn and self.retry_at is not None and now >= self.retry_at:
            # Let the normal watch loop queue the current verified frame again.
            self.current_code = ""
            self.retry_at = None
        if ready and reader.history.seats:
            history = reader.history
            scope = (reader.activity_hand, reader.deal, history.seats, history.starts, history.dealer,
                     history.blinds, self.hole_cards, self.confirmed_board)
            self.ahead.plan(scope, getattr(reader, "scenarios", ()))
        elif self.interrupted is not None:
            # Keep completed work scoped to this hand through one bad frame.
            # No move or numbers are displayed until a fresh read matches.
            self.ahead.plan(self.ahead.scope)
        else:
            self.ahead.plan(None)
        if ready and hasattr(reader, "facts"):
            cards = (reader.activity_hand, self.hole_cards, self.confirmed_board)
            if cards != self.odds_key:
                self.odds_key = self.odds_pending = cards
                self.odds = None
                self.odds_retries = 0
                if self.odds_worker is None:
                    self.odds_worker = Thread(target=self.estimate, name="Rebet equity", daemon=True)
                    self.odds_worker.start()
                self.change.notify_all()
        elif self.odds_pending:
            self.odds_pending = self.odds_key = None
        if self.ahead.jobs:
            if self.preparer is None:
                self.preparer = Thread(target=self.prepare, name="Rebet lookahead", daemon=True)
                self.preparer.start()
            self.change.notify_all()
        self.checks = readiness(reader, self.hole_cards, self.confirmed_board, self.card_notice, self.ahead)
        if (self.current_activity is not None and not self.current_activity.get("decisions")
                and self.activity_hand is reader.activity_hand
                and getattr(reader, "my_turn", False)):
            self.current_activity["read_note"] = missing_reason(reader, self.card_notice)

    def estimate(self):
        """A single outstanding card set supersedes any older pending estimate."""
        while True:
            with self.change:
                self.change.wait_for(lambda: self.stop.is_set() or self.odds_pending)
                if self.stop.is_set():
                    return
                key, self.odds_pending = self.odds_pending, None
            try:
                _, stats = calculate_batch([], key[1], key[2], odds=True)
            except WORKER_ERRORS:
                stats = None
            with self.change:
                if key == self.odds_key and not self.stop.is_set():
                    self.odds = stats
                    # A prepared action may have arrived before its equity.
                    # Fill in only records with this exact hand and board.
                    if stats and self.current_activity and self.activity_hand is key[0]:
                        for entry in self.current_activity["decisions"]:
                            details = entry.get("metrics") or {}
                            faces = entry["result"].get("screen_cards") or ()
                            n = details.get("opponents")
                            if n and tuple(map(tuple, faces)) == key[1:]:
                                details.update(stats["byCount"][n-1])
                                details.update(outs=stats["outs"], engine=stats.get("engine", "reference"))
                    if stats is None and self.odds_retries < 1 and self.hole_cards == key[1]:
                        self.odds_retries += 1
                        self.odds_pending = key
                    self.change.notify_all()

    def prepare(self):
        """Run wide-table scenarios in one process, independent of odds and live solves."""
        while True:
            with self.change:
                self.change.wait_for(lambda: self.stop.is_set() or self.ahead.jobs)
                if self.stop.is_set():
                    return
                batch = [self.ahead.take()]
                hole, board = batch[0][-2:]
                wide = batch[0][2].engine == "poker_calculations"
                if wide:
                    while self.ahead.jobs and self.ahead.jobs[0][1].engine == "poker_calculations":
                        batch.append(self.ahead.take())
                spots = [item[2] for item in batch]
            try:
                if wide:
                    results, _ = calculate_batch(spots, hole, board, worker=self.projected_moves)
                else:
                    results = [solve_rebet(spots[0], hole, board)]
            except (LocalServiceError, *WORKER_ERRORS):
                results = [None] * len(batch)
            with self.change:
                if self.stop.is_set():
                    return
                for (cache, key, *_), result in zip(batch, results):
                    self.ahead.finish(cache, key, result)
                self.change.notify_all()

    def snapshot(self):
        with self.change:
            frame, decision, status, hole = super().snapshot()
            if self.rebet_active:
                lag = time.monotonic() - self.analyzed_at
                # A quiet tab can update less often than an active turn. Only
                # passive reads may use the longer interval. Check the stored
                # decision too, since the base snapshot may already suppress it.
                active = self.decision or self.pending or self.turn_key or self.facts.call is not None
                if lag > (MAX_DECISION_PREVIEW_LAG if active else self.IDLE_PREVIEW_LAG):
                    return frame, None, self.CHECKING_PREVIEW, ()
                if "come back into view" in status:
                    return frame, None, "Rebet • Waiting for a clear table view", ()
                if self.card_notice:
                    return frame, None, "Rebet • " + self.card_notice, hole
                if decision and tuple(map(tuple, decision.get("screen_cards", ()))) != (hole, self.confirmed_board):
                    return frame, None, "Rebet • Verifying your cards", ()
                # OCR trails the preview. Hide an old move as soon as the
                # highlight, cards or street change, until OCR catches up.
                packet = self.latest_frame
                if decision and packet and packet[2] > self.analyzed_at:
                    if packet is not self._preview_packet:
                        self._preview_packet = packet
                        if not self.preview_turn(packet[0], len(self.confirmed_board)):
                            self._preview_blocked_at = packet[2]
                    if self._preview_blocked_at and self.analyzed_at < self._preview_blocked_at:
                        return frame, None, self.CHECKING_PREVIEW, ()
                if status == "Rebet • Following visible actions" and self.ahead.wanted:
                    n = sum(k in self.ahead.results for k in self.ahead.wanted)
                    if n:
                        ready = "1 scenario ready" if n == 1 else f"{n} scenarios ready"
                        status = f"Rebet • Waiting for your turn · {ready}. Checking the next action."
                    elif self.ahead.jobs or self.ahead.active in self.ahead.wanted:
                        status = "Rebet • Waiting for your turn · Calculating possible moves."
                if "reading cards and getting a move" in status:
                    status = "Rebet • Calculating your move"
            return frame, decision, status, hole

    def _wait_for_projection(self, spot, revision):
        """Reuse an in-flight search when the projected turn becomes real."""
        active = self.ahead.active
        if spot.engine != "sharingan" or active is None or active != identity(spot):
            return
        # Waiting releases the lock. The reader can revoke this turn at any
        # point. The lookup below also verifies the deal and both sets of cards.
        cache = self.ahead.results
        self.change.wait_for(
            lambda: (self.stop.is_set() or revision != self.revision
                     or self.ahead.results is not cache or self.ahead.active != active),
            timeout=LIVE_SEARCH_MS / 1000,
        )

    def solve(self):
        """A late read must never put faces from a prior frame back in the UI."""
        while not self.stop.is_set():
            with self.change:
                self.change.wait_for(lambda: self.stop.is_set() or self.pending or self.pending_hole)
                if self.stop.is_set():
                    return
                key = self.hole_hand
                job, self.pending = self.pending, None
                prepared = None
                if job is None:
                    jpeg, view = self.pending_hole
                    self.pending_hole = None
                    self.hole_retry_at = float("inf")
                else:
                    hole, board = self.hole_cards, self.confirmed_board
                    if isinstance(job[1], ScreenSpot) and job[1].table == "rebet":
                        if not hole or self.card_notice:
                            self.status = "Rebet • Waiting for a clear view of your cards"
                            continue
                        self._wait_for_projection(job[1], job[0])
                        if self.stop.is_set():
                            return
                        if (job[0] != self.revision or key is not self.hole_hand
                                or hole != self.hole_cards or board != self.confirmed_board
                                or self.card_notice):
                            continue
                        prepared = self.ahead.lookup(job[1], key, hole, board)
            if job is None:
                self.read_hole_cards(key, jpeg, view)
                continue
            rev, spot, jpeg, captured = job
            screen = isinstance(spot, ScreenSpot)
            rebet = screen and spot.table == "rebet"
            retryable = False
            try:
                if rebet and spot.engine == "poker_calculations":
                    result, reused = solve_wide(spot, hole, board, engine=self.wide_engine,
                                                worker=self.live_moves, prepared=prepared)
                    if not reused:
                        prepared = None
                elif prepared is not None:
                    result = prepared
                elif rebet:
                    result = solve_rebet(spot, hole, board)
                elif screen:
                    result = spot.solve(jpeg)
                else:
                    result = {**self.infer(spot), "hole_cards": spot["hole_cards"]}
                status = f"Live decision • {(time.monotonic()-captured)*1000:.0f} ms after reading the hand"
                if prepared is not None:
                    status = "Live decision • Prepared in advance and matched to your turn"
            except (LocalServiceError, *WORKER_ERRORS) as exc:
                result = None
                reason = str(exc) if isinstance(exc, LocalServiceError) else "The local calculation failed."
                status = ("Rebet • Your turn · " if rebet else "") + reason
                retryable = rebet and not isinstance(exc, (UnverifiedTurn, ValueError))
            with self.change:
                if self.stop.is_set():
                    return
                if rev != self.revision or (screen and key is not self.hole_hand):
                    continue
                if rebet and (hole != self.hole_cards or board != self.confirmed_board):
                    continue
                if retryable and self.turn_key and self.retries < len(self.RETRY_DELAYS):
                    self.retry_at = time.monotonic() + self.RETRY_DELAYS[self.retries]
                    self.retries += 1
                    status = f"Rebet • Your turn · Retrying calculation ({self.retries}/{len(self.RETRY_DELAYS)})"
                elif rebet and not result and self.current_activity is not None:
                    self.current_activity["read_note"] = "The solver could not verify a legal move on this turn."
                self.solve_ms = (time.monotonic() - captured) * 1000
                self.was_prepared = prepared is not None
                self.decision, self.status = result, status
                self.change.notify_all()
                if not (result and screen):
                    continue
                self.hole_cards = tuple(result["screen_cards"][0])
                self.pending_hole = None
                if self.current_activity is not None:
                    saved = {k: v for k, v in result.items() if k not in ("request_id", "timing")}
                    entry = {"request": spot.request, "alternatives": spot.alternatives, "result": saved}
                    entries = self.current_activity["decisions"]
                    if not any(all(old.get(k) == v for k, v in entry.items()) for old in entries):
                        if rebet:
                            entry["metrics"] = summary(self.facts, self.odds, self.position)
                            if spot.engine == "poker_calculations":
                                entry["raise_visible"] = spot.visible_raise
                            self.current_activity.pop("read_note", None)
                        entries.append(entry)
