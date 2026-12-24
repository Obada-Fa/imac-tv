"""Games screen driven the way the phone remote drives it: repeated swipes, then OK."""
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
import snake


def make_screen(launched):
    shell = types.SimpleNamespace(
        px=lambda n: int(n), scale=1.0, sw=1280, sh=720, home_cfg={}, tops={},
        write_game_state=lambda force=False: None,
        open_app_item=lambda item: launched.append(item["id"]))
    screen = snake.GamesScreen(shell)
    screen.on_enter(False)
    return screen


class GamesRemoteTests(unittest.TestCase):
    def setUp(self):
        self.launched = []
        self.screen = make_screen(self.launched)
        self.addCleanup(self.screen.on_leave)

    def test_repeated_swipes_keep_tower_tumble_selected(self):
        for key in ("Right", "Right", "Right", "Up", "Up"):
            self.assertTrue(self.screen.handle_key(key))
            self.assertEqual(self.screen.selected_game, "tower-tumble")
            self.assertNotEqual(self.screen.game.state, "playing")
        self.assertIn("game-selected", self.screen.cards["tower-tumble"].get_style_context().list_classes())

    def test_left_returns_to_snake_and_snake_controls_work(self):
        self.screen.handle_key("Right")
        self.screen.handle_key("Left")
        self.assertEqual(self.screen.selected_game, "snake")
        self.assertNotIn("game-selected", self.screen.cards["tower-tumble"].get_style_context().list_classes())
        self.assertTrue(self.screen.handle_key("Up"))
        self.assertEqual(self.screen.game.state, "playing")

    def test_ok_launches_tower_tumble(self):
        for key in ("Right", "Right", "Return"):
            self.screen.handle_key(key)
        self.assertEqual(self.launched, ["tower-tumble"])
        self.assertNotEqual(self.screen.game.state, "playing")

    def test_phone_actions_through_controller(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name)
        (data / "game.json").write_text(json.dumps({"active": True, "name": "games"}))
        ctl = server.Controller.__new__(server.Controller)
        ctl.app = "home"
        ctl.phase = "ready"
        ctl.last_focus = 0.0
        ctl.lock = mock.MagicMock()
        ctl.action_lock = mock.MagicMock()
        ctl.flow = mock.MagicMock()
        ctl.health_suggestion = None
        ctl.sharing = mock.MagicMock()
        ctl.sharing.state.return_value = {}
        ctl.pointer = mock.MagicMock()
        ctl.pointer.key.side_effect = lambda name: self.screen.handle_key(name) or True
        ctl._focus_target = mock.MagicMock()
        with mock.patch.object(server, "DATA", data), \
             mock.patch.object(server, "playback", return_value={"active": False}), \
             mock.patch.object(server, "command") as cmd:
            for action in ("right", "right", "right"):
                self.assertEqual(ctl.action(action, {}), {"ok": True})
                self.assertEqual(self.screen.selected_game, "tower-tumble")
                self.assertNotEqual(self.screen.game.state, "playing")
            self.assertEqual(ctl.action("ok", {}), {"ok": True})
            cmd.assert_not_called()
        self.assertEqual(self.launched, ["tower-tumble"])


if __name__ == "__main__":
    unittest.main()
