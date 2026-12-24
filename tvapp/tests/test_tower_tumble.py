"""Tests for Tower Tumble integration in Nexus TV."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps
import music_cast
import server
import snake
import game_kits

STUB_SERVER_JS = """
const http = require('node:http');
const port = Number(process.env.PORT || 8090);
const s = http.createServer((req, res) => {
  if (req.url === '/health') {
    res.writeHead(200, {'Content-Type': 'application/json'});
    res.end(JSON.stringify({ok: true, version: '0.1.0+stub'}));
    return;
  }
  if (req.url === '/host') {
    res.writeHead(200, {'Content-Type': 'text/html'});
    res.end('<h1>Host</h1>');
    return;
  }
  if (req.url === '/') {
    res.writeHead(200, {'Content-Type': 'text/html'});
    res.end('<h1>Phone</h1>');
    return;
  }
  res.writeHead(404);
  res.end('not found');
});
s.listen(port, '127.0.0.1', () => console.log('ready ' + port));
const bye = () => { s.close(() => process.exit(0)); setTimeout(() => process.exit(0), 300).unref(); };
process.on('SIGTERM', bye);
process.on('SIGINT', bye);
"""


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_stub_kit(base, port=None, overrides=None):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    (base / "server.js").write_text(STUB_SERVER_JS, encoding="utf-8")
    kit = {
        "id": "tower-tumble",
        "name": "Tower Tumble",
        "version": "0.1.0+stub",
        "minNode": "22.12.0",
        "start": ["server.js"],
        "port": port if port is not None else _free_port(),
        "health": "/health",
        "host": "/host",
        "join": "/",
    }
    if overrides:
        kit.update(overrides)
    (base / "kit.json").write_text(json.dumps(kit), encoding="utf-8")
    return kit


class KitValidationTests(unittest.TestCase):
    def test_valid_kit_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_stub_kit(tmp, port=8090)
            kit = game_kits.load_kit("tower-tumble", tmp)
            self.assertEqual(kit["id"], "tower-tumble")
            self.assertEqual(kit["port"], 8090)
            self.assertEqual(kit["min_node_tuple"], (22, 12, 0))
            self.assertEqual(kit["start"], ["server.js"])

    def test_missing_or_invalid_kit_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Missing kit.json
            with self.assertRaises(game_kits.KitError) as cm:
                game_kits.load_kit("tower-tumble", tmp)
            self.assertIn("Update", str(cm.exception))

            # Corrupt JSON
            (Path(tmp) / "kit.json").write_text("{not json", encoding="utf-8")
            with self.assertRaises(game_kits.KitError):
                game_kits.load_kit("tower-tumble", tmp)

            # Invalid port
            _write_stub_kit(tmp, overrides={"port": 80})
            with self.assertRaises(game_kits.KitError):
                game_kits.load_kit("tower-tumble", tmp)

            # Invalid minNode
            _write_stub_kit(tmp, overrides={"minNode": "not-a-version"})
            with self.assertRaises(game_kits.KitError):
                game_kits.load_kit("tower-tumble", tmp)

            # Path traversal in start
            _write_stub_kit(tmp, overrides={"start": ["../escape.js"]})
            with self.assertRaises(game_kits.KitError):
                game_kits.load_kit("tower-tumble", tmp)

            # Missing server.js
            _write_stub_kit(tmp, overrides={"start": ["missing.js"]})
            with self.assertRaises(game_kits.KitError):
                game_kits.load_kit("tower-tumble", tmp)

            # Invalid health path
            _write_stub_kit(tmp, overrides={"health": "http://evil/health"})
            with self.assertRaises(game_kits.KitError):
                game_kits.load_kit("tower-tumble", tmp)


class NodeSelectionTests(unittest.TestCase):
    def test_prefers_local_imactv_node_over_system_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            local_node = Path(tmp) / "node" / "bin" / "node"
            local_node.parent.mkdir(parents=True)
            local_node.write_text("#!/bin/sh\n", encoding="utf-8")
            versions = {str(local_node): (22, 14, 0), "/usr/bin/node": (24, 0, 0)}
            binary, ver = game_kits.pick_node(
                (22, 12, 0), local_dir=tmp, which=lambda _: "/usr/bin/node",
                version_fn=lambda b: versions.get(b, (0, 0, 0)),
            )
            self.assertEqual(binary, str(local_node))
            self.assertEqual(ver, (22, 14, 0))

    def test_falls_back_to_system_node_and_rejects_old_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary, ver = game_kits.pick_node(
                (22, 12, 0), local_dir=tmp, which=lambda _: "/usr/bin/node",
                version_fn=lambda _: (24, 15, 0),
            )
            self.assertEqual(binary, "/usr/bin/node")
            self.assertEqual(ver, (24, 15, 0))

            with self.assertRaises(game_kits.NodeError) as cm:
                game_kits.pick_node(
                    (22, 12, 0), local_dir=tmp, which=lambda _: "/usr/bin/node",
                    version_fn=lambda _: (18, 19, 1),
                )
            self.assertIn("22.12.0+", str(cm.exception))
            self.assertIn("18.19.1", str(cm.exception))

            with self.assertRaises(game_kits.NodeError):
                game_kits.pick_node(
                    (22, 12, 0), local_dir=tmp, which=lambda _: None,
                    version_fn=lambda _: (0, 0, 0),
                )


class RunnerLifecycleTests(unittest.TestCase):
    def test_start_health_stop_with_stub_kit(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_dir = Path(tmp) / "kit"
            data_dir = Path(tmp) / "data"
            port = _free_port()
            _write_stub_kit(kit_dir, port=port)

            runner = game_kits.GameRunner()
            self.addCleanup(runner.stop)

            info = runner.start("tower-tumble", directory=kit_dir, data_dir=data_dir, health_timeout=8.0)
            self.assertTrue(runner.running())
            self.assertEqual(info["port"], port)
            self.assertEqual(info["host_url"], f"http://127.0.0.1:{port}/host")
            self.assertTrue((data_dir / "games" / "tower-tumble.log").is_file())

            # Starting again returns the same running instance (single instance)
            again = runner.start("tower-tumble", directory=kit_dir, data_dir=data_dir, health_timeout=8.0)
            self.assertEqual(again["pid"], info["pid"])

            # Private join URL rule
            st = runner.status(lan_ip="192.168.1.42")
            self.assertEqual(st["join_url"], f"http://192.168.1.42:{port}/")
            self.assertIsNone(runner.status(lan_ip="8.8.8.8")["join_url"])
            self.assertIsNone(runner.status(lan_ip="127.0.0.1")["join_url"])

            runner.stop()
            self.assertFalse(runner.running())
            self.assertIsNone(runner.info())


class HomeAndGamesIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        patcher = mock.patch.dict(os.environ, {
            "IMACTV_DATA_DIR": str(self.data),
            "IMACTV_APPS_DIRS": str(self.data),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        apps.refresh()

    def test_home_tile_offered_once_and_removal_sticks(self):
        self.assertIn("tower-tumble", apps.DEFAULT_FAVORITES)
        self.assertEqual(apps.item("tower-tumble")["kind"], "game")
        # Existing saved favorites with series get tower-tumble offered once
        (self.data / "home.json").write_text(json.dumps({
            "favorites": ["movies", "series", "youtube"],
            "anime_offered": True,
            "games_offered": True,
        }))
        self.assertIn("tower-tumble", [i["id"] for i in apps.home_apps()])
        # Removing tower-tumble records tower_tumble_offered so it stays removed
        apps.set_favorite("tower-tumble", False)
        self.assertNotIn("tower-tumble", [i["id"] for i in apps.home_apps()])
        saved = json.loads((self.data / "home.json").read_text())
        self.assertTrue(saved.get("tower_tumble_offered"))
        # Still reachable from phone All apps / shortcuts
        self.assertIn("tower-tumble", [i["id"] for i in apps.others_apps()])
        self.assertIn("tower-tumble", [i["id"] for i in apps.shortcut_candidates()])

    def test_games_screen_lists_tower_tumble_next_to_snake(self):
        opened = []
        shell = types.SimpleNamespace(
            px=lambda n: int(n), scale=1.0, sw=1280, sh=720, home_cfg={}, tops={},
            write_game_state=lambda force=False: None,
            open_app_item=lambda item: opened.append(item),
        )
        screen = snake.GamesScreen(shell)
        self.assertIn("tower-tumble", screen.games_entries)
        self.assertIn("snake", screen.games_entries)
        self.assertTrue(screen.handle_key("Right"))
        self.assertEqual(screen.selected_game, "tower-tumble")
        self.assertTrue(screen.handle_key("Return"))
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]["id"], "tower-tumble")

    def test_controller_missing_kit_shows_notice_island(self):
        ctl = server.Controller.__new__(server.Controller)
        ctl.lock = mock.MagicMock()
        ctl.lock.__enter__ = lambda s: s
        ctl.lock.__exit__ = lambda s, *a: None
        ctl.generation = 1
        ctl.app = "tower-tumble"
        ctl.phase = "opening"
        ctl.error = ""
        ctl.games = game_kits.GameRunner()
        ctl.games_lock = threading.Lock()
        ctl.deps = mock.MagicMock()
        notices = []
        ctl._ui_request = lambda screen, **kw: notices.append((screen, kw))
        ctl._show_home = mock.MagicMock()

        with mock.patch.dict(os.environ, {"IMACTV_TOWER_TUMBLE_DIR": str(self.data / "missing-kit")}), \
             mock.patch.object(server, "DATA", self.data), \
             mock.patch.object(server, "window_for", return_value=None):
            ctl._launch_game("tower-tumble", 1)

        self.assertEqual(ctl.app, "home")
        self.assertTrue(any(s == "notice" and "Update" in kw.get("text", "") for s, kw in notices))


class BrowserCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = tmp.name
        patch = mock.patch.dict(os.environ, {"HOME": tmp.name})      # a snap's profile goes under the home folder
        patch.start()
        self.addCleanup(patch.stop)

    def test_kiosk_command_avoids_login_keyring(self):
        cmd = game_kits.find_browser_cmd("tower-tumble", "http://127.0.0.1:1/", self.data, which=lambda n: "/usr/bin/" + n)
        self.assertIn("--password-store=basic", cmd)
        self.assertIn("--kiosk", cmd)
        self.assertTrue(any(a.startswith("--user-data-dir=") for a in cmd))

    def test_finds_a_browser_in_the_users_local_bin_without_it_on_path(self):
        with tempfile.TemporaryDirectory() as home:
            brave = Path(home) / ".local/bin/brave-browser"
            brave.parent.mkdir(parents=True)
            brave.write_text("#!/bin/sh\n")
            brave.chmod(0o755)
            with mock.patch.dict(os.environ, {"HOME": home, "PATH": str(Path(home) / "empty")}):
                self.assertEqual(game_kits.find_browser_cmd("tower-tumble", "http://127.0.0.1:1/", home)[0], str(brave))
                brave.unlink()
                with self.assertRaisesRegex(RuntimeError, "No browser installed"):
                    game_kits.find_browser_cmd("tower-tumble", "http://127.0.0.1:1/", home, flatpak=lambda _: None)

    def test_flatpak_browser_gets_its_profile_folder_and_window_class(self):
        with tempfile.TemporaryDirectory() as data:
            cmd = game_kits.find_browser_cmd("tower-tumble", "http://127.0.0.1:1/", data, which=lambda n: None,
                                                flatpak=lambda a: "user" if a == "com.brave.Browser" else None)
            profile = Path(data) / "games/browser-profile"
            self.assertEqual(cmd[:4], ["flatpak", "run", "--filesystem=%s" % profile, "com.brave.Browser"])
            self.assertIn("--user-data-dir=%s" % profile, cmd)
            self.assertIn("--class=ImacTvTowerTumble", cmd)
            self.assertNotIn("--no-sandbox", cmd)
            state = profile / "Local State"
            self.assertFalse(json.loads(state.read_text())["brave"]["p3a"]["enabled"])
            state.write_text("the browser's own")
            game_kits.find_browser_cmd("tower-tumble", "http://127.0.0.1:1/", data, which=lambda n: None, flatpak=lambda a: "user")
            self.assertEqual(state.read_text(), "the browser's own")

    def test_browser_order_native_then_flatpak_then_snap(self):
        snap = {"chromium": "/snap/bin/chromium"}.get
        self.assertEqual(game_kits.find_browser({"google-chrome": "/usr/bin/google-chrome", **{"chromium": "/snap/bin/chromium"}}.get,
                                                   lambda a: "user"), ("native", "/usr/bin/google-chrome"))
        self.assertEqual(game_kits.find_browser(snap, lambda a: "system" if "Chromium" in a else None),
                         ("flatpak", "org.chromium.Chromium"))
        self.assertEqual(game_kits.find_browser(snap, lambda a: None), ("snap", "/snap/bin/chromium"))
        cmd = game_kits.find_browser_cmd("tower-tumble", "http://127.0.0.1:1/", self.data, which=snap, flatpak=lambda a: None)
        self.assertIn("--user-data-dir=%s/snap/chromium/common/nexus-tv-tower-tumble" % Path.home(), cmd)

    def test_browser_pids_match_only_the_game_window_class(self):
        with tempfile.TemporaryDirectory() as proc:
            for pid, args in (("41", b"brave\0--user-data-dir=/x\0--class=ImacTvTowerTumble\0"),
                              ("42", b"/app/brave/brave --user-data-dir=/x --class=ImacTvTowerTumble --kiosk"),
                              ("43", b"brave\0--user-data-dir=/x\0--class=ImacTvBrave\0"),
                              ("44", b"grep\0--class=ImacTvTowerTumble\0")):
                (Path(proc) / pid).mkdir()
                (Path(proc) / pid / "cmdline").write_bytes(args)
            self.assertEqual(sorted(game_kits.browser_pids("tower-tumble", Path(proc))), [41, 42])


class FirewallHelperTests(unittest.TestCase):
    def test_firewall_helper_and_check_include_8090(self):
        root = Path(__file__).resolve().parents[1]
        helper = (root / "deploy" / "imactv-firewall").read_text(encoding="utf-8")
        setup = (root / "deploy" / "setup-privileges.sh").read_text(encoding="utf-8")
        self.assertRegex(helper, r'TCP="[^"]*\b8090\b[^"]*"')
        self.assertIn("8090", setup)

        # Check casting reports 8090 when ufw is active and open
        with tempfile.TemporaryDirectory() as tmp:
            etc = Path(tmp) / "etc"
            (etc / "ufw").mkdir(parents=True)
            (etc / "ufw" / "ufw.conf").write_text("ENABLED=yes\n", encoding="utf-8")
            (Path(tmp) / music_cast.NET_FILE).write_text(json.dumps({
                "port": 8766, "started": 100, "heard": [],
                "addresses": [{"iface": "wlan0", "address": "192.168.1.50"}],
            }), encoding="utf-8")
            lines = music_cast.check(
                tmp, {"state": "running"},
                search=lambda a: [f"http://{a}:8766/ytcr/ssdp/device-desc.xml"],
                page=lambda a, p: True,
                etc=str(etc), clock=lambda: 120, fw=lambda arg: "open",
            )
            self.assertTrue(any(ok is True and "8090" in text for ok, text in lines), lines)


if __name__ == "__main__":
    unittest.main()
