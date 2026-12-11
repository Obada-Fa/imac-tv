import json
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import apps
import home
import server
import snake


class SnakeLogicTests(unittest.TestCase):
    def test_starts_on_first_valid_direction_and_moves(self):
        game = snake.SnakeGame(cols=10, rows=8, rng=random.Random(1))
        self.assertEqual(game.state, "ready")
        start_head = game.snake[0]
        # Cannot reverse directly into body on start
        self.assertFalse(game.steer(snake.LEFT))
        self.assertEqual(game.state, "ready")
        # Steering up starts the game
        self.assertTrue(game.steer(snake.UP))
        self.assertEqual(game.state, "playing")
        self.assertTrue(game.step())
        self.assertEqual(game.snake[0], (start_head[0], start_head[1] - 1))

    def test_two_turn_queue_prevents_self_reversal_and_preserves_quick_turns(self):
        game = snake.SnakeGame(cols=12, rows=10, rng=random.Random(2))
        game.state = "playing"
        game.direction = snake.RIGHT
        # Rapid UP then LEFT within one tick: both queued, neither reverses the previous
        self.assertTrue(game.steer(snake.UP))
        self.assertTrue(game.steer(snake.LEFT))
        # Queue is full (max 2)
        self.assertFalse(game.steer(snake.DOWN))
        hx, hy = game.snake[0]
        game.step()
        self.assertEqual(game.snake[0], (hx, hy - 1))
        game.step()
        self.assertEqual(game.snake[0], (hx - 1, hy - 1))

    def test_eating_food_grows_snake_updates_score_and_speeds_up(self):
        game = snake.SnakeGame(cols=10, rows=8, rng=random.Random(3))
        game.state = "playing"
        hx, hy = game.snake[0]
        game.food = (hx + 1, hy)
        initial_len = len(game.snake)
        initial_ms = game.tick_ms()
        game.step()
        self.assertEqual(game.score, 1)
        self.assertEqual(game.best, 1)
        self.assertEqual(len(game.snake), initial_len + 1)
        self.assertLess(game.tick_ms(), initial_ms)
        self.assertNotIn(game.food, game.occupied)
        self.assertEqual(len(game.last_dirty), 3)
        # Normal non-eating move also only dirties 3 cells (old tail, old head, new head)
        game.food = (0, 0)
        game.step()
        self.assertEqual(len(game.last_dirty), 3)

    def test_wall_collision_ends_game_and_grace_period_guards_restart(self):
        game = snake.SnakeGame(cols=6, rows=6, rng=random.Random(4))
        game.state = "playing"
        game.snake.clear()
        game.snake.extend([(5, 2), (4, 2), (3, 2)])
        game.occupied = set(game.snake)
        game.direction = snake.RIGHT
        game.step(now=10.0)
        self.assertEqual(game.state, "gameover")
        # Immediate accidental swipe during grace period does not restart
        self.assertFalse(game.steer(snake.UP, now=10.1))
        self.assertEqual(game.state, "gameover")
        # Swipe after grace period resets and starts
        self.assertTrue(game.steer(snake.UP, now=10.5))
        self.assertEqual(game.state, "playing")
        self.assertEqual(game.score, 0)

    def test_self_collision_ends_game(self):
        game = snake.SnakeGame(cols=8, rows=8, rng=random.Random(5))
        game.state = "playing"
        game.snake.clear()
        game.snake.extend([(3, 3), (4, 3), (4, 4), (3, 4), (2, 4)])
        game.occupied = set(game.snake)
        game.direction = snake.DOWN
        game.food = (0, 0)
        game.step(now=5.0)
        self.assertEqual(game.state, "gameover")

    def test_best_score_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snake.json"
            self.assertEqual(snake.load_best(path), 0)
            snake.save_best(17, path)
            self.assertEqual(snake.load_best(path), 17)


class GamesIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        patcher = mock.patch.dict(os.environ, {"IMACTV_DATA_DIR": str(self.data),
                                               "IMACTV_APPS_DIRS": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        apps.refresh()

    def test_games_is_default_home_app_and_offered_once(self):
        self.assertIn("games", apps.DEFAULT_FAVORITES)
        self.assertEqual(apps.item("games")["kind"], "screen")
        # Existing saved favorites with series get games offered once
        (self.data / "home.json").write_text(json.dumps({"favorites": ["movies", "series", "youtube"]}))
        self.assertIn("games", [i["id"] for i in apps.home_apps()])
        # Removing games sets games_offered so removal sticks
        apps.set_favorite("games", False)
        self.assertNotIn("games", [i["id"] for i in apps.home_apps()])
        self.assertTrue(json.loads((self.data / "home.json").read_text()).get("games_offered"))

    def test_server_game_state_reads_game_json(self):
        ctl = server.Controller.__new__(server.Controller)
        ctl.app = "home"
        with mock.patch.object(server, "DATA", self.data):
            self.assertEqual(ctl.game_state(), {"active": False, "name": None})
            (self.data / "game.json").write_text(json.dumps({"active": True, "name": "snake"}))
            self.assertEqual(ctl.game_state(), {"active": True, "name": "snake"})
            # Inactive when another app is in front
            self.assertEqual(ctl.game_state("youtube"), {"active": False, "name": None})

    def test_server_game_directions_use_fast_xtest_without_xdotool(self):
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
        ctl.pointer.key.return_value = True
        ctl._focus_target = mock.MagicMock()
        with mock.patch.object(server, "DATA", self.data), \
             mock.patch.object(server, "playback", return_value={"active": False}), \
             mock.patch.object(server, "command") as cmd_mock:
            (self.data / "game.json").write_text(json.dumps({"active": True, "name": "snake"}))
            self.assertEqual(ctl.action("up", {}), {"ok": True})
            self.assertEqual(ctl.action("right", {}), {"ok": True})
            ctl.pointer.key.assert_any_call("Up")
            ctl.pointer.key.assert_any_call("Right")
            # Focus is throttled (once within 2s) and xdotool is never spawned
            self.assertEqual(ctl._focus_target.call_count, 1)
            cmd_mock.assert_not_called()

    def test_games_screen_renders_and_handles_keys(self):
        from gi.repository import Gtk
        import cairo
        import types
        wrote = []
        shell = types.SimpleNamespace(
            px=lambda n: int(n), scale=1.0, sw=1280, sh=720, home_cfg={}, tops={},
            write_game_state=lambda force=False: wrote.append(force),
        )
        screen = snake.GamesScreen(shell)
        screen.on_enter(False)
        self.assertTrue(screen.active)
        self.assertTrue(wrote)
        self.assertTrue(screen.handle_key("Up"))
        self.assertEqual(screen.game.state, "playing")
        # Back key is not consumed so Home.on_key_press pops the screen
        self.assertFalse(screen.handle_key("Escape"))
        # Render board into a cairo surface with a real blur layer (exercises paint_frost matrix path)
        win = Gtk.OffscreenWindow()
        win.set_default_size(1280, 720)
        win.add(screen)
        win.show_all()
        blur_surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 64, 36)
        screen.backdrop.blur_layers = lambda: [(blur_surf, 1.0)]
        screen.backdrop.blur_k = 1.0
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 800, 500)
        cr = cairo.Context(surf)
        screen.board.size_allocate(screen.board.get_allocation())
        screen.board.on_draw(screen.board, cr)
        screen.on_leave()
        self.assertFalse(screen.active)
        self.assertEqual(screen.game.state, "paused")
        win.destroy()


if __name__ == "__main__":
    unittest.main()
