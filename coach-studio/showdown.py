"""Live and saved showdown estimates, sized to the available space."""
from ui import *


def percent(value):
    if value is None:
        return "—"
    if 0 < value < .0005:
        return "<0.1%"
    if .9995 <= value < 1:
        return ">99.9%"
    return f"{value:.1%}"


def opponents(info):
    n = info.get("opponents")
    if not n:
        return "Counting seats"
    if info.get("visible"):
        return f"{n} visible"
    return "Heads-up" if n == 1 else f"{n} opponents"


def details(info, street):
    """Explain the numbers separately from the solver's action frequencies."""
    if not info:
        return []
    rows = []
    exact, trials = info.get("exact"), info.get("trials")
    if trials:
        model = "Exact" if exact else "Simulated"
        rows.append((model + " equity", percent(info.get("equity"))))
        rows.append(("Win / split", percent(info.get("win")) + " / " + percent(info.get("tie"))))
        rows.append(("Deals", f"{trials:,}"))
        rows.append(("Opponents", opponents(info)))
    if info.get("pot") is not None:
        scale = info["scale"]
        rows.append(("Current pot", e.currency(info["pot"], scale)))
        if info["call"]:
            rows.append(("Cost to call", e.currency(info["call"], scale)))
    if info.get("side"):
        rows.append(("Pot odds", "Side pots possible"))
    elif info.get("price") is not None:
        rows.append(("Break-even", percent(info["price"])))
    elif info.get("call") == 0:
        rows.append(("To check", "Free"))
    outs = info.get("outs")
    if outs is not None and street in ("Flop", "Turn"):
        total = 47 if street == "Flop" else 46
        rows.append(("Draw next card", f"{len(outs)} / {total}  ·  {percent(len(outs)/total)}"))
    return rows


def out_cards(info):
    return "   ".join(c[0].replace("T", "10") + e.SUITS[c[1]] for c in info.get("outs") or [])


class LiveOdds(QWidget):
    """A single paint pass keeps the five metrics aligned on small screens."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(96)
        self.info = None
        self.hide()

    def show_stats(self, info, street):
        if not info:
            self.info = None
            self.hide()
            return
        if self.info == info and self.street == street:
            return
        self.info, self.street = info, street
        price, call = info.get("price"), info.get("call")
        cost = percent(price)
        ratio = "On your turn"
        if info.get("side"):
            ratio = "Side pots"
        elif call == 0:
            cost, ratio = "Free", "To check"
        elif price is not None:
            ratio = f'{info["pot"]/call:.2f} to 1'
        outs = info.get("outs")
        draw = "—" if outs is None else str(len(outs))
        chance = "Next card"
        if outs is not None and street in ("Flop", "Turn"):
            chance = percent(len(outs)/(47 if street == "Flop" else 46)) + " next"
        exact = info.get("exact")
        self.cells = [
            ("EQUITY", percent(info.get("equity")), opponents(info)),
            ("WIN", percent(info.get("win")), "Outright"),
            ("SPLIT", percent(info.get("tie")), "Tied for best"),
            ("POT ODDS", cost, ratio),
            ("DRAW OUTS", draw, chance),
        ]
        self.setAccessibleName(". ".join(" ".join(c) for c in self.cells))
        lines = ["Equity includes your share of ties against random hands."]
        if info.get("trials"):
            mode = "Enumerated" if exact else "Simulated"
            lines.append(f'{mode} {info["trials"]:,} deals. Opponent ranges and fees are excluded.')
        if info.get("visible"):
            lines.append("Based on visible opponents only. Betting history is incomplete.")
        if price is not None:
            lines.append("The gold marker shows break-even equity before fees and future bets.")
        if outs is not None:
            lines.append("Draw outs count upgrades to a straight or better. They can still lose.")
        self.setToolTip("\n".join(lines + ([out_cards(info)] if outs else [])))
        self.show()
        self.update()

    def paintEvent(self, event):
        if not self.info:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(QPen(QColor(C["edge"]), 1))
        p.setBrush(QColor(C["panel"]))
        p.drawRoundedRect(QRectF(.5, .5, w-1, h-1), 15, 15)
        pad = 16 if w >= 710 else 10
        first = w*.27
        col = (w-first)/4
        compact = h < 90
        for i, (name, value, note) in enumerate(self.cells):
            start = first + (i-1)*col if i else 0
            width = col if i else first
            x = start+pad
            usable = width-2*pad
            if i:
                p.setPen(QColor(C["edge"]))
                p.drawLine(QPointF(start, 15), QPointF(start, h-15))
            color = "accent" if i == 0 else "gold" if i == 3 and self.info.get("price") else "ink"
            if not i and self.info.get("trials"):
                name += "  /  " + ("EXACT" if self.info.get("exact") else "EST.")
            text(p, QRectF(x, 7 if compact else 10, usable, 16), name, 11, C["dim"], True)
            text(p, QRectF(x, 21 if compact else 26, usable, 32), value,
                 21 if w < 660 else 25, C[color], True)
            text(p, QRectF(x, h-(29 if i else 34), usable, 18), note, 12, C["dim"])
            if i:
                continue
            y = h - 12
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(C["edge"]))
            p.drawRoundedRect(QRectF(x, y, usable, 4), 2, 2)
            if self.info.get("equity"):
                p.setBrush(QColor(C["accent"]))
                p.drawRoundedRect(QRectF(x, y, usable*self.info["equity"], 4), 2, 2)
            if self.info.get("price") is not None:
                price = x + usable*self.info["price"]
                p.setPen(QPen(QColor(C["gold"]), 2))
                p.drawLine(QPointF(price, y-3), QPointF(price, y+7))
        p.end()
