"""Synthetic live-search checks. Use --server to include the installed model."""

import sys
import unittest
from dataclasses import replace
from threading import Event
from time import monotonic
from unittest.mock import patch

# Load the same backend paths as the desktop shortcut before the reader modules.
import engine

# isort: split
import bridge
import live
from poker_turn import build_spot
from rebet import Seat, Table

from pinned_rebet import BottomLeftFeed
from rebet_faces import FaceReader
from tab_coach import TabFeed
from verified_live import UnverifiedTurn, solve_rebet

HOLE = ("Ah", "Kd")
BOARD = ("7c", "8d", "2s", "Jh", "6h")
SERVER = __name__ == "__main__" and "--server" in sys.argv


def spot_for(n=6, street=4, amount=200, *, three_way=False, desktop=True, forecast=False):
    """Feed a raise, folds, calls and checks through the actual live tracker."""
    feed = TabFeed(FaceReader()) if desktop else BottomLeftFeed(None)
    dealer = max(0, n - 3)
    posted = (0,) * (n - 2) + (50, 100)
    feed.history.start(
        {
            "positions": tuple(range(n)),
            "small": 50,
            "big": 100,
            "dealer": dealer,
            "commitments": posted,
            "remaining": [10000 - x for x in posted],
            "board_count": 0,
            "collected": 0,
            "live_seats": [True] * n,
        }
    )
    used = [0] * n

    def track(st, bets, actor):
        seats = tuple(
            Seat(
                i,
                str(i),
                10000 - used[i] - v,
                v,
                "fold" if i in feed.folds else "",
                None,
                True,
                False,
                i == actor,
                cards_visible=i not in feed.folds,
            )
            for i, v in enumerate(bets)
        )
        price = max(bets) - bets[0] if actor == 0 else None
        table = Table(seats, dealer, st, sum(used) if st else 150, actor, actor == 0, price, True, True)
        feed.spot, feed.scenarios = None, ()
        feed.track(table, b"synthetic")
        return feed.spot

    if not street:
        return track(0, posted, 0)
    bets = list(posted)
    bets[0] = 250
    track(0, bets, 1)
    for seat in range(1, n - 1):
        if three_way and seat == n - 2:
            bets[seat] = 250
        else:
            feed.folds.add(seat)
        track(0, bets, seat + 1)
    used = [posted[i] if i in feed.folds else 250 for i in range(n)]
    for st in range(3, street + 1):
        track(st, [0] * n, n - 2 if three_way else n - 1)
        if feed.history.round.board_count != st:
            raise AssertionError("Synthetic line failed to reach the requested street")
    if forecast:
        return feed.scenarios
    return track(street, [0] * (n - 1) + [amount], 0)


class LiveSearch(unittest.TestCase):
    def test_dealt_seat_routing(self):
        for n in range(2, 9):
            for st in (0, 3, 4, 5):
                with self.subTest(players=n, board=st):
                    spot = spot_for(n, st)
                    if n <= 6:
                        self.assertEqual(spot.engine, "sharingan")
                        self.assertEqual(
                            spot.request["options"],
                            {
                                "search": True,
                                "time_budget_ms": 1200,
                                "include_probs": True,
                                "sample": False,
                            },
                        )
                    else:
                        self.assertEqual(spot.engine, "poker_calculations")
                        self.assertNotIn("options", spot.request)

    def test_phone_qr_and_forecast(self):
        opts = bridge.live_options()
        spot = spot_for(4, desktop=False)
        self.assertEqual(spot.request["options"], opts)
        hand = {**spot.request, "hole_cards": HOLE, "board": BOARD[:4]}
        self.assertEqual(live.read_hand_qr(live.hand_qr_text(hand))["options"], opts)
        forecasts = spot_for(4, forecast=True)
        self.assertTrue(forecasts)
        self.assertTrue(all(s.request.get("options") == opts for s in forecasts if s.engine == "sharingan"))
        self.assertIn(spot_for(4, amount=275).key, [s.key for s in forecasts])
        other = build_spot(
            small=50,
            big=100,
            dealer=0,
            remaining=[9950, 9900],
            commitments=[50, 100],
            live_seats=[True, True],
            collected=0,
            call_amount=50,
            board_count=0,
            hole_bounds=(),
            board_bounds=None,
            deal_id=1,
        )
        self.assertEqual(other.request["options"], opts)

    def test_retry_only_resource_failures_and_recheck_price(self):
        spot = spot_for()
        health = {"model_id": "sharingan-2"}
        ok = {
            **health,
            "source": "blueprint",
            "street": "turn",
            "action": {"type": "fold"},
            "legal": {"call": {"added": 200}, "fold": True},
        }
        for reason in ("search_timeout>1200ms: blueprint", "search_busy: all slots in use"):
            failed = {**ok, "source": "fallback", "fallback_reason": reason}
            with patch.object(bridge, "request_json", side_effect=[health, failed, ok]) as api:
                r = solve_rebet(spot, HOLE, BOARD[:4])
                self.assertEqual(r["source"], "blueprint")
                a, b = [call.kwargs["body"] for call in api.call_args_list[1:]]
                self.assertTrue(a["options"]["search"])
                self.assertEqual(b, {**a, "options": {**a["options"], "search": False}})
                self.assertTrue(spot.request["options"]["search"])
            with (
                patch.object(bridge, "request_json", side_effect=[health, failed, ok]),
                self.assertRaises(UnverifiedTurn),
            ):
                solve_rebet(replace(spot, call_amount=201), HOLE, BOARD[:4])
        unsafe = {**failed, "fallback_reason": "desync: invalid line"}
        with (
            patch.object(bridge, "request_json", side_effect=[health, unsafe]),
            self.assertRaises(UnverifiedTurn),
        ):
            solve_rebet(spot, HOLE, BOARD[:4])

    def test_matching_search_is_reused_and_stale_result_is_discarded(self):
        spot = spot_for(4, amount=275)
        board = BOARD[:4]
        for stale in (False, True):
            coach = engine.LiveCoach(lambda stop: ())
            waiting = Event()
            original = coach.change.wait_for

            def signal_wait(predicate, timeout=None, waiting=waiting, original=original):
                if timeout is not None:
                    waiting.set()
                return original(predicate, timeout)

            try:
                with (
                    patch("verified_live.solve_rebet") as duplicate,
                    patch.object(coach.change, "wait_for", signal_wait),
                ):
                    with coach.change:
                        hand = coach.hole_hand = object()
                        coach.hole_cards, coach.confirmed_board = HOLE, board
                        coach.ahead.plan((hand, HOLE, board), [spot])
                        cache, active, *_ = coach.ahead.take()
                        coach.pending = coach.revision, spot, b"test", monotonic()
                        coach.change.notify_all()
                    self.assertTrue(waiting.wait(2))
                    with coach.change:
                        if stale:
                            coach.revision += 1
                            coach.pending = coach.revision, spot, b"new", monotonic()
                            coach.hole_cards = ()
                        result = {"source": "search", "screen_cards": (HOLE, board)}
                        coach.ahead.finish(cache, active, result)
                        coach.change.notify_all()
                        if not stale:
                            self.assertTrue(original(lambda c=coach: c.decision is not None, 2))
                            self.assertIs(coach.decision, result)
                            self.assertTrue(coach.was_prepared)
                        else:
                            self.assertTrue(original(lambda c=coach: c.pending is None, 0.25))
                            self.assertIsNone(coach.decision)
                    duplicate.assert_not_called()
            finally:
                coach.close()

    @unittest.skipUnless(SERVER, "Pass --server to use the local SHARINGAN-2 model")
    def test_installed_search(self):
        for n, three in [(n, False) for n in range(2, 7)] + [(6, True)]:
            for st in (4, 5) if three else (0, 3, 4, 5):
                with self.subTest(players=n, board=st, three_way=three):
                    spot = spot_for(n, st, three_way=three)
                    r = solve_rebet(spot, HOLE, BOARD[:st])
                    self.assertEqual(r["timing"]["budget_ms"], bridge.LIVE_SEARCH_MS)
                    self.assertAlmostEqual(sum(x["p"] for x in r["probs"]), 1.0, places=5)
                    self.assertEqual(r["source"], "search" if st >= 4 else "blueprint")
                    self.assertEqual(r["timing"].get("search_ms", 0) > 0, st >= 4)
                    print(n, r["street"], r["source"], round(r["timing"]["total_ms"]), "ms", flush=True)


if __name__ == "__main__":
    if SERVER:
        sys.argv.remove("--server")
    unittest.main()
