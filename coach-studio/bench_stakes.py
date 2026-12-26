"""Exercise identical public decisions at several nominal stakes.

Use a staged local engine. Keep the draw and hole cards fixed across stakes,
disable final river search to test the underlying postflop strategy and
verify the action price independently. No capture or table input.
"""

import argparse
import hashlib
import json
import random
from collections import Counter
from dataclasses import replace

from bench_wide import DECK, synthetic, wide
from live_stats import matches_table
from verified_live import _legal_model_action

BLINDS = (100, 50, 500)


def facing_raise(bb, size=250):
    """One opening raise and six folds, with the big blind to act."""
    spot = synthetic(8, 0, 0, False, bb, False)
    d = spot.request
    amount = (size * bb) // 100
    d.update(
        buttonSeat=6,
        streetOpeningIndex=1,
        currentBet=amount,
        lastRaiseIncrement=amount - bb,
        actedThisStreet=[False] + [True] * 7,
        actionHistory=[
            {"seat": 7, "type": "post_sb", "to": bb // 2},
            {"seat": 0, "type": "post_bb", "to": bb},
            {"seat": 1, "type": "raise", "to": amount},
            *[{"seat": i, "type": "fold"} for i in range(2, 8)],
        ],
    )
    for i, p in enumerate(d["players"]):
        chips = {0: bb, 1: amount, 7: bb // 2}.get(i, 0)
        p.update(
            committedThisStreet=chips,
            totalCommittedHand=chips,
            folded=i > 1,
            stack=100 * bb - chips,
        )
    d["pot"] = bb + amount + bb // 2
    return replace(spot, call_amount=amount - bb)


def sample(street, mode, bb):
    s = (
        facing_raise(bb, 274 if mode == "resized" else 250)
        if not street
        else synthetic(8, street, 0, False, bb, False)
    )
    d = s.request
    if mode in ("folded", "live", "short", "deep", "edge"):
        index = 2 if mode == "folded" else 0
        assert d["players"][index]["folded"] == (mode == "folded")
        delta = {"short": -75, "deep": 91, "edge": -50}.get(mode, 35) * bb
        d["stackStart"][index] += delta
        d["players"][index]["stack"] += delta
    if not (matches_table(s) and wide.eligible(s)):
        raise RuntimeError("Inconsistent synthetic hand")
    return s


def check_line(engine, street, mode, cards, metrics, guarded=False):
    hole, board = tuple(cards[:2]), tuple(cards[2:])
    enabled = mode in ("exact", "folded")
    calls = []
    for bb in BLINDS:
        s = sample(street, mode, bb)
        result, error = engine.advise(s, hole, board)
        if error:
            if error == "Outside trained tree":
                metrics["declined"] += 1
                continue
            raise RuntimeError(error)
        if not _legal_model_action(s, result):
            raise ValueError("Returned an inconsistent chip amount")
        detail = result.get("model_detail") or {}
        signal = detail.get("correction_supported" if street else "price_matched")
        if signal is True and not enabled:
            raise ValueError("Changed prices were treated as exact")
        if guarded:
            expected = enabled or mode in ("live", "edge")
            if detail.get("price_supported") is not expected:
                raise ValueError(("Unexpected stack transfer", mode, detail))
            if not expected and detail.get("opening_adjusted"):
                raise ValueError("A changed price or unsupported stack changed the policy")
            if expected and not enabled:
                metrics["transferred"] += 1
            metrics["adjustments"] += int(bool(detail.get("opening_adjusted")))
        if signal:
            metrics["supported"] += 1
        act = result["action"]
        calls.append((bb, act, signal, result["source"]))
        metrics["checked"] += 1
    if not enabled and not (guarded and mode in ("live", "edge")):
        return
    if calls and len(calls) != len(BLINDS):
        raise ValueError("Changing denomination changed coverage")
    if not calls:
        return
    _, original, first, source = calls[0]
    for bb, action, supported, current in calls[1:]:
        if (
            first != supported
            or original["type"] != action["type"]
            or source != current
        ):
            raise ValueError((street, mode, calls))
        if abs(bb * original.get("to", 0) / 100 - action.get("to", 0)) > 1.0:
            raise ValueError("Raise sizes differ by more than one chip")
        metrics["matched"] += 1


def run(profile, count, seed):
    record = json.loads(profile.read_bytes())
    rules = record["8"]["postflop"]["policy"]
    rng = random.Random(seed)
    engine = wide.WideEngine(profile)
    engine._salt = seed.to_bytes(16, "little")
    stats = {}
    try:
        session = engine.warm(8)
        if not session.ready.wait(25) or session.closed.is_set():
            raise RuntimeError("Desktop worker unavailable")
        session.river = False
        for street in (0, 3, 4, 5):
            needed = (
                "defense" in rules[0] if not street else "adjust" in rules[street - 3]
            )
            modes = ["exact", "folded", "live"]
            guarded = not street and needed and record["worker"] in {
                "coach-wide-guarded.exe", "coach-wide-bounded.exe",
                "coach-wide-retained.exe",
            }
            if street == 0:
                modes.append("resized")
                if guarded:
                    modes.extend(["edge", "short", "deep"])
            for mode in modes:
                metrics = Counter()
                for _ in range(count):
                    check_line(
                        engine, street, mode, rng.sample(DECK, street + 2), metrics, guarded
                    )
                if mode in ("exact", "folded") and (
                    not metrics["matched"] or (needed and not metrics["supported"])
                ):
                    raise ValueError((street, mode, dict(metrics)))
                if guarded and mode in ("live", "edge") and not metrics["transferred"]:
                    raise ValueError(("No valid stack transfer", mode))
                stats[f"{street}-{mode}"] = dict(metrics)
    finally:
        engine.close()
    return {
        "manifest_sha256": hashlib.sha256(profile.read_bytes()).hexdigest(),
        "seed": seed,
        "count": count,
        "blinds": list(BLINDS),
        "lines": stats,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("name")
    p.add_argument("--model", default="release")
    p.add_argument("--count", type=int, default=64)
    p.add_argument("--seed", type=int, default=9812179031)
    a = p.parse_args()
    if (
        not all(s.replace("-", "").isalnum() for s in (a.name, a.model))
        or not 1 <= a.count <= 1024
    ):
        raise ValueError("Choose local names and a valid sample count")
    target = wide.RELEASE.with_name(a.name + ".json")
    if target.exists():
        raise FileExistsError(target)
    report = run(wide.RELEASE.with_name(a.model + ".json"), a.count, a.seed)
    with target.open("x", encoding="utf8") as f:
        json.dump(report, f, indent=2)
    print(json.dumps(report["lines"]))
