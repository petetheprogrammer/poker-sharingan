"""Measure the desktop path conditional on the solver actually being eligible.

The wide benchmark measures unselected coverage separately. These hands are
enriched for search requests and never used to train or select a policy.
"""

import argparse
import hashlib
import json
import math
import random
import time
from collections import Counter
from unittest.mock import patch

from bench_wide import DECK, _legal_model_action, percentiles, river_line, wide


def eligible(profile, detail):
    limit = profile["river_evidence_limit"]
    rule = profile["postflop"]["policy"][2]["blend"]["adaptive"]
    if "signals" in rule:
        return detail["public_evidence"] <= limit
    boundary = rule["floor"] + (1 - 2 * rule["floor"]) / (
        1 + math.exp(-rule["bias"] - rule["rate"] * limit)
    )
    return detail["population_share"] <= boundary


def time_search(path, count, seed):
    profile = json.loads(path.read_text(encoding="utf8"))["8"]
    if not profile["river"] or "river_evidence_limit" not in profile:
        raise ValueError("Choose a staged configuration with selective river search")
    model = wide.WideEngine(path)
    model._salt = seed.to_bytes(16, "little")
    rng = random.Random(seed)
    stats = Counter()
    rows = []
    try:
        session = model.warm(8)
        if (
            not session
            or not session.ready.wait(20)
            or session.closed.is_set()
            or not session.river
        ):
            raise RuntimeError("River worker failed to load")
        # The input hands use different blind levels. Eligibility is decided
        # from the public line before observing the computed river action.
        for i in range(count * 600):
            bb = (50, 100, 500)[i % 3]
            spot = river_line(bb, False, i % 50)
            cards = rng.sample(DECK, 7)
            args = (spot, tuple(cards[:2]), tuple(cards[2:]))
            with patch.object(session, "river", False):
                plain, err = model.advise(*args)
            stats["screened"] += 1
            if err == "Outside trained tree":
                stats["unsupported"] += 1
                continue
            if err or not plain:
                raise ValueError(f"Failed to check betting evidence: {err}")
            if plain["source"] != "value8":
                stats["unavailable"] += 1
                continue
            requested = eligible(profile, plain["model_detail"])
            if not requested and stats["skipped_checked"] >= count:
                continue
            t = time.perf_counter()
            solved, err = model.advise(*args)
            ms = 1000 * (time.perf_counter() - t)
            if err or not solved or not _legal_model_action(spot, solved):
                raise ValueError(f"Unverified answer: {err}")
            if not requested or solved["source"] != "river8":
                if (
                    not solved["search_fallback"]
                    or solved["action"] != plain["action"]
                    or solved["model_detail"] != plain["model_detail"]
                ):
                    raise ValueError("Unselected solve changed the guarded decision")
                stats["fallback" if requested else "skipped_checked"] += 1
                continue
            gap = solved["model_detail"]["gap_bb"]
            if (
                not 0 <= gap <= 0.10
                or solved["search_fallback"]
                or ms >= wide.RIVER_SECONDS * 1000
            ):
                raise ValueError("Unverified solver gap or latency")
            rows.append(
                {
                    "index": i,
                    "bb": bb,
                    "gap_bb": gap,
                    "ms": ms,
                    "changed": solved["action"] != plain["action"],
                }
            )
            if len(rows) % 12 == 0:
                print(len(rows), stats["screened"], round(ms, 2), flush=True)
            if len(rows) == count:
                break
    finally:
        model.close()
    if len(rows) != count or stats["skipped_checked"] < count:
        raise ValueError(f"Insufficient search observations ({len(rows)} of {count})")
    summary = {
        "requested_success": len(rows),
        "skipped_checked": stats["skipped_checked"],
        "milliseconds": percentiles([r["ms"] for r in rows]),
        "gap_bb": percentiles([r["gap_bb"] for r in rows]),
        "stakes": dict(Counter(r["bb"] for r in rows)),
        "different_actions": sum(int(r["changed"]) for r in rows),
    }
    return {
        "manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "seed": seed,
        "summary": summary,
        "screening": dict(stats),
        "rows": rows,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("name")
    p.add_argument("--model", default="release")
    p.add_argument("--count", type=int, default=72)
    p.add_argument("--seed", type=int, default=10420261229)
    a = p.parse_args()
    if (
        not all(k.replace("-", "").isalnum() for k in (a.name, a.model))
        or not 1 <= a.count <= 256
    ):
        raise ValueError("Use local labels and 1 to 256 river decisions")
    output = wide.RELEASE.with_name(a.name + ".json")
    if output.exists():
        raise FileExistsError(output)
    data = time_search(wide.RELEASE.with_name(a.model + ".json"), a.count, a.seed)
    with output.open("x", encoding="utf8") as stream:
        json.dump(data, stream, indent=2)
    print(data["summary"], data["screening"])
