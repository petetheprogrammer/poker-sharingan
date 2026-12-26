"""Compare two pinned local binaries on repeated and previously unseen boards."""

import json
import random
from unittest.mock import patch

import bench_wide as bench
import wide_engine as wide

REPORTS = wide.ROOT / "check/promotion"
SEED = 410261221
TEXTURES = [
    ("2c", "2d", "2h", "2s", "3s"),
    ("Ts", "Th", "Td", "8h", "7s"),
    ("Ad", "Kd", "Qd", "Jd", "Td"),
    ("2h", "9h", "6c", "6h", "2s"),
    ("2h", "Td", "6c", "Js", "As"),
]


def series():
    rng = random.Random(SEED)
    for i in range(36):
        board = TEXTURES[i] if i < len(TEXTURES) else tuple(rng.sample(bench.DECK, 5))
        spot = bench.synthetic(
            8, 5, bench.PRICES[i % 5], False, (50, 100, 500)[i % 3], bool(i % 2)
        )
        holes = rng.sample([card for card in bench.DECK if card not in board], 4)
        yield spot, tuple(holes[:2]), board
        yield spot, tuple(holes[2:]), board


def collect(exe, cfg):
    rows = []
    times = []
    engine = wide.WideEngine()
    engine._salt = SEED.to_bytes(16, "little")
    with patch.object(wide, "selection", return_value=(exe, cfg, True)):
        try:
            session = engine.warm(8)
            if not session.ready.wait(25) or session.closed.is_set():
                raise RuntimeError("Worker did not load")
            for i, (spot, hole, board) in enumerate(series()):
                result, error = engine.advise(spot, hole, board)
                if error or not result or not bench._legal_model_action(spot, result):
                    raise RuntimeError(
                        f"Invalid decision {i} with {exe.name} ({error})"
                    )
                if result["source"] != "river8":
                    raise RuntimeError(
                        f"Expected an unrestricted river decision at {i}"
                    )
                times.append(result.pop("timing")["worker_ms"])
                if (
                    i % 2
                    and result["model_detail"]["range_crc"]
                    != rows[-1]["model_detail"]["range_crc"]
                ):
                    raise RuntimeError("Actor's cards affected the public range")
                rows.append(result)
        finally:
            engine.close()
            session.thread.join(3)
            if session.thread.is_alive():
                raise RuntimeError("Previous worker is still running")
    return rows, bench.percentiles(times)


def main():
    before = wide._read(REPORTS / "adaptive-pilot.json")
    name = REPORTS / "memo-pilot.json"
    after = wide._read(name)
    if {**before, "worker_sha256": after["worker_sha256"]} != after:
        raise ValueError("Policy data must remain identical")
    old = wide.ROOT / "bin/coach-wide-adaptive.exe"
    wide._check(old, before["worker_sha256"])
    new, cfg, enabled = wide.selection(name, 8)
    if not enabled or "river_evidence_limit" in cfg:
        raise ValueError("Expected the unrestricted search study")
    rows, unoptimized = collect(old, cfg)
    other, memoized = collect(new, cfg)
    if rows != other:
        raise ValueError("Range, action or decision diagnostics changed")
    report = {
        "exact_matches": len(rows),
        "separate_boards": len(rows) // 2,
        "worker_before": before["worker_sha256"],
        "worker_after": after["worker_sha256"],
        "before_ms": unoptimized,
        "after_ms": memoized,
    }
    with (REPORTS / "river-cache-results.json").open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    print(json.dumps(report))


if __name__ == "__main__":
    main()
