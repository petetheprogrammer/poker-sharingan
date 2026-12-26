"""Study recorded decisions without revealing later actions or future cards."""
import random
from panels import *
from PySide6.QtWidgets import QDialog


def snapshot(entry):
    """Use the visible controls and chip counts saved at a multiway decision."""
    res = entry["result"]
    state, info = entry.get("request") or {}, entry.get("metrics") or {}
    players, call = state.get("players") or [], info.get("call")
    if (res.get("source") not in ("poker_calculations", *e.WIDE_SOURCES) or entry.get("alternatives")
            or state.get("actingIndex") != 0 or type(entry.get("raise_visible")) is not bool
            or call is None or not 2 <= len(players) <= 8):
        return None
    hole, board = e.get_cards(res)
    hero = players[0]
    if (not hole or hero["folded"] or e.BY_COUNT[len(board)].lower() != res.get("street")
            or call != min(hero["stack"], state["currentBet"] - hero["committedThisStreet"])
            or info.get("pot") != state["pot"] or call < 0):
        return None
    choices = {"check": not call, "call": {"added": call} if call else None, "fold": bool(call),
               "raise": entry["raise_visible"] and hero["stack"] > call}
    if not choices.get(res["action"]["type"]):
        return None
    return {"hero_seat": 0, "button_seat": state["buttonSeat"], "players": players,
            "controls": choices, "hole_cards": hole, "board": board}


def positions(hand, scale):
    return [
        ("Your seat", str(hand["hero_seat"])),
        ("Button", str(hand["button_seat"])),
        ("Blinds", " / ".join(e.currency(hand[k], scale) for k in ("small_blind", "big_blind"))),
        ("Stacks", "", True),
        *((f"Seat {pl['seat']}", e.currency(pl["stack_start"], scale)) for pl in hand["players"]),
    ]


def action_rows(hand, scale):
    rows = []
    verbs = {"post_sb": "Small blind", "post_bb": "Big blind", "raise": "Raise to", "all_in": "All in"}
    for action in hand["history"]:
        verb = verbs.get(action["type"], action["type"].capitalize())
        if "to" in action:
            verb += " " + e.currency(action["to"], scale)
        who = "You" if action["seat"] == hand["hero_seat"] else "Seat "+str(action["seat"])
        rows.append((who, verb))
    return rows


class Practice(QDialog):
    def __init__(self, parent, items):
        super().__init__(parent)
        self.setWindowTitle("Practice with saved hands")
        self.resize(875, 715)
        self.setMinimumSize(760, 610)
        self.pool = [rec["id"] for rec in items if rec["cards"]]
        self.answered = 0
        self.matches = 0
        self.last = None
        self.choices = []
        outer = layout(self, gap=13, inset=18)
        title = heading("book", "Practice with saved hands")
        self.score = label("", "chip")
        title.addWidget(self.score)
        outer.addLayout(title)
        self.hero = Recommendation("Practice")
        outer.addWidget(self.hero)
        grid = row(12)
        self.facts = Feed("Table setup")
        self.moves = Feed("Table action")
        self.mix = Mix()
        grid.addWidget(self.facts)
        grid.addWidget(self.mix)
        grid.addWidget(self.moves)
        outer.addLayout(grid, 1)
        self.feedback = label("", "dim", True)
        outer.addWidget(self.feedback)
        footer = row(8)
        footer.addWidget(button("Finish", self.accept, kind="flat"))
        footer.addStretch()
        for kind in ("fold", "check", "call", "raise"):
            b = button(kind.capitalize(), lambda k=kind: self.answer(k))
            self.choices.append((kind, b))
            b.setMinimumWidth(96)
            b.setAutoDefault(False)
            footer.addWidget(b)
        self.next = button("Next hand", self.deal, "arrow", "primary")
        footer.addWidget(self.next)
        outer.addLayout(footer)
        self.saved_order = []
        self.deal()

    def choose(self):
        if not self.pool:
            return None
        if not self.saved_order:
            self.saved_order = self.pool.copy()
            random.shuffle(self.saved_order)
            if len(self.saved_order) > 1 and self.saved_order[-1] == self.last:
                self.saved_order.insert(0, self.saved_order.pop())
        while self.saved_order:
            ident = self.saved_order.pop()
            try:
                hand = e.activity_archive.read_hand(ident)
                entries = [d for d in hand["decisions"] if snapshot(d) or
                           (d["result"].get("probs") and d["result"].get("source") in ("blueprint", "search")
                            and e.replayable(d))]
            except (ValueError, TypeError, KeyError, OSError, e.sqlite3.Error):
                continue
            if entries:
                self.last = ident
                return random.choice(entries)
        return None

    def deal(self):
        entry = self.choose()
        self.next.hide()
        self.facts.show()
        self.mix.hide()
        self.score.setText(f"{self.matches} / {self.answered} matched" if self.answered else "Practice")
        for _, b in self.choices:
            b.hide()
        if not entry:
            self.hero.update_hand(title="Session complete" if self.answered else "No practice hands yet",
                                  detail="Practice needs a saved decision with verified cards and betting options.")
            self.feedback.setText("Close this window to return to the coach.")
            self.moves.hide()
            self.facts.hide()
            return
        self.moves.show()
        self.res = entry["result"]
        self.info = entry.get("metrics")
        req = snapshot(entry) or e.replayable(entry)
        scale = self.res.get("amount_scale", 1)
        self.hero.caption = "Practice hand"
        legal = req.get("controls") or self.res["legal"]
        call = (legal.get("call") or {}).get("added")
        prompt = "You can check." if legal.get("check") else "It costs "+e.currency(call, scale)+" to call."
        prompt += f"   ·   Seat {req['hero_seat']}   ·   {len(req['players'])} dealt in"
        self.hero.update_hand(title="What would you do?", detail=prompt, hole=req["hole_cards"],
                              board=req["board"], stage=self.res["street"])
        if "controls" in req:
            stacks = [("Button", str(req["button_seat"])), ("Pot", e.currency(self.info["pot"], scale)),
                      ("Remaining stacks", "", True)]
            bets = [("This street", "", True)]
            for player in req["players"]:
                name = "Seat " + str(player["seat"]) if player["seat"] else "You"
                stacks.append((name, e.currency(player["stack"], scale)))
                amount = e.currency(player["committedThisStreet"], scale)
                bets.append((name, "Folded" if player["folded"] else amount))
            self.facts.populate(stacks)
            self.moves.populate(bets)
            self.moves.list.scrollToTop()
            self.feedback.setText("Choose an action to reveal the recorded move and hand details.")
        else:
            self.facts.populate(positions(req, scale))
            self.moves.populate(action_rows(req, scale))
            self.moves.list.scrollToBottom()
            self.feedback.setText("Choose an action to see the recorded move and the frequency for each size.")
        for kind, btn in self.choices:
            if kind == "raise":
                btn.setText("Bet" if req["board"] and legal.get("check") else "Raise")
            btn.setVisible(bool(legal.get(kind)))

    def answer(self, kind):
        for _, b in self.choices:
            b.hide()
        self.hero.caption = "Recorded decision"
        self.hero.update_hand(self.res, info=self.info)
        self.facts.hide()
        self.mix.populate(self.res, info=self.info)
        self.mix.show()
        self.answered += 1
        matches = self.res["action"]["type"] == kind
        self.matches += int(matches)
        self.score.setText(f"{self.matches} / {self.answered} matched")
        options = self.res.get("probs") or []
        name = next(b.text() for k, b in self.choices if k == kind)
        note = "Your action matched." if matches else "The recorded decision used a different action."
        if options:
            freq = sum(o["p"] for o in options if o["type"] == kind)
            self.feedback.setText(f"{note}  {name} accounts for {freq:.1%} of the strategy across all sizes.")
        else:
            self.feedback.setText(f"{note}  You chose {name.lower()}. The calculator returned one move.")
        self.next.show()
        self.next.setFocus()
