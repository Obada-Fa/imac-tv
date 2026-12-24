"""Runs the party games ("kits") that come with Nexus TV: Tower Tumble and Nexus Play, one at a time.
A game may bring others along (Kit.with_): their servers run beside it, without a window of their own.

Plain Python (no GTK), so the controller and the TV process can both import it.
Reads `tvapp/games/<id>/kit.json`, picks Node (>= minNode, preferring
`~/.local/share/imactv/node`), starts `node server.js` as a child process owned
by the TV app, polls `GET /health`, and builds the fullscreen kiosk browser
command for the host page. A new game is one more entry in KITS and a folder.
"""
from dataclasses import dataclass
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.request

import deps
import music_cast

LOG = logging.getLogger("imactv.game_kits")

HEALTH_TIMEOUT = 10.0
STOP_TIMEOUT = 3.0
COMPANION_RESTARTS = 3      # per start of its game
COMPANION_DELAY = 1.0       # before a restart
COMPANION_POLL = 0.5


@dataclass(frozen=True)
class Kit:
    """What the TV knows about a game before it reads its kit.json."""
    id: str
    name: str
    wm_class: str       # finds its window and its browser's processes
    profile: str        # browser profile in <data>/games: songs, scores and settings of the game live there
    keys: bool = False  # it has menus of its own: Back goes to the page during a game, and the phone remote shows arrows
    with_: tuple = ()   # games whose servers run while this one is on (its page shows them in a frame)


KITS = {kit.id: kit for kit in (
    Kit("tower-tumble", "Tower Tumble", "ImacTvTowerTumble", "browser-profile"),
    Kit("nexus-play", "Nexus Play", "ImacTvNexusPlay", "nexus-play-profile", keys=True, with_=("tower-tumble",)),
)}
GAMES_DIR = Path(__file__).resolve().parent / "games"
LOCAL = Path.home() / ".local/share/imactv"
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class KitError(RuntimeError):
    """Raised when a game's kit is missing or its kit.json is invalid."""


class NodeError(RuntimeError):
    """Raised when no Node.js binary meets the kit's minNode requirement."""


def kit_dir(game_id):
    override = os.environ.get("IMACTV_%s_DIR" % game_id.upper().replace("-", "_"))
    return Path(override) if override else GAMES_DIR / game_id


def parse_version(text):
    """Parse '22.12.0' or 'v22.12.0' -> (22, 12, 0), else None."""
    if not isinstance(text, str):
        return None
    m = _VERSION_RE.match(text.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def format_version(ver):
    return "%d.%d.%d" % ver


def _is_rel_safe(entry):
    if not isinstance(entry, str) or not entry.strip():
        return False
    p = Path(entry)
    return not p.is_absolute() and ".." not in p.parts


def _is_url_path(value):
    return isinstance(value, str) and value.startswith("/") and not value.startswith("//") and " " not in value


def load_kit(game_id, directory=None):
    """Read and validate the kit.json of a game from `directory` (default tvapp/games/<game_id>)."""
    base = Path(directory) if directory is not None else kit_dir(game_id)
    manifest = base / "kit.json"
    if not manifest.is_file():
        raise KitError("Game not installed, run Update")
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise KitError("Game not installed, run Update") from exc
    if not isinstance(raw, dict):
        raise KitError("Game not installed, run Update")

    gid = raw.get("id")
    name = raw.get("name")
    version = raw.get("version")
    min_node_raw = raw.get("minNode")
    start = raw.get("start")
    port = raw.get("port")
    health = raw.get("health")
    host = raw.get("host")
    join = raw.get("join")

    min_node = parse_version(min_node_raw)
    if (gid != game_id
            or not isinstance(name, str) or not name.strip()
            or not isinstance(version, str) or not version.strip()
            or min_node is None
            or not isinstance(start, list) or not start or not all(_is_rel_safe(s) for s in start)
            or isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535)
            or not _is_url_path(health) or not _is_url_path(host) or not _is_url_path(join)):
        raise KitError("Game not installed, run Update")

    entry = (base / start[0]).resolve()
    try:
        entry.relative_to(base.resolve())
    except ValueError as exc:
        raise KitError("Game not installed, run Update") from exc
    if not entry.is_file():
        raise KitError("Game not installed, run Update")

    return {
        "id": gid,
        "name": name.strip(),
        "version": version.strip(),
        "minNode": min_node_raw.strip(),
        "min_node_tuple": min_node,
        "start": list(start),
        "port": port,
        "health": health,
        "host": host,
        "join": join,
        "dir": base.resolve(),
    }


def node_version(binary):
    """(major, minor, patch) of a Node.js binary, or (0, 0, 0) when it doesn't run."""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30).stdout
        parsed = parse_version(out)
        return parsed if parsed is not None else (0, 0, 0)
    except (OSError, subprocess.SubprocessError):
        return (0, 0, 0)


def pick_node(min_version=(22, 12, 0), local_dir=LOCAL, which=shutil.which, version_fn=node_version, name="The game"):
    """Prefer ~/.local/share/imactv/node/bin/node, else system node; require >= min_version."""
    local_node = Path(local_dir) / "node" / "bin" / "node"
    candidates = []
    if local_node.is_file():
        candidates.append(str(local_node))
    sys_node = which("node")
    if sys_node and sys_node not in candidates:
        candidates.append(sys_node)

    found_ver = None
    for cand in candidates:
        ver = version_fn(cand)
        if ver >= min_version:
            return cand, ver
        if ver > (0, 0, 0) and (found_ver is None or ver > found_ver):
            found_ver = ver

    need = format_version(min_version)
    if found_ver is not None:
        raise NodeError(f"{name} needs Node.js {need}+ (found {format_version(found_ver)}); run install.sh")
    raise NodeError(f"{name} needs Node.js {need}+; run install.sh")


def is_private_lan_ip(ip):
    """True only for RFC1918 / private IPv4 addresses (never public, loopback, or link-local)."""
    if not isinstance(ip, str) or not ip.strip():
        return False
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False
    return addr.version == 4 and addr.is_private and not addr.is_loopback and not addr.is_link_local


def private_join_url(ip, port, join_path="/"):
    """Build http://<lan-ip>:<port><join_path> only for a private LAN IPv4 address."""
    if not is_private_lan_ip(ip):
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return None
    path = join_path if _is_url_path(join_path) else "/"
    return f"http://{ip.strip()}:{port}{path}"


def detect_lan_ip():
    """Return this TV's active private IPv4 address, or None."""
    try:
        out = subprocess.check_output(["ip", "route", "get", "1.1.1.1"], text=True, timeout=1)
        m = re.search(r"src\s+([0-9\.]+)", out)
        if m and is_private_lan_ip(m.group(1)):
            return m.group(1)
    except Exception:
        pass
    try:
        for ip in subprocess.check_output(["hostname", "-I"], text=True, timeout=1).split():
            if is_private_lan_ip(ip) and not ip.startswith(("172.17.", "172.18.")):
                return ip
    except Exception:
        pass
    return None


def which_browser(name):
    """shutil.which, plus ~/.local/bin: a browser installed for one user lives there, but the systemd user
    service that starts the game doesn't have that folder on its PATH."""
    return shutil.which(name) or shutil.which(name, path=str(Path.home() / ".local/bin"))


NATIVE_BROWSERS = ("brave-browser", "brave-browser-stable", "brave", "chromium", "chromium-browser", "google-chrome")
FLATPAK_BROWSERS = (deps.BRAVE, "org.chromium.Chromium", "com.google.Chrome")


def find_browser(which=which_browser, flatpak=deps.flatpak_app):
    """("native", path), ("flatpak", app id) or ("snap", path) of the browser to show the game in, or None."""
    found = [path for path in map(which, NATIVE_BROWSERS) if path]
    for path in found:
        if "/snap/" not in path:
            return "native", path
    for app_id in FLATPAK_BROWSERS:
        if flatpak(app_id):
            return "flatpak", app_id
    return ("snap", found[0]) if found else None


def find_browser_cmd(game_id, url, data_dir, which=which_browser, flatpak=deps.flatpak_app):
    """Build a fullscreen kiosk Chromium/Brave command for the game host page."""
    game = KITS[game_id]
    browser = find_browser(which, flatpak)
    if not browser:
        raise RuntimeError(f"No browser installed to display {game.name}")
    kind, target = browser
    profile = Path(data_dir) / "games" / game.profile
    start = [target]
    if kind == "flatpak":
        # Its sandbox hides the home folder: let it reach this one profile, nothing else.
        start = ["flatpak", "run", f"--filesystem={profile}", target]
    elif kind == "snap":        # a snap can't open hidden folders, but this one is its own
        profile = Path.home() / "snap" / Path(target).name / "common" / f"nexus-tv-{game.id}"
    _new_profile(profile)
    return [
        *start,
        f"--user-data-dir={profile}",
        "--kiosk",
        f"--app={url}",
        f"--class={game.wm_class}",
        "--no-first-run",
        "--no-default-browser-check",
        "--hide-crash-restore-bubble",
        "--autoplay-policy=no-user-gesture-required",
        # Own throwaway profile with nothing personal: skip the GNOME login keyring, which is locked
        # under auto-login and would pop an unlock dialog the phone remote can't type into.
        "--password-store=basic",
    ]


def _new_profile(profile):
    """Answer Brave's analytics question (no) before its first start: its bar would lie over the game, out of the
    phone remote's reach. Other browsers ignore it; a profile that exists is left alone."""
    try:
        if not (profile / "Local State").exists():
            profile.mkdir(parents=True, exist_ok=True)
            (profile / "Local State").write_text('{"brave": {"p3a": {"enabled": false, "notice_acknowledged": true}}}')
    except OSError as exc:
        LOG.warning("Could not prepare the browser profile: %s", exc)


def browser_pids(game_id, proc=Path("/proc")):
    """The game browser's processes, found by our window class on their command line (Chromium may rewrite that with
    spaces). A Flatpak browser's window names a pid from inside its sandbox, which outside is some other process."""
    ours, found = re.compile(rb"--user-data-dir=.*[\0 ]--class=%s(?:[\0 ]|$)" % KITS[game_id].wm_class.encode(), re.S), []
    for path in proc.glob("[0-9]*/cmdline"):
        try:
            if ours.search(path.read_bytes()) and path.stat().st_uid == os.getuid():
                found.append(int(path.parent.name))
        except OSError:
            pass
    return found


def read_health(port, health_path="/health", timeout=1.5):
    """The JSON object a game's server answers with, or None when it isn't a proper answer. Raises OSError when there is none."""
    with _opener.open(f"http://127.0.0.1:{port}{health_path}", timeout=timeout) as resp:
        data = json.loads(resp.read(65536).decode("utf-8", "replace")) if resp.status == 200 else None
        return data if isinstance(data, dict) else None


def firewall_may_block(port, etc="/etc", helper=music_cast.FIREWALL_HELPER):
    """True when ufw is on and the installed firewall helper is from before this game's port. An update can't replace
    that helper: it is root's, and ./install.sh asks for the password."""
    if music_cast.firewall(etc) != "ufw":
        return False
    try:
        return not re.search(r'^TCP="[^"]*\b%d\b' % port, Path(helper).read_text(encoding="utf-8"), re.M)
    except (OSError, ValueError):
        return True


def wait_health(port, health_path="/health", timeout=HEALTH_TIMEOUT, proc=None, poll=0.15, name="The game"):
    """Wait until GET http://127.0.0.1:<port><health_path> returns JSON {ok: true}."""
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"{name}: its server exited early (code {proc.returncode})")
        try:
            data = read_health(port, health_path)
            if data and data.get("ok") is True:
                return data
        except (OSError, ValueError) as exc:
            last_err = exc
        time.sleep(poll)
    raise RuntimeError(f"{name}: its server did not become ready ({last_err or 'timeout'})")


def _end(children, timeout=STOP_TIMEOUT):
    """Stop (process, log file) pairs: SIGTERM to all, wait up to `timeout` s for each, then SIGKILL."""
    for proc, _log in children:
        try:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
        except OSError:
            pass
    for proc, log_fh in children:
        try:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                LOG.warning("Game server pid %d did not exit on SIGTERM; sending SIGKILL", proc.pid)
                proc.kill()
                proc.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            log_fh.close()
        except OSError:
            pass


class _Session:
    """The companion servers of one start of a game."""

    def __init__(self):
        self.over = threading.Event()
        self.children = {}      # game id -> (process, log file)


class GameRunner:
    """Owns the Node child process of the game that is on, and those of the games that come with it."""

    def __init__(self, popen=subprocess.Popen, pick_node_fn=pick_node):
        self._lock = threading.Lock()
        self._popen = popen
        self._pick_node = pick_node_fn
        self._proc = None
        self._log_fh = None
        self._kit = None
        self._blocked = False
        self._session = None
        self._closed = False

    def _spawn(self, node_bin, kit, log_dir):
        """Start a kit's server; its output is appended to <log_dir>/<id>.log."""
        log_fh = open(log_dir / f"{kit['id']}.log", "ab")
        try:
            proc = self._popen(
                [node_bin, *kit["start"]],
                cwd=str(kit["dir"]),
                env=dict(os.environ, PORT=str(kit["port"])),
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            log_fh.close()
            raise
        return proc, log_fh

    def _keep_companion(self, session, kit, main, log_dir):
        """Thread of one companion: start its server, start it again a few times when it dies, and end it when the
        game's own server is gone. Whatever goes wrong is only logged: the game goes on without it."""
        gid, name = kit["id"], kit["name"]
        try:
            node_bin, _ver = self._pick_node(kit["min_node_tuple"], name=name)
            for attempt in range(1 + COMPANION_RESTARTS):
                if attempt and session.over.wait(COMPANION_DELAY):
                    return
                with self._lock:    # stop() takes this lock, so it either sees this process or we see that it ran
                    if session.over.is_set() or main.poll() is not None:
                        return
                    proc, log_fh = session.children[gid] = self._spawn(node_bin, kit, log_dir)
                LOG.info("%s %s starting on port %d (pid %d)", name, kit["version"], kit["port"], proc.pid)
                while proc.poll() is None:
                    if session.over.wait(COMPANION_POLL):
                        return
                    if main.poll() is not None:
                        self._end_session(session)
                        return
                with self._lock:
                    if session.children.pop(gid, None) is None:     # stop() has it
                        return
                log_fh.close()
                LOG.warning("%s: its server exited (code %s), see games/%s.log", name, proc.returncode, gid)
            LOG.warning("%s: giving up after %d restarts", name, COMPANION_RESTARTS)
        except Exception as exc:
            LOG.warning("%s did not start: %s", name, exc)

    def _end_session(self, session, timeout=STOP_TIMEOUT):
        with self._lock:
            session.over.set()
            children, session.children = list(session.children.values()), {}
        _end(children, timeout)

    def _info(self):
        """info(), with the lock held."""
        if self._proc is None or self._proc.poll() is not None or self._kit is None:
            return None
        kit = self._kit
        return {
            "id": kit["id"],
            "name": kit["name"],
            "version": kit["version"],
            "port": kit["port"],
            "host_url": f"http://127.0.0.1:{kit['port']}{kit['host']}",
            "join_path": kit["join"],
            "pid": self._proc.pid,
        }

    def info(self):
        with self._lock:
            return self._info()

    def running(self, game_id=None):
        """Is this game's server up? Without an id: any game's."""
        cur = self.info()
        return bool(cur and game_id in (None, cur["id"]))

    def status(self, lan_ip=None):
        """State dict for /api/state['game'], or None when not running."""
        cur = self.info()
        if not cur:
            return None
        ip = lan_ip if lan_ip is not None else detect_lan_ip()
        return {
            "active": True,
            "name": cur["id"],
            "title": cur["name"],
            "port": cur["port"],
            "join_url": private_join_url(ip, cur["port"], cur["join_path"]),
            "keys": KITS[cur["id"]].keys,
            "firewall": self._blocked,
        }

    def page_wants_back(self):
        """Back belongs to the game's page (its pause menu) while a game is on there; in its main menu Back leaves it."""
        with self._lock:
            kit = self._kit if self._info() else None
        if not kit or not KITS[kit["id"]].keys:
            return False
        try:
            return (read_health(kit["port"], kit["health"], timeout=0.7) or {}).get("playing") is True
        except (OSError, ValueError):
            return False

    def start(self, game_id, directory=None, data_dir=None, health_timeout=HEALTH_TIMEOUT):
        """Start the game's server if it isn't running (another game's stops first); wait for /health; return info dict."""
        existing = self.info()
        if existing and existing["id"] == game_id:
            return existing
        name = KITS[game_id].name
        kit = load_kit(game_id, directory)
        node_bin, _ver = self._pick_node(kit["min_node_tuple"], name=name)
        companions = []
        for other in KITS[game_id].with_:
            try:
                companions.append(load_kit(other))
            except Exception as exc:
                LOG.warning("%s starts without %s: %s", name, KITS[other].name, exc)
        self.stop()
        data_root = Path(data_dir) if data_dir is not None else Path(
            os.environ.get("IMACTV_DATA_DIR", str(LOCAL))
        )
        log_dir = data_root / "games"
        log_dir.mkdir(parents=True, exist_ok=True)

        with self._lock:
            existing = self._info()
            if existing:
                if existing["id"] == game_id:
                    return existing
                raise RuntimeError(f"{existing['name']} is starting; try again")
            if self._closed:
                raise RuntimeError("Nexus TV is closing")
            proc, self._log_fh = self._spawn(node_bin, kit, log_dir)
            self._proc = proc
            self._kit = kit
            self._blocked = any(firewall_may_block(k["port"]) for k in (kit, *companions))
            session = self._session = _Session()

        for other in companions:    # beside the health check below: they never hold the game up
            threading.Thread(target=self._keep_companion, args=(session, other, proc, log_dir), daemon=True).start()

        try:
            wait_health(kit["port"], kit["health"], timeout=health_timeout, proc=proc, name=name)
        except Exception:
            self.stop(game_id)
            raise

        LOG.info("%s %s started on port %d (pid %d)", name, kit["version"], kit["port"], proc.pid)
        return self.info()

    def stop(self, game_id=None, timeout=STOP_TIMEOUT):
        """Stop the child servers: SIGTERM, wait up to `timeout` s, then SIGKILL. With an id: only if that game is on."""
        with self._lock:
            if game_id is not None and self._kit is not None and self._kit["id"] != game_id:
                return
            children = [(self._proc, self._log_fh)] if self._proc is not None else []
            if self._session is not None:
                self._session.over.set()
                children += self._session.children.values()
                self._session.children = {}
            self._proc = self._log_fh = self._kit = self._session = None
        _end(children, timeout)

    def close(self):
        """The TV app ends: stop everything and start nothing more."""
        with self._lock:
            self._closed = True
        self.stop()
