"""Unit tests for gp_parser.py covering GPIF (.gp/.gpx), legacy GP3/4/5, repeats, and Sync Anchors."""

from __future__ import annotations

import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from gp_parser import (
    PlaybackSlot,
    TabMeasure,
    TabParseError,
    TabPart,
    TabScore,
    build_playback_slots,
    compute_slot_timings,
    format_tuning_short,
    locate_time,
    midi_to_note_name,
    parse_tab_file,
    pick_slot_for_measure,
)

# Full GPIF fixture covering:
# - 4-string Drop D Bass (GPIF low->high: 26,33,38,43)
# - 6-string standard Guitar (40,45,50,55,59,64)
# - Drums (channel 9)
# - Non-fretted Synth/Keys (no Tuning property)
# - HOPO ascending ("h") and descending ("p"), tie, dead, ghost, slide, vibrato, bend, palm mute
# - Dotted eighth, triplet eighth, mid-bar tempo automation with refNote factors
# - Repeats + alternate endings (1., 2.) + section markers
RICH_GPIF_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<GPIF>
  <Score><Title>Rich Test</Title><Artist>Unit Band</Artist></Score>
  <MasterTrack>
    <Tracks>0 1 2 3</Tracks>
    <Automations>
      <Automation><Type>Tempo</Type><Bar>0</Bar><Position>0</Position><Value>120 2</Value></Automation>
      <Automation><Type>Tempo</Type><Bar>0</Bar><Position>0.5</Position><Value>60 4</Value></Automation>
      <Automation><Type>Tempo</Type><Bar>2</Bar><Position>0</Position><Value>80 3</Value></Automation>
      <Automation><Type>Tempo</Type><Bar>3</Bar><Position>0</Position><Value>240 1</Value></Automation>
    </Automations>
  </MasterTrack>
  <Tracks>
    <Track id="0">
      <Name>Bass</Name>
      <InstrumentSet><Type>electricBass</Type></InstrumentSet>
      <Staves><Staff><Properties>
        <Property name="Tuning"><Pitches>26 33 38 43</Pitches></Property>
      </Properties></Staff></Staves>
    </Track>
    <Track id="1">
      <Name>Lead Guitar</Name>
      <InstrumentSet><Type>electricGuitar</Type></InstrumentSet>
      <Staves><Staff><Properties>
        <Property name="Tuning"><Pitches>40 45 50 55 59 64</Pitches></Property>
      </Properties></Staff></Staves>
    </Track>
    <Track id="2">
      <Name>Drums</Name>
      <InstrumentSet><Type>drumKit</Type></InstrumentSet>
      <MidiConnection><PrimaryChannel>9</PrimaryChannel></MidiConnection>
    </Track>
    <Track id="3">
      <Name>Synth Pad</Name>
      <InstrumentSet><Type>keyboard</Type></InstrumentSet>
    </Track>
  </Tracks>
  <MasterBars>
    <MasterBar><Time>4/4</Time><Bars>0 10 20 30</Bars><Repeat start="true"/><Section><Text>Intro</Text></Section></MasterBar>
    <MasterBar><Time>4/4</Time><Bars>1 11 21 31</Bars><AlternateEndings>1</AlternateEndings><Repeat end="true" count="2"/></MasterBar>
    <MasterBar><Time>4/4</Time><Bars>2 12 22 32</Bars><AlternateEndings>2</AlternateEndings><Section><Text>Verse</Text></Section></MasterBar>
    <MasterBar><Time>7/8</Time><Bars>3 13 23 33</Bars></MasterBar>
  </MasterBars>
  <Bars>
    <Bar id="0"><Voices>0 -1</Voices></Bar>
    <Bar id="1"><Voices>1 -1</Voices></Bar>
    <Bar id="2"><Voices>1 -1</Voices></Bar>
    <Bar id="3"><Voices>1 -1</Voices></Bar>
    <Bar id="10"><Voices>10 -1</Voices></Bar>
    <Bar id="11"><Voices>10 -1</Voices></Bar>
    <Bar id="12"><Voices>10 -1</Voices></Bar>
    <Bar id="13"><Voices>10 -1</Voices></Bar>
    <Bar id="20"><Voices>20 -1</Voices></Bar>
    <Bar id="21"><Voices>20 -1</Voices></Bar>
    <Bar id="22"><Voices>20 -1</Voices></Bar>
    <Bar id="23"><Voices>20 -1</Voices></Bar>
    <Bar id="30"><Voices>30 -1</Voices></Bar>
    <Bar id="31"><Voices>30 -1</Voices></Bar>
    <Bar id="32"><Voices>30 -1</Voices></Bar>
    <Bar id="33"><Voices>30 -1</Voices></Bar>
  </Bars>
  <Voices>
    <Voice id="0"><Beats>0 1 2 3 4</Beats></Voice>
    <Voice id="1"><Beats>0</Beats></Voice>
    <Voice id="10"><Beats>10</Beats></Voice>
    <Voice id="20"><Beats>20 21 22 23</Beats></Voice>
    <Voice id="30"><Beats>30 31</Beats></Voice>
  </Voices>
  <Beats>
    <Beat id="0"><Rhythm ref="de"/><Notes>0</Notes></Beat>
    <Beat id="1"><Rhythm ref="te"/><Notes>1</Notes></Beat>
    <Beat id="2"><Rhythm ref="q"/><Notes>2</Notes></Beat>
    <Beat id="3"><Rhythm ref="q"/><Notes>3</Notes></Beat>
    <Beat id="4"><Rhythm ref="q"/><Notes>4</Notes></Beat>
    <Beat id="10"><Rhythm ref="q"/><Notes>10</Notes></Beat>
    <Beat id="20"><Rhythm ref="q"/><Notes>20</Notes></Beat>
    <Beat id="21"><Rhythm ref="q"/><Notes>21</Notes></Beat>
    <Beat id="22"><Rhythm ref="q"/><Notes>22</Notes></Beat>
    <Beat id="23"><Rhythm ref="q"/><Notes>23</Notes></Beat>
    <Beat id="30"><Rhythm ref="q"/><Notes>30</Notes></Beat>
    <Beat id="31"><Rhythm ref="q"/><Notes>31</Notes></Beat>
  </Beats>
  <Rhythms>
    <Rhythm id="q"><NoteValue>Quarter</NoteValue></Rhythm>
    <Rhythm id="de"><NoteValue>Eighth</NoteValue><AugmentationDot count="1"/></Rhythm>
    <Rhythm id="te"><NoteValue>Eighth</NoteValue><PrimaryTuplet num="3" den="2"/></Rhythm>
  </Rhythms>
  <Notes>
    <Note id="0"><Properties><Property name="String"><String>0</String></Property><Property name="Fret"><Fret>5</Fret></Property><Property name="HopoOrigin"><Enable/></Property><Property name="PalmMuted"><Enable/></Property></Properties></Note>
    <Note id="1"><Properties><Property name="String"><String>0</String></Property><Property name="Fret"><Fret>7</Fret></Property><Property name="HopoOrigin"><Enable/></Property><Property name="HopoDestination"><Enable/></Property></Properties></Note>
    <Note id="2"><Properties><Property name="String"><String>0</String></Property><Property name="Fret"><Fret>5</Fret></Property><Property name="HopoDestination"><Enable/></Property><Property name="Vibrato"><Enable/></Property><Property name="Bended"><Enable/></Property></Properties></Note>
    <Note id="3"><AntiAccent>Normal</AntiAccent><Properties><Property name="String"><String>3</String></Property><Property name="Fret"><Fret>0</Fret></Property><Property name="Slide"><Flags>1</Flags></Property><Property name="Muted"><Enable/></Property></Properties></Note>
    <Note id="4"><Tie origin="false" destination="true"/><Properties><Property name="String"><String>0</String></Property><Property name="Fret"><Fret>5</Fret></Property></Properties></Note>
    <Note id="10"><Properties><Property name="String"><String>5</String></Property><Property name="Fret"><Fret>12</Fret></Property></Properties></Note>
    <Note id="20"><Properties><Property name="Midi"><Number>36</Number></Property></Properties></Note>
    <Note id="21"><Properties><Property name="Midi"><Number>38</Number></Property></Properties></Note>
    <Note id="22"><Properties><Property name="Midi"><Number>42</Number></Property></Properties></Note>
    <Note id="23"><Properties><Property name="Midi"><Midi>99</Midi></Property></Properties></Note>
    <Note id="30"><Properties><Property name="Midi"><Number>38</Number></Property></Properties></Note>
    <Note id="31"><Properties><Property name="Midi"><Number>57</Number></Property></Properties></Note>
  </Notes>
</GPIF>
"""


def _make_bcfs(payload: bytes, name: str = "score.gpif") -> bytes:
    sec_sz = 0x1000
    s0 = b"BCFS" + b"\x00" * (sec_sz - 4)
    entry = bytearray(sec_sz)
    struct.pack_into("<I", entry, 0, 2)
    nb = name.encode("utf-8")
    entry[4 : 4 + len(nb)] = nb
    struct.pack_into("<I", entry, 140, len(payload))
    n_secs = max(1, (len(payload) + sec_sz - 1) // sec_sz)
    for i in range(n_secs):
        struct.pack_into("<I", entry, 148 + i * 4, 2 + i)
    body = bytearray(payload)
    body.extend(b"\x00" * ((-len(body)) % sec_sz))
    return s0 + bytes(entry) + bytes(body)


class _BitWriterMSB:
    def __init__(self) -> None:
        self._out = bytearray()
        self._cur = 0
        self._cnt = 0

    def write_bit(self, b: int) -> None:
        self._cur = (self._cur << 1) | (b & 1)
        self._cnt += 1
        if self._cnt == 8:
            self._out.append(self._cur)
            self._cur = 0
            self._cnt = 0

    def write_bits(self, val: int, count: int) -> None:
        for i in range(count - 1, -1, -1):
            self.write_bit((val >> i) & 1)

    def write_bits_reversed(self, val: int, count: int) -> None:
        for i in range(count):
            self.write_bit((val >> i) & 1)

    def finish(self) -> bytes:
        if self._cnt:
            self._out.append(self._cur << (8 - self._cnt))
        return bytes(self._out)


def _encode_bcfz(data: bytes, reversed_order: bool = False) -> bytes:
    """Encode BCFZ stream using real LZ back-references for repeated runs."""
    bw = _BitWriterMSB()
    i = 0
    n = len(data)
    while i < n:
        # Look for a repeated sequence of length 4..63 within previous 255 bytes
        best_off = 0
        best_len = 0
        if i >= 4:
            max_back = min(255, i)
            for off in range(1, max_back + 1):
                match = 0
                while i + match < n and match < 63 and data[i - off + match] == data[i + match]:
                    match += 1
                if match >= 4 and match > best_len:
                    best_len = match
                    best_off = off
                    if best_len >= 63:
                        break
        if best_len >= 4:
            bw.write_bit(1)
            bw.write_bits(8, 4)  # word_size = 8
            if reversed_order:
                bw.write_bits_reversed(best_off, 8)
                bw.write_bits_reversed(best_len, 8)
            else:
                bw.write_bits(best_off, 8)
                bw.write_bits(best_len, 8)
            i += best_len
        elif reversed_order:
            chunk = data[i : min(i + 3, n)]
            bw.write_bit(0)
            bw.write_bits_reversed(len(chunk), 2)
            for b in chunk:
                bw.write_bits_reversed(b, 8)
            i += len(chunk)
        else:
            bw.write_bit(0)
            bw.write_bits(data[i], 8)
            i += 1
    return b"BCFZ" + struct.pack("<I", len(data)) + bw.finish()


def _bss(s: str, max_l: int) -> bytes:
    enc = s.encode("latin-1")[:max_l]
    return struct.pack("<B", len(enc)) + enc + b"\x00" * (max_l - len(enc))


def _ibss(s: str) -> bytes:
    enc = s.encode("latin-1")
    return struct.pack("<iB", len(enc) + 1, len(enc)) + enc


def _make_legacy_gp(version: str = "v5.00", include_drums: bool = False, mix_tempo: int | None = None) -> bytes:
    is_v5 = version.startswith("v5")
    is_v51 = version == "v5.10"
    is_v4 = version.startswith("v4")
    buf = bytearray()
    buf += _bss(f"FICHIER GUITAR PRO {version}", 30)
    if is_v5:
        fields = ("Legacy Title", "", "Legacy Artist", "", "", "", "", "", "")
    else:
        fields = ("Legacy Title", "", "Legacy Artist", "", "", "", "", "")
    for field in fields:
        buf += _ibss(field)
    buf += struct.pack("<i", 0)  # notice_count
    if not is_v5:
        buf += struct.pack("<B", 0)  # triplet_feel
    if is_v5 or is_v4:
        buf += struct.pack("<i", 0)  # lyric track
        for _ in range(5):
            buf += struct.pack("<ii", 0, 0)
    if is_v51:
        buf += b"\x00" * 19  # GP5.10 RSE master effect
    if is_v5:
        buf += struct.pack("<7ih", 210, 297, 10, 10, 15, 10, 100, 0)
        for _ in range(10):
            buf += _ibss("")
        buf += _ibss("")  # tempoName
    buf += struct.pack("<i", 120)  # tempo
    if is_v51:
        buf += b"\x00"  # hideTempo
    if is_v5:
        buf += struct.pack("<ib", 0, 0)  # key, octave
    else:
        buf += struct.pack("<i", 0)  # key
    for _ in range(64):
        buf += struct.pack("<i", 33) + b"\x00" * 8
    if is_v5:
        buf += b"\x00" * (19 * 2 + 4)

    measure_count = 2
    track_count = 2 if include_drums else 1
    buf += struct.pack("<ii", measure_count, track_count)

    # Measure 0: time sig 4/4, repeat_start, section marker "Intro"
    m0_flags = 0x01 | 0x02 | 0x04 | 0x20
    buf += struct.pack("<Bbb", m0_flags, 4, 4)
    buf += _ibss("Intro") + b"\x00" * 4
    if is_v5:
        buf += b"\x00" * 6  # beam(4) + missing alt(1) + triplet(1)
    # Measure 1: repeat_end=2, alt_ending=1
    m1_flags = 0x08 | 0x10
    if is_v5:
        buf += b"\x00"  # before measure header
    buf += struct.pack("<BbB", m1_flags, 2 if is_v5 else 1, 0x01)
    if is_v5:
        buf += b"\x00"  # triplet feel

    # Track 0: 4-string Drop D Bass (high->low: 43,38,33,26)
    if is_v5:
        buf += b"\x00"  # leading byte before track 0
    buf += struct.pack("<B", 0) + _bss("Bass", 40) + struct.pack("<i", 4)
    buf += struct.pack("<7i", 43, 38, 33, 26, 0, 0, 0)
    buf += struct.pack("<iiiii", 1, 1, 2, 24, 0) + b"\x00" * 4
    if is_v5:
        buf += b"\x00" * (45 if is_v51 else 44)
        if is_v51:
            buf += b"\x00" * 4 + _ibss("") + _ibss("")
    if include_drums:
        if is_v5 and not is_v51:
            buf += b"\x00"
        buf += struct.pack("<B", 0x01) + _bss("Drums", 40) + struct.pack("<i", 6)
        buf += struct.pack("<7i", 0, 0, 0, 0, 0, 0, 0)
        buf += struct.pack("<iiiii", 1, 10, 10, 24, 0) + b"\x00" * 4
        if is_v5:
            buf += b"\x00" * (45 if is_v51 else 44)
            if is_v51:
                buf += b"\x00" * 4 + _ibss("") + _ibss("")
    if is_v5:
        buf += b"\x00" * (1 if is_v51 else 2)  # after tracks

    for m_i in range(measure_count):
        for t_i in range(track_count):
            # Voice 0: 1 quarter note
            b_flags = 0x10 if (m_i == 1 and t_i == 0 and mix_tempo is not None) else 0x00
            buf += struct.pack("<iBb", 1, b_flags, 0)
            if b_flags & 0x10:
                buf += struct.pack("<b", -1)  # instrument
                if is_v5:
                    buf += b"\x00" * 16
                # vol=80 (>=0 -> needs dur byte), others -1
                buf += struct.pack("<bbbbbb", 80, -1, -1, -1, -1, -1)
                if is_v5:
                    buf += _ibss("")
                buf += struct.pack("<i", mix_tempo)
                buf += struct.pack("<b", 0)  # vol duration
                if mix_tempo >= 0:
                    buf += struct.pack("<b", 0)  # tempo duration
                    if is_v51:
                        buf += b"\x00"
                if is_v4 or is_v5:
                    buf += b"\x00"
                if is_v5:
                    buf += b"\x00"
                    if is_v51:
                        buf += _ibss("") + _ibss("")
            if t_i == 0:
                # Bass: string 1 (top G, bit 6) fret 7 with note effects (slide + vibrato + bend + PM)
                if is_v4 or is_v5:
                    buf += struct.pack("<B", 1 << 6)
                    n_flags = 0x20 | 0x08 | 0x04  # fret, effects, ghost
                    n_type = 2 if m_i == 1 else 1  # tied on bar 2
                    buf += struct.pack("<BBb", n_flags, n_type, 7)
                    if is_v5:
                        buf += b"\x00"  # swapAccidentals
                    # Note effects: f1=0x01 (bend), f2=0x08|0x02|0x40 (slide, PM, vibrato)
                    buf += struct.pack("<BB", 0x01, 0x08 | 0x02 | 0x40)
                    buf += struct.pack("<bii", 0, 100, 0)  # bend header with 0 points
                    buf += struct.pack("<b", 1)  # slide type
                else:
                    buf += struct.pack("<BBBb", 1 << 6, 0x20, 1, 7)
            else:
                # Drum hit MIDI 36 (BD)
                buf += struct.pack("<BBBb", 1 << 6, 0x20, 1, 36)
                if is_v5:
                    buf += b"\x00"
            if is_v5:
                buf += struct.pack("<h", 0)  # flags2
                buf += struct.pack("<i", 0)  # voice 1 empty
                buf += b"\x00"  # linebreak
    return bytes(buf)


class TestGpifFormats(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(midi_to_note_name(38), "D")
        self.assertEqual(midi_to_note_name(38, include_octave=True), "D2")
        self.assertEqual(format_tuning_short(("G", "", "D", "A", "D")), "G D A D")

    def test_gp_zip_rich_score(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rich.gp"
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("Content/score.gpif", RICH_GPIF_XML)
            score = parse_tab_file(p)

        self.assertEqual(score.title, "Rich Test")
        self.assertEqual(score.artist, "Unit Band")
        self.assertEqual(score.bar_count, 4)
        self.assertEqual(len(score.parts), 4)

        bass, gtr, drums, keys = score.parts
        self.assertTrue(bass.is_fretted and not bass.is_percussion)
        self.assertEqual(bass.tuning_labels, ("G", "D", "A", "D"))
        self.assertEqual(gtr.tuning_labels, ("E", "B", "G", "D", "A", "E"))
        self.assertTrue(drums.is_percussion and not drums.is_fretted)
        self.assertFalse(keys.is_percussion or keys.is_fretted)

        # Bass bar 0 string inversion, HOPO h/p, techniques, dotted & triplet rhythms
        beats = bass.measures[0].beats
        self.assertAlmostEqual(beats[0].dur_quarters, 0.75)  # dotted eighth
        self.assertAlmostEqual(beats[1].dur_quarters, 0.5 * 2.0 / 3.0)  # triplet eighth
        self.assertEqual(beats[0].notes[0].string, 3)
        self.assertEqual(beats[0].notes[0].fret, 5)
        self.assertTrue(beats[0].palm_mute and beats[0].notes[0].palm_mute)
        self.assertEqual(beats[1].notes[0].hopo, "h")
        self.assertEqual(beats[2].notes[0].hopo, "p")
        self.assertTrue(beats[2].notes[0].vibrato and beats[2].notes[0].bend)
        self.assertEqual(beats[3].notes[0].string, 0)
        self.assertTrue(beats[3].notes[0].dead and beats[3].notes[0].slide and beats[3].notes[0].ghost)
        self.assertTrue(beats[4].notes[0].tied)

        # Mid-bar tempo automation & refNote factors
        self.assertAlmostEqual(bass.measures[0].tempo_bpm, 120.0)
        self.assertEqual(len(bass.measures[0].tempo_changes), 1)
        self.assertAlmostEqual(bass.measures[0].tempo_changes[0][0], 0.5)
        self.assertAlmostEqual(bass.measures[0].tempo_changes[0][1], 120.0)  # 60 * 2.0
        self.assertAlmostEqual(bass.measures[2].tempo_bpm, 120.0)  # 80 * 1.5
        self.assertAlmostEqual(bass.measures[3].tempo_bpm, 120.0)  # 240 * 0.5
        self.assertEqual((bass.measures[3].time_num, bass.measures[3].time_den), (7, 8))

        # Guitar string 5 (high E) -> display string 0
        self.assertEqual(gtr.measures[0].beats[0].notes[0].string, 0)
        self.assertEqual(gtr.measures[0].beats[0].notes[0].fret, 12)

        # Drums labels & fallback
        self.assertEqual([b.notes[0].label for b in drums.measures[0].beats], ["BD", "SD", "HH", "D99"])

        # Non-fretted keys labels with octaves
        self.assertEqual([b.notes[0].label for b in keys.measures[0].beats], ["D2", "A3"])

    def test_gp_with_xml_namespace(self):
        ns_xml = RICH_GPIF_XML.replace(b"<GPIF>", b'<GPIF xmlns="http://example.com/gpif">')
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ns.gp"
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("Content/score.gpif", ns_xml)
            score = parse_tab_file(p)
        self.assertEqual(score.title, "Rich Test")
        self.assertEqual(len(score.parts), 4)

    def test_real_pneuma_gp_if_present(self):
        gp_path = Path("/home/mito/Downloads/Tool - Pneuma (ver 2 by Roelanddaman).gp")
        if not gp_path.is_file():
            self.skipTest("Local Pneuma .gp fixture not present in Downloads")
        score = parse_tab_file(gp_path)
        self.assertEqual(score.title, "Pneuma")
        self.assertEqual(score.artist, "Tool")
        self.assertEqual(score.bar_count, 367)
        self.assertEqual(len(score.parts), 7)
        self.assertEqual(score.parts[0].tuning_labels, ("E", "B", "G", "D", "A", "D"))
        self.assertEqual(score.parts[3].tuning_labels, ("G", "D", "A", "D"))
        drums = score.parts[6]
        self.assertTrue(drums.is_percussion)
        drum_labels = {n.label for m in drums.measures for b in m.beats for n in b.notes}
        for expected in ("BD", "HH", "CR", "BH"):
            self.assertIn(expected, drum_labels)
        self.assertNotIn("DR", drum_labels)

    def test_gpx_bcfs_and_bcfz_variants_multisector(self):
        # Pad XML with a harmless comment so payload exceeds 4096 bytes (multi-sector BCFS)
        big_xml = RICH_GPIF_XML + b"<!-- " + (b"ABCDEFGH" * 700) + b" -->\n"
        self.assertGreater(len(big_xml), 4096)
        bcfs = _make_bcfs(big_xml)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            p_raw = td / "raw.gpx"
            p_raw.write_bytes(bcfs)
            self.assertEqual(parse_tab_file(p_raw).title, "Rich Test")

            p_msb = td / "msb.gpx"
            p_msb.write_bytes(_encode_bcfz(bcfs, reversed_order=False))
            self.assertEqual(parse_tab_file(p_msb).title, "Rich Test")

            p_rev = td / "rev.gpx"
            p_rev.write_bytes(_encode_bcfz(bcfs, reversed_order=True))
            self.assertEqual(parse_tab_file(p_rev).title, "Rich Test")

    def test_gpif_errors(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            with self.assertRaises(TabParseError):
                parse_tab_file(td / "missing.gp")
            bad_ext = td / "song.txt"
            bad_ext.write_text("hi")
            with self.assertRaises(TabParseError):
                parse_tab_file(bad_ext)
            bad_zip = td / "bad.gp"
            bad_zip.write_bytes(b"not a zip")
            with self.assertRaises(TabParseError):
                parse_tab_file(bad_zip)
            no_gpif = td / "empty.gp"
            with zipfile.ZipFile(no_gpif, "w") as zf:
                zf.writestr("other.txt", b"hello")
            with self.assertRaises(TabParseError):
                parse_tab_file(no_gpif)
            bad_xml = td / "badxml.gp"
            with zipfile.ZipFile(bad_xml, "w") as zf:
                zf.writestr("Content/score.gpif", b"<GPIF><broken")
            with self.assertRaises(TabParseError):
                parse_tab_file(bad_xml)
            no_mb = td / "nomb.gp"
            with zipfile.ZipFile(no_mb, "w") as zf:
                zf.writestr("Content/score.gpif", b"<GPIF><Score/></GPIF>")
            with self.assertRaises(TabParseError):
                parse_tab_file(no_mb)
            bad_gpx = td / "bad.gpx"
            bad_gpx.write_bytes(b"NOPE12345678")
            with self.assertRaises(TabParseError):
                parse_tab_file(bad_gpx)
            trunc_bcfz = td / "trunc.gpx"
            trunc_bcfz.write_bytes(b"BCFZ\x10")
            with self.assertRaises(TabParseError):
                parse_tab_file(trunc_bcfz)


class TestLegacyGp345(unittest.TestCase):
    def test_gp5_with_drums_effects_and_mix_tempo(self):
        for ver in ("v5.00", "v5.10"):
            with self.subTest(version=ver), tempfile.TemporaryDirectory() as td:
                p = Path(td) / "song.gp5"
                p.write_bytes(_make_legacy_gp(ver, include_drums=True, mix_tempo=150))
                sc = parse_tab_file(p)
            self.assertEqual(sc.title, "Legacy Title")
            self.assertEqual(sc.artist, "Legacy Artist")
            self.assertEqual(len(sc.parts), 2)
            bass, drums = sc.parts
            self.assertEqual(bass.tuning_labels, ("G", "D", "A", "D"))
            self.assertEqual(bass.measures[0].section, "Intro")
            self.assertTrue(bass.measures[0].repeat_start)
            self.assertEqual(bass.measures[1].repeat_end, 2)
            self.assertEqual(bass.measures[1].alt_endings, (1,))
            self.assertAlmostEqual(bass.measures[1].tempo_bpm, 150.0)
            n0 = bass.measures[0].beats[0].notes[0]
            self.assertEqual((n0.string, n0.fret), (0, 7))
            self.assertTrue(n0.slide and n0.vibrato and n0.bend and n0.palm_mute and n0.ghost)
            self.assertTrue(bass.measures[1].beats[0].notes[0].tied)
            self.assertTrue(drums.is_percussion)
            self.assertEqual(drums.measures[0].beats[0].notes[0].label, "BD")

    def test_real_pneuma_gp5_if_present(self):
        p = Path.home() / "Downloads" / "Tool - Pneuma.gp5"
        if not p.is_file():
            self.skipTest("Local Pneuma .gp5 not present")
        sc = parse_tab_file(p)
        self.assertEqual(sc.bar_count, 298)
        self.assertEqual(len(sc.parts), 5)
        bass = next((pt for pt in sc.parts if "bass" in pt.name.lower()), None)
        self.assertIsNotNone(bass)
        self.assertEqual(bass.tuning_midi, (43, 38, 33, 26))
        self.assertTrue(any(not b.rest and b.notes for m in bass.measures for b in m.beats))
        slots = build_playback_slots(sc)
        self.assertGreater(len(slots), 200)

    def test_gp4_and_gp3(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            p4 = td / "song.gp4"
            p4.write_bytes(_make_legacy_gp("v4.06"))
            sc4 = parse_tab_file(p4)
            self.assertEqual(sc4.title, "Legacy Title")
            self.assertEqual(sc4.parts[0].tuning_labels, ("G", "D", "A", "D"))
            self.assertTrue(sc4.parts[0].measures[0].beats[0].notes[0].slide)

            p3 = td / "song.gp3"
            p3.write_bytes(_make_legacy_gp("v3.00"))
            sc3 = parse_tab_file(p3)
            self.assertEqual(sc3.title, "Legacy Title")
            self.assertEqual(sc3.parts[0].measures[0].beats[0].notes[0].fret, 7)

    def test_legacy_errors(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            bad_ver = td / "badver.gp5"
            bad_ver.write_bytes(_bss("FICHIER GUITAR PRO v1.00", 30))
            with self.assertRaises(TabParseError):
                parse_tab_file(bad_ver)
            trunc = td / "trunc.gp5"
            trunc.write_bytes(_bss("FICHIER GUITAR PRO v5.00", 30) + b"\x00")
            with self.assertRaises(TabParseError):
                parse_tab_file(trunc)


class TestPlaybackSlotsAndSync(unittest.TestCase):
    def _score_from_measures(self, measures: list[TabMeasure]) -> TabScore:
        part = TabPart(0, "Bass", False, True, 4, (43, 38, 33, 26), ("G", "D", "A", "D"), tuple(measures))
        return TabScore("S", "A", (part,), len(measures), "")

    def test_repeats_count_3_and_consecutive_blocks(self):
        ms = [
            TabMeasure(0, 1, 4, 4, 120.0, repeat_start=True),
            TabMeasure(1, 2, 4, 4, 120.0, repeat_end=3),
            TabMeasure(2, 3, 4, 4, 120.0, repeat_start=True),
            TabMeasure(3, 4, 4, 4, 120.0, repeat_end=2),
            TabMeasure(4, 5, 4, 4, 120.0),
        ]
        slots = build_playback_slots(self._score_from_measures(ms))
        self.assertEqual(
            [(s.bar_number, s.pass_num) for s in slots],
            [(1, 1), (2, 1), (1, 2), (2, 2), (1, 3), (2, 3), (3, 1), (4, 1), (3, 2), (4, 2), (5, 1)],
        )

    def test_alt_endings_reset_pass_num_after_block(self):
        ms = [
            TabMeasure(0, 1, 4, 4, 120.0, repeat_start=True),
            TabMeasure(1, 2, 4, 4, 120.0, alt_endings=(1,), repeat_end=2),
            TabMeasure(2, 3, 4, 4, 120.0, alt_endings=(2,)),
            TabMeasure(3, 4, 4, 4, 120.0),
        ]
        slots = build_playback_slots(self._score_from_measures(ms))
        self.assertEqual(
            [(s.bar_number, s.pass_num) for s in slots],
            [(1, 1), (2, 1), (1, 2), (3, 2), (4, 1)],
        )

    def test_safety_cap_on_malformed_repeat(self):
        ms = [TabMeasure(0, 1, 4, 4, 120.0, repeat_start=True, repeat_end=500)]
        slots = build_playback_slots(self._score_from_measures(ms))
        self.assertEqual(len(slots), 64)

    def test_compute_slot_timings_anchors_and_offset(self):
        ms = [TabMeasure(i, i + 1, 4, 4, 120.0) for i in range(5)]  # 2.0s each
        base = build_playback_slots(self._score_from_measures(ms))

        # 0 anchors + negative offset
        s0 = compute_slot_timings(base, (), offset=-0.5)
        self.assertAlmostEqual(s0[0].start_time, -0.5)
        self.assertAlmostEqual(s0[-1].end_time, 9.5)

        # 1 anchor shifts before & after uniformly
        s1 = compute_slot_timings(base, [{"bar": 3, "pass": 1, "time": 10.0}], offset=0.25)
        self.assertAlmostEqual(s1[0].start_time, 6.25)
        self.assertAlmostEqual(s1[2].start_time, 10.25)
        self.assertAlmostEqual(s1[4].start_time, 14.25)

        # 2 anchors with duplicate bar (last wins) & proportional interpolation
        s2 = compute_slot_timings(
            base,
            [
                {"bar": 1, "pass": 1, "time": 1.0},
                {"bar": 3, "pass": 1, "time": 99.0},
                {"bar": 3, "pass": 1, "time": 7.0},  # overwrites 99.0; raw 4s -> 6s (1.5x)
            ],
            offset=0.5,
        )
        self.assertAlmostEqual(s2[0].start_time, 1.5)
        self.assertAlmostEqual(s2[1].start_time, 4.5)
        self.assertAlmostEqual(s2[2].start_time, 7.5)
        self.assertAlmostEqual(s2[3].start_time, 9.5)
        for s in s2:
            self.assertLess(s.start_time, s.end_time)

    def test_locate_time_and_pick_slot(self):
        ms = [
            TabMeasure(0, 1, 4, 4, 120.0, repeat_start=True),
            TabMeasure(1, 2, 4, 4, 120.0, repeat_end=2),
        ]
        slots = build_playback_slots(self._score_from_measures(ms))
        self.assertEqual(locate_time(slots, -1.0), (0, 0.0))
        self.assertEqual(locate_time(slots, 0.0), (0, 0.0))
        idx, frac = locate_time(slots, 1.0)
        self.assertEqual(idx, 0)
        self.assertAlmostEqual(frac, 0.5)
        self.assertEqual(locate_time(slots, 99.0), (3, 1.0))

        self.assertEqual(pick_slot_for_measure(slots, 0, 0.2).slot_idx, 0)
        self.assertEqual(pick_slot_for_measure(slots, 0, 4.2).slot_idx, 2)
        self.assertIsNone(pick_slot_for_measure(slots, 99, 0.0))


if __name__ == "__main__":
    unittest.main()
