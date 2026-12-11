"""Simple pixel Snake game for the Nexus TV Games screen.

SnakeGame is pure Python (no GTK) so logic and input queuing are directly unit-testable.
GamesScreen renders the board inside Home's shared glass/constellation theme and rasterizes
each frame into a client-side ImageSurface before uploading once to X.
"""
from collections import deque
import json
import os
from pathlib import Path
import random
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, GLib, Pango, PangoCairo

try:
    import cairo
except Exception:  # pragma: no cover
    cairo = None

from screens import Screen, text_label
from widgets import glass
from widgets.network import paint_frost, draw_glow

UP = (0, -1)
DOWN = (0, 1)
LEFT = (-1, 0)
RIGHT = (1, 0)

DIRS = {"Up": UP, "Down": DOWN, "Left": LEFT, "Right": RIGHT,
        "w": UP, "W": UP, "s": DOWN, "S": DOWN, "a": LEFT, "A": LEFT, "d": RIGHT, "D": RIGHT}
OPPOSITE = {UP: DOWN, DOWN: UP, LEFT: RIGHT, RIGHT: LEFT}


def data_dir():
    return Path(os.environ.get("IMACTV_DATA_DIR", str(Path.home() / ".local/share/imactv")))


def load_best(path=None):
    p = path or (data_dir() / "snake.json")
    try:
        raw = json.loads(p.read_text())
        best = raw.get("best", 0) if isinstance(raw, dict) else 0
        return best if isinstance(best, int) and not isinstance(best, bool) and best >= 0 else 0
    except (OSError, ValueError):
        return 0


def save_best(best, path=None):
    p = path or (data_dir() / "snake.json")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"best": int(max(0, best))}))
        os.replace(tmp, p)
    except OSError:
        pass


class SnakeGame:
    """Classic grid Snake with a 2-turn input queue and gentle speed ramp."""

    START_MS = 155
    MIN_MS = 85
    STEP_DEC_MS = 3
    RESTART_GRACE_S = 0.35

    def __init__(self, cols=24, rows=16, rng=None, best=0):
        self.cols = cols
        self.rows = rows
        self.rng = rng or random.Random()
        self.best = max(0, int(best))
        self.reset()

    def reset(self):
        cx, cy = self.cols // 2, self.rows // 2
        self.snake = deque([(cx, cy), (cx - 1, cy), (cx - 2, cy)])
        self.occupied = set(self.snake)
        self.direction = RIGHT
        self.queue = deque()
        self.score = 0
        self.state = "ready"   # ready | playing | paused | gameover | won
        self.ended_at = 0.0
        self.food = self._spawn_food()

    def _spawn_food(self):
        free = [(x, y) for y in range(self.rows) for x in range(self.cols) if (x, y) not in self.occupied]
        return self.rng.choice(free) if free else None

    def tick_ms(self):
        return max(self.MIN_MS, self.START_MS - self.score * self.STEP_DEC_MS)

    def steer(self, direction, now=None):
        """Queue a direction change; starts from ready, or restarts after gameover grace."""
        if direction not in OPPOSITE:
            return False
        t = time.monotonic() if now is None else now
        if self.state in ("gameover", "won"):
            if t - self.ended_at < self.RESTART_GRACE_S:
                return False
            self.reset()
        if self.state == "paused":
            self.state = "playing"
        if self.state == "ready":
            if direction == OPPOSITE[self.direction]:
                return False
            self.direction = direction
            self.queue.clear()
            self.state = "playing"
            return True
        last = self.queue[-1] if self.queue else self.direction
        if direction == last or direction == OPPOSITE[last]:
            return False
        if len(self.queue) < 2:
            self.queue.append(direction)
            return True
        return False

    def toggle_action(self):
        """OK/Enter/tap: start when ready, restart when finished, pause/resume while playing."""
        if self.state == "ready":
            self.state = "playing"
        elif self.state == "playing":
            self.state = "paused"
        elif self.state == "paused":
            self.state = "playing"
        elif self.state in ("gameover", "won"):
            self.reset()
            self.state = "playing"
        return self.state

    def step(self, now=None):
        """Advance one tick. Returns True when the board changed."""
        if self.state != "playing":
            return False
        if self.queue:
            self.direction = self.queue.popleft()
        hx, hy = self.snake[0]
        dx, dy = self.direction
        nx, ny = hx + dx, hy + dy
        if not (0 <= nx < self.cols and 0 <= ny < self.rows):
            self.state = "gameover"
            self.ended_at = time.monotonic() if now is None else now
            return True
        tail = self.snake[-1]
        growing = (nx, ny) == self.food
        if (nx, ny) in self.occupied and (growing or (nx, ny) != tail):
            self.state = "gameover"
            self.ended_at = time.monotonic() if now is None else now
            return True
        self.snake.appendleft((nx, ny))
        self.occupied.add((nx, ny))
        if growing:
            self.score += 1
            if self.score > self.best:
                self.best = self.score
            self.food = self._spawn_food()
            if self.food is None:
                self.state = "won"
                self.ended_at = time.monotonic() if now is None else now
        else:
            removed = self.snake.pop()
            if removed != (nx, ny):
                self.occupied.discard(removed)
        return True


class _SnakeBoard(Gtk.DrawingArea):
    """Frosted Nexus glass frame holding a crisp pixel Snake grid (client-side ImageSurface)."""

    def __init__(self, shell, backdrop, look, game):
        super().__init__()
        self.shell = shell
        self.backdrop = backdrop
        self.look = look
        self.game = game
        self._buf = None
        self._buf_size = (0, 0)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.connect("draw", self.on_draw)

    def _ensure_buf(self, w, h):
        if self._buf is None or self._buf_size != (w, h):
            self._buf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            self._buf_size = (w, h)
        return self._buf

    def _paint_overlay_text(self, cr, bx, by, bw, bh, title, subtitle):
        s = glass.scale_of(self.shell)
        cr.set_source_rgba(0.04, 0.07, 0.12, 0.68)
        cr.rectangle(bx, by, bw, bh)
        cr.fill()
        t_lay = PangoCairo.create_layout(cr)
        t_lay.set_font_description(Pango.FontDescription.from_string(f"{glass.FONT} Light {max(18, int(44 * s))}px"))
        t_lay.set_text(title, -1)
        tw, th = t_lay.get_pixel_size()
        s_lay = PangoCairo.create_layout(cr)
        s_lay.set_font_description(Pango.FontDescription.from_string(f"{glass.FONT} {max(12, int(20 * s))}px"))
        s_lay.set_text(subtitle, -1)
        sw, sh = s_lay.get_pixel_size()
        gap = max(8, int(12 * s))
        total_h = th + gap + sh
        y0 = by + (bh - total_h) / 2
        cr.set_source_rgba(1, 1, 1, 0.95)
        cr.move_to(bx + (bw - tw) / 2, y0)
        PangoCairo.show_layout(cr, t_lay)
        cr.set_source_rgba(0.76, 0.88, 0.96, 0.84)
        cr.move_to(bx + (bw - sw) / 2, y0 + th + gap)
        PangoCairo.show_layout(cr, s_lay)

    def on_draw(self, _w, cr):
        if cairo is None:
            return False
        alloc = self.get_allocation()
        w, h = alloc.width, alloc.height
        if w < 16 or h < 16:
            return False
        s = glass.scale_of(self.shell)
        pad = max(10, int(18 * s))
        # Fit the grid cleanly as crisp whole-pixel squares inside the allocated box
        cols, rows = self.game.cols, self.game.rows
        cell = max(8, min((w - pad * 2) // cols, (h - pad * 2) // rows))
        bw, bh = cell * cols, cell * rows
        fw, fh = bw + pad * 2, bh + pad * 2
        fx, fy = (w - fw) // 2, (h - fh) // 2
        bx, by = fx + pad, fy + pad

        buf = self._ensure_buf(w, h)
        bcr = cairo.Context(buf)
        bcr.set_operator(cairo.OPERATOR_CLEAR)
        bcr.paint()
        bcr.set_operator(cairo.OPERATOR_OVER)

        # Frosted Nexus TV glass card behind the board
        def frame_path(c, grow=0.0):
            glass.tile_path(c, self.look.tile_shape, fx - grow, fy - grow, fw + grow * 2, fh + grow * 2, s, grow)

        if self.look.effects:
            draw_glow(bcr, 0.45, lambda c, g: frame_path(c, g))
        frame_path(bcr)
        if self.look.transparency:
            bcr.save()
            bcr.clip()
            paint_frost(bcr, bcr.get_matrix(), self, self.backdrop)
            bcr.set_source_rgba(0.05, 0.08, 0.13, 0.36)
            bcr.paint()
            bcr.restore()
        else:
            bcr.set_source_rgb(*glass.SOLID)
            bcr.fill()
        frame_path(bcr)
        bcr.set_line_width(max(1.2, 1.5 * s))
        bcr.set_source_rgba(0.68, 0.88, 0.96, 0.34)
        bcr.stroke()

        # Dark pixel playfield interior
        bcr.set_source_rgba(0.035, 0.055, 0.095, 0.82)
        bcr.rectangle(bx, by, bw, bh)
        bcr.fill()

        # Very quiet pixel grid lines
        bcr.set_source_rgba(1, 1, 1, 0.045)
        bcr.set_line_width(1.0)
        for c_i in range(1, cols):
            x = bx + c_i * cell + 0.5
            bcr.move_to(x, by)
            bcr.line_to(x, by + bh)
        for r_i in range(1, rows):
            y = by + r_i * cell + 0.5
            bcr.move_to(bx, y)
            bcr.line_to(bx + bw, y)
        bcr.stroke()

        # Crisp pixel gap inside each cell
        inset = max(1, cell // 14)
        ps = max(2, cell - inset * 2)

        # Food pixel
        if self.game.food is not None:
            fx0, fy0 = self.game.food
            px, py = bx + fx0 * cell + inset, by + fy0 * cell + inset
            bcr.set_source_rgba(0.98, 0.42, 0.48, 0.98)
            bcr.rectangle(px, py, ps, ps)
            bcr.fill()
            hi = max(2, ps // 4)
            bcr.set_source_rgba(1.0, 0.78, 0.80, 0.75)
            bcr.rectangle(px + inset, py + inset, hi, hi)
            bcr.fill()

        # Snake pixels (simple crisp squares, subtle fade toward tail, 2-pixel eyes on head)
        total = max(1, len(self.game.snake))
        for idx, (sx, sy) in enumerate(self.game.snake):
            px, py = bx + sx * cell + inset, by + sy * cell + inset
            if idx == 0:
                bcr.set_source_rgba(0.46, 0.94, 0.74, 1.0)
            else:
                t = min(1.0, idx / max(1, total - 1))
                bcr.set_source_rgba(0.24 + 0.10 * (1 - t), 0.68 + 0.14 * (1 - t), 0.50 + 0.12 * (1 - t), 0.96)
            bcr.rectangle(px, py, ps, ps)
            bcr.fill()
            if idx == 0 and ps >= 8:
                eye = max(2, ps // 5)
                dx, dy = self.game.direction
                if dx == 1:
                    eyes = ((px + ps - eye * 2, py + eye), (px + ps - eye * 2, py + ps - eye * 2))
                elif dx == -1:
                    eyes = ((px + eye, py + eye), (px + eye, py + ps - eye * 2))
                elif dy == -1:
                    eyes = ((px + eye, py + eye), (px + ps - eye * 2, py + eye))
                else:
                    eyes = ((px + eye, py + ps - eye * 2), (px + ps - eye * 2, py + ps - eye * 2))
                bcr.set_source_rgba(0.04, 0.08, 0.12, 0.92)
                for ex, ey in eyes:
                    bcr.rectangle(ex, ey, eye, eye)
                    bcr.fill()

        # Board interior hairline border
        bcr.set_source_rgba(0.68, 0.88, 0.96, 0.22)
        bcr.set_line_width(1.0)
        bcr.rectangle(bx + 0.5, by + 0.5, bw - 1, bh - 1)
        bcr.stroke()

        # Overlay prompts for ready / paused / gameover / won
        if self.game.state == "ready":
            self._paint_overlay_text(bcr, bx, by, bw, bh, "Snake", "Swipe on your phone or press an arrow key")
        elif self.game.state == "paused":
            self._paint_overlay_text(bcr, bx, by, bw, bh, "Paused", "Swipe or tap to continue")
        elif self.game.state == "gameover":
            self._paint_overlay_text(bcr, bx, by, bw, bh, "Game Over",
                                     f"Score {self.game.score}  ·  Best {self.game.best}  ·  Swipe or tap to play again")
        elif self.game.state == "won":
            self._paint_overlay_text(bcr, bx, by, bw, bh, "You Win",
                                     f"Score {self.game.score}  ·  Swipe or tap to play again")

        cr.set_source_surface(buf, 0, 0)
        cr.paint()
        return False


class GamesScreen(Screen):
    header = True
    sname = "games"

    def __init__(self, shell):
        super().__init__(shell)
        p = shell.px
        self.game = SnakeGame(best=load_best())
        self.saved_best = self.game.best
        self.tick_id = 0
        self.beat_id = 0
        self.active = False

        page = self.glass_page()
        self.backdrop.avoid = self.title_band
        page.set_margin_top(p(92))
        page.set_margin_bottom(p(36))
        page.set_margin_start(p(80))
        page.set_margin_end(p(80))

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        top.set_margin_bottom(p(14))
        self.title = text_label("Snake", "set-title")
        self.title.set_halign(Gtk.Align.START)
        self.score_label = text_label("", "hero-info")
        self.score_label.set_halign(Gtk.Align.END)
        self.score_label.set_valign(Gtk.Align.CENTER)
        top.pack_start(self.title, True, True, 0)
        top.pack_end(self.score_label, False, False, 0)
        page.pack_start(top, False, False, 0)

        self.board = _SnakeBoard(shell, self.backdrop, self.look, self.game)
        page.pack_start(self.board, True, True, 0)

        self.hint = text_label("Swipe on your phone or use arrow keys  ·  Back to exit", "set-note")
        self.hint.set_halign(Gtk.Align.CENTER)
        self.hint.set_margin_top(p(14))
        page.pack_start(self.hint, False, False, 0)

        self.connect("unmap", lambda *_: self.on_leave())
        self.connect("destroy", lambda *_: self.dispose())
        self._update_labels()

    def _update_labels(self):
        self.score_label.set_text(f"Score {self.game.score}  ·  Best {self.game.best}")
        if self.game.best > self.saved_best:
            self.saved_best = self.game.best
            save_best(self.saved_best)

    def _stop_tick(self):
        if self.tick_id:
            GLib.source_remove(self.tick_id)
            self.tick_id = 0

    def _schedule_tick(self):
        self._stop_tick()
        if self.active and self.game.state == "playing":
            self.tick_id = GLib.timeout_add(self.game.tick_ms(), self._on_tick)

    def _on_tick(self):
        self.tick_id = 0
        if not self.active:
            return False
        if self.game.step():
            self._update_labels()
            self.board.queue_draw()
        if self.game.state == "playing":
            self._schedule_tick()
        return False

    def _on_beat(self):
        if not self.active:
            self.beat_id = 0
            return False
        if hasattr(self.shell, "write_game_state"):
            self.shell.write_game_state()
        return True

    def on_enter(self, returning):
        self.active = True
        self.snapshot()
        if self.game.state in ("gameover", "won"):
            self.game.reset()
        self._update_labels()
        self.board.queue_draw()
        if hasattr(self.shell, "write_game_state"):
            self.shell.write_game_state(force=True)
        if not self.beat_id:
            self.beat_id = GLib.timeout_add_seconds(5, self._on_beat)
        if self.game.state == "playing":
            self._schedule_tick()

    def on_leave(self):
        was = self.active
        self.active = False
        self._stop_tick()
        if self.beat_id:
            GLib.source_remove(self.beat_id)
            self.beat_id = 0
        if self.game.state == "playing":
            self.game.state = "paused"
        if was and hasattr(self.shell, "write_game_state"):
            self.shell.write_game_state(force=True)

    def dispose(self):
        self.on_leave()

    def handle_key(self, key):
        if key in DIRS:
            was_playing = self.game.state == "playing"
            changed = self.game.steer(DIRS[key])
            if changed:
                self._update_labels()
                self.board.queue_draw()
                if not was_playing or not self.tick_id:
                    self._schedule_tick()
            return True
        if key in ("Return", "KP_Enter", "space"):
            self.game.toggle_action()
            self._update_labels()
            self.board.queue_draw()
            if self.game.state == "playing":
                if not self.tick_id:
                    self._schedule_tick()
            else:
                self._stop_tick()
            return True
        return False
