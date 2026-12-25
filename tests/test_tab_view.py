"""GTK4 + Cairo tests for TabCanvas layout, rendering, click-to-seek, loop shading, and auto-follow."""

from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import gp_parser
from tab_view import TabCanvas
from tests.test_gp_parser import RICH_GPIF_XML


def _render_bytes(canvas: TabCanvas, width: int, height: int) -> bytes:
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    cr = cairo.Context(surf)
    canvas._draw(canvas, cr, width, height)
    surf.flush()
    return bytes(surf.get_data())


class TestTabCanvas(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rich.gp"
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("Content/score.gpif", RICH_GPIF_XML)
            cls.score = gp_parser.parse_tab_file(p)
        cls.slots = gp_parser.build_playback_slots(cls.score)

    def test_layout_rolled_vs_unrolled_across_widths(self):
        tc = TabCanvas()
        bass = self.score.parts[0]
        for w in (336, 700, 962):
            tc.set_data(bass, self.slots, unroll=False)
            tc._ensure_layout(w)
            self.assertEqual(len(tc._cells), 4)
            self.assertGreaterEqual(len(tc._rows), 1)
            for r in tc._rows:
                self.assertLessEqual(len(r), 4)
            speeds = [c.w / (c.slot.end_time - c.slot.start_time) for c in tc._cells]
            for c in tc._cells:
                self.assertGreater(c.w, 0.0)
                self.assertLessEqual(c.x + c.w, w + 1.0)
            for s in speeds[1:]:
                self.assertAlmostEqual(s, speeds[0], places=4)

            tc.set_data(bass, self.slots, unroll=True)
            tc._ensure_layout(w)
            self.assertEqual(len(tc._cells), 5)
            self.assertEqual(tc._cells[2].pass_num, 2)
            for r in tc._rows:
                self.assertLessEqual(len(r), 4)
            speeds_u = [c.w / (c.slot.end_time - c.slot.start_time) for c in tc._cells]
            for s in speeds_u[1:]:
                self.assertAlmostEqual(s, speeds_u[0], places=4)

    def test_render_all_part_types_and_pixel_diffs(self):
        tc = TabCanvas()
        # Empty part renders safely
        raw_empty = _render_bytes(tc, 700, 180)
        self.assertEqual(len(raw_empty), 700 * 180 * 4)

        for part in self.score.parts:
            tc.set_data(part, self.slots, unroll=False)
            tc.set_state(0.5, None)
            px_a = _render_bytes(tc, 700, 220)
            self.assertNotEqual(px_a, raw_empty)

            # Moving playhead updates rendered pixels
            tc.set_state(1.4, None)
            px_b = _render_bytes(tc, 700, 220)
            self.assertNotEqual(px_a, px_b)

            # Adding loop highlight updates rendered pixels
            tc.set_state(1.4, (0.0, 2.5))
            px_c = _render_bytes(tc, 700, 220)
            self.assertNotEqual(px_b, px_c)

        # Unrolled rendering
        tc.set_data(self.score.parts[0], self.slots, unroll=True)
        tc.set_state(4.5, (2.0, 6.0))
        px_u = _render_bytes(tc, 700, 260)
        self.assertNotEqual(px_u, raw_empty)

    def test_click_to_seek_and_auto_follow_state(self):
        seeks: list[float] = []
        follow_events: list[bool] = []
        tc = TabCanvas(
            on_seek=lambda t: seeks.append(t),
            on_follow_changed=lambda f: follow_events.append(f),
        )
        tc.set_data(self.score.parts[0], self.slots, unroll=False)
        tc._ensure_layout(700)
        tc.set_auto_follow(False)
        self.assertFalse(tc.get_auto_follow())
        self.assertEqual(follow_events[-1], False)

        # Clicking bar 0 start while near second pass picks second pass start time and restores auto-follow
        tc.set_state(4.2, None)
        c0 = tc._cells[0]
        c1 = tc._rows[0][1] if len(tc._rows[0]) > 1 else None
        x0, x1 = tc._bar_x_span(c0, c1)
        tc._on_click(None, 1, x0, c0.y + c0.h / 2.0)
        self.assertTrue(tc.get_auto_follow())
        self.assertEqual(follow_events[-1], True)
        self.assertAlmostEqual(seeks[-1], self.slots[2].start_time, places=6)

        # Clicking mid-bar seeks proportionally and round-trips through _playhead_x
        mid_x = (x0 + x1) / 2.0
        tc._on_click(None, 1, mid_x, c0.y + c0.h / 2.0)
        expected_mid = (self.slots[2].start_time + self.slots[2].end_time) / 2.0
        self.assertAlmostEqual(seeks[-1], expected_mid, places=6)
        frac = (seeks[-1] - self.slots[2].start_time) / (self.slots[2].end_time - self.slots[2].start_time)
        self.assertAlmostEqual(tc._playhead_x(c0, frac, c1), mid_x, places=6)

        # Unrolled click mid-bar seeks exact proportional position inside slot
        tc.set_data(self.score.parts[0], self.slots, unroll=True)
        tc._ensure_layout(700)
        c2 = tc._cells[2]
        r2 = tc._rows[c2.row_idx]
        idx2 = r2.index(c2)
        n2 = r2[idx2 + 1] if idx2 + 1 < len(r2) else None
        ux0, ux1 = tc._bar_x_span(c2, n2)
        tc._on_click(None, 1, ux0 + 0.25 * (ux1 - ux0), c2.y + c2.h / 2.0)
        expected_q = self.slots[2].start_time + 0.25 * (self.slots[2].end_time - self.slots[2].start_time)
        self.assertAlmostEqual(seeks[-1], expected_q, places=6)
        self.assertIsNotNone(tc.get_active_slot())

    def test_cell_in_loop_rolled_and_unrolled(self):
        tc = TabCanvas()
        tc.set_data(self.score.parts[0], self.slots, unroll=False)
        tc._ensure_layout(700)
        tc.set_state(0.5, (0.0, 2.0))
        self.assertTrue(tc._cell_in_loop(tc._cells[0]))
        self.assertFalse(tc._cell_in_loop(tc._cells[1]))

        tc.set_data(self.score.parts[0], self.slots, unroll=True)
        tc._ensure_layout(700)
        tc.set_state(4.2, (4.0, 6.0))
        self.assertFalse(tc._cell_in_loop(tc._cells[0]))
        self.assertTrue(tc._cell_in_loop(tc._cells[2]))
        self.assertFalse(tc._cell_in_loop(tc._cells[3]))

    def test_playhead_barline_continuity(self):
        tc = TabCanvas()
        tc.set_data(self.score.parts[0], self.slots, unroll=False)
        tc._ensure_layout(720)
        checked_pairs = 0
        for row in tc._rows:
            for i in range(len(row) - 1):
                c0 = row[i]
                c1 = row[i + 1]
                c2 = row[i + 2] if i + 2 < len(row) else None
                end_x = tc._playhead_x(c0, 1.0, c1)
                start_x = tc._playhead_x(c1, 0.0, c2)
                self.assertAlmostEqual(end_x, start_x, places=6)
                checked_pairs += 1
            last_c = row[-1]
            self.assertAlmostEqual(tc._playhead_x(last_c, 1.0, None), last_c.x + last_c.w - 1.0, places=6)
        self.assertGreater(checked_pairs, 0)
        # Render playhead right across the first barline cleanly
        tc.set_state(self.slots[0].end_time - 0.01, None)
        px = _render_bytes(tc, 720, 220)
        self.assertEqual(len(px), 720 * 220 * 4)

    def test_viewport_culling_renders_scrolled_rows(self):
        tc = TabCanvas()
        tc.set_data(self.score.parts[0], self.slots, unroll=False)
        tc._ensure_layout(336)  # wraps into multiple rows
        self.assertGreaterEqual(len(tc._rows), 2)
        last_row_y = tc._rows[-1][0].y
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 336, 120)
        cr = cairo.Context(surf)
        cr.translate(0.0, -last_row_y + 8.0)
        cr.rectangle(0.0, last_row_y - 8.0, 336.0, 120.0)
        cr.clip()
        tc._draw(tc, cr, 336, int(last_row_y + 140.0))
        surf.flush()
        # Blank surface comparison (must have rendered visible scrolled row)
        blank = cairo.ImageSurface(cairo.FORMAT_ARGB32, 336, 120)
        bcr = cairo.Context(blank)
        bcr.set_source_rgba(0.086, 0.086, 0.086, 1.0)
        bcr.paint()
        blank.flush()
        self.assertNotEqual(bytes(surf.get_data()), bytes(blank.get_data()))

    def test_beat_and_playhead_alignment(self):
        tc = TabCanvas()
        tc.set_data(self.score.parts[0], self.slots, unroll=False)
        tc._ensure_layout(720)
        for row in tc._rows:
            for i in range(len(row)):
                c0 = row[i]
                c1 = row[i + 1] if i + 1 < len(row) else None
                right_margin = 14.0 if c0.measure.repeat_end >= 2 else 8.0
                for frac in (0.0, 0.25, 0.5, 0.75, 0.875):
                    px = tc._playhead_x(c0, frac, c1)
                    expected_bx = min(px, c0.x + c0.w - right_margin)
                    self.assertAlmostEqual(tc._beat_x(c0, frac, c1), expected_bx, places=6)
                    if frac <= 0.75:
                        self.assertAlmostEqual(tc._beat_x(c0, frac, c1), px, places=6)

    def test_wide_note_clamped_inside_barline(self):
        note = gp_parser.TabNote(string=3, fret=12, midi=62, tied=True)
        m0 = gp_parser.TabMeasure(
            index=0,
            bar_number=1,
            time_num=4,
            time_den=4,
            tempo_bpm=114.0,
            beats=(gp_parser.TabBeat(start_frac=0.875, dur_quarters=0.5, rest=False, notes=(note,)),),
        )
        m1 = gp_parser.TabMeasure(
            index=1,
            bar_number=2,
            time_num=4,
            time_den=4,
            tempo_bpm=114.0,
            beats=(gp_parser.TabBeat(start_frac=0.0, dur_quarters=4.0, rest=True, notes=()),),
        )
        part = gp_parser.TabPart(
            index=0,
            name="Guitar",
            is_percussion=False,
            is_fretted=True,
            string_count=6,
            tuning_midi=(64, 59, 55, 50, 45, 38),
            tuning_labels=("E", "B", "G", "D", "A", "D"),
            measures=(m0, m1),
        )
        slots = [
            gp_parser.PlaybackSlot(0, 0, 1, 1, 4.0, 2.0, 0.0, 2.0),
            gp_parser.PlaybackSlot(1, 1, 2, 1, 4.0, 2.0, 2.0, 4.0),
        ]
        tc = TabCanvas()
        tc.set_data(part, slots, unroll=False)
        tc._ensure_layout(700)
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 700, 140)
        cr = cairo.Context(surf)
        tc._draw(tc, cr, 700, 140)
        surf.flush()
        data = bytes(surf.get_data())
        stride = surf.get_stride()
        c0 = tc._rows[0][0]
        barline_x = int(c0.x + c0.w)
        ny = int(c0.staff_y + 3 * 15.0)
        # Ensure zero dimmed-note pixels (R~138) bleed past barline into bar 2
        for y in range(ny - 7, ny + 8):
            for x in range(barline_x + 2, barline_x + 18):
                off = y * stride + x * 4
                b, g, r = data[off], data[off + 1], data[off + 2]
                self.assertLess(max(r, g, b), 90, f"Note pixel bled into bar 2 at ({x},{y}): RGB=({r},{g},{b})")

    def test_row_cache_hits_and_invalidation(self):
        tc = TabCanvas()
        tc.set_data(self.score.parts[0], self.slots, unroll=False)
        tc.set_state(0.2, None)
        px_a = _render_bytes(tc, 700, 240)
        row0_id_a = id(tc._row_cache[0][1])
        row1_id_a = id(tc._row_cache[1][1])

        # Moving Playhead within same bar must reuse cached row surfaces AND update pixels
        tc.set_state(0.8, None)
        px_b = _render_bytes(tc, 700, 240)
        self.assertEqual(id(tc._row_cache[0][1]), row0_id_a)
        self.assertEqual(id(tc._row_cache[1][1]), row1_id_a)
        self.assertNotEqual(px_a, px_b)

        # Changing loop range invalidates only affected row 0, keeping row 1 cached
        tc.set_state(0.8, (0.0, 1.0))
        _render_bytes(tc, 700, 240)
        self.assertNotEqual(id(tc._row_cache[0][1]), row0_id_a)
        self.assertEqual(id(tc._row_cache[1][1]), row1_id_a)

        # Hovering a cell in row 1 invalidates row 1 only
        row0_id_loop = id(tc._row_cache[0][1])
        tc._hover_visual_idx = tc._rows[1][0].visual_idx
        _render_bytes(tc, 700, 240)
        self.assertEqual(id(tc._row_cache[0][1]), row0_id_loop)
        self.assertNotEqual(id(tc._row_cache[1][1]), row1_id_a)

    def test_constant_playhead_velocity_across_time_signatures(self):
        measures = (
            gp_parser.TabMeasure(index=0, bar_number=1, time_num=4, time_den=4, tempo_bpm=120.0),
            gp_parser.TabMeasure(index=1, bar_number=2, time_num=7, time_den=4, tempo_bpm=120.0),
            gp_parser.TabMeasure(index=2, bar_number=3, time_num=5, time_den=8, tempo_bpm=120.0),
        )
        part = gp_parser.TabPart(
            index=0,
            name="Bass",
            is_percussion=False,
            is_fretted=True,
            string_count=4,
            tuning_midi=(43, 38, 33, 26),
            tuning_labels=("G", "D", "A", "D"),
            measures=measures,
        )
        slots = [
            gp_parser.PlaybackSlot(0, 0, 1, 1, 4.0, 2.0, 0.0, 2.0),
            gp_parser.PlaybackSlot(1, 1, 2, 1, 7.0, 3.5, 2.0, 5.5),
            gp_parser.PlaybackSlot(2, 2, 3, 1, 2.5, 1.25, 5.5, 6.75),
        ]
        tc = TabCanvas()
        tc.set_data(part, slots, unroll=False)
        tc._ensure_layout(782)
        speeds = [c.w / (c.slot.end_time - c.slot.start_time) for c in tc._cells]
        for s in speeds[1:]:
            self.assertAlmostEqual(s, speeds[0], places=4)


if __name__ == "__main__":
    unittest.main()
