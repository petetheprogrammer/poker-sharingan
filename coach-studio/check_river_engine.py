"""Read-only local Coach routing tests. No account, screen or game connection."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import wide_engine as wide


def digest(data):
    return hashlib.sha256(data).hexdigest()


class RiverPackages(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.manifest = root / "check" / "promotion" / "release.json"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_bytes(b"original")
        self.record = self.manifest.with_name("river-verified.json")
        self.folder = root / "bin" / "river-fixture"
        self.folder.mkdir(parents=True)
        self.worker = self.folder / "coach-wide-river.exe"
        self.worker.write_bytes(b"local-worker")
        self.data = {
            "version": 1,
            "release": digest(b"original"),
            "package": "fixture",
            "turn": wide.TURN_CHECKSUM,
            "engine": digest(b"local-worker"),
            "profiles": {},
        }
        self.settings = {}
        for n in (7, 8):
            data = f"network for {n}".encode()
            (self.folder / f"river-{n}.bin").write_bytes(data)
            extra = {} if n == 7 else {"extend_river": True, "river_time_ms": 560}
            self.data["profiles"][str(n)] = {
                "signature": n * 3,
                "iterations": n * 100,
                "model": digest(data),
                "options": extra,
                "rule": {"blend": 0.75},
            }
            self.settings[n] = dict(players=n, iterations=n * 100, signature=n * 3)
        self.settings[8]["turn_tree"] = "verified-turn"
        self.enterContext(patch.multiple(wide, ROOT=root, RELEASE=self.manifest))
        self.pin()

    def pin(self):
        raw = json.dumps(self.data).encode()
        self.record.write_bytes(raw)
        self.enterContext(patch.object(wide, "RIVER_CHECKSUM", digest(raw)))

    def choose(self, n):
        return wide._river_worker(self.manifest, self.settings[n])

    def test_both_seat_counts_keep_the_original_config(self):
        before = deepcopy(self.settings)
        for n in (7, 8):
            exe, options = self.choose(n)
            self.assertEqual(exe, self.worker)
            self.assertEqual(Path(options["river_model"]["file"]), self.folder / f"river-{n}.bin")
            self.assertEqual("turn_tree" in options, n == 8)
        self.assertEqual(before, self.settings)
        self.assertIsNone(wide._river_worker(self.manifest, {"players": 6}))

    def test_requires_turn_and_correct_profile(self):
        self.settings[8].pop("turn_tree")
        self.assertIsNone(self.choose(8))
        self.settings[7]["signature"] += 1
        self.assertIsNone(self.choose(7))

    def test_does_not_load_for_another_or_modified_release(self):
        other = self.manifest.with_name("other.json")
        other.write_bytes(self.manifest.read_bytes())
        self.assertIsNone(wide._river_worker(other, self.settings[8]))
        self.manifest.write_bytes(b"replacement")
        self.assertIsNone(self.choose(8))

    def test_corrupt_file_rollback_is_local_to_that_profile(self):
        (self.folder / "river-7.bin").write_bytes(b"mismatch")
        self.assertIsNone(self.choose(7))
        self.assertIsNotNone(self.choose(8))
        self.worker.write_bytes(b"wrong-version")
        self.assertIsNone(self.choose(8))

    def test_missing_or_tampered_record(self):
        self.record.write_bytes(self.record.read_bytes() + b" ")
        self.assertIsNone(self.choose(8))
        self.record.unlink()
        self.assertIsNone(self.choose(7))

    def test_options_cannot_replace_table_or_change_turn_tree(self):
        for field in ("turn_tree", "file", "players", "values"):
            self.data["profiles"]["8"]["options"] = {
                field: "fake",
                "extend_river": True,
                "river_time_ms": 550,
            }
            self.pin()
            self.assertIsNone(self.choose(8))

    def test_timeout_is_bounded(self):
        for bad in (-1, 0, 700, 10000):
            self.data["profiles"]["8"]["options"]["river_time_ms"] = bad
            self.pin()
            self.assertIsNone(self.choose(8))

    def test_river_start_failure_falls_back_to_known_turn_or_seven(self):
        for n in (7, 8):
            profile = dict(self.settings[n])
            profile.pop("turn_tree", None)
            optional = ("turn-engine", self.settings[n]) if n == 8 else None
            with (
                patch.object(wide, "selection", return_value=("base", profile, n == 8)),
                patch.object(wide, "_turn_worker", return_value=optional),
                patch.object(
                    wide._Session, "_load", side_effect=[ValueError("bad"), None]
                ) as launch,
            ):
                session = wide._Session(self.manifest, n)
                try:
                    self.assertTrue(session.ready.wait(2))
                    self.assertFalse(session.failed)
                    self.assertFalse(session.using_river_model)
                    self.assertEqual(session.using_turn, n == 8)
                    seen = [call.args[0] for call in launch.call_args_list]
                    self.assertEqual(seen, [self.worker, "turn-engine" if n == 8 else "base"])
                finally:
                    session.close()
                    session.thread.join(2)

    def test_failed_river_does_not_disable_the_turn_worker(self):
        engine = wide.WideEngine(self.manifest)
        failed = Mock(count=8, using_river_model=True, using_turn=True, failed=True)
        failed.closed.is_set.return_value = True
        engine._session = failed
        with patch.object(wide, "_Session") as new:
            engine.warm(8)
            self.assertEqual(new.call_args.kwargs, {"allow_turn": True, "allow_river": False})
        engine.close()


class RiverDecisions(unittest.TestCase):
    def sample(self, n, live, source):
        players = [dict(folded=i >= live, committedThisStreet=0, stack=8500) for i in range(n)]
        state = dict(phase="river", currentBet=0, players=players, pot=500)
        spot = SimpleNamespace(request=state, call_amount=0, visible_raise=True)
        decision = dict(
            legal=dict(check=True, fold=False, call=None),
            action={"type": "check"},
            source=source,
            pot=500,
            street="river",
            dealt_in=n,
            search_fallback=False,
        )
        return spot, decision

    def test_eligible_river_boundaries_and_invalid_model_values(self):
        for n in (7, 8):
            for live in range(2, n + 1):
                spot, result = self.sample(n, live, f"value{n}")
                values = dict(
                    prior=3, choice=1, channel=3, gain_bb=0.4, spread_bb=0.12, edge_bb=0.28
                )
                result["model_detail"] = {"river_model": values}
                self.assertEqual(wide.matches_result(spot, result, False), live <= 4)
                values["gain_bb"] = float("nan")
                self.assertFalse(wide.matches_result(spot, result, False))
                values["gain_bb"] = 0.4
                spot.request["phase"] = result["street"] = "turn"
                self.assertFalse(wide.matches_result(spot, result, False))

    def test_hu_gap_uses_real_target(self):
        spot, result = self.sample(8, 2, "river8")
        note = dict(
            gap_bb=0.008,
            target_bb=0.009,
            range_crc=3,
            frequency=0.98,
            meets_target=True,
            continued=True,
        )
        result["model_detail"] = note
        self.assertTrue(wide.matches_result(spot, result, True))
        note["gap_bb"] = 0.010
        self.assertFalse(wide.matches_result(spot, result, True))
        note["gap_bb"] = 0.007
        note["meets_target"] = False
        self.assertFalse(wide.matches_result(spot, result, True))


if __name__ == "__main__":
    unittest.main()
