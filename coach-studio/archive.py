import base64
import subprocess
import sys
from panels import *
import rebet
from reveal_history import READ_ERRORS, ShownCards, load_reveals, promote_reveals
from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QLineEdit, QPlainTextEdit, QMessageBox


def blind_calls(rows):
    """Display unraised calls in older timelines that saved only chip totals."""
    display = list(rows)
    start = next((i for i, row in enumerate(rows) if tuple(row) == ("New hand", "Blinds posted")), None)
    if start is None or start + 2 >= len(rows):
        return display
    (sb, post_sb), (bb, post_bb) = (row[:2] for row in rows[start+1:start+3])
    if sb == bb or not post_sb.startswith("Posted small blind ") or not post_bb.startswith("Posted big blind "):
        return display
    small = rebet.amount(post_sb.removeprefix("Posted small blind "))
    big = rebet.amount(post_bb.removeprefix("Posted big blind "))
    if not small or not big or small >= big:
        return display
    for i in range(start + 3, len(rows)):
        name, move, *extra = rows[i]
        if extra or name == bb:
            break
        if move.startswith(("Folded", "Caught up")):
            continue
        added = big - small if name == sb else big
        call = f"Called {rebet.show_amount(added)}"
        if move == f"Committed {rebet.show_amount(big)}":
            display[i] = (name, call)
        elif move != call:
            break  # Another size or an unclear action ends the known price.
    return display


class HandTimeline(Feed):
    """Highlight one player's name throughout the current saved hand."""

    def __init__(self):
        super().__init__("Hand timeline")
        self.hand_id = self.pressed_name = None
        self.list.setMouseTracking(True)
        self.list.viewport().installEventFilter(self)

    def populate(self, rows, *, hand_id=None):
        self.pressed_name = None
        if hand_id != self.hand_id or not any(r[0] == self.delegate.highlighted for r in rows):
            self.highlight("You")
        self.hand_id = hand_id
        super().populate(rows)

    def highlight(self, name):
        if name != self.delegate.highlighted:
            self.delegate.highlighted = name
            self.list.viewport().update()

    def player_at(self, pos):
        item = self.list.itemAt(pos)
        if item is None:
            return None
        row = item.data(Qt.UserRole)
        name = row[0]
        if (not name or len(row) == 3 or name in
                ("Board", "Coach", "New hand", "Preflop", "Engine", "To act", "Rebet")):
            return None
        rect = self.list.visualItemRect(item)
        if pos.x() - rect.left() < self.delegate.name_width(row, rect.width()-5):
            return name

    def eventFilter(self, viewport, event):
        kind = event.type()
        if kind == QEvent.MouseMove:
            name = self.player_at(event.position().toPoint())
            viewport.setCursor(Qt.PointingHandCursor if name else Qt.ArrowCursor)
        elif kind in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease) and event.button() == Qt.LeftButton:
            name = self.player_at(event.position().toPoint())
            if kind == QEvent.MouseButtonPress:
                self.pressed_name = name
            else:
                if name and name == self.pressed_name:
                    self.highlight(name)
                self.pressed_name = None
        return super().eventFilter(viewport, event)


class Archive(QWidget):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self.record = self.current = None
        self.items = []
        self.reveals = {}
        self.shown_dialog = self.shown_deal = self.saved_ref = None
        self.prepared = False
        self.settings = host.settings
        page = layout(self, horizontal=True, gap=16)
        left = panel()
        left.setMinimumWidth(318)
        left.setMaximumWidth(455)
        page.addWidget(left, 4)
        sidebar = layout(left, gap=12, inset=16)
        bar = heading("history", "Hand history")
        self.count = label("", "chip")
        bar.addWidget(self.count)
        bar.addWidget(button(action=self.refresh, icon="refresh", kind="flat", tip="Refresh saved hands"))
        sidebar.addLayout(bar)
        sidebar.addWidget(label(f"This list keeps the latest {e.HISTORY_LIMIT} hands, including starred hands.", "dim", True))
        filters = row(6)
        self.query = QLineEdit()
        self.query.setPlaceholderText("Cards, players, moves or notes")
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(self.apply_filter)
        filters.addWidget(self.query)
        self.favorites = button(icon="star", tip="Show starred hands only")
        self.favorites.setCheckable(True)
        self.favorites.toggled.connect(self.apply_filter)
        filters.addWidget(self.favorites)
        sidebar.addLayout(filters)
        self.order = QComboBox()
        self.order.addItems(["Decisions first", "Newest first"])
        self.order.setAccessibleName("Hand history order")
        self.order.setCurrentIndex(0 if self.settings.value("decisionsFirst", True, bool) else 1)
        self.order.currentIndexChanged.connect(self.change_order)
        ordering = row(6)
        ordering.addWidget(self.order, 1)
        sidebar.addLayout(ordering)
        self.list = hand_list()
        self.list.currentItemChanged.connect(self.select)
        sidebar.addWidget(self.list, 1)
        memory = e.ROOT / "eight-seat-tables"
        if (memory / "tools" / "player_capture.py").is_file():
            self.shown_button = button("Shown cards", self.show_cards, "cards",
                                       tip="Review all confirmed opponent cards across ReBet tables")
            ordering.addWidget(self.shown_button)
            self.remember = QCheckBox("Remember Rebet players locally")
            self.remember.setToolTip("Use visible names, actions and exposed cards during automatic "
                                     "Chrome or screen sharing. Turn off to discard the current "
                                     "observation. Saved player history remains until removed.")
            self.remember.setChecked(self.settings.value("players/remember", True, bool))
            self.remember.toggled.connect(self.remember_players)
            sidebar.addWidget(self.remember)
            player_bar = row(6)
            player_bar.addWidget(button("Player profiles", self.profiles))
            self.sample = button("Save next reveal", self.toggle_sample,
                                 tip="While sharing, save one local PNG of exposed card areas only, "
                                     "even if a rank is unreadable. Click again to cancel.")
            self.sample.setEnabled(False)
            player_bar.addWidget(self.sample)
            sidebar.addLayout(player_bar)
            self.sample_note = label("", "small", True)
            self.sample_note.setToolTip(str(memory / "private"))
            self.sample_note.hide()
            sidebar.addWidget(self.sample_note)
        sidebar.addWidget(button("Practice saved hands", host.practice, "book"))
        self.empty = label("No matching hands", "dim", True)
        sidebar.addWidget(self.empty)
        self.detail = QWidget()
        page.addWidget(self.detail, 10)
        right = layout(self.detail, gap=14)
        actions = row(8)
        self.pick = QComboBox()
        self.pick.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.pick.setMinimumContentsLength(9)
        self.pick.currentIndexChanged.connect(self.decision)
        actions.addWidget(self.pick, 1)
        self.star = button(action=self.save_star, icon="star", tip="Star this hand")
        self.star.setCheckable(True)
        self.note = button("Note", self.edit_note, "note")
        for w in (self.star, self.note):
            actions.addWidget(w)
        right.addLayout(actions)
        self.hero = Recommendation("Recorded decision")
        right.addWidget(self.hero)
        lower = row(14)
        self.mix = Mix()
        self.feed = HandTimeline()
        self.board = label()
        self.board.setAlignment(Qt.AlignCenter)
        self.board.setMaximumHeight(82)
        self.board.setScaledContents(False)
        self.feed.layout().insertWidget(1, self.board)
        lower.addWidget(self.mix, 9)
        lower.addWidget(self.feed, 11)
        right.addLayout(lower, 1)
        self.remark = label("", "dim", True)
        self.remark.setMaximumHeight(42)
        right.addWidget(self.remark)
        self.detail.hide()

    def prepare(self):
        if not self.prepared:
            e.prepare_history()
            self.prepared = True

    def refresh(self):
        try:
            self.prepare()
            records = e.load_index()
        except (OSError, e.sqlite3.Error):
            self.empty.setText("History could not be read. Try refreshing.")
            self.empty.show()
            return
        retained = {str(rec["id"]) for rec in records}
        for key in self.settings.allKeys():
            group, _, ident = key.partition("/")
            if group in ("note", "star") and ident.isdecimal() and ident not in retained:
                self.settings.remove(key)
        self.settings.sync()
        refs = {rec["player_ref"] for rec in records if isinstance(rec.get("player_ref"), str)}
        try:
            self.reveals = load_reveals(refs=refs)
        except READ_ERRORS:
            self.reveals = {}
        for rec in records:
            key = str(rec["id"])
            rec["star"] = self.settings.value("star/"+key, False, bool)
            rec["note"] = self.settings.value("note/"+key, "", str)
            if deal := self.reveals.get(rec.get("player_ref")):
                rec["shown"] = len(deal.players)
                rec["search"] += " shown " + deal.keywords()
        self.items = records
        self.apply_filter()
        self.host.live.recent()

    def remember_players(self, checked):
        self.settings.setValue("players/remember", checked)
        self.settings.sync()
        session = self.host.live.session
        if hasattr(session, "remember_players"):
            session.remember_players(checked)

    def update_sample(self, recorder):
        if not hasattr(self, "sample"):
            return
        # The local observer can finish writing after the main timeline saves.
        # Refresh open history once on commit, never on every video frame.
        if recorder and recorder.saved_ref and recorder.saved_ref != self.saved_ref:
            self.saved_ref = recorder.saved_ref
            if self.isVisible():
                self.refresh()
            if self.shown_dialog and self.shown_dialog.isVisible():
                self.shown_dialog.refresh()
        self.sample.setEnabled(bool(recorder and (not recorder.manual or recorder.sample)))
        text = "Cancel sample" if recorder and recorder.sample else "Save next reveal"
        if self.sample.text() != text:
            self.sample.setText(text)
        if recorder:
            if self.sample_note.text() != recorder.sample_status:
                self.sample_note.setText(recorder.sample_status)
            self.sample_note.setVisible(bool(recorder.sample_status))
        elif not self.sample_note.text().startswith("Card sample saved"):
            self.sample_note.hide()

    def toggle_sample(self):
        recorder = getattr(self.host.live.session, "recorder", None)
        if recorder:
            recorder.toggle_sample(e.ROOT / "eight-seat-tables" / "private")
        self.update_sample(recorder)

    def profiles(self):
        script = e.ROOT / "eight-seat-tables" / "Hand Review.pyw"
        if script.is_file():
            try:
                subprocess.Popen([sys.executable, "-B", str(script), "--players"],
                                 cwd=script.parent, creationflags=subprocess.CREATE_NO_WINDOW)
                return
            except OSError:
                pass
        QMessageBox.warning(self, "Player profiles", "The local hand reviewer could not be opened.")

    def show_cards(self):
        if not self.shown_dialog:
            self.shown_dialog = ShownCards(self)
        self.shown_dialog.refresh()
        self.shown_dialog.show()
        self.shown_dialog.raise_()
        self.shown_dialog.activateWindow()

    def change_order(self, index):
        self.settings.setValue("decisionsFirst", index == 0)
        self.apply_filter()

    def apply_filter(self, *_):
        target = self.current["id"] if self.current else None
        old_index = self.pick.currentIndex()
        scroll_pos = self.list.verticalScrollBar().value()
        self.list.blockSignals(True)
        self.list.clear()
        terms = self.query.text().casefold().split()
        selected = 0
        ordered = self.items
        if self.order.currentIndex() == 0:
            ordered = sorted(ordered, key=lambda rec: not rec.get("decisions"))
        for rec in ordered:
            if self.favorites.isChecked() and not rec["star"]:
                continue
            if not all(token in (rec["search"] + " " + rec["note"].casefold()) for token in terms):
                continue
            if target == rec["id"]:
                selected = self.list.count()
            add_hand(self.list, rec)
        self.list.blockSignals(False)
        n = self.list.count()
        self.empty.setText("No matches. Try fewer words." if self.items else "Completed hands will appear here.")
        self.empty.setVisible(not n)
        self.count.setText(str(n))
        if n:
            self.list.setCurrentRow(selected)
            if self.current and self.current["id"] == target:
                if old_index >= 0:
                    self.pick.setCurrentIndex(old_index)
                self.list.doItemsLayout()
                if not self.query.text() and not self.favorites.isChecked():
                    self.list.verticalScrollBar().setValue(scroll_pos)
        else:
            self.current = self.record = None
            self.shown_deal = None
            self.board.clear()
            self.hero.update_hand()
            self.mix.populate(None)
            self.feed.populate([])
            self.remark.clear()
            self.remark.setToolTip("")
            self.detail.hide()

    def open_id(self, ident):
        self.favorites.setChecked(False)
        self.query.clear()
        for i in range(self.list.count()):
            rec = self.list.item(i).data(Qt.UserRole)
            if rec["id"] == ident:
                self.list.setCurrentRow(i)
                self.list.scrollToItem(self.list.item(i))
                break

    def select(self, item, previous):
        if not item:
            return
        rec = item.data(Qt.UserRole)
        self.current = next(it for it in self.items if it["id"] == rec["id"])
        self.pick.blockSignals(True)
        self.pick.clear()
        try:
            hand = e.activity_archive.read_hand(rec["id"])
            if not isinstance(hand, dict) or not isinstance(hand.get("decisions"), list):
                raise ValueError
            self.record = hand
            for i, entry in enumerate(hand["decisions"]):
                result = entry["result"]
                self.pick.addItem(f"{i+1}   ·   {result['street'].capitalize()}   ·   {e.action_text(result)}")
            self.pick.setEnabled(bool(self.pick.count()))
            if not self.pick.count():
                self.pick.addItem("Activity only")
            self.pick.setCurrentIndex(self.pick.count()-1)
            self.star.setChecked(rec["star"])
            self.note.setText("Edit note" if rec["note"] else "Note")
            self.remark.setText(rec["note"].replace("\n", " "))
            self.remark.setToolTip(rec["note"])
            self.remark.setVisible(bool(rec["note"]))
            self.detail.show()
            self.render_timeline()
            self.decision(self.pick.currentIndex())
        except (OSError, e.sqlite3.Error, IndexError, KeyError, TypeError, ValueError):
            self.detail.hide()
            self.empty.setText("This saved hand could not be read.")
            self.empty.show()
        else:
            self.empty.hide()
        finally:
            self.pick.blockSignals(False)

    def render_timeline(self):
        hand = self.record
        self.shown_deal = None
        view = hand.get("board_view") or {}
        self.board.hide()
        self.board.clear()
        if view.get("jpeg"):
            try:
                pix = QPixmap()
                if pix.loadFromData(base64.b64decode(view["jpeg"], validate=True)):
                    self.board.setPixmap(pix.scaled(206, 75, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                    self.board.setToolTip("Last board captured while tracking your seat")
                    self.board.show()
            except ValueError:
                pass
        rows = []
        if "streets" in hand:
            for street, n in [*e.STREETS.items(), ("Unclear street", "unknown")]:
                moves = hand["streets"].get(str(n))
                decisions = [d["result"] for d in hand["decisions"] if d["result"]["street"].capitalize() == street]
                if moves is None and not decisions and not (isinstance(n, int) and 0 < n <= view.get("count", 0)):
                    continue
                rows.append((street, "", True))
                rows.extend(moves or [("", "No actions captured")])
                rows.extend(("Coach", e.action_text(d)) for d in decisions)
        else:
            rows.extend(hand.get("rows") or [])
        if hand.get("player_ref"):
            try:
                from observer import backend
                memory = backend()
                rows = memory.archive_rows(memory.connect(), hand["player_ref"], rows)
                deal = self.reveals.get(hand["player_ref"])
                promoted = promote_reveals(rows, deal)
                if promoted is not rows:
                    self.shown_deal = deal
                    rows = promoted
            except (ImportError, OSError, e.sqlite3.Error, ValueError, TypeError, KeyError):
                pass  # The regular hand archive works independently of player memory.
        # The player-memory continuation needs the original event text as its anchor.
        rows = blind_calls(rows)
        if hand.get("table") == "PokerStars on FanDuel":
            rows = [(name, "Wager " + move.removeprefix("Committed "), *extra)
                    if move.startswith("Committed ") else (name, move, *extra)
                    for name, move, *extra in rows]
        self.feed.populate(rows, hand_id=self.current["id"])

    def decision(self, idx):
        entries = self.record["decisions"]
        entry = entries[idx] if entries and 0 <= idx < len(entries) else None
        res = entry["result"] if entry else None
        info = entry.get("metrics") if entry else None
        reason = self.record.get("read_note") or "No verified decision was recorded. Review the captured actions below."
        if not res and self.shown_deal:
            count = len(self.shown_deal.players)
            title = "1 hand shown" if count == 1 else f"{count} hands shown"
            detail = self.record.get("read_note") or "See the players and their cards at the top of the timeline."
            board = self.shown_deal.board
            self.hero.update_hand(title=title, detail=detail, board=board, stage=e.BY_COUNT.get(len(board), "") if board else "")
        else:
            self.hero.update_hand(res, "Activity only", reason, info=info)
        self.mix.populate(res, "Only table activity was recorded for this hand.", info)

    def change(self, key, val):
        self.current[key] = val
        self.settings.setValue(f"{key}/{self.current['id']}", val)
        self.settings.sync()
        if self.settings.status() != self.settings.Status.NoError:
            QMessageBox.warning(self, "Hand history", "The change could not be saved to disk.")
        self.apply_filter()
        self.host.live.recent()

    def save_star(self):
        self.change("star", self.star.isChecked())

    def edit_note(self):
        target = self.current["id"]
        window = QDialog(self)
        window.setWindowTitle("Hand note")
        window.resize(460, 280)
        box = layout(window, gap=13, inset=20)
        box.addWidget(label("Note for " + self.current["stamp"], "bold"))
        edit = QPlainTextEdit()
        edit.setPlaceholderText("What would you try differently next time?")
        edit.setPlainText(self.current["note"])
        box.addWidget(edit, 1)
        bar = row()
        bar.addStretch()
        bar.addWidget(button("Cancel", window.reject, kind="flat"))
        bar.addWidget(button("Save note", window.accept, "check", "primary"))
        box.addLayout(bar)
        if window.exec():
            if self.current and self.current["id"] == target:
                self.change("note", edit.toPlainText().strip())
            else:
                QMessageBox.information(self, "Hand history", "This hand has expired. The note was not saved.")
