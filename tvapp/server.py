#!/usr/bin/env python3
"""Nexus TV controller. The HTTP process deliberately never opens X11."""
import atexit
import hashlib
import hmac
import concurrent.futures
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import contextlib
import struct
import re
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit
import html
import urllib.error
import urllib.request

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
import settings_model
import updater
import apps
import deps
import backgrounds
import wallpapers
import browser
import nowplaying
import game_kits
import music_cast
import phone_sharing
import wifi
import bluetooth
import phonemic
import audio_output
import phonespeaker
import sysinfo
import twitch
import youtube_volume
import widgets
try:
    import display
except Exception:  # pragma: no cover
    display = None
from media import segments as media_segments, upnext, health as media_health
from media import arabic as media_arabic, torbox as media_torbox, arabsubs as media_arabsubs
from media import addons, config as media_config, engine as media_engine, history, player, streams as media_streams, subs as media_subs
DATA = Path(os.environ.get("IMACTV_DATA_DIR", str(Path.home() / ".local/share/imactv")))
DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
WEB = BASE / "web"
PORT = int(os.environ.get("IMACTV_PORT", "8765"))
BOOT_ID = Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _display_env():
    """The TV's X display. IMACTV_DISPLAY (+ IMACTV_XAUTHORITY, else the inherited XAUTHORITY) points smoke runs at a private Xvfb."""
    override = os.environ.get("IMACTV_DISPLAY")
    default_auth = os.environ.get("XAUTHORITY", "") if override else ""
    auth = os.environ.get("IMACTV_XAUTHORITY") or default_auth or str(Path.home() / ".Xauthority")
    return dict(os.environ, DISPLAY=override or ":0", XAUTHORITY=auth,
                DBUS_SESSION_BUS_ADDRESS=f"unix:path=/run/user/{os.getuid()}/bus")


DISPLAY_ENV = _display_env()

def resolve_app_command(app):
    if app == "youtube":
        bin_path = shutil.which("vacuumtube") or shutil.which("VacuumTube")
        if bin_path:
            return [bin_path, *youtube_volume.FLAGS]
        opt_bin = Path("/opt/VacuumTube/vacuumtube")
        if opt_bin.is_file() and os.access(opt_bin, os.X_OK):
            return [str(opt_bin), *youtube_volume.FLAGS]
        return ["flatpak", "run", "rocks.shy.VacuumTube", *youtube_volume.FLAGS]
    if app.startswith("desktop:"):
        argv = apps.launch_argv(app)
        if not argv:
            raise ValueError("Unknown app")
        return argv
    return APPS.get(app, (app, [app]))[1]


APPS = {
    "youtube": ("VacuumTube", resolve_app_command("youtube")),
    "discord": ("Discord", ["flatpak", "run", "com.discordapp.Discord"]),
}
# The backlight node is root-only, so writes go through a fixed root helper that
# setup-privileges.sh installs alongside the sudo rule.
SKIP_OVERLAY_ID = 1
BRIGHTNESS_HELPER = "/usr/local/sbin/imactv-brightness"
LOG = logging.getLogger("imactv")
TRACE = os.environ.get("IMACTV_TRACE")    # test hook: append timed events here (times the YouTube -> Home path)


def trace(event):
    if TRACE:
        try:
            with open(TRACE, "a") as fh:
                fh.write(f"{time.time():.4f} server {event}\n")
        except OSError:
            pass


def command(argv, *, timeout=3, env=None, check=True):
    started = time.monotonic()
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                            env=env or DISPLAY_ENV)
    if TRACE:
        trace(f"cmd {' '.join(argv[:3])} {1000 * (time.monotonic() - started):.0f}ms")
    if check and result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "command failed").strip()[:300])
    return result.stdout.strip()


_SNAPSHOT = threading.local()       # status() lists the windows once and every lookup in it reuses that list


class window_snapshot:
    """Within this block, windows() on this thread runs wmctrl at most once."""
    def __enter__(self):
        self.outer = getattr(_SNAPSHOT, "wins", False)
        if self.outer is False:
            _SNAPSHOT.wins = None
        return self

    def __exit__(self, *_):
        if self.outer is False:
            _SNAPSHOT.wins = False


def windows():
    snap = getattr(_SNAPSHOT, "wins", False)
    if snap is False:
        return _list_windows()
    if snap is None:
        _SNAPSHOT.wins = snap = _list_windows()
    return snap


def _list_windows():
    try:
        lines = command(["wmctrl", "-lpGx"], timeout=2).splitlines()
    except Exception:
        return []
    found = []
    for line in lines:
        part = line.split(None, 7)
        # Chromium on its own profile has spaces in the class: "brave-browser (/path).Class"
        rest = re.match(r"(\S+(?: \([^)]*\)\S*)?)\s+\S+\s+(.+)$", part[7]) if len(part) == 8 else None
        if rest:
            found.append({"id": part[0], "pid": part[2], "class": rest.group(1).lower(), "title": rest.group(2)})
    return found


def window_for(app):
    if app == "home":
        return next((w for w in windows() if w["title"] == "Nexus TV"), None)
    if app == "youtube":
        return next((w for w in windows() if any(k in w["class"] or k in w["title"].lower() for k in ("vacuumtube", "rocks.shy.vacuumtube", "youtube"))), None)
    if app == "discord":
        return next((w for w in windows() if "discord" in w["class"].lower() or "discord" in w["title"].lower()), None)
    if app.startswith("desktop:"):
        return next((w for w in windows() if apps.matches_window(app, w["class"]) and w["title"] != "Nexus TV"), None)
    if app == "player":
        return next((w for w in windows() if w["class"].startswith("mpv") or "mpv" in w["class"].split(".")), None)
    if app in game_kits.KITS:
        return next((w for w in windows() if game_kits.KITS[app].wm_class.lower() in w["class"]), None)
    return None


def browser_menu_window():
    """The TV browser's menu, while it is open."""
    return next((w for w in windows() if w["title"] == browser.MENU_TITLE), None)


def active_window_id():
    out = command(["xprop", "-root", "_NET_ACTIVE_WINDOW"], timeout=1, check=False)
    m = re.search(r"0x[0-9a-fA-F]+", out or "")
    return int(m.group(0), 16) if m else None


def discord_in_front():
    """Discord counts as open on the TV when its window has focus, however it was started."""
    win = window_for("discord")
    if not win:
        return False
    try:
        return int(win["id"], 16) == active_window_id()
    except (TypeError, ValueError):
        return False


def activate(win):
    command(["xdotool", "windowmap", win["id"]], check=False)
    command(["wmctrl", "-i", "-R", win["id"]])
    command(["wmctrl", "-i", "-r", win["id"], "-b", "add,fullscreen"], check=False)


def minimize(win):
    """Iconify a window. Chromium/Electron then treats the page as hidden and stops painting and decoding
    its video while audio keeps playing."""
    command(["xdotool", "windowminimize", win["id"]], check=False)


def fullscreen_state(window_id):
    state = command(["xprop", "-id", window_id, "_NET_WM_STATE"], timeout=1, check=False)
    return "_NET_WM_STATE_FULLSCREEN" in state


def backlight_device():
    """The panel backlight node, preferring the built-in eDP display."""
    try:
        found = sorted(d for d in Path("/sys/class/backlight").iterdir()
                       if (d / "max_brightness").exists())
    except OSError:
        return None
    for device in found:
        try:
            if "edp" in str((device / "device").resolve()).lower():
                return device
        except OSError:
            continue
    return found[0] if found else None


def brightness():
    # An HDMI or DisplayPort screen sets its own brightness; the laptop backlight would only dim the lid panel.
    if display and display.external_connected():
        return {"level": None, "available": False, "external": True}
    device = backlight_device()
    if device:
        try:
            level = int((device / "brightness").read_text())
            highest = int((device / "max_brightness").read_text())
            return {"level": round(level * 100 / highest) if highest else None,
                    "available": Path(BRIGHTNESS_HELPER).exists()}
        except (OSError, ValueError):
            pass
    return {"level": None, "available": False}


def screen_blanked():
    """True when the X server has the output blanked, by the remote or its own timer."""
    return "Monitor is Off" in command(["xset", "q"], timeout=2, check=False)


MPV_SOCK = os.environ.get("IMACTV_MPV_SOCK", "/tmp/mpv.sock")


def mpv(*args):
    path = MPV_SOCK
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(0.8)
        sock.connect(path)
        request_id = secrets.randbelow(2**31)
        sock.sendall((json.dumps({"command": list(args), "request_id": request_id}) + "\n").encode())
        data = b""
        while len(data) < 262144:
            chunk = sock.recv(8192)
            if not chunk:
                break
            data += chunk
            while b"\n" in data:
                line, data = data.split(b"\n", 1)
                response = json.loads(line)
                if response.get("request_id") == request_id:
                    if response.get("error") != "success":
                        raise RuntimeError("Player: " + str(response.get("error")))
                    return response.get("data")
    raise RuntimeError("Player did not acknowledge the command")


def playback():
    try:
        pos = mpv("get_property", "time-pos") or 0
        duration = mpv("get_property", "duration") or 0
        paused = bool(mpv("get_property", "pause"))
        title = mpv("get_property", "media-title") or "Video"
        tracks = mpv("get_property", "track-list") or []
        def listing(kind):
            return [{"id": t.get("id"), "title": t.get("title") or t.get("lang") or f"Track {t.get('id')}",
                     "lang": t.get("lang"), "selected": bool(t.get("selected"))}
                    for t in tracks if t.get("type") == kind]
        return {"active": True, "title": title, "position": pos, "duration": duration,
                "paused": paused, "subtitles": listing("sub"), "audio": listing("audio"),
                "sub_delay": mpv("get_property", "sub-delay") or 0}
    except (OSError, RuntimeError, ValueError, TimeoutError):
        return {"active": False}


MEDIA_ID = re.compile(r"^tt\d+$")
QUALITIES = ("2160p", "1080p", "720p")   # the phone's quality pick; None/"" = best
HASH = re.compile(r"^[0-9a-fA-F]{40}$")


def _count(value, name, minimum):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= 100000:
        raise ValueError(f"Invalid {name}")
    return value


def media_target(params):
    kind, item = params.get("type"), params.get("id")
    if kind not in ("movie", "series"):
        raise ValueError("Type must be movie or series")
    if not isinstance(item, str) or not MEDIA_ID.match(item):
        raise ValueError("Invalid title id")
    season, episode = params.get("season"), params.get("episode")
    if kind == "movie":
        if season is not None or episode is not None:
            raise ValueError("Movies have no season or episode")
        return kind, item, None, None, item
    season, episode = _count(season, "season", 1), _count(episode, "episode", 1)
    return kind, item, season, episode, f"{item}:{season}:{episode}"


def media_stream(value):
    if value is None:
        return None
    if isinstance(value, dict) and value.get("url") is not None:
        url = value["url"]
        if not isinstance(url, str) or len(url) > 2048 or not re.match(r"^https?://[^\s]+$", url, re.I):
            raise ValueError("Invalid stream")
        return {"url": url, "info_hash": None, "file_idx": None}
    if not isinstance(value, dict) or not isinstance(value.get("info_hash"), str) or not HASH.match(value["info_hash"]):
        raise ValueError("Invalid stream")
    idx = value.get("file_idx")
    return {"url": None, "info_hash": value["info_hash"].lower(),
            "file_idx": None if idx is None else _count(idx, "file index", 0)}


UNICODE_TYPE_DELAY_MS = 40
TORBOX_ME = "https://api.torbox.app/v1/api/user/me"
TORBOX_TRIES, TORBOX_WINDOW = 5, 600
SOURCE_REF_TTL = 1800


class _RedactFilter(logging.Filter):
    """Last line of defence: no log record may carry a TorBox key, whatever formatted it."""

    def filter(self, record):
        record.msg = media_config.redact(record.getMessage())
        record.args = None
        if record.exc_info:
            record.exc_text = media_config.redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def check_torbox_key(key):
    """Verify a key against TorBox. ValueError: rejected; RuntimeError: TorBox unreachable."""
    request = urllib.request.Request(TORBOX_ME, headers={"Authorization": "Bearer " + key, "Accept": "application/json",
                                                         "User-Agent": "imactv/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            body = json.loads(response.read(200_000))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError("TorBox rejected this key") from None
        raise RuntimeError("Couldn't reach TorBox to check the key") from None
    except (urllib.error.URLError, OSError, ValueError):
        raise RuntimeError("Couldn't reach TorBox to check the key") from None
    if not isinstance(body, dict) or body.get("success") is False:
        raise ValueError("TorBox rejected this key")


def _card(meta):
    year = str(meta.get("releaseInfo") or meta.get("year") or "")[:4]
    return {"id": meta.get("id"), "type": meta.get("type"), "name": meta.get("name"),
            "year": year, "poster": meta.get("poster")}


def _addon(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except addons.AddonError as exc:
        raise RuntimeError(media_config.redact(exc)) from None


def _season_list(videos):
    seasons = {}
    for v in videos or []:
        if isinstance(v.get("season"), int) and isinstance(v.get("episode"), int):
            seasons.setdefault(v["season"], []).append(
                {"episode": v["episode"], "name": v.get("name") or v.get("title") or "", "released": v.get("released")})
    return [{"season": n, "episodes": sorted(seasons[n], key=lambda e: e["episode"])}
            for n in sorted(seasons, key=lambda n: (n == 0, n))]


AIR_RECORD = struct.Struct("<Bhh")    # the phone app's air pointer: type, dx, dy


class XPointer:
    """Pointer and button events through XTest on one lazily opened display connection.
    Every method returns False when XTest is unavailable so callers can fall back to xdotool."""

    def __init__(self, display=":0", xauthority=None):
        self.display, self.xauthority = display, xauthority
        self.lock = threading.Lock()
        self.x11 = self.xtst = self.dpy = None
        self.broken = False

    def _libs(self):
        if self.x11 is None:
            import ctypes
            x11, xtst = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXtst.so.6")
            x11.XInitThreads()
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XFlush.argtypes = [ctypes.c_void_p]
            x11.XStringToKeysym.restype = ctypes.c_ulong
            x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
            x11.XKeysymToKeycode.restype = ctypes.c_ubyte
            x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            xtst.XTestFakeRelativeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
            xtst.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
            xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
            self.x11, self.xtst = x11, xtst
        return self.x11, self.xtst

    def _display(self):
        x11, _ = self._libs()
        if not self.dpy:
            if self.xauthority:
                os.environ.setdefault("XAUTHORITY", self.xauthority)
            self.dpy = x11.XOpenDisplay(self.display.encode())
            if not self.dpy:
                raise OSError("cannot open X display " + self.display)
        return self.dpy

    def _run(self, work):
        if self.broken:
            return False
        with self.lock:
            for attempt in (0, 1):
                try:
                    dpy = self._display()
                    work(self.xtst, dpy)
                    self.x11.XFlush(dpy)
                    return True
                except OSError as exc:
                    if self.x11 is None or self.xtst is None:
                        self.broken = True  # libXtst missing: stop retrying
                        return False
                    LOG.warning("XTest failed (%s); reconnecting", exc)
                    self._close()
                    if attempt:
                        return False
        return False

    def _close(self):
        if self.dpy and self.x11:
            try:
                self.x11.XCloseDisplay(self.dpy)
            except Exception:
                pass
        self.dpy = None

    def move(self, steps):
        def work(xtst, dpy):
            for dx, dy in steps:
                xtst.XTestFakeRelativeMotionEvent(dpy, dx, dy, 0)
        return self._run(work)

    def click(self, button):
        def work(xtst, dpy):
            xtst.XTestFakeButtonEvent(dpy, button, 1, 0)
            xtst.XTestFakeButtonEvent(dpy, button, 0, 0)
        return self._run(work)

    def key(self, name):
        """Inject a key press + release via XTest (zero subprocess forks)."""
        def work(xtst, dpy):
            ks = self.x11.XStringToKeysym(name.encode())
            if not ks:
                raise OSError("unknown keysym " + name)
            kc = self.x11.XKeysymToKeycode(dpy, ks)
            if not kc:
                raise OSError("no keycode for " + name)
            xtst.XTestFakeKeyEvent(dpy, kc, 1, 0)
            xtst.XTestFakeKeyEvent(dpy, kc, 0, 0)
        return self._run(work)


class Controller:
    def __init__(self):
        self.lock = threading.RLock()
        self.action_lock = threading.RLock()
        self.settings_lock = threading.Lock()
        self.updater = updater.Updater(BASE.parent, DATA, running="")   # Home shows an available update on its island
        self.deps = deps.Keeper(DATA, lambda text: self._ui_request("notice", text=text, secs=12), self._deps_installed,
                                enabled=not os.environ.get("IMACTV_DATA_DIR") and os.environ.get("IMACTV_DEPS") != "0")
        self.modes = wallpapers.Modes(DATA)
        self.retro = self.modes.library("retro")
        threading.Thread(target=self.modes.seed, daemon=True).start()
        self.home_lock = threading.Lock()
        self.selection_path = DATA / "selection.json"
        selection = self._read_json(self.selection_path, {})
        self.app = selection.get("app", "home") if selection.get("boot_id") == BOOT_ID else "home"
        if self.app not in (*APPS, "home") and not apps.lookup(self.app):  # also maps retired "stremio"/"vlc" selections
            self.app = "home"
        self.phase = "ready"
        self.error = ""
        self.generation = 0
        self.buffering = None
        self.proc = None
        self.session = None
        self.games = game_kits.GameRunner()
        self.games_lock = threading.Lock()      # one game closes before the next one starts
        self.health_monitor = media_health.Monitor()
        self.health_suggestion = None
        self.health_requests = set()
        self.health_tried = set()
        self.current_source = None
        self.recovery_position = 0.0
        self.recovery_paused = False
        self.flow = upnext.Flow()
        self.prefetch = None
        self.cache_ready = False
        self.ui_path = DATA / "ui_request.json"
        self.volume_path = DATA / "volume_event.json"
        self.youtube_link = youtube_volume.Link(self._youtube_volume_asked, self._system_volume)
        self._browser_cache = (0.0, None)
        self.media_path = DATA / "last_media.json"
        self.media = self._read_json(self.media_path, None)
        self.pointer = XPointer(DISPLAY_ENV["DISPLAY"], DISPLAY_ENV["XAUTHORITY"])
        self.last_focus = 0.0
        self.pair_code = ""
        self.pair_expiry = 0
        self.pair_attempts = {}
        self.pair_popups = {}           # address -> when it last asked the TV to show the code
        self.torbox_tries = []
        self.arabic_tries = []
        self.prefer_arabic_next = False
        self.source_refs = {"time": 0.0, "urls": []}
        self.source_metadata = {}
        self.sessions_path = DATA / "devices.json"
        self.sessions = self._read_json(self.sessions_path, {})
        previous_home_token = DATA / "home_token"
        try:
            self.sessions.pop(hashlib.sha256(previous_home_token.read_text().strip().encode()).hexdigest(), None)
        except OSError:
            pass
        home_token = self.new_device()
        previous_home_token.write_text(home_token)
        previous_home_token.chmod(0o600)
        self.home_digest = hashlib.sha256(home_token.encode()).hexdigest()
        self.presence = {}      # session digest -> epoch of its last authenticated request (memory only)
        self._own_ips = (0.0, set())
        self.timer_path = DATA / "timer.json"
        saved = self._read_json(self.timer_path, {})
        self.timer = saved if saved.get("boot_id") == BOOT_ID else {"boot_id": BOOT_ID, "deadline": None}
        self._save_json(self.timer_path, self.timer)
        self.legacy_secret = self._legacy_secret()
        self.renew_pairing()
        self.started = time.monotonic()
        self.audio_warning = None
        self._yt_paused_since = None
        self._yt_check_at = 0.0
        self.yt = nowplaying.Classifier()
        self._yt_modes = (None, {})     # (home.json mtime, youtube_modes)
        self._yt_key = None             # track the decision below belongs to
        self._yt_decided = (None, None, False)
        self._yt_popped = None          # track VacuumTube was brought up for
        self._music_arbiter = music_cast.Arbiter()
        self._yt_dismissed = None       # track the user sent back to Home
        self._yt_home_until = 0.0       # absorb a metadata gap when Home was pressed
        self._yt_viz_until = 0.0        # the visualizer showed recently: don't bring YouTube over it
        self._yt_pending_mode = None    # (deadline, mode) while MPRIS changes tracks
        self._yt_busy = False
        self._yt_tick_at = 0.0
        self.sharing = phone_sharing.Sharing(DATA, DISPLAY_ENV, self._sharing_takeover,
                                                 lambda: self._return_home("home"), self.status_changed)
        threading.Thread(target=self._watch, daemon=True).start()

    @staticmethod
    def _read_json(path, default):
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return default

    @staticmethod
    def _save_json(path, obj):
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(obj))
        temp.chmod(0o600)
        os.replace(temp, path)

    @staticmethod
    def _legacy_secret():
        if (DATA / "legacy_retired").exists():
            return ""
        try:
            return (BASE.parent / "secret.txt").read_text().strip()
        except OSError:
            return ""

    def revoke(self, token, mode):
        digest = hashlib.sha256(token.encode()).hexdigest() if token else ""
        with self.lock:
            if digest not in self.sessions:
                raise ValueError("This phone must be paired before changing access")
            if mode == "old_link":
                (DATA / "legacy_retired").touch(mode=0o600)
                self.legacy_secret = ""
            elif mode == "other_phones":
                home_token = (DATA / "home_token").read_text().strip()
                keep = {digest, hashlib.sha256(home_token.encode()).hexdigest()}
                self.sessions = {key: value for key, value in self.sessions.items() if key in keep}
                self._save_json(self.sessions_path, self.sessions)
            else:
                raise ValueError("Unknown access setting")
            return {"ok": True}

    def renew_pairing(self):
        with self.lock:
            if time.time() < self.pair_expiry:
                return self.pair_code
            self.pair_code = f"{secrets.randbelow(1000000):06d}"
            self.pair_expiry = time.time() + 300
            self._save_json(DATA / "pairing.json", {"code": self.pair_code, "expires": self.pair_expiry})
            return self.pair_code

    def pair(self, code, address):
        with self.lock:
            now = time.time()
            attempts = [t for t in self.pair_attempts.get(address, []) if now - t < 300]
            if len(attempts) >= 5:
                raise ValueError("Too many attempts; wait five minutes")
            attempts.append(now)
            self.pair_attempts[address] = attempts
            if now >= self.pair_expiry or not hmac.compare_digest(str(code), self.pair_code):
                raise ValueError("The pairing code is incorrect or expired")
            token = self.new_device()
            self.pair_expiry = 0
            self.renew_pairing()
            return token

    PAIR_POPUP_GAP = 20     # one phone may bring the code up on the TV this often (s)
    PAIR_POPUP_ANY = 3      # and all phones together this often

    def show_pair_code(self, address):
        """An unpaired phone is on the pairing page: put the code on the TV (Home's Pair phone sheet, or a notice
        over the app in front). Rate-limited, since anyone on the network may ask. -> True when shown."""
        with self.lock:
            now = time.time()
            last = max(self.pair_popups.values(), default=0)
            if now - self.pair_popups.get(address, 0) < self.PAIR_POPUP_GAP or now - last < self.PAIR_POPUP_ANY:
                return False
            self.pair_popups = {a: t for a, t in self.pair_popups.items() if now - t < self.PAIR_POPUP_GAP}
            self.pair_popups[address] = now
        self._ui_request("pair", code=self.renew_pairing())
        return True

    def new_device(self):
        with self.lock:
            now = time.time()
            token = secrets.token_urlsafe(32)
            self.sessions[hashlib.sha256(token.encode()).hexdigest()] = {"created": now, "last": now}
            self._save_json(self.sessions_path, self.sessions)
            return token

    PRESENCE_TTL = 45

    def _is_local(self, address):
        if address in ("127.0.0.1", "::1", "localhost") or str(address).startswith("127."):
            return True
        now = time.monotonic()
        if now - self._own_ips[0] > 60:
            try:
                found = set(command(["hostname", "-I"], timeout=1, check=False).split())
            except Exception:
                found = set()
            self._own_ips = (now, found)
        return address in self._own_ips[1]

    def seen(self, cookie, address):
        """Note a request from a paired phone. The TV's own session and local callers don't count."""
        try:
            token = cookie.get("imactv")
            if not token:
                return
            digest = hashlib.sha256(token.value.encode()).hexdigest()
            if digest == self.home_digest or digest not in self.sessions or self._is_local(address):
                return
            self.presence[digest] = time.time()
        except Exception:
            pass

    def remote_state(self):
        now = time.time()
        with self.lock:
            live = [t for d, t in self.presence.items() if d in self.sessions and d != self.home_digest]
            phones = [v for d, v in self.sessions.items() if d != self.home_digest]
            devices = len(phones)
            paired_at = max((v.get("created", 0) for v in phones), default=0)
        last = max(live) if live else None
        return {"connected": last is not None and now - last <= self.PRESENCE_TTL, "last_seen": last, "devices": devices, "paired_at": paired_at}

    def authenticated(self, cookie, query):
        if cookie:
            token = cookie.get("imactv")
            if token and hashlib.sha256(token.value.encode()).hexdigest() in self.sessions:
                return True
            old = cookie.get("tvremote")
            if old and self.legacy_secret and hmac.compare_digest(old.value, self.legacy_secret):
                return True
        old_url = parse_qs(query).get("k", [""])[0]
        return bool(self.legacy_secret and old_url and hmac.compare_digest(old_url, self.legacy_secret))

    def _check_audio(self):
        try:
            sinks = command(["pactl", "list", "short", "sinks"], timeout=2)
            default = command(["pactl", "get-default-sink"], timeout=2)
        except Exception:
            return
        self.audio_warning = player.audio_warning(sinks, default)
        if self.audio_warning:
            LOG.warning("Audio: %s", self.audio_warning)

    def _close_youtube_if_long_paused(self):
        """Free RAM: close VacuumTube once it has been Paused for youtube_close_after_paused_min minutes."""
        try:
            minutes = media_config.load().get("youtube_close_after_paused_min") or 0
            now_playing = nowplaying.current() if minutes else None
            status = (now_playing or {}).get("status")
            self._yt_paused_since, due = nowplaying.paused_close_step(
                self._yt_paused_since, status, time.monotonic(), minutes)
            if not due:
                return
            self._yt_paused_since = None
            win = window_for("youtube")
            pid = int(win["pid"]) if win and str(win.get("pid", "0")).isdigit() and int(win["pid"]) > 1 else None
            if pid is None:
                found = command(["pgrep", "-xo", "vacuumtube"], timeout=2, check=False).split()
                pid = int(found[0]) if found else None
            if pid:
                LOG.info("YouTube paused for %s min; closing VacuumTube (pid %s)", minutes, pid)
                os.kill(pid, signal.SIGTERM)
        except Exception:
            LOG.exception("Could not close paused YouTube")

    def _sharing_takeover(self):
        if self._mpv_active():
            try:
                mpv("set_property", "pause", True)
                win = window_for("player")
                if win:
                    minimize(win)
            except (OSError, RuntimeError):
                pass
        with self.lock:
            self.generation += 1
            self.buffering = None
            self.health_suggestion = None
            self.phase = "ready"
        self._yield_audio()

    def _yield_audio(self):
        """A movie is starting: pause whatever else is playing and hide VacuumTube. Never resumed afterwards."""
        try:
            for name in nowplaying.pause_all_playing():
                LOG.info("Paused %s for the movie", name)
        except Exception:
            LOG.exception("Could not pause other players")
        if music_cast.pause(DATA):
            LOG.info("Paused cast music for the movie")
        try:
            win = window_for("youtube")
            if win:
                minimize(win)
        except Exception:
            LOG.exception("Could not minimize YouTube for the movie")

    def _system_volume(self):
        """(percent, muted) of the default sink, or (None, None)."""
        try:
            percent = player.sink_volume(command(["pactl", "get-sink-volume", "@DEFAULT_SINK@"], timeout=1))
            muted = command(["pactl", "get-sink-mute", "@DEFAULT_SINK@"], timeout=1).endswith("yes")
            return percent, muted
        except Exception:
            return None, None

    def _volume_osd(self, percent, muted=False):
        """Have Home show the level on the TV, above whatever app is in front."""
        try:
            self._save_json(self.volume_path, {"percent": percent, "muted": bool(muted), "ts": time.time(),
                                               "over": self.app != "home"})
        except OSError:
            pass

    def _youtube_volume_asked(self, change):
        """The phone's YouTube app changed the volume: change the system volume instead and show it on the TV."""
        if "level" in change:
            command(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{change['level']}%"])
        if "muted" in change:
            command(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1" if change["muted"] else "0"])
        percent, muted = self._system_volume()
        self._volume_osd(percent, bool(muted))

    def _watch(self):
        self.updater.capture_running()
        youtube_volume.ensure_flag()
        threading.Thread(target=self._check_audio, daemon=True).start()
        threading.Thread(target=self._watch_music_handoff, daemon=True).start()
        while True:
            time.sleep(2)
            self.updater.tick(self._in_use)
            self._deps_tick()
            self.sharing.ensure_airplay()
            if time.monotonic() - self._yt_check_at >= 60:
                self._yt_check_at = time.monotonic()
                threading.Thread(target=self._close_youtube_if_long_paused, daemon=True).start()
            if time.monotonic() - self._yt_tick_at >= self.YT_TICK and not self._yt_busy:
                self._yt_tick_at, self._yt_busy = time.monotonic(), True
                threading.Thread(target=self._youtube_tick, daemon=True).start()
            self.renew_pairing()
            with self.lock:
                deadline = self.timer.get("deadline")
                if deadline and time.time() >= deadline:
                    self.timer["deadline"] = None
                    self._save_json(self.timer_path, self.timer)
                    threading.Thread(target=self._power_off, daemon=True).start()
                if self.app != "home" and self.phase == "ready" and time.monotonic() - self.started > 12 and not window_for(self.app) and not playback()["active"]:
                    closed = self.app
                    self.app, self.phase, self.error = "home", "ready", "The app closed."
                    self.generation += 1
                    self._save_json(self.selection_path, {"boot_id": BOOT_ID, "app": "home"})
                    if closed in game_kits.KITS:
                        threading.Thread(target=self._leave_game, args=(closed,), daemon=True).start()
                    threading.Thread(target=self._show_home, daemon=True).start()
                if self.app == "home" and not window_for("home") and not self.home_lock.locked():
                    threading.Thread(target=self._show_home, daemon=True).start()

    def _in_use(self):
        """Somebody watches, plays, listens, or used the remote in the last minutes. When it can't tell: yes."""
        try:
            return bool(self.app != "home" or self.phase != "ready" or not window_for("home") or self.sharing.state().get("source")
                        or self.flow.clock() - self.flow.last_input < updater.QUIET or PHONE_MIC.active or PHONE_SPEAKER.active
                        or playback()["active"] or music_cast.now(DATA) or (nowplaying.current() or {}).get("status") == "Playing")
        except Exception:
            LOG.exception("Could not tell whether the TV is in use")
            return True

    def _deps_tick(self):
        try:
            self.deps.tick(busy=lambda: self.app != "home" or self.phase != "ready" or playback()["active"] or bool(music_cast.now(DATA)),
                           home=lambda: bool(window_for("home")))
        except Exception:
            LOG.exception("Dependency check failed")

    def _deps_installed(self, ids):
        """The background check installed these: start using them."""
        apps.refresh()
        if {"node", "yt-dlp", "music"} & set(ids) and MUSIC.status()["enabled"]:
            MUSIC.restart()

    def _show_home(self):
        if not self.home_lock.acquire(blocking=False):
            return
        try:
            win = window_for("home")
            if not win:
                try:
                    command(["xdpyinfo"], timeout=1)   # no X yet: don't start Home into nothing
                except Exception:
                    return
                subprocess.Popen(["/usr/bin/python3", str(BASE / "home.py")], env=DISPLAY_ENV,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
                for _ in range(20):
                    time.sleep(0.5)
                    win = window_for("home")
                    if win:
                        break
            if win:
                activate(win)
        finally:
            self.home_lock.release()

    def _replace_unlocked_youtube(self, win):
        """A YouTube started without the debugging port keeps its own volume: close it so it starts again with it."""
        if youtube_volume.reachable():
            return win
        LOG.info("YouTube is running without the volume lock; restarting it")
        command(["wmctrl", "-i", "-c", win["id"]], check=False)
        for _ in range(25):
            time.sleep(0.2)
            if not window_for("youtube"):
                return None
        LOG.warning("YouTube did not close, so its own volume stays active")
        return win

    def _stop_game(self, game):
        """Close a party game's kiosk window (also one that is still opening) and stop its Node server (SIGTERM ->
        SIGKILL). Call it with games_lock held."""
        try:
            for sig, wait in ((None, 2.0), (signal.SIGTERM, 2.0), (signal.SIGKILL, 1.0)):
                win = window_for(game)
                if not win and not game_kits.browser_pids(game):
                    break
                if sig is None:
                    if not win:
                        continue
                    command(["wmctrl", "-i", "-c", win["id"]], check=False)
                else:
                    for pid in game_kits.browser_pids(game):
                        with contextlib.suppress(ProcessLookupError, PermissionError):
                            os.kill(pid, sig)
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline and (window_for(game) or game_kits.browser_pids(game)):
                    time.sleep(0.15)
        except Exception:
            LOG.exception("Could not close the window of %s", game)
        self.games.stop(game)

    def _leave_game(self, game):
        with self.games_lock:
            if self.app != game:                # not opened again in the meantime
                self._stop_game(game)

    def stop_games(self):
        """The controller ends: take whatever game is on with it."""
        cur = self.games.info()
        with self.games_lock:
            if cur:
                self._stop_game(cur["id"])
            self.games.close()      # also what is left when the game's own server already died

    def _launch_game(self, game, generation, leaving=None):
        name = game_kits.KITS[game].name
        try:
            if not game_kits.find_browser() and self.deps.want_browser(name):
                raise RuntimeError(f"Getting a browser for {name}. The TV says when it is ready.")
            with self.games_lock:
                with self.lock:
                    if generation != self.generation:
                        return
                for other in game_kits.KITS:
                    if other != game:
                        self._stop_game(other)
                win = window_for(game)
                if self.games.running(game) and win:
                    with self.lock:
                        if generation != self.generation:
                            return
                        activate(win)
                        self.phase, self.error = "ready", ""
                    return
                info = self.games.start(game, data_dir=DATA)
                if not win and not game_kits.browser_pids(game):
                    app_cmd = game_kits.find_browser_cmd(game, info["host_url"], DATA)
                    subprocess.Popen(app_cmd, env=DISPLAY_ENV, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
            for _ in range(90):
                with self.lock:
                    if generation != self.generation:
                        return
                win = window_for(game)
                if win:
                    with self.lock:
                        if generation != self.generation:
                            return
                        activate(win)
                        self.phase, self.error = "ready", ""
                    left = window_for(leaving) if leaving else None
                    if left and left["id"] != win["id"]:
                        minimize(left)
                    return
                time.sleep(0.5)
            raise RuntimeError(f"{name} did not open")
        except Exception as exc:
            with self.lock:
                if generation != self.generation:
                    return
                msg = str(exc) or f"Could not start {name}"
                self.app, self.phase, self.error = "home", "ready", msg
            with self.games_lock:
                self._stop_game(game)
            self._ui_request("notice", text=msg, kind="warning", secs=6)
            self._show_home()

    def _launch(self, app, generation, leaving=None):
        if app in game_kits.KITS:
            return self._launch_game(app, generation, leaving)
        try:
            win = window_for(app)
            if app == "youtube" and win:
                win = self._replace_unlocked_youtube(win)
            if not win:
                app_cmd = resolve_app_command(app)
                if app == "youtube":
                    youtube_volume.ensure_flag()
                subprocess.Popen(app_cmd, env=DISPLAY_ENV, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            for _ in range(90):
                with self.lock:
                    if generation != self.generation:
                        return
                win = window_for(app)
                if win:
                    with self.lock:
                        if generation != self.generation:
                            return
                        activate(win)
                        self.phase, self.error = "ready", ""
                    left = window_for(leaving) if leaving else None
                    if left and left["id"] != win["id"]:
                        minimize(left)                 # e.g. AnyDesk -> YouTube: don't leave it fullscreen behind
                    return
                time.sleep(0.5)
            raise RuntimeError(f"{app.title()} did not open")
        except Exception as exc:
            with self.lock:
                if generation == self.generation:
                    self.app, self.phase, self.error = "home", "ready", str(exc)
            self._show_home()

    def select(self, app):
        app = apps.current_id(app)          # an older phone page may still ask for a tile that is gone
        if app != "home" and app not in game_kits.KITS and app not in APPS and not apps.lookup(app):
            raise ValueError("Unknown app")
        trace(f"select {app} start")
        self._end_playback()
        with self.lock:
            leaving = self.app if str(self.app).startswith("desktop:") and app != self.app else None
            leaving_game = self.app if self.app in game_kits.KITS and app != self.app else None
            self.generation += 1
            generation = self.generation
            self.app, self.phase, self.error = app, "ready" if app == "home" else "opening", ""
            self.buffering = None
            if app == "home":
                # Don't bring the track the user just left back up. The MPRIS lookup can take a second while
                # VacuumTube is busy, so it runs after Home is up (_dismiss_youtube); until then the last known
                # track counts, and the YouTube tick takes the first track it sees within 6 s.
                self._yt_dismissed = self._yt_key
                self._yt_home_until = time.monotonic() + 6
                self._yt_pending_mode = None
            self._save_json(self.selection_path, {"boot_id": BOOT_ID, "app": app})
        self.youtube_link.set_video(app == "youtube")
        self._stop_proc()
        if leaving_game:
            threading.Thread(target=self._leave_game, args=(leaving_game,), daemon=True).start()
        if app == "home":
            self._ui_request("home")
            trace("ui_request written")
            self._show_home()
            trace("show_home done")
            if leaving:
                self._minimize_app(leaving)
            threading.Thread(target=self._dismiss_youtube, args=(generation,), daemon=True).start()
        else:
            threading.Thread(target=self._launch, args=(app, generation, leaving), daemon=True).start()
        return {"app": app, "phase": self.phase}

    def _minimize_app(self, app):
        """A desktop app stays running behind Home, minimized so it stops painting (never closed from here)."""
        try:
            win = window_for(app)
            if win:
                minimize(win)
        except Exception:
            LOG.exception("Could not minimize %s", app)

    def _dismiss_youtube(self, generation):
        """After Home is up: the track playing behind it now is the one the user left."""
        with self.lock:
            self._yt_cache = None
        key = nowplaying.track_key(self.youtube_now())
        trace("youtube_now done")
        with self.lock:
            if key and generation == self.generation:
                self._yt_dismissed = key
                self._yt_home_until = 0.0

    YT_TICK = 3.0
    YT_VIZ_GRACE = 20.0     # the visualizer rests in the silence between two tracks; this bridges it

    def _youtube_overrides(self):
        """youtube_modes from home.json, re-read only when the file changed."""
        try:
            mtime = (DATA / "home.json").stat().st_mtime
        except OSError:
            mtime = None
        if mtime != self._yt_modes[0]:
            self._yt_modes = (mtime, nowplaying.load_modes(DATA))
        return self._yt_modes[1]

    def _youtube_classify(self, state):
        """(mode, reason, pending) for this now-playing state; never blocks. Remembers the answer for Home."""
        key = nowplaying.track_key(state)
        if not key:
            return None, None, False
        decided = self.yt.mode(state, self._youtube_overrides())
        with self.lock:
            changed = (key, decided[:2]) != (self._yt_key, self._yt_decided[:2])
            self._yt_key, self._yt_decided = key, decided
        if changed:
            try:
                nowplaying.write_mode_file(DATA, key, decided[0], decided[1])
            except OSError:
                LOG.exception("Could not save the YouTube mode")
        return decided

    def _movie_active(self):
        with self.lock:
            if self.session is not None or self.phase == "buffering" or self.app == "player":
                return True
        return self._mpv_active()

    def _screen_live(self):
        if display is None:
            return True
        try:
            display.watch.poll()
            return display.watch.live
        except Exception:
            return True

    def _watch_music_handoff(self):
        """Check the audio handoff independently of YouTube classification and window management."""
        while True:
            try:
                self._one_player()
            except Exception:
                LOG.exception("Could not settle cast music against YouTube")
            time.sleep(0.5)

    def _one_player(self):
        cast = music_cast.now(DATA)
        if getattr(self, "sharing", None) and self.sharing.state().get("source"):
            if cast and cast["status"] == "Playing":
                music_cast.pause(DATA)
            return
        if not cast or cast["status"] != "Playing":
            # Only read D-Bus at the faster rate when the cast receiver is playing.
            with self.lock:
                cached = getattr(self, "_yt_cache", None)
            state = cached[1] if cached else None
            self._music_arbiter.step((state or {}).get("status"), cast)
            return
        state = nowplaying.current()
        action = self._music_arbiter.step((state or {}).get("status"), cast)
        if action == "pause_cast" and music_cast.pause(DATA):
            LOG.info("Paused cast music for YouTube")
            self._ui_request("notice", text="Music paused · YouTube is playing", kind="play", secs=4)
        elif action == "pause_youtube":
            nowplaying.control("pause")
            with self.lock:
                self._yt_cache = None
            LOG.info("Paused YouTube for cast music")
            self._ui_request("notice", text="YouTube paused · music from your phone", kind="play", secs=4)
        song = self._music_arbiter.new_song
        if song and action is None and self.app != "home":
            text = " · ".join(x for x in (song.get("title"), song.get("artist")) if x)
            self._ui_request("notice", text="♪  " + (text or "Music from your phone"), kind="play", secs=4)

    def _youtube_tick(self):
        """Every few seconds: classify the YouTube track (again on every track change) and bring a video up."""
        try:
            if getattr(self, "sharing", None) and self.sharing.state().get("source"):
                return
            youtube_volume.enforce()
            self.youtube_link.ensure()
            self.youtube_link.set_video(self.app == "youtube")    # behind Home YouTube only plays sound
            with self.lock:
                generation = self.generation
            state = self.youtube_now()
            key = nowplaying.track_key(state)
            with self.lock:
                if generation != self.generation:
                    return
                queued = self._yt_pending_mode
                if queued and (key or time.monotonic() > queued[0]):
                    self._yt_pending_mode = None
                if key and time.monotonic() < self._yt_home_until:
                    self._yt_dismissed = key
                    self._yt_home_until = 0.0
            if queued and key and time.monotonic() <= queued[0]:
                self._apply_youtube_mode(state, queued[1])
                return
            mode, _reason, pending = self._youtube_classify(state)
            key = nowplaying.track_key(state)
            now = time.monotonic()
            if self.visualizer_state()["active"]:
                self._yt_viz_until = now + self.YT_VIZ_GRACE
            with self.lock:
                if now < self._yt_viz_until and key and not pending:
                    self._yt_dismissed = key    # stays behind Home after the visualizer too
                app, dismissed, popped = self.app, self._yt_dismissed, self._yt_popped
            if mode != "video" or app != "home" or pending:
                return
            if nowplaying.pop_up(mode, key, app=app, status=(state or {}).get("status"), movie=self._movie_active(),
                                 screen_live=self._screen_live(), dismissed=dismissed, popped=popped, pending=pending):
                self._pop_youtube(key, generation=generation)
        except Exception:
            LOG.exception("YouTube mode check failed")
        finally:
            self._yt_busy = False

    def _pop_youtube(self, key, generation=None, force=False):
        """A video is playing behind Home: bring VacuumTube up, un-minimized and fullscreen."""
        win = window_for("youtube")
        if not win:
            return False
        with self.lock:
            if (self.app != "home" or (generation is not None and generation != self.generation)
                    or (not force and (key != self._yt_key or key in (self._yt_dismissed, self._yt_popped)))):
                return False
            self.generation += 1
            self.app, self.phase, self.error = "youtube", "ready", ""
            self._yt_popped = key
            self._save_json(self.selection_path, {"boot_id": BOOT_ID, "app": "youtube"})
            LOG.info("YouTube is playing a video; showing it")
            self.youtube_link.set_video(True)
            activate(win)
        return True

    def set_youtube_mode(self, mode):
        """Phone toggle: force the current track's mode and remember it for this channel."""
        if mode not in nowplaying.MODES:
            raise ValueError("Mode must be music or video")
        with self.lock:
            self._yt_cache = None
        state = self.youtube_now()
        key = nowplaying.track_key(state)
        if not key:
            with self.lock:
                self._yt_pending_mode = (time.monotonic() + 15, mode)
            return {"youtube_now": state, "app": self.app, "pending": True}
        with self.lock:
            self._yt_pending_mode = None
        return self._apply_youtube_mode(state, mode)

    def _apply_youtube_mode(self, state, mode):
        key = nowplaying.track_key(state)
        artist = (state or {}).get("artist") or (state or {}).get("title")
        self._yt_modes = (None, nowplaying.save_mode(DATA, artist, mode))
        self._youtube_classify(state)
        if mode == "video":
            with self.lock:
                self._yt_dismissed = None
                app = self.app
            if app == "home" and not self._movie_active():
                self._pop_youtube(key, force=True)
        else:
            with self.lock:
                app = self.app
            if app == "youtube":
                self.select("home")
        with self.lock:
            self._yt_cache = None
        return {"youtube_now": self.youtube_now(), "app": self.app}

    def _stop_proc(self):
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.terminate()

    def _current(self, generation):
        with self.lock:
            return generation == self.generation

    def _ui_request(self, screen, media=None, **extra):
        with self.lock:
            self.ui_ts = max(time.time(), getattr(self, "ui_ts", 0) + 0.001)
            request = {"screen": screen, "ts": self.ui_ts, **extra}
        if media:
            request["media"] = media
        self._save_json(self.ui_path, request)

    def _snapshot(self):
        """Current media identity plus the latest known position, as a history entry."""
        with self.lock:
            session = self.session
            if not session:
                return None
            entry = dict(session["entry"])
            entry["position"], entry["duration"] = session["pos"], session["dur"]
            return entry

    def _record(self):
        entry = self._snapshot()
        if entry and (entry["position"] > 0 or entry["duration"] > 0):
            try:
                history.record(entry)
            except (OSError, ValueError):
                LOG.exception("Could not save watch history")

    def _end_playback(self):
        """Idempotent teardown: final history record, quit mpv, drop the torrent. True if this call ended a session."""
        with self.lock:
            self.health_suggestion = None
            self.current_source = None
            session, self.session = self.session, None
        if not session and not self._mpv_active():
            return False
        if session:
            watched = session["dur"] > 0 and session["pos"] >= session["dur"]  # autoplay counted it as watched
            try:
                pos, dur = mpv("get_property", "time-pos"), mpv("get_property", "duration")
                if isinstance(pos, (int, float)) and not watched:
                    session["pos"] = float(pos)
                if isinstance(dur, (int, float)) and dur > 0:
                    session["dur"] = float(dur)
            except (OSError, RuntimeError, ValueError, TimeoutError):
                pass
            with self.lock:
                if self.flow.in_credits(session["pos"]):  # leaving during the credits: a replay starts over
                    session["pos"] = max(session["pos"], session["dur"])
            entry = dict(session["entry"], position=session["pos"], duration=session["dur"])
            if entry["position"] > 0 or entry["duration"] > 0:
                try:
                    history.record(entry)
                except (OSError, ValueError):
                    LOG.exception("Could not save watch history")
        try:
            mpv("quit")
        except (OSError, RuntimeError, ValueError, TimeoutError):
            pass
        self._stop_proc()
        if session and session["engine"] and session["info_hash"]:
            session["engine"].remove(session["info_hash"])
        return bool(session)

    def _mpv_active(self):
        return playback()["active"]

    def _return_home(self, screen="details"):
        with self.lock:
            self.generation += 1
            self.app, self.phase, self.buffering = "home", "ready", None
            media = self.media
            self._save_json(self.selection_path, {"boot_id": BOOT_ID, "app": "home"})
        if screen == "details" and media:
            self._ui_request("details", {key: media.get(key) for key in ("type", "id", "season", "episode")})
        else:
            self._ui_request("home")
        threading.Thread(target=self._show_home, daemon=True).start()

    def stop_playback(self, screen):
        self._end_playback()
        self._return_home(screen)
        return {"ok": True}

    def play_media(self, params, prefetched=None, auto=False, recovery=False, paused=False):
        kind, item, season, episode, video_id = media_target(params)
        stream = self._resolve_stream(params.get("stream"))
        quality = params.get("quality") or None
        if quality is not None and quality not in QUALITIES:
            raise ValueError("Invalid quality")
        start = params.get("start")
        if start is None:
            start = history.resume_position(video_id)
        elif isinstance(start, bool) or not isinstance(start, (int, float)) or not 0 <= start <= 1000000:
            raise ValueError("Invalid start position")
        self._end_playback()
        self._stop_proc()
        with self.lock:
            # An autoplayed episode stays Arabic when the one before was an Arabic release.
            self.prefer_arabic_next = bool(auto and (self.current_source or {}).get("site"))
            if quality is None and (auto or recovery) and (self.media or {}).get("id") == item:
                quality = self.media.get("quality")   # the next episode keeps the quality picked on the phone
            self.generation += 1
            generation = self.generation
            self.health_monitor = media_health.Monitor()
            self.health_suggestion = None
            self.health_requests = set()
            if not recovery:
                self.health_tried = set()
            self.current_source = None
            self.recovery_position = float(start)
            self.recovery_paused = paused
            self.app, self.phase, self.error = "player", "buffering", ""
            self.buffering = {"peers": 0, "speed": 0.0, "downloaded": 0, "source": "", "stage": "Finding the best source…"}
            self.media = {"type": kind, "id": item, "video_id": video_id, "season": season,
                          "episode": episode, "name": item, "quality": quality}
            self._save_json(self.media_path, self.media)
            self._save_json(self.selection_path, {"boot_id": BOOT_ID, "app": "home"})
            self.prefetch = None
        if not auto:
            with self.lock:
                self.flow.user_started()
        threading.Thread(target=self._play_worker, args=(generation, stream, float(start), prefetched), daemon=True).start()
        return {"ok": True, "source": "Selected source" if stream else ""}

    def play_twitch(self, params):
        """Ad-free live Twitch: streamlink drops the ad segments and pipes the stream into mpv (same IPC socket,
        so volume, pause and the phone's now-playing keep working)."""
        login = twitch.clean_login(params.get("login"))
        title = str(params.get("title") or "")[:120]
        argv = twitch.streamlink_argv(login, mpv_argv=player.mpv_argv("-", title="Twitch", subs=[], ipc=MPV_SOCK))
        self._end_playback()
        self._stop_proc()
        with self.lock:
            self.generation += 1
            generation = self.generation
            self.current_source = None
            self.app, self.phase, self.error = "player", "buffering", ""
            self.buffering = {"peers": 0, "speed": 0.0, "downloaded": 0, "source": "Twitch", "stage": "Connecting to " + login + "…"}
            self.media = {"type": "twitch", "id": login, "video_id": login, "name": title or login, "season": None, "episode": None}
            self._save_json(self.selection_path, {"boot_id": BOOT_ID, "app": "home"})
        threading.Thread(target=self._twitch_worker, args=(generation, argv), daemon=True).start()
        return {"ok": True, "channel": login}

    def _twitch_worker(self, generation, argv):
        try:
            try:
                os.unlink(MPV_SOCK)
            except OSError:
                pass
            self._yield_audio()
            proc = subprocess.Popen(argv, env=DISPLAY_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
            with self.lock:
                if generation != self.generation:
                    proc.terminate()
                    return
                self.proc = proc
            raised = False
            for _ in range(80):
                if not self._current(generation):
                    return
                if proc.poll() is not None:
                    raise RuntimeError("That channel is offline or Twitch didn't give a stream")
                if not raised:
                    win = window_for("player")
                    if win:
                        activate(win)
                        raised = True
                try:
                    if mpv("get_property", "time-pos") is not None:
                        with self.lock:
                            if generation == self.generation:
                                self.phase, self.buffering = "playing", None
                        break
                except (OSError, RuntimeError, ValueError, TimeoutError):
                    pass
                time.sleep(0.75)
            else:
                raise RuntimeError("Timed out waiting for the Twitch stream to start")
            misses = 0
            while self._current(generation):       # live: no history or up-next; leave when the player is gone
                time.sleep(3)
                if not self._current(generation):
                    return
                try:
                    mpv("get_property", "pause")
                    misses = 0
                except (OSError, RuntimeError, ValueError, TimeoutError):
                    misses += 1
                if proc.poll() is not None or misses >= 3:
                    if self._current(generation):
                        self._end_playback()
                        self._return_home("home")
                    return
        except Exception as exc:
            self._play_fail(generation, exc)

    def _resolve_stream(self, value):
        """Phone-supplied stream selector. Direct URLs never come from the phone, only {"ref": n}
        from the last sources call; they are resolved here so the key stays on the TV."""
        if isinstance(value, dict) and "ref" in value:
            ref = value["ref"]
            with self.lock:
                fresh = time.monotonic() - self.source_refs["time"] <= SOURCE_REF_TTL
                urls = self.source_refs["urls"] if fresh else []
            if isinstance(ref, bool) or not isinstance(ref, int) or not 0 <= ref < len(urls):
                raise ValueError("That source expired, pick one again")
            selected = media_stream({"url": urls[ref]})
            return dict(self.source_metadata.get(media_health.identity(selected), selected))
        if isinstance(value, dict) and "url" in value:
            raise ValueError("Invalid stream")
        selected = media_stream(value)
        return dict(self.source_metadata.get(media_health.identity(selected), selected)) if selected else None

    def _play_fail(self, generation, exc):
        with self.action_lock:
            self._play_fail_locked(generation, exc)

    def _play_fail_locked(self, generation, exc):
        message = media_config.redact(exc)
        LOG.warning("Playback failed: %s", message)
        with self.lock:
            if generation != self.generation:
                return
            if self.session:
                self.recovery_position = self.session["pos"]
            self._record()
            self.app, self.phase, self.error, self.buffering = "home", "ready", message[:300], None
            session, self.session = self.session, None
        self._stop_proc()
        if session and session["engine"] and session["info_hash"]:
            session["engine"].remove(session["info_hash"])
        self._show_home()
        self._offer_alternative(generation, "unplayable")

    def _health_view(self):
        """Public prompt fields only: source URLs and trackers never leave the controller."""
        with self.lock:
            prompt = self.health_suggestion
            return {k: prompt[k] for k in ("id", "reason", "title", "message", "current", "alternative", "failed")} if prompt else None

    def _offer_alternative(self, generation, reason):
        with self.lock:
            if generation != self.generation or not self.current_source or not self.media:
                return
            if reason != "unplayable" and self.phase != "playing":
                return
            if reason in self.health_requests:
                return
            self.health_requests.add(reason)
            current, media = dict(self.current_source), dict(self.media)
            tried = set(self.health_tried)
        def work():
            try:
                found = [media_streams.parse(s) for s in addons.streams(media["type"], media["video_id"])]
                # Explicit selections originally contain just a URL/hash. Recover their metadata.
                source = next((s for s in found if media_health.identity(s) == media_health.identity(current)), current)
                chosen = media_health.alternative(source, media_streams.rank(found, media_config.load()), reason, tried)
                if not chosen:
                    return
                title, message = media_health.message(reason)
                with self.lock:
                    if generation != self.generation or not self.current_source or (self.health_suggestion and reason != "unplayable"):
                        return
                    if reason != "unplayable" and self.phase != "playing":
                        return
                    self.health_suggestion = {"id": secrets.token_hex(12), "reason": reason, "title": title,
                        "message": message, "current": source.get("label") or "Selected source",
                        "alternative": chosen["label"], "failed": reason == "unplayable", "source": chosen}
            except Exception as exc:
                LOG.warning("Could not find a playback alternative: %s", media_config.redact(exc))
        threading.Thread(target=work, daemon=True).start()

    def _health_tick(self, generation, position, paused):
        sample = {}
        for prop in ("paused-for-cache", "demuxer-cache-duration", "seeking", "frame-drop-count",
                     "decoder-frame-drop-count", "estimated-vf-fps", "avsync"):
            try:
                sample[prop] = mpv("get_property", prop)
            except (OSError, TimeoutError):
                return False
            except (RuntimeError, ValueError):
                sample[prop] = None   # older mpv builds may not expose every property
        with self.lock:
            if generation != self.generation or not self.session:
                return False
            self.session["pos"] = self.recovery_position = float(position)
            reason = self.health_monitor.tick(position, paused, sample)
            prompting = self.health_suggestion is not None
        if reason:
            self._offer_alternative(generation, reason)
        return prompting

    def answer_health(self, params):
        choice = params.get("choice")
        if choice not in ("switch", "dismiss"):
            raise ValueError("Choice must be switch or dismiss")
        with self.lock:
            prompt = self.health_suggestion
            if not prompt or params.get("id") != prompt["id"]:
                return {"ok": True, "ignored": True}
            self.health_suggestion = None
            media = dict(self.media)
            position = self.recovery_position
        if choice == "dismiss":
            return {"ok": True}
        paused = False
        try:
            paused = mpv("get_property", "pause") is True
            mpv("set_property", "pause", True)
            position = media_health.number(mpv("get_property", "time-pos"), position)
        except (OSError, RuntimeError, ValueError, TimeoutError):
            pass   # failed playback uses the last position, including the original resume timestamp
        target = {k: media[k] for k in ("type", "id", "season", "episode")}
        target["start"] = max(0, position)
        return self.play_media(target, prefetched=prompt["source"], recovery=True, paused=paused)

    def _attach_arabic_subs(self, generation, job, cfg):
        """Arabic subtitles from SubDL/Subsource, added once they're downloaded (playback never waits for them).
        They're selected when Arabic is the default subtitle language and no Arabic track is on yet."""
        try:
            found = job.result(timeout=40)
        except Exception as exc:
            LOG.info("Arabic subtitles: %s", media_config.redact(str(exc)))
            return
        if not found or not self._current(generation):
            return
        try:
            subs = [t for t in (mpv("get_property", "track-list") or []) if t.get("type") == "sub"]
        except (OSError, RuntimeError, ValueError, TimeoutError):
            subs = []
        have_arabic = any(media_subs.normalize(t.get("lang")) == "ara" for t in subs)
        arabic_on = any(t.get("selected") and media_subs.normalize(t.get("lang")) == "ara" for t in subs)
        select = media_subs.normalize(cfg.get("sub_default", "eng")) == "ara" and not arabic_on
        for i, sub in enumerate(found):
            flag = "select" if (select and i == 0) else "auto"
            try:
                mpv("sub-add", sub["url"], flag, sub["label"], sub["lang"])
            except (OSError, RuntimeError, ValueError, TimeoutError):
                continue
        LOG.info("Arabic subtitles added: %s (had Arabic before: %s)", ", ".join(t["label"] for t in found), have_arabic)

    def _attach_subs(self, tracks, cfg):
        """Load every picked external sub with a proper label/lang, then select the default language."""
        order = list(cfg["sub_langs"])
        default = media_subs.normalize(cfg.get("sub_default", "eng"))
        if default in order:
            order.remove(default)
            order.insert(0, default)
        try:
            embedded = [t for t in (mpv("get_property", "track-list") or []) if t.get("type") == "sub"]
        except (OSError, RuntimeError, ValueError, TimeoutError):
            embedded = []
        emb = {}
        for track in embedded:
            emb.setdefault(media_subs.normalize(track.get("lang")), track.get("id"))
        target = next((lang for lang in order if lang in emb or any(t["lang"] == lang for t in tracks)), None)
        selected = target in emb or target is None
        for sub in tracks:
            flag = "auto"
            if not selected and sub["lang"] == target:
                flag, selected = "select", True
            try:
                mpv("sub-add", sub["url"], flag, sub["label"], sub["lang"])
            except (OSError, RuntimeError, ValueError, TimeoutError):
                continue
        if target in emb:
            try:
                mpv("set_property", "sid", emb[target])
            except (OSError, RuntimeError, ValueError, TimeoutError):
                pass

    def _playback_loop(self, generation, interval=5.0):
        """Poll position every few seconds for history; finish cleanly when mpv goes away."""
        misses = 0
        while self._current(generation):
            time.sleep(interval)
            if not self._current(generation):
                return
            proc = self.proc
            try:
                pos, dur = mpv("get_property", "time-pos"), mpv("get_property", "duration")
                misses = 0
                with self.lock:
                    if generation == self.generation and self.session:
                        if isinstance(pos, (int, float)):
                            self.session["pos"] = float(pos)
                        if isinstance(dur, (int, float)) and dur > 0:
                            self.session["dur"] = float(dur)
                self._record()
            except (OSError, RuntimeError, ValueError, TimeoutError):
                misses += 1
            if (proc is not None and proc.poll() is not None) or misses >= 3:
                if self._current(generation):
                    if misses >= 3 or (proc is not None and proc.poll() not in (None, 0)):
                        self._play_fail(generation, RuntimeError("The player could not continue with this source"))
                        return
                    with self.lock:
                        session = self.session
                        event = self.flow.on_exit(session["pos"], session["dur"]) if session else None
                        if event and session:
                            session["pos"] = max(session["pos"], session["dur"])  # watched to the end
                    if self._end_playback():
                        if event and event[0] == "play_next" and self._autoplay_next(generation):
                            return
                        self._return_home("details")
                return

    def _load_segments(self, generation, kind, item, season, episode, meta):
        """Chapters + TheIntroDB for this episode; runs off the playback path and never raises."""
        try:
            try:
                chapters, duration = mpv("get_property", "chapter-list"), mpv("get_property", "duration")
            except (OSError, RuntimeError, ValueError, TimeoutError):
                chapters, duration = [], 0
            own = media_segments.from_chapters(chapters, duration)
            found = media_segments.lookup(item, season, episode, tvdb_id=(meta or {}).get("tvdb_id") if kind == "series" else None,
                                          tmdb_id=(meta or {}).get("moviedb_id"), duration=duration)
            with self.lock:
                if generation == self.generation:
                    self.flow.set_segments(media_segments.merge(own, found))
        except Exception:
            LOG.exception("Could not load intro/credits segments")

    def _osd(self, text, ms=1500):
        try:
            mpv("show-text", text, ms)
        except (OSError, RuntimeError, ValueError, TimeoutError):
            pass

    def _show_skip_button(self, kind):
        try:
            mpv("osd-overlay", SKIP_OVERLAY_ID, "ass-events", player.skip_button_ass(kind), 1920, 1080)
        except RuntimeError:  # an mpv without osd-overlay
            self._osd(f"Skip {kind} on the phone", 5000)
        except (OSError, ValueError, TimeoutError):
            pass

    def _hide_skip_button(self):
        try:
            mpv("osd-overlay", SKIP_OVERLAY_ID, "none", "")
        except (OSError, RuntimeError, ValueError, TimeoutError):
            pass

    def _flow_loop(self, generation, cfg=None, interval=1.0):
        """Once a second: auto-skip, announce segments, drive the up-next / still-watching countdowns."""
        announced = None
        while self._current(generation):
            time.sleep(interval)
            if not self._current(generation):
                return
            try:
                pos, dur, paused = mpv("get_property", "time-pos"), mpv("get_property", "duration"), mpv("get_property", "pause")
            except (OSError, RuntimeError, ValueError, TimeoutError):
                continue
            if not isinstance(pos, (int, float)):
                continue
            dur = dur if isinstance(dur, (int, float)) else 0
            prompting = self._health_tick(generation, pos, paused)
            with self.lock:
                if generation != self.generation:
                    return
                event = self.flow.tick(float(pos), float(dur), bool(paused) or prompting)
                view = self.flow.view(float(pos))
                nxt = self.flow.next_ep
            if prompting:
                continue
            seg = view["segment"]
            skipping = event and event[0] == "skip"  # auto-skip: don't flash the button
            if seg and not skipping and announced != (seg["kind"], seg["end"]):
                announced = (seg["kind"], seg["end"])
                self._show_skip_button(seg["kind"])
                for key in ("ENTER", "KP_ENTER"):  # a physical Enter key on the TV skips too
                    try:
                        mpv("keybind", key, f"seek {seg['end']} absolute")
                    except (OSError, RuntimeError, ValueError, TimeoutError):
                        pass
            elif not seg and announced:
                announced = None
                self._hide_skip_button()
                for key in ("ENTER", "KP_ENTER"):
                    try:
                        mpv("keybind", key, "ignore")
                    except (OSError, RuntimeError, ValueError, TimeoutError):
                        pass
            if view["upnext"]:
                self._osd(f"Next episode in {view['upnext']['seconds_left']} s · OK to play now · Back to cancel")
            elif view["still_watching"]:
                self._osd(f"Are you still watching? · OK to continue · Back to stop ({view['still_watching']['seconds_left']} s)", 1500)
            if nxt and dur and dur - pos <= 180 and self.prefetch is None and self.media:
                self._start_prefetch(generation, nxt)
            if event:
                self._run_event(event, generation)
                if event[0] != "skip":
                    return

    @staticmethod
    def _arabic_wish(item, after_arabic=False, arabic_lang=None):
        """(prefer_arabic, lang) for streams.best. "No Arabic" picked for the show beats everything (also the
        Prefer Arabic setting: someone who doesn't speak Arabic is watching); after an Arabic episode the next one
        stays that kind; otherwise the show's remembered language."""
        if media_arabic.choice(item) == "original":
            return False, None
        lang = (arabic_lang if after_arabic else None) or media_arabic.preferred_language(item)
        return (True if (after_arabic or lang) else None), lang

    def _start_prefetch(self, generation, nxt):
        """Pick (don't start) the next episode's source while this one finishes."""
        with self.lock:
            if self.prefetch is not None or not self.media:
                return
            kind, item = self.media["type"], self.media["id"]
            video_id = f"{item}:{nxt['season']}:{nxt['episode']}"
            self.prefetch = {"video_id": video_id, "chosen": None}
            current = self.current_source or {}
            prefer, lang = self._arabic_wish(item, bool(current.get("site")), current.get("lang"))
            quality = self.media.get("quality")

        def work():
            try:
                found = [media_streams.parse(s) for s in addons.streams(kind, video_id)]
                chosen = media_streams.best(found, media_config.load(), prefer, lang, quality)
            except Exception:
                chosen = None
            with self.lock:
                if self.prefetch and self.prefetch["video_id"] == video_id and generation == self.generation:
                    self.prefetch["chosen"] = chosen
        threading.Thread(target=work, daemon=True).start()

    def _run_event(self, event, generation):
        kind = event[0]
        if kind == "skip":
            try:
                mpv("seek", event[1], "absolute")
            except (OSError, RuntimeError, ValueError, TimeoutError):
                pass
        elif kind == "play_next":
            if not self._autoplay_next(generation):
                self.stop_playback("details")
        elif kind == "stop":
            with self.action_lock:
                if self._current(generation):
                    self.stop_playback("details")

    def _autoplay_next(self, generation):
        """Start the episode after the current one through the normal play path. False when there isn't one."""
        with self.action_lock:
            with self.lock:
                if generation != self.generation or not self.media:
                    return False
                nxt, media, pre = self.flow.next_ep, dict(self.media), self.prefetch
                if not nxt or media.get("type") != "series":
                    return False
                if self.session:
                    self.session["pos"] = max(self.session["pos"], self.session["dur"])  # counts as watched
                self.flow.autoplay_started()
            target = {"type": "series", "id": media["id"], "season": nxt["season"], "episode": nxt["episode"], "start": 0}
            chosen = pre["chosen"] if pre and pre["video_id"] == f"{media['id']}:{nxt['season']}:{nxt['episode']}" else None
            try:
                self.play_media(target, prefetched=chosen, auto=True)
            except (ValueError, RuntimeError):
                LOG.exception("Could not start the next episode")
                return False
            return True

    def _prompt_key(self, action):
        """OK / Back while one of the playback prompts is up. Returns a result, or None for normal handling."""
        try:
            pos = mpv("get_property", "time-pos") or 0
        except (OSError, RuntimeError, ValueError, TimeoutError):
            return None
        with self.lock:
            generation, state = self.generation, self.flow.state
            seg = self.flow.segment(pos)
            if action == "ok":
                event = self.flow.answer_still(True) if state == "still" else self.flow.play_now() if state == "upnext" else None
            elif state == "upnext":
                self.flow.cancel()
                event = ("cancelled",)
            elif state == "still":
                event = self.flow.answer_still(False)
            else:
                event = None
        if event and event[0] == "cancelled":
            self._osd("Staying on this episode", 1500)
            return {"ok": True, "handled": "cancel"}
        if event:
            self._run_event(event, generation)
            return {"ok": True, "handled": event[0]}
        if state == "still" and action == "ok":
            return {"ok": True, "handled": "continue"}
        if action == "ok" and seg:
            self._hide_skip_button()
            self._run_event(("skip", seg["end"]), generation)
            return {"ok": True, "handled": "skip"}
        return None

    def _set_stage(self, generation, stage, **extra):
        with self.lock:
            if generation == self.generation and self.buffering is not None:
                self.buffering.update(stage=stage, **extra)

    def _prepare_torbox(self, generation, url, episode, label):
        """Private-tracker release: TorBox fetches (and seeds) it, then gives a direct link. None if the user left."""
        def report(frac, speed, seeds, stage):
            self._set_stage(generation, stage, source=label, peers=int(seeds), speed=float(speed),
                            progress=round(float(frac), 3))
        try:
            return media_torbox.prepare(url, episode=episode, on_progress=report,
                                        cancelled=lambda: not self._current(generation))
        except media_torbox.Cancelled:
            return None
        except (media_arabic.ArabicError, media_torbox.TorBoxError) as exc:
            raise RuntimeError(media_config.redact(exc)) from None

    def _play_worker(self, generation, stream, start, prefetched=None):
        try:
            with self.lock:
                kind, item, video_id = self.media["type"], self.media["id"], self.media["video_id"]
                season, episode = self.media.get("season"), self.media.get("episode")
            cfg = media_config.load()
            # Title, sources and subtitles are independent: fetch them while the engine is checked.
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=3)
            meta_job = pool.submit(addons.meta, kind, item)
            streams_job = None if (stream or prefetched) else pool.submit(addons.streams, kind, video_id)
            subs_job = pool.submit(addons.subtitles, kind, video_id)
            pool.shutdown(wait=False)
            torrents = None

            def engine_ready():
                eng = media_engine.Engine(cfg["engine"])
                if not eng.healthy():
                    raise RuntimeError(f"Can't reach the Stremio server at {cfg['engine']}")
                if eng.is_local and not self.cache_ready:
                    eng.configure_cache(cfg["cache_bytes"])
                    self.cache_ready = True
                return eng
            if stream and not stream.get("url"):
                torrents = engine_ready()
            try:
                meta = meta_job.result() or {}
            except addons.AddonError:
                meta = {}
            base_name = meta.get("name") or item
            name = base_name + (f" S{season:02d}E{episode:02d}" if season else "")
            with self.lock:
                if generation == self.generation:
                    self.media.update(name=name, poster=meta.get("poster"), background=meta.get("background"))
                    # status() is polled every 2 s, so the next episode is worked out here, once.
                    self.media["next"] = (history.next_video(meta.get("videos"), season, episode)
                                          if kind == "series" else None)
                    self.flow.begin(self.media["next"], [], cfg)
            direct = None
            if stream:
                # A source the user picked: the show keeps playing that language when episodes are just selected.
                media_arabic.remember_language(item, stream.get("lang") if stream.get("site") else None)
            if stream:
                info_hash, file_idx, label = stream["info_hash"], stream["file_idx"], stream.get("label") or "Selected source"
                direct = stream.get("url")
                sources = stream.get("sources") or []
                chosen = dict(stream, label=label)
            else:
                chosen = prefetched
                if not chosen:
                    found = [media_streams.parse(s) for s in streams_job.result()]
                    with self.lock:
                        after_arabic, quality = self.prefer_arabic_next, (self.media or {}).get("quality")
                    prefer, lang = self._arabic_wish(item, after_arabic)
                    chosen = media_streams.best(found, cfg, prefer, lang, quality)
                if not chosen:
                    raise RuntimeError("No playable sources found")
                info_hash, file_idx, label = chosen["info_hash"], chosen["file_idx"], chosen["label"]
                direct = chosen.get("url")
                sources = chosen.get("sources") or []
            with self.lock:
                if generation != self.generation:
                    return
                self.current_source = dict(chosen)
                self.health_tried.add(media_health.identity(chosen))
            if not stream:
                if direct:
                    info_hash = None
                else:
                    torrents = engine_ready()
            if direct and media_arabic.owns(direct):
                direct = self._prepare_torbox(generation, direct, chosen.get("episodes") or episode, label)
                if direct is None:
                    return
            elif direct:
                self._set_stage(generation, "Opening TorBox link…", source=label)
            else:
                self._set_stage(generation, "Connecting to peers…", source=label)
                if not torrents.create(info_hash, sources):
                    LOG.warning("Stremio server did not accept /create for %s; streaming without trackers", info_hash)
            arsubs_job = None
            if "ara" in [media_subs.normalize(x) for x in cfg["sub_langs"]] and media_arabsubs.wanted(chosen):
                arsubs_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                arsubs_job = arsubs_pool.submit(media_arabsubs.find, kind, video_id, (chosen or {}).get("title") or label or "")
                arsubs_pool.shutdown(wait=False)
            try:
                tracks = media_subs.pick(subs_job.result(), cfg["sub_langs"])
            except addons.AddonError:
                tracks = []
            if not self._current(generation):
                return
            with self.lock:
                self.media["name"] = name
                self._save_json(self.media_path, self.media)
                self.buffering["source"] = label
                self.session = {"engine": torrents, "info_hash": info_hash, "pos": float(start), "dur": 0.0,
                                "entry": {"type": kind, "id": item, "video_id": video_id, "season": season,
                                          "episode": episode, "name": base_name, "poster": meta.get("poster")}}
            try:
                os.unlink(MPV_SOCK)
            except OSError:
                pass
            self._yield_audio()
            slang = player.slang_arg(cfg["sub_langs"], media_subs.normalize(cfg.get("sub_default", "eng")))
            # mpv.log records the stream URL (TorBox key included): create it 0600 before mpv opens it.
            # The URL is also visible in the process list to local users; this is a single-user machine.
            log_path = DATA / "mpv.log"
            os.close(os.open(log_path, os.O_WRONLY | os.O_CREAT, 0o600))
            os.chmod(log_path, 0o600)
            alang, slang = player.source_langs(chosen, slang)
            argv = player.mpv_argv(direct or torrents.url(info_hash, file_idx), title=name, subs=[], start=start, slang=slang,
                                  log_file=str(log_path), ipc=MPV_SOCK, alang=alang)
            if self.recovery_paused:
                argv.insert(1, "--pause=yes")
            proc = subprocess.Popen(argv, env=DISPLAY_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
            with self.lock:
                if generation != self.generation:
                    proc.terminate()
                    return
                self.proc = proc
            raised = False
            for _ in range(240):
                if not self._current(generation):
                    return
                if proc.poll() is not None:
                    raise RuntimeError("The player stopped before playback began")
                if not raised:
                    win = window_for("player")
                    if win:
                        activate(win)
                        raised = True
                stats = torrents.stats(info_hash, file_idx) if torrents else None
                if stats:
                    with self.lock:
                        if generation == self.generation and self.buffering:
                            self.buffering.update(peers=stats["peers"], speed=stats["speed"],
                                                  downloaded=stats["downloaded"])
                            if stats["downloaded"] > 0:
                                self.buffering["stage"] = "Loading video…"
                try:
                    if mpv("get_property", "time-pos") is not None:
                        with self.lock:
                            if generation == self.generation:
                                self.phase, self.buffering = "playing", None
                        break
                except (OSError, RuntimeError, ValueError, TimeoutError):
                    pass
                time.sleep(0.75)
            else:
                raise RuntimeError("Timed out waiting for the stream to start")
            self._attach_subs(tracks, cfg)
            if arsubs_job:
                threading.Thread(target=self._attach_arabic_subs, args=(generation, arsubs_job, cfg), daemon=True).start()
            threading.Thread(target=self._load_segments, args=(generation, kind, item, season, episode, meta), daemon=True).start()
            threading.Thread(target=self._flow_loop, args=(generation, cfg), daemon=True).start()
            self._playback_loop(generation)
        except Exception as exc:
            self._play_fail(generation, exc)

    def set_torbox_key(self, key):
        now = time.monotonic()
        with self.lock:
            self.torbox_tries = [t for t in self.torbox_tries if now - t < TORBOX_WINDOW]
            if len(self.torbox_tries) >= TORBOX_TRIES:
                raise RuntimeError("Too many tries, wait a few minutes")
            self.torbox_tries.append(now)
        key = key.strip() if isinstance(key, str) else ""
        if not media_config.KEY_RE.match(key):
            raise ValueError("That doesn't look like a TorBox API key")
        check_torbox_key(key)
        media_config.write_key(key)
        addons.clear_cache()
        return {"configured": True}

    def _arabic_try(self):
        now = time.monotonic()
        with self.lock:
            self.arabic_tries = [t for t in self.arabic_tries if now - t < TORBOX_WINDOW]
            if len(self.arabic_tries) >= TORBOX_TRIES:
                raise RuntimeError("Too many tries, wait a few minutes")
            self.arabic_tries.append(now)

    def set_arabic_login(self, user, password):
        self._arabic_try()
        user = user.strip() if isinstance(user, str) else ""
        if not user or len(user) > 64 or not isinstance(password, str) or not password or len(password) > 128:
            raise ValueError("Enter your ArabP2P username and password")
        media_arabic.check_login(user, password)
        media_arabic.update_creds(arabp2p={"user": user, "pass": password})
        addons.clear_cache()
        return {"arabic": media_arabic.status_public()}

    def set_tmdb_key(self, key):
        self._arabic_try()
        key = key.strip() if isinstance(key, str) else ""
        if not re.match(r"^[A-Za-z0-9._-]{20,400}$", key):
            raise ValueError("That doesn't look like a TMDB key")
        media_arabic.check_tmdb_key(key)
        media_arabic.update_creds(tmdb_key=key)
        return {"arabic": media_arabic.status_public()}

    def set_subtitle_key(self, provider, key):
        self._arabic_try()
        if provider not in media_arabsubs.PROVIDERS:
            raise ValueError("Unknown subtitle site")
        key = key.strip() if isinstance(key, str) else ""
        if not re.match(r"^[A-Za-z0-9._:-]{8,200}$", key):
            raise ValueError(f"That doesn't look like a {media_arabsubs.NAMES[provider]} key")
        media_arabsubs.check_key(provider, key)
        media_arabic.update_creds(**{provider + "_key": key})
        return {"arabic": media_arabic.status_public()}

    def set_brightness(self, level):
        if isinstance(level, bool) or not isinstance(level, int) or not 5 <= level <= 100:
            raise ValueError("Brightness must be between 5 and 100")
        if display and display.external_connected():
            raise RuntimeError("Set the brightness on the screen itself: it is connected over HDMI or DisplayPort")
        if not backlight_device():
            raise RuntimeError("This display has no adjustable backlight")
        if not Path(BRIGHTNESS_HELPER).exists():
            raise RuntimeError("Run setup-privileges.sh on the TV to allow brightness control")
        command(["sudo", "-n", BRIGHTNESS_HELPER, str(level)], timeout=5)
        return brightness()

    def set_screen(self, on):
        """Blank the output with DPMS and leave everything else running.

        The backlight is never used for this: this panel keeps glowing at a zero
        backlight, and a physical keypress wakes DPMS, which would then leave the
        screen awake but unlit with no visible way back.

        ``on=None`` means toggle, decided from the live X state rather than from
        whatever the phone last polled, so a stale press still flips the screen.
        """
        if on is None:
            on = screen_blanked()
        elif not isinstance(on, bool):
            raise ValueError("Screen state must be true or false")
        command(["xset", "dpms", "force", "on" if on else "off"], timeout=3)
        if screen_blanked() != (not on):
            raise RuntimeError("The TV screen did not respond to the remote")
        return {"screen_off": not on}

    def toggle_fullscreen(self):
        win = window_for(self.app)
        if not win:
            raise RuntimeError("TV window is unavailable; use Recover")
        command(["wmctrl", "-i", "-a", win["id"]], check=False)
        state = "remove" if fullscreen_state(win["id"]) else "add"
        command(["wmctrl", "-i", "-r", win["id"], "-b", state + ",fullscreen"], check=False)
        return {"fullscreen": state == "add"}

    def _power_off(self):
        try:
            command(["sudo", "-n", "/usr/bin/systemctl", "poweroff"], timeout=4)
        except Exception as exc:
            LOG.exception("Power off failed")
            with self.lock:
                self.error = "Could not turn off: " + str(exc)

    def _flow_view(self, player):
        if not player.get("active"):
            return {"segment": None, "upnext": None, "still_watching": None}
        with self.lock:
            return self.flow.view(player.get("position") or 0)

    def youtube_now(self):
        """Background YouTube state for the phone, cached ~2 s so polling doesn't hammer D-Bus."""
        with self.lock:
            cached = getattr(self, "_yt_cache", None)
            if cached and time.monotonic() - cached[0] < 2:
                return cached[1]
        try:
            value = nowplaying.current()
        except Exception:
            value = None
        if value and nowplaying.track_key(value):
            mode, reason, _pending = self._youtube_classify(value)
            value = dict(value, youtube_mode=mode, youtube_reason=reason)
        if value and value.get("status") != "Open" and not str(value.get("art") or "").startswith(("http://", "https://")):
            vid = nowplaying.video_id(value)   # the phone can't load file:// art: use YouTube's own thumbnail
            value = dict(value, art=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else None)
        with self.lock:
            self._yt_cache = (time.monotonic(), value)
        return value

    def visualizer_state(self):
        """Home's viz.json: {"active", "mode"}. Older than 15 s means Home stopped writing it (gone or hung)."""
        path = DATA / "viz.json"
        try:
            fresh = time.time() - path.stat().st_mtime <= 15
        except OSError:
            fresh = False
        data = self._read_json(path, {}) if fresh else {}
        active = isinstance(data, dict) and data.get("active") is True
        mode = data.get("mode") if active and isinstance(data.get("mode"), str) else None
        return {"active": active, "mode": mode}

    def game_state(self):
        """The party game whose server is up, else no game."""
        games = getattr(self, "games", None)
        return (games.status() if games else None) or {"active": False, "name": None}

    def text_focus(self, app, win, web=None):
        if not win or self.phase != "ready":
            return None
        if apps.is_tv_browser(app):
            if web is None:
                web = browser.view(win.get("title"))
            return (web or {}).get("focus")
        if app == "youtube":
            return None   # no text fields there: youtube_search_focus offers the phone's search sheet instead
        path = DATA / "text_focus.json"
        try:
            if time.time() - path.stat().st_mtime > 8:
                return None
            info = self._read_json(path, {})
            if (isinstance(info, dict) and isinstance(info.get("token"), str) and
                    str(info.get("pid")) == win.get("pid") and int(win["id"], 16) == active_window_id()):
                return info["token"]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return None

    def youtube_search_focus(self, app, win):
        """While YouTube's own search keyboard has the focus: {"focus", "query"} for the phone's search sheet."""
        if app != "youtube" or not win or self.phase != "ready":
            return None
        return youtube_volume.search_focus()

    def keyboard_input(self, params):
        """Apply one IME edit or key chord in order, while its original target still has focus."""
        win = window_for(self.app)
        if params.get("app") != self.app or self.phase != "ready" or not win:
            return {"applied": False}
        focus = params.get("focus")
        if focus is not None and focus != self.text_focus(self.app, win):
            return {"applied": False}
        if int(win["id"], 16) != active_window_id():
            return {"applied": False}
        key, mods = params.get("key"), params.get("mods", [])
        text, erase = params.get("text", ""), params.get("erase", 0)
        if (not isinstance(text, str) or len(text) > 1000 or type(erase) is not int or not 0 <= erase <= 500
                or not isinstance(mods, list) or len(mods) > 4 or
                any(m not in ("ctrl", "alt", "shift", "super") for m in mods)):
            raise ValueError("Invalid keyboard edit")
        if key is not None:
            if (not isinstance(key, str) or text or erase or not re.fullmatch(
                    r"[a-zA-Z0-9]|F(?:[1-9]|1[0-2])|Left|Right|Up|Down|Home|End|Prior|Next|Delete|BackSpace|"
                    r"Return|Escape|Tab|Super_L|space|minus|equal|bracketleft|bracketright|backslash|"
                    r"semicolon|apostrophe|comma|period|slash|grave", key)):
                raise ValueError("Unknown keyboard key")
            command(["xdotool", "key", "--clearmodifiers", "+".join([*mods, key])])
        else:
            if erase:
                command(["xdotool", "key", "--clearmodifiers", "--delay", "1", "--repeat", str(erase), "BackSpace"])
            if text:
                # Letters missing from the keymap (Arabic, accents) are typed by remapping a spare key for each one;
                # at 1 ms the app often reads the old map and drops the letter (25% on Xvfb, more on the TV).
                delay = "1" if text.isascii() else str(UNICODE_TYPE_DELAY_MS)
                command(["xdotool", "type", "--clearmodifiers", "--delay", delay, "--", text],
                        timeout=10 if text.isascii() else min(60, 10 + len(text) * UNICODE_TYPE_DELAY_MS / 1000 * 2))
        return {"applied": True}

    STATUS_TTL = 1.0         # s: the TV and every phone poll /api/state; requests this close together share one answer
    GUI_TTL = 5.0            # s between xdpyinfo checks that the X server is up

    def shared_status(self):
        """status() for /api/state. One answer runs ~6 helper processes (pactl, wmctrl, xset, ...) and the TV
        (every 1-3 s) and each phone (every 2 s) ask for it, so requests within STATUS_TTL get the same answer.
        Any POST bumps status_gen, so the first poll after a command is always fresh."""
        now = time.monotonic()
        gen = getattr(self, "status_gen", 0)
        hit = getattr(self, "status_cache", None)
        if hit and hit[1] == gen and now - hit[0] < self.STATUS_TTL:
            return hit[2]
        state = self.status()
        self.status_cache = (now, gen, state)
        return state

    def status_changed(self):
        self.status_gen = getattr(self, "status_gen", 0) + 1

    def _gui_up(self):
        now = time.monotonic()
        seen = getattr(self, "gui_seen", None)
        if seen and now - seen[0] < self.GUI_TTL:
            return seen[1]
        try:
            gui = bool(command(["xdpyinfo"], timeout=1, check=False))
        except Exception:
            gui = False
        self.gui_seen = (now, gui)
        return gui

    def status(self):
        with window_snapshot():
            return self._status()

    def _status(self):
        with self.lock:
            app, phase, error = self.app, self.phase, self.error
            buffering = dict(self.buffering) if self.buffering and phase == "buffering" else None
            current_media = dict(self.media) if self.media else None
            deadline = self.timer.get("deadline")
        percent, muted = self._system_volume()  # one system volume, also while mpv plays
        cpu_temp, gpu_temp = sysinfo.temps()
        gui = self._gui_up()
        sharing = self.sharing.state() if hasattr(self, "sharing") else {}
        player = {"active": False} if sharing.get("source") else playback()
        yt_now = self.youtube_now()
        win = window_for(app) if gui else None
        if current_media is not None:
            nxt = current_media.pop("next", None)
            if current_media.get("type") != "series" or not (phase == "buffering" or player["active"]):
                nxt = None
            current_media["next"] = nxt
        app_name = (apps.lookup(app) or {}).get("name") if app.startswith("desktop:") else None
        tv_browser = apps.is_tv_browser(app)
        web = self._browser_view(win) if tv_browser and phase == "ready" else None
        return {"text_focus": self.text_focus(app, win, web or {}) if not player["active"] else None,
                "youtube_search": self.youtube_search_focus(app, win) if not player["active"] else None,
                "app": app, "phase": phase, "error": error, "buffering": buffering, "media": current_media,
                "apps_rev": apps.apps_rev(), **({"app_name": app_name} if app_name else {}),
                "tv_browser": tv_browser, **({"browser": web} if tv_browser and phase == "ready" else {}),
                "playback_suggestion": self._health_view(),
                "gui": gui, "volume": percent, "muted": muted,
                "audio_warning": self.audio_warning,
                "old_link_active": bool(self.legacy_secret),
                "updates": self.updater.status(), "deps": self.deps.view(),
                "torbox": {"configured": bool(media_config.read_key())},
                "arabic": media_arabic.status_public(),
                "playback": player, "remote": self.remote_state(), "youtube_now": yt_now,
                "youtube_mode": (yt_now or {}).get("youtube_mode"), "youtube_reason": (yt_now or {}).get("youtube_reason"),
                **self._flow_view(player), "temperature": cpu_temp, "gpu_temperature": gpu_temp,
                "brightness": brightness(), "screen_off": screen_blanked(),
                "fullscreen": bool(win) and fullscreen_state(win["id"]),
                "thermal_warning": (cpu_temp is not None and cpu_temp >= 80) or
                                   (gpu_temp is not None and gpu_temp >= 85),
                "timer": {"active": bool(deadline), "deadline": deadline},
                "visualizer": self.visualizer_state(),
                "game": self.game_state(),
                "music_cast": music_cast.now(DATA),
                "sharing": sharing,
                "phone_audio": self.phone_audio(),
                "discord": app == "discord" or (gui and discord_in_front()),
                "capabilities": {"timeline": player["active"], "subtitles": player["active"], "audio": player["active"]}}

    APP_FLATPAKS = {"discord": "com.discordapp.Discord", "youtube": "rocks.shy.VacuumTube"}

    def close_app(self, app, restart=False):
        """Close (and optionally reopen) one of sysinfo.MANAGED; for stuck instances. Runs in the
        background: a polite window close, flatpak kill, then SIGTERM and SIGKILL for what is left."""
        desktop = isinstance(app, str) and app.startswith("desktop:") and apps.lookup(app)
        if app not in sysinfo.MANAGED and not desktop:
            raise ValueError("Unknown app")
        if restart and app not in APPS:
            raise ValueError("This app can't be restarted from here")

        def work():
            try:
                if desktop:
                    self._close_desktop(app)
                elif app == "player":
                    self._end_playback()
                    self._stop_proc()
                else:
                    win = window_for(app)
                    if win:
                        command(["wmctrl", "-i", "-c", win["id"]], check=False)
                    if app in self.APP_FLATPAKS:
                        command(["flatpak", "kill", self.APP_FLATPAKS[app]], timeout=5, check=False)
                for sig, wait in () if desktop else ((signal.SIGTERM, 3.0), (signal.SIGKILL, 1.0)):
                    pids = SYSTEM.pids(app)
                    if not pids:
                        break
                    for pid in pids:
                        try:
                            os.kill(pid, sig)
                        except (ProcessLookupError, PermissionError):
                            pass
                    deadline = time.monotonic() + wait
                    while time.monotonic() < deadline and SYSTEM.pids(app):
                        time.sleep(0.2)
                LOG.info("Closed %s%s", app, " for a restart" if restart else "")
                if restart:
                    self.select(app)
                else:
                    with self.lock:
                        current = self.app
                    if current == app:
                        self.select("home")
            except Exception as exc:
                LOG.warning("Closing %s failed: %s", app, exc)
        threading.Thread(target=work, daemon=True).start()
        return {"ok": True}

    def _close_desktop(self, app):
        """Close a desktop app: a polite window close first, then SIGTERM and SIGKILL for the window's own process."""
        for sig, wait in ((None, 3.0), (signal.SIGTERM, 3.0), (signal.SIGKILL, 1.0)):
            wins = [w for w in windows() if apps.matches_window(app, w["class"]) and w["title"] != "Nexus TV"]
            if not wins:
                return
            for win in wins:
                if sig is None:
                    command(["wmctrl", "-i", "-c", win["id"]], check=False)
                else:
                    try:
                        if int(win["pid"]) > 1:     # 0 = the window sets no _NET_WM_PID: never signal a group
                            os.kill(int(win["pid"]), sig)
                    except (ValueError, ProcessLookupError, PermissionError):
                        pass
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and any(apps.matches_window(app, w["class"]) for w in windows()):
                time.sleep(0.2)

    def open_app(self, params):
        """Open an item from apps.list_apps(): a TV screen over Home, or an app/desktop entry through select."""
        found = apps.item(params.get("id"))
        if not found:
            raise ValueError("Unknown app")
        if found["kind"] != "screen":
            return self.select(found["id"])
        if self.app != "home" or playback()["active"]:
            self.stop_playback("home") if playback()["active"] else self.select("home")
        self._ui_request(found["id"])
        return {"app": found["id"], "phase": self.phase}

    def phone_audio(self):
        mic = PHONE_MIC.active
        return {"mic": mic, "mic_muted": mic and PHONE_MIC.muted, "speaker": PHONE_SPEAKER.active}

    SETTINGS_ACTIONS = ("display_trial", "display_keep", "display_revert", "youtube_close",
                        "background_set", "retro_toggle", "retro_remove", "bg_toggle", "bg_remove", "bg_rename",
                        "bg_copy", "bg_mode_create", "bg_mode_rename", "bg_mode_delete", "bg_modes_restore",
                        "setting_set", "music_cast_service", "wifi", "bluetooth")

    def bg_pictures(self, mode, cfg):
        """A mode's pictures for the phone: [{id, name, credit, width, height, on}] (no file paths)."""
        return [{k: v for k, v in i.items() if k != "path"}
                for i in self.modes.pictures(mode["id"], cfg["bg_off"].get(mode["id"], ()))]

    def background_state(self):
        cfg = widgets.load_config(DATA)
        modes = []
        for m in self.modes.list():
            pics = self.bg_pictures(m, cfg)
            cover = next((i["id"] for i in pics if i["on"]), None)
            modes.append(dict(m, count=len(pics), pictures=pics, cover=cover))
        by = {m["id"]: m for m in modes}
        wanted = cfg["background"]
        cur = by.get(wanted)
        source = wanted if cur and (cur["kind"] == "feed" or cur["count"]) else wallpapers.FOCUS
        return {"source": source, "wanted": wanted, "modes": modes, "removed": self.modes.removed(),
                "retro": by["retro"]["pictures"] if "retro" in by else [],
                "formats": backgrounds.supported_formats()}

    def bg_mode(self, params, kind=None):
        mode = self.modes.get(params.get("mode"))
        if mode is None:
            raise ValueError("That wallpaper mode no longer exists")
        if kind and mode["kind"] != kind:
            raise ValueError("Focus photos come from the internet: hide them, or save one into another mode")
        return mode

    def background_action(self, action, params):
        """Wallpaper modes and their pictures, from the phone and the TV's Settings."""
        if action in ("retro_toggle", "retro_remove"):           # older pages
            action, params = action.replace("retro_", "bg_"), dict(params, mode="retro")
        try:
            with self.settings_lock:
                return self._background_action(action, params)
        except (backgrounds.BackgroundError, wallpapers.ModeError) as exc:
            raise ValueError(str(exc))

    def _background_action(self, action, params):
        cfg = widgets.load_config(DATA)
        extra = {}
        if action == "background_set":
            mode = self.modes.get(params.get("source"))
            if mode is None:
                raise ValueError("Unknown background theme")
            if mode["kind"] == "library" and not self.modes.library(mode["id"]).count():
                raise ValueError("Add a picture to %s first" % mode["name"])
            widgets.save_keys(DATA, {"background": mode["id"]})
        elif action == "bg_toggle":
            mode, bid, enabled = self.bg_mode(params), params.get("id"), params.get("enabled")
            pics = self.bg_pictures(mode, cfg)
            ids = {i["id"] for i in pics}
            if not isinstance(enabled, bool) or bid not in ids:
                raise ValueError("That background no longer exists")
            off = set(cfg["bg_off"].get(mode["id"], ())) & ids
            if enabled:
                off.discard(bid)
            else:
                off.add(bid)
                if len(off) >= len(ids):
                    raise ValueError("Keep at least one %s background on" % mode["name"])
            widgets.save_keys(DATA, widgets.off_update(cfg, mode["id"], off))
        elif action == "bg_remove":
            mode = self.bg_mode(params, "library")
            self.modes.library(mode["id"]).remove(params.get("id"))
        elif action == "bg_rename":
            mode = self.bg_mode(params, "library")
            self.modes.library(mode["id"]).rename(params.get("id"), params.get("name"))
        elif action == "bg_copy":
            mode, to = self.bg_mode(params), self.modes.get(params.get("to"))
            if to is None or to["kind"] != "library":
                raise ValueError("Choose one of your picture modes")
            pid = params.get("id")
            src = self.modes.focus().get(pid) if mode["kind"] == "feed" else self.modes.library(mode["id"]).get(pid)
            if not src:
                raise ValueError("That background no longer exists")
            name = (src.get("caption") or src.get("name") or "Picture")[:60] + Path(src["path"]).suffix
            extra = {"copied": self.modes.library(to["id"]).import_file(src["path"], name, credit=src.get("credit"))}
        elif action == "bg_mode_create":
            extra = {"created": self.modes.create(params.get("name"))}
        elif action == "bg_mode_rename":
            self.modes.rename(self.bg_mode(params)["id"], params.get("name"))
        elif action == "bg_mode_delete":
            mode = self.bg_mode(params)
            self.modes.delete(mode["id"])
            keys = {"bg_off": {m: v for m, v in cfg["bg_off"].items() if m != mode["id"]}}
            keys["bg_off"].setdefault("retro", [])
            if cfg["background"] == mode["id"]:
                keys["background"] = wallpapers.FOCUS
            widgets.save_keys(DATA, keys)
        elif action == "bg_modes_restore":
            extra = {"restored": self.modes.restore()}
        return dict(extra, background=self.background_state())

    def settings(self):
        """Editable preferences, TorBox state, backgrounds, and timed display trial."""
        out = {"outputs": [], "trial": {"active": False}, "display_error": "", "background": self.background_state(),
               "torbox": {"configured": bool(media_config.read_key())},
               "arabic": media_arabic.status_public(),
               "music_cast_service": MUSIC.status(),
               "fields": settings_model.FIELDS,
               "values": settings_model.values(widgets.load_config(DATA), media_config.load()),
               "youtube_close_after_paused_min": media_config.load().get("youtube_close_after_paused_min") or 0}
        if display is None:
            out["display_error"] = "Display control is not available"
            return out
        try:
            display.check_trial()
            out["outputs"] = display.list_outputs()
        except display.DisplayError as exc:
            out["display_error"] = str(exc)[:200]
        out["trial"] = display.trial_state()
        return out

    def network_action(self, action, params):
        """Settings -> Network on the TV and the phone: Wi-Fi (nmcli) and Bluetooth (BlueZ). Every answer carries
        the state after the command, with "done" and "message" for what the command itself did."""
        cmd = params.get("cmd") or "status"
        done, message = True, ""
        if action == "wifi":
            if cmd == "connect":
                done, message = WIFI.connect(str(params.get("ssid") or ""), str(params.get("password") or ""))
            elif cmd == "forget":
                done, message = WIFI.forget(str(params.get("ssid") or ""))
            elif cmd == "power":
                done, message = WIFI.power(bool(params.get("on")))
            elif cmd not in ("status", "scan"):
                raise ValueError("Use status, scan, connect, forget or power")
            return {"wifi": WIFI.status(rescan=cmd == "scan"), "done": done, "message": message}
        address = str(params.get("address") or "")
        if cmd == "scan":
            done, message = BLUETOOTH.scan()
        elif cmd == "power":
            done, message = BLUETOOTH.power(bool(params.get("on")))
        elif cmd in ("connect", "disconnect", "forget"):
            done, message = getattr(BLUETOOTH, cmd)(address)
        elif cmd != "status":
            raise ValueError("Use status, scan, connect, disconnect, forget or power")
        return {"bluetooth": BLUETOOTH.status(), "done": done, "message": message}

    def settings_action(self, action, params):
        """Runs outside action_lock: xrandr can take a second and must not stall the remote."""
        if action in ("wifi", "bluetooth"):
            return self.network_action(action, params)
        if action == "music_cast_service":
            # Settings -> Connections -> Music casting (TV and phone) and `nexus-tv-cast`: the receiver that puts
            # "Nexus Music" in the YouTube Music cast menu. "stop" keeps it off across restarts of the TV.
            cmd = params.get("cmd")
            if cmd not in ("start", "stop", "restart", "status", "check", "pair_code"):
                raise ValueError("Use start, stop, restart, status, check or pair_code")
            if cmd == "check":                           # a few seconds: searches the Wi-Fi like a phone would
                return {"music_cast_service": MUSIC.status(),
                        "check": [{"ok": ok, "text": text} for ok, text in music_cast.check(DATA, MUSIC.status())]}
            if cmd == "pair_code":
                return {"music_cast_service": MUSIC.status(), "pair_code": music_cast.pair_code(DATA)}
            if cmd == "start":
                MUSIC.start(force=True)
            elif cmd == "stop":
                MUSIC.switch_off()
            elif cmd == "restart":
                MUSIC.restart()
            if cmd in ("start", "restart"):
                for _ in range(20):                      # up to 2 s for Node to come up, so the answer says "running"
                    if MUSIC.running() or MUSIC.need:
                        break
                    time.sleep(0.1)
            return {"music_cast_service": MUSIC.status()}
        if action == "setting_set":
            key = params.get("key")
            value = settings_model.validate(key, params.get("value"))
            with self.settings_lock:
                if key in settings_model.MEDIA_KEYS:
                    path = media_config.data_dir() / "media.json"
                    try:
                        raw = json.loads(path.read_text())
                    except (OSError, ValueError):
                        raw = {}
                    if not isinstance(raw, dict):
                        raw = {}
                    raw[key] = value
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(".tmp")
                    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                        json.dump(raw, f, indent=2)
                    os.replace(tmp, path)
                    with self.lock:
                        self.flow.cfg = upnext.settings(media_config.load())
                else:
                    if key in settings_model.AMBIENT_KEYS:
                        widgets.save_keys(DATA, {"ambient": {key: value}})
                    elif key == "widgets":
                        # Keep unknown extension widgets untouched.
                        old = widgets.load_config(DATA)["widgets"]
                        known = next(f[4] for f in settings_model.FIELDS if f[0] == key)
                        widgets.save_keys(DATA, {key: value + [v for v in old if v not in known]})
                    else:
                        widgets.save_keys(DATA, {key: value})
            return {"saved": True}
        if action == "youtube_close":
            minutes = params.get("minutes")
            if minutes not in (0, 30, 60) or isinstance(minutes, bool):
                raise ValueError("Minutes must be 0, 30 or 60")
            path = media_config.data_dir() / "media.json"
            with self.settings_lock:
                try:
                    user = json.loads(path.read_text())
                except (OSError, ValueError):
                    user = {}
                if not isinstance(user, dict):
                    user = {}
                user["youtube_close_after_paused_min"] = minutes
                tmp = path.with_suffix(".tmp")
                with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                    json.dump(user, f, indent=2)
                os.replace(tmp, path)
            return {"youtube_close_after_paused_min": minutes}
        if action in ("background_set", "retro_toggle", "retro_remove") or action.startswith("bg_"):
            return self.background_action(action, params)
        if display is None:
            raise RuntimeError("Display control is not available")
        try:
            with self.settings_lock:
                if action == "display_trial":
                    output, mode, rate = params.get("output"), params.get("mode"), params.get("rate")
                    if not isinstance(output, str) or not isinstance(mode, str):
                        raise ValueError("Choose an output and a resolution")
                    if isinstance(rate, bool) or not isinstance(rate, (int, float)):
                        raise ValueError("Choose a refresh rate")
                    return {"trial": display.start_trial(output, mode, float(rate))}
                if action == "display_keep":
                    return {"kept": bool(display.confirm_trial()), "trial": display.trial_state()}
                return {"reverted": bool(display.revert_trial()), "trial": display.trial_state()}
        except display.DisplayError as exc:
            raise RuntimeError(str(exc)[:200])

    def action(self, action, params):
        sharing = getattr(self, "sharing", None)
        if sharing is not None:
            if action == "sharing":
                return sharing.control(params.get("cmd"))
            if sharing.state().get("source"):
                if action in ("home", "back"):
                    return sharing.control("stop")
                if action in ("select", "app_open", "play_media", "play_twitch"):
                    sharing.stop(return_home=False)
                elif action in ("left", "right", "play"):
                    return sharing.control({"left": "previous", "right": "next", "play": "pause"}[action])
        if action == "update_check":
            return self.updater.check()
        if action == "update_install":
            return self.updater.apply()
        if action in self.SETTINGS_ACTIONS:
            return self.settings_action(action, params)
        with self.action_lock:
            with self.lock:
                self.flow.note_input()
            if action == "select":
                return self.select(params.get("app"))
            if action == "timer":
                minutes = params.get("minutes")
                if minutes is not None and minutes not in (15, 30, 60, 90):
                    raise ValueError("Use a timer preset")
                with self.lock:
                    self.timer["deadline"] = time.time() + minutes * 60 if minutes else None
                    self._save_json(self.timer_path, self.timer)
                return {"deadline": self.timer["deadline"]}
            if action == "poweroff":
                if params.get("confirm") is not True:
                    raise ValueError("Confirm power off")
                threading.Thread(target=self._power_off, daemon=True).start()
                return {"turning_off": True}
            if action == "recover":
                self._show_home()
                if not window_for("home"):
                    raise RuntimeError("TV Home could not open; restart the desktop session")
                return {"recovered": True}
            if action == "restart_session":
                if params.get("confirm") is not True:
                    raise ValueError("Confirm desktop restart")
                # Restarting the display manager runs its configured autologin and restores TV Home.
                dm_service = None
                for svc in ("display-manager.service", "gdm.service", "gdm3.service", "lightdm.service"):
                    try:
                        allowed = command(["sudo", "-n", "-l", "/usr/bin/systemctl", "restart", svc], timeout=2, check=False)
                        if allowed and "not allowed" not in allowed.lower():
                            dm_service = svc
                            break
                    except Exception:
                        continue
                if not dm_service:
                    dm_service = "display-manager.service"
                def restart(svc_name=dm_service):
                    time.sleep(1)
                    try:
                        command(["sudo", "-n", "/usr/bin/systemctl", "restart", svc_name], timeout=15)
                    except Exception:
                        LOG.exception("Desktop restart failed")
                        with self.lock:
                            self.error = "Desktop restart failed; TV controller is still available"
                threading.Thread(target=restart, daemon=True).start()
                return {"restarting": True}
            if action == "restart_app":
                app = self.app
                if app == "home":
                    raise ValueError("No app is selected")
                win = window_for(app)
                if win:
                    command(["wmctrl", "-i", "-c", win["id"]], check=False)
                    with self.lock:
                        self.phase = "opening"
                    for _ in range(20):
                        if not window_for(app):
                            break
                        time.sleep(0.25)
                return self.select(app)
            if action == "volume":
                direction = params.get("direction")
                if direction not in (-1, 1):
                    raise ValueError("Invalid volume direction")
                volume, muted = self._system_volume()
                if volume is None:
                    raise RuntimeError("Audio output is unavailable")
                volume = max(0, min(100, volume + direction * 5))
                command(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{volume}%"])
                self._volume_osd(volume)
                self.youtube_link.push(volume, muted)
                return {"volume": volume}
            if action == "next_episode":
                with self.lock:
                    nxt = (self.media or {}).get("next")
                    target = dict(self.media) if self.media else {}
                if target.get("type") != "series" or not nxt:
                    raise RuntimeError("No next episode")
                return self.play_media({"type": "series", "id": target["id"],
                                        "season": nxt["season"], "episode": nxt["episode"]})
            if action == "apps_list":
                return {"apps": apps.list_apps(), "max_favorites": apps.MAX_FAVORITES}
            if action == "app_favorite":
                return {"apps": apps.set_favorite(params.get("id"), params.get("favorite")),
                        "max_favorites": apps.MAX_FAVORITES}
            if action == "app_open":
                return self.open_app(params)
            if action == "browser":
                return self.browser_do(params)
            if action == "app_close":
                return self.close_app(params.get("app"), restart=False)
            if action == "app_restart":
                return self.close_app(params.get("app"), restart=True)
            if action == "mic_mute":
                return {"ok": True, "muted": PHONE_MIC.toggle_mute()}
            if action == "audio_outputs":
                return {"outputs": audio_output.outputs()}
            if action == "audio_output":
                output = params.get("id")
                if not isinstance(output, str):
                    raise ValueError("Invalid sound output")
                audio_output.select(output)
                return {"outputs": audio_output.outputs()}
            if action == "mute":
                command(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"])
                percent, muted = self._system_volume()
                self._volume_osd(percent, bool(muted))
                self.youtube_link.push(percent, muted)
                return {"ok": True}
            if action == "brightness":
                return self.set_brightness(params.get("level"))
            if action == "screen":
                return self.set_screen(params.get("on"))
            if action == "fullscreen":
                return self.toggle_fullscreen()
            if action == "play_media":
                return self.play_media(params)
            if action == "play_twitch":
                return self.play_twitch(params)
            if action == "playback_suggestion":
                return self.answer_health(params)
            if action in ("ok", "back") and self.health_suggestion:
                return self.answer_health({"id": self.health_suggestion["id"],
                                           "choice": "switch" if action == "ok" else "dismiss"})
            if action in ("left", "right", "up", "down") and self.health_suggestion:
                return {"ok": True, "ignored": True}  # the prompt's OK / Back choices take priority over seeking
            if action == "keyboard_input":
                return self.keyboard_input(params)
            if action == "youtube_search":
                query = params.get("query")
                query = " ".join(query.split()) if isinstance(query, str) else ""
                if not 1 <= len(query) <= 200:
                    raise ValueError("Search must be 1-200 characters")
                if self.app != "youtube":
                    raise RuntimeError("YouTube isn't open")
                if not youtube_volume.search(query):
                    raise RuntimeError("Couldn't reach YouTube to search")
                win = None if params.get("live") else window_for("youtube")   # live: each pause while typing
                if win:
                    activate(win)
                return {"ok": True}
            if action == "open_search":
                if self.app == "youtube":
                    # Stay on YouTube: focus VacuumTube and press the YouTube TV search shortcut.
                    # "s" is the common leanback shortcut; nothing in this repo documents a better key.
                    win = window_for("youtube")
                    if win:
                        activate(win)
                    command(["xdotool", "key", "--clearmodifiers", "s"], check=False)
                    return {"ok": True, "target": "youtube"}
                if self.app != "home":
                    self.select("home")
                self._ui_request("search")
                return {"ok": True, "target": "home"}
            if action == "show":
                screen = params.get("screen")
                if screen not in ("home", "movies", "series", "anime"):
                    raise ValueError("Screen must be home, movies, series or anime")
                if self.app != "home" or self.phase == "buffering" or self.buffering or playback()["active"]:
                    return {"ok": True, "ignored": True}
                self._ui_request(screen)
                return {"ok": True}
            if action == "viz_next":
                if not self.visualizer_state()["active"]:
                    return {"ok": True, "ignored": True}
                self._ui_request("viz_next")
                return {"ok": True}
            if action == "youtube_mode":
                return self.set_youtube_mode(params.get("mode"))
            if action == "music_toggle":
                return {"ok": music_cast.toggle(DATA)}
            if action == "music_media":
                cmd = params.get("cmd")
                if cmd not in music_cast.COMMANDS:
                    raise ValueError("Unknown music command")
                extra = {}
                if cmd in ("seek", "set_position"):
                    key = "offset" if cmd == "seek" else "position"
                    value = params.get(key)
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
                        raise ValueError(f"{key} must be a number of seconds")
                    extra[key] = value
                if cmd == "play_pause":
                    ok = music_cast.toggle(DATA)
                else:
                    ok = music_cast.control(DATA, cmd, **extra)
                    if ok is None:
                        raise RuntimeError("Restart the TV app to control cast music from here")
                time.sleep(0.3)                                  # the receiver rewrites music_cast_now.json
                return {"ok": bool(ok), "music_cast": music_cast.now(DATA)}
            if action == "youtube_media":
                cmd = params.get("cmd")
                if cmd not in nowplaying.COMMANDS:
                    raise ValueError("Unknown media command")
                value = None
                if cmd in ("seek", "set_position"):
                    key = "offset" if cmd == "seek" else "position"
                    value = params.get(key)
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
                        raise ValueError(f"{key} must be a number of seconds")
                    value = nowplaying.clamp(value, -3600, 3600) if cmd == "seek" else nowplaying.clamp(value, 0, 86400)
                nowplaying.control(cmd, value)
                self._yt_cache = None
                time.sleep(0.25)  # let the player publish its new state
                return {"youtube_now": self.youtube_now()}
            if action == "sources":
                kind, _, _, _, video_id = media_target(params)
                try:
                    found = [media_streams.parse(s) for s in addons.streams(kind, video_id)]
                except addons.AddonError as exc:
                    raise RuntimeError(media_config.redact(exc)) from None
                cfg = media_config.load()
                ranked, urls = media_streams.rank(found, cfg), []
                chosen = media_streams.best(found, cfg, *self._arabic_wish(params.get("id")),
                                            params.get("quality") if params.get("quality") in QUALITIES else None)
                for src in ranked:   # what "best match" would play, so the list can say so
                    src["pick"] = src is chosen
                metadata = {media_health.identity(s): dict(s) for s in ranked}
                for src in ranked:  # direct links embed the TorBox key: keep them here, hand out an opaque ref
                    url = src.pop("url", None)
                    if url:
                        src["ref"] = len(urls)
                        urls.append(url)
                with self.lock:
                    self.source_refs = {"time": time.monotonic(), "urls": urls}
                    self.source_metadata = metadata
                return {"sources": ranked}
            if action == "torbox_key":
                return self.set_torbox_key(params.get("key"))
            if action == "arabic_login":
                return self.set_arabic_login(params.get("user"), params.get("password"))
            if action == "arabic_remove":
                media_arabic.update_creds(arabp2p=None)
                addons.clear_cache()
                return {"arabic": media_arabic.status_public()}
            if action == "tmdb_key":
                return self.set_tmdb_key(params.get("key"))
            if action == "tmdb_remove":
                media_arabic.update_creds(tmdb_key=None)
                return {"arabic": media_arabic.status_public()}
            if action == "subtitle_key":
                return self.set_subtitle_key(params.get("provider"), params.get("key"))
            if action == "subtitle_key_remove":
                provider = params.get("provider")
                if provider not in media_arabsubs.PROVIDERS:
                    raise ValueError("Unknown subtitle site")
                media_arabic.update_creds(**{provider + "_key": None})
                return {"arabic": media_arabic.status_public()}
            if action == "torbox_remove":
                media_config.remove_key()
                addons.clear_cache()
                return {"configured": False}
            if action == "browse":
                kind, skip = params.get("type"), params.get("skip", 0)
                if kind not in ("movie", "series"):
                    raise ValueError("Type must be movie or series")
                skip = _count(skip, "skip", 0)
                genres = addons.CATALOG_GENRES[kind]
                genre = params.get("genre") or None
                if genre is not None and genre not in genres:
                    raise ValueError("Unknown genre")
                extra = {"genre": genre} if genre else {}
                metas = _addon(addons.catalog, kind, "top", skip=skip, **extra)
                return {"items": [_card(m) for m in metas[:50]], "genres": genres}
            if action == "find":
                query = params.get("query")
                query = query.strip() if isinstance(query, str) else ""
                if not 1 <= len(query) <= 80:
                    raise ValueError("Search must be 1-80 characters")
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    jobs = {k: pool.submit(addons.search, k, query) for k in ("movie", "series")}
                out, failures = {}, []
                for k, job in jobs.items():
                    try:
                        out[k] = [_card(m) for m in job.result()[:50]]
                    except addons.AddonError as exc:
                        out[k] = []
                        failures.append(exc)
                if len(failures) == len(jobs):
                    raise RuntimeError(str(failures[0]))
                return {"movies": out["movie"], "series": out["series"]}
            if action == "title":
                kind, item = params.get("type"), params.get("id")
                if kind not in ("movie", "series"):
                    raise ValueError("Type must be movie or series")
                if not isinstance(item, str) or not MEDIA_ID.match(item):
                    raise ValueError("Invalid title id")
                meta = _addon(addons.meta, kind, item)
                card = _card(dict(meta, id=meta.get("id") or item, type=kind))
                runtime = meta.get("runtime")
                genres = meta.get("genres")
                card.update(background=meta.get("background"), description=meta.get("description"),
                            runtime=runtime if isinstance(runtime, str) else "",
                            genres=genres if isinstance(genres, list) else [],
                            resume=history.resume_position(item) if kind == "movie" else 0)
                if kind == "series":
                    card["seasons"] = _season_list(meta.get("videos"))
                card["arabic"] = {"enabled": media_arabic.enabled(), "choice": media_arabic.choice(item)}
                return card
            if action == "title_language":
                item = params.get("id")
                if not isinstance(item, str) or not MEDIA_ID.match(item):
                    raise ValueError("Invalid title id")
                media_arabic.set_choice(item, params.get("choice"))
                return {"choice": media_arabic.choice(item)}
            if action == "continue":
                items = []
                for entry in history.continue_watching():
                    row = _card(entry)
                    row.update({k: entry[k] for k in ("season", "episode", "position", "duration") if k in entry})
                    items.append(row)
                return {"items": items}
            if action in ("seek", "subtitle", "subdelay", "audio", "set_paused"):
                if not playback()["active"]:
                    raise RuntimeError("This control is available only while MPV is playing")
                if action == "set_paused":
                    paused = params.get("paused")
                    if not isinstance(paused, bool):
                        raise ValueError("Paused must be true or false")
                    mpv("set_property", "pause", paused)
                elif action == "seek":
                    seconds = float(params.get("seconds", 0))
                    if not 0 <= seconds <= 86400:
                        raise ValueError("Invalid position")
                    mpv("set_property", "time-pos", seconds)
                elif action in ("subtitle", "audio"):
                    value = params.get("id")
                    if value != "no" and (isinstance(value, bool) or not isinstance(value, int)):
                        raise ValueError("Invalid track")
                    mpv("set_property", "sid" if action == "subtitle" else "aid", value)
                else:
                    seconds = params.get("seconds")
                    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not -60 <= seconds <= 60:
                        raise ValueError("Invalid subtitle delay")
                    mpv("set_property", "sub-delay", seconds)
                return {"ok": True}
            if action == "skip_segment":
                pos = mpv("get_property", "time-pos") or 0
                with self.lock:
                    seg = self.flow.segment(pos)
                if not seg:
                    raise RuntimeError("Nothing to skip right now")
                self._hide_skip_button()
                mpv("seek", seg["end"], "absolute")
                return {"ok": True}
            if action in ("upnext", "still_watching"):
                choice = params.get("choice")
                options = ("play", "cancel") if action == "upnext" else ("continue", "stop")
                if choice not in options:
                    raise ValueError("Choice must be " + " or ".join(options))
                with self.lock:
                    asked = self.flow.state == ("upnext" if action == "upnext" else "still")
                result = self._prompt_key("ok" if choice in ("play", "continue") else "back") if asked else None
                return result or {"ok": True, "ignored": True}
            player = playback()["active"]
            if player and action in ("ok", "back"):
                handled = self._prompt_key(action)
                if handled is not None:
                    return handled
            if action == "back" and (self.app == "player" or player):
                return self.stop_playback("details")
            if action == "back" and self.app in game_kits.KITS and not self.games.page_wants_back():
                return self.select("home")
            if action == "play" and self.app == "home" and not player:
                raise RuntimeError("Open an app to play video")
            if action in ("play", "left", "right", "up", "down", "ok") and player:
                mapping = {"play": ("cycle", "pause"),
                           "left": ("seek", -10), "right": ("seek", 10),
                           "up": ("seek", 60), "down": ("seek", -60),
                           "ok": ("show-progress",)}
                mpv(*mapping[action])
                return {"ok": True}
            if action == "home":
                if self.app == "player" or player:
                    return self.stop_playback("home")
                return self.select("home")
            tv_browser = apps.is_tv_browser(self.app)
            if tv_browser and action == "menu":
                self._ui_request("browser_menu")
                return {"ok": True}
            if tv_browser and action == "back" and not browser_menu_window():
                self._focus_target()
                command(["xdotool", "key", "--clearmodifiers", browser.SHORTCUTS["back"]])
                return {"ok": True}
            if action == "back":
                action = "Escape"
            keymap = {"left": "Left", "right": "Right", "up": "Up", "down": "Down",
                      "ok": "Return", "menu": "Menu", "play": "space", "enter": "Return", "delete": "BackSpace",
                      "escape": "Escape"}
            if action in keymap or action in ("BackSpace", "Escape"):
                key_name = keymap.get(action, action)
                if action in ("left", "right", "up", "down", "ok") and self.game_state()["active"]:
                    now = time.monotonic()
                    if now - self.last_focus > 2:
                        self._focus_target()
                        self.last_focus = now
                    if hasattr(self, "pointer") and self.pointer.key(key_name):
                        return {"ok": True}
                else:
                    self._focus_target()
                command(["xdotool", "key", "--clearmodifiers", key_name])
                return {"ok": True}
            if action == "type":
                value = params.get("text", "")
                if not isinstance(value, str) or not value or len(value) > 500:
                    raise ValueError("Text must contain 1–500 characters")
                self._focus_target()
                command(["xdotool", "type", "--clearmodifiers", "--delay", "1", "--", value], timeout=10)
                return {"typed": len(value)}
            if action == "move":
                steps = params.get("steps")
                if steps is None:
                    steps = [[params.get("dx", 0), params.get("dy", 0)]]
                if not isinstance(steps, list) or not 0 < len(steps) <= 20:
                    raise ValueError("Pointer steps must be 1–20 pairs")
                clean = []
                for pair in steps:
                    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                        raise ValueError("Each pointer step is [dx, dy]")
                    dx, dy = int(pair[0]), int(pair[1])
                    if max(abs(dx), abs(dy)) > 300:
                        raise ValueError("Pointer movement too large")
                    clean.append((dx, dy))
                now = time.monotonic()
                if now - self.last_focus > 2:
                    self._focus_target()
                    self.last_focus = now
                if not self.pointer.move(clean):
                    for dx, dy in clean:
                        command(["xdotool", "mousemove_relative", "--", str(dx), str(dy)])
                return {"ok": True}
            if action in ("click", "rightclick", "scrollup", "scrolldown"):
                self._focus_target()
                self.last_focus = time.monotonic()
                button = {"click": 1, "rightclick": 3, "scrollup": 4, "scrolldown": 5}[action]
                if not self.pointer.click(button):
                    command(["xdotool", "click", str(button)])
                return {"ok": True}
            raise ValueError("Unknown action")

    def _browser_view(self, win):
        """Cached: /api/state is polled by every phone, and this is a local HTTP call to Brave."""
        at, view = self._browser_cache
        if time.monotonic() - at > 1:
            view = browser.view((win or {}).get("title"))
            self._browser_cache = (time.monotonic(), view)
        return view

    def _front_tab(self, win):
        view = browser.view(win["title"], timeout=2)
        return next((t for t in (view or {}).get("tabs", []) if t["active"]), None)

    def _browser_open(self, url, win):
        """In the tab in front, like an address bar; a new tab if that doesn't work."""
        front = self._front_tab(win)
        try:
            if not front:
                raise OSError("No tab in front")
            browser.navigate(front["id"], url)
        except OSError:
            browser.new_tab(url)

    def _browser_close_tab(self, tab_id, win):
        pages = browser.tabs()
        if tab_id is None:
            tab_id = (self._front_tab(win) or {}).get("id")
        if len(pages) <= 1:         # closing the last tab would quit the browser: start a fresh one first
            browser.new_tab(browser.START_URL)
        browser.close_tab(tab_id)

    def browser_do(self, params):
        """A TV browser menu command: a key press on the browser's window, or a tab through its debugging port."""
        if not apps.is_tv_browser(self.app) or self.phase != "ready":
            raise RuntimeError("Brave isn't open")
        win = window_for(self.app)
        if not win:
            raise RuntimeError("TV window is unavailable; use Recover")
        do = params.get("do")
        try:
            if do == "open":
                self._browser_open(browser.target_url(params.get("text")), win)
            elif do in browser.PAGES:
                browser.new_tab(browser.PAGES[do])
            elif do == "new_tab":
                browser.new_tab(browser.START_URL)
            elif do == "tab":
                browser.activate_tab(params.get("id"))
            elif do == "close_tab":
                self._browser_close_tab(params.get("id"), win)
            elif do == "quit":
                return self.close_app(self.app)
            elif do not in browser.SHORTCUTS:
                raise ValueError("Unknown browser command")
        except (OSError, urllib.error.URLError) as exc:
            raise RuntimeError("Brave isn't answering") from exc
        self._browser_cache = (0.0, None)
        activate(win)
        if do in browser.SHORTCUTS:
            command(["xdotool", "key", "--clearmodifiers", browser.SHORTCUTS[do]])
        return {"ok": True}

    def air_begin(self):
        """The phone's air pointer starts aiming: bring the app in front its keys and clicks, at most every 2 s."""
        with self.action_lock:
            with self.lock:
                self.flow.note_input()
            now = time.monotonic()
            if now - self.last_focus > 2:
                try:
                    self._focus_target()
                except RuntimeError:
                    pass                    # still opening: the pointer moves anyway
                self.last_focus = now

    def _focus_target(self):
        if self.phase != "ready":
            raise RuntimeError("App is still opening")
        menu = browser_menu_window() if apps.is_tv_browser(self.app) else None
        if menu:                                # the menu is over the browser: keys are for the menu
            command(["wmctrl", "-i", "-R", menu["id"]])
            return
        win = window_for(self.app)
        if not win:
            raise RuntimeError("TV window is unavailable; use Recover")
        activate(win)


CONTROL = None
WIFI = wifi.Wifi()
BLUETOOTH = bluetooth.Bluetooth()
MUSIC = music_cast.Supervisor(DATA)       # the cast receiver; Settings can stop, start and restart it


SYSTEM = sysinfo.Sampler()


def running_desktop_apps(sample):
    """The System panel's app list plus the desktop apps that have a window now, so the phone can Close them too."""
    try:
        wins = windows()
        extra = []
        for item in apps.list_apps():
            if item["kind"] != "desktop":
                continue
            mine = [w for w in wins if apps.matches_window(item["id"], w["class"]) and w["title"] != "Nexus TV"]
            if mine:
                extra.append({"key": item["id"], "title": item["name"], "running": True,
                              "pids": [int(w["pid"]) for w in mine if w["pid"].isdigit() and int(w["pid"]) > 1], "memory": 0, "cpu": 0.0})
        return dict(sample, apps=list(sample["apps"]) + extra) if extra else sample
    except Exception:
        return sample
PHONE_MIC = phonemic.PhoneMic()
PHONE_SPEAKER = phonespeaker.PhoneSpeaker()


def tv_name():
    """What the phone app calls this TV: the computer's name, tidied ("zorin-laptop" -> "Zorin laptop")."""
    name = socket.gethostname().split(".")[0].replace("-", " ").replace("_", " ").strip()
    return (name[:1].upper() + name[1:]) if name else "Nexus TV"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        LOG.info(format, *args)

    def respond(self, status, data, *, cookie=None):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if cookie:
            self.send_header("Set-Cookie", f"imactv={cookie}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def _note_presence(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return
        CONTROL.seen(cookie, self.client_address[0])

    def authorised(self, query):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            pass
        return CONTROL.authenticated(cookie, query)

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == "/api/hello":
            # Unauthenticated: the Nexus TV phone app finds TVs on the Wi-Fi with this.
            self.respond(200, {"app": "nexus-tv", "name": tv_name()})
            return
        if parsed.path == "/" and self.app_handoff(parsed.query):
            return
        if parsed.path == "/" and self.authorised(parsed.query):
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie", ""))
            except Exception:
                pass
            if not cookies.get("imactv"):
                token = CONTROL.new_device()
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Set-Cookie", f"imactv={token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict")
                self.end_headers()
                return
        if parsed.path == "/" or parsed.path in ("/app.css", "/app.js", "/keyboard.js", "/media-session.js"):
            name = "index.html" if parsed.path == "/" else parsed.path.lstrip("/")
            path = WEB / name
            payload = path.read_bytes()
            if name == "index.html":
                revision = (WEB / "app.js").stat().st_mtime_ns
                payload = payload.replace(b'src="/app.js"', f'src="/app.js?v={revision:x}"'.encode())
            ctype = "text/html" if name.endswith("html") else "text/css" if name.endswith("css") else "text/javascript"
            self.send_response(200)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if parsed.path == "/api/system":
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            self._note_presence()
            self.respond(200, running_desktop_apps(SYSTEM.sample()))
            return
        if parsed.path == "/api/speaker":
            self.phone_speaker(parsed)
            return
        if parsed.path == "/api/apps":
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            self._note_presence()
            scope = (parse_qs(parsed.query).get("scope") or [""])[0]
            catalogs = {"": apps.list_apps, "home": apps.home_apps,
                        "others": apps.others_apps, "shortcuts": apps.shortcut_candidates}
            if scope not in catalogs:
                self.respond(400, {"error": "Unknown apps scope"})
                return
            self.respond(200, {"apps": catalogs[scope](), "max_favorites": apps.MAX_FAVORITES})
            return
        if parsed.path == "/api/apps/icon":
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            path = apps.icon_file((parse_qs(parsed.query).get("id") or [""])[0])
            try:
                body = Path(path).read_bytes() if path else None
            except OSError:
                body = None
            if not body:
                self.respond(404, {"error": "No icon"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/twitch":
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            query = (parse_qs(parsed.query).get("q") or [""])[0]
            try:
                self.respond(200, {"streams": twitch.find(query) if query.strip() else twitch.top_streams()})
            except twitch.TwitchError as exc:
                self.respond(502, {"error": str(exc)})
            return
        if parsed.path == "/api/state":
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            self._note_presence()
            self.respond(200, CONTROL.shared_status())
            return
        if parsed.path == "/api/text-focus":
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            app = CONTROL.app
            win = window_for(app)
            self.respond(200, {"app": app, "text_focus": CONTROL.text_focus(app, win),
                               "youtube_search": CONTROL.youtube_search_focus(app, win)})
            return
        if parsed.path == "/api/settings":
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            self._note_presence()
            self.respond(200, CONTROL.settings())
            return
        thumb = re.fullmatch(r"/api/bg/thumb/([a-z][a-z0-9-]{1,31})/([A-Za-z0-9._-]{1,80})", parsed.path)
        if thumb:
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            self.bg_thumb(thumb[1], thumb[2])
            return
        if parsed.path.startswith("/api/retro/thumb/"):
            if not self.authorised(parsed.query):
                self.respond(401, {"error": "Pair this phone using the code on the TV"})
                return
            self.bg_thumb("retro", parsed.path.rsplit("/", 1)[1])
            return
        if parsed.path == "/api/pair-status":
            # The code goes only to this PC itself (the TV app, `nexus-tv-pair`) and to paired phones:
            # anyone else who could read it here could pair without seeing the TV.
            paired = self.authorised(parsed.query)
            answer = {"paired": paired}
            if paired or self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                answer["code"] = CONTROL.renew_pairing()
            self.respond(200, answer)
            return
        self.respond(404, {"error": "Not found"})

    def app_handoff(self, query):
        """An Android phone that scanned the TV's QR (/?pair=CODE): open the Nexus TV app if it is
        installed. The page tries the app at once and offers buttons, since Chrome may block an
        automatic app launch; without the app, Chrome continues to this page with web=1."""
        q = parse_qs(query)
        code = (q.get("pair") or q.get("code") or [""])[0]
        host = self.headers.get("Host", "")
        if ("app" in q or "web" in q or not re.fullmatch(r"\d{6}", code)
                or "Android" not in self.headers.get("User-Agent", "")
                or not re.fullmatch(r"[A-Za-z0-9.\-]+(:\d{1,5})?|\[[0-9A-Fa-f:.]+\](:\d{1,5})?", host)):
            return False
        web = f"http://{host}/?pair={code}&web=1"
        intent = (f"intent://pair?host={host}&code={code}#Intent;scheme=nexustv;package=com.nexus.tv;"
                  f"S.browser_fallback_url={quote(web, safe='')};end")
        page = (WEB / "open-app.html").read_text().replace("{{INTENT}}", html.escape(intent)).replace(
            "{{WEB}}", html.escape(web))
        payload = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        return True

    def retro_upload(self, parsed):
        """Raw image bytes in the body (?mode=<library mode>&name=file.jpg, optional &replace=<id>): kept at full
        resolution. /api/retro/upload is the same with mode=retro."""
        if not self.authorised(parsed.query):
            self.respond(401, {"error": "Phone is not paired"})
            return
        self._note_presence()
        size = int(self.headers.get("Content-Length", "0"))
        if size <= 0 or size > backgrounds.MAX_BYTES:
            raise ValueError("Picture must be under %d MB" % (backgrounds.MAX_BYTES // 2**20))
        q = parse_qs(parsed.query)
        name = (q.get("name") or ["background"])[0]
        replace = (q.get("replace") or [None])[0]
        mode_id = "retro" if parsed.path == "/api/retro/upload" else (q.get("mode") or [""])[0]
        mode = CONTROL.modes.get(mode_id)
        if mode is None or mode["kind"] != "library":
            raise ValueError("Choose one of your picture modes")
        tmp_dir = DATA / "retro-incoming"
        tmp_dir.mkdir(mode=0o700, exist_ok=True)
        tmp = tmp_dir / ("%d-%d.upload" % (os.getpid(), threading.get_ident()))
        try:
            left = size
            with open(tmp, "wb") as fh:
                while left > 0:
                    block = self.rfile.read(min(1 << 20, left))
                    if not block:
                        raise ValueError("Upload was cut short")
                    fh.write(block)
                    left -= len(block)
            try:
                with CONTROL.settings_lock:
                    res = CONTROL.modes.library(mode_id).import_file(tmp, name, replace)
            except backgrounds.BackgroundError as exc:
                raise ValueError(str(exc))
        finally:
            tmp.unlink(missing_ok=True)
        self.respond(200, {"ok": True, "result": dict(res, background=CONTROL.background_state())})

    def bg_thumb(self, mode_id, bid):
        path = CONTROL.modes.thumb_path(mode_id, bid)
        if not path:
            self.respond(404, {"error": "Not found"})
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def phone_speaker(self, parsed):
        """Raw s16le stereo 48 kHz of everything the TV plays, chunked, until the phone hangs up."""
        if not self.authorised(parsed.query):
            self.respond(401, {"error": "Phone is not paired"})
            return
        self._note_presence()
        read, stop = PHONE_SPEAKER.start()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.connection.settimeout(10)
            while True:
                data = read()
                if not data:
                    break
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                self.wfile.flush()
        except (OSError, ValueError, BrokenPipeError):
            pass
        finally:
            stop()
        self.close_connection = True

    def phone_mic(self, parsed):
        """Raw s16le PCM from the paired phone, chunked, until it hangs up."""
        if not self.authorised(parsed.query):
            self.respond(401, {"error": "Phone is not paired"})
            return
        query = parse_qs(parsed.query)
        rate = int(query.get("rate", ["48000"])[0])
        channels = int(query.get("channels", ["1"])[0])
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            raise ValueError("Microphone audio must be streamed")
        self._note_presence()
        write, stop = PHONE_MIC.start(rate, channels)
        self.connection.settimeout(10)
        try:
            while True:
                size = int(self.rfile.readline(32).strip().split(b";")[0] or b"0", 16)
                if size == 0:
                    break
                remaining = size
                while remaining:
                    data = self.rfile.read(min(remaining, 65536))
                    if not data:
                        return
                    remaining -= len(data)
                    write(data)
                self.rfile.readline()
                self._note_presence()
        except (OSError, ValueError, BrokenPipeError):
            return
        finally:
            stop()
        self.close_connection = True

    def phone_air(self, parsed):
        """The phone app's air pointer: chunked 5-byte records (type, dx, dy as little-endian int16) until it
        hangs up. The phone does all the gyro work; this only hands each record to XTest."""
        if not self.authorised(parsed.query):
            self.respond(401, {"error": "Phone is not paired"})
            return
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            raise ValueError("Air pointer records must be streamed")
        self._note_presence()
        pointer = CONTROL.pointer
        self.connection.settimeout(45)          # the phone closes after 30 s without aiming
        buf = b""
        try:
            while True:
                size = int(self.rfile.readline(32).strip().split(b";")[0] or b"0", 16)
                if size == 0:
                    break
                if size > 4096:
                    raise ValueError("Air pointer chunk too large")
                data = self.rfile.read(size)
                self.rfile.readline()
                if len(data) < size:
                    return
                buf += data
                usable = len(buf) - len(buf) % AIR_RECORD.size
                steps = []
                for kind, dx, dy in AIR_RECORD.iter_unpack(buf[:usable]):
                    if kind == 0:
                        steps.append((max(-300, min(300, dx)), max(-300, min(300, dy))))
                        continue
                    if steps:
                        pointer.move(steps)
                        steps = []
                    if kind == 1:
                        CONTROL.air_begin()
                        self._note_presence()
                    elif kind in (3, 4):
                        if not pointer.click(1 if kind == 3 else 3):
                            command(["xdotool", "click", "1" if kind == 3 else "3"], check=False)
                if steps and not pointer.move(steps):
                    for dx, dy in steps:
                        command(["xdotool", "mousemove_relative", "--", str(dx), str(dy)], check=False)
                buf = buf[usable:]
        except (OSError, ValueError, BrokenPipeError):
            return
        self.close_connection = True

    def do_POST(self):
        if CONTROL:
            CONTROL.status_changed()        # a command may change the state: no shared /api/state answer from before it
        try:
            self._do_post()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        finally:
            if CONTROL:
                CONTROL.status_changed()

    def _do_post(self):
        parsed = urlsplit(self.path)
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin and origin not in ("http://" + host, "https://" + host):
            self.respond(403, {"error": "Invalid origin"})
            return
        try:
            if parsed.path in ("/api/sharing/upload", "/api/sharing/mirror"):
                if not self.authorised(parsed.query):
                    self.respond(401, {"error": "Phone is not paired"})
                    return
                self.close_connection = True
                self.connection.settimeout(15)
                if parsed.path.endswith("/mirror"):
                    if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
                        raise ValueError("Expected a live stream")
                    CONTROL.sharing.mirror(self)
                    self.respond(200, {"ok": True})
                else:
                    if self.headers.get("Transfer-Encoding"):
                        raise ValueError("Expected a fixed-size file")
                    q = parse_qs(parsed.query)
                    media = CONTROL.sharing.upload(self.rfile, int(self.headers.get("Content-Length", "0")),
                                                   q.get("name", ["Phone media"])[0], q.get("id", [None])[0])
                    self.respond(200, {"ok": True, "result": media})
                return
            if parsed.path in ("/api/retro/upload", "/api/bg/upload"):
                self.retro_upload(parsed)
                return
            if parsed.path == "/api/mic":
                self.phone_mic(parsed)
                return
            if parsed.path == "/api/air":
                self.phone_air(parsed)
                return
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                chunks = []
                total = 0
                while True:
                    line = self.rfile.readline().strip()
                    if not line:
                        break
                    chunk_len = int(line, 16)
                    if chunk_len == 0:
                        self.rfile.readline()
                        break
                    total += chunk_len
                    if total > 4096:
                        raise ValueError("Invalid request size")
                    chunks.append(self.rfile.read(chunk_len))
                    self.rfile.readline()
                raw = b"".join(chunks)
            else:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > 4096:
                    raise ValueError("Invalid request size")
                raw = self.rfile.read(size)
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("Expected an object")
            if parsed.path == "/api/pair-request":
                # Unauthenticated on purpose: the phone isn't paired yet. It only shows the code on the TV.
                if self.authorised(parsed.query):
                    self.respond(200, {"shown": False, "paired": True})
                else:
                    self.respond(200, {"shown": CONTROL.show_pair_code(self.client_address[0])})
                return
            if parsed.path == "/api/pair":
                token = CONTROL.pair(body.get("code", ""), self.client_address[0])
                self.respond(200, {"paired": True}, cookie=token)
                return
            if parsed.path == "/api/commands":
                if not self.authorised(parsed.query):
                    self.respond(401, {"error": "Phone is not paired"})
                    return
                # Log the action only. The journal is a plain text file, and Type
                # carries whatever was typed into the TV search box.
                self._note_presence()
                action = body.get("action")
                LOG.info("Command from %s: %r", self.client_address[0], action)
                result = CONTROL.action(action, body.get("params") or {})
                self.respond(200, {"ok": True, "result": result})
                return
            if parsed.path == "/api/revoke":
                cookie = SimpleCookie()
                cookie.load(self.headers.get("Cookie", ""))
                token = cookie.get("imactv")
                result = CONTROL.revoke(token.value if token else "", body.get("mode"))
                self.respond(200, result)
                return
            self.respond(404, {"error": "Not found"})
        except (ValueError, TypeError) as exc:
            LOG.info("Rejected request: %s", media_config.redact(exc))
            self.respond(400, {"error": media_config.redact(exc)})
        except (BrokenPipeError, ConnectionResetError):
            raise
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            LOG.exception("Command failed")
            self.respond(503, {"error": media_config.redact(exc)[:300]})


def serve():
    global CONTROL
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(_RedactFilter())
    CONTROL = Controller()
    atexit.register(CONTROL.stop_games)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))       # or a plain kill would leave the game servers running
    if not os.environ.get("IMACTV_DATA_DIR"):  # not in tests: let phones through an active firewall (no-op without the helper)
        threading.Thread(target=music_cast.firewall_helper, args=("open",), daemon=True).start()
    CONTROL.sharing.ensure_airplay()
    MUSIC.start()                             # "Nexus Music" in the YouTube Music cast menu, sound only
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    LOG.info("Listening on port %d", PORT)
    server.serve_forever()


if __name__ == "__main__":
    serve()
