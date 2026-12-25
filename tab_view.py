"""GTK4 + Cairo live tablature canvas for BIAS Scene Guide."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo

from gp_parser import PlaybackSlot, TabMeasure, TabPart, locate_time, pick_slot_for_measure

# Theme palette (matches BIAS FX 2 dark UI)
BG_CANVAS = (0.086, 0.086, 0.086, 1.0)       # #161616
BG_ROW_BAND = (0.106, 0.106, 0.106, 1.0)     # #1b1b1b
BG_ACTIVE = (0.918, 0.620, 0.141, 0.09)      # rgba(234, 158, 36, 0.09)
BG_LOOP = (0.918, 0.620, 0.141, 0.14)        # rgba(234, 158, 36, 0.14)
BG_HOVER = (1.0, 1.0, 1.0, 0.05)

COL_ORANGE = (0.918, 0.620, 0.141, 1.0)      # #ea9e24
COL_ORANGE_GLOW = (0.918, 0.620, 0.141, 0.22)
COL_STRING = (0.235, 0.235, 0.235, 1.0)      # #3c3c3c
COL_BARLINE = (0.333, 0.333, 0.333, 1.0)     # #555555
COL_REPEAT_DOT = (0.812, 0.812, 0.812, 1.0)  # #cfcfcf
COL_BRACKET = (0.604, 0.604, 0.604, 1.0)     # #9a9a9a
COL_TUNING = (0.533, 0.533, 0.533, 1.0)      # #888888
COL_BAR_NUM = (0.471, 0.471, 0.471, 1.0)     # #787878
COL_NOTE = (0.937, 0.937, 0.937, 1.0)        # #efefef
COL_NOTE_DIM = (0.541, 0.541, 0.541, 1.0)    # #8a8a8a
COL_TECH = (0.72, 0.72, 0.72, 1.0)

PAD_X = 8.0
PAD_TOP = 6.0
PAD_BOTTOM = 10.0
TUNING_GUTTER = 22.0
ROW_TOP_META = 24.0   # section label, bar number, alt-ending bracket
ROW_BOTTOM_PAD = 10.0
ROW_GAP = 8.0
STRING_SPACING = 15.0
PERC_LINES = 3
PERC_SPACING = 18.0
MIN_MEASURE_W = 148.0


@dataclass(slots=True)
class _CellBox:
    visual_idx: int
    measure_idx: int
    bar_number: int
    pass_num: int
    measure: TabMeasure
    slot: PlaybackSlot | None
    x: float
    y: float
    w: float
    h: float
    staff_y: float
    staff_h: float
    row_idx: int
    in_loop: bool = False


class TabCanvas(Gtk.DrawingArea):
    """Multi-row live guitar/bass/percussion tablature renderer."""

    def __init__(self, on_seek=None, on_follow_changed=None):
        super().__init__()
        self._on_seek = on_seek
        self._on_follow_changed = on_follow_changed

        self._part: TabPart | None = None
        self._slots: list[PlaybackSlot] = []
        self._slots_by_measure: dict[int, list[PlaybackSlot]] = {}
        self._unroll = False

        self._pos = 0.0
        self._loop_range: tuple[float, float] | None = None
        self._active_slot_idx: int | None = None
        self._active_frac = 0.0
        self._active_visual_idx: int | None = None
        self._hover_visual_idx: int | None = None

        self._auto_follow = True
        self._last_scrolled_row: int | None = None
        self._programmatic_scroll = False
        self._scroll_win: Gtk.ScrolledWindow | None = None
        self._scroll_anim_id: int | None = None
        self._scroll_anim_is_tick = False
        self._scroll_anim_start = 0.0
        self._scroll_anim_from = 0.0
        self._scroll_anim_to = 0.0
        self._pango_layout = None

        self._cells: list[_CellBox] = []
        self._rows: list[list[_CellBox]] = []
        self._layout_sig = None
        self._row_cache: dict[int, tuple[tuple, cairo.ImageSurface]] = {}

        self._font_fret = Pango.FontDescription.from_string("monospace bold 10")
        self._font_tuning = Pango.FontDescription.from_string("monospace bold 9")
        self._font_meta = Pango.FontDescription.from_string("monospace 8.5")
        self._font_section = Pango.FontDescription.from_string("sans bold 8.5")
        self._font_tech = Pango.FontDescription.from_string("monospace bold 7.5")

        self.set_hexpand(True)
        self.set_content_height(240)
        self.set_draw_func(self._draw)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("pressed", self._on_click)
        self.add_controller(click)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

    def attach_scroll_window(self, scroll_win: Gtk.ScrolledWindow):
        self._scroll_win = scroll_win

        def _on_wheel(_ctrl, _dx, dy):
            if abs(dy) > 0.0:
                self._cancel_scroll_anim()
                if self._auto_follow:
                    self._auto_follow = False
                    if self._on_follow_changed is not None:
                        self._on_follow_changed(False)
            return False

        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        wheel.connect("scroll", _on_wheel)
        scroll_win.add_controller(wheel)

        vadj = scroll_win.get_vadjustment()
        if vadj is not None:
            def _on_vadj(_adj):
                if self._programmatic_scroll:
                    return
                # Only detach if user interacted via scrollbar drag
                if scroll_win.get_mapped() and self._auto_follow:
                    if bool(scroll_win.get_state_flags() & Gtk.StateFlags.ACTIVE):
                        self._cancel_scroll_anim()
                        self._auto_follow = False
                        if self._on_follow_changed is not None:
                            self._on_follow_changed(False)

            vadj.connect("value-changed", _on_vadj)

    def _cancel_scroll_anim(self):
        tid = self._scroll_anim_id
        if tid is not None:
            if self._scroll_anim_is_tick:
                self.remove_tick_callback(tid)
            else:
                GLib.source_remove(tid)
            self._scroll_anim_id = None
            self._scroll_anim_is_tick = False

    def set_data(self, part: TabPart | None, slots: list[PlaybackSlot], unroll: bool = False):
        self._cancel_scroll_anim()
        self._part = part
        self._slots = list(slots)
        self._unroll = bool(unroll)
        by_m: dict[int, list[PlaybackSlot]] = {}
        for s in self._slots:
            by_m.setdefault(s.measure_idx, []).append(s)
        self._slots_by_measure = by_m
        self._layout_sig = None
        self._row_cache.clear()
        self._hover_visual_idx = None
        self._last_scrolled_row = None
        self._recompute_active()
        if part is not None:
            if self.get_width() > 20:
                self._ensure_layout(self.get_width())
            elif self.get_content_height() < 240:
                self.set_content_height(240)
        self.queue_resize()
        self.queue_draw()

    def set_state(self, pos: float, loop_range: tuple[float, float] | None = None):
        self._pos = float(pos)
        self._loop_range = loop_range
        old_vis = self._active_visual_idx
        self._recompute_active()
        if self._auto_follow and self._active_visual_idx is not None:
            if old_vis != self._active_visual_idx or self._last_scrolled_row is None:
                self._scroll_to_active_row()
        self.queue_draw()

    def set_auto_follow(self, enabled: bool):
        enabled = bool(enabled)
        changed = self._auto_follow != enabled
        self._auto_follow = enabled
        if enabled:
            self._last_scrolled_row = None
            self._scroll_to_active_row(force=True)
        else:
            self._cancel_scroll_anim()
        if changed and self._on_follow_changed is not None:
            self._on_follow_changed(enabled)
        self.queue_draw()

    def get_auto_follow(self) -> bool:
        return self._auto_follow

    def get_active_slot(self) -> PlaybackSlot | None:
        if self._active_slot_idx is None or not (0 <= self._active_slot_idx < len(self._slots)):
            return None
        return self._slots[self._active_slot_idx]

    def _recompute_active(self):
        if not self._slots or self._part is None:
            self._active_slot_idx = None
            self._active_frac = 0.0
            self._active_visual_idx = None
            return
        idx, frac = locate_time(self._slots, self._pos)
        self._active_slot_idx = idx
        self._active_frac = frac
        if self._unroll:
            self._active_visual_idx = idx
        else:
            self._active_visual_idx = self._slots[idx].measure_idx

    def _staff_metrics(self):
        part = self._part
        if part is None or not part.is_fretted or part.is_percussion:
            line_count = PERC_LINES
            spacing = PERC_SPACING
        else:
            line_count = max(1, part.string_count)
            spacing = STRING_SPACING if line_count <= 6 else 13.0
        staff_h = max(spacing, (line_count - 1) * spacing)
        row_h = ROW_TOP_META + staff_h + ROW_BOTTOM_PAD
        return line_count, spacing, staff_h, row_h

    def _ensure_layout(self, width: int):
        part = self._part
        if part is None or width <= 20:
            self._cells = []
            self._rows = []
            self._layout_sig = None
            self._row_cache.clear()
            return

        sig = (id(part), len(self._slots), self._unroll, width)
        if self._layout_sig == sig:
            return

        self._layout_sig = sig
        self._row_cache.clear()
        _, _, staff_h, row_h = self._staff_metrics()
        avail_w = max(MIN_MEASURE_W, float(width) - PAD_X * 2.0 - TUNING_GUTTER)

        items: list[tuple[int, int, int, TabMeasure, PlaybackSlot | None]] = []
        if self._unroll and self._slots:
            for s in self._slots:
                if 0 <= s.measure_idx < len(part.measures):
                    m = part.measures[s.measure_idx]
                    items.append((s.slot_idx, m.index, s.bar_number, m, s))
        else:
            for m in part.measures:
                slots = self._slots_by_measure.get(m.index)
                items.append((m.index, m.index, m.bar_number, m, slots[0] if slots else None))

        # Constant Playhead velocity: bar width proportional to actual playback duration
        target_cols = max(1, min(8, int(avail_w // 220.0)))
        item_durs: list[float] = []
        for _vis, _m_idx, _bn, m, slot in items:
            if slot is not None:
                span = slot.end_time - slot.start_time
                d = span if span > 0.05 else max(0.05, float(slot.nominal_duration))
            else:
                q = (m.time_num * 4.0) / max(1, m.time_den)
                d = max(0.05, q * 60.0 / max(1.0, float(m.tempo_bpm or 120.0)))
            item_durs.append(d)
        if item_durs:
            sorted_d = sorted(item_durs)
            med_dur = max(0.1, sorted_d[len(sorted_d) // 2])
        else:
            med_dur = 2.0
        px_per_sec = avail_w / (float(target_cols) * med_dur)

        cells: list[_CellBox] = []
        rows: list[list[_CellBox]] = []
        y = PAD_TOP
        row_idx = 0
        row_w = 0.0
        cur_row: list[_CellBox] = []
        for (vis_idx, m_idx, bar_num, m, slot), d in zip(items, item_durs):
            bar_w = max(56.0, min(avail_w, d * px_per_sec))
            if cur_row and row_w + bar_w > avail_w + 1.0:
                rows.append(cur_row)
                cur_row = []
                row_w = 0.0
                row_idx += 1
                y += row_h + ROW_GAP
            x = PAD_X + TUNING_GUTTER + row_w
            pass_num = slot.pass_num if slot is not None else 1
            cell = _CellBox(
                visual_idx=vis_idx,
                measure_idx=m_idx,
                bar_number=bar_num,
                pass_num=pass_num,
                measure=m,
                slot=slot,
                x=x,
                y=y,
                w=bar_w,
                h=row_h,
                staff_y=y + ROW_TOP_META,
                staff_h=staff_h,
                row_idx=row_idx,
            )
            cells.append(cell)
            cur_row.append(cell)
            row_w += bar_w
        if cur_row:
            rows.append(cur_row)
            y += row_h + ROW_GAP

        self._cells = cells
        self._rows = rows
        total_h = max(120, int(math.ceil(y - ROW_GAP + PAD_BOTTOM)))
        if self.get_content_height() != total_h:
            GLib.idle_add(self._apply_content_height, total_h)

    def _apply_content_height(self, total_h: int):
        if self.get_content_height() != total_h:
            self.set_content_height(total_h)
            if self._auto_follow:
                self._scroll_to_active_row(force=True)
        return False

    def _cell_in_loop(self, cell: _CellBox) -> bool:
        lr = self._loop_range
        if lr is None:
            return False
        la, lb = lr
        if self._unroll and cell.slot is not None:
            return cell.slot.end_time > la + 0.02 and cell.slot.start_time < lb - 0.02
        slots = self._slots_by_measure.get(cell.measure_idx)
        if not slots:
            return False
        return any(s.end_time > la + 0.02 and s.start_time < lb - 0.02 for s in slots)

    def _scroll_to_active_row(self, force: bool = False):
        if not self._auto_follow or self._scroll_win is None:
            return
        if self._active_visual_idx is None or not self._cells:
            return
        cell = self._find_cell_by_visual(self._active_visual_idx)
        if cell is None:
            return
        if not force and self._last_scrolled_row == cell.row_idx:
            return
        vadj = self._scroll_win.get_vadjustment()
        if vadj is None:
            return
        page = vadj.get_page_size()
        upper = vadj.get_upper()
        if upper <= page + 1.0:
            self._last_scrolled_row = cell.row_idx
            return
        target = max(0.0, min(upper - page, cell.y - PAD_TOP))
        cur = float(vadj.get_value())
        self._last_scrolled_row = cell.row_idx
        self._cancel_scroll_anim()
        if force or abs(target - cur) < 1.0 or abs(target - cur) > cell.h * 2.5 or not self.get_mapped():
            self._programmatic_scroll = True
            try:
                vadj.set_value(target)
            finally:
                self._programmatic_scroll = False
            return

        dur_s = 0.22
        self._scroll_anim_start = time.monotonic()
        self._scroll_anim_from = cur
        self._scroll_anim_to = target

        def _tick_scroll(_widget, _frame_clock):
            if self._scroll_win is None or not self._auto_follow:
                self._scroll_anim_id = None
                self._scroll_anim_is_tick = False
                return GLib.SOURCE_REMOVE
            va = self._scroll_win.get_vadjustment()
            if va is None:
                self._scroll_anim_id = None
                self._scroll_anim_is_tick = False
                return GLib.SOURCE_REMOVE
            u = min(1.0, max(0.0, (time.monotonic() - self._scroll_anim_start) / dur_s))
            eased = 1.0 - (1.0 - u) ** 3
            val = self._scroll_anim_from + (self._scroll_anim_to - self._scroll_anim_from) * eased
            self._programmatic_scroll = True
            try:
                va.set_value(val)
            finally:
                self._programmatic_scroll = False
            if u >= 1.0:
                self._scroll_anim_id = None
                self._scroll_anim_is_tick = False
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        self._scroll_anim_is_tick = True
        self._scroll_anim_id = self.add_tick_callback(_tick_scroll)

    def _find_cell_by_visual(self, vis_idx: int) -> _CellBox | None:
        if 0 <= vis_idx < len(self._cells) and self._cells[vis_idx].visual_idx == vis_idx:
            return self._cells[vis_idx]
        for c in self._cells:
            if c.visual_idx == vis_idx:
                return c
        return None

    def _hit_test(self, x: float, y: float) -> _CellBox | None:
        for c in self._cells:
            if c.x <= x <= c.x + c.w and c.y <= y <= c.y + c.h:
                return c
        return None

    def _on_click(self, _gest, _n_press, x: float, y: float):
        cell = self._hit_test(x, y)
        if cell is None or self._on_seek is None:
            return
        if self._unroll and cell.slot is not None:
            slot = cell.slot
        else:
            slot = pick_slot_for_measure(self._slots, cell.measure_idx, self._pos)
        if slot is None:
            target = 0.0
        else:
            nxt = None
            if 0 <= cell.row_idx < len(self._rows):
                row = self._rows[cell.row_idx]
                for ri, rc in enumerate(row):
                    if rc is cell:
                        nxt = row[ri + 1] if ri + 1 < len(row) else None
                        break
            x0, x1 = self._bar_x_span(cell, nxt)
            frac = max(0.0, min(0.999, (x - x0) / max(1.0, x1 - x0)))
            target = slot.start_time + frac * max(0.0, slot.end_time - slot.start_time)
        target = max(0.0, float(target))
        self._auto_follow = True
        self._last_scrolled_row = None
        if self._on_follow_changed is not None:
            self._on_follow_changed(True)
        self._on_seek(target)

    def _on_motion(self, _ctrl, x: float, y: float):
        cell = self._hit_test(x, y)
        new_h = cell.visual_idx if cell is not None else None
        if new_h != self._hover_visual_idx:
            self._hover_visual_idx = new_h
            self.queue_draw()

    def _on_leave(self, _ctrl):
        if self._hover_visual_idx is not None:
            self._hover_visual_idx = None
            self.queue_draw()

    def _measure_text(self, cr, text: str, font_desc) -> tuple[int, int]:
        layout = self._pango_layout if self._pango_layout is not None else PangoCairo.create_layout(cr)
        layout.set_font_description(font_desc)
        layout.set_text(text, -1)
        return layout.get_pixel_size()

    def _draw_text(self, cr, text: str, font_desc, x: float, y: float, rgba, align: str = "left", bg_rgba=None, pad_x: float = 2.0):
        layout = self._pango_layout if self._pango_layout is not None else PangoCairo.create_layout(cr)
        layout.set_font_description(font_desc)
        layout.set_text(text, -1)
        tw, th = layout.get_pixel_size()
        if align == "center":
            dx = x - tw / 2.0
        elif align == "right":
            dx = x - tw
        else:
            dx = x
        dy = y - th / 2.0
        if bg_rgba is not None:
            cr.set_source_rgba(*bg_rgba)
            cr.rectangle(dx - pad_x, dy, tw + pad_x * 2.0, th)
            cr.fill()
        cr.set_source_rgba(*rgba)
        cr.move_to(dx, dy)
        PangoCairo.show_layout(cr, layout)
        return tw, th

    def _cell_pad_l(self, cell: _CellBox) -> float:
        return 18.0 if (not self._unroll and cell.measure.repeat_start) else 12.0

    def _bar_x_span(self, cell: _CellBox, next_cell: _CellBox | None = None) -> tuple[float, float]:
        x0 = cell.x + self._cell_pad_l(cell)
        if next_cell is not None and next_cell.row_idx == cell.row_idx:
            x1 = next_cell.x + self._cell_pad_l(next_cell)
        else:
            x1 = cell.x + cell.w - 1.0
        return (x0, max(x0 + 1.0, x1))

    def _beat_x(self, cell: _CellBox, start_frac: float, next_cell: _CellBox | None = None) -> float:
        x0, x1 = self._bar_x_span(cell, next_cell)
        x = x0 + max(0.0, min(1.0, float(start_frac))) * (x1 - x0)
        right_margin = 14.0 if (not self._unroll and cell.measure.repeat_end >= 2) else 8.0
        return min(x, cell.x + cell.w - right_margin)

    def _playhead_x(self, cell: _CellBox, frac: float, next_cell: _CellBox | None = None) -> float:
        x0, x1 = self._bar_x_span(cell, next_cell)
        return x0 + max(0.0, min(1.0, float(frac))) * (x1 - x0)

    def _draw(self, _area, cr, width: int, height: int):
        cr.set_source_rgba(*BG_CANVAS)
        cr.paint()

        part = self._part
        if part is None:
            self._draw_text(
                cr,
                "No tab part selected",
                self._font_meta,
                width / 2.0,
                height / 2.0,
                COL_TUNING,
                align="center",
            )
            return

        self._ensure_layout(width)
        if not self._rows:
            return

        # Viewport culling (clip extents intersected with scrolled window viewport)
        _cx0, cy0, _cx1, cy1 = cr.clip_extents()
        vis_top = cy0
        vis_bot = cy1
        if self._scroll_win is not None:
            va = self._scroll_win.get_vadjustment()
            if va is not None and va.get_page_size() > 0.0:
                vt = va.get_value()
                vb = vt + va.get_page_size()
                vis_top = max(vis_top, vt)
                vis_bot = min(vis_bot, vb)
        vis_top -= 36.0
        vis_bot += 36.0

        line_count, spacing, _staff_h, _row_h = self._staff_metrics()
        is_fretted = part.is_fretted and not part.is_percussion
        active_playhead: tuple[_CellBox, _CellBox | None] | None = None
        visible_row_idxs: list[int] = []

        for row in self._rows:
            first = row[0]
            if first.y + first.h < vis_top:
                continue
            if first.y > vis_bot:
                break
            visible_row_idxs.append(first.row_idx)
            active_col = -1
            hover_col = -1
            loop_mask = 0
            for idx_in_row, cell in enumerate(row):
                if cell.visual_idx == self._active_visual_idx:
                    active_col = idx_in_row
                    nxt = row[idx_in_row + 1] if idx_in_row + 1 < len(row) else None
                    active_playhead = (cell, nxt)
                if cell.visual_idx == self._hover_visual_idx:
                    hover_col = idx_in_row
                if self._cell_in_loop(cell):
                    loop_mask |= (1 << idx_in_row)

            row_origin_y = math.floor(first.y - 2.0)
            surf_h = max(1, int(math.ceil(first.h + 6.0)))
            row_sig = (width, surf_h, active_col, hover_col, loop_mask)
            cached = self._row_cache.get(first.row_idx)
            if cached is None or cached[0] != row_sig:
                rsurf = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, surf_h)
                rcr = cairo.Context(rsurf)
                rcr.set_source_rgba(*BG_CANVAS)
                rcr.paint()
                rcr.translate(0.0, -row_origin_y)
                self._pango_layout = PangoCairo.create_layout(rcr)
                try:
                    self._draw_row_static(rcr, part, row, line_count, spacing, is_fretted)
                finally:
                    self._pango_layout = None
                rsurf.flush()
                self._row_cache[first.row_idx] = (row_sig, rsurf)
                cached_surf = rsurf
            else:
                cached_surf = cached[1]

            cr.set_source_surface(cached_surf, 0.0, row_origin_y)
            cr.paint()

        if len(self._row_cache) > 16:
            center_row = (visible_row_idxs[0] + visible_row_idxs[-1]) / 2.0 if visible_row_idxs else 0.0
            keep = sorted(self._row_cache.keys(), key=lambda r_idx: abs(r_idx - center_row))[:12]
            keep_set = set(keep)
            for k in list(self._row_cache.keys()):
                if k not in keep_set:
                    self._row_cache.pop(k, None)

        if active_playhead is not None:
            a_cell, n_cell = active_playhead
            px = self._playhead_x(a_cell, self._active_frac, n_cell)
            y0 = a_cell.staff_y - 9.0
            bar_h = a_cell.staff_h + 18.0
            # Soft halo + solid 3.0px rounded orange bar
            _rounded_bar(cr, px - 3.5, y0, 7.0, bar_h, 3.5)
            cr.set_source_rgba(COL_ORANGE[0], COL_ORANGE[1], COL_ORANGE[2], 0.16)
            cr.fill()
            _rounded_bar(cr, px - 1.5, y0, 3.0, bar_h, 1.5)
            cr.set_source_rgba(*COL_ORANGE)
            cr.fill()

    def _draw_row_static(self, cr, part: TabPart, row: list[_CellBox], line_count: int, spacing: float, is_fretted: bool):
        first = row[0]
        # Tuning labels on left gutter of each row
        if is_fretted:
            for s_idx in range(line_count):
                sy = first.staff_y + s_idx * spacing
                t_lbl = part.tuning_labels[s_idx] if s_idx < len(part.tuning_labels) else ""
                if t_lbl:
                    self._draw_text(cr, t_lbl, self._font_tuning, PAD_X + TUNING_GUTTER - 6.0, sy, COL_TUNING, align="right")
        else:
            labels = ("HI", "MD", "LO")
            for s_idx, t_lbl in enumerate(labels):
                sy = first.staff_y + s_idx * spacing
                self._draw_text(cr, t_lbl, self._font_tuning, PAD_X + TUNING_GUTTER - 6.0, sy, COL_TUNING, align="right")

        # Draw measures in this row (playhead drawn uncached on top)
        for idx_in_row, cell in enumerate(row):
            m = cell.measure
            is_active = cell.visual_idx == self._active_visual_idx
            in_loop = self._cell_in_loop(cell)
            is_hover = cell.visual_idx == self._hover_visual_idx

            # Background shading
            cr.set_source_rgba(*BG_ROW_BAND)
            cr.rectangle(cell.x, cell.staff_y - 4.0, cell.w, cell.staff_h + 8.0)
            cr.fill()
            if in_loop:
                cr.set_source_rgba(*BG_LOOP)
                cr.rectangle(cell.x, cell.staff_y - 4.0, cell.w, cell.staff_h + 8.0)
                cr.fill()
            if is_active:
                cr.set_source_rgba(*BG_ACTIVE)
                cr.rectangle(cell.x, cell.staff_y - 4.0, cell.w, cell.staff_h + 8.0)
                cr.fill()
            if is_hover:
                cr.set_source_rgba(*BG_HOVER)
                cr.rectangle(cell.x, cell.staff_y - 4.0, cell.w, cell.staff_h + 8.0)
                cr.fill()

            # Loop top/bottom subtle accent rules
            if in_loop:
                cr.set_source_rgba(COL_ORANGE[0], COL_ORANGE[1], COL_ORANGE[2], 0.55)
                cr.set_line_width(1.4)
                cr.move_to(cell.x, cell.staff_y - 4.0)
                cr.line_to(cell.x + cell.w, cell.staff_y - 4.0)
                cr.move_to(cell.x, cell.staff_y + cell.staff_h + 4.0)
                cr.line_to(cell.x + cell.w, cell.staff_y + cell.staff_h + 4.0)
                cr.stroke()

            # Top metadata: bar number, repeat pass badge, time sig change, section label, alternate endings
            bar_lbl = f"{cell.bar_number}"
            if self._unroll and cell.pass_num > 1:
                bar_lbl = f"{cell.bar_number}×{cell.pass_num}"
            bar_col = COL_ORANGE if is_active else COL_BAR_NUM
            tw_b, _ = self._draw_text(cr, bar_lbl, self._font_meta, cell.x + 3.0, cell.y + 8.0, bar_col, align="left")
            meta_x = cell.x + tw_b + 8.0

            prev_m = part.measures[m.index - 1] if m.index > 0 else None
            if prev_m is None or (m.time_num, m.time_den) != (prev_m.time_num, prev_m.time_den):
                ts_lbl = f"{m.time_num}/{m.time_den}"
                tw_ts, _ = self._draw_text(cr, ts_lbl, self._font_tech, meta_x, cell.y + 8.0, COL_BRACKET, align="left")
                meta_x += tw_ts + 6.0

            if m.section:
                self._draw_text(
                    cr,
                    m.section[:22],
                    self._font_section,
                    meta_x,
                    cell.y + 8.0,
                    COL_ORANGE,
                    align="left",
                )

            if not self._unroll and m.alt_endings:
                end_lbl = ",".join(str(e) for e in m.alt_endings) + "."
                by = cell.y + 13.0
                cr.set_source_rgba(*COL_BRACKET)
                cr.set_line_width(1.0)
                cr.move_to(cell.x + 1.0, by + 6.0)
                cr.line_to(cell.x + 1.0, by)
                cr.line_to(cell.x + cell.w - 2.0, by)
                cr.stroke()
                if not m.section:
                    self._draw_text(cr, end_lbl, self._font_tech, meta_x, cell.y + 8.0, COL_BRACKET, align="left")

            # String / rhythmic lines
            cr.set_source_rgba(*COL_STRING)
            cr.set_line_width(1.0)
            for s_idx in range(line_count):
                sy = round(cell.staff_y + s_idx * spacing) + 0.5
                cr.move_to(cell.x, sy)
                cr.line_to(cell.x + cell.w, sy)
            cr.stroke()

            # Barlines & repeat symbols
            cr.set_source_rgba(*COL_BARLINE)
            cr.set_line_width(1.2)
            if idx_in_row == 0:
                cr.move_to(cell.x + 0.5, cell.staff_y)
                cr.line_to(cell.x + 0.5, cell.staff_y + cell.staff_h)
                cr.stroke()
            rx = cell.x + cell.w - 0.5
            cr.move_to(rx, cell.staff_y)
            cr.line_to(rx, cell.staff_y + cell.staff_h)
            cr.stroke()

            if not self._unroll and m.repeat_start:
                lx = cell.x + 1.5
                cr.set_source_rgba(*COL_REPEAT_DOT)
                cr.set_line_width(2.2)
                cr.move_to(lx, cell.staff_y)
                cr.line_to(lx, cell.staff_y + cell.staff_h)
                cr.stroke()
                cr.set_line_width(1.0)
                cr.move_to(lx + 3.5, cell.staff_y)
                cr.line_to(lx + 3.5, cell.staff_y + cell.staff_h)
                cr.stroke()
                for dy in (0.33, 0.67):
                    cr.arc(lx + 7.5, cell.staff_y + cell.staff_h * dy, 1.8, 0, 2.0 * math.pi)
                    cr.fill()

            if not self._unroll and m.repeat_end >= 2:
                cr.set_source_rgba(*COL_REPEAT_DOT)
                cr.set_line_width(2.2)
                cr.move_to(rx - 0.5, cell.staff_y)
                cr.line_to(rx - 0.5, cell.staff_y + cell.staff_h)
                cr.stroke()
                cr.set_line_width(1.0)
                cr.move_to(rx - 4.0, cell.staff_y)
                cr.line_to(rx - 4.0, cell.staff_y + cell.staff_h)
                cr.stroke()
                for dy in (0.33, 0.67):
                    cr.arc(rx - 8.0, cell.staff_y + cell.staff_h * dy, 1.8, 0, 2.0 * math.pi)
                    cr.fill()
                if m.repeat_end > 2:
                    self._draw_text(cr, f"×{m.repeat_end}", self._font_tech, rx - 4.0, cell.y + 8.0, COL_REPEAT_DOT, align="right")

            nxt = row[idx_in_row + 1] if idx_in_row + 1 < len(row) else None

            # Palm mute marker if any beat has PM
            pm_ranges: list[tuple[float, float]] = []
            pm_start = None
            for _bi, bt in enumerate(m.beats):
                bx = self._beat_x(cell, bt.start_frac, nxt)
                if bt.palm_mute:
                    if pm_start is None:
                        pm_start = bx
                elif pm_start is not None:
                    pm_ranges.append((pm_start, bx))
                    pm_start = None
            if pm_start is not None:
                pm_ranges.append((pm_start, cell.x + cell.w - 6.0))
            for x0, x1 in pm_ranges:
                self._draw_text(cr, "PM", self._font_tech, x0, cell.staff_y - 7.5, COL_TECH, align="left")
                if x1 > x0 + 18.0:
                    cr.set_source_rgba(COL_TECH[0], COL_TECH[1], COL_TECH[2], 0.55)
                    cr.set_line_width(1.0)
                    cr.set_dash([2.0, 2.0])
                    cr.move_to(x0 + 15.0, cell.staff_y - 7.0)
                    cr.line_to(x1, cell.staff_y - 7.0)
                    cr.stroke()
                    cr.set_dash([])

            # Draw beats & notes (neutral colors; solid orange bar shows playback position)
            if is_active and in_loop:
                note_bg = (0.28, 0.21, 0.11, 1.0)
            elif in_loop:
                note_bg = (0.22, 0.18, 0.11, 1.0)
            elif is_active:
                note_bg = (0.18, 0.15, 0.11, 1.0)
            else:
                note_bg = BG_ROW_BAND
            inner_l = cell.x + (14.0 if (not self._unroll and m.repeat_start) else 3.0)
            inner_r = cell.x + cell.w - (14.0 if (not self._unroll and m.repeat_end >= 2) else 3.0)
            prev_note_pos: dict[int, float] = {}
            for bt in m.beats:
                if bt.rest or not bt.notes:
                    continue
                bx = self._beat_x(cell, bt.start_frac, nxt)
                prepared = []
                for n in bt.notes:
                    if is_fretted:
                        s_idx = max(0, min(line_count - 1, n.string))
                        ny = cell.staff_y + s_idx * spacing
                        if n.dead:
                            txt = "x"
                        elif n.fret is not None:
                            txt = f"({n.fret})" if (n.tied or n.ghost) else str(n.fret)
                        else:
                            continue
                    else:
                        # Drums / non-fretted: distribute by label/midi onto 3 lines
                        s_idx = _non_fretted_line(n.label, n.midi)
                        ny = cell.staff_y + s_idx * spacing
                        txt = n.label or (str(n.fret) if n.fret is not None else "•")
                    prepared.append((s_idx, ny, txt, n))
                if not prepared:
                    continue
                max_tw = max(self._measure_text(cr, txt, self._font_fret)[0] for _, _, txt, _ in prepared)
                half_box = max_tw / 2.0 + 1.5
                if inner_r - inner_l <= 2.0 * half_box:
                    nx = (inner_l + inner_r) / 2.0
                else:
                    nx = max(inner_l + half_box, min(inner_r - half_box, bx))
                for s_idx, ny, txt, n in prepared:
                    col = COL_NOTE_DIM if (n.tied or n.ghost) else COL_NOTE
                    tw_n, _ = self._draw_text(cr, txt, self._font_fret, nx, ny, col, align="center", bg_rgba=note_bg, pad_x=1.5)
                    half_n = tw_n / 2.0

                    if is_fretted:
                        if n.hopo and s_idx in prev_note_pos:
                            px = prev_note_pos[s_idx]
                            mid_x = (px + nx) / 2.0
                            cr.set_source_rgba(COL_ORANGE[0], COL_ORANGE[1], COL_ORANGE[2], 0.8)
                            cr.set_line_width(1.1)
                            cr.move_to(px + 4.5, ny - 6.0)
                            cr.curve_to(mid_x, ny - 11.5, mid_x, ny - 11.5, nx - 4.5, ny - 6.0)
                            cr.stroke()
                        if n.slide and nx + half_n + 2.5 < inner_r:
                            cr.set_source_rgba(*COL_TECH)
                            cr.set_line_width(1.1)
                            cr.move_to(nx + half_n + 1.5, ny + 3.0)
                            cr.line_to(min(inner_r - 1.0, nx + half_n + 7.0), ny - 3.0)
                            cr.stroke()
                        if n.vibrato and nx + half_n + 4.5 < inner_r:
                            self._draw_text(cr, "~", self._font_tech, nx + half_n + 1.5, ny - 5.0, COL_TECH, align="left")
                        if n.bend and nx + half_n + 4.5 < inner_r:
                            self._draw_text(cr, "b", self._font_tech, nx + half_n + 1.5, ny - 4.5, COL_ORANGE, align="left")
                        prev_note_pos[s_idx] = nx


def _rounded_bar(cr, x: float, y: float, w: float, h: float, r: float):
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def _non_fretted_line(label: str, midi: int | None) -> int:
    u = (label or "").upper()
    if u in ("HH", "HP", "OH", "CR", "RD", "RB", "CH", "SP"):
        return 0
    if u in ("SD", "RM", "T1", "T2"):
        return 1
    if u in ("BD", "FT"):
        return 2
    if midi is not None:
        if midi >= 64:
            return 0
        if midi >= 48:
            return 1
        return 2
    return 1
