"""Category settings for the TV and the shared timed display confirmation.

Display operations run on workers; the shell owns the confirmation countdown so
it survives resolution changes and trials initiated by a paired phone.
"""
import subprocess
import sys
import threading
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audio_output  # noqa: E402
import backgrounds  # noqa: E402
import wallpapers  # noqa: E402
import display  # noqa: E402
import gpu
import music_cast
import wifi
import bluetooth
import settings_model
import widgets  # noqa: E402
from widgets import glass, pairing, vitals  # noqa: E402
from screens import Screen, text_label, cmd, cover_pixbuf, ASSETS  # noqa: E402
from media import config as media_config  # noqa: E402
from media import arabic as media_arabic  # noqa: E402

PER_ROW = 5
MIN_WIDTH = 640


def settings_css(scale=1.0):
    p = lambda n: max(1, round(n * scale))
    return f"""
.set-page {{ background: #0b121c; }}
.set-title {{ font-size: {p(54)}px; font-weight: 200; color: #fff; text-shadow: 0 2px 3px rgba(0,0,0,0.45); }}
.set-output {{ font-size: {p(58)}px; font-weight: 200; color: #fff; }}
.set-note {{ font-size: {p(20)}px; font-weight: 400; color: rgba(255,255,255,0.6); }}
.set-sheet-title {{ font-size: {p(40)}px; font-weight: 300; color: #fff; }}
entry.set-entry, entry.set-entry:focus {{ background-color: transparent; background-image: none; border: none;
    box-shadow: none; outline: none;
    color: #fff; font-size: {p(24)}px; padding: {p(18)}px 0; caret-color: #fff; }}
.set-page scrolledwindow, .set-page viewport {{ background: transparent; border: none; }}
.set-count {{ font-size: {p(30)}px; font-weight: 300; color: #fff; }}
"""


def fmt_mode(mode):
    size = display.mode_size(mode)
    if not size:
        return mode
    return "%d × %d%s" % (size[0], size[1], "i" if mode.endswith("i") else "")


def fmt_rate(rate):
    if rate is None:
        return ""
    return ("%d Hz" % round(rate)) if abs(rate - round(rate)) < 0.005 else ("%.2f Hz" % rate)


def tv_modes(output):
    """Resolution buttons for one output: [(mode, rate, tags)], interlaced and tiny modes left out."""
    out = []
    pref = (output.get("preferred") or {}).get("mode")
    cur = (output.get("current") or {}).get("mode")
    for e in output["modes"]:
        size = display.mode_size(e["mode"])
        if not size or size[0] < MIN_WIDTH or e["mode"].endswith("i") or not e["rates"]:
            continue
        tags = []
        if e["mode"] == cur:
            tags.append("Current")
        if e["mode"] == pref:
            tags.append("Recommended")
        out.append((e["mode"], display.best_rate(output, e), tags))
    return out


def tv_rates(output):
    """Refresh-rate buttons for the current mode: [(rate, is_current)], highest first."""
    cur = output.get("current")
    if not cur:
        return []
    entry = next((e for e in output["modes"] if e["mode"] == cur["mode"]), None)
    rates = sorted(set(entry["rates"]) if entry else [], reverse=True)
    return [(r, abs(r - cur["rate"]) < 0.02) for r in rates]


def output_label(output):
    name = output["name"]
    kind = "Built-in screen" if name.startswith(display.INTERNAL) else "TV"
    return "%s · %s" % (kind, name)


def chunk(seq, n):
    return [seq[i:i + n] for i in range(0, len(seq), n)]


SUBTITLES = {
    "Appearance": "Make it yours. Shape the look and choose a lighter experience.",
    "Ambient": "Set the mood for the moments between watching.",
    "Display": "A comfortable picture matched to your screen, and where the sound goes.",
    "Playback": "Your languages, quality and watching preferences.",
    "Network": "Wi-Fi and Bluetooth: get this TV and your devices connected.",
    "Connections": "Keep your phone and streaming services close.",
    "System": "Everything you need to keep your TV running smoothly.",
}
GLYPHS = {"Appearance": "appearance", "Ambient": "ambient", "Display": "display", "Playback": "playback",
          "Network": "network", "Connections": "connections", "System": "system"}
RAIL_INDENT = (0, 30, 10, 38, 6, 26)      # a loose constellation, not a straight list
HEADINGS = {'transparency': 'Surfaces & motion', 'style': 'Home screen', 'interval': 'Timing',
            'visualizer': 'While idle', 'sub_default': 'Languages & quality', 'autoplay_next': 'Episodes'}
_ART = {}


def art_surface(path, width, height):
    """Cover-cropped picture as a cairo surface, cached per file + size (re-renders happen on every change)."""
    if not path or glass.cairo is None:
        return None
    try:
        key = (str(path), width, height, Path(path).stat().st_mtime)
    except OSError:
        return None
    surf = _ART.get(key)
    if surf is None:
        try:
            surf = Gdk.cairo_surface_create_from_pixbuf(cover_pixbuf(path, width, height), 1, None)
        except (GLib.Error, OSError):
            return None
        if len(_ART) > 48:
            _ART.clear()
        _ART[key] = surf
    return surf


class SettingsScreen(Screen):
    """Home's language on a menu: the blurred Home photo with a still constellation, a rail of glass nodes
    joined by lines, and a frosted panel of borderless rows (all drawn by widgets.glass)."""
    header = True
    sname = "settings"

    def __init__(self, shell):
        super().__init__(shell)
        px = shell.px
        self.get_style_context().add_class("set-page")
        self.disposed = False
        self.connect("destroy", self.on_destroy)
        self.rows = []
        self.torbox_busy = False
        self.arabic_busy = False
        self.loading = False
        self.outputs = None
        self.sound_outputs = []
        self.busy = False
        self.qr_refresh = None
        self.signal = None
        self.modes = wallpapers.Modes(display.DATA)
        self.memory = getattr(shell, 'settings_memory', {'category': 'Appearance', 'controls': {}, 'scroll': {}})
        shell.settings_memory = self.memory
        self.category = self.memory['category']
        self.look = glass.Look(widgets.load_config(display.DATA))
        overlay = Gtk.Overlay()
        self.pack_start(overlay, True, True, 0)
        self.backdrop = glass.Backdrop(shell, self.look)
        overlay.add(self.backdrop)
        layout = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=px(36))
        layout.set_margin_top(px(146))
        layout.set_margin_start(px(52))
        layout.set_margin_end(px(64))
        layout.set_margin_bottom(px(52))
        overlay.add_overlay(layout)
        rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        rail.set_valign(Gtk.Align.START)
        title = text_label("Settings", "set-title")
        title.set_margin_start(px(30))
        title.set_margin_bottom(px(26))
        rail.pack_start(title, False, False, 0)
        self.rail = glass.RailLinks(shell)
        self.tabs = []
        for i, category in enumerate(settings_model.CATEGORIES):
            b = glass.RailNode(shell, self.backdrop, self.look, category, GLYPHS[category], glass.TINTS[category],
                               lambda c=category: self.enter_category(c), ('category', category),
                               indent=px(RAIL_INDENT[i % len(RAIL_INDENT)]))
            b.connect('focus-in-event', lambda _b, _e, c=category: self.select_category(c) if self.shell.current() is self else False)
            self.rail.add_node(b)
            self.tabs.append(b)
        rail.pack_start(self.rail, False, False, 0)
        layout.pack_start(rail, False, False, 0)
        self.rail_box = rail
        self.backdrop.avoid = self.avoid_rects
        panel = glass.GlassPanel(shell, self.backdrop, self.look, fade=px(32))   # >= the tallest scrolled text line
        self.panel = panel
        layout.pack_start(panel, True, True, 0)
        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=px(6))     # stays put; only rows scroll
        head.set_margin_top(px(34))
        head.set_margin_start(px(66))
        head.set_margin_end(px(66))
        self.title = text_label(self.category, 'set-output')
        self.subtitle = text_label("", "set-note", wrap=True)
        head.pack_start(self.title, False, False, 0)
        head.pack_start(self.subtitle, False, False, 0)
        panel.pack_start(head, False, False, 0)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.EXTERNAL)
        scroll.set_shadow_type(Gtk.ShadowType.NONE)
        scroll.set_margin_start(px(20))
        scroll.set_margin_end(px(20))
        scroll.set_margin_bottom(px(10))
        self.scroll = scroll
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.body.set_margin_bottom(px(40))
        scroll.add(self.body)
        panel.pack_start(scroll, True, True, 0)
        panel.watch(scroll)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.body.pack_start(self.content, False, False, 0)
        if hasattr(shell, 'pair_listeners'):
            shell.pair_listeners.append(self.on_pair)
        self.render()
        if self.memory.get("in_content"):
            key = self.memory["controls"].get(self.category)
            self.last_focus = next((b for row in self.rows for b in row if b.sel_key == key), None)

    def avoid_rects(self):
        """Keep the backdrop's constellation off the rail's labels."""
        pos = self.rail_box.translate_coordinates(self.backdrop, 0, 0)
        w, h = self.rail_box.get_allocated_width(), self.rail_box.get_allocated_height()
        return [(pos[0], pos[1], w, h)] if pos and w > 1 else []

    def on_destroy(self, *_):
        self.disposed = True
        listeners = getattr(self.shell, 'pair_listeners', None)
        if listeners and self.on_pair in listeners:
            listeners.remove(self.on_pair)

    # ---- Screen API
    def focus_groups(self):
        controls = [[b for b in row if b.get_sensitive()] for row in self.rows]
        return [[b] for b in self.tabs] + [row for row in controls if row]

    def first_focus(self, flat):
        return self.tabs[settings_model.CATEGORIES.index(self.category)]

    def track_focus(self, widget):
        self.memory["in_content"] = widget not in self.tabs
        if widget in [b for row in self.rows for b in row]:
            self.memory["controls"][self.category] = widget.sel_key

    def remember(self):
        focus = self.shell.get_focus()
        if focus in [b for row in self.rows for b in row]:
            self.memory['controls'][self.category] = focus.sel_key
        self.memory['scroll'][self.category] = self.scroll.get_vadjustment().get_value()

    def select_category(self, category):
        if category != self.category:
            self.remember()
            self.category = category
            self.memory['category'] = category
            self.render()
        return False

    def enter_category(self, category):
        self.select_category(category)
        flat = [b for row in self.rows for b in row if b.get_sensitive()]
        key = self.memory['controls'].get(category)
        target = next((b for b in flat if b.sel_key == key), flat[0] if flat else None)
        if target:
            target.grab_focus()
            self.reveal(target)

    def handle_key(self, key):
        focus = self.shell.get_focus()
        if focus in self.tabs:
            index = self.tabs.index(focus)
            if key in ('Up', 'Down'):
                self.tabs[max(0, min(len(self.tabs) - 1, index + (1 if key == 'Down' else -1)))].grab_focus()
                return True
            if key in ('Right', 'Return', 'KP_Enter', 'space'):
                self.enter_category(self.category)
                return True
        elif focus and focus.is_ancestor(self):
            if key in ('Escape', 'BackSpace', 'XF86Back', 'Back') and not (isinstance(focus, Gtk.Entry) and key == 'BackSpace' and focus.get_text()):
                self.remember()
                self.tabs[settings_model.CATEGORIES.index(self.category)].grab_focus()
                return True
            if key in ('Up', 'Down'):
                rows = [[b for b in row if b.get_sensitive()] for row in self.rows]
                rows = [row for row in rows if row]
                index = next((i for i, row in enumerate(rows) if focus in row), None)
                if index is not None:
                    column = rows[index].index(focus)
                    row = rows[max(0, min(len(rows) - 1, index + (1 if key == 'Down' else -1)))]
                    target = row[min(column, len(row) - 1)]
                    target.grab_focus()
                    self.reveal(target)
                    return True
            if key in ('Left', 'Right'):
                row = next((row for row in self.rows if focus in row), [])
                if row and not isinstance(focus, Gtk.Entry):
                    index = row.index(focus) + (1 if key == 'Right' else -1)
                    if 0 <= index < len(row):
                        row[index].grab_focus()
                    elif key == 'Left':
                        self.remember()
                        self.tabs[settings_model.CATEGORIES.index(self.category)].grab_focus()
                    return True
        return False

    def on_enter(self, returning):
        self.backdrop.snapshot()
        self.load()

    def reveal(self, widget):
        if widget in self.tabs:
            return
        adj = self.scroll.get_vadjustment()
        pos = widget.translate_coordinates(self.body, 0, 0)
        if not pos:
            return
        y, h, page, m = pos[1], widget.get_allocated_height(), adj.get_page_size(), self.shell.px(110)
        if y - m < adj.get_value():
            adj.set_value(max(0, y - m))
        elif y + h + m > adj.get_value() + page:
            adj.set_value(y + h + m - page)

    # ---- data
    def load(self):
        if self.loading:
            return
        self.loading = True

        def work():
            try:
                outs = display.list_outputs()
            except display.DisplayError as exc:
                print("settings:", exc)
                outs = []
            try:
                sound = audio_output.outputs()
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                print("settings:", exc)
                sound = []
            GLib.idle_add(self.loaded, outs, sound)
        threading.Thread(target=work, daemon=True).start()

    def loaded(self, outs, sound=()):
        if self.disposed:
            return False
        self.loading = False
        self.outputs = outs
        self.sound_outputs = list(sound)
        had = self.shell.get_focus()
        key = getattr(had, "sel_key", None) if had and had.is_ancestor(self) else None
        self.remember()
        self.render()
        self.last_focus = next((b for row in self.focus_groups() for b in row if b.sel_key == key), None) if key else None
        if self.shell.current() is self and not self.shell.sheet:
            self.shell.focus_screen(self)
        return False

    def on_pair(self, *_):
        if self.disposed or self.category != 'Connections':
            return False
        if self.qr_refresh:
            self.qr_refresh()
        if self.signal:
            self.signal.set_net(getattr(self.shell, 'net', None))
        return False

    # ---- view
    def button(self, main, sub, current, key, on_click, value='', toggle=None):
        """A borderless glass row (the name is kept from the old button-based screen)."""
        return glass.GlassRow(self.shell, self.backdrop, self.look, main, sub, value, toggle, current, on_click, key)

    def grid(self, buttons, columns=1, into=None):
        px = self.shell.px
        for line in chunk(buttons, columns):
            if columns == 1:
                (into or self.content).pack_start(line[0], False, False, 0)
            else:
                hb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=px(2))
                hb.set_margin_start(px(6))
                for b in line:
                    hb.pack_start(b, False, False, 0)
                (into or self.content).pack_start(hb, False, False, 0)
            self.rows.append(line)

    def note(self, text, into=None, top=4):
        label = text_label(text, "set-note", wrap=True)
        label.set_margin_start(self.shell.px(46))
        label.set_margin_end(self.shell.px(46))
        label.set_margin_top(self.shell.px(top))
        label.set_margin_bottom(self.shell.px(8))
        (into or self.content).pack_start(label, False, False, 0)
        return label

    def section(self, title, into=None):
        (into or self.content).pack_start(glass.SectionLabel(self.shell, title, self.look), False, False, 0)

    def render(self):
        for c in self.content.get_children():
            self.content.remove(c)
            c.destroy()
        self.rows = []
        self.qr_refresh = self.signal = None
        look = glass.Look(widgets.load_config(display.DATA))
        if look.key() != self.look.key():
            self.look = look
            self.backdrop.set_look(look)
            for w in self.tabs + [self.panel]:
                w.look = look
                w.queue_draw()
        self.title.set_text(self.category)
        self.subtitle.set_text(SUBTITLES[self.category])
        for b in self.tabs:
            b.set_selected(b.sel_key[1] == self.category)
        self.rail.queue_draw()
        if self.category == 'Appearance':
            self.render_background()
        if self.category in ('Appearance', 'Ambient', 'Playback'):
            self.render_fields()
        if self.category == 'Playback':
            cfg = media_config.load()
            mins = cfg['youtube_close_after_paused_min']
            self.section('YouTube')
            self.grid([self.button('Close YouTube when paused', '', False, ('youtube',),
                                   lambda: self.choice_sheet('Close YouTube when paused', [0, 30, 60], mins,
                                                             lambda v: self.apply_setting('youtube_close', {'minutes': v}),
                                                             labels=['Never', 'After 30 min', 'After 60 min']),
                                   value='Never' if not mins else '%s min' % mins)])
        if self.category == 'Network':
            self.render_network()
        if self.category == 'Connections':
            self.render_connections()
        if self.category == 'System':
            self.render_system()
        if self.category == 'Display':
            self.render_display()
        self.content.show_all()
        GLib.idle_add(self.restore_scroll)

    def render_display(self):
        if self.outputs is None:
            self.note("Looking for screens…", top=18)
        shown = [o for o in (self.outputs or []) if o["connected"] and o["modes"]]
        if self.outputs is not None and not shown:
            self.note("This screen's resolution can't be changed here.", top=18)
        for out in sorted(shown, key=lambda o: (not o["primary"], o["name"])):
            cur = out.get("current")
            self.section(output_label(out))
            self.note(("Now %s  ·  %s" % (fmt_mode(cur["mode"]), fmt_rate(cur["rate"]))) if cur else "Switched off", top=0)
            self.section('Resolution')
            self.grid([self.button(fmt_mode(m), "", "Current" in tags, (out["name"], m),
                                   lambda o=out["name"], m=m, r=r: self.pick(o, m, r),
                                   value="  ·  ".join(t for t in tags if t != "Current"))
                       for m, r, tags in tv_modes(out)])
            rates = tv_rates(out)
            if len(rates) > 1:
                self.section('Refresh rate')
                self.grid([self.button(fmt_rate(r), "", is_cur, (out["name"], cur["mode"], r),
                                       lambda o=out["name"], m=cur["mode"], r=r: self.pick(o, m, r))
                           for r, is_cur in rates])
        if shown:
            self.note("A new resolution goes back by itself after %d seconds unless you keep it."
                      % display.TRIAL_SECONDS, top=22)
        if self.sound_outputs:
            self.section('Sound output')
            self.grid([self.button(o["name"], "", o["current"], ("sound", o["id"]), lambda i=o["id"]: self.pick_sound(i))
                       for o in self.sound_outputs])

    # ---- Network: Wi-Fi and Bluetooth (wifi.py, bluetooth.py through the controller, so the phone sees the same)
    def net_state(self):
        if not hasattr(self.shell, 'net_devices'):
            self.shell.net_devices = {'wifi': None, 'bluetooth': None}      # kept across visits: no empty flash
        return self.shell.net_devices

    def render_network(self):
        state = self.net_state()
        wf, bt = state['wifi'], state['bluetooth']
        self.section('Wi-Fi')
        if wf is None:
            self.note("Looking…", top=0)
        elif not wf.get('available'):
            self.note(wifi.describe(wf), top=0)
        else:
            on = bool(wf.get('enabled'))
            self.grid([self.button('Wi-Fi', wifi.describe(wf) if on else 'Off', False, ('wifi', 'power'),
                                   lambda: self.net_call('wifi', {'cmd': 'power', 'on': not on},
                                                         busy='Turning Wi-Fi %s…' % ('off' if on else 'on')), toggle=on)])
            for n in (wf.get('networks') or [])[:14] if on else []:
                sub = ('Connected' if n['active'] else 'Saved' if n['saved'] else
                       'Needs a password' if n['secure'] else 'Open network')
                strength = 'Strong' if n['signal'] >= 70 else 'Good' if n['signal'] >= 45 else 'Weak'
                self.grid([self.button(n['ssid'], sub, n['active'], ('wifi', 'net', n['ssid']),
                                       lambda n=n: self.wifi_pick(n), value=strength)])
                if getattr(self, 'wifi_asking', None) == n['ssid']:
                    self.wifi_entry = self._entry('Password for %s (type it with your phone or a keyboard)' % n['ssid'],
                                                  ('wifi', 'password'), False, lambda s=n['ssid']: self.wifi_join(s), 64)
                    self.grid([self.button('Connect', '', False, ('wifi', 'join'), lambda s=n['ssid']: self.wifi_join(s)),
                               self.button('Cancel', '', False, ('wifi', 'cancel'), self.wifi_cancel)], columns=2)
            if on:
                self.grid([self.button('Look for networks', 'Search again for Wi-Fi nearby', False, ('wifi', 'scan'),
                                       lambda: self.net_call('wifi', {'cmd': 'scan'}, busy='Looking for networks…'))])
            if wf.get('ethernet'):
                self.note("This PC is also on a wired network.", top=2)
        self.section('Bluetooth')
        if bt is None:
            self.note("Looking…", top=0)
        elif not bt.get('available'):
            self.note(bluetooth.describe(bt), top=0)
        else:
            on = bool(bt.get('enabled'))
            self.grid([self.button('Bluetooth', bluetooth.describe(bt), False, ('bt', 'power'),
                                   lambda: self.net_call('bluetooth', {'cmd': 'power', 'on': not on},
                                                         busy='Turning Bluetooth %s…' % ('off' if on else 'on')), toggle=on)])
            for d in (bt.get('devices') or [])[:16] if on else []:
                self.grid([self.button(d['name'], bluetooth.device_line(d), d['connected'], ('bt', 'dev', d['address']),
                                       lambda d=d: self.bt_pick(d))])
            if on:
                scanning = bool(bt.get('scanning'))
                self.grid([self.button('Looking for devices…' if scanning else 'Look for devices',
                                       'Put the speaker, headphones, controller or keyboard in pairing mode', False,
                                       ('bt', 'scan'), self.bt_scan)])
                self.note("Devices that ask for a code to be typed need pairing once from the PC's own Bluetooth "
                          "settings (All apps → PC Settings).", top=2)
        if not getattr(self, '_net_quiet', False):
            self.net_load()

    def net_load(self):
        self.net_call('wifi', {'cmd': 'status'}, timeout=15)
        self.net_call('bluetooth', {'cmd': 'status'}, timeout=15)

    def net_call(self, kind, params, busy=None, timeout=60, focus=None):
        """`kind` ("wifi" or "bluetooth") command off the GTK thread; the answer's state redraws the page."""
        if busy:
            self.shell.toast(busy, 3)

        def work():
            GLib.idle_add(done, cmd(kind, params, timeout=timeout))

        def done(result):
            if self.disposed:
                return False
            res = (result or {}).get('result') or {}
            if not result or not result.get('ok'):
                if params.get('cmd') != 'status':
                    self.shell.toast((result or {}).get('error', 'Could not reach the controller'), 5)
            elif res.get('message') and params.get('cmd') not in ('status', 'scan'):
                self.shell.toast(res['message'], 3 if res.get('done') else 7)
            if isinstance(res.get(kind), dict):
                changed = self.net_state()[kind] != res[kind]
                self.net_state()[kind] = res[kind]
                if changed or focus:
                    self.net_refresh(focus)
            if kind == 'bluetooth':
                self.bt_watch()
            return False
        threading.Thread(target=work, daemon=True).start()

    def net_refresh(self, focus=None):
        """Redraw the Network page with new state, keeping the focus on the same row (or the one named)."""
        if self.disposed or self.category != 'Network':
            return
        had = self.shell.get_focus()
        key = focus or (getattr(had, 'sel_key', None) if had and had not in self.tabs and had.is_ancestor(self) else None)
        text = self.wifi_entry.get_text() if getattr(self, 'wifi_asking', None) and getattr(self, 'wifi_entry', None) else ''
        self.remember()
        self._net_quiet = True
        try:
            self.render()
        finally:
            self._net_quiet = False
        if text and getattr(self, 'wifi_asking', None):
            self.wifi_entry.set_text(text)               # a scan result came in while the password was being typed
            self.wifi_entry.set_position(-1)
        if not key or self.shell.sheet or self.shell.current() is not self:
            return
        flat = [b for row in self.rows for b in row if b.get_sensitive()]
        target = (next((b for b in flat if b.sel_key == key), None)
                  or next((b for b in flat if b.sel_key[:1] == key[:1]), None))       # its device left: same section
        if target:
            target.grab_focus()
            if isinstance(target, Gtk.Entry):
                target.set_position(-1)

    def wifi_pick(self, n):
        ssid = n['ssid']
        if n['active'] or n['saved']:
            choices = ['keep', 'forget'] if n['active'] else ['connect', 'forget']
            labels = ['Stay connected' if n['active'] else 'Connect', 'Forget this network']

            def chosen(what):
                if what == 'connect':
                    self.wifi_connect(ssid)
                elif what == 'forget':
                    self.net_call('wifi', {'cmd': 'forget', 'ssid': ssid}, focus=('wifi', 'net', ssid))
            self.choice_sheet(ssid, choices, choices[0], chosen, labels=labels)
        elif n['secure']:
            self.wifi_asking = ssid
            self.net_refresh(('wifi', 'password'))
        else:
            self.wifi_connect(ssid)

    def wifi_connect(self, ssid, password=''):
        self.net_call('wifi', {'cmd': 'connect', 'ssid': ssid, 'password': password},
                      busy='Connecting to %s…' % ssid, timeout=100, focus=('wifi', 'net', ssid))

    def wifi_join(self, ssid):
        password = self.wifi_entry.get_text()
        if len(password) < 8:
            self.shell.toast("Wi-Fi passwords have at least 8 characters", 4)
            return
        self.wifi_asking = None
        self.net_refresh(('wifi', 'net', ssid))
        self.wifi_connect(ssid, password)

    def wifi_cancel(self):
        ssid, self.wifi_asking = self.wifi_asking, None
        self.net_refresh(('wifi', 'net', ssid))

    def bt_pick(self, d):
        address, key = d['address'], ('bt', 'dev', d['address'])
        if not d['paired'] and not d['connected']:
            self.net_call('bluetooth', {'cmd': 'connect', 'address': address}, busy='Pairing with %s…' % d['name'],
                          timeout=120, focus=key)
            return
        first = 'disconnect' if d['connected'] else 'connect'

        def chosen(what):
            if what != 'cancel':
                busy = {'connect': 'Connecting to %s…', 'disconnect': 'Disconnecting %s…', 'forget': 'Forgetting %s…'}[what]
                self.net_call('bluetooth', {'cmd': what, 'address': address}, busy=busy % d['name'], timeout=80, focus=key)
        self.choice_sheet(d['name'], [first, 'forget', 'cancel'], first, chosen,
                          labels=['Disconnect' if d['connected'] else 'Connect', 'Forget this device', 'Cancel'])

    def bt_scan(self):
        self.net_call('bluetooth', {'cmd': 'scan'}, busy='Looking for Bluetooth devices…', focus=('bt', 'scan'))

    def bt_watch(self):
        """While Bluetooth is looking for devices, ask every 3 s so they show up as they are found."""
        if getattr(self, '_bt_timer', None) or not (self.net_state()['bluetooth'] or {}).get('scanning'):
            return

        def tick():
            self._bt_timer = None
            if not self.disposed and self.category == 'Network':
                self.net_call('bluetooth', {'cmd': 'status'}, timeout=15)
            return False
        self._bt_timer = GLib.timeout_add_seconds(3, tick)

    def render_connections(self):
        px = self.shell.px
        self.section('Phone')
        pair = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=px(30))
        card, self.qr_refresh = pairing.qr_card(self.shell, px(6), photo=self.backdrop)
        card.set_valign(Gtk.Align.START)
        card.set_margin_start(px(40))
        card.set_margin_top(px(6))
        pair.pack_start(card, False, False, 0)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.signal = glass.SignalLine(self.shell, self.look)
        self.signal.set_net(getattr(self.shell, 'net', None))
        self.signal.set_margin_start(px(46))
        self.signal.set_margin_top(px(8))
        side.pack_start(self.signal, False, False, 0)
        self.note('Scan the code with your phone on the same Wi-Fi, or open the address and enter the code.',
                  into=side, top=6)
        self.grid([self.button('Show the code full screen', '', False, ('pairing',), self.shell.show_pairing),
                   self.button('Disconnect other phones', '', False, ('access', 'other_phones'),
                               lambda: self.confirm_access('other_phones')),
                   self.button('Disable legacy link', '', False, ('access', 'old_link'),
                               lambda: self.confirm_access('old_link'))], into=side)
        pair.pack_start(side, True, True, 0)
        self.content.pack_start(pair, False, False, 0)
        self.section('Show on TV')
        self.sharing_status = self.note('', top=0)
        self.update_sharing(getattr(self.shell, 'settings_status', {}) or {})
        self.note('iPhone: Control Center → Screen Mirroring → Nexus TV.\n'
                  'Android: Share to Nexus TV or open Mirror screen in the app.\n'
                  'Either phone: open Show on TV in the paired web remote.', top=0)
        self.grid([self.button('Stop sharing', '', False, ('share', 'stop'),
                               lambda: cmd('sharing', {'cmd': 'stop'})),
                   self.button('Restart AirPlay', '', False, ('share', 'restart'),
                               lambda: cmd('sharing', {'cmd': 'restart_airplay'}))])
        self.render_music_cast()                         # beside phone pairing: it's the other thing a phone links to
        self.render_torbox()

    def update_sharing(self, state):
        sharing = state.get('sharing') or {}
        item = sharing.get('item') or {}
        text = (item.get('name') or ('Mirroring a phone' if sharing.get('source') else None)
                or sharing.get('error') or ('AirPlay ready' if sharing.get('airplay_ready') else ''))
        self.sharing_status.set_text(text)
        self.sharing_status.set_visible(bool(text))

    def render_music_cast(self):
        """Music casting: on/off, restart, a "Link with TV code" for when the phone can't find the TV over the
        Wi-Fi, and a check of each step a phone goes through to list "Nexus Music" (music_cast.check)."""
        self.section('Music casting')
        self.cast_status = self.note("Checking…", top=0)
        # The YouTube app's "Enter TV code", always on show: linking with it lists "Nexus Music" on that phone even when
        # the Wi-Fi search can't find the TV. YouTube renews the code every few minutes; we re-read it every minute.
        on = music_cast.Supervisor(display.DATA).enabled()
        self.cast_code_label = self.note("YouTube TV code  ·  asking YouTube…" if on else
                                         "YouTube TV code  ·  switch casting on to get one", top=0)
        self.cast_detail = self.note("", top=0)          # the check, right where the eye already is
        self.cast_detail.set_no_show_all(True)
        self.grid([self.button('Cast from YouTube Music', 'Sound only, from the YouTube or YouTube Music app', False,
                               ('cast', 'toggle'), lambda: self.cast_service('stop' if on else 'start'), toggle=on),
                   self.button('Check casting', 'Find out why "Nexus Music" is missing from the cast menu', False,
                               ('cast', 'check'), self.cast_check),
                   self.button('Restart casting', 'Starts the receiver again', False,
                               ('cast', 'restart'), lambda: self.cast_service('restart'))])
        self.cast_service('status')
        if on:
            self.cast_code()
        if getattr(self, '_code_timer', None):
            GLib.source_remove(self._code_timer)
        self._code_timer = GLib.timeout_add_seconds(60, self._code_tick)

    def _code_tick(self):
        if self.disposed or self.category != 'Connections':
            self._code_timer = None
            return False
        if music_cast.Supervisor(display.DATA).enabled():
            self.cast_code()
        return True

    def _cast_detail(self, text):
        self.cast_detail.set_text(text)
        self.cast_detail.set_visible(bool(text))

    def _cast_call(self, command, on_done, timeout=15):
        """music_cast_service `command` off the GTK thread; on_done(result dict or None) on it, only while
        Connections is still the page shown."""
        page = self.category

        def work():
            result = cmd('music_cast_service', {'cmd': command}, timeout=timeout)
            GLib.idle_add(done, result)

        def done(result):
            if not self.disposed and self.category == page == 'Connections':
                on_done((result or {}).get('result'), result)
            return False
        threading.Thread(target=work, daemon=True).start()

    def cast_code(self, tries=0):
        label = self.cast_code_label
        how = "YouTube or YouTube Music app → Settings → Watch on TV → Enter TV code"

        def show(text):
            if label is self.cast_code_label:            # not a page that was rebuilt since
                label.set_text(text)

        def again():
            if label is self.cast_code_label and not self.disposed:
                self.cast_code(tries + 1)
            return False

        def done(res, raw):
            code = (res or {}).get('pair_code') or {}
            if code.get('code'):
                show("YouTube TV code  %s\n%s. Link it again after about a week." % (code['code'], how))
            elif code.get('error'):
                show("YouTube TV code  ·  YouTube didn't give one: %s" % code['error'])
            elif tries < 8:                              # YouTube's first code, or a receiver still starting
                GLib.timeout_add(1500, again)
            elif not res:
                show("YouTube TV code  ·  %s" % (raw or {}).get('error', 'could not reach the controller'))
            elif not (res or {}).get('pair_code'):
                show("YouTube TV code  ·  casting isn't running yet")
            else:
                show("YouTube TV code  ·  YouTube didn't answer; check the TV's internet")
        self._cast_call('pair_code', done)

    def cast_check(self):
        self._cast_detail("Checking, as a phone on the Wi-Fi would…")
        marks = {True: '✓', False: '✗', None: '•'}

        def done(res, raw):
            lines = (res or {}).get('check')
            if not lines:
                self._cast_detail((raw or {}).get('error', 'Could not reach the controller'))
                return
            status = (res or {}).get('music_cast_service')
            if status:
                self.cast_status.set_text(music_cast.describe(status))
            shown = [l for l in lines if not (l.get('ok') and l.get('text', '').startswith('Receiver:'))]  # the status line says it
            self._cast_detail("\n".join("%s  %s" % (marks.get(l.get('ok')), l.get('text', '')) for l in shown))
        self._cast_call('check', done, timeout=40)

    def cast_service(self, command):
        if command != 'status':
            self.cast_status.set_text({'start': 'Starting…', 'stop': 'Stopping…', 'restart': 'Restarting…'}[command])

        def done(res, raw):
            status = (res or {}).get('music_cast_service')
            if command == 'status':
                self.cast_status.set_text(music_cast.describe(status))
            else:
                if not status:
                    self.shell.toast((raw or {}).get('error', 'Could not reach the controller'), 5)
                self.rerender(('cast', 'toggle' if command != 'restart' else 'restart'))
        self._cast_call(command, done)

    def render_torbox(self):
        px = self.shell.px
        self.section('TorBox')
        self.torbox_status = self.note("", top=0)
        self.torbox_entry = Gtk.Entry()
        self.torbox_entry.set_visibility(False)
        self.torbox_entry.set_max_length(128)
        self.torbox_entry.set_placeholder_text("Paste your TorBox API key")
        self.torbox_entry.get_style_context().add_class("set-entry")
        self.torbox_entry.sel_key = ("torbox", "key")
        self.torbox_entry.connect("activate", lambda *_: self.save_torbox())
        field = glass.GlassField(self.shell, self.backdrop, self.look, self.torbox_entry)
        field.set_margin_start(px(30))
        field.set_margin_end(px(30))
        field.set_margin_top(px(4))
        field.set_margin_bottom(px(6))
        self.content.pack_start(field, False, False, 0)
        self.rows.append([self.torbox_entry])
        self.torbox_save = self.button("Save API key", "Checked with TorBox", False, ("torbox", "save"), self.save_torbox)
        self.torbox_remove = self.button("Remove key", "Disconnect TorBox", False, ("torbox", "remove"),
                                         lambda: self.change_torbox("torbox_remove"))
        self.grid([self.torbox_save, self.torbox_remove])
        self.update_torbox(bool(media_config.read_key()))
        self.note("You can also add or change this key from your phone's Settings.", top=6)
        self.render_arabic()

    def _entry(self, placeholder, key, hidden, on_activate, max_length=128):
        px = self.shell.px
        entry = Gtk.Entry()
        entry.set_visibility(not hidden)
        entry.set_max_length(max_length)
        entry.set_placeholder_text(placeholder)
        entry.get_style_context().add_class("set-entry")
        entry.sel_key = key
        entry.connect("activate", lambda *_: on_activate())
        field = glass.GlassField(self.shell, self.backdrop, self.look, entry)
        field.set_margin_start(px(30))
        field.set_margin_end(px(30))
        field.set_margin_top(px(4))
        field.set_margin_bottom(px(6))
        self.content.pack_start(field, False, False, 0)
        self.rows.append([entry])
        return entry

    def render_arabic(self):
        """ArabP2P login (Arabic dubs, Arabic series and movies, through TorBox) and an optional TMDB key."""
        self.section('Arabic sources')
        self.arabic_busy = False
        self.arabic_status = self.note("", top=0)
        self.arabic_user = self._entry("ArabP2P username", ("arabic", "user"), False, lambda: self.arabic_pass.grab_focus(), 64)
        self.arabic_pass = self._entry("ArabP2P password", ("arabic", "pass"), True, self.save_arabic)
        self.arabic_save = self.button("Sign in", "Checked with ArabP2P", False, ("arabic", "save"), self.save_arabic)
        self.arabic_remove = self.button("Sign out", "Forget the ArabP2P login", False, ("arabic", "remove"),
                                         lambda: self.change_arabic("arabic_remove"))
        self.grid([self.arabic_save, self.arabic_remove])
        self.tmdb_entry = self._entry("TMDB key (optional, better Arabic titles)", ("arabic", "tmdb"), True,
                                      self.save_tmdb, 400)
        self.tmdb_save = self.button("Save TMDB key", "Optional", False, ("arabic", "tmdb_save"), self.save_tmdb)
        self.tmdb_remove = self.button("Remove TMDB key", "Use Wikidata names", False, ("arabic", "tmdb_remove"),
                                       lambda: self.change_arabic("tmdb_remove"))
        self.grid([self.tmdb_save, self.tmdb_remove])
        self.sub_keys = {}
        for provider, name, why in (("subdl", "SubDL", "free key at subdl.com → Account → API"),
                                    ("subsource", "Subsource", "free key at subsource.net → Account → API")):
            entry = self._entry(f"{name} API key (Arabic subtitles)", ("arabic", provider), True,
                                lambda p=provider: self.save_sub_key(p), 200)
            save = self.button(f"Save {name} key", why, False, ("arabic", provider + "_save"),
                               lambda p=provider: self.save_sub_key(p))
            remove = self.button(f"Remove {name} key", "", False, ("arabic", provider + "_remove"),
                                 lambda p=provider: self.change_arabic("subtitle_key_remove", {"provider": p}))
            self.grid([save, remove])
            self.sub_keys[provider] = (entry, save, remove)
        self.update_arabic(media_arabic.status_public())
        self.note("Arabic releases show first in a title's Sources and play through TorBox, which seeds them back "
                  "so your ArabP2P ratio stays fine. Search in Arabic works too. With a SubDL or Subsource key, "
                  "normal releases also get the best-fitting Arabic subtitles.", top=6)

    def update_arabic(self, status):
        if self.category != "Connections" or not hasattr(self, "arabic_status") or not status:
            return
        if status.get("arabp2p"):
            text = f"Signed in as {status.get('user')}"
            text += "" if status.get("ready") else "  ·  add a TorBox key above to play these"
        else:
            text = "Not signed in  ·  sign up at arabp2p.net, then sign in here"
        text += "  ·  TMDB titles" if status.get("tmdb") else ""
        subs = [n for p, n in (("subdl", "SubDL"), ("subsource", "Subsource")) if status.get(p)]
        text += ("  ·  Arabic subtitles from " + " and ".join(subs)) if subs else ""
        self.arabic_status.set_text(text)
        self.arabic_remove.set_sensitive(bool(status.get("arabp2p")) and not self.arabic_busy)
        self.tmdb_remove.set_sensitive(bool(status.get("tmdb")) and not self.arabic_busy)
        for provider, (_entry, _save, remove) in getattr(self, "sub_keys", {}).items():
            remove.set_sensitive(bool(status.get(provider)) and not self.arabic_busy)

    def save_arabic(self):
        user, password = self.arabic_user.get_text().strip(), self.arabic_pass.get_text()
        self.arabic_pass.set_text("")
        if not user or not password:
            self.shell.toast("Enter your ArabP2P username and password", 4)
            return
        self.change_arabic("arabic_login", {"user": user, "password": password})

    def save_tmdb(self):
        key = self.tmdb_entry.get_text().strip()
        self.tmdb_entry.set_text("")
        if not key:
            self.shell.toast("Paste your TMDB key first", 4)
            return
        self.change_arabic("tmdb_key", {"key": key})

    def save_sub_key(self, provider):
        entry = self.sub_keys[provider][0]
        key = entry.get_text().strip()
        entry.set_text("")
        if not key:
            self.shell.toast("Paste the API key first", 4)
            return
        self.change_arabic("subtitle_key", {"provider": provider, "key": key})

    def _arabic_widgets(self):
        extra = [w for trio in getattr(self, "sub_keys", {}).values() for w in trio]
        return [self.arabic_user, self.arabic_pass, self.arabic_save, self.arabic_remove,
                self.tmdb_entry, self.tmdb_save, self.tmdb_remove] + extra

    def change_arabic(self, action, params=None):
        if self.arabic_busy:
            return
        self.arabic_busy = True
        for w in self._arabic_widgets():
            w.set_sensitive(False)
        self.shell.toast({"arabic_login": "Signing in to ArabP2P…", "tmdb_key": "Checking with TMDB…",
                         "subtitle_key": "Checking the key…"}.get(action, "Saving…"), 3)

        def work():
            result = cmd(action, params, timeout=25)
            GLib.idle_add(self.arabic_changed, result)
        threading.Thread(target=work, daemon=True).start()

    def arabic_changed(self, result):
        self.arabic_busy = False
        if self.category != "Connections":
            return False
        for w in self._arabic_widgets():
            w.set_sensitive(True)
        self.update_arabic(media_arabic.status_public())
        ok = result and result.get("ok")
        self.shell.toast("Arabic sources saved" if ok else (result or {}).get("error", "Couldn't reach the controller"),
                         3 if ok else 6)
        self.arabic_save.grab_focus()
        return False

    def update_torbox(self, configured):
        if self.category != "Connections":
            return
        self.torbox_status.set_text("Connected" if configured else "Not connected  ·  add an API key to stream")
        self.torbox_remove.set_sensitive(configured and not self.torbox_busy)

    def save_torbox(self):
        key = self.torbox_entry.get_text().strip()
        self.torbox_entry.set_text("")
        if not key:
            self.shell.toast("Paste your TorBox API key first", 4)
            return
        self.change_torbox("torbox_key", {"key": key})

    def change_torbox(self, action, params=None):
        if self.torbox_busy:
            return
        self.torbox_busy = True
        for w in (self.torbox_entry, self.torbox_save, self.torbox_remove):
            w.set_sensitive(False)
        self.shell.toast("Checking with TorBox…" if action == "torbox_key" else "Removing key…", 3)

        def work():
            result = cmd(action, params, timeout=15)
            GLib.idle_add(self.torbox_changed, result)
        threading.Thread(target=work, daemon=True).start()

    def torbox_changed(self, result):
        self.torbox_busy = False
        if self.category != "Connections":
            return False
        self.torbox_entry.set_sensitive(True)
        self.torbox_save.set_sensitive(True)
        self.update_torbox(bool(media_config.read_key()))
        ok = result and result.get("ok")
        self.shell.toast("TorBox settings saved" if ok else (result or {}).get("error", "Couldn't reach the controller"),
                         3 if ok else 6)
        self.torbox_save.grab_focus()
        return False

    def render_background(self):
        """Every wallpaper mode as a tile (OK uses it), then the pictures of the mode being looked at."""
        cfg = widgets.load_config(display.DATA)
        modes = self.modes.list()
        by = {m['id']: m for m in modes}
        pics = {m['id']: self.modes.pictures(m['id'], cfg['bg_off'].get(m['id'], ())) for m in modes}
        source = cfg['background']
        if source not in by or (by[source]['kind'] == 'library' and not pics[source]):
            source = wallpapers.FOCUS
        view = self.memory.get('bg_view')
        if view not in by:
            view = self.memory['bg_view'] = source
        home = self.shell.tops.get('home')
        photo = getattr(home, 'current_item', None) or {}
        self.section('Background')
        tiles = []
        for m in modes:
            mine = pics[m['id']]
            cover = next((i for i in mine if i['on']), None)
            if m['kind'] == 'feed':
                path = (photo.get('path') if photo.get('source') in ('bing', 'wikimedia') else None) or \
                    (self.modes.thumb_path(m['id'], cover['id']) if cover else ASSETS / 'preview-youtube-nature.png')
                sub = m['desc']
            else:
                path = self.modes.thumb_path(m['id'], cover['id']) if cover else None
                sub = ('%d picture%s' % (len(mine), '' if len(mine) == 1 else 's')) if mine else 'No pictures yet'
            tiles.append(self.picture_button(m['name'], sub, source == m['id'], ('bg', m['id']),
                                             lambda k=m['id']: self.choose_background(k), path))
        tiles.append(self.picture_button('New mode', 'Your own collection', False, ('bg', '+new'),
                                         lambda: self.name_sheet('Name the new mode', '', lambda name: self.apply_setting(
                                             'bg_mode_create', {'name': name}, ('bg', '+new'))), None))
        self.grid(tiles, columns=2)
        if self.modes.removed():
            self.grid([self.button('Restore built-in modes', ', '.join(n for i, n, _ in wallpapers.BUILTIN
                                                                     if i in self.modes.removed()),
                                   False, ('bg', '+restore'), lambda: self.apply_setting('bg_modes_restore', {}, ('bg', '+restore')))])
        mode, mine = by[view], pics[view]
        on = sum(1 for i in mine if i['on'])
        feed = mode['kind'] == 'feed'
        if feed:
            title = '%s  ·  %d photos, %d shown' % (mode['name'], len(mine), on)
        else:
            title = '%s  ·  %d of %d on' % (mode['name'], on, len(mine)) if mine else mode['name']
        self.section(title)
        self.grid([self.button('Mode options', 'Rename' + ('' if feed else ' or remove') + ' this mode', False,
                               ('bg', 'mode', view), lambda: self.mode_options(view))])
        if feed:
            self.note('New photos arrive every day. Hide one to skip it, or save it into one of your modes to keep it.')
        elif not mine:
            self.note('Add pictures from the phone: Settings → Appearance → Background on the Nexus TV page.')
        tiles = []
        for item in mine:
            bid = item['id']
            sub = ('Shown' if item['on'] else 'Hidden') if feed else ('In rotation' if item['on'] else 'Paused')
            tiles.append(self.picture_button(item['name'], sub, item['on'], ('bg', 'pic', bid),
                                             lambda b=bid: self.picture_options(view, b),
                                             self.modes.thumb_path(view, bid), width=300, height=169))
        self.grid(tiles, columns=3)

    def picture_button(self, title, sub, current, key, action, path, width=440, height=248):
        px = self.shell.px
        return glass.PictureTile(self.shell, self.backdrop, self.look, title, sub,
                                 art_surface(path, px(width), px(height)), current, action, key, width, height)

    def choose_background(self, mode_id):
        """OK on a mode tile: use it and show its pictures; an empty one is only opened, to fill it."""
        self.memory['bg_view'] = mode_id
        mode = self.modes.get(mode_id)
        if mode and mode['kind'] == 'library' and not self.modes.library(mode_id).count():
            self.shell.toast('Add pictures to %s from your phone, then choose it' % mode['name'], 5)
            self.rerender(('bg', mode_id))
            return
        self.apply_setting('background_set', {'source': mode_id}, ('bg', mode_id))

    def mode_options(self, mode_id):
        mode = self.modes.get(mode_id)
        if not mode:
            return
        actions, labels = ['rename'], ['Rename…']
        if mode_id != wallpapers.FOCUS:
            actions.append('delete')
            labels.append('Remove mode…' if mode['builtin'] else 'Delete mode and its pictures…')
        rename = lambda: self.name_sheet('Rename ' + mode['name'], mode['name'], lambda name: self.apply_setting(
            'bg_mode_rename', {'mode': mode_id, 'name': name}, ('bg', 'mode', mode_id)))
        delete = lambda: self.choice_sheet(
            ('Remove %s? Restore built-in modes brings it back.' if mode['builtin'] else
             'Delete %s and its pictures? This can\'t be undone.') % mode['name'], [False, True], False,
            lambda yes: self.delete_mode(mode_id) if yes else None, labels=['Cancel', 'Remove' if mode['builtin'] else 'Delete'])
        self.choice_sheet(mode['name'], actions, None, lambda a: rename() if a == 'rename' else delete(), labels=labels)

    def delete_mode(self, mode_id):
        self.memory['bg_view'] = None
        self.apply_setting('bg_mode_delete', {'mode': mode_id}, ('bg', wallpapers.FOCUS))

    def picture_options(self, mode_id, bid):
        mode = self.modes.get(mode_id)
        cfg = widgets.load_config(display.DATA)
        item = next((i for i in self.modes.pictures(mode_id, cfg['bg_off'].get(mode_id, ())) if i['id'] == bid), None)
        if not mode or not item:
            return
        feed = mode['kind'] == 'feed'
        targets = [m for m in self.modes.list() if m['kind'] == 'library' and m['id'] != mode_id]
        key = ('bg', 'pic', bid)
        actions = [('toggle', ('Hide this photo' if item['on'] else 'Show this photo') if feed else
                    ('Pause in rotation' if item['on'] else 'Include in rotation'))]
        if not feed:
            actions.append(('rename', 'Rename…'))
        if targets:
            actions.append(('copy', 'Save to a mode…' if feed else 'Copy to another mode…'))
        if not feed:
            actions.append(('remove', 'Remove picture…'))

        def act(a):
            if a == 'toggle':
                self.apply_setting('bg_toggle', {'mode': mode_id, 'id': bid, 'enabled': not item['on']}, key)
            elif a == 'rename':
                self.name_sheet('Rename picture', item['name'], lambda name: self.apply_setting(
                    'bg_rename', {'mode': mode_id, 'id': bid, 'name': name}, key))
            elif a == 'copy':
                self.choice_sheet('Save to which mode?', [m['id'] for m in targets], None,
                                  lambda to: self.apply_setting('bg_copy', {'mode': mode_id, 'id': bid, 'to': to}, key),
                                  labels=[m['name'] for m in targets])
            elif a == 'remove':
                self.choice_sheet('Remove this picture?', [False, True], False,
                                  lambda yes: self.apply_setting('bg_remove', {'mode': mode_id, 'id': bid}, key) if yes else None,
                                  labels=['Cancel', 'Remove'])
        self.choice_sheet(item['name'], [a for a, _ in actions], None, act, labels=[l for _, l in actions])

    def name_sheet(self, title, value, save):
        """A one-line name typed with the phone's keyboard (or a real one), saved with OK."""
        panel, inner = self.sheet_panel(title, 'Type with the phone keyboard, then Save')
        entry = Gtk.Entry()
        entry.get_style_context().add_class('set-entry')
        entry.set_max_length(backgrounds.NAME_MAX)
        entry.set_text(value)
        field = glass.GlassField(self.shell, self.backdrop, self.look, entry)
        px = self.shell.px
        field.set_margin_start(px(30))
        field.set_margin_end(px(30))
        field.set_margin_bottom(px(8))
        inner.pack_start(field, False, False, 0)

        def submit():
            try:
                name = backgrounds.display_name(entry.get_text())
            except backgrounds.BackgroundError as exc:
                self.shell.toast(str(exc), 4)
                return
            self.shell.close_sheet()
            save(name)
        b = self.button('Save', '', False, ('save',), submit)
        entry.connect('activate', lambda *_: submit())
        inner.pack_start(b, False, False, 0)
        self.shell.open_sheet('setting', panel, [[entry], [b]], default=entry)

    def rerender(self, key):
        self.render()
        self.content.show_all()
        self.last_focus = next((b for row in self.rows for b in row if b.sel_key == key), None)
        if self.last_focus:
            self.last_focus.grab_focus()

    def restore_scroll(self):
        if self.disposed:
            return False
        self.scroll.get_vadjustment().set_value(self.memory['scroll'].get(self.category, 0))
        return False

    # ---- sheets: a glass panel over the scrim, same rows as the screen
    def sheet_panel(self, title, note=None, width=760):
        px = self.shell.px
        panel = glass.GlassPanel(self.shell, self.backdrop, self.look)
        panel.set_size_request(px(width), -1)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=px(4))
        inner.set_margin_top(px(40))
        inner.set_margin_bottom(px(30))
        inner.set_margin_start(px(20))
        inner.set_margin_end(px(20))
        head = text_label(title, 'set-sheet-title', wrap=True)
        head.set_margin_start(px(46))
        head.set_margin_end(px(46))
        head.set_margin_bottom(px(4 if note else 14))
        inner.pack_start(head, False, False, 0)
        if note:
            self.note(note, into=inner, top=0)
        panel.pack_start(inner, True, True, 0)
        return panel, inner

    def choice_sheet(self, title, choices, current, save, labels=None):
        panel, inner = self.sheet_panel(title)
        buttons = []

        def choose(value):
            self.shell.close_sheet()
            save(value)
        for i, value in enumerate(choices):
            b = self.button(labels[i] if labels else settings_model.label(value), '', value == current,
                            ('choice', i), lambda v=value: choose(v))
            inner.pack_start(b, False, False, 0)
            buttons.append(b)
        self.shell.open_sheet('setting', panel, [[b] for b in buttons], default=buttons[choices.index(current)] if current in choices else buttons[0])

    def multi_sheet(self, key, value, title, options):
        """On/off per option with hex toggles; each press saves and the sheet stays open."""
        panel, inner = self.sheet_panel(title, 'Select an item to turn it on or off.')
        state = [x for x in value if x in options]
        buttons = []

        def flip(option, row):
            if option in state:
                state.remove(option)
            else:
                state.append(option)
            row.set_value(toggle=option in state)
            self.apply_setting('setting_set', {'key': key, 'value': list(state)}, ('setting', key), rebuild=False)
        for option in options:
            row = self.button(settings_model.label(option), '', False, ('multi', option), None, toggle=option in state)
            row.on_activate = lambda o=option, r=row: flip(o, r)
            inner.pack_start(row, False, False, 0)
            buttons.append(row)
        done = self.button('Done', '', False, ('save',), self.shell.close_sheet)
        inner.pack_start(done, False, False, 0)
        buttons.append(done)
        self.shell.open_sheet('setting', panel, [[b] for b in buttons], default=buttons[0])

    def render_fields(self):
        cfg = widgets.load_config(display.DATA)
        values = settings_model.values(cfg, media_config.load())
        for key, category, title, kind, options, network in settings_model.FIELDS:
            if category != self.category:
                continue
            if key in HEADINGS:
                self.section(HEADINGS[key])
            disabled = network and cfg['style'] == 'bubbles'
            value = values[key]
            action = lambda k=key, v=value, t=title, typ=kind, opts=options: self.edit_setting(k, v, t, typ, opts)
            if disabled:
                b = self.button(title, 'Available with the Network layout  ·  saved: ' + settings_model.label(value),
                                False, ('setting', key), action)
            elif kind == 'bool':
                b = self.button(title, '', False, ('setting', key), action, toggle=bool(value))
            else:
                sub = gpu.describe(cfg) if key == 'gpu_viz' else ''
                b = self.button(title, sub, False, ('setting', key), action, value=settings_model.label(value))
            b.set_sensitive(not disabled)
            self.grid([b])

    def edit_setting(self, key, value, title, kind, options, reorder=True):
        save = lambda v: self.apply_setting('setting_set', {'key': key, 'value': v}, ('setting', key))
        if kind in ('order', 'languages') and reorder:
            self.order_sheet(key, value, title, kind, options)
            return
        if kind == 'bool':                        # OK flips it right here, like a switch
            save(not value)
            return
        if kind == 'choice':
            self.choice_sheet(title, options, value, save)
            return
        if kind == 'multi':
            self.multi_sheet(key, value, title, options)
            return
        note = 'Comma separated, first preferred' if kind in ('languages', 'order') else ('Range: %s–%s' % tuple(options) if kind == 'number' else 'Use a two or three letter language code, e.g. eng')
        panel, inner = self.sheet_panel(title, note)
        entry = Gtk.Entry()
        entry.get_style_context().add_class('set-entry')
        entry.set_text(', '.join(value) if isinstance(value, list) else str(value))
        field = glass.GlassField(self.shell, self.backdrop, self.look, entry)
        px = self.shell.px
        field.set_margin_start(px(30))
        field.set_margin_end(px(30))
        field.set_margin_bottom(px(8))
        inner.pack_start(field, False, False, 0)

        def submit():
            try:
                raw = entry.get_text().strip()
                v = float(raw) if kind == 'number' else [v.strip() for v in raw.split(',')] if kind in ('languages', 'order') else raw
                settings_model.validate(key, v)
            except ValueError as exc:
                self.shell.toast(str(exc), 4)
                return
            self.shell.close_sheet()
            save(v)
        b = self.button('Save', '', False, ('save',), submit)
        entry.connect('activate', lambda *_: submit())
        inner.pack_start(b, False, False, 0)
        self.shell.open_sheet('setting', panel, [[entry], [b]], default=entry)

    def order_sheet(self, key, value, title, kind, options):
        px = self.shell.px
        panel, inner = self.sheet_panel(title, 'First is preferred. Select an item to move it to first.')
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_max_content_height(px(430))
        scroll.set_propagate_natural_height(True)
        items = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        scroll.add(items)
        inner.pack_start(scroll, True, True, 0)
        buttons = []
        for index, item in enumerate(value):
            b = self.button('%d   %s' % (index + 1, settings_model.label(item)), '', False, ('order', item),
                            lambda v=item: self.order_sheet(key, [v] + [x for x in value if x != v], title, kind, options),
                            value='First' if index == 0 else 'Move to first')
            items.pack_start(b, False, False, 0)
            buttons.append(b)
        if kind == 'languages':
            edit = self.button('Edit language codes', 'Add or remove languages', False, ('edit',),
                               lambda: self.edit_setting(key, value, title, kind, options, reorder=False))
            inner.pack_start(edit, False, False, 0)
            buttons.append(edit)

        def save():
            self.shell.close_sheet()
            self.apply_setting('setting_set', {'key': key, 'value': value}, ('setting', key))
        done = self.button('Save order', '', False, ('save',), save)
        inner.pack_start(done, False, False, 0)
        buttons.append(done)
        self.shell.open_sheet('setting', panel, [[b] for b in buttons], default=buttons[0])

    def apply_setting(self, action, params, key=None, rebuild=True):
        self.remember()

        def work():
            result = cmd(action, params, timeout=15)
            GLib.idle_add(done, result)

        def done(result):
            if self.disposed:
                return False
            if not result or not result.get('ok'):
                self.shell.toast((result or {}).get('error', 'Could not reach the controller'), 5)
            if rebuild or not self.shell.sheet:
                self.rerender(key)
            return False
        threading.Thread(target=work, daemon=True).start()

    def confirm_access(self, mode):
        self.choice_sheet('Disconnect other phones?' if mode == 'other_phones' else 'Disable legacy link?', [False, True], False,
                          lambda yes: self.revoke_access(mode) if yes else None, labels=['Cancel', 'Confirm'])

    def revoke_access(self, mode):
        def work():
            from screens import post_local
            result = post_local('/api/revoke', {'mode': mode})
            GLib.idle_add(self.shell.toast, 'Phone access updated' if result and result.get('ok') else 'Could not update phone access', 4)
        threading.Thread(target=work, daemon=True).start()

    def render_system(self):
        self.section('Vitals')
        card = vitals.VitalsCard(self.shell, self.backdrop, self.look)    # samples only while it is on screen
        self.content.pack_start(card, False, False, 0)
        self.section('Apps')
        for box, row in card.app_rows():
            self.content.pack_start(box, False, False, 0)
            self.rows.append(row)
        self.section('Software updates')
        self.update_status = self.note('', top=0)
        self.update_check = self.button('Check for updates', 'Checks GitHub for a new TV version', False,
                                        ('update_check',), lambda: self.apply_setting('update_check', {}))
        self.update_install = self.button('Update now', 'Installs the update and restarts the TV app; playback stops', False,
                                          ('update_install',), lambda: self.apply_setting('update_install', {}))
        self.grid([self.update_check, self.update_install])
        self.section('Programs the TV needs')
        self.deps_status = self.note('', top=0)
        self.section('Maintenance')
        for title, sub, action in [('Restart current app', 'Close and reopen what is playing', 'restart_app'),
                                   ('Recover TV Home', 'Bring the TV back to this screen', 'recover'),
                                   ('Restart desktop session', 'Stops playback', 'restart_session')]:
            def invoke(a=action):
                if a == 'restart_session':
                    self.choice_sheet('Restart desktop and stop playback?', [False, True], False,
                                      lambda yes: self.apply_setting(a, {'confirm': True}) if yes else None, labels=['Cancel', 'Restart'])
                else:
                    self.apply_setting(a, {})
            self.grid([self.button(title, sub, False, (action,), invoke)])
        self.section('Status')
        state = getattr(self.shell, 'settings_status', {}) or {}
        self.system_status = self.note("", top=0)
        self.update_system_status(state)

    def update_system_status(self, state):
        updates = state.get('updates') or {}
        self.update_status.set_text(updates.get('message', 'Waiting for the controller…'))
        self.update_check.set_sensitive(bool(updates) and not updates.get('busy'))
        self.update_install.set_sensitive(bool(updates.get('can_update')) and not updates.get('busy'))
        self.deps_status.set_text((state.get('deps') or {}).get('text', 'Waiting for the controller…'))
        self.system_status.set_text('Controller %s  ·  CPU %s  ·  GPU %s' % (
            'connected' if state else 'unavailable',
            str(state.get('temperature') or '–') + '°C', str(state.get('gpu_temperature') or '–') + '°C'))

    # ---- actions
    def pick(self, output, mode, rate):
        out = display.find_output(self.outputs or [], output)
        cur = out and out.get("current")
        if cur and cur["mode"] == mode and abs(cur["rate"] - (rate or 0)) < 0.02 and not display.trial_state()["active"]:
            self.shell.toast("Already using %s at %s" % (fmt_mode(mode), fmt_rate(rate)), 3)
            return
        if self.busy:
            return
        self.busy = True
        shell = self.shell

        def work():
            err = None
            try:
                display.start_trial(output, mode, rate)
            except display.DisplayError as exc:
                err = str(exc)
            GLib.idle_add(self.picked, err)
        threading.Thread(target=work, daemon=True).start()
        shell.toast("Switching to %s…" % fmt_mode(mode), 2)

    def pick_sound(self, output_id):
        def work():
            err = None
            try:
                audio_output.select(output_id)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                err = str(exc)
            GLib.idle_add(self.sound_picked, err)
        threading.Thread(target=work, daemon=True).start()

    def sound_picked(self, err):
        if err:
            self.shell.toast("Couldn't change the sound output: " + err[:80], 6)
        self.load()
        return False

    def picked(self, err):
        self.busy = False
        if err:
            self.shell.toast("Couldn't change the resolution: " + err[:80], 6)
        self.shell.display_changed()
        return False

def show_trial_sheet(shell, state):
    """'Keep this resolution?' with Keep (focused) / Revert. Returns the countdown updater."""
    from widgets.pairing import _glass_button
    p = shell.px
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=p(16))
    box.get_style_context().add_class("ah-sheet")
    title = text_label("Keep this resolution?", "ah-dtitle")
    sub = text_label("%s at %s" % (fmt_mode(state["mode"]), fmt_rate(state["rate"])), "ah-dsub")
    count = text_label("", "set-count")
    keep, revert = _glass_button("Keep", True), _glass_button("Revert")

    def finish(fn):
        shell.close_sheet("trial")

        def work():
            fn()
            GLib.idle_add(shell.display_changed)
        threading.Thread(target=work, daemon=True).start()
    keep.connect("clicked", lambda *_: finish(display.confirm_trial))
    revert.connect("clicked", lambda *_: finish(display.revert_trial))
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=p(20))
    row.set_halign(Gtk.Align.CENTER)
    row.pack_start(keep, False, False, 0)
    row.pack_start(revert, False, False, 0)
    for w in (title, sub, count):
        w.set_halign(Gtk.Align.CENTER)
        box.pack_start(w, False, False, 0)
    box.pack_start(row, False, False, p(8))

    def update(st):
        count.set_text("Reverting in %d s" % max(0, round(st.get("remaining", 0))))
    update(state)
    shell.open_sheet("trial", box, [[keep, revert]], default=keep)
    shell.sheet["countdown"] = update
    shell.sheet["revert"] = lambda: finish(display.revert_trial)
    return update
