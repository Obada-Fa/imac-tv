"""What Nexus TV needs on the PC, what is missing, and how to get it: the one list for Install, Update and the tests.

`MANIFEST` is the only place programs, packages and libraries are named; tests/test_deps.py fails when the code starts
using one that isn't here. install.sh asks it for the apt packages and runs it in the terminal. The TV's server
(`Keeper`) runs it detached with systemd-run: a minute after every start (so also after every update, whichever updater
version installed it), then once a day.

What can be installed without a password is installed (Flathub apps with `flatpak --user`, the rest by
scripts/install-*.sh); the background run never uses sudo. For the rest the state file carries one command for the
user to run. Everything is staged and swapped in, so a failed or interrupted download leaves what was there.

Standard library only: it has to run on a PC that is missing everything else."""
import argparse
from collections import namedtuple
import contextlib
import ctypes
import fcntl
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time

LOG = logging.getLogger("imactv.deps")
BASE = Path(__file__).resolve().parent
SCRIPTS = BASE.parent / "scripts"
UNIT = "imactv-deps"
STATE = "deps.json"
# Look where the TV's service looks: a terminal's PATH (nvm, ~/.local/bin) would find things the TV can't.
SERVICE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
SYSTEM_FLATPAK = Path("/var/lib/flatpak")
DAY = 24 * 3600
REFRESH = 3 * DAY           # how often what we installed ourselves is updated
FIX_TIMEOUT = 2.5 * 3600    # a browser over slow Wi-Fi
BRAVE = "com.brave.Browser"
VACUUMTUBE = "rocks.shy.VacuumTube"
FLATHUB = "https://dl.flathub.org/repo/flathub.flatpakrepo"

# programs: all needed, "a|b" = either. gi: (namespace, version). python: modules. libs: what ctypes loads.
# apt: the packages that bring them. optional: not in every distro release, so asked for only where apt has it.
# quiet: never reported. fix: installs it without a password; mb: free space that takes. probe: see `probes`.
Dep = namedtuple("Dep", "id name feature apt programs gi python libs optional quiet fix mb probe",
                 defaults=((), (), (), (), (), False, False, None, 0, None))

MANIFEST = (
    Dep("base", "System tools", "The TV app",
        apt=("python3", "bash", "sudo", "systemd", "coreutils", "procps", "iproute2", "hostname", "libglib2.0-bin", "fontconfig"),
        programs=("/usr/bin/python3", "bash", "sudo", "systemd-run", "systemctl", "nice", "stdbuf", "pgrep", "ip", "hostname",
                  "gsettings", "fc-list")),
    Dep("git", "Git", "App updates", apt=("git",), programs=("git",)),
    Dep("curl", "curl, unzip and xz", "Installing the other parts", apt=("curl", "unzip", "xz-utils"),
        programs=("curl", "unzip", "xz")),
    Dep("gtk", "GTK for Python", "The TV screen",
        apt=("python3-gi", "python3-gi-cairo", "python3-cairo", "gir1.2-gtk-3.0", "gir1.2-gdkpixbuf-2.0", "gir1.2-pango-1.0"),
        gi=(("Gtk", "3.0"), ("Gdk", "3.0"), ("GdkX11", "3.0"), ("GdkPixbuf", "2.0"), ("Pango", "1.0"), ("PangoCairo", "1.0"),
            ("Gio", "2.0")), python=("gi", "cairo")),
    Dep("atspi", "Accessibility bridge", "The phone keyboard in other apps", apt=("gir1.2-atspi-2.0",), gi=(("Atspi", "2.0"),)),
    Dep("qrcode", "QR codes for Python", "The pairing QR code", apt=("python3-qrcode", "python3-pil"), python=("qrcode", "PIL")),
    Dep("windows", "Window tools", "Switching apps and the phone remote",
        apt=("wmctrl", "xdotool", "x11-utils", "x11-xserver-utils", "libx11-6", "libxtst6", "libxfixes3"),
        programs=("wmctrl", "xdotool", "xprop", "xdpyinfo", "xrandr", "xset"),
        libs=("libX11.so.6", "libXtst.so.6", "libXfixes.so.3")),
    Dep("audio", "PulseAudio tools", "Volume and sound outputs", apt=("pulseaudio-utils",),
        programs=("pactl", "pacat", "parec|pw-record")),
    Dep("network", "NetworkManager", "Settings → Network", apt=("network-manager",), programs=("nmcli",)),
    Dep("rfkill", "rfkill", "Switching Bluetooth on", apt=("rfkill",), programs=("rfkill",)),
    Dep("mpv", "mpv and ffmpeg", "Movies, series and music", apt=("mpv", "ffmpeg"), programs=("mpv", "ffprobe")),
    Dep("flatpak", "Flatpak", "YouTube and the browser for the party games", apt=("flatpak",), programs=("flatpak",)),
    Dep("heif", "HEIF converter", "iPhone photos", apt=("libheif-examples",), programs=("heif-convert|heif-dec",), optional=True),
    Dep("heif-plugin", "HEIF decoder", "iPhone photos", apt=("libheif-plugin-libde265",), optional=True, quiet=True),
    Dep("airplay", "UxPlay", "AirPlay from an iPhone or Mac", apt=("uxplay",), programs=("uxplay",), optional=True),
    Dep("avahi", "Avahi", "Finding the TV from an iPhone", apt=("avahi-daemon",)),
    Dep("gstreamer", "GStreamer", "Mirroring a phone",
        apt=("gstreamer1.0-tools", "gir1.2-gstreamer-1.0", "gstreamer1.0-plugins-base", "gstreamer1.0-plugins-good",
             "gstreamer1.0-plugins-bad", "gstreamer1.0-libav"), programs=("gst-inspect-1.0",), gi=(("Gst", "1.0"),)),
    Dep("notify", "Desktop notices", "Notices on the PC's desktop", apt=("libnotify-bin",), quiet=True),
    Dep("arabic-font", "Noto fonts", "Arabic text", apt=("fonts-noto-core",), optional=True),
    Dep("noto-ui", "Noto interface fonts", "Arabic text", apt=("fonts-noto-ui-core",), optional=True, quiet=True),
    Dep("inter", "Inter font", "The TV's own lettering", apt=("fonts-inter",), optional=True, probe="inter_font",
        fix="install-inter.sh", mb=200),
    # On PCs that don't have them the code goes without: named here because it asks for them.
    Dep("gnome", "GNOME extensions tool", "Hiding GNOME's panels", programs=("gnome-extensions",), quiet=True),
    Dep("apt", "Package tools", "Naming missing packages", programs=("dpkg-query", "apt-cache"), quiet=True),
    Dep("discord", "Discord", "The Discord tile", programs=("discord",), quiet=True),

    Dep("node", "Node.js", "The party games and music casting", programs=("node",), probe="node", fix="install-music-cast.sh", mb=500),
    Dep("yt-dlp", "yt-dlp", "Music casting", programs=("yt-dlp",), probe="ytdlp", fix="install-music-cast.sh", mb=200),
    Dep("music", "Music receiver", "Music casting", probe="music", fix="install-music-cast.sh", mb=300),
    Dep("streamlink", "Streamlink", "Twitch", programs=("streamlink",), probe="streamlink", fix="install-streamlink.sh", mb=400),
    Dep("engine", "Streaming engine", "Movies and series", probe="engine", fix="install-engine.sh", mb=700),
    Dep("vacuumtube", "VacuumTube", "YouTube", programs=("vacuumtube|VacuumTube",), probe="vacuumtube",
        fix="flatpak:" + VACUUMTUBE, mb=2500),
    Dep("browser", "Brave browser", "Tower Tumble and Nexus Play", probe="browser", fix="flatpak:" + BRAVE, mb=3000),
)
BY_ID = {d.id: d for d in MANIFEST}


def data_dir():
    return Path(os.environ.get("IMACTV_DATA_DIR") or Path.home() / ".local/share/imactv")


def local_dir():
    return Path.home() / ".local/share/imactv"


def which(name):
    return shutil.which(name, path=SERVICE_PATH)


def flatpak_app(app_id):
    """"user" or "system" when this Flatpak app is installed, else None. Reads the exports: no process."""
    if which("flatpak"):
        for kind, root in (("user", Path.home() / ".local/share/flatpak"), ("system", SYSTEM_FLATPAK)):
            if (root / "exports/bin" / app_id).exists():
                return kind
    return None


# ---- probes: whether a dependency works for the TV

def _have_font(pattern):
    try:
        out = subprocess.run(["fc-list", pattern, "family"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return True         # no fontconfig: "base" says so
    return bool(out.strip())


def _have_node():
    import game_kits
    try:
        game_kits.pick_node(node_minimum(), local_dir=local_dir(), which=which)
        return True
    except game_kits.NodeError:
        return False


def node_minimum():
    import game_kits
    needed = [(20, 10, 0)]
    for game_id in game_kits.KITS:
        try:
            needed.append(game_kits.load_kit(game_id)["min_node_tuple"])
        except game_kits.KitError:
            pass
    return max(needed)


def _have_ytdlp():
    return any(os.access(p, os.X_OK) for p in (local_dir() / "bin/yt-dlp", Path.home() / ".local/bin/yt-dlp")) or bool(which("yt-dlp"))


def _have_music(folder=None):
    """The receiver's packages are there in the versions package-lock.json asks for."""
    folder = Path(folder or BASE / "music_cast")

    def versions(path):
        packages = json.loads(path.read_text())["packages"]
        return {k: v.get("version") for k, v in packages.items() if k and not v.get("dev") and not v.get("optional")}
    try:
        return versions(folder / "package-lock.json").items() <= versions(folder / "node_modules/.package-lock.json").items()
    except (OSError, ValueError, KeyError, AttributeError):
        return not (folder / "package-lock.json").is_file()


def _have_streamlink():
    binary = shutil.which("streamlink", path=str(Path.home() / ".local/bin")) or which("streamlink")    # as twitch.py does
    if not binary:
        return False
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60).stdout
        return int(out.split()[1].split(".")[0]) >= 6       # older ones don't filter Twitch's ads
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return False


def _have_engine():
    """Ours, or a Stremio server of the user's own: a second one would fight it for the port, so any sign counts."""
    home = Path.home()
    if any(p.exists() for p in (home / ".config/systemd/user/imactv-engine.service", Path("/usr/share/stremio-service"))):
        return True
    if any(flatpak_app(a) for a in ("com.stremio.Service", "com.stremio.Stremio")):
        return True
    try:
        url = json.loads((data_dir() / "media.json").read_text()).get("engine")
        if url and "127.0.0.1:11470" not in url:
            return True
    except (OSError, ValueError, AttributeError):
        pass
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", 11470), timeout=1):
        return True
    return False


def _have_vacuumtube():
    return bool(which("vacuumtube") or which("VacuumTube") or os.access("/opt/VacuumTube/vacuumtube", os.X_OK)
                or flatpak_app(VACUUMTUBE))


def _have_browser():
    import game_kits
    return game_kits.find_browser(which=lambda n: which(n) or shutil.which(n, path=str(Path.home() / ".local/bin")),
                                  flatpak=flatpak_app) is not None


PROBES = {"inter_font": lambda: _have_font("Inter") or _have_font("Inter Variable"),
          "node": _have_node, "ytdlp": _have_ytdlp, "music": _have_music, "streamlink": _have_streamlink,
          "engine": _have_engine, "vacuumtube": _have_vacuumtube, "browser": _have_browser}


def _have_gi(namespace, version):
    try:
        import gi
        gi.require_version(namespace, version)
        return True
    except (ImportError, ValueError):
        return False


def _have_lib(name):
    try:
        ctypes.CDLL(name)
        return True
    except OSError:
        return False


def works(dep):
    """Whether what the code uses is there; None when only the package list can tell."""
    if dep.probe:
        return PROBES[dep.probe]()
    if not (dep.programs or dep.gi or dep.python or dep.libs):
        return None
    return (all(any(which(n) for n in names.split("|")) for names in dep.programs)
            and all(importlib.util.find_spec(m) for m in dep.python)
            and all(_have_gi(*g) for g in dep.gi) and all(_have_lib(n) for n in dep.libs))


def apt_missing(names):
    """The packages of `names` dpkg doesn't have; none on a PC without dpkg."""
    if not names or not which("dpkg-query"):
        return []
    out = subprocess.run(["dpkg-query", "-W", "-f", "${Package} ${db:Status-Status}\n", *names],
                         capture_output=True, text=True, timeout=60).stdout
    have = {line.split()[0] for line in out.splitlines() if line.endswith(" installed")}
    return [n for n in names if n not in have]


def apt_available(names):
    """The packages of `names` this distro release has."""
    if not names or not which("apt-cache"):
        return []
    out = subprocess.run(["apt-cache", "policy", *names], capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, LC_ALL="C")).stdout
    found, name = set(), None
    for line in out.splitlines():
        if line and not line.startswith(" "):
            name = line.rstrip(":")
        elif line.strip().startswith("Candidate:") and "(none)" not in line:
            found.add(name)
    return [n for n in names if n in found]


def check(skip=()):
    """[(dep, its missing apt packages)] for everything that isn't there. Starts no download."""
    status = [(dep, works(dep)) for dep in MANIFEST if dep.id not in skip]
    suspects = [dep for dep, ok in status if not ok]
    gone = set(apt_missing(sorted({p for dep in suspects for p in dep.apt})))
    out = []
    for dep in suspects:
        packages = [p for p in dep.apt if p in gone]
        if packages or dep.fix:
            out.append((dep, packages))
    return out


def apt_wanted(available=False):
    """What install.sh asks apt for."""
    missing = check()
    names = [p for _dep, packages in missing for p in packages]
    if available:
        maybe = [p for dep, packages in missing if dep.optional for p in packages]
        here = set(apt_available(maybe))
        names = [p for p in names if p not in maybe or p in here]
    return list(dict.fromkeys(names))


# ---- state

def read_state(data=None):
    try:
        raw = json.loads((Path(data or data_dir()) / STATE).read_text())
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state, data=None):
    path = Path(data or data_dir()) / STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.%d.tmp" % (STATE, os.getpid()))
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    os.replace(tmp, path)


@contextlib.contextmanager
def locked(data=None, wait=0.0):
    """Yields whether this run is the only one. The lock goes with the process, however it ends."""
    folder = Path(data or data_dir())
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "deps.lock", "a") as fh:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.1)
        yield True


# ---- fixes

def _run(argv, env):
    """Run one installer step in its own process group, so a timeout takes its downloads down too."""
    LOG.info("Running %s", " ".join(argv))
    # stderr joins our own output: the terminal, or deps.log.
    proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        return proc.wait(timeout=FIX_TIMEOUT) == 0
    except BaseException as exc:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        if isinstance(exc, subprocess.TimeoutExpired):
            return False
        raise


def fix(dep, env):
    """Install one dependency for this user only. Whether it worked is the probe's to say, not the exit code's."""
    if dep.fix.startswith("flatpak:"):
        # Flatpak checks every download against Flathub's signing key (which comes with the remote, over HTTPS),
        # resumes an interrupted one, and makes an app visible only once all of it is there.
        _run(["flatpak", "remote-add", "--user", "--if-not-exists", "flathub", FLATHUB], env)
        _run(["flatpak", "install", "--user", "--noninteractive", "-y", "flathub", dep.fix.split(":", 1)[1]], env)
    else:
        _run(["bash", str(SCRIPTS / dep.fix)], env)


def refresh(state, env):
    """Keep what this module installed current (security updates for the browser); never the user's own copies."""
    if time.time() - state.get("refreshed_at", 0) < REFRESH:
        return
    apps = [a for a in state.get("ours", []) if flatpak_app(a) == "user"]
    if apps:
        _run(["flatpak", "update", "--user", "--noninteractive", "-y", *apps], env)
    ytdlp = local_dir() / "bin/yt-dlp"
    if os.access(ytdlp, os.X_OK):
        _run([str(ytdlp), "-U"], env)       # checks the release's SHA-256 itself
    state["refreshed_at"] = time.time()


def _staging():
    """An empty TMPDIR beside the installed files, so the scripts' last step is a rename. Also undoes a swap that a
    power cut stopped halfway (`swap_dir` in scripts/install-lib.sh)."""
    local = local_dir()
    for path in (local / "node", local / "streamlink", BASE / "music_cast/node_modules"):
        old = path.with_name(path.name + ".old") if path.parent == local else path.parent / "build/node_modules.old"
        if old.is_dir() and not path.exists():
            os.replace(old, path)
    stage = local / ".deps-tmp"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    return stage


def run(retry=False, skips=None, data=None):
    """One check: install what can be installed, write down what is left. False when another run has the lock."""
    with locked(data, wait=2) as mine:      # the Keeper holds it for an instant when it looks
        if not mine:
            LOG.info("Another check is running")
            return False
        state = read_state(data)
        state.pop("installing", None)
        if skips is not None:
            state["skip"] = sorted(s for s in skips if s in BY_ID)
        skip, now = set(state.get("skip", [])), time.time()
        fails = {} if retry else dict(state.get("fails", {}))
        missing = check(skip)
        fixable = [dep for dep, _ in missing if dep.fix]
        fixed, stage = [], None
        try:
            if fixable or now - state.get("refreshed_at", 0) >= REFRESH:
                stage = _staging()
                version = "%d.%d" % node_minimum()[:2]
                env = dict(os.environ, PATH=SERVICE_PATH, TMPDIR=str(stage), NODE_MIN=version, IMACTV_NO_SUDO="1")
                for dep in fixable:
                    if now < fails.get(dep.id, {}).get("until", 0):
                        continue
                    if works(dep):              # the script of an earlier one brought it too
                        fixed.append(dep.id)
                        fails.pop(dep.id, None)
                        continue
                    app_id = dep.fix.partition(":")[2]
                    if app_id and not which("flatpak"):
                        why = "needs Flatpak first"
                    elif shutil.disk_usage(Path.home()).free < dep.mb * 1_000_000:
                        why = "needs %.1f GB of free disk space" % (dep.mb / 1000)
                    else:
                        save_state(dict(state, installing=dep.name), data)
                        fix(dep, env)
                        why = None if works(dep) else "could not be installed"
                    if why:
                        count = fails.get(dep.id, {}).get("count", 0) + 1
                        LOG.warning("%s %s", dep.name, why)
                        fails[dep.id] = {"count": count, "why": why, "until": time.time() + min(6, 0.5 * 2 ** (count - 1)) * 3600}
                    else:
                        LOG.info("%s is installed", dep.name)
                        fixed.append(dep.id)
                        fails.pop(dep.id, None)
                        if app_id:
                            state["ours"] = sorted({*state.get("ours", []), app_id})
                refresh(state, env)
        finally:
            if stage:
                shutil.rmtree(stage, ignore_errors=True)
        by_hand = [(dep, packages) for dep, packages in missing if not dep.fix and not dep.quiet and packages]
        maybe = [p for dep, packages in by_hand if dep.optional for p in packages]
        here = set(apt_available(maybe))
        by_hand = [(dep, packages) for dep, packages in by_hand if not dep.optional or here.issuperset(packages)]
        fails = {i: f for i, f in fails.items() if i in {d.id for d in fixable} - set(fixed)}
        state.update(
            missing=[{"id": dep.id, "name": dep.name, "feature": dep.feature} for dep, _ in by_hand],
            command="sudo apt install " + " ".join(dict.fromkeys(p for _, ps in by_hand for p in ps)) if by_hand else "",
            fails=fails, fixed=fixed, checked_at=time.time(),
            next_at=min([time.time() + DAY, *(f["until"] for f in fails.values())]))
        save_state(state, data)
        return True


def summary(state):
    """What Settings → System says."""
    if not state.get("checked_at") and not state.get("installing"):
        return "Not checked yet."
    lines = []
    if state.get("installing"):
        lines.append("Installing %s…" % state["installing"])
    for item in state.get("missing", []):
        lines.append("Missing: %s (%s)" % (item["name"], item["feature"]))
    if state.get("command"):
        lines.append("To fix this, run once in a terminal on the TV:\n" + state["command"])
    for dep_id, f in state.get("fails", {}).items():
        dep = BY_ID.get(dep_id)
        if dep and dep.name != state.get("installing"):
            lines.append("%s (%s) %s. The TV tries again by itself." % (dep.name, dep.feature, f.get("why", "is missing")))
    return "\n".join(lines) or "Everything the TV needs is installed."


def notice(state):
    """The one-time notice for what needs a password, or None."""
    items = state.get("missing", [])
    if not items:
        return None
    names = ", ".join("%s (%s)" % (i["name"], i["feature"]) for i in items[:2])
    return "Missing: %s%s. How to fix: Settings → System" % (names, " and %d more" % (len(items) - 2) if len(items) > 2 else "")


class Keeper:
    """The server's side: starts the check when it is due and the TV is idle, holds it while something plays, and
    says once what needs a password. `tick` runs every 2 s and normally only compares two numbers."""
    PATIENCE = 6 * 3600     # an always-busy TV gets its check after this long anyway

    def __init__(self, data, notify, installed=None, enabled=True, clock=time.time):
        self.data, self.notify, self.installed = Path(data), notify, installed
        self.enabled, self.clock = enabled, clock
        self.next_at = clock() + 60         # let Home come up first
        self.retry = True                   # a start (so also an update) tries everything again
        self.active = self.paused = False
        self.wanted = None      # the game somebody opened without a browser
        self.overdue = False                # started although the TV is busy: then being busy doesn't hold it
        self.seen = None
        self.started = 0.0

    def _systemctl(self, *args):
        try:
            return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def start(self):
        argv = ["systemd-run", "--user", "--collect", "--quiet", "--unit=" + UNIT, "-p", "Nice=19", "-p", "IOSchedulingClass=idle",
                "-p", "RuntimeMaxSec=4h", "/usr/bin/python3", str(Path(__file__).resolve()), "--run", "--log"]
        try:
            result = subprocess.run(argv + (["--retry"] if self.retry else []), capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def running(self):
        with locked(self.data) as free:
            return not free

    def want_browser(self, game):
        """A party game was opened without a browser: fetch it now, and say when it is there."""
        if not self.enabled:
            return False
        self.wanted, self.retry = game, True
        self.next_at = min(self.next_at, self.clock())
        return True

    def tick(self, busy, home):
        """Two questions, asked only when the answer matters. `busy()`: something plays or another app is in front.
        `home()`: Home is on screen, so a notice is seen."""
        now = self.clock()
        if not self.enabled or not self.active and now < self.next_at and self.seen is not None:
            return
        busy = bool(busy())
        if self.active:
            if not self.running():
                self.active = self.paused = False
                self._finished(now)
            elif busy != self.paused and not self.overdue:      # don't fight a movie for the Wi-Fi
                self._systemctl("kill", "--signal=" + ("SIGSTOP" if busy else "SIGCONT"), UNIT + ".service")
                self.paused = busy
        elif now >= self.next_at and (not busy or now - self.next_at > self.PATIENCE):
            self.started, self.overdue = now, False
            if self.running():              # install.sh's, or one from before the server restarted (perhaps held)
                self.active = self.paused = True
            elif self.start():
                self.active, self.overdue = True, busy
                self.retry = False
                self.next_at = now + DAY
                # The worker takes the lock a moment after it starts.
                for _ in range(20):
                    if self.running() or self.state().get("checked_at", 0) >= now:
                        break
                    time.sleep(0.1)
            else:
                self.next_at = now + 1800
        elif not busy and home():
            self._tell()

    def state(self):
        return read_state(self.data)

    def _finished(self, now):
        state = self.state()
        self.seen = None
        if state.get("checked_at", 0) < self.started:       # it was killed
            self.next_at = now + 1800
            return
        self.next_at = max(now + 600, state.get("next_at", now + DAY))
        fixed = state.get("fixed", [])
        if fixed and self.installed:
            self.installed(fixed)
        if self.wanted:
            game, self.wanted = self.wanted, None
            failed = state.get("fails", {}).get("browser")
            self.notify("Could not get the browser for %s: it %s" % (game, failed["why"]) if failed else "%s is ready to play" % game)

    def _tell(self):
        """Once per change, remembered across restarts."""
        if self.seen is None:
            state = self.state()
            self.seen = sorted(i["id"] for i in state.get("missing", []))
            try:
                told = json.loads((self.data / "deps_told.json").read_text())
            except (OSError, ValueError):
                told = []
            if self.seen != told:
                (self.data / "deps_told.json").write_text(json.dumps(self.seen))
                if notice(state) and not set(self.seen) <= set(told):
                    self.notify(notice(state))

    def view(self):
        """For /api/state."""
        state = self.state()
        if not self.active:
            state.pop("installing", None)
        return {"text": summary(state), "command": state.get("command", ""), "busy": self.active}


def main():
    parser = argparse.ArgumentParser(description="Check and install what Nexus TV needs")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--run", action="store_true", help="install what is missing and needs no password")
    what.add_argument("--apt", action="store_true", help="print the missing apt packages")
    parser.add_argument("--available", action="store_true", help="with --apt: leave out what this release doesn't have")
    parser.add_argument("--retry", action="store_true", help="also try again what failed a short while ago")
    parser.add_argument("--skips", help="comma list of ids never to install or report")
    parser.add_argument("--log", action="store_true", help="write to deps.log instead of the terminal")
    args = parser.parse_args()
    if args.apt:
        print("\n".join(apt_wanted(args.available)))
        return 0
    if args.log:
        data_dir().mkdir(parents=True, exist_ok=True)
        log = os.open(data_dir() / "deps.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        if os.fstat(log).st_size > 500_000:
            os.ftruncate(log, 0)
        os.dup2(log, 1)
        os.dup2(log, 2)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s" if args.log else "%(message)s")
    done = run(args.retry, args.skips.split(",") if args.skips is not None else None)
    if done and not args.log:
        print(summary(read_state()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
