"""One local, read-only CFR worker per Coach session. No screen or player IDs."""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "eight-seat-tables"
RELEASE = ROOT / "check" / "promotion" / "release.json"
RECOVERY8 = ROOT / "bin/recovery8-4105857755"
LABELS = {
    "cfr7": "7-player CFR",
    "value7": "7-player CFR + value",
    "cfr8_preflop": "8-player CFR",
    "cfr8": "8-player CFR",
    "value8": "8-player CFR + value",
    "river8": "8-player river search",
}
ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    RuntimeError,
    subprocess.SubprocessError,
)
COLD_SECONDS = 3.0
HAND_SECONDS = 0.35
RIVER_SECONDS = 0.65
IDLE_SECONDS = 120
# The optional turn release is tied to a verified local full-hand benchmark.
# Removing its activation record restores the base worker at the next load.
TURN_CHECKSUM = "a1419a0c3f52a4957f066b2b903b9d9b8a98adc8d18cb6552470755c92082149"
# Each river release pins its exact underlying CFR and turn configurations.
# Renaming river-verified.json leaves the previous workers in service.
RIVER_CHECKSUM = "03652c970c6eea1604d149a92a49c68f3b5320af085fc49695656b7bcaf06822"


def _read(path):
    return json.loads(path.read_text(encoding="utf8"))


def _check(path, expected):
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("Unexpected local model file")


def selection(manifest, count):
    """Use an explicit versioned release. Never select the most recent training file."""
    release = _read(manifest)
    if release["version"] != 1 or count not in (7, 8):
        raise ValueError("Unknown release")
    name = release.get("worker", "coach-wide.exe")
    if name not in (
        "coach-wide.exe",
        "coach-wide-signals.exe",
        "coach-wide-advanced.exe",
        "coach-wide-scaled.exe",
        "coach-wide-guarded.exe",
        "coach-wide-bounded.exe",
        "coach-wide-retained.exe",
    ):
        raise ValueError("Unknown Coach worker")
    exe = ROOT / "bin" / name
    _check(exe, release["worker_sha256"])
    profile = release[str(count)]
    if count == 8:
        exe = RECOVERY8 / "coach8.exe"
        _check(exe, profile["worker_sha256"])
    table = (ROOT / profile["file"]).resolve()
    if (
        not table.is_relative_to(ROOT)
        or table.suffix != ".et8"
        or not table.with_suffix(".et8.avg").is_file()
    ):
        raise ValueError("Missing verified table cache")
    details = {
        "players": count,
        "file": str(table),
        "iterations": profile["iterations"],
        "signature": profile["signature"],
        "style": profile["style"],
        "guard": profile.get("guard", 1.5),
        "margin": profile.get("margin", 0.02),
        "snapshots": [],
        "values": [],
    }
    if count == 7 and profile.get("support") is not None:
        spec = dict(profile["support"])
        chart = (ROOT / spec["file"]).resolve()
        if (
            chart.parent != (ROOT / "check" / "seven-promotion")
            or chart.suffix != ".json"
        ):
            raise ValueError("Missing local preflop supplement")
        _check(chart, spec.pop("sha256"))
        details["support"] = {**spec, "file": str(chart)}
    if count == 8:
        details["projected_river"] = profile.get("projected_river") is True
        if "river_evidence_limit" in profile:
            limit = profile["river_evidence_limit"]
            if (
                not details["projected_river"]
                or not profile.get("river")
                or not profile.get("postflop")
                or type(limit) not in (int, float)
                or not -10 <= limit <= 10
            ):
                raise ValueError("Incorrect river search restrictions")
            details["river_evidence_limit"] = limit
        details["large_pot_search"] = profile.get("large_pot_search") is True
        _check(ROOT / "check/overnight-22/rr-tight.json", profile["base_sha256"])
        folder = RECOVERY8 / "deep-cfr"
        ensemble = (folder / profile["model"]).resolve()
        if not ensemble.is_relative_to(folder):
            raise ValueError("Bad ensemble path")
        info = _read(ensemble / "values.json")
        pins = profile["snapshots_sha256"]
        if (
            len(pins) != 48
            or profile["values_sha256"] != info["sha256"]
            or len(info["sha256"]) != 6
            or info["plain"]
            or info["source"]["table"] != profile["signature"]
            or info["source"]["source_sha256"] != pins[-8:]
        ):
            raise ValueError("Incompatible calibration")
        for i, digest in enumerate(pins, 1):
            path = folder / "balanced48" / f"round-{i:04}.dcn"
            _check(path, digest)
            details["snapshots"].append(str(path))
        for i, digest in enumerate(info["sha256"], 1):
            path = ensemble / f"member-{i:02}.dcn"
            _check(path, digest)
            details["values"].append(str(path))
    # This optional fallback reuses one table. It only applies after a
    # postflop projection failed the stack or size checks, never first.
    has_backup = "projection_backup" in profile
    if has_backup != (count == 8 and name == "coach-wide-retained.exe"):
        raise ValueError("Incorrect projection backup")
    for branch in ("postflop", "projection_backup"):
        if branch not in profile:
            continue
        post = profile[branch]
        if branch == "projection_backup":
            prior = json.dumps(
                post, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
            if (
                "postflop" not in details
                or hashlib.sha256(prior).hexdigest()
                != "4e9bce8da7e883c43cc93ea11f6a5522b5938017803d78d8d3e3a949b8a6a847"
            ):
                raise ValueError("Expected the previously verified eight-seat policy")
        root = RECOVERY8 / "deep-cfr" if count == 8 else ROOT / "check" / "deep-cfr"
        files = []
        if len(post["policy"]) != 3 or not 1 <= len(post["models"]) <= 8:
            raise ValueError("Incomplete postflop strategy")
        for index, item in enumerate(post["models"]):
            streets = [
                street for street, rule in enumerate(post["policy"], 1)
                if rule.get("adjust", {}).get("model") == index
            ]
            folder = (root / item["name"]).resolve()
            if folder.parent != root:
                raise ValueError("Bad local model path")
            meta = _read(folder / "values.json")
            if (
                len(item["sha256"]) != 6
                or meta["sha256"] != item["sha256"]
                or meta["plain"]
                or (
                    meta["layout"] != 0x42454C01
                    and not (
                        name in {
                            "coach-wide-advanced.exe",
                            "coach-wide-scaled.exe",
                            "coach-wide-guarded.exe",
                            "coach-wide-bounded.exe",
                            "coach-wide-retained.exe",
                        }
                        and count == 8
                        and post.get("proof")
                        and (
                            (meta["layout"] == 0x42454C02 and meta.get("hidden") == [256, 128])
                            or (
                                len(streets) == 1
                                and meta["layout"] == 0x41445630 + streets[0]
                                and meta.get("encoding") == "conditional-advantage-v1"
                            )
                        )
                    )
                )
                or meta["source"]["table"] != profile["signature"]
                or meta["source"].get("players", 8) != count
                or (
                    count == 8
                    and meta["source"]["source_sha256"]
                    != profile["snapshots_sha256"][-8:]
                )
            ):
                raise ValueError("Wrong postflop weights")
            paths = []
            for i, digest in enumerate(item["sha256"], 1):
                path = folder / f"member-{i:02}.dcn"
                _check(path, digest)
                paths.append(str(path))
            files.append(paths)
        details[branch] = {"files": files, "policy": post["policy"]}
    return exe, details, profile.get("river") is True


def _turn_worker(manifest, cfg):
    """Only augment the original eight-seat profile, after normal validation."""
    if cfg["players"] != 8 or Path(manifest) != RELEASE:
        return None
    path = RELEASE.parent / "turn-verified.json"
    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != TURN_CHECKSUM:
            return None
        rec = json.loads(raw)
        _check(manifest, rec["release"])
        folder = RECOVERY8.resolve()
        if folder.parent != ROOT / "bin" or rec["version"] != 1:
            return None
        worker = folder / "coach8.exe"
        weights = folder / "turn.bin"
        _check(worker, rec["engine"])
        _check(weights, rec["weights"])
        return worker, {**cfg, "turn_tree": str(weights)}
    except ERRORS:
        return None


def _river_worker(manifest, cfg):
    """Load only a validated local package, after selection and turn checks."""
    if Path(manifest) != RELEASE or cfg["players"] not in (7, 8):
        return None
    try:
        path = RELEASE.parent / "river-verified.json"
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != RIVER_CHECKSUM:
            return None
        record = json.loads(raw)
        _check(manifest, record["release"])
        n = cfg["players"]
        if record["version"] != 1 or (n == 8) != ("turn_tree" in cfg):
            return None
        if n == 8 and record["turn"] != TURN_CHECKSUM:
            return None
        profile = record["profiles"][str(n)]
        if (profile["iterations"], profile["signature"]) != (cfg["iterations"], cfg["signature"]):
            return None
        folder = (ROOT / "bin" / ("river-" + record["package"])).resolve()
        if folder.parent != ROOT / "bin":
            return None
        if n == 8:
            folder = RECOVERY8.resolve()
        exe = (folder / ("coach8.exe" if n == 8 else "coach-wide-river.exe")).resolve()
        net = (folder / f"river-{n}.bin").resolve()
        if exe.parent != folder or net.parent != folder:
            return None
        _check(exe, profile["engine"] if n == 8 else record["engine"])
        _check(net, profile["model"])
        options = profile["options"]
        allowed = {"river_depth"}
        if n == 8:
            allowed.update(("extend_river", "review", "river_time_ms"))
            if not (options.get("extend_river") is True and 100 <= options["river_time_ms"] <= 600):
                return None
        if not isinstance(options, dict) or set(options) - allowed:
            return None
        model = {"file": str(net), "rule": profile["rule"]}
        return exe, {**cfg, "river_model": model, **options}
    except ERRORS:
        return None


def eligible(spot):
    h = spot.request
    moves = h.get("actionHistory")
    return (
        spot.table == "rebet"
        and spot.engine == "poker_calculations"
        and not spot.alternatives
        and type(spot.visible_raise) is bool
        and len(h.get("players", ())) in (7, 8)
        and len(h.get("stackStart", ())) == len(h["players"])
        and isinstance(moves, list)
        and 2 <= len(moves) <= 256
        and all(isinstance(step, dict) and not step.get("free") for step in moves)
    )


def matches_result(spot, result, river):
    """Independently check the response against the verified screen state."""
    if not isinstance(result, dict):
        return False
    h = spot.request
    seats = h["players"]
    source = result.get("source")
    phase = h["phase"]
    if len(seats) not in (7, 8) or phase not in ("preflop", "flop", "turn", "river"):
        return False
    if len(seats) == 7:
        if source != "cfr7" and not (phase != "preflop" and source == "value7"):
            return False
    elif phase == "preflop":
        if source != "cfr8_preflop":
            return False
    elif source == "river8":
        detail = result.get("model_detail")
        if (
            not river
            or phase != "river"
            or sum(not p["folded"] for p in seats) != 2
            or not isinstance(detail, dict)
            or result.get("search_fallback") is not False
            or type(detail.get("range_crc")) is not int
            or not 0 <= detail["range_crc"] <= 0xFFFFFFFF
            or type(detail.get("gap_bb")) not in (int, float)
            or not 0 <= detail["gap_bb"] <= 0.10
        ):
            return False
    elif (
        source not in ("cfr8", "value8")
        or river
        and result.get("search_fallback") is not True
    ):
        return False
    note = result.get("model_detail")
    if isinstance(note, dict):
        if "river_model" in note:
            change = note["river_model"]
            if (
                phase != "river" or source != f"value{len(seats)}"
                or not 2 <= sum(not p["folded"] for p in seats) <= 4
                or not isinstance(change, dict)
                or any(type(change.get(k)) is not int or not 0 <= change[k] < 5
                       for k in ("prior", "choice"))
                or change["prior"] == change["choice"]
                or any(type(change.get(k)) not in (float, int) or not math.isfinite(change[k])
                       for k in ("gain_bb", "spread_bb", "edge_bb"))
                or change["spread_bb"] < 0 or change["edge_bb"] < 0
            ):
                return False
        if "continued" in note or "review" in note:
            if (
                source != "river8" or note.get("meets_target") is not True
                or type(note.get("target_bb")) not in (int, float)
                or not 0 <= note["gap_bb"] <= note["target_bb"] <= 0.025
                or type(note.get("frequency")) not in (int, float)
                or not 0 <= note["frequency"] <= 1
            ):
                return False
    legal, move = result.get("legal"), result.get("action")
    if (
        result.get("pot") != h["pot"]
        or result.get("street") != phase
        or result.get("dealt_in") != len(seats)
        or not isinstance(legal, dict)
        or not isinstance(move, dict)
    ):
        return False
    paid = seats[0]["committedThisStreet"]
    stack = seats[0]["stack"]
    cost = spot.call_amount
    if (
        type(cost) is not int
        or cost != min(stack, max(0, h["currentBet"] - paid))
        or legal.get("check") is not (cost == 0)
        or legal.get("fold") is not (cost > 0)
    ):
        return False
    expected = {"added": cost, "to": paid + cost} if cost else None
    if legal.get("call") != expected:
        return False
    verb = move.get("type")
    if verb in ("fold", "check"):
        return verb == ("fold" if cost else "check") and move == {"type": verb}
    target = move.get("to")
    maximum = paid + stack
    if type(target) is not int or move.get("all_in") is not (target == maximum):
        return False
    if verb == "call":
        return cost > 0 and move.get("added") == cost and target == paid + cost
    minimum = min(maximum, h["currentBet"] + h["lastRaiseIncrement"])
    return (
        verb == "raise"
        and spot.visible_raise is True
        and maximum > h["currentBet"]
        and legal.get("raise") == {"min_to": minimum, "max_to": maximum}
        and minimum <= target <= maximum
    )


class _Session:
    """A single producer reads the pipe, including the initial cache load."""

    def __init__(self, manifest, count, *, allow_turn=True, allow_river=True):
        self.count = count
        self.manifest = manifest
        self.allow_turn = allow_turn
        self.using_turn = False
        self.allow_river = allow_river
        self.using_river_model = False
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.pending = queue.Queue(maxsize=1)
        self.process = None
        self.river = False
        self.last_seen = self.created = time.monotonic()
        self.failed = False
        self.thread = threading.Thread(
            target=self._serve, name=f"CFR-{count}", daemon=True
        )
        self.thread.start()

    def _exchange(self, packet):
        msg = json.dumps(packet, allow_nan=False, separators=(",", ":")).encode()
        if len(msg) > 65_536:
            raise ValueError("Invalid packet size")
        self.process.stdin.write(msg + b"\n")
        self.process.stdin.flush()
        raw = self.process.stdout.readline(65537)
        if not raw.endswith(b"\n"):
            raise ValueError("Incomplete reply")
        return json.loads(raw)

    def _load(self, exe, cfg):
        if self.closed.is_set():
            return
        # Background training runs below normal. Give the single interactive
        # worker the same priority as the UI to meet the river deadline.
        flags = subprocess.CREATE_NO_WINDOW | subprocess.NORMAL_PRIORITY_CLASS
        self.process = subprocess.Popen(
            [str(exe)],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        if self.closed.is_set():
            return
        info = self._exchange(cfg)
        if (
            info.get("ready") is not True
            or info["players"] != self.count
            or info["signature"] != cfg["signature"]
        ):
            raise ValueError("Unexpected strategy")

    def _finish_worker(self):
        p = self.process
        if p:
            try:
                p.stdin.close()
                p.wait(timeout=0.4)
            except (OSError, subprocess.TimeoutExpired):
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=2)
            finally:
                p.stdout.close()
                self.process = None

    def _serve(self):
        task = None
        try:
            exe, cfg, self.river = selection(self.manifest, self.count)
            optional = _turn_worker(self.manifest, cfg) if self.allow_turn else None
            upgraded = _river_worker(self.manifest, optional[1] if optional else cfg) if self.allow_river else None
            if upgraded:
                self.using_river_model = True
                self.using_turn = bool(optional)
                try:
                    self._load(*upgraded)
                except ERRORS:
                    self._finish_worker()
                    self.using_river_model = self.using_turn = False
            if optional and not self.using_river_model:
                self.using_turn = True
                try:
                    self._load(*optional)
                except ERRORS:
                    self._finish_worker()
                    self.using_turn = False
            if not (self.using_river_model or self.using_turn):
                self._load(exe, cfg)
            if self.closed.is_set():
                return
            self.ready.set()
            while not self.closed.is_set():
                try:
                    task = self.pending.get(timeout=15)
                except queue.Empty:
                    if time.monotonic() - self.last_seen > IDLE_SECONDS:
                        return
                    continue
                if task is None:
                    break
                data, response = task
                result = self._exchange(data)
                if result["id"] != data["id"]:
                    raise ValueError("Out-of-order reply")
                response.put_nowait(result)
                task = None
        except ERRORS:
            self.failed = True
        finally:
            self.closed.set()
            self.ready.set()
            if task:
                task[1].put_nowait({})
            self._finish_worker()

    def close(self):
        self.closed.set()
        self.ready.set()
        try:
            self.pending.put_nowait(None)
        except queue.Full:
            pass
        # A stale read or a stalled load must not block the UI or the next turn.
        p = self.process
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass


class WideEngine:
    def __init__(self, manifest=RELEASE):
        self.manifest = manifest
        self._lock = threading.Lock()
        self._session = None
        self._closed = False
        self._allow_turn = True
        self._skip_river = set()
        self._seq = 0
        self._salt = os.urandom(16)

    def warm(self, count):
        if count not in (7, 8):
            return None
        with self._lock:
            if self._closed:
                return None
            s = self._session
            now = time.monotonic()
            if s and s.count == count:
                if not s.closed.is_set() and (s.ready.is_set() or now - s.created < 12):
                    s.last_seen = now
                    return s
                if s.failed and s.using_river_model:
                    # A river process failure must not disable the separate turn release.
                    self._skip_river.add(count)
                elif s.failed and s.using_turn:
                    # Do not repeatedly retry a failed optional worker. The
                    # caller already discarded its stale or timed-out reply.
                    self._allow_turn = False
                elif s.failed and now - s.created < 20:
                    return None
            if s:
                s.close()
            try:
                self._session = _Session(
                    self.manifest, count, allow_turn=self._allow_turn,
                    allow_river=count not in self._skip_river,
                )
            except ERRORS:
                self._session = None
            return self._session

    def activity(self, rows, decision):
        """Name the source of this result. Between decisions only report readiness."""
        if not rows:
            return rows
        source = (decision or {}).get("source")
        if source in LABELS:
            title = LABELS[source]
            if source == "value8" and (decision.get("model_detail") or {}).get("turn_tree"):
                title = "8-player turn tree"
            if source in ("value7", "value8") and (decision.get("model_detail") or {}).get("river_model"):
                title = f"{source[-1]}-player river model"
            return tuple((k, title if k == "Engine" else v) for k, v in rows)
        if decision:
            return rows
        session = self._session
        if not session or session.closed.is_set():
            return rows
        status = "ready" if session.ready.is_set() else "loading"
        count = session.count

        def label(k, v):
            if k == "Engine" and v == f"Poker-Calculations \u00b7 {count} dealt in":
                return f"{count}-player CFR {status}"
            return v

        return tuple((k, label(k, v)) for k, v in rows)

    def advise(self, spot, hole, board):
        if not eligible(spot):
            return None, ""
        s = self.warm(len(spot.request["players"]))
        if s is None:
            return None, "Strategy unavailable"
        if not s.ready.wait(COLD_SECONDS):
            return None, "Loading strategy"
        if s.closed.is_set():
            return None, "Strategy unavailable"
        with self._lock:
            if self._closed or self._session is not s:
                return None, "Table changed"
            self._seq += 1
            serial = self._seq
        # Preserve the same mixed action on repeated frames. Request ids and
        # camera timing do not determine the draw.
        key = json.dumps([spot.key, hole, board], separators=(",", ":")).encode()
        draw = hashlib.blake2b(key, digest_size=8, key=self._salt).digest()
        river = (
            s.river
            and len(board) == 5
            and sum(not p["folded"] for p in spot.request["players"]) == 2
        )
        data = {
            "id": serial,
            "hand": spot.request,
            "hole": hole,
            "board": board,
            "call": spot.call_amount,
            "visibleRaise": spot.visible_raise,
            "draw": int.from_bytes(draw, "little"),
            "river": river,
        }
        response = queue.Queue(maxsize=1)
        try:
            s.pending.put_nowait((data, response))
            reply = response.get(timeout=RIVER_SECONDS if river else HAND_SECONDS)
        except (queue.Full, queue.Empty):
            s.failed = True
            s.close()
            return None, "Strategy timed out"
        if s.closed.is_set() or reply.get("id") != serial:
            return None, "Strategy unavailable"
        if "error" in reply:
            return None, "Outside trained tree"
        result = reply["result"]
        if not matches_result(spot, result, river):
            return None, "Strategy mismatch"
        result["timing"] = {"worker_ms": reply["ms"]}
        if (result.get("model_detail") or {}).get("turn_tree"):
            result["history_note"] = "Calibrated turn tree"
        elif (result.get("model_detail") or {}).get("opening_chart"):
            result["history_note"] = "Multi-limp strategy"
        elif (result.get("model_detail") or {}).get("preflop_guard"):
            result["history_note"] = "Preflop guard"
        elif (result.get("model_detail") or {}).get("rollout_samples"):
            result["history_note"] = "Large-pot search"
        if (result.get("model_detail") or {}).get("projection_backup"):
            result["history_note"] = "Prior model · adjusted stacks or sizing"
        elif result.get("translated"):
            result["history_note"] = (
                "Approx. ranges"
                if result["source"] == "river8"
                else "Approx. stacks or sizes"
            )
        elif result.get("search_fallback"):
            result["history_note"] = (
                "River value model" if result["source"] == "value8" else "Base strategy"
            )
        note = result.get("model_detail") or {}
        if note.get("river_budget_fallback"):
            result["history_note"] = "River search time limit · fallback"
        elif note.get("river_model"):
            result["history_note"] = (
                "River model · adjusted stacks" if note.get("river_depth") else "River value model"
            )
        elif note.get("review"):
            result["history_note"] = "River search · continuation check"
        return result, ""

    def close(self):
        with self._lock:
            self._closed = True
            if self._session:
                self._session.close()
                self._session = None
