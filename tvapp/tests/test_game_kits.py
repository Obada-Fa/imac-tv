"""Two party games as kits: Nexus Play next to Tower Tumble, one at a time (game_kits.py, server.py, apps.py)."""
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps
import game_kits
import server
from test_tower_tumble import _free_port, _write_stub_kit

ROOT = Path(__file__).resolve().parents[1]


def no_real_companion(test):
    """Starting nexus-play must never start the shipped Tower Tumble from a test: its port is the TV's own."""
    patcher = mock.patch.dict(os.environ, {"IMACTV_TOWER_TUMBLE_DIR": str(ROOT / "tests/no-such-kit")})
    patcher.start()
    test.addCleanup(patcher.stop)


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
        script = (ROOT / "web/app.js").read_text(encoding="utf-8")
        icons = script[script.index("const PARTY_ICONS"):script.index("function privateGameUrl")]
        for game, kit in self.kits.items():
            self.assertIn("'%s':" % game, icons)
            self.assertEqual(apps.item(game)["name"], game_kits.KITS[apps.current_id(game)].name)
            self.assertRegex((ROOT / "deploy/imactv-firewall").read_text(), r'TCP="[^"]*\b%d\b' % kit["port"])
            self.assertIn(str(kit["port"]), (ROOT / "deploy/setup-privileges.sh").read_text())

    def test_the_public_kit_has_no_private_addresses_or_home_folders(self):
        private = re.compile(rb"/home/\w|\b192\.168\.\d+\.\d+|\b10\.\d+\.\d+\.\d+\b|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b")
        for path in (ROOT / "games/nexus-play").rglob("*"):
            if path.is_file() and path.suffix not in (".webp", ".png", ".ico", ".woff2"):
                self.assertIsNone(private.search(path.read_bytes()), path)


class OneAtATimeTests(unittest.TestCase):
    def setUp(self):
        no_real_companion(self)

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


def until(condition, secs=8.0):
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def answers(port):
    try:
        return (game_kits.read_health(port, timeout=0.5) or {}).get("ok") is True
    except (OSError, ValueError):
        return False


class CompanionTests(unittest.TestCase):
    """Nexus Play brings Tower Tumble's server along (Kit.with_)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.party, self.tower = self.tmp / "nexus-play", self.tmp / "tower-tumble"
        self.party_port = _write_stub_kit(self.party, overrides={"id": "nexus-play", "name": "Nexus Play"})["port"]
        self.tower_port = _write_stub_kit(self.tower)["port"]
        for patcher in (mock.patch.dict(os.environ, {"IMACTV_TOWER_TUMBLE_DIR": str(self.tower)}),
                        mock.patch.object(game_kits, "COMPANION_DELAY", 0.05),
                        mock.patch.object(game_kits, "COMPANION_POLL", 0.02)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.spawned = []       # (folder name, process, env)

    def popen(self, args, **kw):
        proc = game_kits.subprocess.Popen(args, **kw)
        self.spawned.append((Path(kw["cwd"]).name, proc, kw["env"]))
        return proc

    def runner(self, **kw):
        runner = game_kits.GameRunner(popen=self.popen, **kw)
        self.addCleanup(runner.stop)
        return runner

    def start(self, runner):
        return runner.start("nexus-play", self.party, self.tmp / "data", health_timeout=8.0)

    def towers(self):
        return [proc for name, proc, _env in self.spawned if name == "tower-tumble"]

    def all_gone(self):
        return all(proc.poll() is not None for _name, proc, _env in self.spawned)

    def test_both_start_and_stop_together_and_only_nexus_play_is_the_game(self):
        runner = self.runner()
        info = self.start(runner)
        self.assertTrue(until(lambda: answers(self.tower_port)))
        self.assertEqual(info["id"], "nexus-play")
        self.assertEqual(runner.status("192.168.1.42")["name"], "nexus-play")
        self.assertFalse(runner.running("tower-tumble"))
        self.assertTrue((self.tmp / "data/games/tower-tumble.log").is_file())
        # As when it runs alone: nothing but the port is added, so its scores stay where they are.
        env = next(env for name, _p, env in self.spawned if name == "tower-tumble")
        self.assertEqual(env, dict(os.environ, PORT=str(self.tower_port)))
        runner.stop("tower-tumble")     # the controller stops "the other games" before a launch
        self.assertTrue(answers(self.tower_port))
        self.assertEqual(self.start(runner)["pid"], info["pid"])
        self.assertEqual(len(self.spawned), 2)
        runner.stop("nexus-play")
        self.assertTrue(self.all_gone())
        self.assertFalse(answers(self.tower_port))

    def test_a_missing_package_or_node_does_not_stop_nexus_play(self):
        def old_node(min_version, name):
            if name == "Tower Tumble":
                raise game_kits.NodeError("too old")
            return game_kits.pick_node(min_version, name=name)
        with self.assertLogs(game_kits.LOG, "WARNING") as logs:
            runner = self.runner(pick_node_fn=old_node)
            self.start(runner)
            self.assertTrue(until(lambda: any("too old" in line for line in logs.output)))
        self.assertTrue(runner.running("nexus-play"))
        runner.stop()
        (self.tower / "server.js").unlink()
        with self.assertLogs(game_kits.LOG, "WARNING"):
            self.start(runner)
        self.assertTrue(runner.running("nexus-play"))
        self.assertEqual(self.towers(), [])

    def test_a_companion_that_keeps_dying_is_given_up(self):
        (self.tower / "server.js").write_text("process.exit(3);\n")
        with self.assertLogs(game_kits.LOG, "WARNING") as logs:
            runner = self.runner()
            self.start(runner)
            self.assertTrue(until(lambda: any("giving up" in line for line in logs.output)))
        self.assertEqual(len(self.towers()), 1 + game_kits.COMPANION_RESTARTS)
        self.assertTrue(runner.running("nexus-play"))

    def test_a_busy_port_is_left_to_its_owner(self):
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            other.bind(("0.0.0.0", self.tower_port))
            other.listen()
            (self.tower / "server.js").write_text("require('node:http').createServer().listen(Number(process.env.PORT), '0.0.0.0');\n")
            with self.assertLogs(game_kits.LOG, "WARNING") as logs:
                runner = self.runner()
                self.start(runner)
                self.assertTrue(until(lambda: any("giving up" in line for line in logs.output)))
            self.assertTrue(runner.running("nexus-play"))
        self.assertIn(b"EADDRINUSE", (self.tmp / "data/games/tower-tumble.log").read_bytes())

    def test_a_crash_is_followed_by_a_restart(self):
        runner = self.runner()
        self.start(runner)
        self.assertTrue(until(lambda: answers(self.tower_port)))
        with self.assertLogs(game_kits.LOG, "WARNING"):
            self.towers()[0].kill()
            self.assertTrue(until(lambda: len(self.towers()) == 2 and answers(self.tower_port)))
        runner.stop()
        self.assertTrue(self.all_gone())

    def test_the_companion_goes_when_nexus_play_dies(self):
        runner = self.runner()
        self.start(runner)
        self.assertTrue(until(lambda: answers(self.tower_port)))
        self.spawned[0][1].kill()
        self.assertTrue(until(self.all_gone))
        self.assertEqual(len(self.towers()), 1)

    def test_a_failed_start_leaves_nothing_behind(self):
        (self.party / "server.js").write_text("setTimeout(() => process.exit(1), 400);\n")
        runner = self.runner()
        with self.assertRaises(RuntimeError):
            self.start(runner)
        self.assertTrue(until(self.all_gone))
        self.assertFalse(answers(self.tower_port))

    def test_a_slow_companion_neither_delays_the_game_nor_starts_after_a_stop(self):
        asked, release, done = threading.Event(), threading.Event(), threading.Event()

        def slow(min_version, name):
            if name == "Tower Tumble":
                asked.set()
                release.wait(20)
                done.set()
            return game_kits.pick_node(min_version, name=name)
        self.addCleanup(release.set)
        runner = self.runner(pick_node_fn=slow)
        self.start(runner)
        self.assertTrue(asked.wait(5))
        self.assertFalse(done.is_set())
        runner.stop()
        release.set()
        self.assertTrue(done.wait(5))
        time.sleep(0.3)
        self.assertEqual(self.towers(), [])

    def test_two_quick_starts_and_a_stop_leave_no_process(self):
        runner = self.runner()

        def quick():
            try:
                self.start(runner)
            except RuntimeError:        # one may take the other's place; the controller never does this
                pass
        threads = [threading.Thread(target=quick) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        runner.stop()
        self.assertTrue(until(self.all_gone))
        self.assertFalse(answers(self.tower_port))

    def test_after_close_nothing_starts(self):
        runner = self.runner()
        self.start(runner)
        runner.close()
        with self.assertRaises(RuntimeError):
            self.start(runner)
        self.assertTrue(until(self.all_gone))

    def test_the_tv_app_ending_takes_the_companion_even_if_nexus_play_already_died(self):
        ctl = controller("home")
        ctl.games = mock.MagicMock()
        ctl.games.info.return_value = None
        ctl.stop_games()
        ctl.games.close.assert_called_once_with()

    def test_the_firewall_note_looks_at_both_ports(self):
        for blocked in (self.party_port, self.tower_port):
            with mock.patch.object(game_kits, "firewall_may_block", side_effect=lambda port: port == blocked):
                runner = self.runner()
                self.start(runner)
                self.assertTrue(runner.status("192.168.1.42")["firewall"], blocked)
                runner.stop()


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

    def test_a_running_game_gets_directions_over_xtest_without_xdotool(self):
        ctl = controller("nexus-play")
        ctl.games.status.return_value = {"active": True, "name": "nexus-play"}
        ctl.pointer.key.return_value = True
        self.assertEqual(self.run_action(ctl, "up", "right", "ok"), [])
        self.assertEqual(ctl.pointer.key.call_args_list, [mock.call("Up"), mock.call("Right"), mock.call("Return")])
        self.assertEqual(ctl._focus_target.call_count, 1)      # not on every swipe

    def test_without_a_game_server_there_is_no_game(self):
        ctl = controller("home")
        ctl.games.status.return_value = None
        self.assertEqual(ctl.game_state(), {"active": False, "name": None})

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


class InstalledTvTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"IMACTV_DATA_DIR": tmp.name, "IMACTV_APPS_DIRS": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        apps.refresh()

    def saved(self, favorites, **flags):
        (self.data / "home.json").write_text(json.dumps(dict(
            {"favorites": favorites, "anime_offered": True, "tower_tumble_offered": True}, **flags)))

    def home(self):
        return [i["id"] for i in apps.home_apps()]

    def test_a_pinned_tower_tumble_becomes_nexus_play_in_its_place(self):
        self.saved(["movies", "tower-tumble", "series"])
        self.assertEqual(self.home(), ["movies", "nexus-play", "series"])
        apps.set_favorite("youtube", True)
        self.assertEqual(json.loads((self.data / "home.json").read_text())["favorites"],
                         ["movies", "nexus-play", "series", "youtube"])

    def test_no_double_and_it_stays_away_once_unpinned(self):
        for before in (["nexus-play", "series", "tower-tumble"], ["tower-tumble", "series", "nexus-play"]):
            self.saved(before)
            self.assertEqual(self.home(), ["nexus-play", "series"])
            apps.set_favorite("nexus-play", False)
            self.assertEqual(self.home(), ["series"])
            self.assertEqual(json.loads((self.data / "home.json").read_text())["favorites"], ["series"])

    def test_the_offer_is_made_once(self):
        self.saved(["movies", "series"], tower_tumble_offered=False)
        self.assertEqual(self.home(), ["movies", "series", "nexus-play"])
        apps.set_favorite("nexus-play", False)
        self.assertEqual(self.home(), ["movies", "series"])

    def test_one_tile_everywhere(self):
        self.saved(["movies"])
        self.assertIn("nexus-play", apps.DEFAULT_FAVORITES)
        for items in (apps.list_apps(), apps.others_apps(), apps.shortcut_candidates()):
            ids = [i["id"] for i in items]
            self.assertNotIn("tower-tumble", ids)
            self.assertEqual(ids.count("nexus-play"), 1)

    def test_an_old_phone_page_gets_nexus_play(self):
        self.saved(["movies"])
        ctl = controller("home")
        ctl.select = mock.MagicMock()
        ctl.open_app({"id": "tower-tumble"})
        ctl.select.assert_called_once_with("nexus-play")
        apps.set_favorite("tower-tumble", True)
        self.assertEqual(self.home(), ["movies", "nexus-play"])
        apps.set_favorite("tower-tumble", False)
        self.assertEqual(self.home(), ["movies"])
        ctl = controller("home")
        ctl._end_playback, ctl._stop_proc, ctl._save_json = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        ctl.selection_path, ctl.youtube_link = self.data / "selection.json", mock.MagicMock()
        ctl._launch = mock.MagicMock()
        with mock.patch.object(server.threading, "Thread"):
            ctl.select("tower-tumble")
        self.assertEqual(ctl.app, "nexus-play")


    def test_a_pinned_games_tile_becomes_nexus_play(self):
        for before, after in ((["movies", "games", "series"], ["movies", "nexus-play", "series"]),
                              (["games", "series", "nexus-play"], ["nexus-play", "series"]),
                              (["nexus-play", "series", "games"], ["nexus-play", "series"])):
            self.saved(before, games_offered=True)
            self.assertEqual(self.home(), after)
            apps.set_favorite("nexus-play", False)
            self.assertNotIn("nexus-play", self.home())
        self.assertNotIn("games", apps.DEFAULT_FAVORITES)
        for items in (apps.list_apps(), apps.others_apps(), apps.shortcut_candidates()):
            self.assertNotIn("games", [i["id"] for i in items])

    def test_an_old_games_request_opens_nexus_play(self):
        ctl = controller("home")
        ctl.select = mock.MagicMock()
        ctl.open_app({"id": "games"})
        ctl.select.assert_called_once_with("nexus-play")
        ctl._ui_request.assert_not_called()                    # no screen in between
        ctl = controller("home")
        ctl._end_playback, ctl._stop_proc, ctl._save_json = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        ctl.selection_path, ctl.youtube_link = self.data / "selection.json", mock.MagicMock()
        ctl._launch = mock.MagicMock()
        with mock.patch.object(server.threading, "Thread"):
            ctl.select("games")
        self.assertEqual(ctl.app, "nexus-play")


if __name__ == "__main__":
    unittest.main()
