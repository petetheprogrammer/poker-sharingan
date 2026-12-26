"""Local calculations from the installed Poker-Calculations library."""

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, Timer

import poker_calculations as pc

from fast_equity import evaluate

WORKER = Path(__file__).with_name("calculations.cjs")
LIBRARY = pc.ROOT / "dependencies" / "poker-calculations" / "node_modules" / "poker-calculations"
COMMAND = [str(pc.RUNTIME), str(WORKER), str(LIBRARY)]


class Calculator:
    """A single consumer owns each pipe. Pause, timeout and exit retire its child."""

    def __init__(self):
        self.lock = Lock()
        self.proc = None
        self.serial = 0
        self.active = None
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            self._stop()

    def _stop(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            # The reader releases the streams after a concurrent cancellation.
            if self.active is None:
                self._release(proc)

    @staticmethod
    def _release(proc):
        proc.wait(timeout=1)
        proc.stdin.close()
        proc.stdout.close()

    def _timeout(self, serial):
        with self.lock:
            if self.active == serial:
                self._stop()

    def request(self, payload):
        with self.lock:
            if self.closed or self.active is not None:
                raise OSError("Calculator unavailable")
            if self.proc is None or self.proc.poll() is not None:
                self._stop()
                self.proc = subprocess.Popen(
                    [*COMMAND, "--session"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                )
            proc = self.proc
            self.serial += 1
            self.active = serial = self.serial
        timeout = Timer(5, self._timeout, (serial,))
        timeout.daemon = True
        timeout.start()
        ok = False
        try:
            body = (json.dumps({**payload, "id": serial}) + "\n").encode()
            if proc.stdin.write(body) != len(body):
                raise OSError("Incomplete calculation request")
            proc.stdin.flush()
            line = proc.stdout.readline(1_048_576)
            if not line.endswith(b"\n"):
                raise OSError("Calculator disconnected")
            reply = json.loads(line)
            if not isinstance(reply, dict) or reply.get("id") != serial:
                raise OSError("Mismatched calculation response")
            ok = True
            return reply
        finally:
            timeout.cancel()
            with self.lock:
                self.active = None
                if proc is not self.proc:
                    self._release(proc)
                elif not ok:
                    self._stop()


@dataclass(frozen=True)
class TableFacts:
    opponents: int | None = None
    pot: int | None = None
    call: int | None = None
    side_pot: bool = False
    visible_only: bool = False

    @property
    def break_even(self):
        if self.side_pot or not self.pot or not self.call:
            return None
        return self.call / (self.pot + self.call)


def table_facts(reader, table):
    """Only quote a price when it matches a verified action at this turn."""
    history = reader.history
    state = history.round
    spot = reader.spot
    if spot and spot.engine == "poker_calculations":
        players = spot.request["players"]
        spent = [p["totalCommittedHand"] for p in players]
        stacks = [p["stack"] for p in players]
        folded = {i for i, p in enumerate(players) if p["folded"]}
    elif (
        state
        and state.actor is not None
        and table.board_count == state.board_count
        and table.acting == history.seats[state.actor]
        and not reader.awaiting_deal
    ):
        folded = state.folded
        if {history.seats[i] for i in folded} != reader.folds.intersection(history.seats):
            return TableFacts()
        spent = [a + b for a, b in zip(state.before, state.current)]
        stacks = [start - paid for start, paid in zip(history.starts, spent)]
        seen = {s.position: s.stack for s in table.seats}
        if (any(i not in folded and seen.get(pos) != stacks[i] for i, pos in enumerate(history.seats))
                or (table.pot != sum(state.before) if state.board_count
                    else table.pot not in (0, sum(history.blinds)))):
            return TableFacts()
    else:
        return TableFacts()
    opponents = len(stacks) - len(folded) - 1
    if 0 in folded or not 1 <= opponents <= 7:
        return TableFacts()
    if spot is None or not table.hero_turn:
        return TableFacts(opponents, sum(spent))
    # A short call or an existing all-in can create separate eligible pots.
    after = list(spent)
    after[0] += spot.call_amount
    side = after[0] < max(after) or any(
        i not in folded and not stack and spent[i] < max(after) for i, stack in enumerate(stacks) if i
    )
    return TableFacts(opponents, sum(spent), spot.call_amount, side)


def multiway_state(spot, hole, board):
    players = [
        {**p, "holeCards": list(hole) if i == 0 else []} for i, p in enumerate(spot.request["players"])
    ]
    state = {k: v for k, v in spot.request.items() if k not in ("stackStart", "actionHistory")}
    return {**state, "players": players, "communityCards": list(board)}


def matches_table(spot):
    """Check the engine input independently of its computed legal actions."""
    state = spot.request
    players = state["players"]
    if (state["actingIndex"] != 0 or not 2 <= len(players) <= 8 or players[0]["folded"]
            or state["phase"] != {0: "preflop", 3: "flop", 4: "turn", 5: "river"}.get(spot.board_count)
            or sum(not p["folded"] for p in players) < 2 or players[0]["stack"] <= 0):
        return False
    for index, p in enumerate(players):
        if (p["seat"] != index or p["stack"] < 0
                or not 0 <= p["committedThisStreet"] <= p["totalCommittedHand"]):
            return False
    price = max(p["committedThisStreet"] for p in players)
    return (state["currentBet"] == price and state["pot"] == sum(p["totalCommittedHand"] for p in players)
            and spot.call_amount == min(players[0]["stack"], price - players[0]["committedThisStreet"]))


def _verified_move(spot, output, hole, board):
    """Keep the same stack, legal-action and visible-control checks as a fresh solve."""
    if not output or not matches_table(spot):
        return None
    move, legal = output["decision"], output["legalActions"]
    state = spot.request
    actor = state["actingIndex"]
    call = min(legal["toCall"], state["players"][actor]["stack"])
    if actor != 0 or legal["actingIndex"] != actor or call != spot.call_amount:
        return None
    verb = move["action"]
    action = {"type": verb}
    if verb == "raise":
        if (spot.visible_raise is not True or not legal["canRaise"]
                or type(move["raiseBy"]) is not int or move["raiseBy"] <= 0):
            return None
        target = state["currentBet"] + move["raiseBy"]
        hero = state["players"][actor]
        if (not legal["minRaiseTo"] <= target <= legal["maxRaiseTo"]
                or target > hero["stack"] + hero["committedThisStreet"]):
            return None
        action["to"] = target
    elif verb == "call" and legal["canCall"] and call > 0:
        action["added"] = call
    elif not (
        (verb == "check" and legal["canCheck"] and call == 0)
        or (verb == "fold" and legal["canFold"] and call > 0)
    ):
        return None
    return {
        "action": action,
        "source": "poker_calculations",
        "street": state["phase"],
        "legal": {"check": legal["canCheck"]},
        "dealt_in": len(state["players"]),
        "screen_cards": (list(hole), list(board)),
        "amount_scale": spot.amount_scale,
    }


def calculate_batch(spots, hole, board, *, odds=False, worker=None):
    """Calculate all table sizes together, independently of decision inference."""
    if (
        len(hole) != 2
        or len(board) not in (0, 3, 4, 5)
        or len({*hole, *board}) != 2 + len(board)
        or any(s.engine != "poker_calculations" or s.board_count != len(board) for s in spots)
    ):
        raise ValueError("Unconfirmed cards or table")
    stats = evaluate(hole, board) if odds else None
    if not spots and stats is not None:
        return [], stats
    payload = {
        "cards": (hole, board) if odds and stats is None else None,
        "states": [multiway_state(s, hole, board) for s in spots],
    }
    if worker is not None:
        data = worker.request(payload)
    else:
        result = subprocess.run(
            COMMAND, input=json.dumps(payload), encoding="utf-8", capture_output=True,
            check=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        data = json.loads(result.stdout)
    moves = []
    for spot, raw in zip(spots, data["decisions"], strict=True):
        try:
            moves.append(_verified_move(spot, raw, hole, board))
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            moves.append(None)
    return moves, stats or data["stats"]
