"""Wallpaper modes (built-in and the user's own) and the shuffle used by every Home background.

A mode is either the Focus feed (Bing + Wikimedia photos of the day, ambient.Library: pictures can be hidden or
saved into another mode) or a picture library (backgrounds.Backgrounds: add, rename, pause, remove). Built-in
library modes start from the pictures shipped in tvapp/assets/<mode>/, each imported once, so a removed one stays
removed while newly shipped ones still arrive.

DATA/backgrounds/modes.json keeps only what the user changed: {"names": {id: name}, "removed": [built-in ids],
"custom": [{"id", "name"}]}. It is re-read on every call, so the phone server and Home see each other's changes.
Removing a built-in mode only hides it (its pictures stay until "Restore built-in modes"); removing one of the
user's own modes deletes its pictures. Focus can't be removed: it is where an empty or missing mode falls back to.
"""
import json
import os
import random
import re
import secrets
import shutil
import threading
from pathlib import Path

ASSETS = Path(__file__).resolve().parent / "assets"
FOCUS = "photos"
BUILTIN = (
    (FOCUS, "Focus", "Photos of the day"),
    ("retro", "Retro", "Neon, chrome and arcade light"),
    ("astro", "Astro", "Planetary photography"),
    ("topographic", "Topographic", "Contour maps and shaded relief"),
)
BUILTIN_IDS = tuple(b[0] for b in BUILTIN)
ID_RE = re.compile(r"[a-z][a-z0-9-]{1,31}")
MAX_CUSTOM = 24


class ModeError(ValueError):
    """A message fit to show on the phone/TV."""


def valid_mode_id(v):
    return isinstance(v, str) and ID_RE.fullmatch(v) is not None


class Rotation:
    """Finish a shuffled cycle before repeating, including when the available pictures change."""
    def __init__(self):
        self.queue = []
        self.last = None

    def pick(self, items):
        have = {item["path"]: item for item in items}
        self.queue = [path for path in self.queue if path in have]
        if not have:
            return None
        if not self.queue:
            self.queue = list(have)
            random.shuffle(self.queue)
            if len(self.queue) > 1 and self.queue[0] == self.last:
                self.queue.append(self.queue.pop(0))
        self.last = self.queue.pop(0)
        return dict(have[self.last])


class Modes:
    def __init__(self, data_dir):
        self.data = Path(data_dir)
        self.root = self.data / "backgrounds"
        self.path = self.root / "modes.json"
        self._libs = {}
        self._lock = threading.RLock()

    # ---- registry file
    def _read(self):
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            raw = {}
        raw = raw if isinstance(raw, dict) else {}
        names = raw.get("names") if isinstance(raw.get("names"), dict) else {}
        removed = raw.get("removed") if isinstance(raw.get("removed"), list) else []
        custom = raw.get("custom") if isinstance(raw.get("custom"), list) else []
        seen = set(BUILTIN_IDS)
        mine = []
        for c in custom:
            if isinstance(c, dict) and valid_mode_id(c.get("id")) and c["id"] not in seen and isinstance(c.get("name"), str):
                seen.add(c["id"])
                mine.append({"id": c["id"], "name": c["name"][:60]})
        return {"names": {k: v[:60] for k, v in names.items() if k in BUILTIN_IDS and isinstance(v, str) and v.strip()},
                "removed": [m for m in BUILTIN_IDS if m in removed and m != FOCUS],
                "custom": mine[:MAX_CUSTOM]}

    def _write(self, reg):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_name("modes.json.%d.tmp" % os.getpid())
        tmp.write_text(json.dumps(reg))
        os.replace(tmp, self.path)

    # ---- reading
    def list(self):
        """[{id, name, kind, builtin, desc}]: built-in modes first, then the user's own in the order made."""
        reg = self._read()
        out = [{"id": mid, "name": reg["names"].get(mid, name), "kind": "feed" if mid == FOCUS else "library",
                "builtin": True, "desc": desc}
               for mid, name, desc in BUILTIN if mid not in reg["removed"]]
        out += [{"id": c["id"], "name": c["name"], "kind": "library", "builtin": False, "desc": "Your pictures"}
                for c in reg["custom"]]
        return out

    def get(self, mid):
        return next((m for m in self.list() if m["id"] == mid), None)

    def name(self, mid, default=""):
        m = self.get(mid)
        return m["name"] if m else default

    def removed(self):
        """Built-in modes the user removed (restorable)."""
        return list(self._read()["removed"])

    def folder(self, mid):
        return "retro" if mid == "retro" else "backgrounds/" + mid

    def library(self, mid):
        """The picture library behind a library mode (any known or removed built-in id), else None."""
        import backgrounds
        mode = self.get(mid)
        if mode is None and mid not in BUILTIN_IDS:
            return None
        if mid == FOCUS:
            return None
        with self._lock:
            lib = self._libs.get(mid)
            if lib is None:
                lib = self._libs[mid] = backgrounds.Backgrounds(self.data, self.folder(mid), mid)
            lib.label = mode["name"] if mode else None
            return lib

    def focus(self):
        import ambient
        return ambient.Library(self.data, 320, 180)     # reads the cache Home keeps; the size only matters to downloads

    def pictures(self, mid, off=()):
        """A mode's pictures, newest first: [{id, name, credit, width, height, path, on}]. `off` are the paused
        (library) or hidden (Focus) ids; when every one is off, all count as on, as Home then shows them all."""
        mode = self.get(mid)
        if mode is None:
            return []
        if mode["kind"] == "feed":
            pics = [{"id": i["id"], "name": i["caption"] or "Photo of the day", "credit": i["credit"], "width": 0,
                     "height": 0, "path": i["path"]} for i in self.focus().items()]
        else:
            lib = self.library(mid)
            recs = sorted(lib.scan(), key=lambda r: r.get("added", 0), reverse=True)
            pics = [{"id": r["id"], "name": r.get("name", ""), "credit": r.get("credit") or "",
                     "width": int(r.get("width") or 0), "height": int(r.get("height") or 0),
                     "path": str(lib._file(r))} for r in recs]
        ids = {i["id"] for i in pics}
        off = set(off) & ids
        if len(off) >= len(ids):
            off = set()
        for i in pics:
            i["on"] = i["id"] not in off
        return pics

    def thumb_path(self, mid, pid):
        mode = self.get(mid)
        if mode is None:
            return None
        return self.focus().thumb_path(pid) if mode["kind"] == "feed" else self.library(mid).thumb_path(pid)

    def seed(self):
        """Import newly shipped pictures into the built-in library modes. Returns how many were added."""
        added = 0
        for mid in BUILTIN_IDS:
            if mid != FOCUS and (ASSETS / mid).is_dir():
                added += self.library(mid).seed(ASSETS / mid)
        return added

    # ---- changing
    def create(self, name):
        import backgrounds
        name = backgrounds.display_name(name)
        with self._lock:
            reg = self._read()
            if len(reg["custom"]) >= MAX_CUSTOM:
                raise ModeError("You have %d modes of your own; remove one first" % MAX_CUSTOM)
            if any(m["name"].lower() == name.lower() for m in self.list()):
                raise ModeError("There is already a mode called " + name)
            mid = "u" + secrets.token_hex(4)
            reg["custom"].append({"id": mid, "name": name})
            self._write(reg)
            return mid

    def rename(self, mid, name):
        import backgrounds
        name = backgrounds.display_name(name)
        with self._lock:
            reg = self._read()
            if self.get(mid) is None:
                raise ModeError("That mode no longer exists")
            if any(m["name"].lower() == name.lower() and m["id"] != mid for m in self.list()):
                raise ModeError("There is already a mode called " + name)
            if mid in BUILTIN_IDS:
                reg["names"][mid] = name
            else:
                reg["custom"] = [dict(c, name=name) if c["id"] == mid else c for c in reg["custom"]]
            self._write(reg)
            return name

    def delete(self, mid):
        """Hide a built-in mode, or delete one of the user's own with its pictures."""
        if mid == FOCUS:
            raise ModeError("Focus stays: it is what shows when a mode has no pictures")
        with self._lock:
            reg = self._read()
            if self.get(mid) is None:
                raise ModeError("That mode no longer exists")
            if mid in BUILTIN_IDS:
                reg["removed"].append(mid)
            else:
                reg["custom"] = [c for c in reg["custom"] if c["id"] != mid]
                self._libs.pop(mid, None)
                folder = (self.root / mid).resolve()
                if folder.parent == self.root.resolve() and folder.is_dir():
                    shutil.rmtree(folder, ignore_errors=True)
            self._write(reg)

    def restore(self):
        """Bring back every removed built-in mode (with the pictures it had)."""
        with self._lock:
            reg = self._read()
            back = reg["removed"]
            reg["removed"] = []
            self._write(reg)
            return back
