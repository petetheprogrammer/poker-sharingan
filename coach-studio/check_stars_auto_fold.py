"""Exercise auto-fold with simulated turns and Windows input."""

import unittest
from threading import Condition, Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import engine  # noqa: F401  # Load the installed app's dependency paths.
import window_capture
from stars_auto_fold import StarsAutoFold
from stars_table import ACTION_BUTTONS, HEIGHT, WIDTH, turn_pixels
from tab_coach import TabCoach


def turn_frame():
    frame = np.zeros((HEIGHT, WIDTH, 3), np.uint8)
    for left, right in ACTION_BUTTONS:
        frame[667:720, left:right] = (170, 25, 20)
        frame[681:690, left + 35 : right - 35] = 255
    return frame


class AutoFold(unittest.TestCase):
    def setUp(self):
        self.target = SimpleNamespace(hwnd=123, showing=Mock(return_value=True))
        self.foreground = 123
        self.session = TabCoach.__new__(TabCoach)
        self.session.auto_fold = StarsAutoFold(self.target, spin=False)
        self.session.change, self.session.stop = Condition(), Event()
        self.session.share = SimpleNamespace(closed=False)
        self.session.decision = {"action": {"type": "fold"}}
        self.session.current_code = "verified spot"
        self.session.card_notice = ""
        self.session.revision, self.session.fold_hand = 11, "1000000100"
        self.frame = turn_frame()
        self.view = SimpleNamespace(width=WIDTH, height=HEIGHT)
        self.session.guard = self.view, turn_pixels(self.frame)

    def play_clock(self, speed, *, start=100, turn_seconds=4, change=None):
        elapsed = 0
        first_countdown = None
        self.countdown_seen = False
        self.clicked_at = None
        with (
            patch(
                "stars_auto_fold.monotonic", side_effect=lambda: start + elapsed + 0.02
            ),
            patch("stars_auto_fold.window_api") as api,
            patch("stars_auto_fold.click_client", return_value=True) as click,
        ):
            api.GetForegroundWindow.side_effect = lambda: self.foreground
            for i in range(32):
                elapsed = i / 8
                width = round((turn_seconds - elapsed) * speed)
                self.frame[613:618, 456:566] = 0
                color = (171, 87, 13) if width < 12 else (21, 158, 49)
                self.frame[613:618, 561 - width : 561] = color
                self.session.analyzed_at = start + elapsed - 0.14
                if change:
                    change(self.session, self.frame, elapsed)
                self.session.inspect_stars_frame(self.frame, start + elapsed)
                if self.session.auto_fold.status == "Fold in 2.0 s":
                    first_countdown = elapsed
                    self.countdown_seen = True
                if first_countdown is None or elapsed - first_countdown < 2:
                    click.assert_not_called()
                if click.called and self.clicked_at is None:
                    self.clicked_at = elapsed
            return click

    def test_countdown_starts_immediately_with_time_left_and_clicks_only_once(self):
        self.session.arm_auto_fold(True)
        self.play_clock(4.6, turn_seconds=20).assert_called_once()
        self.assertTrue(self.countdown_seen)
        self.assertGreaterEqual(self.clicked_at, 2)
        self.assertLessEqual(self.clicked_at, 2.25)
        self.assertEqual(self.session.auto_fold.clicked_hand, self.session.fold_hand)
        self.session.revision += 1
        self.play_clock(4.6, start=110).assert_not_called()
        self.session.auto_fold.spin = True
        self.session.fold_hand = "1000000101"
        self.session.guard = self.view, turn_pixels(self.frame, spin=True)
        click = self.play_clock(6.6, start=120)
        click.assert_called_once()
        self.assertEqual(click.call_args.args[:3], (123, (WIDTH, HEIGHT), (716, 693)))

    def test_off_and_other_recommendations_never_click(self):
        self.play_clock(4.6).assert_not_called()
        for decision in (None, {"action": None}, {"action": {"type": "call"}}):
            with self.subTest(decision=decision):
                self.session.arm_auto_fold(True)
                self.session.decision = decision
                self.play_clock(4.6).assert_not_called()

    def test_countdown_needs_enough_time_and_stops_if_disabled_or_unfocused(self):
        def late_decision(session, frame, elapsed):
            session.decision = {
                "action": {"type": "fold" if elapsed >= 2.5 else "call"}
            }

        def disable(session, frame, elapsed):
            if elapsed >= 2:
                session.arm_auto_fold(False)

        def leave_table(session, frame, elapsed):
            if 2 <= elapsed < 3:
                self.foreground = 456
            else:
                self.foreground = self.target.hwnd

        for change in (late_decision, disable, leave_table):
            with self.subTest(change=change.__name__):
                self.session.arm_auto_fold(True)
                self.session.decision = {"action": {"type": "fold"}}
                self.play_clock(17.8, change=change).assert_not_called()
                self.assertEqual(self.countdown_seen, change is not late_decision)

    def test_new_cards_stale_read_and_clock_refill_invalidate_trigger(self):
        def new_card(session, frame, elapsed):
            if elapsed >= 1.75:
                frame[500:505, 450:455] = 255

        def stale(session, frame, elapsed):
            if elapsed >= 1.75:
                session.analyzed_at -= 1

        def refill(session, frame, elapsed):
            if elapsed >= 1.75:
                frame[613:618, 480:561] = (21, 158, 49)

        for change in (new_card, stale, refill):
            with self.subTest(change=change.__name__):
                self.frame = turn_frame()
                self.session.arm_auto_fold(True)
                self.play_clock(4.6, change=change).assert_not_called()


class ClickTarget(unittest.TestCase):
    def setUp(self):
        self.user = Mock()
        self.user.GetForegroundWindow.return_value = 123
        self.user.GetAncestor.return_value = 123
        self.user.GetAsyncKeyState.return_value = 0
        self.user.SendInput.return_value = 2
        self.user.GetClientRect.side_effect = self.client_rect
        self.user.ClientToScreen.side_effect = self.to_screen
        self.user.GetCursorPos.side_effect = self.cursor_pos

    @staticmethod
    def client_rect(hwnd, rect):
        rect._obj.right, rect._obj.bottom = 1024, 726
        return True

    @staticmethod
    def to_screen(hwnd, point):
        point._obj.x += -1920
        point._obj.y += 40
        return True

    def cursor_pos(self, point):
        point._obj.x, point._obj.y = self.user.SetCursorPos.call_args.args
        return True

    def click(self, size=(1024, 726), deadline=101):
        with (
            patch.object(window_capture, "user", self.user),
            patch("window_capture.monotonic", return_value=100),
        ):
            return window_capture.click_client(123, size, (716, 693), deadline)

    def test_click_uses_selected_client_coordinates(self):
        self.assertTrue(self.click())
        self.user.SetCursorPos.assert_called_once_with(-1204, 733)
        count, inputs, _ = self.user.SendInput.call_args.args
        self.assertEqual(count, 2)
        self.assertEqual([i.mouse.flags for i in inputs], [2, 4])

    def test_rejects_covered_resized_expired_or_unfocused_target(self):
        self.assertFalse(self.click(size=(1023, 726)))
        self.assertFalse(self.click(deadline=99))
        self.user.GetAncestor.return_value = 456
        self.assertFalse(self.click())
        self.user.GetAncestor.return_value = 123
        self.user.GetForegroundWindow.side_effect = (123, 456)
        self.assertFalse(self.click())
        self.user.SendInput.assert_not_called()


if __name__ == "__main__":
    unittest.main()
