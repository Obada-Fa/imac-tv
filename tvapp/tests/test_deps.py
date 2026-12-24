"""The dependency list, its check and its installers. Nothing here downloads, uses sudo or touches the real home: HOME is
a scratch folder and curl, flatpak, npm, sudo and systemctl are stand-ins."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import deps
import game_kits
import twitch

RUNNERS = {"run", "_run", "Popen", "popen", "_popen", "check_output", "check_call", "call", "command", "which", "_have_exec"}
WORD = re.compile(r"^[A-Za-z/][\w./+-]*$")


def first_word(node):
    """"mpv" for the list literal ["mpv", ...], else None."""
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts and isinstance(node.elts[0], ast.Constant):
        return node.elts[0].value if isinstance(node.elts[0].value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return first_word(node.left)
    return None


def has_flag(node):
    return any(isinstance(e, ast.Constant) and isinstance(e.value, str) and e.value.startswith("-") for e in node.elts[1:])


def python_needs(source):
    """What a Python file asks the PC for: {"programs", "gi", "python", "libs"}. Programs are found as the first word of a
    list given to a runner (directly or through a variable), of any list that carries --flags, and in which("name")."""
    out = {"programs": set(), "gi": set(), "python": set(), "libs": set()}
    tree = ast.parse(source)
    lists = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and first_word(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    lists.setdefault(target.id, set()).add(first_word(node.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.List) and first_word(node) and has_flag(node) and WORD.match(first_word(node)):
            out["programs"].add(first_word(node))
        elif isinstance(node, ast.Import):
            out["python"] |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            out["python"].add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            texts = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            if name == "require_version" and len(texts) == 2:
                out["gi"].add(tuple(texts))
            elif name in ("CDLL", "LoadLibrary"):
                out["libs"] |= {c.value for a in node.args for c in ast.walk(a)
                                if isinstance(c, ast.Constant) and isinstance(c.value, str) and ".so" in c.value}
            elif name in RUNNERS and node.args:
                arg = node.args[0]
                if name in ("which", "_have_exec"):
                    out["programs"] |= set(texts[:1])
                elif first_word(arg):
                    out["programs"].add(first_word(arg))
                elif isinstance(arg, ast.Name):
                    out["programs"] |= lists.get(arg.id, set())
    out["programs"] = {p for p in out["programs"] if WORD.match(p)}
    return out


def app_files(suffix):
    for path in sorted(APP.rglob("*" + suffix)):
        parts = path.relative_to(APP).parts
        if parts[0] not in ("tests", "games", "web", "previews") and not {"node_modules", "build", "__pycache__", "dev"} & set(parts):
            yield path


class ManifestTests(unittest.TestCase):
    """The code may only use what the manifest names. If one fails: add the program (and its apt package) to deps.MANIFEST."""
    # wifi.py's own run() puts nmcli in front of these
    SUBCOMMANDS = {"wifi.py": {"connection", "radio"}}
    PROGRAMS = {n for d in deps.MANIFEST for names in d.programs for n in names.split("|")}

    def test_every_program_the_code_starts_is_in_the_manifest(self):
        found = {}
        for path in app_files(".py"):
            for name in python_needs(path.read_bytes())["programs"] - self.SUBCOMMANDS.get(path.name, set()):
                found.setdefault(name, path.name)
        for path in app_files(".mjs"):
            for name in re.findall(r"\b(?:spawn|spawnSync|execFile|execFileSync|exec)\(\s*'([^'\s]+)'", path.read_text()):
                found.setdefault(name, path.name)
        self.assertEqual({n: f for n, f in found.items() if n not in self.PROGRAMS}, {}, "not in deps.MANIFEST")
        for known in ("mpv", "wmctrl", "pacat", "uxplay", "ffprobe", "xrandr", "nmcli", "node", "streamlink", "pw-record", "flatpak"):
            self.assertIn(known, found, "the scan no longer sees it")

    def test_every_library_the_code_loads_is_in_the_manifest(self):
        gi = {g for d in deps.MANIFEST for g in d.gi}
        modules = {m for d in deps.MANIFEST for m in d.python} | set(sys.stdlib_module_names)
        own = {p.stem for p in APP.rglob("*.py")} | {p.name for p in APP.iterdir() if p.is_dir()}
        libs = {n for d in deps.MANIFEST for n in d.libs}
        for path in app_files(".py"):
            need = python_needs(path.read_bytes())
            self.assertEqual(need["gi"] - gi, set(), path.name)
            self.assertEqual(need["python"] - modules - own, set(), path.name)
            self.assertEqual(need["libs"] - libs, set(), path.name)

    def test_the_scan_sees_each_way_of_starting_a_program(self):
        need = python_needs('''
import newlib
gi.require_version("New", "1.0")
ctypes.CDLL("libnew.so.1")
subprocess.run(["aa", "x"])
cmd = ["bb", x]
subprocess.Popen(cmd)
def argv():
    return ["cc", "--flag"]
shutil.which("dd")
command(["ee"] + rest)
labels = ["Cancel", "Restart"]
''')
        self.assertEqual(need, {"programs": {"aa", "bb", "cc", "dd", "ee"}, "gi": {("New", "1.0")}, "python": {"newlib"},
                                "libs": {"libnew.so.1"}})

    def test_entries_are_complete(self):
        self.assertEqual(len(deps.BY_ID), len(deps.MANIFEST))
        for dep in deps.MANIFEST:
            self.assertTrue(dep.apt or dep.fix or dep.quiet, dep.id + " can't be installed")
            self.assertTrue(dep.probe is None or dep.probe in deps.PROBES, dep.id)
            if dep.fix and not dep.fix.startswith("flatpak:"):
                self.assertTrue((deps.SCRIPTS / dep.fix).is_file(), dep.fix)
            if dep.fix:
                self.assertGreater(dep.mb, 0)

    def test_installer_takes_its_packages_from_the_manifest(self):
        text = (APP.parent / "install.sh").read_text()
        self.assertIn('deps.py" --apt', text)
        self.assertIn('deps.py" --run', text)
        self.assertNotIn("APT_PKGS=(", text)


class Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="imactv-deps-test-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.home, self.bin, self.data = self.base / "home", self.base / "bin", self.base / "data"
        for folder in (self.home, self.bin, self.data):
            folder.mkdir()
        self.calls = self.base / "calls"
        self.calls.write_text("")
        for name in ("sudo", "curl", "flatpak", "npm", "systemctl", "systemd-run", "pkill"):
            self.program(name, "exit 1")
        env = {k: v for k, v in os.environ.items() if not k.startswith("IMACTV_")}
        env.update(HOME=str(self.home), IMACTV_DATA_DIR=str(self.data), PATH="%s:/usr/bin:/bin" % self.bin, CALLS=str(self.calls),
                   STANDIN=str(self.base))
        for patch in (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(deps, "SERVICE_PATH", "%s:/usr/bin:/bin" % self.bin),
                      mock.patch.object(deps, "SYSTEM_FLATPAK", self.base / "system-flatpak"),
                      mock.patch.object(deps, "SCRIPTS", self.base / "scripts")):
            patch.start()
            self.addCleanup(patch.stop)
        shutil.copytree(APP.parent / "scripts", self.base / "scripts", ignore=shutil.ignore_patterns("dev", "__pycache__"))

    def program(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/bash\nprintf "%%s\\n" "%s $*" >> "$CALLS"\n%s\n' % (name, body))
        path.chmod(0o755)

    def called(self, name):
        return [line for line in self.calls.read_text().splitlines() if line.split()[0] == name]

    def only(self, *ids):
        """Reduce the manifest to these entries."""
        patch = mock.patch.object(deps, "MANIFEST", tuple(deps.BY_ID[i] for i in ids))
        patch.start()
        self.addCleanup(patch.stop)

    def flatpak_works(self):
        self.program("flatpak", '''if [ "$1" = install ]; then d="$HOME/.local/share/flatpak/exports/bin"; mkdir -p "$d"; touch "$d/${@: -1}"; fi''')

    def no_native_browser(self):
        patch = mock.patch.object(game_kits, "NATIVE_BROWSERS", ("nexus-test-browser",))
        patch.start()
        self.addCleanup(patch.stop)


class CheckTests(Scratch):
    def test_nothing_missing_is_fast_and_uses_no_network(self):
        deps.save_state({"refreshed_at": time.time()}, self.data)
        with mock.patch.object(deps, "works", return_value=True), mock.patch.object(deps, "fix") as fix:
            started = time.monotonic()
            self.assertTrue(deps.run())
        self.assertLess(time.monotonic() - started, 1)
        fix.assert_not_called()
        self.assertEqual(self.calls.read_text(), "")
        state = deps.read_state(self.data)
        self.assertEqual((state["missing"], state["fails"], state["command"]), ([], {}, ""))
        self.assertGreater(state["next_at"], time.time() + 23 * 3600)
        self.assertIn("Everything", deps.summary(state))
        self.assertIsNone(deps.notice(state))

    def test_missing_browser_is_installed_for_this_user_and_kept_current(self):
        self.only("browser")
        self.no_native_browser()
        self.flatpak_works()
        deps.run()
        install = [c for c in self.called("flatpak") if " install " in c]
        self.assertEqual(len(install), 1)
        for word in ("--user", "--noninteractive", deps.BRAVE):
            self.assertIn(word, install[0])
        self.assertTrue(all("--no-gpg-verify" not in c for c in self.called("flatpak")))
        self.assertEqual(self.called("sudo"), [])
        state = deps.read_state(self.data)
        self.assertEqual((state["fixed"], state["ours"], state["fails"]), (["browser"], [deps.BRAVE], {}))
        self.calls.write_text("")
        deps.run()
        self.assertEqual(self.called("flatpak"), [])        # there, and updated less than three days ago
        deps.save_state(dict(deps.read_state(self.data), refreshed_at=0), self.data)
        deps.run()
        self.assertEqual(len(self.called("flatpak")), 1)
        self.assertIn("update --user", self.called("flatpak")[0])

    def test_an_existing_browser_always_wins(self):
        self.only("browser")
        self.no_native_browser()
        (self.bin / "flatpak").chmod(0o755)
        places = [self.bin / "nexus-test-browser", self.home / ".local/bin/nexus-test-browser",
                  self.home / ".local/share/flatpak/exports/bin" / deps.BRAVE,
                  self.home / ".local/share/flatpak/exports/bin/org.chromium.Chromium",
                  self.base / "system-flatpak/exports/bin/com.google.Chrome"]
        for place in places:
            with self.subTest(place=place):
                place.parent.mkdir(parents=True, exist_ok=True)
                place.write_text("#!/bin/sh\n")
                place.chmod(0o755)
                self.assertEqual(deps.check(), [])
                deps.save_state({}, self.data)
                deps.run()                                  # also the refresh leaves the user's own browser alone
                self.assertEqual(self.called("flatpak"), [])
                place.unlink()
                self.assertEqual([d.id for d, _ in deps.check()], ["browser"])

    def test_no_network_is_noted_and_tried_again_later(self):
        self.only("browser")
        self.no_native_browser()
        deps.run()
        state = deps.read_state(self.data)
        self.assertEqual(state["fails"]["browser"]["count"], 1)
        self.assertLess(state["next_at"], time.time() + 3601)
        self.assertIn("tries again by itself", deps.summary(state))
        self.assertIsNone(deps.notice(state))               # nothing the user has to do
        self.calls.write_text("")
        deps.run()
        self.assertEqual([c for c in self.called("flatpak") if "install" in c], [])       # not again so soon
        self.flatpak_works()
        deps.run(retry=True)
        self.assertEqual(deps.read_state(self.data)["fails"], {})

    def test_low_disk_downloads_nothing(self):
        self.only("browser")
        self.no_native_browser()
        with mock.patch.object(deps.shutil, "disk_usage", return_value=mock.Mock(free=1_000_000)):
            deps.run()
        self.assertEqual([c for c in self.called("flatpak") if "install" in c], [])
        self.assertIn("free disk space", deps.summary(deps.read_state(self.data)))

    def test_two_runs_do_not_overlap(self):
        self.only("browser")
        self.no_native_browser()
        self.program("flatpak", "sleep 3")
        first = threading.Thread(target=deps.run)
        first.start()
        try:
            deadline = time.monotonic() + 5
            while not self.called("flatpak") and time.monotonic() < deadline:
                time.sleep(0.02)
            with mock.patch.object(deps, "check") as check:
                self.assertFalse(deps.run())
            check.assert_not_called()
        finally:
            first.join()

    def test_password_items_become_one_command_and_never_sudo(self):
        self.only("airplay", "heif", "heif-plugin", "avahi")
        self.program("dpkg-query", "echo avahi-daemon installed")
        self.program("apt-cache", 'for p in "${@:2}"; do printf "%s:\\n  Installed: (none)\\n  Candidate: 1.0\\n" "$p"; done')
        with mock.patch.object(deps, "works", return_value=False):
            deps.run()
        state = deps.read_state(self.data)
        self.assertEqual(state["command"], "sudo apt install libheif-examples uxplay" if state["missing"][0]["id"] == "heif"
                         else "sudo apt install uxplay libheif-examples")
        self.assertEqual({m["id"] for m in state["missing"]}, {"airplay", "heif"})
        self.assertIn("AirPlay", deps.notice(state))
        self.assertIn(state["command"], deps.summary(state))
        self.assertEqual(self.called("sudo"), [])

    def test_packages_the_release_does_not_have_are_not_asked_for(self):
        self.only("airplay")
        self.program("dpkg-query", "exit 1")
        self.program("apt-cache", 'printf "uxplay:\\n  Installed: (none)\\n  Candidate: (none)\\n"')
        with mock.patch.object(deps, "works", return_value=False):
            self.assertEqual(deps.apt_wanted(), ["uxplay"])
            self.assertEqual(deps.apt_wanted(available=True), [])
            deps.run()
        self.assertEqual(deps.read_state(self.data)["missing"], [])

    def test_skips_are_remembered(self):
        self.only("browser")
        self.no_native_browser()
        deps.run(skips=["browser", ""])
        deps.run()
        self.assertEqual(self.called("flatpak"), [])

    def test_receiver_packages_are_compared_with_the_lock_file(self):
        folder = self.base / "music"
        (folder / "node_modules").mkdir(parents=True)
        lock = {"packages": {"": {}, "node_modules/a": {"version": "1"}, "node_modules/t": {"version": "1", "dev": True}}}
        (folder / "package-lock.json").write_text(json.dumps(lock))
        self.assertFalse(deps._have_music(folder))
        (folder / "node_modules/.package-lock.json").write_text(json.dumps({"packages": {"node_modules/a": {"version": "1"}}}))
        self.assertTrue(deps._have_music(folder))
        lock["packages"]["node_modules/a"]["version"] = "2"     # what an update brings
        (folder / "package-lock.json").write_text(json.dumps(lock))
        self.assertFalse(deps._have_music(folder))


@unittest.skipUnless(os.uname().machine == "x86_64" and shutil.which("xz"), "x86_64 downloads")
class ScriptTests(Scratch):
    """The installer scripts with a curl that serves files from `served`."""
    def setUp(self):
        super().setUp()
        self.served = self.base / "served"
        self.served.mkdir()
        self.program("curl", '''out=""; url=""
while [ $# -gt 0 ]; do case "$1" in
  -o) out="$2"; shift ;; --max-time|--retry|--connect-timeout) shift ;; https://*) url="$1" ;; esac; shift; done
file="$STANDIN/served/$(basename "$url")"
[ -f "$file" ] || exit 6
if [ -n "$out" ]; then
  if [ -f "$file.cut" ]; then head -c 20 "$file" > "$out"; exit 18; fi
  cp "$file" "$out"
else cat "$file"; fi''')
        self.local = self.home / ".local/share/imactv"
        self.music = self.base / "music"
        self.music.mkdir()

    def node_release(self, good=True):
        name = "node-v22.99.0-linux-x64"
        folder = self.base / name
        (folder / "bin").mkdir(parents=True)
        (folder / "bin/node").write_text("#!/bin/sh\necho v22.99.0\n")
        (folder / "bin/node").chmod(0o755)
        archive = self.served / (name + ".tar.xz")
        subprocess.run(["tar", "-cJf", str(archive), "-C", str(self.base), name], check=True)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest() if good else "0" * 64
        (self.served / "SHASUMS256.txt").write_text("%s  %s.tar.xz\n" % (digest, name))
        return archive

    def script(self, name, **env):
        stage = deps._staging()
        result = subprocess.run(["bash", str(deps.SCRIPTS / name)], capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, TMPDIR=str(stage), MUSIC_DIR=str(self.music), IMACTV_NO_SUDO="1", **env))
        self.assertEqual(self.called("sudo"), [])
        return result

    def test_an_old_streamlink_from_the_distro_does_not_hide_ours(self):
        self.program("streamlink", "echo 'streamlink 3.1.1'")
        self.assertFalse(deps._have_streamlink())
        (self.served / "app.AppImage").write_text("""#!/bin/sh
mkdir squashfs-root; printf '#!/bin/sh\\necho streamlink 7.1.0\\n' > squashfs-root/AppRun; chmod +x squashfs-root/AppRun
""")
        name, digest = "streamlink-7.1.0-1-cp313-x86_64.AppImage", hashlib.sha256((self.served / "app.AppImage").read_bytes()).hexdigest()
        os.rename(self.served / "app.AppImage", self.served / name)
        (self.served / "latest").write_text(json.dumps({"assets": [{"name": name, "digest": "sha256:" + digest,
            "browser_download_url": "https://github.com/streamlink/streamlink-appimage/releases/download/7.1.0/" + name}]}))
        script = deps.SCRIPTS / "install-streamlink.sh"         # no pip here, as on Zorin and Ubuntu
        script.write_text(script.read_text().replace("/usr/bin/python3 -m pip", "false"))
        self.assertEqual(self.script(script.name).returncode, 0)
        self.assertTrue(deps._have_streamlink())
        self.assertEqual(twitch.streamlink_path(), str(self.home / ".local/bin/streamlink"))
        downloads = len(self.called("curl"))
        self.assertEqual(self.script(script.name).returncode, 0)
        self.assertEqual(len(self.called("curl")), downloads)

    def old_node(self):
        old = self.local / "node/bin/node"
        old.parent.mkdir(parents=True)
        old.write_text("#!/bin/sh\necho v20.11.0\n")
        old.chmod(0o755)
        return old

    def test_node_is_replaced_when_the_game_needs_a_newer_one(self):
        old = self.old_node()
        self.node_release()
        self.script("install-music-cast.sh", NODE_MIN="20.10")
        self.assertIn("v20.11.0", old.read_text())
        self.script("install-music-cast.sh", NODE_MIN="22.12")
        self.assertIn("v22.99.0", old.read_text())
        self.assertFalse((self.local / "node.old").exists())

    def test_bad_checksum_or_cut_download_keeps_the_old_node(self):
        old = self.old_node()
        archive = self.node_release(good=False)
        self.script("install-music-cast.sh", NODE_MIN="22.12")
        self.assertIn("v20.11.0", old.read_text())
        Path(str(archive) + ".cut").touch()
        self.script("install-music-cast.sh", NODE_MIN="22.12")
        self.assertIn("v20.11.0", old.read_text())
        self.assertFalse((self.local / "bin/yt-dlp").exists())

    def test_failed_npm_keeps_the_receiver_that_works(self):
        old = self.old_node()
        npm = old.with_name("npm")
        npm.write_text("#!/bin/sh\nrm -rf node_modules\nexit 1\n")
        npm.chmod(0o755)
        (self.music / "node_modules").mkdir()
        for name in ("node_modules/keep", "package.json", "package-lock.json", "receiver.mjs"):
            (self.music / name).write_text("{}")
        self.script("install-music-cast.sh")
        self.assertTrue((self.music / "node_modules/keep").is_file())
        npm.write_text("#!/bin/sh\nmkdir -p node_modules && touch node_modules/new\n")
        self.script("install-music-cast.sh")
        self.assertEqual([p.name for p in (self.music / "node_modules").iterdir()], ["new"])
        self.assertFalse((self.music / "build").exists())

    def release(self, name, content, digest=None):
        (self.served / name).write_bytes(content)
        digest = digest or hashlib.sha256(content).hexdigest()
        (self.served / "latest").write_text(json.dumps({"assets": [
            {"name": name + ".zsync", "browser_download_url": "https://github.com/o/r/releases/download/1/x", "digest": None},
            {"name": name, "browser_download_url": "https://github.com/%s/releases/download/1/" + name, "digest": "sha256:" + digest}]}))

    def asset(self, repo="o/r"):
        dest = self.base / "out"
        ok = subprocess.run(["bash", "-c", '. "$1"; github_asset o/r "tool-[0-9]*\\.bin" "$2"', "_",
                             str(deps.SCRIPTS / "install-lib.sh"), str(dest)], timeout=30).returncode == 0
        return ok, dest.exists()

    def test_github_downloads_need_the_published_checksum(self):
        def serve(digest=None, repo="o/r"):
            self.release("tool-1.bin", b"program", digest)
            latest = self.served / "latest"
            latest.write_text(latest.read_text().replace("%s", repo))
        serve()
        self.assertEqual(self.asset(), (True, True))
        (self.base / "out").unlink()
        serve("0" * 64)
        self.assertEqual(self.asset(), (False, False))
        serve(repo="someone/else")
        self.assertEqual(self.asset(), (False, False))
        (self.served / "latest").unlink()
        self.assertEqual(self.asset(), (False, False))

    def test_inter_needs_its_pinned_checksum(self):
        (self.served / "Inter-4.1.zip").write_bytes(b"not the font")
        self.assertNotEqual(self.script("install-inter.sh").returncode, 0)
        self.assertFalse((self.home / ".local/share/fonts/Inter").exists())

    def test_a_swap_cut_halfway_is_undone(self):
        (self.local / "node.old").mkdir(parents=True)
        deps._staging()
        self.assertTrue((self.local / "node").is_dir())


class UpdatePathTests(Scratch):
    def test_todays_updater_finishes_quickly_and_downloads_nothing(self):
        """updater.py on the TVs runs the new deploy/install.sh with a 120 s limit. It only restarts the app; the new
        server then starts the check (KeeperTests)."""
        app = self.base / "repo/tvapp"
        shutil.copytree(APP / "deploy", app / "deploy", ignore=shutil.ignore_patterns("__pycache__"))
        (app / "server.py").write_text("")
        for name in ("systemctl", "systemd-run", "pkill"):
            self.program(name, "exit 0")
        self.program("curl", """echo '{"paired": true}'""")
        started = time.monotonic()
        result = subprocess.run(["bash", str(app / "deploy/install.sh")], env=dict(os.environ, TVAPP_DIR=str(app)),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(len(self.called("curl")), 1)
        self.assertEqual(self.called("flatpak") + self.called("sudo") + self.called("npm"), [])
        self.assertTrue(any("restart tvremote.service" in c for c in self.called("systemctl")))


class KeeperTests(Scratch):
    def setUp(self):
        super().setUp()
        self.program("systemd-run", "exit 0")
        self.program("systemctl", "exit 0")
        self.now, self.notes, self.fixed = time.time(), [], []
        self.busy = False
        patch = mock.patch.object(deps.time, "sleep")       # the stand-in worker never takes the lock: don't wait for it
        patch.start()
        self.addCleanup(patch.stop)
        self.keeper = self.make()

    def make(self):
        return deps.Keeper(self.data, self.notes.append, self.fixed.append, clock=lambda: self.now)

    def tick(self, seconds=0, home=True):
        self.now += seconds
        self.keeper.tick(lambda: self.busy, lambda: home)

    def finished(self, **state):
        """What a worker leaves behind."""
        deps.save_state({"checked_at": self.now + 10 * deps.DAY, "next_at": self.now + deps.DAY, "fails": {}, "missing": [], **state}, self.data)

    def test_starts_a_minute_after_the_server_detached_and_low_priority(self):
        self.tick(30)
        self.assertEqual(self.called("systemd-run"), [])
        self.finished()
        self.tick(31)
        call, = self.called("systemd-run")
        for word in ("--user", "--collect", "Nice=19", "IOSchedulingClass=idle", "deps.py --run", "--retry"):
            self.assertIn(word, call)
        self.tick(2)
        self.tick(3600)
        self.assertEqual(len(self.called("systemd-run")), 1)
        self.finished()
        self.tick(deps.DAY)
        self.assertEqual(len(self.called("systemd-run")), 2)
        self.assertNotIn("--retry", self.called("systemd-run")[1])

    def test_waits_while_something_plays_but_not_for_ever(self):
        self.busy = True
        self.tick(61)
        self.tick(3600)
        self.assertEqual(self.called("systemd-run"), [])
        self.finished()
        self.tick(6 * 3600)
        self.assertEqual(len(self.called("systemd-run")), 1)

    def test_holds_a_running_download_while_something_plays(self):
        with deps.locked(self.data):
            self.tick(61)               # already running (from before the server restarted): adopted, not started twice
            self.assertEqual(self.called("systemd-run"), [])
            self.tick(2)
            self.busy = True
            self.tick(2)
            self.tick(2)
            self.busy = False
            self.tick(2)
        signals = [c.split("--signal=")[1].split()[0] for c in self.called("systemctl")]
        self.assertEqual(signals, ["SIGCONT", "SIGSTOP", "SIGCONT"])

    def test_an_overdue_check_is_not_held_by_the_busy_tv_that_delayed_it(self):
        self.busy = True
        self.tick(61)
        self.tick(6 * 3600)
        self.assertEqual(len(self.called("systemd-run")), 1)
        with deps.locked(self.data):
            for busy in (True, True, False, True):
                self.busy = busy
                self.tick(2)
        self.assertEqual(self.called("systemctl"), [])
        self.busy = False
        self.finished()
        self.tick(2)
        self.tick(deps.DAY)                 # the next one starts while idle, so it is held as usual
        with deps.locked(self.data):
            self.busy = True
            self.tick(2)
        self.assertIn("SIGSTOP", self.called("systemctl")[0])

    def test_tells_once_per_change_even_across_restarts(self):
        item = {"id": "airplay", "name": "UxPlay", "feature": "AirPlay"}
        self.finished(missing=[item], command="sudo apt install uxplay")
        self.tick(home=False)
        self.assertEqual(self.notes, [])
        self.tick()
        self.tick()
        self.assertEqual(len(self.notes), 1)
        self.keeper = self.make()
        self.tick()
        self.assertEqual(len(self.notes), 1)
        self.finished(missing=[item, {"id": "heif", "name": "HEIF converter", "feature": "iPhone photos"}])
        self.keeper = self.make()
        self.tick()
        self.assertEqual(len(self.notes), 2)
        self.finished()
        self.keeper = self.make()
        self.tick()
        self.assertEqual(len(self.notes), 2)        # one less is good news, not a notice

    def test_wanted_browser_starts_now_and_says_when_it_is_ready(self):
        self.tick()
        self.assertTrue(self.keeper.want_browser("Tower Tumble"))
        self.finished(fixed=["browser"])
        self.tick()
        self.assertEqual(len(self.called("systemd-run")), 1)
        self.tick(2)
        self.assertEqual(self.notes, ["Tower Tumble is ready to play"])
        self.assertEqual(self.fixed, [["browser"]])

    def test_killed_worker_is_tried_again_without_claiming_success(self):
        deps.save_state({"checked_at": self.now - 9999, "fixed": ["node"], "installing": "Brave browser"}, self.data)
        self.keeper.want_browser("Tower Tumble")
        self.tick()
        self.tick(5)
        self.assertEqual((self.notes, self.fixed), ([], []))
        self.assertNotIn("Installing", self.keeper.view()["text"])
        self.finished()
        self.tick(1801)
        self.assertEqual(len(self.called("systemd-run")), 2)

    def test_disabled_does_nothing(self):
        self.keeper.enabled = False
        self.tick(9999)
        self.assertFalse(self.keeper.want_browser("Tower Tumble"))
        self.assertEqual(self.calls.read_text(), "")


if __name__ == "__main__":
    unittest.main()
