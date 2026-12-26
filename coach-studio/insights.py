"""Small, serializable display data. No images, player identifiers or predictions."""

from live_stats import TableFacts


def position(button, count):
    if not isinstance(button, int) or not (0 <= button < count and 2 <= count <= 8):
        return ""
    index = (-button) % count
    if count == 2:
        return ("BTN / SB", "BB")[index]
    if index <= 2:
        return ("BTN", "SB", "BB")[index]
    if index == 3:
        return "UTG"
    return {1: "CO", 2: "HJ", 3: "LJ"}.get(count - index, "UTG+1")


def summary(facts, stats, seat="", scale=100):
    """Freeze only this decision's opponent count and price, never the full simulation."""
    n = facts.opponents
    data = {"opponents": n, "pot": facts.pot, "call": facts.call, "price": facts.break_even,
            "side": facts.side_pot, "position": seat, "scale": scale, "visible": facts.visible_only}
    if stats:
        data.update(outs=stats["outs"], engine=stats.get("engine", "reference"))
        if n:
            data.update(stats["byCount"][n - 1])
    return data


def demo_summary(hand, stats):
    # The two generated examples have one preflop raise and no side pots.
    spent = [0] * len(hand["players"])
    folded = set()
    price = 0
    for step in hand["history"]:
        i, kind = step["seat"], step["type"]
        if kind == "fold":
            folded.add(i)
        elif kind == "bet":
            spent[i] += step["to"]
            price = step["to"]
        elif kind == "call":
            spent[i] = price
        elif "to" in step:
            spent[i] = price = step["to"]
    n = len(spent)
    cost = price if hand["board"] else price - spent[0]
    return summary(TableFacts(n - len(folded) - 1, sum(spent), cost),
                   stats, position(hand["button_seat"], n), 1)


def readiness(reader, cards, board, notice, ahead):
    """Report what the current frame proves without leaking a tentative action."""
    count = reader.activity_board[0]
    if 0 in reader.folds or reader.status.startswith(("Rebet • Hand over", "Rebet • Sitting out")):
        return ()
    ready = bool(cards and not notice)
    card_line = "Both confirmed" if cards else "Reading bottom left" if reader.hole_view else "Waiting for deal"
    street = {0: "Preflop", 3: "Flop", 4: "Turn", 5: "River"}.get(count)
    clear = bool(ready and (not count or len(board) == count))
    actions = reader.history.seats
    facts = getattr(reader, "facts", None)
    tracked = bool(facts and facts.opponents and not facts.visible_only)
    price_only = bool(facts and facts.visible_only and facts.call is not None)
    done = sum(k in ahead.results for k in ahead.wanted)
    if reader.spot:
        label = "Turn matched" if ready else "Waiting for cards"
    elif ahead.wanted:
        label = f"{done} of {len(ahead.wanted)} ready"
    elif price_only:
        label = "Odds only"
    else:
        label = "Waiting for action" if tracked else "Waiting for bets"
    betting = ("Tracked" if tracked else "Current bets" if price_only else
               "Checking chips" if actions else "Reading table")
    return (("Your cards", card_line, bool(cards)),
            ("Board", street if clear else "Checking board" if count else "Waiting", clear),
            ("Betting", betting, tracked),
            ("Calculation", label, bool(done or (ready and reader.spot))))


def missing_reason(reader, notice):
    """An explanation for a captured turn that did not yield a move."""
    if notice:
        return notice.split(" · ")[0]
    if not reader.hole_view:
        return "Your cards were not visible."
    if "buttons" in reader.status:
        return "The fold, check or call controls were not clear."
    if not reader.history.seats or not reader.seen_dealt <= set(reader.history.seats):
        if "Live odds" in reader.status:
            return "The current price was clear, but earlier bets could not be reconstructed."
        if "Reading the button" in reader.status:
            return "The dealer button was not visible."
        return "The seats, blinds and visible bets did not confirm a single betting sequence."
    if not reader.spot:
        return "The chip counts and action sequence could not be reconciled."
    return "The turn ended before a calculation was confirmed."
