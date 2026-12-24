#!/usr/bin/env python3
"""Serve the real phone UI with sample state for documentation screenshots.

python3 scripts/phone-preview.py --port 8876
Loopback only. No controller imports, real credentials, settings writes or TV actions.
Capture the browser at 390 × 844, then stop this process when done.
"""
import argparse
import json
import math
import time
from pathlib import Path
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tvapp"))
import settings_model
import twitch
import widgets
import wallpapers
from media.config import DEFAULTS

ASSETS = ROOT / "tvapp" / "assets"


def preview_background():
    """The phone's Background settings from the shipped pictures (ids are file stems), plus an empty mode."""
    modes = []
    for mid, name, desc in wallpapers.BUILTIN:
        pics = []
        if mid != wallpapers.FOCUS:
            credits = json.loads((ASSETS / mid / "credits.json").read_text())
            for f in sorted((ASSETS / mid).glob("*.jpg")):
                info = credits.get(f.name, {})
                pics.append({"id": f.stem, "name": info.get("name") or f.stem.replace("-", " ").title(),
                             "credit": info.get("credit", ""), "width": 3840, "height": 2160, "on": True})
        else:
            pics = [{"id": "bing-1", "name": "Photo of the day", "credit": "Bing", "width": 0, "height": 0, "on": True}]
        modes.append({"id": mid, "name": name, "kind": "feed" if mid == wallpapers.FOCUS else "library",
                      "builtin": True, "desc": desc, "count": len(pics), "pictures": pics,
                      "cover": pics[0]["id"] if pics else None})
    modes.append({"id": "u0000aaaa", "name": "Family", "kind": "library", "builtin": False, "desc": "Your pictures",
                  "count": 0, "pictures": [], "cover": None})
    source = widgets.DEFAULT_CONFIG["background"]
    return {"source": source, "wanted": source, "modes": modes, "removed": [], "formats": ["jpeg", "png"]}


SAMPLE_APPS = ["Brave", "RustDesk", "Firefox", "Files", "Terminal", "VLC media player", "Spotify", "Steam", "LibreOffice Writer",
               "Settings", "Calculator", "Text Editor", "OBS Studio", "GIMP", "Kodi",
               "An application with a really quite remarkably long name that cannot possibly fit on one line"]


def sample_apps(count):
    # Stable TV shortcuts plus inert sample PC entries for the legacy full-list view.
    items = [
        {"id": "movies", "name": "Movies", "kind": "screen", "builtin_kind": "movies"},
        {"id": "series", "name": "Series", "kind": "screen", "builtin_kind": "series"},
        {"id": "youtube", "name": "YouTube", "kind": "app", "builtin_kind": "youtube"},
        {"id": "twitch", "name": "Twitch", "kind": "screen", "builtin_kind": "twitch"},
        {"id": "games", "name": "Games", "kind": "screen", "builtin_kind": "games"},
        {"id": "tower-tumble", "name": "Tower Tumble", "kind": "game", "builtin_kind": "tower-tumble",
         "description": "Party artillery game · Phones are controllers"},
        {"id": "nexus-play", "name": "Nexus Play", "kind": "game", "builtin_kind": "nexus-play",
         "description": "Six party games · Up to 8 phones are controllers"},
        {"id": "desktop:brave-browser", "name": "Web Browser", "kind": "desktop", "builtin_kind": None,
         "description": "Browse the web with Brave"},
        {"id": "desktop:org.rustdesk.RustDesk", "name": "Remote Desktop", "kind": "desktop", "builtin_kind": None,
         "description": "Connect with RustDesk"},
        {"id": "calculator", "name": "Calculator", "kind": "screen", "builtin_kind": "calculator",
         "description": "Calculate using your remote"},
    ]
    for i in range(count):
        base = SAMPLE_APPS[i % len(SAMPLE_APPS)]
        name = base if i < len(SAMPLE_APPS) else f"{base} {i}"
        slug = f"{base.lower().replace(' ', '-')}-{i}"
        items.append({"id": f"desktop:{slug}", "name": name, "kind": "desktop", "builtin_kind": None})
    defaults = {"movies", "series", "youtube", "twitch"}
    for i, app in enumerate(items):
        app["favorite"] = app["id"] in defaults
        app["icon"] = None if i % 3 == 2 else "/api/apps/icon?id=" + app["id"].replace(":", "%3A")
    return items


class Preview(SimpleHTTPRequestHandler):
    arabic_choice = "auto"
    native_bridge = None
    playing = False
    apps = []
    max_favorites = 6
    apps_rev = 1
    desktop_app = None   # id of a "running" desktop app, for the touchpad view
    youtube = False      # pretend YouTube plays in the background (the Remote tab's YouTube overview)
    music = False        # pretend a song is cast from the phone's YouTube Music app
    party = None         # pretend this party game is running on the TV (Join game card)
    firewall = False     # with a firewall helper from before that game's port
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "tvapp/web"), **kwargs)

    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")   # edits to tvapp/web show on the next reload
        super().end_headers()

    def json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if self.native_bridge and path in ("/", "/index.html", "/native-preview.js"):
            if path == "/native-preview.js":
                body = ("window.NexusTv={postMessage(raw){const action=JSON.parse(raw).action;"
                        "if(['status','start','stop'].includes(action))window.NexusNative?.update({supported:true,enabled:action==='start'});}};\n"
                        + self.native_bridge.read_text()).encode()
                content_type = "application/javascript"
            else:
                body = (ROOT / "tvapp/web/index.html").read_text().replace(
                    "</head>", '<script src="/native-preview.js" defer></script></head>').encode()
                content_type = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/apps":
            scope = (parse_qs(urlsplit(self.path).query).get("scope") or [""])[0]
            if scope not in ("", "home", "others", "shortcuts"):
                self.json({"error": "Unknown apps scope"}, 400)
                return
            self.json(self.apps_payload(scope))
        elif path == "/api/apps/icon":
            ident = (parse_qs(urlsplit(self.path).query).get("id") or [""])[0]
            if ident.startswith("desktop:") and hash(ident) % 7 == 0:
                self.json({"error": "no icon"}, 404)   # a missing icon file: the sheet shows a letter instead
                return
            hue = sum(map(ord, ident)) * 47 % 360   # a stand-in icon: a coloured disc per app
            body = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48"><circle cx="24" cy="24" r="22" fill="hsl({hue},55%,48%)"/>'
                    f'<circle cx="24" cy="24" r="9" fill="hsl({hue},70%,86%)"/></svg>').encode()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/text-focus":
            self.json({"app": self.desktop_app or "home", "text_focus": None})
        elif path == "/api/state":
            extra = {}
            if self.desktop_app:
                extra = {"app": self.desktop_app, "app_name": next((a["name"] for a in self.apps if a["id"] == self.desktop_app), "App")}
            if self.youtube:
                extra["youtube_now"] = {"status": "Playing", "title": "Northern lights over the Lofoten islands, 4K",
                                        "artist": "Nature Relaxation Films", "art": "/api/yt-thumb.jpg", "source": "youtube",
                                        "length": 1520, "position": 312, "can_seek": True, "youtube_mode": "video"}
            if self.music:
                extra["music_cast"] = {"status": "Playing", "title": "Blinding Lights", "artist": "The Weeknd",
                                       "art": "/api/yt-thumb.jpg", "source": "cast", "position": 74, "duration": 200,
                                       "can_next": True, "can_prev": True, "updated": time.time()}
            if self.playing:
                extra["app"] = "player"
                extra["playback"] = {"active": True, "paused": False, "position": 1312, "duration": 2580,
                                     "subtitles": [{"id": 1, "lang": "en", "selected": True}], "audio": []}
                extra["media"] = {"name": "Detective Conan", "season": 1, "episode": 12, "episode_name": "The Moonlight Sonata Murder",
                                  "next": {"season": 1, "episode": 13, "name": "Next case"}}
            if self.party:
                port = 8091 if self.party == "nexus-play" else 8090
                extra["app"] = self.party
                extra["game"] = {"active": True, "name": self.party, "title": self.party.replace("-", " ").title(), "port": port,
                                 "join_url": "http://192.168.1.50:%d/" % port, "keys": self.party == "nexus-play", "firewall": self.firewall}
            self.json({**{"apps_rev": self.apps_rev}, "app": "home", "phase": "ready", "gui": True, "playback": {"active": False},
                       "volume": 45, "muted": False, "brightness": {"level": 80, "available": True},
                       "fullscreen": True, "screen_off": False, "timer": {"active": False},
                       "torbox": {"configured": True}, "remote": {"connected": True, "count": 1},
                       "sharing": {"media": True, "airplay": False},
                       "updates": {"status": "up_to_date", "message": "Your TV is up to date."}, **extra})
        elif path == "/api/system":
            gb = 1024 ** 3
            wave = math.sin(time.time() / 3)   # the numbers drift so live updates show
            self.json({"cpu": round(23.4 + 15 * wave, 1), "cores": 4, "load": [0.82, 0.71, 0.6], "uptime": 93784,
                       "memory": {"total": 8 * gb, "used": int(5.6 * gb), "swap_total": 2 * gb, "swap_used": gb // 4},
                       "disk": {"total": 240 * gb, "used": 131 * gb}, "network": {"rx": int(2_400_000 * (1.2 + wave)), "tx": 180_000},
                       "battery": None, "temperature": round(64 + 6 * wave, 1), "gpu_temperature": 58.0,
                       "top_cpu": [{"pid": 1, "name": "Discord", "cpu": 12.5, "memory": 610_000_000},
                                   {"pid": 2, "name": "python3", "cpu": 4.1, "memory": 120_000_000},
                                   {"pid": 3, "name": "Xorg", "cpu": 3.0, "memory": 90_000_000}],
                       "top_memory": [],
                       "apps": [{"key": "discord", "title": "Discord", "running": True, "pids": [1], "memory": 610_000_000, "cpu": 12.5},
                                {"key": "youtube", "title": "YouTube", "running": False, "pids": [], "memory": 0, "cpu": 0.0},
                                {"key": "player", "title": "Video player", "running": False, "pids": [], "memory": 0, "cpu": 0.0}]})
        elif path == "/api/settings":
            self.json({"outputs": [], "trial": {"active": False}, "display_error": "",
                       "torbox": {"configured": True}, "fields": settings_model.FIELDS,
                       "values": settings_model.values(widgets.parse_config({}), DEFAULTS),
                       "background": preview_background(),
                       "youtube_close_after_paused_min": 0})
        elif path.startswith("/api/bg/thumb/"):
            mode, pid = path.split("/")[4:6]
            picture = ASSETS / mode / (pid + ".jpg")
            body = (picture if mode in wallpapers.BUILTIN_IDS and picture.is_file()
                    else ROOT / "tvapp/assets/preview-stremio-space.png").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/twitch":
            q = (parse_qs(urlsplit(self.path).query).get("q") or [""])[0].lower()
            self.json({"streams": [s for s in twitch.FAKE_STREAMS
                                   if not q or q in s["login"] or q in s["name"].lower() or q in s["title"].lower()]})
        elif path.startswith("/api/"):
            self.json({"error": "This preview has no TV connection."}, 404)
        else:
            super().do_GET()

    def apps_payload(self, scope=""):
        favorites = [a for a in self.apps if a["favorite"]]
        utility_ids = ["desktop:brave-browser", "desktop:org.rustdesk.RustDesk", "calculator"]
        default_ids = ["movies", "series", "youtube", "twitch"]
        if scope == "home":
            items = favorites
        elif scope == "others":
            ids = [ident for ident in utility_ids if any(a["id"] == ident and not a["favorite"] for a in self.apps)]
            by_id = {a["id"]: a for a in self.apps}
            items = [by_id[ident] for ident in ids]
        elif scope == "shortcuts":
            ordered_ids = [a["id"] for a in favorites]
            ordered_ids.extend(ident for ident in default_ids + utility_ids if ident not in ordered_ids)
            by_id = {a["id"]: a for a in self.apps}
            items = [by_id[ident] for ident in ordered_ids if ident in by_id]
        else:  # preserve the older full installed-app list for compatibility checks
            items = self.apps
        if scope == "":
            items = sorted(items, key=lambda a: (not a["favorite"], a["name"].lower() if not a["favorite"] else ""))
        return {"apps": items,
                "max_favorites": self.max_favorites}

    network = {
        "wifi": {"available": True, "enabled": True, "ssid": "Living room", "signal": 78, "ethernet": False,
                 "networks": [{"ssid": "Living room", "signal": 78, "secure": True, "active": True, "saved": True},
                              {"ssid": "Upstairs", "signal": 52, "secure": True, "active": False, "saved": False},
                              {"ssid": "Cafe guests", "signal": 31, "secure": False, "active": False, "saved": False}]},
        "bluetooth": {"available": True, "enabled": True, "scanning": False,
                      "devices": [{"address": "AA", "name": "Couch Speaker", "kind": "audio", "paired": True,
                                   "connected": True, "rssi": None, "battery": 80},
                                  {"address": "BB", "name": "Game pad", "kind": "gamepad", "paired": False,
                                   "connected": False, "rssi": -60, "battery": None}]}}

    def do_POST(self):
        # Only the apps commands act, on in-memory sample data; everything else stays disabled
        if urlsplit(self.path).path == "/api/commands":
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                req = {}
            action, params = req.get("action"), req.get("params") or {}
            if action == "app_favorite":
                app = next((a for a in self.apps if a["id"] == params.get("id")), None)
                if not app:
                    return self.json({"error": "Unknown app"}, 400)
                if params.get("favorite") and not app["favorite"] and sum(a["favorite"] for a in self.apps) >= self.max_favorites:
                    return self.json({"error": "Home is full: remove a favorite first"}, 400)
                app["favorite"] = bool(params.get("favorite"))
                type(self).apps_rev += 1
                return self.json(self.apps_payload())
            if action == "browse":                       # one page of 20 per row, three pages deep
                kind, genre, skip = params.get("type"), params.get("genre") or "Popular", int(params.get("skip") or 0)
                genres = {"movie": ["Action", "Comedy", "Drama", "Thriller", "Sci-Fi", "Horror", "Animation", "Documentary"],
                          "series": ["Drama", "Comedy", "Crime", "Animation", "Sci-Fi", "Mystery", "Documentary", "Reality-TV"]}[kind]
                time.sleep(0.3)
                items = [{"id": f"tt{kind}{genre}{n}", "type": kind, "name": f"{genre} title {n + 1}", "year": "2024",
                          "poster": None} for n in range(skip, skip + 20)] if skip < 60 else []
                return self.json({"result": {"items": items, "genres": genres}})
            if action in ("continue", "find"):
                conan = {"id": "tt0131179", "type": "series", "name": "Detective Conan", "year": "1996", "poster": None}
                return self.json({"result": {"items": [conan] if action != "continue" else []}})
            if action == "title":
                eps = [{"episode": n, "name": name, "released": f"1996-{1 + n // 4:02d}-{1 + n:02d}"} for n, name in
                       enumerate(["Roller Coaster Murder Case", "Company President's Daughter Kidnapping Case",
                                  "Idol's Secret Murder Case", "Coded Map of the City Case"], 1)]
                return self.json({"result": {"id": "tt0131179", "type": "series", "name": "Detective Conan", "year": "1996",
                                             "runtime": "24 min", "genres": ["Animation", "Mystery"],
                                             "description": "A high-school detective, shrunk into a child, solves cases.",
                                             "seasons": [{"season": 1, "episodes": eps}], "resume": 0,
                                             "arabic": {"enabled": True, "choice": type(self).arabic_choice}}})
            if action == "title_language":
                type(self).arabic_choice = params.get("choice") or "auto"
                return self.json({"result": {"choice": type(self).arabic_choice}})
            if action == "sources":
                rows = [("1080p · BluRay · 1.2 GB · ArabP2P · Arabic dub", "المحقق كونان مدبلج الحلقة 1", True),
                        ("720p · WEB-DL · 0.6 GB · ArabP2P · Arabic subtitles · Season pack", "Detective.Conan.S01.720p.Arabic.Subs", False),
                        ("1080p · BluRay · 1.4 GB · 214 seeds", "Detective.Conan.001.1080p.BluRay.x264", False),
                        ("720p · WEB-DL · 0.4 GB · 88 seeds", "Detective.Conan.E001.720p.WEB.H264", False)]
                time.sleep(0.6)
                return self.json({"result": {"sources": [{"label": l, "title": t, "pick": p, "info_hash": f"{i}" * 40}
                                                         for i, (l, t, p) in enumerate(rows, 1)]}})
            if action in ("wifi", "bluetooth"):          # Settings -> Network on sample data; connect/pair just flip it
                cmd, state = params.get("cmd"), self.network[action]
                message = ""
                if action == "wifi" and cmd == "connect":
                    for n in state["networks"]:
                        n["active"] = n["ssid"] == params.get("ssid")
                        n["saved"] = n["saved"] or n["active"]
                    state["ssid"], message = params.get("ssid"), "Connected to %s" % params.get("ssid")
                elif action == "wifi" and cmd == "forget":
                    for n in state["networks"]:
                        if n["ssid"] == params.get("ssid"):
                            n["active"] = n["saved"] = False
                    message = "Forgot %s" % params.get("ssid")
                elif cmd == "power":
                    state["enabled"] = bool(params.get("on"))
                elif action == "bluetooth" and cmd in ("connect", "disconnect", "forget"):
                    for d in state["devices"]:
                        if d["address"] == params.get("address"):
                            d["connected"] = cmd == "connect"
                            d["paired"] = cmd != "forget"
                            message = {"connect": "Connected to ", "disconnect": "Disconnected ", "forget": "Forgot "}[cmd] + d["name"]
                return self.json({"ok": True, "result": {action: state, "done": True, "message": message}})
            if action == "app_open":
                app = next((a for a in self.apps if a["id"] == params.get("id")), None)
                if not app:
                    return self.json({"error": "Unknown app"}, 400)
                return self.json({"app": app["id"], "phase": "opening"})
        self.json({"error": "Documentation preview: TV commands and settings changes are disabled."}, 403)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8876)
    ap.add_argument("--native-bridge", type=Path, help="Preview the Flutter app's bridge with inert native controls")
    ap.add_argument("--apps", type=int, default=12, help="How many sample PC apps the Apps sheet lists")
    ap.add_argument("--max-favorites", type=int, default=6)
    ap.add_argument("--music", action="store_true", help="Pretend a song is cast to the TV from YouTube Music")
    ap.add_argument("--youtube", action="store_true", help="Pretend YouTube plays on the TV (the Remote tab's YouTube overview)")
    ap.add_argument("--playing", action="store_true", help="Pretend an episode plays on the TV (the Now playing card)")
    ap.add_argument("--party", choices=("tower-tumble", "nexus-play"), help="Pretend this game is running on the TV (Join game card)")
    ap.add_argument("--firewall", action="store_true", help="With --party: the TV's firewall helper doesn't know the game's port yet")
    ap.add_argument("--desktop-app", action="store_true", help="Pretend a desktop app is selected on the TV (touchpad view)")
    args = ap.parse_args()
    Preview.apps = sample_apps(args.apps)
    Preview.max_favorites = args.max_favorites
    Preview.youtube = args.youtube
    Preview.music = args.music
    Preview.playing = args.playing
    Preview.party, Preview.firewall = args.party, args.firewall
    if args.desktop_app:
        Preview.desktop_app = next(a["id"] for a in Preview.apps if a["kind"] == "desktop")
    if args.native_bridge:
        Preview.native_bridge = args.native_bridge.resolve(strict=True)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Preview)
    print(f"Sample phone UI: http://127.0.0.1:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
