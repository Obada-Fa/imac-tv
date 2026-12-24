"""python3 -m unittest discover -s scripts -p 'test_nexus_play_kit.py'"""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nexus_play_kit as kit

OLD, NEW = "a" * 40, "b" * 40


def write_kit(folder, commit, **changes):
    folder.mkdir(parents=True)
    data = {"id": "nexus-play", "name": "Nexus Play", "version": "0.1.0+" + commit[:7], "minNode": "22.12.0",
            "start": ["server.js"], "port": 8091, "health": "/health", "host": "/host", "join": "/"}
    (folder / "kit.json").write_text(json.dumps(dict(data, **changes)))
    (folder / "server.js").write_text("// server\n")


class NexusPlayKitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "repo"
        write_kit(self.root / kit.KIT, OLD)
        (self.root / kit.KIT / "old.js").write_text("old")
        (self.root / ".gitignore").write_text("build/\n__pycache__/\n")
        for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "old"]):
            kit.git(self.root, *args)

    def built(self, **changes):
        folder = self.tmp / "built"
        write_kit(folder, NEW, **changes)
        return folder

    def test_the_same_commit_needs_nothing(self):
        self.assertFalse(kit.needed(OLD, self.root))
        self.assertTrue(kit.needed(NEW, self.root))

    def test_a_new_version_replaces_the_folder(self):
        folder = self.built()
        (folder / "www/build").mkdir(parents=True)
        (folder / "www/build/page.js").write_text("new")
        kit.replace(folder, NEW, self.root)
        staged = kit.git(self.root, "diff", "--cached", "--name-status", "--no-renames").split("\n")
        self.assertIn("D\t%s/old.js" % kit.KIT, staged)
        self.assertIn("A\t%s/www/build/page.js" % kit.KIT, staged)
        self.assertFalse((self.root / kit.KIT / "old.js").exists())

    def refused(self, folder):
        with self.assertRaises(kit.Refused):
            kit.replace(folder, NEW, self.root)
        self.assertEqual(kit.git(self.root, "status", "--porcelain"), "")

    def test_a_symlink_is_refused(self):
        folder = self.built()
        (folder / "link").symlink_to("server.js")
        self.refused(folder)

    def test_wrong_kit_json_is_refused(self):
        for changes in ({"id": "other"}, {"port": 8092}, {"start": ["other.js"]}, {"health": "http://x"},
                        {"version": "0.1.0+" + NEW[:7] + "-changed"}, {"version": "0.1.0+nogit"},
                        {"version": "0.1.0+" + OLD[:7]}):
            with self.subTest(changes):
                self.refused(self.built(**changes))
                shutil.rmtree(self.tmp / "built")

    def test_hidden_files_and_too_much_are_refused(self):
        folder = self.built()
        (folder / ".gitattributes").write_text("* text")
        self.refused(folder)
        (folder / ".gitattributes").unlink()
        with (folder / "big").open("wb") as out:
            out.truncate(kit.MAX_BYTES + 1)
        self.refused(folder)

    def test_a_change_outside_the_kit_stops_it(self):
        (self.root / "stray").write_text("x")
        with self.assertRaises(kit.Refused):
            kit.replace(self.built(), NEW, self.root)


if __name__ == "__main__":
    unittest.main()
