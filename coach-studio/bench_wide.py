"""Time local wide-table routes on synthetic, price-verified inputs. No screen access."""

import argparse
import copy
import hashlib
import json
import math
import random
import time
from collections import Counter
from dataclasses import replace
from functools import lru_cache

from check_live_search import spot_for

# isort: split
import wide_engine as wide
from live_stats import matches_table
from verified_live import _legal_model_action

DECK = tuple(r + s for r in "23456789TJQKA" for s in "cdhs")
PRICES = (0, 138, 276, 412, 550)
# The small blind also paid the 2.5 BB raise in the three-way case. Use
# adjacent even chip sizes to preserve the full line at 0.25/0.50 stakes.
MULTI_PRICES = (0, 188, 376, 562, 750)


@lru_cache(maxsize=64)
def template(n, street, price, multi):
    return spot_for(n, street, price, three_way=multi)


def synthetic(n, street, price, multi, bb, uneven):
    """Scale every chip field, preserving the truth in the event stream."""
    src = template(n, street, price if street else 0, multi)
    state = copy.deepcopy(src.request)

    def units(chips):
        assert (chips * bb) % 100 == 0
        return chips * bb // 100

    for k in ("pot", "currentBet", "smallBlind", "bigBlind", "lastRaiseIncrement"):
        state[k] = units(state[k])
    for step in state["actionHistory"]:
        if "to" in step:
            step["to"] = units(step["to"])
    for i, p in enumerate(state["players"]):
        for k in ("committedThisStreet", "totalCommittedHand"):
            p[k] = units(p[k])
        state["stackStart"][i] = (45 + 17 * i if uneven else 100) * bb
        p["stack"] = state["stackStart"][i] - p["totalCommittedHand"]
    spot = replace(src, request=state, call_amount=units(src.call_amount))
    assert matches_table(spot) and wide.eligible(spot)
    return spot


def large_pot(street, price=0, bb=100, uneven=False):
    """Add a legal 8 BB three-bet and 20.38 BB four-bet to a tracked opening."""
    if street not in (3, 4) or price not in (0, 1362, 2063, 4126):
        raise ValueError("Unexpected probe line")
    src = synthetic(8, street, 0, False, bb, uneven)
    state = src.request
    history = state["actionHistory"]
    assert history[9] == {"seat": 7, "type": "call"}
    history[9:9] = [
        {"seat": 7, "type": "raise", "to": 8 * bb},
        {"seat": 0, "type": "raise", "to": 2038 * bb // 100},
    ]
    cost = (price * bb + 50) // 100
    if cost:
        history[-1] = {"seat": 7, "type": "bet", "to": cost}
    state.update(currentBet=cost, lastRaiseIncrement=cost or bb)
    for seat in (0, 7):
        paid = cost if seat == 7 else 0
        total = 2038 * bb // 100 + paid
        state["players"][seat].update(
            stack=state["stackStart"][seat] - total,
            committedThisStreet=paid,
            totalCommittedHand=total,
        )
    state["pot"] = sum(p["totalCommittedHand"] for p in state["players"])
    stack = state["players"][0]["stack"]
    spot = replace(src, call_amount=min(stack, cost), visible_raise=stack > cost)
    assert matches_table(spot) and wide.eligible(spot)
    return spot


def river_line(bb, uneven, index):
    """A heads-up river reached through one or two observed bets and calls."""
    src = synthetic(8, 5, 0, False, bb, uneven)
    state = src.request
    history = state["actionHistory"]
    assert [h["type"] for h in history[10:]] == ["check"] * 5
    del history[10:]
    # Signed percentages describe who led the street. Positive means the
    # big blind checked and called, negative means they bet and we called.
    paths = (
        (25, 0),
        (50, 0),
        (0, 75),
        (33, 50),
        (75, 33),
        (-33, 0),
        (0, -50),
        (-75, -75),
        (25, -100),
        (-100, 25),
    )
    path = paths[index % len(paths)]
    pot = state["pot"]
    paid = 0
    for pct in path:
        if pct >= 0:
            history.append({"seat": 7, "type": "check"})
        if not pct:
            history.append({"seat": 0, "type": "check"})
            continue
        size = (abs(pct) * pot + 50) // 100
        bettor, caller = (0, 7) if pct > 0 else (7, 0)
        history.extend(
            [
                {"seat": bettor, "type": "bet", "to": size},
                {"seat": caller, "type": "call"},
            ]
        )
        pot += 2 * size
        paid += size
    price = (pot * (0, 25, 50, 75, 100)[(index // len(paths)) % 5] + 50) // 100
    history.append(
        {"seat": 7, "type": "bet", "to": price}
        if price
        else {"seat": 7, "type": "check"}
    )
    for seat in (0, 7):
        player = state["players"][seat]
        contribution = price if seat == 7 else 0
        player["committedThisStreet"] = contribution
        player["totalCommittedHand"] += paid + contribution
        player["stack"] -= paid + contribution
        assert player["stack"] > 0
    state.update(currentBet=price, lastRaiseIncrement=price or bb, pot=pot + price)
    assert sum(p["totalCommittedHand"] for p in state["players"]) == state["pot"]
    spot = replace(
        src,
        call_amount=min(state["players"][0]["stack"], price),
        visible_raise=state["players"][0]["stack"] > price,
    )
    assert matches_table(spot) and wide.eligible(spot)
    return spot


def percentiles(xs):
    if not xs:
        return {}
    xs = sorted(xs)
    return {
        f"p{k}": round(xs[math.ceil(len(xs) * k / 100) - 1], 4)
        for k in (50, 95, 99, 100)
    }


def run(profile, count, seed):
    results = {
        "manifest_sha256": hashlib.sha256(profile.read_bytes()).hexdigest(),
        "seed": seed,
        "rows": [],
    }
    for n in (7, 8):
        rng = random.Random(seed + n)
        model = wide.WideEngine(profile)
        model._salt = seed.to_bytes(16, "little")
        try:
            t0 = time.perf_counter()
            session = model.warm(n)
            if not session.ready.wait(25) or session.closed.is_set():
                raise RuntimeError("Worker did not load")
            results[f"load{n}_ms"] = round((time.perf_counter() - t0) * 1e3, 2)
            cases = [
                (0, False, False),
                (3, False, False),
                (4, False, False),
                (5, True, False),
                (5, False, False),
            ]
            if n == 8:
                cases += [(3, False, True), (4, False, True), (5, False, True)]
            for st, multi, large in cases:
                for i in range(count):
                    bb = (50, 100, 500)[i % 3]
                    uneven = bool(i % 2) if not large else bool((i // 4) % 2)
                    sizes = MULTI_PRICES if multi else PRICES
                    price = sizes[i % len(sizes)]
                    if large and st == 5:
                        spot = river_line(bb, uneven, i)
                    elif large:
                        spot = large_pot(st, (0, 1362, 2063, 4126)[i % 4], bb, uneven)
                    else:
                        spot = synthetic(n, st, price, multi, bb, uneven)
                    cards = rng.sample(DECK, 2 + st)
                    start = time.perf_counter()
                    result, error = model.advise(
                        spot, tuple(cards[:2]), tuple(cards[2:])
                    )
                    ms = (time.perf_counter() - start) * 1e3
                    row = {
                        "players": n,
                        "street": st,
                        "three_way": multi,
                        "large": large and st != 5,
                        "prior_bets": large and st == 5,
                        "bb": bb,
                        "uneven": uneven,
                        "price": spot.call_amount,
                        "milliseconds": round(ms, 4),
                        "engine": (result or {}).get("source"),
                        "fallback": error,
                    }
                    if result:
                        detail = result.get("model_detail") or {}
                        row["rollout_samples"] = detail.get("rollout_samples", 0)
                        row["rollout_changed"] = detail.get("rollout_changed", False)
                        if row["rollout_samples"] and (n != 8 or not large or uneven):
                            raise ValueError(
                                "Lookahead outside the matched stack and pot domain"
                            )
                        if not _legal_model_action(spot, result):
                            raise ValueError("Invalid returned action")
                        if result["source"] == "river8":
                            gap = result["model_detail"]["gap_bb"]
                            assert 0 <= gap <= 0.10 and n == 8 and st == 5 and not multi
                            row["gap_bb"] = gap
                        if n == 8 and st == 5 and not multi:
                            row["population_share"] = detail.get("population_share")
                        row["search_miss"] = result.get("search_fallback", False)
                    results["rows"].append(row)
                rows = results["rows"][-count:]
                print(
                    n,
                    st,
                    "3way"
                    if multi
                    else "prior bets"
                    if large and st == 5
                    else "large"
                    if large
                    else "",
                    dict(Counter(r["engine"] or r["fallback"] for r in rows)),
                    percentiles([r["milliseconds"] for r in rows]),
                    flush=True,
                )
        finally:
            model.close()
    results["summary"] = {}
    for label in sorted({r["engine"] or r["fallback"] for r in results["rows"]}):
        subset = [r for r in results["rows"] if (r["engine"] or r["fallback"]) == label]
        results["summary"][label] = {
            "n": len(subset),
            "milliseconds": percentiles([r["milliseconds"] for r in subset]),
            "gap_bb": percentiles([r["gap_bb"] for r in subset if "gap_bb" in r]),
        }
    return results


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output")
    p.add_argument("--model", default="release")
    p.add_argument("--count", type=int, default=120)
    p.add_argument("--seed", type=int, default=10420261217)
    a = p.parse_args()
    if (
        not all(k.replace("-", "").isalnum() for k in (a.output, a.model))
        or not 1 <= a.count <= 1000
    ):
        raise ValueError("Use local names and a positive per-line count")
    path = wide.RELEASE.with_name(a.output + ".json")
    if path.exists():
        raise ValueError("Choose a fresh output")
    report = run(wide.RELEASE.with_name(a.model + ".json"), a.count, a.seed)
    with path.open("x", encoding="utf8") as f:
        json.dump(report, f, indent=2)
    print("Cold load ms", report["load7_ms"], report["load8_ms"])
    print("Saved", path)


if __name__ == "__main__":
    main()
