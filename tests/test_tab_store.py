"""Unit tests for tab_store.py (offset parsing, symlink-safe atomic JSON writes, import/remove)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import gp_parser
import tab_store
from tests.test_gp_parser import RICH_GPIF_XML


def _write_valid_gp(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Content/score.gpif", RICH_GPIF_XML)
    return path


class TestTabStore(unittest.TestCase):
    def test_fmt_and_parse_offset(self):
        self.assertEqual(tab_store.fmt_offset(0.0), "+0.00s")
        self.assertEqual(tab_store.fmt_offset(-0.0), "+0.00s")
        self.assertEqual(tab_store.fmt_offset(1.25), "+1.25s")
        self.assertEqual(tab_store.fmt_offset(-0.35), "-0.35s")

        self.assertEqual(tab_store.parse_offset(" +1.25s "), 1.25)
        self.assertEqual(tab_store.parse_offset("-0.5"), -0.5)
        self.assertEqual(tab_store.parse_offset("0"), 0.0)
        self.assertEqual(tab_store.parse_offset("999"), 600.0)
        self.assertEqual(tab_store.parse_offset("-999s"), -600.0)
        self.assertIsNone(tab_store.parse_offset(""))
        self.assertIsNone(tab_store.parse_offset("abc"))
        self.assertIsNone(tab_store.parse_offset("nan"))
        self.assertIsNone(tab_store.parse_offset("inf"))

    def test_symlink_safe_atomic_writes_preserve_fields(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            real = td / "real_songs.json"
            link = td / "songs.json"
            initial = {
                "preset_links": {"UUID-1": "pneuma"},
                "songs": [
                    {"slug": "pneuma", "title": "Tool - Pneuma", "timeline": [{"time": 0, "scene": 1}]},
                    {"slug": "schism", "title": "Tool - Schism", "timeline": []},
                ],
            }
            real.write_text(json.dumps(initial, indent=2) + "\n")
            os.symlink(real, link)

            cleaned = tab_store.save_song_tabs(link, "pneuma", {
                "file": "pneuma/tab.gp",
                "songsterr_url": " https://www.songsterr.com/a/wsa/tool-pneuma-bass-tab-s455101 ",
                "default_part": 0,
                "offset": 0.256,
                "unroll_repeats": True,
                "sync_anchors": [{"bar": 1, "pass": 0, "time": 1.234}],
            })
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), real.resolve())
            self.assertEqual(cleaned["offset"], 0.26)
            self.assertEqual(cleaned["sync_anchors"], [{"bar": 1, "pass": 1, "time": 1.23}])

            tab_store.save_preset_tab_part(link, "UUID-1", 2)
            self.assertTrue(link.is_symlink())

            cfg = json.loads(real.read_text())
            self.assertEqual(cfg["preset_links"], {"UUID-1": "pneuma"})
            self.assertEqual(cfg["songs"][0]["timeline"], [{"time": 0, "scene": 1}])
            self.assertEqual(cfg["songs"][1]["slug"], "schism")
            self.assertEqual(tab_store.get_preset_tab_part(cfg, "UUID-1"), 2)
            tcfg = tab_store.get_song_tabs_cfg(cfg, "pneuma")
            self.assertEqual(tcfg["file"], "pneuma/tab.gp")
            self.assertTrue(tcfg["unroll_repeats"])

            # Empty cleanup removes "tabs" key entirely while preserving symlink
            tab_store.save_song_tabs(link, "pneuma", {"offset": 0.0, "unroll_repeats": False})
            self.assertTrue(link.is_symlink())
            cfg2 = json.loads(real.read_text())
            self.assertNotIn("tabs", cfg2["songs"][0])
            self.assertEqual(tab_store.get_song_tabs_cfg(cfg2, "pneuma"), {})

    def test_import_replace_validate_and_remove_tab_file(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            songs_dir = td / "songs"
            src_dir = td / "src"
            src_dir.mkdir()

            gp_src = _write_valid_gp(src_dir / "my.gp")
            rel = tab_store.import_tab_file(songs_dir, "pneuma", gp_src)
            self.assertEqual(rel, "pneuma/tab.gp")
            self.assertTrue((songs_dir / "pneuma" / "tab.gp").is_file())

            # Invalid import fails before touching existing valid file
            bad = src_dir / "corrupt.gpx"
            bad.write_bytes(b"garbage")
            with self.assertRaises(gp_parser.TabParseError):
                tab_store.import_tab_file(songs_dir, "pneuma", bad)
            self.assertTrue((songs_dir / "pneuma" / "tab.gp").is_file())

            # Unsupported extension raises
            txt = src_dir / "tab.txt"
            txt.write_text("x")
            with self.assertRaises(gp_parser.TabParseError):
                tab_store.import_tab_file(songs_dir, "pneuma", txt)

            # Importing a valid .gpx replaces and removes stale tab.gp
            from tests.test_gp_parser import _make_bcfs
            gpx_src = src_dir / "new.gpx"
            gpx_src.write_bytes(_make_bcfs(RICH_GPIF_XML))
            rel2 = tab_store.import_tab_file(songs_dir, "pneuma", gpx_src)
            self.assertEqual(rel2, "pneuma/tab.gpx")
            self.assertFalse((songs_dir / "pneuma" / "tab.gp").exists())
            self.assertTrue((songs_dir / "pneuma" / "tab.gpx").is_file())

            # Path traversal outside songs_dir is refused
            outside = td / "secret.gp"
            outside.write_bytes(b"keep")
            self.assertFalse(tab_store.remove_tab_file(songs_dir, "../secret.gp"))
            self.assertTrue(outside.is_file())

            # Valid remove deletes file inside songs_dir
            self.assertTrue(tab_store.remove_tab_file(songs_dir, rel2))
            self.assertFalse((songs_dir / "pneuma" / "tab.gpx").exists())
            self.assertFalse(tab_store.remove_tab_file(songs_dir, rel2))


if __name__ == "__main__":
    unittest.main()
