import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import song_store


class SongStoreTest(unittest.TestCase):
    def test_infer_instrument_from_bank(self):
        self.assertEqual(song_store.infer_instrument_from_bank("AI Bass"), "bass")
        self.assertEqual(song_store.infer_instrument_from_bank("AI Guitar"), "guitar")
        self.assertEqual(song_store.infer_instrument_from_bank("My Guitar Bank"), "guitar")
        self.assertEqual(song_store.infer_instrument_from_bank(""), "bass")
        self.assertEqual(song_store.infer_instrument_from_bank("Custom"), "bass")

    def test_parse_song_timelines_legacy_and_new(self):
        legacy = {"timeline": [{"time": 10, "scene": 2, "label": "Verse"}, {"time": 0, "scene": 1}]}
        parsed = dict(song_store.parse_song_timelines(legacy))
        self.assertEqual(parsed["bass"], ((0.0, 1, "Scene 1"), (10.0, 2, "Verse")))
        self.assertEqual(parsed["guitar"], ())

        modern = {
            "timelines": {
                "bass": [{"time": 0, "scene": 1, "label": "Intro"}],
                "guitar": [{"time": 5.5, "scene": 3, "label": "Lead"}],
            }
        }
        parsed2 = dict(song_store.parse_song_timelines(modern))
        self.assertEqual(parsed2["bass"], ((0.0, 1, "Intro"),))
        self.assertEqual(parsed2["guitar"], ((5.5, 3, "Lead"),))

    def test_save_timeline_migrates_legacy_and_preserves_other_fields(self):
        with tempfile.TemporaryDirectory() as td:
            songs_json = Path(td) / "songs.json"
            songs_json.write_text(
                json.dumps(
                    {
                        "preset_links": {"UUID-1": "pneuma"},
                        "preset_tab_parts": {"UUID-1": 0},
                        "songs": [
                            {
                                "slug": "pneuma",
                                "title": "Tool - Pneuma",
                                "timeline": [{"time": 0, "scene": 1, "label": "Intro"}],
                                "tabs": {"file": "pneuma/tab.gp", "offset": 0.78},
                            }
                        ],
                    }
                )
            )
            link = Path(td) / "songs_link.json"
            link.symlink_to(songs_json)

            song_store.save_song_timeline_to_file(
                link, "pneuma", [(12.25, 2, "Riff")], instrument="guitar"
            )
            self.assertTrue(link.is_symlink())
            raw = json.loads(songs_json.read_text())
            self.assertEqual(raw["preset_tab_parts"], {"UUID-1": 0})
            entry = raw["songs"][0]
            self.assertNotIn("timeline", entry)
            self.assertEqual(entry["tabs"], {"file": "pneuma/tab.gp", "offset": 0.78})
            self.assertEqual(entry["timelines"]["bass"], [{"time": 0, "scene": 1, "label": "Intro"}])
            self.assertEqual(entry["timelines"]["guitar"], [{"time": 12.25, "scene": 2, "label": "Riff"}])

            # Updating bass must not clobber guitar
            song_store.save_song_timeline_to_file(
                link, "pneuma", [(0, 1, "Opening"), (30, 4, "Climax")], instrument="bass"
            )
            raw2 = json.loads(songs_json.read_text())
            entry2 = raw2["songs"][0]
            self.assertEqual(
                entry2["timelines"]["bass"],
                [{"time": 0, "scene": 1, "label": "Opening"}, {"time": 30, "scene": 4, "label": "Climax"}],
            )
            self.assertEqual(entry2["timelines"]["guitar"], [{"time": 12.25, "scene": 2, "label": "Riff"}])

    def test_discover_song_tracks_auto_discovers_all_nine_flacs(self):
        with tempfile.TemporaryDirectory() as td:
            songs_dir = Path(td)
            p_dir = songs_dir / "pneuma"
            p_dir.mkdir()
            for mode in song_store.ALL_TRACK_MODES:
                (p_dir / f"{mode}.flac").write_bytes(b"fLaC")
            entry = {
                "slug": "pneuma",
                "tracks": {
                    "full": "pneuma/full.flac",
                    "no_bass": "pneuma/no_bass.flac",
                    "bass": "pneuma/bass.flac",
                },
            }
            discovered = song_store.discover_song_tracks(songs_dir, entry)
            self.assertEqual([m for m, _ in discovered], list(song_store.ALL_TRACK_MODES))

            # Missing full returns empty tuple
            (p_dir / "full.flac").unlink()
            self.assertEqual(song_store.discover_song_tracks(songs_dir, entry), ())

    def test_resolve_mix_mode_for_instrument(self):
        all_modes = list(song_store.ALL_TRACK_MODES)
        self.assertEqual(song_store.resolve_mix_mode_for_instrument("full", "guitar", all_modes), "full")
        self.assertEqual(song_store.resolve_mix_mode_for_instrument("no_bass", "guitar", all_modes), "no_guitar")
        self.assertEqual(song_store.resolve_mix_mode_for_instrument("bass", "drums", all_modes), "drums")
        self.assertEqual(song_store.resolve_mix_mode_for_instrument("no_drums", "vocals", all_modes), "no_vocals")
        # Fallback to full when target instrument mix missing
        bass_only = ["full", "no_bass", "bass"]
        self.assertEqual(song_store.resolve_mix_mode_for_instrument("bass", "guitar", bass_only), "full")
        self.assertEqual(song_store.resolve_mix_mode_for_instrument("no_bass", "guitar", bass_only), "full")
        self.assertEqual(song_store.pick_default_mix_instrument("guitar", bass_only), "bass")
        self.assertEqual(song_store.pick_default_mix_instrument("guitar", all_modes), "guitar")

    def test_song_linked_presets_classifies_bass_and_guitar(self):
        cfg = {
            "preset_links": {
                "BASS-1": "pneuma",
                "OTHER-1": "schism",
            }
        }
        entry = {"slug": "pneuma", "title": "Tool - Pneuma", "match": ["tool - pneuma"]}
        all_presets = [
            ("Tool - Pneuma - GPT", "BASS-1", "AI Bass"),
            ("Tool - Pneuma - Gemini Neon High", "BASS-2", "AI Bass"),
            ("Tool - Pneuma", "NON-AI", "Bank 1"),
            ("Tool - Pneuma - Other Link", "OTHER-1", "AI Guitar"),
        ]
        linked = dict(song_store.song_linked_presets(cfg, entry, all_presets))
        # BASS-1 (explicit) and BASS-2 (auto AI Bass '<title> - <model>') match;
        # Bank 1 loose prefix and OTHER-1 (explicitly linked to schism) do not.
        self.assertEqual([p[1] for p in linked["bass"]], ["BASS-2", "BASS-1"])
        self.assertEqual(linked["guitar"], ())

        all_presets.append(("Tool - Pneuma - Lead Model", "GTR-1", "AI Guitar"))
        linked2 = dict(song_store.song_linked_presets(cfg, entry, all_presets))
        self.assertEqual([p[1] for p in linked2["guitar"]], ["GTR-1"])

    def test_extract_preset_model_suffix_and_short_label(self):
        self.assertEqual(
            song_store.extract_preset_model_suffix(
                "Tool - Pneuma - Gemini Neon High", "Tool - Pneuma"
            ),
            "Gemini Neon High",
        )
        self.assertEqual(
            song_store.extract_preset_model_suffix(
                "Tool - Forty Six & 2 - GPT-6.3 Astra Medium",
                "Tool - Forty Six & 2",
                ["tool - forty six"],
            ),
            "GPT-6.3 Astra Medium",
        )
        self.assertIsNone(
            song_store.extract_preset_model_suffix("Tool - Pneuma", "Tool - Pneuma")
        )
        self.assertEqual(
            song_store.preset_short_label("Justin Chancellor", "Tool - Pneuma"),
            "Justin Chancellor",
        )

    def test_list_ai_bank_presets_filters_placeholders_and_non_ai(self):
        all_presets = [
            ("Tool - Pneuma - Gemini", "B1", "AI Bass"),
            ("Zzz 3", "B2", "AI Bass"),
            ("Tool - Schism - Lead", "G1", "AI Guitar"),
            ("Zzz 1", "G2", "AI Guitar"),
            ("Factory Clean", "F1", "Bank 1"),
        ]
        self.assertEqual(
            [p[1] for p in song_store.list_ai_bank_presets(all_presets)],
            ["B1", "G1"],
        )
        self.assertEqual(
            [p[1] for p in song_store.list_ai_bank_presets(all_presets, instrument="guitar")],
            ["G1"],
        )
        self.assertEqual(
            [p[1] for p in song_store.list_ai_bank_presets(all_presets, include_placeholders=True)],
            ["B1", "B2", "G1", "G2"],
        )

    def test_midi_program_change_parse_and_build(self):
        raw = {
            "control_number": {"0": ["switch.scene1"]},
            "enabled": True,
            "listen_channels": [1, 2],
            "program_change": {
                "5": [{"bank_id": "BANK-A", "behavior": "preset.goto", "preset_id": "P1"}],
            },
        }
        updated = song_store.build_midi_program_changes(
            raw, [("BANK-A", "P1"), ("BANK-A", "P2"), ("BANK-B", "P3")]
        )
        self.assertEqual(updated["control_number"], {"0": ["switch.scene1"]})
        self.assertEqual(updated["listen_channels"], [1, 2])
        pc_map = song_store.parse_midi_program_changes(updated)
        self.assertEqual(pc_map, {"P1": 5, "P2": 0, "P3": 1})
        self.assertEqual(
            updated["program_change"]["0"],
            [{"bank_id": "BANK-A", "behavior": "preset.goto", "preset_id": "P2"}],
        )

    def test_list_playable_songs_includes_unregistered_folders(self):
        with tempfile.TemporaryDirectory() as td:
            songs_dir = Path(td)
            (songs_dir / "pneuma").mkdir()
            (songs_dir / "pneuma/full.flac").write_bytes(b"fLaC")
            (songs_dir / "my-jam").mkdir()
            (songs_dir / "my-jam/full.flac").write_bytes(b"fLaC")
            (songs_dir / "my-jam/guitar.flac").write_bytes(b"fLaC")
            (songs_dir / "empty-dir").mkdir()
            cfg = {
                "preset_links": {"B-1": "pneuma"},
                "songs": [{"slug": "pneuma", "title": "Tool - Pneuma", "duration": 714.0}],
            }
            all_presets = [("Tool - Pneuma", "B-1", "AI Bass")]
            songs = song_store.list_playable_songs(cfg, songs_dir, all_presets)
            self.assertEqual([s["slug"] for s in songs], ["pneuma", "my-jam"])
            self.assertTrue(songs[0]["linked_presets"]["bass"])
            self.assertFalse(songs[0]["linked_presets"]["guitar"])
            self.assertEqual(songs[1]["title"], "My Jam")
            self.assertEqual([m for m, _ in songs[1]["tracks"]], ["full", "guitar"])

    def test_link_preset_to_song_symlink_safe(self):
        with tempfile.TemporaryDirectory() as td:
            songs_json = Path(td) / "songs.json"
            songs_json.write_text(
                json.dumps(
                    {
                        "preset_links": {"OLD": "pneuma"},
                        "preset_tab_parts": {"OLD": 0},
                        "songs": [
                            {
                                "slug": "pneuma",
                                "title": "Tool - Pneuma",
                                "tabs": {"file": "pneuma/tab.gp"},
                                "timelines": {"bass": [{"time": 0, "scene": 1}], "guitar": []},
                            }
                        ],
                    }
                )
            )
            link = Path(td) / "songs_link.json"
            link.symlink_to(songs_json)

            song_store.link_preset_to_song(link, "GTR-1", "pneuma", "Tool - Pneuma")
            song_store.link_preset_to_song(link, "GTR-2", "new-jam", "New Jam")
            self.assertTrue(link.is_symlink())
            raw = json.loads(songs_json.read_text())
            self.assertEqual(raw["preset_links"]["OLD"], "pneuma")
            self.assertEqual(raw["preset_links"]["GTR-1"], "pneuma")
            self.assertEqual(raw["preset_links"]["GTR-2"], "new-jam")
            self.assertEqual(raw["preset_tab_parts"], {"OLD": 0})
            self.assertEqual(raw["songs"][0]["tabs"], {"file": "pneuma/tab.gp"})
            self.assertEqual(raw["songs"][1]["slug"], "new-jam")


if __name__ == "__main__":
    unittest.main()
