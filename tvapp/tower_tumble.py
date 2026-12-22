"""Tower Tumble party game runner for Nexus TV.

Plain Python (no GTK), so the controller and the TV process can both import it.
Reads `tvapp/games/tower-tumble/kit.json`, picks Node (>= minNode, preferring
`~/.local/share/imactv/node`), starts `node server.js` as a child process owned
by the TV app, polls `GET /health`, and builds the fullscreen kiosk browser
command for the host page.
"""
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
import urllib.error
import urllib.request

import deps

LOG = logging.getLogger("imactv.tower_tumble")

GAME_ID = "tower-tumble"
GAME_NAME = "Tower Tumble"
WM_CLASS = "ImacTvTowerTumble"
DEFAULT_PORT = 8090
HEALTH_TIMEOUT = 10.0
STOP_TIMEOUT = 3.0

KIT_DIR = Path(__file__).resolve().parent / "games" / GAME_ID
LOCAL = Path.home() / ".local/share/imactv"
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class KitError(RuntimeError):
    """Raised when the Tower Tumble kit is missing or kit.json is invalid."""


class NodeError(RuntimeError):
    """Raised when no Node.js binary meets the kit's minNode requirement."""


def kit_dir():
    override = os.environ.get("IMACTV_TOWER_TUMBLE_DIR")
    return Path(override) if override else KIT_DIR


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


def load_kit(directory=None):
    """Read and validate kit.json from `directory` (default tvapp/games/tower-tumble)."""
    base = Path(directory) if directory is not None else kit_dir()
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
    if (not isinstance(gid, str) or not gid.strip()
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
        "id": gid.strip(),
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


def pick_node(min_version=(22, 12, 0), local_dir=LOCAL, which=shutil.which, version_fn=node_version):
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
        raise NodeError(f"Tower Tumble needs Node.js {need}+ (found {format_version(found_ver)}); run install.sh")
    raise NodeError(f"Tower Tumble needs Node.js {need}+; run install.sh")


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


def find_browser_cmd(url, data_dir, which=which_browser, flatpak=deps.flatpak_app):
    """Build a fullscreen kiosk Chromium/Brave command for the game host page."""
    browser = find_browser(which, flatpak)
    if not browser:
        raise RuntimeError("No browser installed to display Tower Tumble")
    kind, target = browser
    profile = Path(data_dir) / "games" / "browser-profile"
    start = [target]
    if kind == "flatpak":
        # Its sandbox hides the home folder: let it reach this one profile, nothing else.
        start = ["flatpak", "run", f"--filesystem={profile}", target]
    elif kind == "snap":        # a snap can't open hidden folders, but this one is its own
        profile = Path.home() / "snap" / Path(target).name / "common" / "nexus-tv-tower-tumble"
    _new_profile(profile)
    return [
        *start,
        f"--user-data-dir={profile}",
        "--kiosk",
        f"--app={url}",
        f"--class={WM_CLASS}",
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


def browser_pids(proc=Path("/proc")):
    """The game browser's processes, found by our window class on their command line (Chromium may rewrite that with
    spaces). A Flatpak browser's window names a pid from inside its sandbox, which outside is some other process."""
    ours, found = re.compile(rb"--user-data-dir=.*[\0 ]--class=%s(?:[\0 ]|$)" % WM_CLASS.encode(), re.S), []
    for path in proc.glob("[0-9]*/cmdline"):
        try:
            if ours.search(path.read_bytes()) and path.stat().st_uid == os.getuid():
                found.append(int(path.parent.name))
        except OSError:
            pass
    return found


def wait_health(port, health_path="/health", timeout=HEALTH_TIMEOUT, proc=None, poll=0.15):
    """Wait until GET http://127.0.0.1:<port><health_path> returns JSON {ok: true}."""
    url = f"http://127.0.0.1:{port}{health_path}"
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"Tower Tumble server exited early (code {proc.returncode})")
        try:
            with _opener.open(url, timeout=1.5) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                    if isinstance(data, dict) and data.get("ok") is True:
                        return data
        except (OSError, ValueError, urllib.error.URLError) as exc:
            last_err = exc
        time.sleep(poll)
    raise RuntimeError(f"Tower Tumble server did not become ready ({last_err or 'timeout'})")


class GameRunner:
    """Owns the single Tower Tumble Node child process."""

    def __init__(self, popen=subprocess.Popen, pick_node_fn=pick_node):
        self._lock = threading.Lock()
        self._popen = popen
        self._pick_node = pick_node_fn
        self._proc = None
        self._log_fh = None
        self._kit = None

    def running(self):
        with self._lock:
            return bool(self._proc is not None and self._proc.poll() is None)

    def info(self):
        with self._lock:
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

    def status(self, lan_ip=None):
        """State dict for /api/state['game'], or None when not running."""
        cur = self.info()
        if not cur:
            return None
        ip = lan_ip if lan_ip is not None else detect_lan_ip()
        return {
            "active": True,
            "name": GAME_ID,
            "title": cur["name"],
            "port": cur["port"],
            "join_url": private_join_url(ip, cur["port"], cur["join_path"]),
        }

    def start(self, directory=None, data_dir=None, health_timeout=HEALTH_TIMEOUT):
        """Start the server if not already running; wait for /health; return info dict."""
        existing = self.info()
        if existing:
            return existing

        kit = load_kit(directory)
        node_bin, _ver = self._pick_node(kit["min_node_tuple"])
        data_root = Path(data_dir) if data_dir is not None else Path(
            os.environ.get("IMACTV_DATA_DIR", str(LOCAL))
        )
        log_dir = data_root / "games"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "tower-tumble.log"

        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._kit is not None:
                return {
                    "id": self._kit["id"],
                    "name": self._kit["name"],
                    "version": self._kit["version"],
                    "port": self._kit["port"],
                    "host_url": f"http://127.0.0.1:{self._kit['port']}{self._kit['host']}",
                    "join_path": self._kit["join"],
                    "pid": self._proc.pid,
                }
            log_fh = open(log_path, "ab")
            env = dict(os.environ, PORT=str(kit["port"]))
            try:
                proc = self._popen(
                    [node_bin, *kit["start"]],
                    cwd=str(kit["dir"]),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except Exception:
                log_fh.close()
                raise
            self._proc = proc
            self._log_fh = log_fh
            self._kit = kit

        try:
            wait_health(kit["port"], kit["health"], timeout=health_timeout, proc=proc)
        except Exception:
            self.stop()
            raise

        LOG.info("Tower Tumble %s started on port %d (pid %d)", kit["version"], kit["port"], proc.pid)
        return self.info()

    def stop(self, timeout=STOP_TIMEOUT):
        """Stop the child server: SIGTERM, wait up to `timeout` s, then SIGKILL."""
        with self._lock:
            proc = self._proc
            log_fh = self._log_fh
            self._proc = None
            self._log_fh = None
            self._kit = None

        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGTERM)
                    try:
                        proc.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        LOG.warning("Tower Tumble pid %d did not exit on SIGTERM; sending SIGKILL", proc.pid)
                        proc.kill()
                        proc.wait(timeout=2.0)
            except (OSError, subprocess.SubprocessError):
                pass
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass
