"""Two party games as kits: Nexus Play next to Tower Tumble, one at a time (game_kits.py, server.py, snake.py)."""
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps
import game_kits
import server
import snake
from test_tower_tumble import _free_port, _write_stub_kit

ROOT = Path(__file__).resolve().parents[1]


def controller(app="home"):
    ctl = server.Controller.__new__(server.Controller)
    ctl.app, ctl.phase, ctl.error, ctl.generation, ctl.last_focus = app, "ready", "", 1, 0.0
    ctl.lock, ctl.games_lock = threading.RLock(), threading.Lock()
    ctl.action_lock, ctl.flow, ctl.sharing, ctl.pointer, ctl.deps = (mock.MagicMock() for _ in range(5))
    ctl.sharing.state.return_value = {}
    ctl.pointer.key.return_value = False
    ctl.health_suggestion = None
    ctl.games = mock.MagicMock()
    ctl._focus_target, ctl._ui_request, ctl._show_home = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
    return ctl


class ShippedKitsTests(unittest.TestCase):
    def setUp(self):
        self.kits = {game: game_kits.load_kit(game) for game in game_kits.KITS}

    def test_both_games_are_there_and_share_nothing(self):
        self.assertEqual(list(self.kits), ["tower-tumble", "nexus-play"])
        self.assertEqual([self.kits[g]["port"] for g in self.kits], [8090, 8091])
        for field in ("wm_class", "profile"):
            self.assertEqual(len({getattr(k, field) for k in game_kits.KITS.values()}), 2)
        # The names an installed TV already has: its songs, scores and open window depend on them.
        old = game_kits.KITS["tower-tumble"]
        self.assertEqual((old.wm_class, old.profile, old.keys), ("ImacTvTowerTumble", "browser-profile", False))

    def test_every_list_of_games_knows_every_kit(self):
        self.assertEqual(list(snake.PARTY), list(game_kits.KITS))
        script = (ROOT / "web/app.js").read_text(encoding="utf-8")
        icons = script[script.index("const PARTY_ICONS"):script.index("function privateGameUrl")]
        for game, kit in self.kits.items():
            self.assertIn("'%s':" % game, icons)
            self.assertEqual(apps.item(game)["name"], kit["name"])
            self.assertRegex((ROOT / "deploy/imactv-firewall").read_text(), r'TCP="[^"]*\b%d\b' % kit["port"])
            self.assertIn(str(kit["port"]), (ROOT / "deploy/setup-privileges.sh").read_text())

    def test_the_public_kit_has_no_private_addresses_or_home_folders(self):
        private = re.compile(rb"/home/\w|\b192\.168\.\d+\.\d+|\b10\.\d+\.\d+\.\d+\b|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b")
        for path in (ROOT / "games/nexus-play").rglob("*"):
            if path.is_file() and path.suffix not in (".webp", ".png", ".ico", ".woff2"):
                self.assertIsNone(private.search(path.read_bytes()), path)


class OneAtATimeTests(unittest.TestCase):
    def test_the_second_game_ends_the_first_and_a_late_stop_leaves_it_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            for game in game_kits.KITS:
                _write_stub_kit(Path(tmp) / game, overrides={"id": game, "name": game})
            runner = game_kits.GameRunner()
            self.addCleanup(runner.stop)
            runner.start("tower-tumble", Path(tmp) / "tower-tumble", tmp)
            first = runner._proc
            info = runner.start("nexus-play", Path(tmp) / "nexus-play", tmp)
            self.assertIsNotNone(first.poll())
            self.assertEqual(info["id"], "nexus-play")
            self.assertTrue(runner.running("nexus-play"))
            self.assertFalse(runner.running("tower-tumble"))
            self.assertTrue(runner.status("192.168.1.42")["keys"])
            runner.stop("tower-tumble")
            self.assertTrue(runner.running())
            runner.stop("nexus-play")
            self.assertFalse(runner.running())

    def test_a_broken_second_kit_leaves_the_running_game_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_stub_kit(Path(tmp) / "a")
            runner = game_kits.GameRunner()
            self.addCleanup(runner.stop)
            runner.start("tower-tumble", Path(tmp) / "a", tmp)
            with self.assertRaises(game_kits.KitError):     # another game's kit in this one's folder
                runner.start("nexus-play", Path(tmp) / "a", tmp)
            self.assertTrue(runner.running("tower-tumble"))

    def test_back_is_the_pages_only_while_it_shows_a_game(self):
        runner = game_kits.GameRunner()
        for game, answer, expected in (("nexus-play", {"playing": True}, True), ("nexus-play", {"playing": False}, False), ("nexus-play", {}, False),
                                       ("nexus-play", None, False), ("nexus-play", OSError(), False), ("tower-tumble", {"playing": True}, False)):
            runner._proc = types.SimpleNamespace(poll=lambda: None, pid=1)
            runner._kit = {"id": game, "name": "x", "version": "1", "port": 1, "host": "/", "join": "/", "health": "/health"}
            with mock.patch.object(game_kits, "read_health", side_effect=[answer]):
                self.assertIs(runner.page_wants_back(), expected, (game, answer))


class FirewallTests(unittest.TestCase):
    def test_an_older_helper_is_noticed_only_when_the_firewall_is_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "helper"
            helper.write_text('# 8091 in a comment\nTCP="8765 8766 8090 7000"\n')
            self.assertFalse(game_kits.firewall_may_block(8091, tmp, helper))
            (Path(tmp) / "ufw").mkdir()
            (Path(tmp) / "ufw/ufw.conf").write_text("ENABLED=yes\n")
            self.assertTrue(game_kits.firewall_may_block(8091, tmp, helper))
            self.assertFalse(game_kits.firewall_may_block(8090, tmp, helper))
            self.assertFalse(game_kits.firewall_may_block(8091, tmp, ROOT / "deploy/imactv-firewall"))
            self.assertTrue(game_kits.firewall_may_block(8091, tmp, Path(tmp) / "missing"))


class ControllerTests(unittest.TestCase):
    def run_action(self, ctl, *actions):
        with mock.patch.object(server, "playback", return_value={"active": False}), mock.patch.object(server, "command") as cmd:
            for action in actions:
                ctl.action(action, {})
        return [c.args[0][-1] for c in cmd.call_args_list if c.args[0][0] == "xdotool"]

    def test_remote_keys_reach_the_page_several_times_in_a_row(self):
        ctl = controller("nexus-play")
        ctl.games.page_wants_back.return_value = True
        ctl.games.status.return_value = {"active": True, "name": "nexus-play"}
        ctl.select = mock.MagicMock()
        self.assertEqual(self.run_action(ctl, "right", "right", "left", "ok", "back", "down", "down", "up", "ok", "back"),
                         ["Right", "Right", "Left", "Return", "Escape", "Down", "Down", "Up", "Return", "Escape"])
        ctl.select.assert_not_called()

    def test_back_in_the_menu_and_home_always_leave(self):
        ctl = controller("nexus-play")
        ctl.select = mock.MagicMock()
        ctl.games.page_wants_back.return_value = False
        self.assertEqual(self.run_action(ctl, "back"), [])
        ctl.games.page_wants_back.return_value = True
        self.assertEqual(self.run_action(ctl, "home"), [])
        self.assertEqual(ctl.select.call_args_list, [mock.call("home")] * 2)

    def test_leaving_spares_a_game_that_was_opened_again(self):
        ctl = controller("nexus-play")
        ctl._stop_game = mock.MagicMock()
        ctl._leave_game("nexus-play")
        ctl._stop_game.assert_not_called()
        ctl._leave_game("tower-tumble")
        ctl._stop_game.assert_called_once_with("tower-tumble")

    def test_a_browser_that_is_still_opening_is_closed_too(self):
        ctl, pids = controller("home"), [[77], [77], []]
        with mock.patch.object(server, "window_for", return_value=None), mock.patch.object(server.os, "kill") as kill, \
             mock.patch.object(game_kits, "browser_pids", side_effect=lambda g: pids.pop(0) if pids else []):
            pids.insert(0, [77])
            ctl._stop_game("nexus-play")
        self.assertEqual(kill.call_args_list, [mock.call(77, signal.SIGTERM)])
        ctl.games.stop.assert_called_once_with("nexus-play")

    def test_a_missing_browser_is_fetched_in_the_games_own_name(self):
        ctl = controller("nexus-play")
        with mock.patch.object(game_kits, "find_browser", return_value=None):
            ctl._launch_game("nexus-play", 1)
        ctl.deps.want_browser.assert_called_once_with("Nexus Play")
        self.assertIn("browser for Nexus Play", ctl._ui_request.call_args.kwargs["text"])
        self.assertEqual(ctl.app, "home")


class GamesScreenTests(unittest.TestCase):
    def setUp(self):
        self.launched = []
        self.screen = snake.GamesScreen(types.SimpleNamespace(
            px=int, scale=1.0, sw=1280, sh=720, home_cfg={}, tops={}, write_game_state=lambda force=False: None,
            open_app_item=lambda item: self.launched.append((item["id"], item["kind"]))))
        self.screen.on_enter(False)
        self.addCleanup(self.screen.on_leave)

    def test_one_click_opens_nexus_play(self):
        self.screen.cards["nexus-play"].clicked()
        self.assertEqual(self.launched, [("nexus-play", "game")])

    def test_down_goes_to_nexus_play_and_ok_opens_it(self):
        for key, selected in (("Right", "tower-tumble"), ("Down", "nexus-play"), ("Down", "nexus-play"), ("Right", "nexus-play"),
                              ("Up", "tower-tumble"), ("Up", "tower-tumble"), ("Down", "nexus-play")):
            self.assertTrue(self.screen.handle_key(key))
            self.assertEqual(self.screen.selected_game, selected)
            marked = [g for g, c in self.screen.cards.items() if "game-selected" in c.get_style_context().list_classes()]
            self.assertEqual(marked, [selected])
        self.screen.handle_key("Return")
        self.assertEqual(self.launched, [("nexus-play", "game")])
        self.assertNotEqual(self.screen.game.state, "playing")


class InstalledTvTests(unittest.TestCase):
    def test_home_keeps_its_tiles_and_all_apps_gains_the_game(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"IMACTV_DATA_DIR": tmp, "IMACTV_APPS_DIRS": tmp}):
            before = ["movies", "series", "games", "tower-tumble"]
            (Path(tmp) / "home.json").write_text(json.dumps({"favorites": before, "anime_offered": True, "games_offered": True, "tower_tumble_offered": True}))
            apps.refresh()
            self.assertEqual([i["id"] for i in apps.home_apps()], before)
            self.assertNotIn("nexus-play", apps.DEFAULT_FAVORITES)
            self.assertIn("nexus-play", [i["id"] for i in apps.others_apps()])


if __name__ == "__main__":
    unittest.main()
