"""Offline regression checks through the real desktop reader and verified solver."""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import engine

# isort: split
import verified_live as live
import wide_engine as wide
from check_live_search import BOARD, HOLE, spot_for
from live_stats import Calculator, calculate_batch, multiway_state
from precompute import identity

MANIFEST = Path(os.environ.get("COACH_TEST_MANIFEST", wide.RELEASE))


def backup(spot, hole=HOLE, board=BOARD[:4]):
    return {
        "source": "poker_calculations",
        "screen_cards": (list(hole), list(board)),
        "action": {"type": "fold"},
        "street": spot.request["phase"],
        "legal": {"check": False},
        "amount_scale": 100,
    }


def play(spot, model, board=BOARD[:4], prepared=None, worker=None):
    return live.solve_wide(
        spot, HOLE, board, engine=model, worker=worker, prepared=prepared
    )


def limped(big_blind):
    """Verified public sequence, rotated to put the next decision at seat zero."""
    spot = spot_for(7, 0)
    d = copy.deepcopy(spot.request)
    sb, bb = (6, 0) if big_blind else (0, 1)
    opening = (bb + 1) % 7
    d.update(
        buttonSeat=(sb + 6) % 7,
        streetOpeningIndex=opening,
        currentBet=100,
        lastRaiseIncrement=100,
        pot=700 if big_blind else 650,
        actionHistory=[
            {"seat": sb, "type": "post_sb", "to": 50},
            {"seat": bb, "type": "post_bb", "to": 100},
        ]
        + [{"seat": i, "type": "call"} for i in range(opening, 7)],
        actedThisStreet=[i >= opening for i in range(7)],
    )
    for i, p in enumerate(d["players"]):
        paid = 50 if i == sb and not big_blind else 100
        p.update(
            stack=10000 - paid,
            committedThisStreet=paid,
            totalCommittedHand=paid,
            folded=False,
        )
    return replace(spot, request=d, call_amount=0 if big_blind else 50)


class Routing(unittest.TestCase):
    def test_source_line_uses_actual_recommendation(self):
        model = wide.WideEngine()
        rows = (("Engine", "Poker-Calculations \u00b7 8 dealt in"), ("You", "Posted"))
        session = Mock(count=8, closed=Event(), ready=Event())
        model._session = session
        self.assertIn("loading", model.activity(rows, None)[0][1])
        session.ready.set()
        self.assertIn("ready", model.activity(rows, None)[0][1])
        self.assertEqual(model.activity(rows, {"source": "poker_calculations"}), rows)
        self.assertEqual(
            model.activity(rows, {"source": "river8"})[0][1], wide.LABELS["river8"]
        )
        short = (("Engine", "SHARINGAN-2 \u00b7 6 dealt in"),)
        self.assertEqual(model.activity(short, None), short)
        session.closed.set()
        self.assertEqual(model.activity(rows, None), rows)
        model.close()

    def test_input_separation(self):
        for n in range(2, 9):
            spot = spot_for(n)
            self.assertEqual(wide.eligible(spot), n >= 7)
            if n >= 7:
                self.assertEqual(spot.request["stackStart"], [10000] * n)
                self.assertEqual(
                    [m["type"] for m in spot.request["actionHistory"][:2]],
                    ["post_sb", "post_bb"],
                )
                for key in ("stackStart", "actionHistory"):
                    partial = replace(
                        spot,
                        request={k: v for k, v in spot.request.items() if k != key},
                    )
                    self.assertFalse(wide.eligible(partial))
                    self.assertNotIn(key, multiway_state(spot, HOLE, BOARD[:4]))
                    self.assertNotEqual(identity(spot), identity(partial))
            else:
                self.assertEqual(spot.engine, "sharingan")
                self.assertTrue(spot.request["options"]["search"])

    def test_revoke_unsupported_and_bad_prices(self):
        spot = spot_for(8)
        model = Mock()
        with self.assertRaises(live.UnverifiedTurn):
            play(replace(spot, call_amount=123), model, prepared=backup(spot))
        with self.assertRaises(live.UnverifiedTurn):
            play(spot, model, board=("Ah", *BOARD[:3]), prepared=backup(spot))
        model.advise.assert_not_called()
        for change in ({"alternatives": ("unresolved",)}, {"visible_raise": None}):
            self.assertFalse(wide.eligible(replace(spot, **change)))
        model.advise.side_effect = OSError("test exit")
        answer, forecast = play(spot, model, prepared=backup(spot))
        self.assertEqual(answer["source"], "poker_calculations")
        self.assertTrue(forecast)
        with patch.object(live, "solve_rebet", return_value=backup(spot)) as calc:
            _, forecast = play(spot, model, prepared=backup(spot, ("As", "Ks")))
            self.assertFalse(forecast)
            calc.assert_called_once()

    def test_failed_release(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "bad.json"
            manifest.write_text(json.dumps({"version": 1, "worker_sha256": "bad"}))
            model = wide.WideEngine(manifest)
            try:
                spot = spot_for(8)
                result, reused = play(spot, model, prepared=backup(spot))
                self.assertEqual(result["source"], "poker_calculations")
                self.assertTrue(reused)
                self.assertIsNone(model._session.process)
            finally:
                model.close()

    def test_no_stale_decision_or_forecast_precedence(self):
        spot = spot_for(8)
        board = BOARD[:4]
        for stale in (False, True):
            session = engine.LiveCoach(lambda stop: ())
            wait, release, finished = Event(), Event(), Event()

            def delayed(*args, wait=wait, release=release, finished=finished):
                wait.set()
                release.wait(2)
                finished.set()
                return {
                    "source": "value8",
                    "street": "turn",
                    "legal": {"call": {"to": 200, "added": 200}, "fold": True},
                    "action": {"type": "fold"},
                }, ""

            try:
                with patch.object(session.wide_engine, "advise", side_effect=delayed):
                    with session.change:
                        hand = session.hole_hand = object()
                        session.hole_cards, session.confirmed_board = HOLE, board
                        session.ahead.plan((hand, HOLE, board), [spot])
                        cache, active, *_ = session.ahead.take()
                        session.ahead.finish(cache, active, backup(spot))
                        session.pending = (
                            session.revision,
                            spot,
                            b"test",
                            time.monotonic(),
                        )
                        session.change.notify_all()
                    self.assertTrue(wait.wait(2))
                    with session.change:
                        if stale:
                            session.revision += 1
                            session.hole_cards = ()
                            session.pending = (
                                session.revision,
                                spot,
                                b"next",
                                time.monotonic(),
                            )
                        release.set()
                        if stale:
                            self.assertTrue(
                                session.change.wait_for(
                                    lambda s=session: s.pending is None, 0.5
                                )
                            )
                            self.assertIsNone(session.decision)
                        else:
                            self.assertTrue(
                                session.change.wait_for(
                                    lambda s=session: s.decision is not None, 2
                                )
                            )
                            self.assertEqual(session.decision["source"], "value8")
                            self.assertFalse(session.was_prepared)
                    self.assertTrue(finished.wait(1))
            finally:
                release.set()
                session.close()


@unittest.skipUnless(MANIFEST.is_file(), "Select a staged or installed release")
class Installed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = wide.WideEngine(MANIFEST)
        cls.addClassCleanup(cls.model.close)

    def warm(self, n):
        session = self.model.warm(n)
        self.assertTrue(session.ready.wait(12))
        self.assertFalse(session.closed.is_set())
        return session

    def expected_river(self, session, spot, hole, actual):
        """Independently derive the gate from the no-search mixture."""
        profile = json.loads(MANIFEST.read_text())["8"]
        limit = profile.get("river_evidence_limit")
        if limit is None:
            return "river8"
        with patch.object(session, "river", False):
            plain, error = self.model.advise(spot, hole, BOARD)
        self.assertEqual(error, "")
        self.assertEqual(plain["source"], "value8")
        rule = profile["postflop"]["policy"][2]["blend"]["adaptive"]
        self.assertNotIn("fold_weight", rule)
        self.assertGreater(rule["rate"], 0)
        floor = rule["floor"]
        boundary = floor + (1 - 2 * floor) / (
            1 + math.exp(-rule["bias"] - rule["rate"] * limit)
        )
        detail = plain["model_detail"]
        qualifies = (
            detail["public_evidence"] <= limit
            if "signals" in rule
            else detail["population_share"] <= boundary
        )
        if qualifies:
            self.assertFalse(actual["search_fallback"])
            return "river8"
        self.assertTrue(actual["search_fallback"])
        self.assertEqual(actual["model_detail"], plain["model_detail"])
        self.assertEqual(actual["action"], plain["action"])
        return "value8"

    def test_sparse_openings(self):
        settings = json.loads(MANIFEST.read_text())["7"].get("support")
        if not settings:
            self.skipTest("No supplemental openings")
        self.warm(7)
        for bb in (True, False):
            spot = limped(bb)
            weak, _ = self.model.advise(spot, ("7d", "2s"), ())
            self.assertEqual(weak["action"]["type"], "check" if bb else "fold")
            strong, _ = self.model.advise(spot, ("Ad", "Ac"), ())
            defended = settings.get("defense", "none") != "none"
            self.assertIs(strong["model_detail"]["opening_chart"], not defended)
            if defended:
                self.assertTrue(strong["model_detail"]["preflop_guard"])
                self.assertEqual(strong["action"]["type"], "raise")
            self.assertTrue(weak["model_detail"]["opening_chart"])
            self.assertNotEqual(strong["action"]["type"], "fold")
            if settings["guard"] == "value":
                self.assertEqual(strong["action"]["type"], "raise")
            self.assertFalse(strong["action"].get("all_in"))
            if strong["action"]["type"] == "raise":
                self.assertLessEqual(strong["action"]["to"], 1500)
                blind = replace(spot, visible_raise=False)
                self.assertIsNone(self.model.advise(blind, ("Ad", "Ac"), ())[0])
            repeated, _ = self.model.advise(spot, ("Ad", "Ac"), ())
            self.assertEqual(strong["action"], repeated["action"])
            self.assertTrue(live._legal_model_action(spot, repeated))
            self.assertTrue(live._legal_model_action(spot, weak))
        # A changed wager must not be mistaken for an unraised opening.
        corrupt = copy.deepcopy(spot.request)
        corrupt["actionHistory"][2].update(type="raise", to=400)
        bad = replace(spot, request=corrupt)
        self.assertIsNone(self.model.advise(bad, ("Ad", "Ac"), ())[0])

    def test_all_streets(self):
        for n in (7, 8):
            session = self.warm(n)
            selection = json.loads(MANIFEST.read_text())[str(n)]
            for st in (0, 3, 4, 5):
                spot = spot_for(n, st)
                board = BOARD[:st]
                source = (
                    ("value7" if st and selection.get("postflop") else "cfr7")
                    if n == 7
                    else "cfr8_preflop"
                    if not st
                    else "river8"
                    if st == 5 and session.river
                    else "value8"
                )
                result, reused = play(
                    spot, self.model, board, backup(spot, board=board)
                )
                self.assertFalse(reused, (n, st, result))
                if source == "river8":
                    source = self.expected_river(session, spot, HOLE, result)
                self.assertEqual(result["source"], source)
                if source in ("value7", "value8") and selection.get("postflop"):
                    detail = result["model_detail"]
                    policy = selection["postflop"]["policy"][st - 3]
                    self.assertEqual(detail["guard"], policy["guard"])
                    self.assertEqual(detail["margin"], policy["margin"])
                    if "adaptive" in policy.get("blend", {}):
                        self.assertTrue(detail["adaptive"])
                        floor = policy["blend"]["adaptive"]["floor"]
                        self.assertTrue(
                            floor <= detail["population_share"] <= 1 - floor
                        )
                if source == "river8":
                    configured = json.loads(MANIFEST.read_text())["8"]
                    self.assertEqual(
                        result["model_detail"].get("projected_river", False),
                        configured.get("projected_river", False),
                    )
                    self.assertLessEqual(result["model_detail"]["gap_bb"], 0.10)
                self.assertTrue(live._legal_model_action(spot, result))
                self.assertTrue(engine.action_text(result))
                repeated, _ = play(spot, self.model, board, backup(spot, board=board))
                self.assertEqual(result["action"], repeated["action"])
                self.assertEqual(result["model_detail"], repeated["model_detail"])
                self.assertEqual(result["dealt_in"], n)
                self.assertEqual(result["pot"], spot.request["pot"])
                print(
                    n,
                    st,
                    source,
                    round(result["timing"]["worker_ms"], 2),
                    "ms",
                    flush=True,
                )

    def test_corrupt_response(self):
        self.warm(7)
        spot = spot_for(7, 4)
        result, _ = self.model.advise(spot, HOLE, BOARD[:4])
        self.assertTrue(wide.matches_result(spot, result, False))
        for bad in (
            {"source": "value8"},
            {"source": "river8"},
            {"street": "preflop"},
            {"pot": -1},
            {"dealt_in": 8},
            {"legal": {**result["legal"], "call": None}},
            {"action": {"type": "check"}},
        ):
            self.assertFalse(wide.matches_result(spot, {**result, **bad}, False))
        call = result["legal"]["call"]
        move = {"type": "call", **call, "all_in": False}
        self.assertTrue(wide.matches_result(spot, {**result, "action": move}, False))
        for change in (
            {"added": call["added"] + 1},
            {"to": call["to"] + 1},
            {"all_in": True},
        ):
            self.assertFalse(
                wide.matches_result(
                    spot, {**result, "action": {**move, **change}}, False
                )
            )
        lo = result["legal"]["raise"]["min_to"]
        move = {"type": "raise", "to": lo, "all_in": False}
        self.assertTrue(wide.matches_result(spot, {**result, "action": move}, False))
        self.assertFalse(
            wide.matches_result(
                replace(spot, visible_raise=False), {**result, "action": move}, False
            )
        )
        for change in ({"to": lo - 1}, {"all_in": True}, {"to": float(lo)}):
            self.assertFalse(
                wide.matches_result(
                    spot, {**result, "action": {**move, **change}}, False
                )
            )

    def test_large_pot(self):
        from bench_wide import large_pot

        self.warm(8)
        configured = json.loads(MANIFEST.read_text())["8"]
        for st in (3, 4):
            spot = large_pot(st)
            r, _ = self.model.advise(spot, HOLE, BOARD[:st])
            self.assertEqual(r["source"], "value8")
            self.assertEqual(
                r["model_detail"]["rollout_samples"] > 0,
                configured.get("large_pot_search", False),
            )
            self.assertTrue(wide.matches_result(spot, r, False))

    def test_changed_history_and_independent_calculator(self):
        self.warm(8)
        spot = spot_for(8, 4)
        for key in (
            "currentBet",
            "lastRaiseIncrement",
            "buttonSeat",
            "streetOpeningIndex",
            "smallBlind",
            "bigBlind",
            "pot",
            "actingIndex",
            "phase",
            "stackStart",
            "actedThisStreet",
            "players",
            "actionHistory",
        ):
            state = copy.deepcopy(spot.request)
            if key == "phase":
                state[key] = "river"
            elif key == "stackStart":
                state[key][0] += 1
            elif key == "actedThisStreet":
                state[key][0] = True
            elif key == "players":
                state[key][0]["stack"] -= 1
            elif key == "actionHistory":
                state[key][2]["seat"] = 5
            else:
                state[key] += 1
            result, _ = self.model.advise(replace(spot, request=state), HOLE, BOARD[:4])
            self.assertIsNone(result, key)
        calc = Calculator()
        try:
            moves, _ = calculate_batch([spot], list(HOLE), list(BOARD[:4]), worker=calc)
            self.assertEqual(moves[0]["source"], "poker_calculations")
            legacy = replace(
                spot,
                request={k: v for k, v in spot.request.items() if k != "actionHistory"},
            )
            fallback, reused = play(legacy, self.model, worker=calc)
            self.assertEqual(fallback["source"], "poker_calculations")
            self.assertFalse(reused)
        finally:
            calc.close()

    def test_multiway_and_public_ranges(self):
        session = self.warm(8)
        spot = spot_for(8, 5, three_way=True)
        r, _ = self.model.advise(spot, HOLE, BOARD)
        self.assertEqual(r["source"], "value8")
        if session.river:
            spot = spot_for(8, 5)
            a, _ = self.model.advise(spot, HOLE, BOARD)
            b, _ = self.model.advise(spot, ("As", "Ks"), BOARD)
            for hole, result in ((HOLE, a), (("As", "Ks"), b)):
                self.assertEqual(
                    result["source"], self.expected_river(session, spot, hole, result)
                )
                if result["source"] == "river8":
                    for bad in (None, -1, 1 << 32, False):
                        altered = {
                            **result,
                            "model_detail": {
                                **result["model_detail"],
                                "range_crc": bad,
                            },
                        }
                        self.assertFalse(wide.matches_result(spot, altered, True))
            if a["source"] == b["source"] == "river8":
                self.assertEqual(
                    a["model_detail"]["range_crc"], b["model_detail"]["range_crc"]
                )

    def test_timeout(self):
        session = self.warm(8)
        spot = spot_for(8, 5)
        gate = Event()
        try:
            with (
                patch.object(
                    session, "_exchange", side_effect=lambda data: gate.wait(2) or {}
                ),
                patch.object(wide, "RIVER_SECONDS", 0.025),
            ):
                result, reused = play(
                    spot, self.model, BOARD, backup(spot, board=BOARD)
                )
                self.assertTrue(reused)
                self.assertEqual(result["source"], "poker_calculations")
                self.assertTrue(session.closed.is_set())
        finally:
            gate.set()


if __name__ == "__main__":
    unittest.main()
