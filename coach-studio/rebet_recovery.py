"""Reconstruct an in-progress Rebet hand from visible chips and turn order."""

import re
from dataclasses import dataclass, replace

import rebet
from poker_history import next_pending

from rebet_betting import RebetHistory


def parse_blinds(small, big):
    """Parse the two user-entered currency amounts into exact integer cents."""
    result = []
    for value in (small, big):
        match = re.fullmatch(r"\$?([0-9]{0,6})(?:\.([0-9]{1,2}))?", value.strip())
        if not match or not any(match.groups()):
            raise ValueError("Enter both amounts with up to two decimal places.")
        result.append(int(match[1] or 0)*100 + int((match[2] or "").ljust(2, "0")))
    if not 0 < result[0] < result[1]:
        raise ValueError("The small blind must be positive and below the big blind.")
    return tuple(result)


def blind_label(blinds):
    return "Auto" if blinds is None else " / ".join(map(rebet.show_amount, blinds))


def _seats(table):
    return tuple(s for s in table.seats if not (s.away or s.waiting))


def _order(seats, button):
    positions = tuple(s.position for s in seats)
    if not 2 <= len(seats) <= 8 or button not in positions:
        return None
    dealer = positions.index(button)
    sb = dealer if len(seats) == 2 else (dealer + 1) % len(seats)
    return dealer, sb, (sb + 1) % len(seats)


def check_blinds(table, blinds):
    """Check the declared posts without rewriting a visible payment.

    At the untouched opening a matching pot and one confirmed post can
    fill the other unreadable chip. Later a caller may have added chips.
    """
    if table.board_count == 3 and table.pot:
        live = [s for s in table.seats if s.dealt and s.cards_visible and not s.cards_dimmed
                and s.move != "fold" and not s.away and not s.waiting]
        if live and all(s.stack and s.stack > 0 for s in live) and table.pot < len(live)*blinds[1]:
            return table, True
    if table.board_count != 0 or not table.hero_verified or table.acting is None:
        return table, False
    if table.pot not in (None, 0, sum(blinds)):
        return table, True
    seats = _seats(table)
    order = _order(seats, table.dealer)
    if not order:
        return table, False
    _, sb, bb = order
    if (table.acting != seats[(bb+1) % len(seats)].position
            or any(s.move or not s.dealt or s.stack is None or s.stack <= 0
                   or not s.cards_visible or s.cards_dimmed
                   or (i not in (sb, bb) and s.wager != 0) for i, s in enumerate(seats))):
        return table, False
    posts = {seats[sb].position: blinds[0], seats[bb].position: blinds[1]}
    if any(s.wager not in (None, 0, posts[s.position]) for s in (seats[sb], seats[bb])):
        return table, True
    if table.hero_turn and table.call_amount not in (None, min(seats[0].stack, blinds[1]-posts.get(0, 0))):
        return table, True
    visible = sum(s.wager == posts[s.position] for s in (seats[sb], seats[bb]))
    if visible == 2 and table.pot is None:
        return replace(table, pot=sum(blinds)), False
    if visible == 1 and table.pot == sum(blinds) and any(s.wager is None for s in (seats[sb], seats[bb])):
        seats = tuple(replace(s, wager=posts[s.position]) if s.position in posts else s for s in table.seats)
        return replace(table, seats=seats), False
    return table, False


def visible_price(table, active, folded):
    """A postflop price can be read without attributing the earlier pot.

    Rebet separates the collected pot from this street's bets. Never price
    a potential side pot when we do not know the earlier contributions.
    """
    if (table.board_count not in (3, 4, 5) or not table.pot or table.pot < 0
            or not table.hero_verified or not table.hero_turn or table.acting != 0
            or table.call_amount is None or table.seats[0].position != 0
            or not folded <= {s.position for s in table.seats}):
        return None
    bets = []
    for s in table.seats:
        if (s.wager is None or s.wager < 0 or s.acting != (s.position == 0)
                or (s.position in active and (s.stack is None or s.stack <= 0))
                or (s.position in folded and s.cards_visible and not s.cards_dimmed)
                or (s.move in ("call", "raise", "bet", "all in") and not s.wager)
                or (s.move == "check" and s.wager)
                or (s.position not in active | folded and s.wager)):
            return None
        bets.append(s.wager)
    price = max(bets) - bets[0]
    if price != table.call_amount or price > table.seats[0].stack:
        return None
    return table.pot + sum(bets), price, tuple(bets)


def in_progress(table):
    """Separate a late read from an untouched opening or blind animation."""
    if table is None or table.board_count != 0 or table.acting is None:
        return False
    seats = _seats(table)
    order = _order(seats, table.dealer)
    if not order:
        return False
    _, sb, bb = order
    return (table.acting != seats[(bb + 1) % len(seats)].position
            or any(s.move or (i not in (sb, bb) and s.wager)
                   for i, s in enumerate(seats)))


def obscured_post(table):
    """A blank blind area is worth enlarging even after other players act."""
    if not in_progress(table) or table.pot not in rebet.KNOWN_BLINDS:
        return None
    seats = _seats(table)
    _, sb, bb = _order(seats, table.dealer)
    small, big = rebet.KNOWN_BLINDS[table.pot]
    if seats[sb].wager == 0 and seats[bb].wager == big:
        return seats[sb].position, small
    if seats[bb].wager == 0 and seats[sb].wager == small:
        return seats[bb].position, big
    return None


@dataclass(frozen=True)
class Replay:
    key: tuple
    opening: tuple
    history: RebetHistory
    post: tuple | None


def limped_flop(table, blinds=None):
    return minimum_pot_replay(table, blinds) if table.board_count == 3 else None


def minimum_pot_replay(table, blinds):
    """Prove the minimum collected pot and replay the visible street.

    Standard two-blind, no-ante, no-rake game. The centre pot excludes bets
    still in front of players. A positive stack excludes short all-in calls.
    """
    if (table.board_count not in (3, 4, 5) or (table.board_count > 3 and not blinds)
            or not table.hero_verified or not table.pot
            or table.acting is None or table.hero_turn != (table.acting == 0)
            or any(s.away or (s.waiting and (s.dealt or s.wager != 0 or s.acting
                                             or s.move or s.cards_visible or s.cards_dimmed))
                   for s in table.seats)):
        return None
    seats = _seats(table)
    positions = tuple(s.position for s in seats)
    order = _order(seats, table.dealer)
    if (not order or positions[0] != 0 or tuple(sorted(set(positions))) != positions
            or positions[-1] >= 8 or table.acting not in positions):
        return None
    dealer, sb, bb = order
    actor = positions.index(table.acting)
    folded = frozenset(i for i, s in enumerate(seats) if s.move == "fold")
    live = len(seats) - len(folded)
    # A big blind that folded for free could have folded on either street.
    if live < 2 or folded.intersection((0, actor, bb)):
        return None
    for i, s in enumerate(seats):
        if (not s.dealt or s.stack is None or s.stack <= 0 or s.wager is None or s.wager < 0
                or s.acting != (i == actor) or s.move == "all in"
                or (i in folded and (s.wager or (s.cards_visible and not s.cards_dimmed)))
                or (i not in folded and (not s.cards_visible or s.cards_dimmed))):
            return None
    bets = tuple(s.wager for s in seats)
    if table.hero_turn:
        if (table.visible_raise is None
                or table.call_amount != min(seats[0].stack, max(bets) - bets[0])):
            return None
    elif table.call_amount is not None or table.visible_raise is not None:
        return None

    # Include *every* supported stake whose minimum fits. A larger BB that
    # divides the pot exactly could equally be a raise at smaller stakes.
    stakes = (blinds,) if blinds is not None else rebet.KNOWN_BLINDS.values()
    possible = [(small, big) for small, big in stakes
                if live*big + (small if sb in folded else 0) <= table.pot]
    if len(possible) != 1:
        return None
    small, big = possible[0]
    forced = tuple(small if i == sb else big if i == bb else 0 for i in range(len(seats)))
    before = tuple(forced[i] if i in folded else big for i in range(len(seats)))
    if sum(before) != table.pot:
        return None

    # A minimum pot leaves no chips for any intervening bets. Run the
    # normal matcher through each closed street with the unspent balances.
    opened = tuple(replace(s, stack=s.stack+s.wager+before[i]-forced[i], wager=forced[i],
                           move="", move_amount=None, acting=i == (bb+1) % len(seats),
                           cards_visible=True, cards_dimmed=False)
                   for i, s in enumerate(seats))
    opening = opened, dealer, sb, bb
    history = RebetHistory()
    history.start(rebet.opening_sample(opening))
    history.fold_street.update({i: 0 for i in folded})
    common = {
        "positions": positions, "dealer": dealer, "small": small, "big": big,
        "collected": table.pot, "folded": folded,
    }
    first = next_pending(dealer, set(range(len(seats))) - folded, len(seats))
    for street in range(3, table.board_count):
        earlier = history.observe({
            **common, "board_count": street, "acting": first,
            "remaining": tuple(s.stack + s.wager for s in seats), "commitments": (0,) * len(seats),
        })
        if not earlier or earlier.before != before or earlier.folded != folded:
            return None
    state = history.observe({
        **common, "board_count": table.board_count, "acting": actor,
        "remaining": tuple(s.stack for s in seats), "commitments": bets,
    })
    if (not state or state.before != before or state.current != bets or state.actor != actor
            or state.folded != folded or actor not in state.pending):
        return None
    # Ignore checks from earlier streets when validating current badges.
    start = 2 + len(seats) + (table.board_count - 3) * live
    last = {a["seat"]: a["type"] for a in state.actions[start:]}
    if any((s.move and i not in folded and s.move != last.get(i))
           or (s.move_amount is not None and s.move_amount != s.wager)
           for i, s in enumerate(seats)):
        return None
    return Replay((table, history.blinds), opening, history, None)


class FlopRecovery:
    """Keep incomplete opening evidence local to one hand and capture source."""

    def __init__(self):
        self.posts = None
        self.post_reads = 0
        self.starts = {}
        self.paid = {}
        self.street_bets = {}
        self.street = None
        self.collected = None
        self.seen_board = ()
        self.blocked = False
        self.candidate = None
        self.board = ()
        self.inferred_manual = None

    def opening(self, table, manual=None):
        # A partial read can rule out a recovery even when it was too
        # incomplete to start the normal betting tracker.
        if table.pot:
            blinds = manual if manual and table.pot == sum(manual) else rebet.KNOWN_BLINDS.get(table.pot)
            if not blinds or self.posts not in (None, blinds):
                self.blocked = True
                return
            self.posts = blinds
            self.post_reads += 1
        for s in table.seats:
            if s.move in ("bet", "raise", "all in"):
                self.blocked = True
            if not s.dealt or s.wager is None:
                continue
            self.paid[s.position] = max(s.wager, self.paid.get(s.position, 0))
            if s.stack is not None:
                total = s.stack + s.wager
                if self.starts.setdefault(s.position, total) != total:
                    self.blocked = True

    def confirm(self, feed, table, read):
        previous, self.candidate = self.candidate, None
        if table.board_count not in (3, 4, 5):
            return None
        # A player seen live postflop cannot become an unpaid preflop fold.
        # Bets from a completed street cannot be part of a minimum pot.
        if self.street is not None and table.board_count != self.street:
            if table.board_count < self.street or any(self.street_bets.values()):
                self.blocked = True
        if table.pot:
            if self.collected not in (None, table.pot):
                self.blocked = True
            self.collected = table.pot
        self.street = table.board_count
        if read.board and not read.note:
            if read.board[:len(self.seen_board)] != self.seen_board:
                self.blocked = True
            self.seen_board = read.board
        for s in table.seats:
            if s.dealt and s.cards_visible and not s.cards_dimmed and s.move != "fold":
                self.street_bets[s.position] = max(self.street_bets.get(s.position, 0), s.wager or 0)
        if (self.blocked or feed.history.seats or feed.pending_deal or feed._replay
                or feed.awaiting_deal or feed._blind_conflict or feed._payment_conflict
                or (feed.street is not None and feed.street > table.board_count)
                or feed.dealer not in (None, table.dealer)
                or read.note or len(read.hole) != 2 or len(read.board) != table.board_count
                or read.count != table.board_count or len(set(read.hole + read.board)) != 2 + read.count):
            return None
        stakes = feed.manual_blinds or (self.posts if self.post_reads >= 2 else None)
        result = minimum_pot_replay(table, stakes)
        if result is None:
            return None
        h = result.history
        if (self.posts not in (None, h.blinds)
                or not (feed.seen_dealt | self.paid.keys() | self.street_bets.keys()) <= set(h.seats)
                or not feed.folds <= {h.seats[i] for i in h.round.folded}):
            return None
        for i, pos in enumerate(h.seats):
            if (self.paid.get(pos, 0) > h.round.before[i]
                    or self.street_bets.get(pos, 0) > h.round.current[i]
                    or (i in h.round.folded and pos in self.street_bets)
                    or self.starts.get(pos, h.starts[i]) != h.starts[i]):
                return None
        self.candidate = result.key, read.hole, read.board
        if self.candidate != previous:
            return None
        self.board = read.board
        self.inferred_manual = feed.manual_blinds
        self.candidate = None
        return result


def replay(feed, table):
    """Recover only if every payment and fold leads legally to this actor.

    Rebet's preflop centre label is the sum of the original posts. The
    current contributions are on the individual seats, including the blinds.
    """
    seats = _seats(table)
    order = _order(seats, table.dealer)
    if not order or table.board_count != 0 or not table.hero_verified:
        return None
    dealer, sb, bb = order
    positions = tuple(s.position for s in seats)
    if (positions[0] != 0 or tuple(sorted(set(positions))) != positions
            or table.acting not in positions or table.hero_turn != (table.acting == 0)
            or not (feed.seen_dealt | feed.folds) <= set(positions)
            or any((s.away or s.waiting) and (s.dealt or s.wager != 0) for s in table.seats)):
        return None
    actor = positions.index(table.acting)
    # A fold badge may already be gone. Only a previously dealt seat that
    # skipped a paid turn and still has no chips out can be recovered below.
    disappeared = {i for i, s in enumerate(seats)
                   if s.position in feed.seen_dealt - feed.folds and not s.dealt
                   and not s.move and not s.cards_visible and s.wager == 0}
    folded = frozenset(i for i, s in enumerate(seats)
                       if s.move == "fold" or s.position in feed.folds or i in disappeared)
    if 0 in folded or actor in folded or len(seats) - len(folded) < 2:
        return None
    for i, s in enumerate(seats):
        if (s.stack is None or s.stack < 0 or s.acting != (i == actor)
                or (i not in folded and (not s.dealt or not s.cards_visible or s.cards_dimmed))
                or (i in folded and s.cards_visible and not s.cards_dimmed)
                or (not s.stack and (i == actor or i in folded or not s.wager))):
            return None

    known = getattr(feed, "stars_blinds", None) or rebet.KNOWN_BLINDS.get(table.pot)
    small, big = known or (seats[sb].wager, seats[bb].wager)
    if (not small or not big or not 0 < small < big or table.pot not in (0, small + big)
            or (not known and table.pot == 0 and (small, big) not in rebet.KNOWN_BLINDS.values())):
        return None
    forced = tuple(small if i == sb else big if i == bb else 0 for i in range(len(seats)))
    paid = [s.wager for s in seats]
    post = obscured_post(table)
    if post:
        paid[positions.index(post[0])] = post[1]
    # No one after the highlighted player has acted yet on the first pass.
    # The big blind checking would have closed the round.
    if (known and forced[actor] and paid[actor] is None and table.hero_turn
            and table.call_amount == big - forced[actor] and table.call_amount < seats[0].stack
            and paid[sb if actor == bb else bb] in (small, big)):
        paid[actor] = forced[actor]
    first_pass = paid[actor] == forced[actor]
    if post and not first_pass:
        return None
    before = tuple((bb + step) % len(seats) for step in range(1, len(seats)))
    if actor == bb:
        earlier = before
    else:
        earlier = before[:before.index(actor)]
    if (first_pass and not earlier) or (disappeared and (
            not first_pass or not disappeared.issubset(earlier) or any(forced[i] for i in disappeared))):
        return None
    # An uncapped Call equal to the outstanding blind rules out any raise.
    no_raise = (first_pass and table.hero_turn and table.call_amount == big - forced[0]
                and table.call_amount < seats[0].stack)
    for i, s in enumerate(seats):
        if first_pass and i not in earlier and forced[i] and paid[i] is None and known:
            paid[i] = forced[i]
        if (first_pass and i in earlier and i not in folded and s.stack
                and (paid[i] is None or (paid[i] == 0 and s.move == "call"))):
            if no_raise and s.move in ("", "call"):
                paid[i] = big
            elif s.move_amount and not forced[i] and s.move in ("raise", "call"):
                paid[i] = s.move_amount
        if (paid[i] is None or paid[i] < forced[i]
                or paid[i] < feed.last_wagers.get(s.position, 0)):
            return None

    if table.hero_turn and table.call_amount != min(seats[0].stack, max(paid) - paid[0]):
        return None
    # Undo only this street's visible payments. The normal betting rules
    # must reproduce every chip, the live seat, and the exact folded set.
    opened = tuple(replace(s, stack=s.stack + paid[i] - forced[i], wager=forced[i])
                   for i, s in enumerate(seats))
    opening = opened, dealer, sb, bb
    history = RebetHistory()
    history.start(rebet.opening_sample(opening))
    state = history.round
    if first_pass:
        for i in earlier:
            if state is None or state.actor != i:
                return None
            state = state.apply(paid[i], fold=i in folded)
    else:
        # A second orbit can hide re-raises. The bounded matcher rejects
        # multiple solutions and over-budget searches.
        state = state.match_hidden_raise(tuple(paid), actor, folded)
    if (not state or state.actor != actor or state.current != tuple(paid)
            or state.folded != folded or len(state.actions) <= 2):
        return None
    last = {action["seat"]: action["type"] for action in state.actions[2:]}
    for i, s in enumerate(seats):
        if s.move == "all in":
            if s.stack != 0:
                return None
        elif s.move and last.get(i) != s.move:
            return None
        if s.move_amount is not None and s.move_amount not in (paid[i], paid[i] - forced[i]):
            return None
    history.round = state
    key = (positions, dealer, small, big, history.starts, state.current, folded, actor,
           table.pot, table.call_amount, table.visible_raise)
    return Replay(key, opening, history, post)
