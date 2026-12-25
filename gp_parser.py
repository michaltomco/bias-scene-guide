"""Pure-Python Guitar Pro (.gp, .gpx, .gp5, .gp4, .gp3) parser and timing engine.

Zero GTK imports; uses only the Python standard library.
"""

from __future__ import annotations

import bisect
import io
import math
import struct
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
PITCH_CLASS = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

DRUM_LABELS = {
    35: "BD",
    36: "BD",
    37: "RM",
    38: "SD",
    40: "SD",
    41: "FT",
    42: "HH",
    43: "FT",
    44: "HP",
    45: "T2",
    46: "OH",
    47: "T2",
    48: "T1",
    49: "CR",
    50: "T1",
    51: "RD",
    52: "CH",
    53: "RB",
    54: "TB",
    55: "SP",
    56: "CB",
    57: "CR",
    59: "RD",
    60: "BH",
    61: "BL",
    62: "CM",
    63: "CH",
    64: "CL",
}

GPIF_NOTE_VALUES = {
    "Whole": 4.0,
    "Half": 2.0,
    "Quarter": 1.0,
    "Eighth": 0.5,
    "16th": 0.25,
    "32nd": 0.125,
    "64th": 0.0625,
    "128th": 0.03125,
}

GPIF_REF_NOTE_FACTOR = {
    1: 0.5,
    2: 1.0,
    3: 1.5,
    4: 2.0,
    5: 3.0,
}


class TabParseError(ValueError):
    """Raised when a Guitar Pro file cannot be parsed."""


@dataclass(frozen=True, slots=True)
class TabNote:
    string: int  # 0 = highest-pitched / top line; num_strings-1 = lowest / bottom line
    fret: int | None
    midi: int | None
    label: str = ""
    tied: bool = False
    dead: bool = False
    ghost: bool = False
    hopo: str = ""  # "", "h", "p"
    slide: bool = False
    vibrato: bool = False
    bend: bool = False
    palm_mute: bool = False


@dataclass(frozen=True, slots=True)
class TabBeat:
    start_frac: float
    dur_quarters: float
    rest: bool
    notes: tuple[TabNote, ...]
    palm_mute: bool = False
    text: str = ""


@dataclass(frozen=True, slots=True)
class TabMeasure:
    index: int
    bar_number: int
    time_num: int
    time_den: int
    tempo_bpm: float
    tempo_changes: tuple[tuple[float, float], ...] = ()
    repeat_start: bool = False
    repeat_end: int = 0
    alt_endings: tuple[int, ...] = ()
    section: str = ""
    beats: tuple[TabBeat, ...] = ()


@dataclass(frozen=True, slots=True)
class TabPart:
    index: int
    name: str
    is_percussion: bool
    is_fretted: bool
    string_count: int
    tuning_midi: tuple[int, ...]  # high-to-low (top staff line to bottom)
    tuning_labels: tuple[str, ...]
    measures: tuple[TabMeasure, ...]


@dataclass(frozen=True, slots=True)
class TabScore:
    title: str
    artist: str
    parts: tuple[TabPart, ...]
    bar_count: int
    source_path: str


@dataclass(frozen=True, slots=True)
class PlaybackSlot:
    slot_idx: int
    measure_idx: int
    bar_number: int
    pass_num: int
    beat_quarters: float
    nominal_duration: float
    start_time: float = 0.0
    end_time: float = 0.0


def midi_to_note_name(midi: int, include_octave: bool = False) -> str:
    pc = PITCH_CLASS[int(midi) % 12]
    if include_octave:
        return f"{pc}{(int(midi) // 12) - 1}"
    return pc


def format_tuning_short(labels: tuple[str, ...] | list[str]) -> str:
    return " ".join(lbl for lbl in labels if lbl)


def _drum_label(midi: int | None) -> str:
    if midi is None:
        return "DR"
    return DRUM_LABELS.get(int(midi), f"D{int(midi)}")


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _find_text(elem: ET.Element | None, path: str, default: str = "") -> str:
    if elem is None:
        return default
    node = elem.find(path)
    if node is None or node.text is None:
        return default
    return node.text.strip()


def _parse_int_list(text: str) -> list[int]:
    out = []
    for tok in (text or "").replace(",", " ").split():
        try:
            v = int(tok)
        except ValueError:
            continue
        out.append(v)
    return out


# ---------------------------------------------------------------------------
# GPX (GP6) BCFS / BCFZ extraction
# ---------------------------------------------------------------------------

class _BitReader:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0
        self._bit = 0

    def eof(self) -> bool:
        return self._pos >= len(self._data)

    def read_bit(self) -> int:
        if self._pos >= len(self._data):
            return 0
        b = (self._data[self._pos] >> (7 - self._bit)) & 1
        self._bit += 1
        if self._bit >= 8:
            self._bit = 0
            self._pos += 1
        return b

    def read_bits(self, count: int) -> int:
        val = 0
        for _ in range(count):
            val = (val << 1) | self.read_bit()
        return val

    def read_bits_reversed(self, count: int) -> int:
        val = 0
        for i in range(count):
            val |= self.read_bit() << i
        return val


def _decompress_bcfz(raw: bytes, reversed_order: bool = False) -> bytes:
    if len(raw) < 8:
        raise TabParseError("Truncated BCFZ header")
    expected_len = struct.unpack_from("<I", raw, 4)[0]
    if expected_len > 256 * 1024 * 1024:
        raise TabParseError("BCFZ uncompressed size exceeds safety limit")
    reader = _BitReader(raw[8:])
    out = bytearray()
    while not reader.eof() and (expected_len == 0 or len(out) < expected_len):
        flag = reader.read_bit()
        if flag == 0:
            if reversed_order:
                lit_count = reader.read_bits_reversed(2)
                for _ in range(lit_count):
                    if reader.eof():
                        break
                    out.append(reader.read_bits_reversed(8))
            else:
                out.append(reader.read_bits(8))
        else:
            word_size = reader.read_bits(4)
            if word_size <= 0:
                break
            if reversed_order:
                offset = reader.read_bits_reversed(word_size)
                length = reader.read_bits_reversed(word_size)
            else:
                offset = reader.read_bits(word_size)
                length = reader.read_bits(word_size)
            if offset <= 0 or offset > len(out):
                break
            src_pos = len(out) - offset
            for i in range(length):
                out.append(out[src_pos + i])
                if expected_len > 0 and len(out) >= expected_len:
                    break
    if expected_len > 0:
        return bytes(out[:expected_len])
    return bytes(out)


def _extract_bcfs_file(bcfs: bytes, target_name: str = "score.gpif") -> bytes:
    sector_size = 0x1000
    if len(bcfs) < sector_size or bcfs[:4] != b"BCFS":
        raise TabParseError("Invalid BCFS container header")
    total_sectors = len(bcfs) // sector_size
    for sec in range(1, total_sectors):
        base = sec * sector_size
        entry_type = struct.unpack_from("<I", bcfs, base)[0]
        if entry_type != 2:
            continue
        raw_name = bcfs[base + 4 : base + 132]
        name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
        if not name.lower().endswith(target_name.lower()):
            continue
        file_size = struct.unpack_from("<I", bcfs, base + 140)[0]
        sectors = []
        off = base + 148
        while off + 4 <= base + sector_size:
            s_idx = struct.unpack_from("<I", bcfs, off)[0]
            if s_idx == 0:
                break
            sectors.append(s_idx)
            off += 4
        data = bytearray()
        for s_idx in sectors:
            s_off = s_idx * sector_size
            if s_off >= len(bcfs):
                break
            data.extend(bcfs[s_off : min(len(bcfs), s_off + sector_size)])
            if len(data) >= file_size:
                break
        if file_size > 0:
            return bytes(data[:file_size])
        return bytes(data)
    raise TabParseError(f"{target_name} not found inside GPX container")


def _extract_gpx_gpif(raw: bytes) -> bytes:
    if raw[:4] == b"BCFS":
        return _extract_bcfs_file(raw, "score.gpif")
    if raw[:4] == b"BCFZ":
        # Try MSB-first stream first, then GP6 reversed-bit variant if header doesn't match BCFS
        cand = _decompress_bcfz(raw, reversed_order=False)
        if cand[:4] == b"BCFS":
            return _extract_bcfs_file(cand, "score.gpif")
        cand_rev = _decompress_bcfz(raw, reversed_order=True)
        if cand_rev[:4] == b"BCFS":
            return _extract_bcfs_file(cand_rev, "score.gpif")
        raise TabParseError("Failed to decompress GPX BCFZ container into BCFS")
    raise TabParseError("Unsupported GPX header (expected BCFS or BCFZ)")


# ---------------------------------------------------------------------------
# GPIF XML parser (GP6 / GP7 / GP8)
# ---------------------------------------------------------------------------

def _rhythm_quarters(rhythm_elem: ET.Element | None) -> float:
    if rhythm_elem is None:
        return 1.0
    nv = _find_text(rhythm_elem, "NoteValue", "Quarter")
    base = GPIF_NOTE_VALUES.get(nv, 1.0)
    dot_el = rhythm_elem.find("AugmentationDot")
    if dot_el is not None:
        try:
            dots = int(dot_el.attrib.get("count", "1"))
        except ValueError:
            dots = 1
        if dots == 1:
            base *= 1.5
        elif dots == 2:
            base *= 1.75
        elif dots >= 3:
            base *= 1.875
    tup = rhythm_elem.find("PrimaryTuplet")
    if tup is not None:
        try:
            num = int(tup.attrib.get("num", "1"))
            den = int(tup.attrib.get("den", "1"))
            if num > 0 and den > 0:
                base *= den / float(num)
        except ValueError:
            pass
    return max(0.015625, base)


def _parse_gpif_xml(xml_bytes: bytes, source_path: str) -> TabScore:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise TabParseError(f"Invalid score.gpif XML: {exc}") from exc

    # Strip any XML namespaces defensively
    for el in root.iter():
        if "}" in el.tag:
            el.tag = _strip_ns(el.tag)

    score_el = root.find("Score")
    title = _find_text(score_el, "Title", "")
    artist = _find_text(score_el, "Artist", "")

    master_track = root.find("MasterTrack")
    track_order = _parse_int_list(_find_text(master_track, "Tracks", ""))

    # Tempo automations keyed by bar index -> list of (pos_frac, quarter_bpm)
    tempo_auto: dict[int, list[tuple[float, float]]] = {}
    if master_track is not None:
        for auto in master_track.findall("./Automations/Automation"):
            if _find_text(auto, "Type", "") != "Tempo":
                continue
            try:
                bar_idx = int(_find_text(auto, "Bar", "0"))
                pos_frac = float(_find_text(auto, "Position", "0"))
            except ValueError:
                continue
            val_parts = _find_text(auto, "Value", "").split()
            if not val_parts:
                continue
            try:
                bpm = float(val_parts[0])
                ref = int(val_parts[1]) if len(val_parts) > 1 else 2
            except ValueError:
                continue
            if bpm <= 0.0:
                continue
            q_bpm = bpm * GPIF_REF_NOTE_FACTOR.get(ref, 1.0)
            tempo_auto.setdefault(bar_idx, []).append((max(0.0, min(1.0, pos_frac)), q_bpm))

    for bar_idx in tempo_auto:
        tempo_auto[bar_idx].sort(key=lambda pair: pair[0])

    # Lookup tables for bars, voices, beats, rhythms, notes
    bars_by_id = {b.attrib.get("id", ""): b for b in root.findall("./Bars/Bar")}
    voices_by_id = {v.attrib.get("id", ""): v for v in root.findall("./Voices/Voice")}
    beats_by_id = {b.attrib.get("id", ""): b for b in root.findall("./Beats/Beat")}
    rhythms_by_id = {r.attrib.get("id", ""): r for r in root.findall("./Rhythms/Rhythm")}
    notes_by_id = {n.attrib.get("id", ""): n for n in root.findall("./Notes/Note")}

    # Parse MasterBars
    master_bars = root.findall("./MasterBars/MasterBar")
    if not master_bars:
        raise TabParseError("No MasterBars found in score.gpif")

    bar_meta = []
    cur_num, cur_den = 4, 4
    cur_tempo = 120.0
    for idx, mb in enumerate(master_bars):
        t_text = _find_text(mb, "Time", "")
        if "/" in t_text:
            parts_t = t_text.split("/", 1)
            try:
                cur_num = max(1, int(parts_t[0].strip()))
                cur_den = max(1, int(parts_t[1].strip()))
            except ValueError:
                pass
        t_list = tempo_auto.get(idx, [])
        mid_changes: list[tuple[float, float]] = []
        if t_list:
            for pf, tb in t_list:
                if pf <= 1e-4:
                    cur_tempo = tb
                else:
                    mid_changes.append((pf, tb))
            if mid_changes:
                # Bar tempo at start stays cur_tempo; update running tempo after bar
                next_tempo = mid_changes[-1][1]
            else:
                next_tempo = cur_tempo
        else:
            next_tempo = cur_tempo

        rep_el = mb.find("Repeat")
        rep_start = False
        rep_end = 0
        if rep_el is not None:
            rep_start = rep_el.attrib.get("start", "false").lower() == "true"
            if rep_el.attrib.get("end", "false").lower() == "true":
                try:
                    rep_end = max(2, int(rep_el.attrib.get("count", "2")))
                except ValueError:
                    rep_end = 2

        alt_endings = tuple(_parse_int_list(_find_text(mb, "AlternateEndings", "")))
        sec_text = _find_text(mb, "./Section/Text", "")
        bar_ids = _parse_int_list(_find_text(mb, "Bars", ""))
        bar_meta.append({
            "index": idx,
            "time_num": cur_num,
            "time_den": cur_den,
            "tempo_bpm": cur_tempo,
            "tempo_changes": tuple(mid_changes),
            "repeat_start": rep_start,
            "repeat_end": rep_end,
            "alt_endings": alt_endings,
            "section": sec_text,
            "bar_ids": bar_ids,
        })
        cur_tempo = next_tempo

    # Parse Tracks
    track_elems = {t.attrib.get("id", ""): t for t in root.findall("./Tracks/Track")}
    if track_order:
        ordered_ids = [str(i) for i in track_order if str(i) in track_elems]
        for tid in track_elems:
            if tid not in ordered_ids:
                ordered_ids.append(tid)
    else:
        ordered_ids = list(track_elems.keys())

    if not ordered_ids:
        raise TabParseError("No Tracks found in score.gpif")

    def _parse_note(note_el: ET.Element, is_perc: bool, is_fretted: bool, str_count: int) -> tuple[TabNote | None, bool, bool]:
        props: dict[str, ET.Element] = {}
        for p in note_el.findall("./Properties/Property"):
            props[p.attrib.get("name", "")] = p

        # String index in GPIF is 0 = lowest string (bottom line)
        gpif_str = None
        if "String" in props:
            sv = _find_text(props["String"], "String", "")
            try:
                gpif_str = int(sv)
            except ValueError:
                pass
        display_str = 0
        if is_fretted and gpif_str is not None and str_count > 0:
            display_str = max(0, min(str_count - 1, (str_count - 1) - gpif_str))

        fret = None
        if "Fret" in props:
            fv = _find_text(props["Fret"], "Fret", "")
            try:
                fret = int(fv)
            except ValueError:
                pass

        midi = None
        if "Midi" in props:
            mv = _find_text(props["Midi"], "Number", "") or _find_text(props["Midi"], "Midi", "")
            try:
                midi = int(mv)
            except ValueError:
                pass
        if is_perc and midi is None and fret is not None:
            midi = fret

        dead = False
        if "Muted" in props:
            en = props["Muted"].find("Enable")
            dead = en is not None
        ghost = _find_text(note_el, "AntiAccent", "") == "Normal" or (
            "Ghost" in props and props["Ghost"].find("Enable") is not None
        )
        tie_el = note_el.find("Tie")
        tied = tie_el is not None and tie_el.attrib.get("destination", "false").lower() == "true"

        hopo_origin = "HopoOrigin" in props and props["HopoOrigin"].find("Enable") is not None
        hopo_dest = "HopoDestination" in props and props["HopoDestination"].find("Enable") is not None
        slide = "Slide" in props
        vibrato = bool(_find_text(note_el, "Vibrato", "")) or ("Vibrato" in props and props["Vibrato"].find("Enable") is not None)
        bend = "Bended" in props and props["Bended"].find("Enable") is not None
        palm_mute = "PalmMuted" in props and props["PalmMuted"].find("Enable") is not None

        label = ""
        if is_perc:
            label = _drum_label(midi)
        elif not is_fretted and midi is not None:
            label = midi_to_note_name(midi, include_octave=True)

        if not is_perc and is_fretted and fret is None and not dead:
            return (None, hopo_origin, hopo_dest)

        note = TabNote(
            string=display_str,
            fret=fret,
            midi=midi,
            label=label,
            tied=tied,
            dead=dead,
            ghost=ghost,
            hopo="",
            slide=slide,
            vibrato=vibrato,
            bend=bend,
            palm_mute=palm_mute,
        )
        return (note, hopo_origin, hopo_dest)

    parts: list[TabPart] = []
    for p_idx, tid in enumerate(ordered_ids):
        t_el = track_elems[tid]
        name = _find_text(t_el, "Name", f"Part {p_idx + 1}")
        inst_type = _find_text(t_el, "./InstrumentSet/Type", "").lower()
        midi_ch = -1
        mc_text = _find_text(t_el, "./MidiConnection/PrimaryChannel", "")
        if mc_text:
            try:
                midi_ch = int(mc_text)
            except ValueError:
                pass
        is_perc = ("drum" in inst_type or "percussion" in inst_type or midi_ch in (9,))

        # Look for tuning pitches in Track/Properties or Track/Staves/Staff/Properties
        tuning_pitches: list[int] = []
        for p_el in t_el.findall("./Staves/Staff/Properties/Property") + t_el.findall("./Properties/Property"):
            if p_el.attrib.get("name") == "Tuning":
                tuning_pitches = _parse_int_list(_find_text(p_el, "Pitches", ""))
                if tuning_pitches:
                    break

        is_fretted = (not is_perc) and len(tuning_pitches) > 0
        # GPIF pitches are low-to-high; reverse for top-to-bottom display
        tuning_high_to_low = tuple(reversed(tuning_pitches)) if is_fretted else ()
        tuning_labels = tuple(midi_to_note_name(m) for m in tuning_high_to_low)
        str_count = len(tuning_high_to_low) if is_fretted else 0

        measures: list[TabMeasure] = []
        prev_hopo_origin: dict[int, int | None] = {}
        for meta in bar_meta:
            bar_ids = meta["bar_ids"]
            bar_el = None
            if p_idx < len(bar_ids):
                bar_el = bars_by_id.get(str(bar_ids[p_idx]))

            beats_out: list[TabBeat] = []
            if bar_el is not None:
                voice_ids = _parse_int_list(_find_text(bar_el, "Voices", ""))
                v_id = next((str(vid) for vid in voice_ids if vid >= 0), None)
                voice_el = voices_by_id.get(v_id) if v_id is not None else None
                if voice_el is not None:
                    beat_ids = _parse_int_list(_find_text(voice_el, "Beats", ""))
                    bar_quarters = max(0.25, meta["time_num"] * (4.0 / meta["time_den"]))
                    raw_beats = []
                    total_q = 0.0
                    for bid in beat_ids:
                        b_el = beats_by_id.get(str(bid))
                        if b_el is None:
                            continue
                        r_el = b_el.find("Rhythm")
                        r_id = r_el.attrib.get("ref", "") if r_el is not None else ""
                        dur_q = _rhythm_quarters(rhythms_by_id.get(r_id))
                        raw_beats.append((b_el, dur_q))
                        total_q += dur_q
                    norm_q = max(bar_quarters, total_q) if raw_beats else bar_quarters
                    cur_q = 0.0
                    for b_el, dur_q in raw_beats:
                        start_frac = min(0.999, cur_q / norm_q) if norm_q > 0 else 0.0
                        cur_q += dur_q
                        b_text = _find_text(b_el, "FreeText", "")
                        n_ids = _parse_int_list(_find_text(b_el, "Notes", ""))
                        notes_list: list[TabNote] = []
                        beat_pm = False
                        next_hopo_origin: dict[int, int | None] = {}
                        for nid in n_ids:
                            n_el = notes_by_id.get(str(nid))
                            if n_el is None:
                                continue
                            parsed_n, is_orig, is_dest = _parse_note(n_el, is_perc, is_fretted, str_count)
                            if parsed_n is None:
                                continue
                            hopo_ch = ""
                            if is_fretted and is_dest and parsed_n.string in prev_hopo_origin:
                                pf = prev_hopo_origin[parsed_n.string]
                                if pf is not None and parsed_n.fret is not None:
                                    if parsed_n.fret > pf:
                                        hopo_ch = "h"
                                    elif parsed_n.fret < pf:
                                        hopo_ch = "p"
                            if hopo_ch:
                                parsed_n = replace(parsed_n, hopo=hopo_ch)
                            if parsed_n.palm_mute:
                                beat_pm = True
                            if is_orig and parsed_n.fret is not None:
                                next_hopo_origin[parsed_n.string] = parsed_n.fret
                            notes_list.append(parsed_n)
                        prev_hopo_origin = next_hopo_origin
                        beats_out.append(TabBeat(
                            start_frac=start_frac,
                            dur_quarters=dur_q,
                            rest=(len(notes_list) == 0),
                            notes=tuple(notes_list),
                            palm_mute=beat_pm,
                            text=b_text,
                        ))

            measures.append(TabMeasure(
                index=meta["index"],
                bar_number=meta["index"] + 1,
                time_num=meta["time_num"],
                time_den=meta["time_den"],
                tempo_bpm=meta["tempo_bpm"],
                tempo_changes=meta["tempo_changes"],
                repeat_start=meta["repeat_start"],
                repeat_end=meta["repeat_end"],
                alt_endings=meta["alt_endings"],
                section=meta["section"],
                beats=tuple(beats_out),
            ))

        parts.append(TabPart(
            index=p_idx,
            name=name,
            is_percussion=is_perc,
            is_fretted=is_fretted,
            string_count=str_count,
            tuning_midi=tuning_high_to_low,
            tuning_labels=tuning_labels,
            measures=tuple(measures),
        ))

    return TabScore(
        title=title,
        artist=artist,
        parts=tuple(parts),
        bar_count=len(bar_meta),
        source_path=source_path,
    )


# ---------------------------------------------------------------------------
# Legacy GP3 / GP4 / GP5 binary parser
# ---------------------------------------------------------------------------

class _BinReader:
    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)
        self._len = len(data)

    def tell(self) -> int:
        return self._buf.tell()

    def remaining(self) -> int:
        return self._len - self._buf.tell()

    def skip(self, n: int):
        self._buf.seek(n, io.SEEK_CUR)

    def read(self, n: int) -> bytes:
        b = self._buf.read(n)
        if len(b) < n:
            raise TabParseError("Unexpected end of Guitar Pro binary file")
        return b

    def u8(self) -> int:
        return struct.unpack("<B", self.read(1))[0]

    def i8(self) -> int:
        return struct.unpack("<b", self.read(1))[0]

    def i16(self) -> int:
        return struct.unpack("<h", self.read(2))[0]

    def i32(self) -> int:
        return struct.unpack("<i", self.read(4))[0]

    def bool(self) -> bool:
        return self.u8() != 0

    @staticmethod
    def _decode_str(raw: bytes) -> str:
        try:
            return raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            return raw.decode("latin-1", errors="ignore").strip()

    def byte_size_str(self, max_len: int) -> str:
        length = self.u8()
        raw = self.read(max_len)
        return self._decode_str(raw[: min(length, max_len)])

    def int_byte_size_str(self) -> str:
        total = self.i32()
        if total <= 0:
            return ""
        raw = self.read(total)
        if not raw:
            return ""
        length = raw[0]
        return self._decode_str(raw[1 : 1 + min(length, total - 1)])

    def int_size_str(self) -> str:
        length = self.i32()
        if length <= 0:
            return ""
        return self._decode_str(self.read(length))


def _parse_gp345(raw: bytes, source_path: str) -> TabScore:
    r = _BinReader(raw)
    ver_str = r.byte_size_str(30)
    if "v5.10" in ver_str:
        ver = (5, 10)
    elif "v5.00" in ver_str or "v5." in ver_str:
        ver = (5, 0)
    elif "v4." in ver_str:
        ver = (4, 6)
    elif "v3." in ver_str:
        ver = (3, 0)
    else:
        raise TabParseError(f"Unsupported Guitar Pro binary version: {ver_str!r}")

    title = r.int_byte_size_str()
    _subtitle = r.int_byte_size_str()
    artist = r.int_byte_size_str()
    _album = r.int_byte_size_str()
    if ver >= (5, 0):
        _words = r.int_byte_size_str()
        _music = r.int_byte_size_str()
    else:
        _author = r.int_byte_size_str()
    _copyright = r.int_byte_size_str()
    _tab_by = r.int_byte_size_str()
    _instr = r.int_byte_size_str()
    notice_count = r.i32()
    for _ in range(max(0, notice_count)):
        r.int_byte_size_str()

    if ver < (5, 0):
        _triplet_feel = r.bool()

    if ver >= (4, 0):
        _lyric_track = r.i32()
        for _ in range(5):
            r.i32()
            r.int_size_str()

    if ver >= (5, 10):
        r.skip(19)  # RSE master effect (volume i32 + i32 + 11 equalizer i8)
    if ver >= (5, 0):
        # Page setup
        for _ in range(7):
            r.i32()
        r.i16()  # flags
        for _ in range(10):
            r.int_byte_size_str()
        r.int_byte_size_str()  # tempoName

    tempo = float(max(20, r.i32()))
    if ver >= (5, 10):
        r.skip(1)  # hideTempo
    if ver >= (4, 0):
        r.i32()  # key
        if ver >= (5, 0):
            r.i8()  # octave
    elif ver >= (3, 0):
        r.i32()  # key

    # 64 MIDI channels (4 ports × 16)
    channels = []
    for _ in range(64):
        instr = r.i32()
        r.skip(8)
        channels.append(instr)

    if ver >= (5, 0):
        # Directions (19 × i16) + master reverb (i32)
        r.skip(19 * 2 + 4)

    measure_count = r.i32()
    track_count = r.i32()
    if measure_count <= 0 or track_count <= 0 or measure_count > 5000 or track_count > 64:
        raise TabParseError(f"Invalid GP measure/track counts ({measure_count}, {track_count})")

    # Measure headers
    headers = []
    cur_num, cur_den = 4, 4
    for m_idx in range(measure_count):
        if ver >= (5, 0) and m_idx > 0:
            r.skip(1)
        flags = r.u8()
        if flags & 0x01:
            cur_num = max(1, r.i8())
        if flags & 0x02:
            cur_den = max(1, r.i8())
        rep_start = bool(flags & 0x04)
        rep_end = 0
        if flags & 0x08:
            rep_end = max(2, r.i8() + (0 if ver >= (5, 0) else 1))
        alt_endings: tuple[int, ...] = ()
        section = ""
        if ver >= (5, 0):
            if flags & 0x20:
                section = r.int_byte_size_str()
                r.skip(4)  # marker color
            if flags & 0x40:
                r.skip(2)  # key signature
            if flags & 0x10:
                mask = r.u8()
                alt_endings = tuple(i + 1 for i in range(8) if mask & (1 << i))
            if flags & 0x03:
                r.skip(4)  # beam eight notes
            if not (flags & 0x10):
                r.skip(1)
            r.skip(1)  # triplet feel
        else:
            if flags & 0x10:
                mask = r.u8()
                alt_endings = tuple(i + 1 for i in range(8) if mask & (1 << i))
            if flags & 0x20:
                section = r.int_byte_size_str()
                r.skip(4)  # marker color
            if flags & 0x40:
                r.skip(2)  # key signature
        headers.append({
            "index": m_idx,
            "time_num": cur_num,
            "time_den": cur_den,
            "rep_start": rep_start,
            "rep_end": rep_end,
            "alt_endings": alt_endings,
            "section": section,
        })

    # Tracks
    tracks_meta = []
    for t_idx in range(track_count):
        if ver >= (5, 10):
            if t_idx == 0:
                r.skip(1)
        elif ver >= (5, 0):
            r.skip(1)
        t_flags = r.u8()
        t_name = r.byte_size_str(40)
        str_count = max(0, min(12, r.i32()))
        raw_tunings = [r.i32() for _ in range(7)]
        port = r.i32()
        channel = r.i32()
        _fx_channel = r.i32()
        _frets = r.i32()
        _capo = r.i32()
        r.skip(4)  # color
        if ver >= (5, 0):
            r.skip(45 if ver >= (5, 10) else 44)  # flags2 + autoAcc + midiBank + RSE settings/instrument (15 B in v5.00, 16 B in v5.10)
            if ver >= (5, 10):
                r.skip(4)
                r.int_byte_size_str()
                r.int_byte_size_str()
        is_perc = bool(t_flags & 0x01) or channel == 10
        tuning_htl = tuple(raw_tunings[:str_count]) if (not is_perc and str_count > 0) else ()
        tracks_meta.append({
            "index": t_idx,
            "name": t_name or f"Part {t_idx + 1}",
            "is_perc": is_perc,
            "is_fretted": (not is_perc and str_count > 0),
            "str_count": str_count,
            "tuning": tuning_htl,
            "port": port,
            "channel": channel,
        })

    if ver >= (5, 0):
        r.skip(1 if ver >= (5, 10) else 2)

    def _read_note_effects() -> dict:
        fx = {"slide": False, "vibrato": False, "bend": False, "hopo": False, "palm_mute": False, "ghost": False}
        f1 = r.u8()
        f2 = r.u8() if ver >= (4, 0) else 0
        if f1 & 0x01:  # bend
            fx["bend"] = True
            r.skip(1)
            r.i32()
            n_pts = r.i32()
            r.skip(max(0, n_pts) * 9)
        if f1 & 0x10:  # grace note
            r.skip(5 if ver >= (5, 0) else 4)
        if f2 & 0x04:  # tremolo picking
            r.skip(1)
        if f2 & 0x08:  # slide
            fx["slide"] = True
            r.skip(1)
        if f2 & 0x10:  # harmonic
            ht = r.u8()
            if ver >= (5, 0) and ht == 2:
                r.skip(3)
            elif ver >= (5, 0) and ht == 3:
                r.skip(1)
        if f2 & 0x20:  # trill
            r.skip(2)
        if f1 & 0x02:
            fx["hopo"] = True
        if f1 & 0x08:
            r.skip(0)
        if f2 & 0x02:
            fx["palm_mute"] = True
        if f2 & 0x40:
            fx["vibrato"] = True
        return fx

    def _read_beat_effects() -> tuple[bool, bool]:
        f1 = r.u8()
        f2 = r.u8() if ver >= (4, 0) else 0
        if f1 & 0x20:
            r.skip(1 if ver >= (4, 0) else 2)
            if ver < (4, 0):
                r.skip(2)
        if f2 & 0x04:  # tremolo bar
            r.skip(1)
            r.i32()
            n_pts = r.i32()
            r.skip(max(0, n_pts) * 9)
        if f1 & 0x40:
            r.skip(2)
        if f2 & 0x02:
            r.skip(1)
        return (False, False)

    def _read_mix_table() -> float | None:
        r.i8()  # instrument
        if ver >= (5, 0):
            r.skip(16)  # RSE instrument
        vol = r.i8()
        bal = r.i8()
        cho = r.i8()
        rev = r.i8()
        pha = r.i8()
        tre = r.i8()
        if ver >= (5, 0):
            r.int_byte_size_str()  # tempoName
        new_tempo = r.i32()
        for val in (vol, bal, cho, rev, pha, tre):
            if val >= 0:
                r.i8()
        if new_tempo >= 0:
            r.i8()  # tempo duration
            if ver >= (5, 10):
                r.skip(1)
        if ver >= (4, 0):
            r.skip(1)
        if ver >= (5, 0):
            r.skip(1)
            if ver >= (5, 10):
                r.int_byte_size_str()
                r.int_byte_size_str()
        return float(new_tempo) if new_tempo > 0 else None

    part_measures: list[list[TabMeasure]] = [[] for _ in range(track_count)]
    cur_tempo = tempo

    for m_idx in range(measure_count):
        hm = headers[m_idx]
        bar_tempo = cur_tempo
        tempo_changes: list[tuple[float, float]] = []
        bar_quarters = max(0.25, hm["time_num"] * (4.0 / hm["time_den"]))

        for t_idx in range(track_count):
            tm = tracks_meta[t_idx]
            voices = 2 if ver >= (5, 0) else 1
            beats_v0: list[TabBeat] = []
            for v_idx in range(voices):
                beat_count = r.i32()
                raw_beats = []
                total_q = 0.0
                for _ in range(max(0, beat_count)):
                    b_flags = r.u8()
                    status = r.u8() if (b_flags & 0x40) else 1
                    dur_exp = r.i8()
                    dur_q = 4.0 / (2.0 ** (dur_exp + 2))
                    if b_flags & 0x01:
                        dur_q *= 1.5
                    if b_flags & 0x20:
                        tup_n = r.i32()
                        if tup_n == 3:
                            dur_q *= 2.0 / 3.0
                        elif tup_n == 5:
                            dur_q *= 4.0 / 5.0
                        elif tup_n == 6:
                            dur_q *= 4.0 / 6.0
                        elif tup_n == 7:
                            dur_q *= 4.0 / 7.0
                        elif tup_n in (9, 10, 11, 12, 13):
                            dur_q *= 8.0 / tup_n
                    if b_flags & 0x02:  # chord (skip minimally)
                        if ver >= (5, 0):
                            r.skip(17)
                            r.byte_size_str(21)
                            r.skip(2 + 4 + 7 * 4 + 1 + 5 * 3 + 7 + 1 + 7 + 1)
                        else:
                            raise TabParseError("GP3/4 chord diagrams not supported in legacy parser")
                    b_text = r.int_byte_size_str() if (b_flags & 0x04) else ""
                    if b_flags & 0x08:
                        _read_beat_effects()
                    new_t = _read_mix_table() if (b_flags & 0x10) else None
                    if new_t is not None:
                        if total_q <= 1e-4:
                            bar_tempo = new_t
                            cur_tempo = new_t
                        else:
                            tempo_changes.append((total_q, new_t))
                            cur_tempo = new_t

                    str_mask = r.u8()
                    notes_list: list[TabNote] = []
                    beat_pm = False
                    for s_bit in range(7):
                        if not (str_mask & (1 << (6 - s_bit))):
                            continue
                        n_flags = r.u8()
                        n_type = r.u8() if (n_flags & 0x20) else 1
                        if ver < (5, 0) and (n_flags & 0x01):
                            r.skip(2)
                        if n_flags & 0x10:
                            r.skip(1)  # velocity
                        fret = r.i8() if (n_flags & 0x20) else 0
                        if n_flags & 0x80:
                            r.skip(2)
                        if ver >= (5, 0) and (n_flags & 0x01):
                            r.skip(8)
                        if ver >= (5, 0):
                            r.skip(1)
                        fx = _read_note_effects() if (n_flags & 0x08) else {}
                        if fx.get("palm_mute"):
                            beat_pm = True
                        if status == 0 or status == 2:
                            continue
                        disp_str = s_bit
                        if tm["is_fretted"] and disp_str >= tm["str_count"]:
                            continue
                        midi = (tm["tuning"][disp_str] + fret) if (tm["is_fretted"] and disp_str < len(tm["tuning"])) else fret
                        lbl = _drum_label(midi) if tm["is_perc"] else (midi_to_note_name(midi, True) if not tm["is_fretted"] else "")
                        notes_list.append(TabNote(
                            string=disp_str if tm["is_fretted"] else 0,
                            fret=max(0, fret),
                            midi=midi,
                            label=lbl,
                            tied=(n_type == 2),
                            dead=(n_type == 3),
                            ghost=bool(n_flags & 0x04),
                            hopo="h" if fx.get("hopo") else "",
                            slide=bool(fx.get("slide")),
                            vibrato=bool(fx.get("vibrato")),
                            bend=bool(fx.get("bend")),
                            palm_mute=bool(fx.get("palm_mute")),
                        ))
                    if ver >= (5, 0):
                        flags2 = r.i16()
                        if flags2 & 0x0800:
                            r.skip(1)
                    if v_idx == 0:
                        raw_beats.append((dur_q, status == 2 or not notes_list, tuple(notes_list), beat_pm, b_text))
                        total_q += dur_q
                if v_idx == 0:
                    norm_q = max(bar_quarters, total_q) if raw_beats else bar_quarters
                    cq = 0.0
                    for dq, is_rest, nl, bpm_flag, bt in raw_beats:
                        beats_v0.append(TabBeat(
                            start_frac=min(0.999, cq / norm_q) if norm_q > 0 else 0.0,
                            dur_quarters=dq,
                            rest=is_rest,
                            notes=nl,
                            palm_mute=bpm_flag,
                            text=bt,
                        ))
                        cq += dq
            if ver >= (5, 0) and r.remaining() > 0:
                r.skip(1)  # linebreak
            part_measures[t_idx].append(TabMeasure(
                index=m_idx,
                bar_number=m_idx + 1,
                time_num=hm["time_num"],
                time_den=hm["time_den"],
                tempo_bpm=bar_tempo,
                tempo_changes=tuple((min(0.999, q / bar_quarters), t) for q, t in tempo_changes),
                repeat_start=hm["rep_start"],
                repeat_end=hm["rep_end"],
                alt_endings=hm["alt_endings"],
                section=hm["section"],
                beats=tuple(beats_v0),
            ))

    parts = []
    for t_idx, tm in enumerate(tracks_meta):
        parts.append(TabPart(
            index=t_idx,
            name=tm["name"],
            is_percussion=tm["is_perc"],
            is_fretted=tm["is_fretted"],
            string_count=tm["str_count"],
            tuning_midi=tm["tuning"],
            tuning_labels=tuple(midi_to_note_name(m) for m in tm["tuning"]),
            measures=tuple(part_measures[t_idx]),
        ))
    return TabScore(
        title=title,
        artist=artist,
        parts=tuple(parts),
        bar_count=measure_count,
        source_path=source_path,
    )


def parse_tab_file(path: str | Path) -> TabScore:
    p = Path(path)
    if not p.is_file():
        raise TabParseError(f"Tab file not found: {p}")
    ext = p.suffix.lower()
    raw = p.read_bytes()
    if ext == ".gp":
        try:
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                name = next(
                    (n for n in zf.namelist() if n.lower().endswith("score.gpif")),
                    None,
                )
                if not name:
                    raise TabParseError("score.gpif not found inside .gp archive")
                xml_bytes = zf.read(name)
        except zipfile.BadZipFile as exc:
            raise TabParseError(f"Invalid .gp ZIP archive: {exc}") from exc
        return _parse_gpif_xml(xml_bytes, str(p))
    if ext == ".gpx":
        xml_bytes = _extract_gpx_gpif(raw)
        return _parse_gpif_xml(xml_bytes, str(p))
    if ext in (".gp3", ".gp4", ".gp5"):
        return _parse_gp345(raw, str(p))
    raise TabParseError(f"Unsupported tab extension: {ext}")


# ---------------------------------------------------------------------------
# Playback traversal & Sync Anchor timing engine
# ---------------------------------------------------------------------------

def _measure_duration_sec(m: TabMeasure) -> tuple[float, float]:
    beat_quarters = max(0.25, m.time_num * (4.0 / max(1, m.time_den)))
    bpm = max(1.0, float(m.tempo_bpm or 120.0))
    if not m.tempo_changes:
        return (beat_quarters, beat_quarters * (60.0 / bpm))
    pts = [(0.0, bpm)] + sorted(
        [(max(0.0, min(1.0, float(f))), max(1.0, float(b))) for f, b in m.tempo_changes],
        key=lambda x: x[0],
    )
    dur = 0.0
    for i, (f0, b0) in enumerate(pts):
        f1 = pts[i + 1][0] if i + 1 < len(pts) else 1.0
        if f1 > f0:
            dur += beat_quarters * (f1 - f0) * (60.0 / b0)
    return (beat_quarters, max(0.05, dur))


def build_playback_slots(score: TabScore) -> list[PlaybackSlot]:
    if not score.parts or not score.parts[0].measures:
        return []
    measures = score.parts[0].measures
    n = len(measures)
    safety_cap = max(n * 8, 64)

    slots: list[PlaybackSlot] = []
    idx = 0
    rep_start = 0
    pass_num = 1
    in_repeat_block = False
    last_rep_end = -1
    end_remaining: dict[int, int] = {}

    while 0 <= idx < n and len(slots) < safety_cap:
        m = measures[idx]
        if in_repeat_block and last_rep_end >= 0 and idx > last_rep_end and not m.alt_endings:
            pass_num = 1
            in_repeat_block = False
            last_rep_end = -1
            rep_start = idx
        if m.repeat_start and not in_repeat_block:
            rep_start = idx
            pass_num = 1
            in_repeat_block = True

        # Alternate ending check: skip measures restricted to other passes
        if m.alt_endings and pass_num not in m.alt_endings:
            idx += 1
            continue

        beat_q, dur_s = _measure_duration_sec(m)
        slots.append(PlaybackSlot(
            slot_idx=len(slots),
            measure_idx=idx,
            bar_number=m.bar_number,
            pass_num=pass_num,
            beat_quarters=beat_q,
            nominal_duration=dur_s,
            start_time=0.0,
            end_time=0.0,
        ))

        if m.repeat_end >= 2:
            rem = end_remaining.get(idx, m.repeat_end - 1)
            if rem > 0:
                end_remaining[idx] = rem - 1
                last_rep_end = idx
                pass_num += 1
                idx = rep_start
                in_repeat_block = True
                continue
            else:
                end_remaining.pop(idx, None)
                pass_num = 1
                in_repeat_block = False
                last_rep_end = -1
                rep_start = idx + 1
        idx += 1

    return compute_slot_timings(slots, sync_anchors=(), offset=0.0)


def compute_slot_timings(
    slots: list[PlaybackSlot],
    sync_anchors=(),
    offset: float = 0.0,
) -> list[PlaybackSlot]:
    if not slots:
        return []
    raw_t = [0.0]
    acc = 0.0
    for s in slots:
        acc += max(0.01, float(s.nominal_duration))
        raw_t.append(acc)

    # Map anchors -> slot_idx (dedupe keeping last)
    anchor_map: dict[int, float] = {}
    for a in sync_anchors or ():
        try:
            bar_num = int(a["bar"])
            pass_num = int(a.get("pass", 1))
            t_val = float(a["time"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(t_val):
            continue
        matched = next(
            (s.slot_idx for s in slots if s.bar_number == bar_num and s.pass_num == pass_num),
            None,
        )
        if matched is None:
            matched = next((s.slot_idx for s in slots if s.bar_number == bar_num), None)
        if matched is not None:
            anchor_map[matched] = t_val

    anchors = sorted(anchor_map.items(), key=lambda pair: pair[0])
    n = len(slots)
    base_t = [0.0] * (n + 1)

    if not anchors:
        base_t = raw_t
    else:
        s0, t0 = anchors[0]
        for i in range(s0 + 1):
            base_t[i] = t0 - (raw_t[s0] - raw_t[i])
        for k in range(len(anchors) - 1):
            sa, ta = anchors[k]
            sb, tb = anchors[k + 1]
            raw_span = max(1e-6, raw_t[sb] - raw_t[sa])
            scale = (tb - ta) / raw_span
            for i in range(sa, sb + 1):
                base_t[i] = ta + (raw_t[i] - raw_t[sa]) * scale
        sl, tl = anchors[-1]
        for i in range(sl, n + 1):
            base_t[i] = tl + (raw_t[i] - raw_t[sl])

    off = float(offset or 0.0)
    out = []
    for i, s in enumerate(slots):
        st = base_t[i] + off
        et = max(st + 0.01, base_t[i + 1] + off)
        out.append(replace(s, start_time=st, end_time=et))
    return out


def locate_time(slots: list[PlaybackSlot], t: float) -> tuple[int, float]:
    if not slots:
        return (0, 0.0)
    t = float(t)
    if t <= slots[0].start_time:
        return (0, 0.0)
    if t >= slots[-1].end_time:
        return (len(slots) - 1, 1.0)
    starts = [s.start_time for s in slots]
    idx = bisect.bisect_right(starts, t) - 1
    idx = max(0, min(len(slots) - 1, idx))
    s = slots[idx]
    span = max(1e-6, s.end_time - s.start_time)
    frac = max(0.0, min(1.0, (t - s.start_time) / span))
    return (idx, frac)


def pick_slot_for_measure(
    slots: list[PlaybackSlot],
    measure_idx: int,
    current_time: float,
) -> PlaybackSlot | None:
    cands = [s for s in slots if s.measure_idx == measure_idx]
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    return min(cands, key=lambda s: abs(s.start_time - float(current_time)))
