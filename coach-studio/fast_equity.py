"""Optional CPU evaluator. Keep the existing calculator as a portable fallback."""
import ctypes as ct
from functools import lru_cache
from pathlib import Path

DLL = Path(__file__).with_name("coach_equity.dll")
DECK = tuple(r + s for r in "23456789TJQKA" for s in "cdhs")
PACK = {c: n for n, c in enumerate(DECK)}
SAMPLES = 65_536
HEADS_UP = {3: 1_070_190, 4: 45_540, 5: 990}


@lru_cache(maxsize=1)
def library():
    try:
        dll = ct.CDLL(str(DLL))
        dll.coach_odds_v1.argtypes = (ct.POINTER(ct.c_ubyte), ct.c_int,
                                      ct.POINTER(ct.c_double), ct.POINTER(ct.c_uint64))
        dll.coach_odds_v1.restype = ct.c_int
        dll.coach_rank_v1.argtypes = (ct.POINTER(ct.c_ubyte), ct.c_int, ct.POINTER(ct.c_uint32))
        dll.coach_rank_v1.restype = ct.c_int
    except (OSError, AttributeError):
        return None
    return dll


def evaluate(hole, board):
    cards = (*hole, *board)
    if (len(hole) != 2 or len(board) not in (0, 3, 4, 5) or len(set(cards)) != len(cards)
            or any(c not in PACK for c in cards)):
        raise ValueError("Invalid or duplicate cards")
    dll = library()
    if dll is None:
        return None
    raw = (ct.c_ubyte * len(cards))(*(PACK[c] for c in cards))
    values = (ct.c_double * 28)()
    bits = ct.c_uint64()
    if not dll.coach_odds_v1(raw, len(cards), values, ct.byref(bits)):
        return None
    rows = []
    for p in range(7):
        win, tie, share, deals = values[4*p:4*p+4]
        exact = p == 0 and len(board) in HEADS_UP
        if not (deals == (HEADS_UP[len(board)] if exact else SAMPLES)
                and 0 <= win <= share <= win + tie <= deals):
            return None
        rows.append({"win": win/deals, "tie": tie/deals, "equity": share/deals,
                     "exact": exact, "trials": int(deals)})
    outs = None
    if len(board) in (3, 4):
        outs = [c for i, c in enumerate(DECK) if bits.value & (1 << i)]
        if set(outs).intersection(cards):
            return None
    return {"engine": "native", "trials": SAMPLES, "byCount": rows, "outs": outs}
