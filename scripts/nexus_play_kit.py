#!/usr/bin/env python3
"""Keeps tvapp/games/nexus-play/ level with Nexus Play (.github/workflows/nexus-play-kit.yml).

  needed COMMIT          prints needed=false when the installed kit was built from COMMIT, else needed=true
  replace FOLDER COMMIT  checks the built kit in FOLDER, puts it in place of the installed one and stages it

The built kit comes from another repository's build: it is data to check, never something to run.
"""
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
KIT = "tvapp/games/nexus-play"
MAX_BYTES = 50 * 1024 * 1024
MAX_ENTRIES = 2000

sys.dont_write_bytecode = True


class Refused(Exception):
    pass


def built_from(version, commit):
    """True for '<package version>+<short hash of commit>'; a '-changed' or 'nogit' build is not."""
    match = re.fullmatch(r"[0-9A-Za-z.-]+\+([0-9a-f]{4,40})", version if isinstance(version, str) else "")
    return bool(match) and commit.startswith(match.group(1))


def manifest(folder):
    try:
        data = json.loads((Path(folder) / "kit.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused("kit.json is missing or unreadable") from exc
    if not isinstance(data, dict):
        raise Refused("kit.json is not an object")
    return data


def needed(commit, root=ROOT):
    try:
        return not built_from(manifest(Path(root) / KIT).get("version"), commit)
    except Refused:
        return True


def check(folder, commit):
    folder = Path(folder)
    if folder.is_symlink() or not folder.is_dir():
        raise Refused("the kit is not a folder")
    entries = size = 0
    pending = [folder]
    while pending:
        for path in pending.pop().iterdir():
            info = path.lstat()
            entries += 1
            if path.name.startswith("."):
                raise Refused("hidden file or folder: %r" % path.name)
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                size += info.st_size
            else:
                raise Refused("not an ordinary file or folder: %r" % path.name)
            if entries > MAX_ENTRIES or size > MAX_BYTES:
                raise Refused("the kit is too big")
    data = manifest(folder)
    if data.get("id") != "nexus-play" or data.get("port") != 8091 or data.get("start") != ["server.js"]:
        raise Refused("kit.json has an unexpected id, port or start")
    if not built_from(data.get("version"), commit):
        raise Refused("kit.json version %r was not built from %s" % (data.get("version"), commit))
    # The TV's own rules, so a kit the TV would call "not installed" never gets there.
    sys.path.insert(0, str(ROOT / "tvapp"))
    from game_kits import KitError, load_kit
    try:
        load_kit("nexus-play", folder)
    except KitError as exc:
        raise Refused("the TV would not accept this kit.json") from exc


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def replace(folder, commit, root=ROOT):
    check(folder, commit)
    target = Path(root) / KIT
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(folder, target, copy_function=shutil.copyfile)
    status = git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    others = [entry[3:] for entry in status.split("\0") if entry and not entry[3:].startswith(KIT + "/")]
    if others:
        raise Refused("something outside %s changed: %s" % (KIT, ", ".join(map(repr, others[:5]))))
    # -f: the repository's ignore rules (build/, *.lock ...) must not drop files of the kit.
    git(root, "add", "-A", "-f", "--", KIT)


def main(args):
    if not args or not re.fullmatch(r"[0-9a-f]{40}", args[-1]):
        raise SystemExit(__doc__)
    if args[0] == "needed" and len(args) == 2:
        print("needed=%s" % str(needed(args[1])).lower())
    elif args[0] == "replace" and len(args) == 3:
        try:
            replace(args[1], args[2])
        except Refused as exc:
            raise SystemExit("Refused: %s" % exc)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
