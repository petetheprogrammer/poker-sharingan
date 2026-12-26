"""Rebet can show an explicit fold even when there is nothing to call."""

from dataclasses import replace
from types import SimpleNamespace

from poker_history import STREETS, BettingHistory, BettingRound, next_pending


class _FoldReplay(BettingRound):
    """Used only inside the matcher, which requests folds from the observed set."""

    def apply(self, target, *, fold=False):
        seat = self.actor
        if (not fold or seat is None or target != self.current[seat]
                or target != max(self.current)):
            return super().apply(target, fold=fold)
        folded = self.folded | {seat}
        pending = self.pending - {seat} if len(self.current) - len(folded) > 1 else frozenset()
        move = {"seat": seat, "type": "fold", "free": True}
        return replace(self, folded=folded, pending=pending,
                       actor=next_pending(seat, pending, len(self.current)),
                       actions=self.actions + (move,))

    def with_late_badges(self, folded):
        # Rebet can move the highlight a frame before showing FOLD. Before
        # anyone bets, the trailing actions of players no longer pending are
        # this street's checks. Never rewrite earlier streets or paid actions.
        if not self.board_count or max(self.current):
            return self
        checked = self.active_seats() - self.pending
        late = checked & folded
        if not late or len(self.current) - len(self.folded | late) < 2:
            return self
        tail = self.actions[-len(checked):]
        if any(m["type"] != "check" for m in tail) or {m["seat"] for m in tail} != checked:
            return self
        moves = tuple({"seat": m["seat"], "type": "fold", "free": True}
                      if m["seat"] in late else m for m in tail)
        return replace(self, folded=self.folded | late, actions=self.actions[:-len(tail)] + moves)


class RebetHistory(BettingHistory):
    """Keep plain rounds outside observe so a hidden avatar cannot imply a free fold."""

    def __init__(self):
        super().__init__(allow_all_in=True)
        self.fold_street = {}

    def observe(self, sample):
        previous = self.round
        if not previous or not sample or not sample.get("folded") or sample["folded"] <= previous.folded:
            return super().observe(sample)
        state = previous
        if sample["board_count"] != state.board_count:
            state = self._next_street(sample)
            if state is None:
                return None
        self.round = _FoldReplay(**vars(state)).with_late_badges(sample["folded"])
        try:
            matched = super().observe(sample)
        finally:
            self.round = previous
        if matched is not None:
            self.round = BettingRound(**vars(matched))
            return self.round
        return None

    def _next_street(self, sample):
        """A fold can already be visible in the first readable frame of a street."""
        state = self.round
        street = sample["board_count"]
        if street not in STREETS or STREETS.index(street) != STREETS.index(state.board_count) + 1:
            return None
        if tuple(sample["positions"]) != self.seats:
            return None
        end = tuple(start - left - bet for start, left, bet in
                    zip(self.starts, sample["remaining"], sample["commitments"]))
        if sum(end) != sample["collected"]:
            return None
        wanted = tuple(total - prior for total, prior in zip(end, state.before))
        # A badge seen before the board changed belongs to the closing round,
        # even if no new player was highlighted between that fold and the deal.
        closing = state.folded | {i for i in sample["folded"]
                                  if self.fold_street.get(i) == state.board_count
                                  or wanted[i] < min(max(wanted), state.limits[i])}
        closed = _FoldReplay(**vars(state)).match(wanted, None, closing)
        if closed is None:
            return None
        limits = tuple(start - spent for start, spent in zip(self.starts, end))
        pending = frozenset(i for i, left in enumerate(limits) if left > 0) - closed.folded
        if len(pending) < 2:
            return None
        return BettingRound(street, end, (0,) * len(end), pending,
                            next_pending(self.dealer, pending, len(end)), self.blinds[1],
                            closed.actions, closed.folded, limits)


def call_payments(state, previous):
    """Yield (street, seat, total, added) for calls in the verified replay."""
    if not state:
        return
    street = state.board_count
    moves = state.actions
    paid = [0] * len(state.current)
    limits = state.limits
    if previous and previous.board_count != street:
        # The next board can be the first confirmation of a closing call.
        # Any new-street calls must come after its opening bet.
        street = previous.board_count
        paid = list(previous.current)
        limits = previous.limits
        moves = moves[len(previous.actions):]
    elif street:
        if not any(state.current):
            return
        # Actions span the entire hand. A checked street has no calls.
        start = next((i for i in reversed(range(len(moves))) if moves[i]["type"] == "bet"), None)
        if start is None:
            return
        moves = moves[start:]
    for move in moves:
        seat, kind = move["seat"], move["type"]
        if kind == "bet":
            street = state.board_count
            paid = [0] * len(state.current)
            limits = state.limits
        if kind == "call":
            target = max(paid)
            if limits:
                target = min(target, limits[seat])
            if target > paid[seat]:
                yield street, seat, target, target - paid[seat]
                paid[seat] = target
        elif "to" in move:
            paid[seat] = move["to"]


def project_fold(state):
    """An isolated hypothesis. Only the live matcher may confirm the fold."""
    folded = _FoldReplay(**vars(state)).apply(state.current[state.actor], fold=True)
    return BettingRound(**vars(folded)) if folded else None


def skipped_folds(feed, table):
    """Return a proof for consecutive skipped turns with unchanged chip counts.

    Only seats facing a positive price can be inferred. A check, an all-in,
    a missing balance or a change of street makes the sequence ambiguous.
    """
    history = feed.history
    state = history.round
    positions = history.seats
    if (not state or not state.limits or state.actor in (0, None)
            or not table.hero_turn or table.acting != 0 or table.call_amount is None
            or table.dealer not in (None, positions[history.dealer])
            or state.board_count != table.board_count or 0 in feed.folds
            or not table.seats[0].cards_visible or 0 not in state.pending
            or (table.pot != sum(state.before) if state.board_count
                else table.pot not in (0, sum(history.blinds)))):
        return None
    seen = {s.position: s for s in table.seats}
    for index, pos in enumerate(positions):
        seat = seen.get(pos)
        if not seat and index in state.folded:
            continue
        if (not seat or seat.stack != state.limits[index] - state.current[index]
                or seat.wager != state.current[index]):
            return None
    if min(seen[0].stack, max(state.current) - state.current[0]) != table.call_amount:
        return None
    probe = state
    skipped = set()
    while probe.actor not in (None, 0):
        i = probe.actor
        pos = positions[i]
        seat = seen[pos]
        if pos not in feed.folds and (
                seat.cards_visible or seat.away or seat.waiting or seat.move or not seat.stack):
            return None
        skipped.add(pos)
        probe = probe.apply(probe.current[i], fold=True)
        if probe is None:
            return None
    observed = feed.folds.intersection(positions)
    if (probe.actor != 0 or len(skipped) < 2 or not skipped - observed
            or not observed <= {positions[i] for i in probe.folded}):
        return None
    return (feed.activity_hand, state, tuple(sorted(skipped)), table.call_amount, table.pot)


def has_free_fold(state):
    return state is not None and any(move.get("free") for move in state.actions)


def wager_actions(history):
    """Return the verified street, seat, total and label for each paid action."""
    final = history.round
    if final is None:
        return ()
    small, big = history.blinds
    count = len(history.seats)
    sb = history.dealer if count == 2 else (history.dealer + 1) % count
    bb = (sb + 1) % count
    posts = tuple(small if i == sb else big if i == bb else 0 for i in range(count))
    pending = frozenset(i for i, stack in enumerate(history.starts) if stack > posts[i])
    state = _FoldReplay(0, (0,) * count, posts, pending, next_pending(bb, pending, count),
                        big, final.actions[:2], limits=history.starts)
    payments = []
    for move in final.actions[2:]:
        if state.actor is None:
            index = STREETS.index(state.board_count) + 1
            if index >= len(STREETS) or STREETS[index] > final.board_count:
                return ()
            spent = tuple(a + b for a, b in zip(state.before, state.current))
            limits = tuple(start - paid for start, paid in zip(history.starts, spent))
            pending = frozenset(i for i, left in enumerate(limits) if left > 0) - state.folded
            state = _FoldReplay(STREETS[index], spent, (0,) * count, pending,
                                next_pending(history.dealer, pending, count), big,
                                state.actions, state.folded, limits)
        seat, kind = move["seat"], move["type"]
        if state.actor != seat:
            return ()
        paid = state.current[seat]
        if kind == "call":
            target = min(max(state.current), state.limits[seat])
        else:
            target = move.get("to", paid)
        next_round = state.apply(target, fold=kind == "fold")
        if next_round is None or next_round.actions[-1] != move:
            return ()
        if kind in ("bet", "raise", "call"):
            payments.append((state.board_count, seat, target, kind, target - paid))
        state = next_round
    return tuple(payments)


def verified_spot(feed, spot, visible_raise, *, sharingan_only=False):
    state = feed.history.round
    free_fold = has_free_fold(state)
    if sharingan_only and (spot.engine != "sharingan" or free_fold):
        return None
    # An All In button can mean a short call. It cannot reopen betting
    # after an incomplete raise or when nobody else can put more chips in.
    if state and (0 in state.raise_locked or not state.active_seats() - {0}
                  or (state.limits and state.limits[0] - state.current[0] <= spot.call_amount)):
        visible_raise = False
    if spot.engine == "sharingan" and free_fold:
        # Sharingan-2 interprets a zero-cost fold as a check. Use the local
        # state-based engine for this hand, retaining the player's earlier chips.
        seats = [SimpleNamespace(stack=limit - bet) for limit, bet in zip(state.limits, state.current)]
        spot = replace(spot, engine="poker_calculations", request=feed.multiway_state(seats, state))
    elif (spot.engine == "poker_calculations" and state and not free_fold
          and len(feed.history.seats) in (7, 8) and state.actor == 0
          and state.board_count == spot.board_count and len(state.actions) >= 2
          and state.actions[0].get("type") == "post_sb" and state.actions[1].get("type") == "post_bb"):
        # Keep the evidence in the immutable turn key, even for lookahead.
        # Recovery from a current-street snapshot has no full betting line.
        spot = replace(spot, request={**spot.request, "stackStart": list(feed.history.starts),
                       "actionHistory": [dict(m) for m in state.actions]})
    return replace(spot, visible_raise=visible_raise)
