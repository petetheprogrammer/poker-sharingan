"""Replay synthetic controls through the Coach dispatcher without sending input."""

import unittest
from dataclasses import replace
from threading import Condition, Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

import engine  # noqa: F401  # Set the installed backend's import paths.

# isort: split
from poker_history import BettingRound

from screen_share import ScreenShare
from stars_table import ACTION_BUTTONS, HEIGHT, WIDTH
from tab_coach import TabCoach, VerifiedCoach
from web_share import CLOSED, Layout
from wide_cards import Felt
from window_actions import WindowActions, read_label


def betting(*, free=False, cap=10000):
    return BettingRound(
        3 if free else 0,
        (100, 100, 100) if free else (0, 0, 0),
        (0, 0, 0) if free else (25, 50, 0),
        frozenset({0, 1, 2}),
        0,
        50,
        (
            {"seat": 0, "type": "post_sb", "to": 25},
            {"seat": 1, "type": "post_bb", "to": 50},
        ),
        limits=(cap, 10000, 10000),
    )


def paint(size, buttons):
    image = Image.new("RGB", size, (20, 20, 20))
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("arialbd.ttf", 25)
    for (x, y, w, h), fill, text in buttons:
        draw.rectangle((x, y, x + w - 1, y + h - 1), fill=fill)
        lines = text.split("\n")
        for i, line in enumerate(lines):
            offset = i * (h // 2) - (len(lines) - 1) * (h // 4)
            draw.text(
                (x + w / 2, y + h / 2 + offset),
                line,
                anchor="mm",
                font=font,
                fill="white",
            )
    return np.asarray(image).copy()


def rebet_frame(price="CALL 0.25", wager="RAISE\n2BB  1"):
    return paint(
        (1200, 670),
        (
            ((340, 600, 126, 56), (236, 42, 32), "FOLD"),
            ((472, 600, 126, 56), (36, 79, 214), price),
            ((604, 600, 133, 56), (15, 193, 78), ""),
            ((608, 604, 125, 48), (4, 115, 31), wager),
        ),
    )


def stars_frame(price="CALL $0.25", raise_text="RAISE TO $1"):
    names = ("FOLD", price.replace(" $", "\n$"), raise_text.replace(" $", "\n$"))
    return paint(
        (WIDTH, HEIGHT),
        (
            ((left, 667, right - left, 53), (172, 25, 20), text)
            for (left, right), text in zip(ACTION_BUTTONS, names, strict=True)
            if text
        ),
    )


class WindowActionsTest(unittest.TestCase):
    def setUp(self):
        self.target = SimpleNamespace(hwnd=123, showing=Mock(return_value=True))
        self.state = betting()
        self.hand = object()
        self.view = Felt(600, 300, 0.9, 1200, 670)
        self.action = Mock()
        self.action.return_value = True
        self.addCleanup(patch.stopall)
        patch("window_actions.click_client", self.action).start()
        self.clock = patch("window_actions.monotonic", return_value=100.11).start()
        patch("window_actions.ACTION_DELAY_SECONDS", 0).start()

    def prepare(self, player, frame, *, state=None, hand=None, captured=100.0):
        state = self.state if state is None else state
        call = min(max(state.current), state.limits[0]) - state.current[0]
        spot = SimpleNamespace(
            board_count=state.board_count, visible_raise=True, call_amount=call
        )
        return player.prepare(
            frame,
            spot,
            self.hand if hand is None else hand,
            state,
            (25, 50),
            self.view,
            (),
            captured,
        )

    def inspect(self, player, frame, turn, move, *, captured=100.10):
        player.inspect(
            frame, (frame.shape[1], frame.shape[0]), captured, turn, {"action": move}
        )

    def test_fixed_countdown_waits_for_two_seconds_and_a_fresh_frame(self):
        player = WindowActions(self.target)
        player.arm(True)
        frame = rebet_frame()
        turn = self.prepare(player, frame)
        fold = {"type": "fold"}
        with (
            patch("window_actions.ACTION_DELAY_SECONDS", 2.0),
            patch("window_actions.window_api") as api,
        ):
            api.GetForegroundWindow.return_value = self.target.hwnd
            for step in range(9):
                captured = 100.1 + step * 0.25
                self.clock.return_value = captured + 0.01
                self.inspect(
                    player,
                    frame,
                    replace(turn, captured=captured - 0.1),
                    fold,
                    captured=captured,
                )
                self.action.assert_not_called()
                if step == 0:
                    self.assertEqual(player.status, "Fold in 2.0 s")
            self.clock.return_value = 102.16
            self.inspect(
                player, frame, replace(turn, captured=102.05), fold, captured=102.15
            )
            self.action.assert_called_once()

    def test_countdown_restarts_after_lost_focus_changed_move_or_capture_gap(self):
        player = WindowActions(self.target)
        player.arm(True)
        frame = rebet_frame()
        turn = self.prepare(player, frame)
        fold, call = {"type": "fold"}, {"type": "call", "added": 25}
        with (
            patch("window_actions.ACTION_DELAY_SECONDS", 2.0),
            patch("window_actions.window_api") as api,
        ):
            api.GetForegroundWindow.return_value = self.target.hwnd

            def update(captured, move=fold):
                self.clock.return_value = captured + 0.01
                self.inspect(
                    player,
                    frame,
                    replace(turn, captured=captured - 0.1),
                    move,
                    captured=captured,
                )

            update(100)
            update(100.25)
            self.assertNotEqual(player.status, "Fold in 2.0 s")
            api.GetForegroundWindow.return_value = 124
            update(100.5)
            self.assertIsNone(player.countdown)
            api.GetForegroundWindow.return_value = self.target.hwnd
            update(100.75)
            self.assertEqual(player.status, "Fold in 2.0 s")
            update(101.0, call)
            self.assertEqual(player.status, "Call in 2.0 s")
            update(101.8, call)
            self.assertEqual(player.status, "Call in 2.0 s")
            player.arm(False)
            self.assertIsNone(player.countdown)
            update(104.0)
            self.action.assert_not_called()

    def test_rebet_ocr_and_client_coordinates(self):
        player = WindowActions(self.target)
        frame = rebet_frame()
        turn = self.prepare(player, frame)
        self.assertEqual(
            [(c.kind, c.amount) for c in turn.controls],
            [("fold", None), ("call", 25), ("raise", 100)],
        )
        self.inspect(player, frame, turn, {"type": "fold"})
        self.action.assert_not_called()
        player.arm(True)
        self.inspect(player, frame, turn, {"type": "call", "added": 25})
        self.action.assert_called_once()
        self.assertEqual(self.action.call_args.args[:3], (123, (1200, 670), (535, 628)))

    def test_rebet_only_uses_verified_price_and_maps_cropped_capture(self):
        player = WindowActions(self.target)
        player.arm(True)
        frame = rebet_frame()
        turn = self.prepare(player, frame)
        player.inspect(
            frame, (1200, 744), 100.10, turn, {"action": {"type": "raise", "to": 100}}
        )
        self.action.assert_called_once()
        self.assertEqual(self.action.call_args.args[:3], (123, (1200, 744), (670, 702)))
        self.action.reset_mock()

        frame = rebet_frame("CHECK")
        turn = self.prepare(player, frame, state=betting(free=True), hand=object())
        self.inspect(player, frame, turn, {"type": "check"})
        self.action.assert_called_once()

    def test_rebet_postflop_bet_preset_matches_the_pot(self):
        player = WindowActions(self.target)
        player.arm(True)
        state = betting(free=True)
        frame = rebet_frame("CHECK", "RAISE\n50% 1.50")
        turn = self.prepare(player, frame, state=state)
        self.inspect(player, frame, turn, {"type": "raise", "to": 150})
        self.action.assert_called_once()
        self.assertEqual(player.sent[2], (0, "bet", 150))
        self.assertIsNone(read_label("RAISE 50% 15.00", (0, 0, 5, 5), state, 50))

    def test_stars_labels_for_fold_check_call_and_exact_raise(self):
        for price, wager, state, action, target in (
            ("CALL $0.25", "RAISE TO $1", self.state, {"type": "fold"}, 0),
            ("CHECK", "BET $1", betting(free=True), {"type": "check"}, 1),
            ("CALL $0.25", "RAISE TO $1", self.state, {"type": "call", "added": 25}, 1),
            ("CALL $0.25", "RAISE TO $1", self.state, {"type": "raise", "to": 100}, 2),
            ("", "ALL IN $0.10", betting(cap=35), {"type": "call", "added": 10}, 2),
        ):
            with self.subTest(action=action, price=price):
                self.action.reset_mock()
                frame = stars_frame(price, wager)
                player = WindowActions(self.target, stars=True)
                player.arm(True)
                turn = self.prepare(player, frame, state=state)
                self.inspect(player, frame, turn, action)
                self.action.assert_called_once()
                x, y = self.action.call_args.args[2]
                self.assertEqual((x, y), (round(sum(ACTION_BUTTONS[target]) / 2), 693))

    def test_never_substitutes_amount_or_changed_button(self):
        frame = rebet_frame()
        player = WindowActions(self.target)
        player.arm(True)
        turn = self.prepare(player, frame)
        for action in (
            {"type": "raise", "to": 150},
            {"type": "call", "added": 50},
            {"type": "check"},
        ):
            self.inspect(player, frame, turn, action)
        self.inspect(
            player, rebet_frame("CALL 1.25"), turn, {"type": "raise", "to": 100}
        )
        moved = frame.copy()
        moved[300:310, 610:650] = 255
        self.inspect(player, moved, turn, {"type": "raise", "to": 100})
        self.action.assert_not_called()
        self.assertIsNone(read_label("RAISE 3BB 1", (0, 0, 5, 5), self.state, 50))

    def test_recheck_blocks_repeat_until_previous_action_is_in_history(self):
        player = WindowActions(self.target)
        player.arm(True)
        frame = rebet_frame()
        turn = self.prepare(player, frame)
        self.inspect(player, frame, turn, {"type": "call", "added": 25})
        self.inspect(player, frame, turn, {"type": "fold"})
        player.arm(False)
        player.arm(True)
        self.inspect(player, frame, turn, {"type": "fold"})
        self.action.assert_called_once()
        next_state = replace(
            self.state,
            actions=self.state.actions
            + ({"seat": 0, "type": "call"}, {"seat": 1, "type": "raise", "to": 75}),
            current=(50, 75, 0),
        )
        after = self.prepare(player, frame, state=next_state)
        self.inspect(player, frame, after, {"type": "fold"})
        self.assertEqual(self.action.call_count, 2)

    def test_stars_can_execute_a_fold_already_verified_by_the_table_reader(self):
        player = WindowActions(self.target, stars=True)
        player.arm(True)
        frame = stars_frame("CALL $0.25", "")
        state = betting()
        spot = SimpleNamespace(board_count=0, visible_raise=False, call_amount=25)
        with patch(
            "window_actions.TextReader", side_effect=AssertionError("Redundant OCR")
        ):
            turn = player.prepare(
                frame,
                spot,
                self.hand,
                state,
                (25, 50),
                self.view,
                (),
                100.0,
                verified_buttons=((0, "fold", None), (1, "call", 25)),
            )
        self.inspect(player, frame, turn, {"type": "fold"})
        self.action.assert_called_once()

    def test_consecutive_captures_pass_the_same_published_layout(self):
        source = ScreenShare(SimpleNamespace())
        frame = rebet_frame()
        layout = Layout(1200, 670, (), (), 0, automatic=True)
        identical = replace(layout)
        self.assertIsNot(layout, identical)
        source._read = Mock(return_value=(frame, ""))
        session = TabCoach.__new__(TabCoach)
        session.change, session.stop = Condition(), Event()
        session.share = source
        session.window_actions = WindowActions(self.target)
        session.window_actions.arm(True)
        session.hole_cards, session.confirmed_board = ("As", "Kd"), ()
        session.card_notice, session.current_code, session.guard = "", "verified", True
        session.decision, session.execution_turn = None, None
        source.inspect_window_action = Mock(wraps=session.inspect_window_action)
        encoded = cv2.imencode(".png", cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))[
            1
        ].tobytes()
        frames = source.frames(session.stop)
        try:
            with patch(
                "screen_share.screen_frame",
                side_effect=[(encoded, layout), (encoded, identical)],
            ):
                self.assertIsNone(next(frames)[0])
                self.assertIs(next(frames)[0], encoded)
                self.action.assert_not_called()
                session.decision = {
                    "screen_cards": (("As", "Kd"), ()),
                    "action": {"type": "fold"},
                }
                session.execution_turn = self.prepare(
                    session.window_actions, frame, captured=monotonic()
                )
                self.assertIs(next(frames)[0], encoded)
            self.action.assert_called_once()
            for call in source.inspect_window_action.call_args_list:
                self.assertIs(call.args[2], layout)
        finally:
            source.close()
            frames.close()

    def test_capture_gap_keeps_the_toggle_but_revokes_the_previous_turn(self):
        session = TabCoach.__new__(TabCoach)
        session.change = Condition()
        session.share = SimpleNamespace(closed=False)
        session.window_actions = WindowActions(self.target)
        session.window_actions.arm(True)
        session.execution_turn = object()
        with patch.object(VerifiedCoach, "invalidate", autospec=True) as invalidate:
            session.invalidate("Waiting for a fresh screen capture.")
            self.assertTrue(session.window_actions.armed)
            self.assertIsNone(session.execution_turn)
            invalidate.assert_called_once()
            session.invalidate(CLOSED)
            self.assertFalse(session.window_actions.armed)

    def test_blocked_click_explains_foreground_or_overlay(self):
        player = WindowActions(self.target)
        player.arm(True)
        frame = rebet_frame()
        turn = self.prepare(player, frame)
        self.action.return_value = False
        with patch("window_actions.window_api") as api:
            api.GetForegroundWindow.return_value = 456
            self.inspect(player, frame, turn, {"type": "fold"})
            self.assertIn("foreground", player.status)
            api.GetForegroundWindow.return_value = self.target.hwnd
            self.inspect(player, frame, turn, {"type": "fold"})
            self.assertIn("unobstructed", player.status)
        self.assertIsNone(player.sent)

    def test_stale_frame_lost_window_and_verified_source_gate(self):
        player = WindowActions(self.target)
        player.arm(True)
        frame = rebet_frame()
        turn = self.prepare(player, frame)
        self.inspect(player, frame, replace(turn, captured=99.0), {"type": "fold"})
        self.target.showing.return_value = False
        self.inspect(player, frame, turn, {"type": "fold"})
        self.target.showing.return_value = True
        self.action.assert_not_called()

        session = TabCoach.__new__(TabCoach)
        session.change, session.stop = Condition(), Event()
        session.window_actions, session.execution_turn = player, turn
        session.hole_cards, session.confirmed_board = ("As", "Kd"), ()
        session.decision = {
            "screen_cards": (("As", "Kd"), ()),
            "action": {"type": "fold"},
        }
        session.card_notice, session.current_code, session.guard = "", "verified", True
        layout = object()
        session.share = SimpleNamespace(closed=False, layout=layout)
        enc = cv2.imencode(".png", cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))[1].tobytes()
        session.inspect_window_action(enc, (1200, 670), object(), 100.10)
        self.action.assert_not_called()
        session.inspect_window_action(enc, (1200, 670), layout, 100.10)
        self.action.assert_called_once()
