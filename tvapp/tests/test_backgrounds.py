"""Wallpaper modes and their libraries, settings round trip, phone actions/upload, and Home's source switching."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backgrounds  # noqa: E402
import widgets  # noqa: E402
import wallpapers  # noqa: E402
from gi.repository import GdkPixbuf  # noqa: E402
from test_torbox import TorboxCase, server  # noqa: E402


def image(path, w, h, fmt="png", rgb=0x336699ff):
    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, w, h)
    pb.fill(rgb)
    pb.savev(str(path), fmt, [], [])
    return Path(path)


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src = self.root / "src"
        self.src.mkdir()
        self.lib = backgrounds.Backgrounds(self.root / "data")

    def test_import_keeps_original_resolution_and_bytes(self):
        src = image(self.src / "Neon Stripes.png", 2560, 1440)
        r = self.lib.import_file(src)
        self.assertEqual(r["status"], "added")
        item = self.lib.next()
        self.assertEqual(item["source"], "retro")
        self.assertNotIn("reactive_paths", item)          # Home runs the analysis for Retro
        self.assertEqual(Path(item["path"]).read_bytes(), src.read_bytes())
        self.assertEqual(GdkPixbuf.Pixbuf.get_file_info(item["path"])[1:], (2560, 1440))
        self.assertEqual(self.lib.list()[0]["name"], "Neon Stripes")
        self.assertTrue(self.lib.thumb_path(r["id"]).is_file())

    def test_higher_resolution_replaces_in_place_and_smaller_is_kept(self):
        a = self.lib.import_file(image(self.src / "scallop.png", 1280, 720))
        small = self.lib.import_file(image(self.src / "scallop.jpg", 960, 540, "jpeg"))
        self.assertEqual(small, {"id": a["id"], "status": "kept"})
        before = Path(self.lib.next()["path"])
        big = self.lib.import_file(image(self.src / "scallop.bmp", 3840, 2160, "bmp"))
        self.assertEqual((big["id"], big["status"]), (a["id"], "replaced"))
        self.assertEqual(len(self.lib.list()), 1)
        self.assertEqual(self.lib.list()[0]["width"], 3840)
        self.assertFalse(before.exists() and before.suffix != Path(self.lib.next()["path"]).suffix)
        self.assertEqual(GdkPixbuf.Pixbuf.get_file_info(self.lib.next()["path"])[1:], (3840, 2160))

    def test_explicit_replace_and_identical_upload(self):
        a = self.lib.import_file(image(self.src / "one.png", 1920, 1080))
        same = self.lib.import_file(self.src / "one.png", "renamed.png")
        self.assertEqual(same["status"], "kept")
        r = self.lib.import_file(image(self.src / "other.png", 1600, 900, rgb=0xaa2200ff), replace=a["id"])
        self.assertEqual((r["id"], r["status"]), (a["id"], "replaced"))
        self.assertEqual(self.lib.list()[0]["width"], 1600)
        with self.assertRaises(backgrounds.BackgroundError):
            self.lib.import_file(self.src / "other.png", replace="0" * 12)

    def test_failures_are_readable_and_leave_library_unchanged(self):
        junk = self.src / "junk.png"
        junk.write_bytes(b"not an image at all")
        with self.assertRaisesRegex(backgrounds.BackgroundError, "isn't a picture"):
            self.lib.import_file(junk)
        with self.assertRaisesRegex(backgrounds.BackgroundError, "too small"):
            self.lib.import_file(image(self.src / "tiny.png", 200, 100))
        with self.assertRaises(backgrounds.BackgroundError):
            self.lib.import_file(self.src / "missing.png")
        self.assertEqual(self.lib.list(), [])
        self.assertIsNone(self.lib.next())

    def test_dropped_in_files_are_adopted_and_vanished_are_forgotten(self):
        self.lib.dir.mkdir(parents=True)
        image(self.lib.dir / "dropped.png", 1920, 1080)
        (self.lib.dir / "notes.txt").write_text("x")
        self.assertEqual([i["name"] for i in self.lib.list()], ["dropped"])
        (self.lib.dir / "dropped.png").unlink()
        self.assertEqual(self.lib.list(), [])

    def test_next_cycles_skips_switched_off_and_never_goes_empty(self):
        ids = [self.lib.import_file(image(self.src / ("p%d.png" % n), 1280 + n * 10, 720, rgb=0x10000000 * n + 0xff))["id"]
               for n in range(3)]
        seen = {self.lib.next()["id"] for _ in range(3)}
        self.assertEqual(seen, set(ids))
        for _ in range(4):
            self.assertIn(self.lib.next((ids[1],))["id"], (ids[0], ids[2]))
        self.assertEqual({self.lib.next(tuple(ids))["id"] for _ in range(6)}, set(ids))   # all off: show all

    def test_seed_imports_each_file_once_with_credits_and_respects_removal(self):
        assets = self.root / "assets"
        assets.mkdir()
        image(assets / "neon-grid.jpg", 1920, 1080, "jpeg")
        image(assets / "sun-set.jpg", 1920, 1080, "jpeg", rgb=0xcc5500ff)
        (assets / "credits.json").write_text(json.dumps({"sun-set.jpg": {"name": "Sunny", "credit": "A. Person · Unsplash"}}))
        self.assertEqual(self.lib.seed(assets), 2)
        self.assertEqual(sorted(i["name"] for i in self.lib.list()), ["Neon Grid", "Sunny"])
        self.assertEqual({i["caption"]: i["credit"] for i in self.lib.items()},
                         {"Neon Grid": backgrounds.CREDIT, "Sunny": "A. Person · Unsplash"})
        self.lib.remove(self.lib.list()[0]["id"])
        self.assertEqual(self.lib.seed(assets), 0)             # removed pictures stay removed
        image(assets / "later.jpg", 1920, 1080, "jpeg", rgb=0x112233ff)   # a newly bundled picture still arrives
        self.assertEqual(self.lib.seed(assets), 1)
        self.assertEqual(len(self.lib.list()), 2)

    def test_bundled_retro_set_is_large_and_widescreen(self):
        files = sorted(backgrounds.SEED_DIR.glob("*.jpg"))
        self.assertGreaterEqual(len(files), 20)
        for f in files:
            w, h = backgrounds.probe(f)[1:]
            self.assertGreaterEqual(w, 3400, f.name)                 # sharp on a 4K TV (a few photos are 3.5K)
            self.assertAlmostEqual(w / h, 16 / 9, delta=0.02, msg=f.name)

    def test_shipped_modes_are_widescreen_credited_and_seed_into_their_libraries(self):
        modes = wallpapers.Modes(self.root / "data")
        self.assertGreater(modes.seed(), 0)
        self.assertEqual(modes.seed(), 0)                         # each shipped picture arrives once
        for mid in wallpapers.BUILTIN_IDS[1:]:
            folder = wallpapers.ASSETS / mid
            credits = json.loads((folder / "credits.json").read_text())
            files = sorted(folder.glob("*.jpg"))
            self.assertGreaterEqual(len(files), 2, mid)
            self.assertEqual(set(credits), {f.name for f in files}, mid)   # every picture has its credit
            for f in files:
                fmt, width, height = backgrounds.probe(f)
                self.assertEqual(fmt, "jpeg")
                self.assertGreaterEqual(height, 1080, f.name)
                self.assertAlmostEqual(width / height, 16 / 9, delta=0.02, msg=f.name)
                self.assertTrue(credits[f.name].get("credit"), f.name)
            lib = modes.library(mid)
            self.assertEqual(len(lib.list()), len(files))
            provider_items = lib.items()
            self.assertTrue(all(i["source"] == mid and i["source_name"] == modes.name(mid) for i in provider_items))
            cycle = [lib.next()["path"] for _ in files]
            self.assertEqual(len(set(cycle)), len(files))
        self.assertEqual(modes.library("retro").dir, self.root / "data" / "retro")   # Retro keeps its old folder

    def test_rename_and_get(self):
        a = self.lib.import_file(image(self.src / "x.png", 1280, 720))
        self.assertEqual(self.lib.rename(a["id"], "  Sun\tset\n  over  bay "), "Sun set over bay")
        self.assertEqual(self.lib.list()[0]["name"], "Sun set over bay")
        self.assertTrue(Path(self.lib.get(a["id"])["path"]).is_file())
        self.assertIsNone(self.lib.get("../../etc"))
        for bad in ("", "   ", None, 5):
            with self.assertRaises(backgrounds.BackgroundError):
                self.lib.rename(a["id"], bad)
        with self.assertRaises(backgrounds.BackgroundError):
            self.lib.rename("0" * 12, "x")
        self.assertEqual(len(self.lib.rename(a["id"], "y" * 200)), backgrounds.NAME_MAX)


    def test_remove(self):
        a = self.lib.import_file(image(self.src / "x.png", 1280, 720))
        self.assertTrue(self.lib.remove(a["id"]))
        self.assertEqual(self.lib.list(), [])
        with self.assertRaises(backgrounds.BackgroundError):
            self.lib.remove(a["id"])

    def test_corrupt_index_recovers_by_rescanning(self):
        a = self.lib.import_file(image(self.src / "x.png", 1280, 720))
        self.lib.index_path.write_text("{bad json")
        self.assertEqual(len(self.lib.list()), 1)
        self.assertEqual(len(self.lib.list()), 1)


class ModesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.modes = wallpapers.Modes(self.data)

    def test_builtins_custom_rename_delete_restore(self):
        self.assertEqual([m["id"] for m in self.modes.list()], list(wallpapers.BUILTIN_IDS))
        mid = self.modes.create("Family")
        self.assertTrue(wallpapers.valid_mode_id(mid))
        self.assertEqual(self.modes.get(mid)["kind"], "library")
        with self.assertRaisesRegex(wallpapers.ModeError, "already"):
            self.modes.create("family")
        with self.assertRaisesRegex(wallpapers.ModeError, "already"):
            self.modes.rename("astro", "FAMILY")
        lib = self.modes.library(mid)
        lib.import_file(image(self.data / "a.png", 1280, 720))
        self.assertEqual(lib.dir, self.data / "backgrounds" / mid)
        self.modes.rename(mid, "Holidays")
        self.modes.rename("retro", "Arcade")
        self.assertEqual(self.modes.library(mid).items()[0]["source_name"], "Holidays")
        again = wallpapers.Modes(self.data)                      # another process sees the same registry
        self.assertEqual((again.name(mid), again.name("retro")), ("Holidays", "Arcade"))
        self.modes.delete("astro")
        self.assertNotIn("astro", [m["id"] for m in self.modes.list()])
        self.assertEqual(self.modes.removed(), ["astro"])
        self.modes.delete(mid)
        self.assertIsNone(self.modes.get(mid))
        self.assertFalse((self.data / "backgrounds" / mid).exists())   # one's own mode goes with its pictures
        self.assertIsNone(self.modes.library(mid))
        with self.assertRaisesRegex(wallpapers.ModeError, "Focus stays"):
            self.modes.delete(wallpapers.FOCUS)
        with self.assertRaises(wallpapers.ModeError):
            self.modes.delete(mid)
        self.assertEqual(self.modes.restore(), ["astro"])
        self.assertIn("astro", [m["id"] for m in self.modes.list()])

    def test_registry_survives_garbage_and_bounds_custom_modes(self):
        (self.data / "backgrounds").mkdir()
        self.modes.path.write_text(json.dumps({"names": {"retro": 5, "zzz": "x"}, "removed": ["photos", "astro", 3],
                                               "custom": [{"id": "../x", "name": "a"}, {"id": "retro", "name": "b"},
                                                          {"id": "uabc", "name": "Ok"}, "junk"]}))
        ids = [m["id"] for m in self.modes.list()]
        self.assertEqual(ids, ["photos", "retro", "topographic", "uabc"])
        self.modes.path.write_text("{bad")
        self.assertEqual(len(self.modes.list()), 4)
        for n in range(wallpapers.MAX_CUSTOM):
            self.modes.create("m%d" % n)
        with self.assertRaisesRegex(wallpapers.ModeError, "remove one first"):
            self.modes.create("one more")
        for bad in ("", "  ", None):
            with self.assertRaises(backgrounds.BackgroundError):
                self.modes.create(bad)

    def test_pictures_off_and_focus_feed(self):
        lib = self.modes.library("astro")
        ids = [lib.import_file(image(self.data / ("p%d.png" % n), 1280 + n, 720, rgb=n * 0x01000000 + 0xff))["id"]
               for n in range(2)]
        pics = self.modes.pictures("astro", [ids[0], "gone"])
        self.assertEqual({p["id"]: p["on"] for p in pics}, {ids[0]: False, ids[1]: True})
        self.assertTrue(all(p["on"] for p in self.modes.pictures("astro", ids)))   # all off counts as all on
        self.assertEqual(self.modes.pictures("nope"), [])
        focus = self.modes.focus()
        focus.dir.mkdir(parents=True)
        for n, pid in enumerate(("bing-1", "wikimedia-2")):
            image(focus.dir / (pid + ".jpg"), 1920, 1080, "jpeg", rgb=0x22446600 + n)
        focus._write_index({"checked": 0, "images": [{"id": "bing-1", "file": "bing-1.jpg", "caption": "Bay", "credit": "A",
                                                       "source": "bing", "added": 2},
                                                      {"id": "wikimedia-2", "file": "wikimedia-2.jpg", "caption": "",
                                                       "credit": "B", "source": "wikimedia", "added": 1}]})
        pics = self.modes.pictures("photos", ["bing-1"])
        self.assertEqual([(p["id"], p["name"], p["on"]) for p in pics],
                         [("bing-1", "Bay", False), ("wikimedia-2", "Photo of the day", True)])
        self.assertEqual({focus.next(("bing-1",))["id"] for _ in range(3)}, {"wikimedia-2"})
        self.assertTrue(self.modes.thumb_path("photos", "bing-1").is_file())
        self.assertIsNone(self.modes.thumb_path("photos", "nope"))


class ConfigTests(unittest.TestCase):
    def test_defaults_and_validation(self):
        cfg = widgets.parse_config({})
        self.assertEqual((cfg["background"], cfg["bg_off"]), ("topographic", {}))
        for bad in ("Retro", "../x", 5, None, ["retro"], "a"):
            self.assertEqual(widgets.parse_config({"background": bad})["background"], "topographic")
        self.assertEqual(widgets.parse_config({"background": "u1234abcd"})["background"], "u1234abcd")
        for bad in ("0123456789ab", 7, None, {"a": 1}):
            self.assertEqual(widgets.parse_config({"retro_off": bad})["bg_off"], {})
        # an older home.json: Retro's switches were in retro_off
        cfg = widgets.parse_config({"background": "retro",
                                    "retro_off": ["bbbbbbbbbbbb", "../../etc", 5, "aaaaaaaaaaaa", "bbbbbbbbbbbb"]})
        self.assertEqual((cfg["background"], cfg["bg_off"]), ("retro", {"retro": ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]}))
        cfg = widgets.parse_config({"retro_off": ["aaaaaaaaaaaa"], "bg_off": {"retro": [], "photos": ["bing-1", "x y"],
                                                                              "../m": ["a"], "astro": "no"}})
        self.assertEqual(cfg["bg_off"], {"retro": [], "photos": ["bing-1"]})     # bg_off wins once written
        self.assertEqual(widgets.off_update(widgets.parse_config({}), "astro", ["b", "a", "a"]),
                         {"bg_off": {"astro": ["a", "b"], "retro": []}})

    def test_round_trip_keeps_other_keys(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "home.json").write_text(json.dumps({"style": "bubbles", "display": {"output": "HDMI-1", "mode": "1920x1080"}}))
            cfg = widgets.save_keys(d, {"background": "retro", "bg_off": {"retro": ["0123456789ab"]}})
            self.assertEqual(cfg["background"], "retro")
            again = widgets.load_config(d)
            self.assertEqual((again["background"], again["bg_off"], again["style"]),
                             ("retro", {"retro": ["0123456789ab"]}, "bubbles"))
            raw = json.loads((Path(d) / "home.json").read_text())
            self.assertEqual(raw["display"]["mode"], "1920x1080")
            (Path(d) / "home.json").write_text("{corrupt")
            self.assertEqual(widgets.load_config(d)["background"], "topographic")


class PhoneTests(TorboxCase):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(server, "DATA", self.data)
        p.start()
        self.addCleanup(p.stop)
        self.c.modes = wallpapers.Modes(self.data)
        self.c.retro = self.c.modes.library("retro")
        self.src = self.data / "src"
        self.src.mkdir()

    def test_choose_theme_requires_pictures_and_persists(self):
        with self.assertRaisesRegex(ValueError, "Add a picture to Retro"):
            self.c.action("background_set", {"source": "retro"})
        r = self.c.retro.import_file(image(self.src / "a.png", 1280, 720))
        res = self.c.action("background_set", {"source": "retro"})
        self.assertEqual(res["background"]["source"], "retro")
        self.assertEqual(widgets.load_config(self.data)["background"], "retro")
        self.assertEqual(self.c.settings()["background"]["retro"][0]["id"], r["id"])
        self.assertEqual(self.c.action("background_set", {"source": "photos"})["background"]["source"], "photos")
        for bad in ({"source": "tv"}, {"source": 4}, {}):
            with self.assertRaises(ValueError):
                self.c.action("background_set", bad)

    def test_builtin_mode_selected_on_phone_is_used_on_home(self):
        import homescreen
        self.c.modes.seed()
        for source in wallpapers.BUILTIN_IDS[1:]:
            state = self.c.action("background_set", {"source": source})["background"]
            self.assertEqual((state["source"], state["wanted"]), (source, source))
            cfg = widgets.load_config(self.data)
            home = SimpleNamespace(bg_source=cfg["background"], bg_off=(), modes=self.c.modes, library=mock.Mock())
            provider, off = homescreen.AmbientHomeScreen.provider(home)
            self.assertEqual(off, ())
            self.assertEqual(provider.next()["source"], source)

    def test_own_modes_from_the_phone(self):
        res = self.c.action("bg_mode_create", {"name": "Family"})
        mid = res["created"]
        state = res["background"]
        mode = next(m for m in state["modes"] if m["id"] == mid)
        self.assertEqual((mode["name"], mode["count"], mode["builtin"], mode["cover"]), ("Family", 0, False, None))
        with self.assertRaisesRegex(ValueError, "Add a picture to Family"):
            self.c.action("background_set", {"source": mid})
        r = self.c.modes.library(mid).import_file(image(self.src / "kid.png", 1280, 720))
        self.c.action("background_set", {"source": mid})
        self.c.action("bg_rename", {"mode": mid, "id": r["id"], "name": "Beach day"})
        self.c.action("bg_mode_rename", {"mode": mid, "name": "Us"})
        state = self.c.settings()["background"]
        mode = next(m for m in state["modes"] if m["id"] == mid)
        self.assertEqual((mode["name"], mode["pictures"][0]["name"], mode["cover"], state["source"]),
                         ("Us", "Beach day", r["id"], mid))
        self.assertNotIn("path", mode["pictures"][0])             # no file paths go to the phone
        # copy into Retro, then delete the mode: Home falls back to Focus and the pictures go
        out = self.c.action("bg_copy", {"mode": mid, "id": r["id"], "to": "retro"})
        self.assertEqual(out["copied"]["status"], "added")
        self.assertEqual(self.c.action("bg_copy", {"mode": mid, "id": r["id"], "to": "retro"})["copied"]["status"], "kept")
        self.c.action("bg_toggle", {"mode": "retro", "id": out["copied"]["id"], "enabled": True})
        out = self.c.action("bg_mode_delete", {"mode": mid})["background"]
        self.assertEqual((out["source"], widgets.load_config(self.data)["background"]), ("photos", "photos"))
        self.assertFalse((self.data / "backgrounds" / mid).exists())
        for action, params in (("bg_mode_delete", {"mode": "photos"}), ("bg_mode_delete", {"mode": mid}),
                               ("bg_copy", {"mode": "retro", "id": out["retro"][0]["id"], "to": "photos"}),
                               ("bg_remove", {"mode": "photos", "id": "x"}), ("bg_mode_create", {"name": ""}),
                               ("bg_rename", {"mode": "retro", "id": "0" * 12, "name": "x"})):
            with self.assertRaises(ValueError, msg=action):
                self.c.action(action, params)
        self.c.action("bg_mode_delete", {"mode": "topographic"})
        state = self.c.action("bg_modes_restore", {})
        self.assertEqual(state["restored"], ["topographic"])

    def test_focus_photos_hide_and_save(self):
        focus = self.c.modes.focus()
        focus.dir.mkdir(parents=True)
        image(focus.dir / "bing-1.jpg", 1920, 1080, "jpeg")
        image(focus.dir / "bing-2.jpg", 1920, 1080, "jpeg", rgb=0x00ff00ff)
        focus._write_index({"checked": 0, "images": [
            {"id": "bing-1", "file": "bing-1.jpg", "caption": "Bay", "credit": "Ann", "source": "bing", "added": 2},
            {"id": "bing-2", "file": "bing-2.jpg", "caption": "Hill", "credit": "Bo", "source": "bing", "added": 1}]})
        self.c.action("bg_toggle", {"mode": "photos", "id": "bing-1", "enabled": False})
        self.assertEqual(widgets.load_config(self.data)["bg_off"]["photos"], ["bing-1"])
        with self.assertRaisesRegex(ValueError, "at least one"):
            self.c.action("bg_toggle", {"mode": "photos", "id": "bing-2", "enabled": False})
        out = self.c.action("bg_copy", {"mode": "photos", "id": "bing-1", "to": "astro"})
        saved = self.c.modes.library("astro").get(out["copied"]["id"])
        self.assertEqual((saved["name"], saved["credit"]), ("Bay", "Ann"))
        import homescreen
        home = SimpleNamespace(bg_source="photos", bg_off=("bing-1",), modes=self.c.modes, library=focus)
        provider, off = homescreen.AmbientHomeScreen.provider(home)
        self.assertEqual((provider, off), (focus, ("bing-1",)))
        self.assertEqual({provider.next(off)["id"] for _ in range(3)}, {"bing-2"})

    def test_all_on_by_default_and_toggle_round_trip(self):
        ids = [self.c.retro.import_file(image(self.src / ("p%d.png" % n), 1280 + n, 720, rgb=n * 0x01000000 + 0xff))["id"]
               for n in range(3)]
        self.assertTrue(all(i["on"] for i in self.c.settings()["background"]["retro"]))
        res = self.c.action("retro_toggle", {"id": ids[0], "enabled": False})
        self.assertEqual({i["id"]: i["on"] for i in res["background"]["retro"]}, {ids[0]: False, ids[1]: True, ids[2]: True})
        self.assertEqual(widgets.load_config(self.data)["bg_off"]["retro"], [ids[0]])
        self.c.action("retro_toggle", {"id": ids[1], "enabled": False})
        with self.assertRaisesRegex(ValueError, "at least one"):
            self.c.action("retro_toggle", {"id": ids[2], "enabled": False})
        self.assertEqual(sorted(widgets.load_config(self.data)["bg_off"]["retro"]), sorted(ids[:2]))
        self.c.action("bg_toggle", {"mode": "retro", "id": ids[0], "enabled": True})
        self.assertEqual(widgets.load_config(self.data)["bg_off"]["retro"], [ids[1]])
        for bad in ({"id": "0" * 12, "enabled": True}, {"id": ids[0], "enabled": "no"}, {"id": 3, "enabled": True}, {}):
            with self.assertRaises(ValueError):
                self.c.action("retro_toggle", bad)
        # the provider honours the switches
        seen = {self.c.retro.next(tuple(widgets.load_config(self.data)["bg_off"]["retro"]))["id"] for _ in range(6)}
        self.assertEqual(seen, {ids[0], ids[2]})

    def test_removing_the_last_picture_falls_back_to_photos(self):
        r = self.c.retro.import_file(image(self.src / "a.png", 1280, 720))
        self.c.action("background_set", {"source": "retro"})
        out = self.c.action("retro_remove", {"id": r["id"]})
        self.assertEqual(out["background"]["source"], "photos")
        self.assertEqual(out["background"]["wanted"], "retro")
        with self.assertRaises(ValueError):
            self.c.action("retro_remove", {"id": r["id"]})

    def test_upload_and_thumbnail_over_http(self):
        server.CONTROL = self.c
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        data = image(self.src / "up.png", 1920, 1080).read_bytes()
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(urllib.request.Request(base + "/api/retro/upload?name=a.png", data=data, method="POST"), timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        with mock.patch.object(server.Handler, "authorised", return_value=True):
            req = urllib.request.Request(base + "/api/retro/upload?name=Up%20Load.png", data=data, method="POST")
            got = json.loads(urllib.request.urlopen(req, timeout=10).read())
            self.assertEqual(got["result"]["status"], "added")
            bid = got["result"]["id"]
            stored = Path(self.c.retro.next()["path"])
            self.assertEqual(stored.read_bytes(), data)              # untouched, full resolution
            thumb = urllib.request.urlopen(base + "/api/retro/thumb/" + bid, timeout=5)
            self.assertEqual(thumb.headers["Content-Type"], "image/jpeg")
            bad = urllib.request.Request(base + "/api/retro/upload?name=x.png", data=b"nope" * 100, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            self.assertIn("isn't a picture", json.loads(ctx.exception.read())["error"])
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/api/retro/thumb/..%2F..%2Fetc", timeout=5)
            self.assertEqual(ctx.exception.code, 404)
            self.assertEqual(len(self.c.retro.list()), 1)
            # any library mode takes uploads; Focus and unknown modes don't
            mid = self.c.modes.create("Family")
            req = urllib.request.Request(base + "/api/bg/upload?mode=%s&name=f.png" % mid, data=data, method="POST")
            fid = json.loads(urllib.request.urlopen(req, timeout=10).read())["result"]["id"]
            self.assertEqual(self.c.modes.library(mid).list()[0]["id"], fid)
            thumb = urllib.request.urlopen(base + "/api/bg/thumb/%s/%s" % (mid, fid), timeout=5)
            self.assertEqual(thumb.headers["Content-Type"], "image/jpeg")
            for mode in ("photos", "nope"):
                req = urllib.request.Request(base + "/api/bg/upload?mode=%s&name=f.png" % mode, data=data, method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
            for bad in ("/api/bg/thumb/%s/nope" % mid, "/api/bg/thumb/zz..zz/%s" % fid, "/api/bg/thumb/photos/x"):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(base + bad, timeout=5)
                self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(list((self.data / "retro-incoming").iterdir()), [])


class HomeSwitchTests(unittest.TestCase):
    def home(self, retro_count):
        import homescreen
        retro = mock.Mock()
        retro.count.return_value = retro_count
        modes = mock.Mock()
        modes.get.side_effect = lambda mid: {"id": mid} if mid in ("photos", "retro") else None
        modes.library.side_effect = lambda mid: retro if mid == "retro" else None
        return homescreen, SimpleNamespace(bg_source="photos", bg_off=(), bg_gen=0, retro=retro, modes=modes,
                                           library=mock.Mock(), pending=("x",), loading=True, photo_due=5.0,
                                           preload=mock.Mock())

    def test_provider_choice_and_empty_retro_fallback(self):
        hs, h = self.home(2)
        self.assertEqual(hs.AmbientHomeScreen.provider(h), (h.library, ()))
        h.bg_off = ("bing-1",)
        self.assertEqual(hs.AmbientHomeScreen.provider(h), (h.library, ("bing-1",)))   # hidden Focus photos
        h.bg_source, h.bg_off = "retro", ("a" * 12,)
        self.assertEqual(hs.AmbientHomeScreen.provider(h), (h.retro, ("a" * 12,)))
        h.retro.count.return_value = 0
        self.assertEqual(hs.AmbientHomeScreen.provider(h), (h.library, ()))
        h.bg_source = "u-deleted"
        self.assertEqual(hs.AmbientHomeScreen.provider(h), (h.library, ()))

    def test_switch_drops_stale_loads_and_reloads(self):
        hs, h = self.home(1)
        hs.AmbientHomeScreen.set_background(h, "retro", ())
        self.assertEqual((h.bg_source, h.bg_gen, h.pending, h.loading, h.photo_due), ("retro", 1, None, False, 0.0))
        h.preload.assert_called_once()
        hs.AmbientHomeScreen.set_background(h, "retro", ())
        h.preload.assert_called_once()                          # unchanged: nothing to do
        hs.AmbientHomeScreen.set_background(h, "retro", ("a" * 12,))   # toggling a picture also reloads
        self.assertEqual(h.preload.call_count, 2)
        h.pending = ("fresh",)
        self.assertFalse(hs.AmbientHomeScreen.preloaded(h, {}, object(), 0))
        self.assertEqual(h.pending, ("fresh",))                 # the stale result was ignored

    def test_circuit_paths_only_for_retro_items(self):
        import homescreen
        with tempfile.TemporaryDirectory() as d, mock.patch.object(homescreen, "traced_paths", return_value=[[(0, 0), (1, 1)]]) as tp, \
                mock.patch.object(homescreen, "load_surface", return_value=(mock.Mock(), mock.Mock())), \
                mock.patch.object(homescreen, "traced", return_value=None), \
                mock.patch.object(homescreen, "surface_palette", return_value=None), \
                mock.patch.object(homescreen.GLib, "idle_add") as idle, \
                mock.patch.object(homescreen.threading, "Thread", side_effect=lambda target, daemon: SimpleNamespace(start=target)):
            for source, expect in (("retro", [[(0, 0), (1, 1)]]), ("bing", [])):
                prov = mock.Mock()
                prov.next.return_value = {"path": "/p.png", "source": source}
                h = SimpleNamespace(style="network", viz_on=True, shell=SimpleNamespace(sw=1920, sh=1080), loading=False,
                                    bg_gen=0, retro=mock.Mock(), library=prov, preloaded=None)
                h.provider = lambda prov=prov: (prov, ())
                homescreen.AmbientHomeScreen.preload(h)
                item = idle.call_args[0][1]
                self.assertEqual(item["reactive_paths"], expect)


if __name__ == "__main__":
    unittest.main()
