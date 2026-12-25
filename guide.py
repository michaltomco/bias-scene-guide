import atexit
import difflib
import fcntl
import io
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import cairo
import gi

gi.require_version("Gtk4LayerShell", "1.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, Gio, GLib, Graphene, Gtk, Gtk4LayerShell as Layer
from PIL import Image, ImageOps

import gp_parser
import song_store
import tab_store
from tab_view import TabCanvas

os.environ.pop("LD_PRELOAD", None)

home = Path.home()
lib = home / "Games/bias-fx2/drive_c/users/steamuser/Documents/PositiveGrid/BIAS_FX2/GlobalPresets"
midi_file = lib.parent / "midi.json"
songs_dir = home / "Documents/BIAS-FX2/songs"
songs_file = songs_dir / "songs.json"
state_file = home / ".local/share/bias-guide/state.json"
runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))

lock = open(runtime_dir / "bias-guide.lock", "w")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit

_index_cache = (None, {})
_songs_cache = (None, {"preset_links": {}, "preset_tab_parts": {}, "songs": []})
_midi_cache = (None, {1: 0, 2: 1, 3: 2, 4: 3})
_pc_cache = (None, {})

SCENE_COLORS = {
    0: (0.24, 0.24, 0.24),  # pre-entry neutral charcoal
    1: (0.92, 0.62, 0.14),  # BIAS FX 2 amber-orange (#ea9e24)
    2: (0.88, 0.46, 0.34),  # coral orange
    3: (0.36, 0.74, 0.72),  # teal
    4: (0.92, 0.34, 0.32),  # crimson
}


def _mtime(p):
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return 0


def norm(s):
    return re.sub(r"[^a-z0-9()]", "", s.lower())


def fmt_time(sec):
    s = max(0, int(round(sec)))
    return f"{s // 60}:{s % 60:02d}"


def fmt_time_cs(sec):
    cs = max(0, int(round(float(sec) * 100.0)))
    mins, rem = divmod(cs, 6000)
    secs, frac = divmod(rem, 100)
    return f"{mins}:{secs:02d}.{frac:02d}"


def parse_time(text, max_dur=0.0):
    s = str(text or "").strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 1:
            val = float(parts[0])
        elif len(parts) == 2:
            mins = int(parts[0])
            secs = float(parts[1])
            if mins < 0 or secs < 0.0 or secs >= 60.0:
                return None
            val = mins * 60.0 + secs
        elif len(parts) == 3:
            hrs = int(parts[0])
            mins = int(parts[1])
            secs = float(parts[2])
            if hrs < 0 or mins < 0 or mins >= 60 or secs < 0.0 or secs >= 60.0:
                return None
            val = hrs * 3600.0 + mins * 60.0 + secs
        else:
            return None
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    if max_dur > 0.0:
        val = min(val, float(max_dur))
    return float(int(round(val))) if abs(val - round(val)) < 1e-6 else round(val, 2)


def index():
    global _index_cache
    bank_file = lib / "bank.json"
    bm = _mtime(bank_file)
    banks = json.loads(bank_file.read_bytes())["LiveBanks"]
    sig = (bm, tuple((b["bank_folder"], _mtime(lib / b["bank_folder"] / "preset.json")) for b in banks))
    if _index_cache[0] == sig:
        return _index_cache[1]
    result = {}
    for bank in banks:
        folder = lib / bank["bank_folder"]
        pf = folder / "preset.json"
        if not pf.exists():
            continue
        for item in json.loads(pf.read_bytes())["LivePresets"]:
            result.setdefault(norm(item["preset_name"]), []).append(
                (item["preset_name"], folder / item["preset_uuid"], bank.get("bank_name", ""))
            )
    _index_cache = (sig, result)
    return result


def resolve(title, items):
    key = norm(title)
    if not key:
        return
    if key in items:
        return items[key][0] if len(items[key]) == 1 else None
    if len(key) >= 6:
        pref = [k for k in items if k.startswith(key)]
        if len(pref) == 1:
            return items[pref[0]][0] if len(items[pref[0]]) == 1 else None
        if len(pref) > 1:
            return None
    choices = difflib.get_close_matches(key, items, n=2, cutoff=0.85)
    if len(choices) == 1:
        return items[choices[0]][0] if len(items[choices[0]]) == 1 else None
    if len(key) >= 10:
        scored = sorted(
            ((difflib.SequenceMatcher(None, key, k[: len(key)]).ratio(), k) for k in items if len(k) > len(key)),
            reverse=True,
        )
        if scored and scored[0][0] >= 0.88 and (len(scored) < 2 or scored[0][0] - scored[1][0] >= 0.05):
            return items[scored[0][1]][0] if len(items[scored[0][1]]) == 1 else None


fmt_offset = tab_store.fmt_offset
parse_offset = tab_store.parse_offset


def load_songs_config():
    global _songs_cache
    mt = _mtime(songs_file)
    if _songs_cache[0] == mt:
        return _songs_cache[1]
    cfg = {"preset_links": {}, "preset_tab_parts": {}, "songs": []}
    try:
        if songs_file.exists():
            raw = json.loads(songs_file.read_bytes())
            cfg = {
                "preset_links": raw.get("preset_links") or {},
                "preset_tab_parts": raw.get("preset_tab_parts") or {},
                "songs": raw.get("songs") or [],
            }
    except (OSError, ValueError, AttributeError):
        pass
    _songs_cache = (mt, cfg)
    return cfg


def get_song_tabs_cfg(slug):
    return tab_store.get_song_tabs_cfg(load_songs_config(), slug)


def get_preset_tab_part(preset_uuid):
    return tab_store.get_preset_tab_part(load_songs_config(), preset_uuid)


def save_song_tabs(slug, tabs_dict):
    global _songs_cache
    try:
        tab_store.save_song_tabs(songs_file, slug, tabs_dict)
        _songs_cache = (None, {"preset_links": {}, "preset_tab_parts": {}, "songs": []})
    except (OSError, ValueError, AttributeError):
        pass


def save_preset_tab_part(preset_uuid, part_idx):
    global _songs_cache
    try:
        tab_store.save_preset_tab_part(songs_file, preset_uuid, part_idx)
        _songs_cache = (None, {"preset_links": {}, "preset_tab_parts": {}, "songs": []})
    except (OSError, ValueError, AttributeError):
        pass


def all_presets_list():
    seen = {}
    try:
        for entries in index().values():
            for pname, ppath, bname in entries:
                puuid = ppath.name
                if puuid not in seen:
                    seen[puuid] = (pname, puuid, bname)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return list(seen.values())


def find_song(preset_name, preset_uuid, bank_name=""):
    cfg = load_songs_config()
    songs = cfg["songs"]
    entry = None
    linked_slug = cfg["preset_links"].get(preset_uuid)
    if linked_slug:
        entry = next((s for s in songs if s.get("slug") == linked_slug), None)
    if entry is None and song_store.ai_bank_instrument(bank_name) is not None:
        for s in songs:
            if song_store.extract_preset_model_suffix(
                preset_name, s.get("title", ""), s.get("match") or ()
            ):
                entry = s
                break
    if entry is None:
        n_name = norm(preset_name)
        if n_name:
            for s in songs:
                matches = s.get("match") or []
                if any(n_name.startswith(norm(m)) for m in matches if norm(m)):
                    entry = s
                    break
    if entry is None:
        return None
    tracks = song_store.discover_song_tracks(songs_dir, entry)
    if not tracks:
        return None
    dur = float(entry.get("duration") or 0.0)
    timelines = song_store.parse_song_timelines(entry)
    default_inst = song_store.infer_instrument_from_bank(bank_name)
    linked = song_store.song_linked_presets(cfg, entry, all_presets_list())
    slug = str(entry.get("slug") or "")
    title = str(entry.get("title") or slug)
    return (slug, title, dur, tracks, timelines, default_inst, linked)


def find_song_by_slug(slug, default_inst="bass"):
    return song_store.load_song_by_slug(
        load_songs_config(),
        songs_dir,
        slug,
        all_presets_list(),
        default_inst=default_inst,
    )


def link_active_preset_to_song(preset_uuid, slug, title=""):
    global _songs_cache
    if not preset_uuid or not slug:
        return
    try:
        song_store.link_preset_to_song(songs_file, preset_uuid, slug, title=title)
        _songs_cache = (None, {"preset_links": {}, "preset_tab_parts": {}, "songs": []})
    except (OSError, ValueError, AttributeError):
        return
    info = find_song_by_slug(slug, default_inst=_ui["timeline_inst"])
    if info is not None and _ui["song"] and _ui["song"][0] == slug:
        _ui["linked_presets"] = dict(info[6])
    if _ui["preset_uuid"] == preset_uuid:
        _ui["active_preset_linked_slug"] = slug
    _ui["auto_last_key"] = None
    if _ui["songs_open"]:
        _rebuild_songs_rows()
    _refresh_player_widgets()
    if _ui["auto_switch"] and _preset_connected_for_auto_switch():
        _maybe_auto_switch(force=True)


def save_song_timeline(slug, markers, instrument="bass"):
    global _songs_cache
    try:
        saved = song_store.save_song_timeline_to_file(
            songs_file, slug, markers, instrument=instrument
        )
        _songs_cache = (None, {"preset_links": {}, "preset_tab_parts": {}, "songs": []})
        return saved
    except (OSError, ValueError, AttributeError):
        return tuple(
            sorted(
                [(float(t), int(sc), str(lbl or f"Scene {int(sc)}")) for t, sc, lbl in markers],
                key=lambda m: (m[0], m[1]),
            )
        )


def load_scene_cc_map():
    global _midi_cache
    mt = _mtime(midi_file)
    if _midi_cache[0] == mt:
        return _midi_cache[1]
    cc_map = {1: 0, 2: 1, 3: 2, 4: 3}
    try:
        if midi_file.exists():
            raw = json.loads(midi_file.read_bytes())
            cn = raw.get("control_number") or {}
            parsed = {}
            for cc_str, actions in cn.items():
                if not isinstance(actions, list):
                    continue
                for act in actions:
                    m = re.match(r"^switch\.scene([1-4])$", str(act))
                    if m:
                        parsed[int(m.group(1))] = int(cc_str)
            if parsed:
                cc_map.update(parsed)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    _midi_cache = (mt, cc_map)
    return cc_map


def send_scene_midi(scene_num):
    cc = load_scene_cc_map().get(int(scene_num))
    if cc is None or not (0 <= cc <= 127):
        return

    def _send():
        try:
            subprocess.run(
                ["/usr/bin/aseqsend", "-p", "Midi Through:0", f"B0 {cc:02X} 7F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    threading.Thread(target=_send, daemon=True).start()


def load_preset_pc_map():
    global _pc_cache
    mt = _mtime(midi_file)
    if _pc_cache[0] == mt:
        return _pc_cache[1]
    pc_map = {}
    try:
        if midi_file.exists():
            raw = json.loads(midi_file.read_bytes())
            pc_map = song_store.parse_midi_program_changes(raw)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    _pc_cache = (mt, pc_map)
    return pc_map


def send_preset_midi(preset_uuid):
    pc = load_preset_pc_map().get(str(preset_uuid or ""))
    if pc is None or not (0 <= pc <= 127):
        return False

    def _send():
        try:
            subprocess.run(
                ["/usr/bin/aseqsend", "-p", "Midi Through:0", f"C0 {pc:02X}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    threading.Thread(target=_send, daemon=True).start()
    return True


def _maybe_open_matching_preset(inst=None, force_preset_uuid=None):
    if force_preset_uuid:
        return send_preset_midi(force_preset_uuid)
    target_inst = inst or _ui["timeline_inst"]
    if target_inst not in song_store.TIMELINE_INST_KEYS:
        return False
    matches = _ui["linked_presets"].get(target_inst, ())
    if not matches:
        return False
    if _ui["preset_uuid"] in [p[1] for p in matches]:
        return False
    return send_preset_midi(matches[0][1])


MIN_CARD_W = 520
DEFAULT_CARD_W = 1040
MAX_CARD_W = 1600
CARD_PAD_X = 32
WIDTH_PRESETS = (720, 860, 1040, 1260)
MIN_CARD_H = 420
DEFAULT_CARD_H = 600
MAX_CARD_H = 1000
CARD_CHROME_H = 260
HEIGHT_PRESETS = (480, 600, 720, 840)


def load_prefs():
    try:
        if state_file.exists():
            raw = json.loads(state_file.read_bytes())
            cw_raw = raw.get("card_width", DEFAULT_CARD_W)
            ch_raw = raw.get("card_height", DEFAULT_CARD_H)
            try:
                cw = max(MIN_CARD_W, min(MAX_CARD_W, int(cw_raw)))
            except (TypeError, ValueError):
                cw = DEFAULT_CARD_W
            try:
                ch = max(MIN_CARD_H, min(MAX_CARD_H, int(ch_raw)))
            except (TypeError, ValueError):
                ch = DEFAULT_CARD_H
            return {
                "auto_switch": bool(raw.get("auto_switch", False)),
                "card_width": cw,
                "card_height": ch,
            }
    except (OSError, ValueError, AttributeError):
        pass
    return {"auto_switch": False, "card_width": DEFAULT_CARD_W, "card_height": DEFAULT_CARD_H}


def save_prefs():
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(".tmp.json")
        cw = max(MIN_CARD_W, min(MAX_CARD_W, int(_ui["card_width"])))
        ch = max(MIN_CARD_H, min(MAX_CARD_H, int(_ui["card_height"])))
        tmp.write_text(
            json.dumps({"auto_switch": bool(_ui["auto_switch"]), "card_width": cw, "card_height": ch}, indent=2) + "\n"
        )
        tmp.replace(state_file)
    except OSError:
        pass


class MpvPlayer:
    def __init__(self):
        self.sock_path = str(runtime_dir / "bias-guide-mpv.sock")
        self._proc = None
        self._lock = threading.Lock()
        self._gen = 0
        self._loaded_slug = None
        self._tracks = {}
        self._mode_aid = {"full": 1}
        self._mode = "full"
        self._volume = 50.0
        self._muted = False
        self._playing = False
        self._pos = 0.0
        self._pos_mono = 0.0
        self._duration = 0.0
        self._ready = False
        self._seek_inflight = 0
        self._seek_seq = 0
        self._seek_target = None
        self._seek_guard_until = 0.0
        self._loop_a = None
        self._loop_b = None
        self._loop_file = False
        self._poll_ev = threading.Event()
        threading.Thread(target=self._poll_loop, daemon=True).start()

    def _poll_loop(self):
        while True:
            with self._lock:
                ready = self._ready
                playing = self._playing
            self._poll_ev.wait(0.08 if (ready and playing) else 0.25)
            self._poll_ev.clear()
            with self._lock:
                ready = self._ready
            if ready:
                self.poll()

    def snapshot(self):
        with self._lock:
            return (self._playing, self._pos, self._duration, self._mode, self._pos_mono)

    def _alive(self):
        return self._proc is not None and self._proc.poll() is None

    def _ensure_proc(self):
        if self._alive() and os.path.exists(self.sock_path):
            return True
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass
        cmd = [
            "mpv",
            "--no-video",
            "--no-terminal",
            "--idle=yes",
            "--keep-open=yes",
            "--ao=pipewire",
            "--audio-buffer=0.05",
            "--audio-client-name=BIAS Scene Guide",
            f"--volume={self._volume:.1f}",
            f"--input-ipc-server={self.sock_path}",
        ]
        if self._muted:
            cmd.append("--mute=yes")
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            self._proc = None
            return False
        for _ in range(40):
            if os.path.exists(self.sock_path):
                return True
            if self._proc.poll() is not None:
                return False
            time.sleep(0.05)
        return os.path.exists(self.sock_path)

    def _ipc(self, *args, timeout=0.35):
        if not os.path.exists(self.sock_path):
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(self.sock_path)
                payload = json.dumps({"command": list(args)}) + "\n"
                s.sendall(payload.encode())
                chunks = []
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
            if not chunks:
                return None
            first = b"".join(chunks).splitlines()[0]
            return json.loads(first)
        except (OSError, ValueError, IndexError):
            return None

    def load_song(self, slug, tracks_tuple, fallback_duration=0.0):
        tracks = dict(tracks_tuple)
        with self._lock:
            if self._loaded_slug == slug and self._tracks == tracks:
                return
            self._gen += 1
            gen = self._gen
            self._loaded_slug = slug
            self._tracks = tracks
            self._ready = False
            self._playing = False
            self._pos = 0.0
            self._pos_mono = time.monotonic()
            self._duration = float(fallback_duration or 0.0)
            self._seek_target = None
            self._seek_guard_until = 0.0
            self._loop_a = None
            self._loop_b = None
            self._loop_file = False
            if self._mode not in tracks:
                self._mode = "full" if "full" in tracks else next(iter(tracks))
            target_vol = self._volume
            target_mute = self._muted

        def _worker():
            if not self._ensure_proc():
                return
            with self._lock:
                if gen != self._gen:
                    return
            self._ipc("set_property", "pause", True)
            self._ipc("set_property", "ab-loop-a", "no")
            self._ipc("set_property", "ab-loop-b", "no")
            self._ipc("set_property", "loop-file", "no")
            self._ipc("set_property", "volume", target_vol)
            self._ipc("set_property", "mute", target_mute)
            full_path = tracks.get("full") or next(iter(tracks.values()))
            self._ipc("loadfile", full_path, "replace", timeout=1.5)
            dur = fallback_duration
            for _ in range(40):
                with self._lock:
                    if gen != self._gen:
                        return
                res = self._ipc("get_property", "duration")
                if res and res.get("error") == "success" and res.get("data"):
                    dur = float(res["data"])
                    break
                time.sleep(0.05)
            aid_map = {"full": 1}
            next_aid = 2
            for mode_key in song_store.ALL_TRACK_MODES:
                if mode_key == "full":
                    continue
                p = tracks.get(mode_key)
                if not p:
                    continue
                with self._lock:
                    if gen != self._gen:
                        return
                self._ipc("audio-add", p, "auto", song_store.TRACK_TITLES[mode_key], timeout=1.5)
                aid_map[mode_key] = next_aid
                next_aid += 1
            with self._lock:
                if gen != self._gen:
                    return
                self._duration = dur
                self._mode_aid = aid_map
                want_mode = self._mode if self._mode in aid_map else "full"
                self._mode = want_mode
                aid = aid_map[want_mode]
                self._ready = True
                self._pos_mono = time.monotonic()
            self._poll_ev.set()
            self._ipc("set_property", "aid", aid)
            self._ipc("set_property", "pause", True)

        threading.Thread(target=_worker, daemon=True).start()

    def set_mode(self, mode):
        with self._lock:
            if mode not in self._tracks:
                return
            self._mode = mode
            ready = self._ready
            aid = self._mode_aid.get(mode)
        if ready and aid is not None:
            threading.Thread(target=lambda: self._ipc("set_property", "aid", aid), daemon=True).start()

    def toggle_play(self):
        with self._lock:
            if not self._ready:
                return
            want_play = not self._playing
            seek_to = None
            if want_play:
                if self._loop_a is not None and self._loop_b is not None:
                    if self._pos < self._loop_a - 0.25 or self._pos >= self._loop_b - 0.15:
                        seek_to = self._loop_a
                        self._pos = seek_to
                        self._pos_mono = time.monotonic()
                elif self._duration > 1.0 and self._pos >= self._duration - 0.5:
                    seek_to = 0.0
                    self._pos = 0.0
                    self._pos_mono = time.monotonic()
            if seek_to is not None:
                self._seek_target = seek_to
                self._seek_guard_until = time.monotonic() + 0.45
                self._seek_seq += 1
            self._playing = want_play
            if seek_to is None:
                self._poll_ev.set()

        def _do():
            if seek_to is not None:
                self._ipc("seek", seek_to, "absolute", "exact")
            self._ipc("set_property", "pause", not want_play)
            if seek_to is not None:
                self._poll_ev.set()

        threading.Thread(target=_do, daemon=True).start()

    def set_file_loop(self, enabled):
        flag = bool(enabled)
        with self._lock:
            self._loop_file = flag
        if self._alive():
            val = "inf" if flag else "no"
            threading.Thread(
                target=lambda: self._ipc("set_property", "loop-file", val),
                daemon=True,
            ).start()

    def set_ab_loop(self, start, end, autoplay=True, seek=True):
        with self._lock:
            a = max(0.0, float(start))
            b = float(end)
            if self._duration > 0.0:
                b = min(b, max(a + 0.1, self._duration - 0.15))
            self._loop_a = a
            self._loop_b = b
            self._loop_file = False
            if seek:
                self._pos = a
                self._pos_mono = time.monotonic()
                self._seek_target = a
                self._seek_guard_until = time.monotonic() + 0.45
            if autoplay:
                self._playing = True
            ready = self._ready
            self._seek_seq += 1
            seq = self._seek_seq
            if ready and seek:
                self._seek_inflight += 1
            if not seek:
                self._poll_ev.set()
        if ready:
            def _do_loop():
                try:
                    with self._lock:
                        if seq != self._seek_seq:
                            return
                    self._ipc("set_property", "loop-file", "no")
                    self._ipc("set_property", "ab-loop-a", "no")
                    self._ipc("set_property", "ab-loop-b", "no")
                    if seek:
                        self._ipc("seek", a, "absolute", "exact")
                    self._ipc("set_property", "ab-loop-a", a)
                    self._ipc("set_property", "ab-loop-b", b)
                    self._ipc("set_property", "ab-loop-count", "inf")
                    if autoplay:
                        self._ipc("set_property", "pause", False)
                finally:
                    if seek:
                        with self._lock:
                            self._seek_inflight = max(0, self._seek_inflight - 1)
                        self._poll_ev.set()

            threading.Thread(target=_do_loop, daemon=True).start()

    def clear_ab_loop(self, keep_file_loop=False):
        keep = bool(keep_file_loop)
        with self._lock:
            self._seek_target = None
            self._seek_guard_until = 0.0
            self._loop_a = None
            self._loop_b = None
            self._loop_file = keep
        if self._alive():
            def _do_clear():
                self._ipc("set_property", "ab-loop-a", "no")
                self._ipc("set_property", "ab-loop-b", "no")
                self._ipc("set_property", "loop-file", "inf" if keep else "no")

            threading.Thread(target=_do_clear, daemon=True).start()

    def seek(self, sec):
        with self._lock:
            dur = self._duration
            target = max(0.0, min(sec, max(0.0, dur - 0.1))) if dur > 0 else max(0.0, sec)
            self._pos = target
            self._pos_mono = time.monotonic()
            self._seek_target = target
            self._seek_guard_until = time.monotonic() + 0.45
            ready = self._ready
            self._seek_seq += 1
            seq = self._seek_seq
            if ready:
                self._seek_inflight += 1
        if ready:
            def _do_seek():
                try:
                    with self._lock:
                        if seq != self._seek_seq:
                            return
                    self._ipc("seek", target, "absolute", "exact")
                finally:
                    with self._lock:
                        self._seek_inflight = max(0, self._seek_inflight - 1)
                    self._poll_ev.set()

            threading.Thread(target=_do_seek, daemon=True).start()

    def set_volume(self, pct):
        val = max(0.0, min(100.0, float(pct)))
        with self._lock:
            self._volume = val
        if self._alive():
            threading.Thread(target=lambda: self._ipc("set_property", "volume", val), daemon=True).start()

    def toggle_mute(self):
        with self._lock:
            self._muted = not self._muted
            m = self._muted
        if self._alive():
            threading.Thread(target=lambda: self._ipc("set_property", "mute", m), daemon=True).start()
        return m

    def set_mute(self, muted):
        with self._lock:
            self._muted = bool(muted)
            m = self._muted
        if self._alive():
            threading.Thread(target=lambda: self._ipc("set_property", "mute", m), daemon=True).start()
        return m

    def poll(self):
        with self._lock:
            ready = self._ready
            seq_before = self._seek_seq
            cached = (self._playing, self._pos, self._duration, self._mode)
        if not ready or not self._alive():
            return cached
        pos_r = self._ipc("get_property", "time-pos", timeout=0.12)
        t_sample = time.monotonic()
        pause_r = self._ipc("get_property", "pause", timeout=0.12)
        eof_r = self._ipc("get_property", "eof-reached", timeout=0.12)
        with self._lock:
            if self._seek_inflight == 0 and self._seek_seq == seq_before and pos_r and pos_r.get("error") == "success" and pos_r.get("data") is not None:
                d = float(pos_r["data"])
                stale = (
                    self._seek_target is not None
                    and time.monotonic() < self._seek_guard_until
                    and abs(d - self._seek_target) > 0.75
                )
                if not stale:
                    self._seek_target = None
                    self._seek_guard_until = 0.0
                    self._pos = d
                    self._pos_mono = t_sample
            if pause_r and pause_r.get("error") == "success" and pause_r.get("data") is not None:
                self._playing = not bool(pause_r["data"])
            if eof_r and eof_r.get("error") == "success" and bool(eof_r.get("data")):
                if self._loop_a is not None and self._playing:
                    loop_a = self._loop_a
                    self._pos = loop_a
                    self._pos_mono = time.monotonic()
                    threading.Thread(
                        target=lambda a=loop_a: (
                            self._ipc("seek", a, "absolute", "exact"),
                            self._ipc("set_property", "pause", False),
                        ),
                        daemon=True,
                    ).start()
                else:
                    self._playing = False
            return (self._playing, self._pos, self._duration, self._mode)

    def stop_and_close(self):
        with self._lock:
            self._gen += 1
            proc = self._proc
            self._proc = None
            self._ready = False
            self._playing = False
        if proc is not None and proc.poll() is None:
            self._ipc("quit", timeout=0.25)
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass


player = MpvPlayer()
atexit.register(player.stop_and_close)


def run(*args, stdin=None):
    return subprocess.run(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=2).stdout


def hypr_json(cmd):
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if sig and rt:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(1.5)
                s.connect(f"{rt}/hypr/{sig}/.socket.sock")
                s.sendall(f"j/{cmd}".encode())
                chunks = []
                while chunk := s.recv(65536):
                    chunks.append(chunk)
            return json.loads(b"".join(chunks))
        except (OSError, ValueError):
            pass
    return json.loads(run("hyprctl", cmd, "-j"))


def monitor_rects():
    rects = []
    for m in hypr_json("monitors"):
        s = m.get("scale", 1) or 1
        mw, mh = m["width"], m["height"]
        if m.get("transform", 0) % 2 == 1:
            mw, mh = mh, mw
        rects.append((m["x"], m["y"], round(mw / s), round(mh / s)))
    return rects


def rect_inside_any(rx, ry, rw, rh, rects):
    return any(rx >= mx and ry >= my and rx + rw <= mx + mw and ry + rh <= my + mh for mx, my, mw, mh in rects)


def rect_overlaps_any(rx, ry, rw, rh, rects):
    return any(rx < mx + mw and rx + rw > mx and ry < my + mh and ry + rh > my for mx, my, mw, mh in rects)


def readtitle(w, rects):
    x, y = w["at"]
    scale = w["size"][0] / 800
    bx, by = x + round(95 * scale), y + round(8 * scale)
    bw, bh = round(577 * scale), round(54 * scale)
    tx, ty, tw, th = bx, by, max(1, round(bw * 360 / 1154)), max(1, round(bh * 52 / 108))
    if not rect_inside_any(tx, ty, tw, th, rects):
        return None, False
    im = Image.open(io.BytesIO(run("grim", "-g", f"{tx},{ty} {tw}x{th}", "-t", "ppm", "-"))).convert("L")
    return ImageOps.invert(im), True


def ocr(im):
    stream = io.BytesIO()
    im.resize((560, 81)).save(stream, format="PNG")
    return run("tesseract", "stdin", "stdout", "--psm", "7", stdin=stream.getvalue()).decode().strip()


def shutdown():
    _flush_prefs_save()
    _set_kbd_focus(False)
    player.stop_and_close()
    loop.quit()


_HYPR_WAKE_PREFIXES = (
    "workspace>>",
    "workspacev2>>",
    "focusedmon>>",
    "focusedmonv2>>",
    "activespecial>>",
    "activewindow>>",
    "activewindowv2>>",
    "moveworkspace>>",
    "moveworkspacev2>>",
    "changeworkspaceid>>",
    "movewindow>>",
    "movewindowv2>>",
    "openwindow>>",
    "closewindow>>",
    "changefloatingmode>>",
)


def _watch_hypr_events(wake_ev):
    while True:
        sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        rt = os.environ.get("XDG_RUNTIME_DIR")
        if not sig or not rt:
            time.sleep(1.0)
            continue
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.connect(f"{rt}/hypr/{sig}/.socket2.sock")
                buf = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        text = line.decode("utf-8", errors="ignore")
                        if text.startswith(_HYPR_WAKE_PREFIXES):
                            wake_ev.set()
        except OSError:
            pass
        time.sleep(1.0)


def _monitors_and_active_ws():
    rects = []
    active_ws = set()
    for m in hypr_json("monitors"):
        scale = m.get("scale") or 1.0
        mw, mh = m["width"], m["height"]
        if m.get("transform", 0) % 2 == 1:
            mw, mh = mh, mw
        rects.append((m["x"], m["y"], round(mw / scale), round(mh / scale)))
        ws_id = (m.get("activeWorkspace") or {}).get("id")
        if ws_id is not None:
            active_ws.add(ws_id)
    if not active_ws:
        ws_id = (hypr_json("activeworkspace") or {}).get("id")
        if ws_id is not None:
            active_ws.add(ws_id)
    return rects, active_ws


def watch():
    wake_ev = threading.Event()
    ocr_cv = threading.Condition()
    ocr_state = {"visible": False, "gen": 0, "w": None, "rects": [], "found": None}
    threading.Thread(target=_watch_hypr_events, args=(wake_ev,), daemon=True).start()

    def _ocr_worker():
        last_sig = None
        last_ocr_at = 0.0
        miss_count = 0
        last_gen = 0
        while True:
            with ocr_cv:
                while not ocr_state["visible"]:
                    miss_count = 0
                    ocr_cv.wait()
                gen = ocr_state["gen"]
                w = ocr_state["w"]
                rects = list(ocr_state["rects"])
                cur_found = ocr_state["found"]
            if gen != last_gen:
                last_gen = gen
                with ocr_cv:
                    ocr_cv.wait_for(lambda: not ocr_state["visible"] or ocr_state["gen"] != last_gen, timeout=0.06)
                    if not ocr_state["visible"]:
                        miss_count = 0
                        continue
            try:
                act = hypr_json("activewindow")
                focused = act.get("address") == w.get("address")
                title, t_vis = readtitle(w, rects)
            except (OSError, ValueError, subprocess.SubprocessError):
                focused, title, t_vis = False, None, False
            if t_vis and title is not None:
                sig_im = title.resize((180, 26), Image.Resampling.NEAREST)
                signature = sig_im.point(lambda p: 255 if p < 120 else 0).tobytes()
                sig_same = signature == last_sig
                cooldown_active = cur_found is None and (time.monotonic() - last_ocr_at) < 2.0
                if sig_same and (cur_found is not None or cooldown_active):
                    if cur_found is not None:
                        miss_count = 0
                else:
                    last_ocr_at = time.monotonic()
                    try:
                        resolved = resolve(ocr(title), index())
                    except (OSError, ValueError, subprocess.SubprocessError):
                        resolved = None
                    if resolved:
                        changed = resolved != cur_found
                        with ocr_cv:
                            ocr_state["found"] = resolved
                        last_sig = signature
                        miss_count = 0
                        if changed:
                            wake_ev.set()
                    elif focused:
                        miss_count += 1
                        if miss_count >= 4:
                            had = cur_found is not None
                            with ocr_cv:
                                ocr_state["found"] = None
                            last_sig = signature
                            if had:
                                wake_ev.set()
            elif cur_found is not None:
                miss_count = 0
            with ocr_cv:
                ocr_cv.wait_for(lambda: not ocr_state["visible"] or ocr_state["gen"] != last_gen, timeout=0.18)

    threading.Thread(target=_ocr_worker, daemon=True).start()
    missing = time.monotonic()
    previous = None
    last_geom = None
    hidden_sent = False
    ocr_visible = False
    while True:
        wake_ev.clear()
        sleep_s = 0.12
        try:
            clients = hypr_json("clients")
            w = next(
                (c for c in clients if c.get("class", "").lower() == "bias fx 2_x64.exe" and c["size"][0] >= 650),
                None,
            )
            if not w:
                if not hidden_sent:
                    GLib.idle_add(_set_visible, False)
                    hidden_sent = True
                with ocr_cv:
                    ocr_state["visible"] = False
                    ocr_state["found"] = None
                    ocr_cv.notify_all()
                ocr_visible = False
                previous = last_geom = None
                if time.monotonic() - missing > 30:
                    if not any(c.get("class", "").lower() == "bias fx 2_x64.exe" for c in clients):
                        GLib.idle_add(shutdown)
                        return
                    missing = time.monotonic()
                wake_ev.wait(1.0)
                continue
            missing = time.monotonic()
            rects, active_ws = _monitors_and_active_ws()
            geom = (w["at"][0], w["at"][1], w["size"][0], w["size"][1])
            if w.get("workspace", {}).get("id") not in active_ws or w.get("hidden") or not rect_overlaps_any(*geom, rects):
                if not hidden_sent:
                    GLib.idle_add(_set_visible, False)
                    hidden_sent = True
                if ocr_visible:
                    ocr_visible = False
                    with ocr_cv:
                        ocr_state["visible"] = False
                        ocr_cv.notify_all()
                previous = None
                last_geom = None
                wake_ev.wait(0.45)
                continue
            hidden_sent = False
            moving = last_geom is not None and geom != last_geom
            last_geom = geom
            if moving:
                sleep_s = 0.016
            became_visible = not ocr_visible
            ocr_visible = True
            with ocr_cv:
                if became_visible:
                    ocr_state["gen"] += 1
                ocr_state["visible"] = True
                ocr_state["w"] = w
                ocr_state["rects"] = rects
                found = ocr_state["found"]
                if became_visible:
                    ocr_cv.notify_all()
            preset_uuid = found[1].name if found else ""
            preset_name = found[0] if found else ""
            bank_name = found[2] if found and len(found) > 2 else ""
            active_preset = (preset_uuid, preset_name, bank_name)
            preset_song = find_song(preset_name, preset_uuid, bank_name) if found else None
            state = (
                active_preset,
                preset_song,
                w["at"][0],
                w["at"][1],
                w["size"][0],
                w["size"][1],
                w["monitor"],
            )
            if previous != state:
                GLib.idle_add(show, *state)
                previous = state
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            if not hidden_sent:
                GLib.idle_add(_set_visible, False)
                hidden_sent = True
            previous = last_geom = None
            sleep_s = 0.45
        wake_ev.wait(sleep_s)


Gtk.init()
win = Gtk.Window()
win.set_resizable(False)
Layer.init_for_window(win)
Layer.set_namespace(win, "bias-scene-guide")
Layer.set_layer(win, Layer.Layer.OVERLAY)
Layer.set_keyboard_mode(win, Layer.KeyboardMode.NONE)
for edge in [Layer.Edge.LEFT, Layer.Edge.TOP]:
    Layer.set_anchor(win, edge, True)

css = Gtk.CssProvider()
css.load_from_data(b"""
window { background: #191919; color: #efefef; border: 1px solid #363636; border-radius: 16px; }
label { font: 14px sans-serif; }
.song { font-size: 20px; font-weight: bold; }
button { background: transparent; color: #cfcfcf; box-shadow: none; border: 0; padding: 0; min-width: 24px; min-height: 24px; }
.player { background: #222222; border-radius: 10px; padding: 10px 12px; }
.play-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 34px; min-height: 30px; padding: 0; }
.play-btn:hover { background: #383838; color: #efefef; }
.play-btn.playing { background: #ea9e24; color: #141414; }
.step-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 26px; min-height: 30px; padding: 0; }
.step-btn:hover { background: #383838; color: #efefef; }
.seg-group { background: #161616; border-radius: 8px; padding: 2px; }
.seg-btn { background: transparent; color: #b0b0b0; border-radius: 6px; font-size: 12px; font-weight: bold; min-height: 26px; padding: 0 10px; }
.seg-btn:hover { color: #efefef; background: #2a2a2a; }
.seg-btn:disabled { color: #555555; }
.seg-btn.seg-on { background: #ea9e24; color: #141414; }
.seg-mix { font-size: 11px; min-height: 28px; padding: 0 4px; }
.seg-sep { background: #2a2a2a; min-width: 1px; margin: 4px 2px; }
.auto-btn.auto-unlinked { opacity: 0.45; }
.song-btn { background: transparent; color: #efefef; border: 1px solid transparent; border-radius: 8px; padding: 3px 10px; font-size: 18px; font-weight: bold; }
.song-btn:hover { background: #262626; border-color: #363636; }
.song-btn.songs-open { background: #262626; border-color: #ea9e24; color: #ea9e24; }
.songs-drawer { background: #1e1e1e; border: 1px solid #444444; border-radius: 8px; padding: 8px; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.65); }
.song-row { background: #222222; border: 1px solid transparent; border-radius: 6px; padding: 6px 8px; }
.song-row:hover { background: #2c2c2c; }
.song-row.song-row-on { background: rgba(234, 158, 36, 0.12); border-color: rgba(234, 158, 36, 0.55); }
.song-row-title { font: 600 12px sans-serif; color: #efefef; }
.song-row-dur { font: 600 11px monospace; color: #888888; }
.song-pill { font: 700 10px sans-serif; border-radius: 4px; padding: 1px 5px; background: #2d2d2d; color: #b0b0b0; }
.song-pill-warn { background: rgba(235, 87, 82, 0.18); color: #f08a86; }
.song-link-btn { background: #2c2c2c; color: #ea9e24; border-radius: 6px; font: 600 11px sans-serif; min-height: 26px; padding: 4px 8px; }
.song-link-btn:hover { background: #383838; color: #f5b342; }
.song-presets-sub { background: #161616; border: 1px solid #2e2e2e; border-radius: 6px; padding: 6px 8px; margin-left: 8px; }
.song-sub-item { background: #222222; border: 1px solid transparent; border-radius: 5px; padding: 4px 7px; min-height: 24px; }
.song-sub-item:hover { background: #2c2c2c; }
.song-sub-item.song-row-on { background: rgba(234, 158, 36, 0.12); border-color: rgba(234, 158, 36, 0.55); }
.preset-btn { background: #161616; color: #d6d6d6; border: 1px solid transparent; border-radius: 6px; font: 600 10px sans-serif; min-height: 20px; padding: 0 8px; }
.preset-btn:hover { background: #2a2a2a; color: #efefef; }
.preset-btn.preset-on { background: #262626; border-color: #ea9e24; color: #ea9e24; }
.preset-btn.preset-unlinked { color: #e08d6b; }
.presets-drawer { background: #1e1e1e; border: 1px solid #444444; border-radius: 8px; padding: 8px; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.65); }
.preset-sec-hdr { font: 700 10px sans-serif; color: #7e7e7e; letter-spacing: 0.05em; margin-top: 2px; }
.preset-hint { font: 10px sans-serif; color: #9a9a9a; }
.tcode { font: 600 11px monospace; color: #888888; }
.tl-hover-pill { background: #141414; color: #efefef; border: 1px solid #484848; border-radius: 5px; font: 700 11px monospace; padding: 2px 6px; box-shadow: 0 2px 6px rgba(0, 0, 0, 0.55); }
.vol-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 26px; min-height: 30px; padding: 0; }
.vol-btn:hover { background: #383838; color: #efefef; }
.vol-btn.muted { background: #2c2c2c; color: #b0b0b0; }
.vol-btn.muted:hover { background: #383838; color: #efefef; }
.vol-btn.vol-open { background: #ea9e24; color: #141414; }
.vol-btn.vol-open:hover { background: #f0ab3a; color: #141414; }
.auto-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 26px; min-height: 30px; padding: 0; }
.auto-btn:hover { background: #383838; color: #efefef; }
.auto-btn.auto-on { background: #ea9e24; color: #141414; }
.vol-drawer { background: #1e1e1e; border: 1px solid #444444; border-radius: 8px; padding: 6px 10px; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.65); }
.vol-pct { font: 600 10px monospace; color: #888888; padding: 0; margin: 0; }
.vol-scale { padding: 0; margin: 0; min-height: 16px; border: none; outline: none; }
.vol-scale contents { padding: 0; margin: 0; border: none; }
.vol-scale trough { background: #161616; border: none; outline: none; box-shadow: none; border-radius: 2px; min-height: 4px; margin: 0; }
.vol-scale highlight { background: #ea9e24; border: none; box-shadow: none; border-radius: 2px; min-height: 4px; }
.vol-scale slider { background: #b0b0b0; border: none; outline: none; box-shadow: none; border-radius: 50%; min-width: 10px; min-height: 10px; margin: -3px 0; }
.vol-scale slider:hover { background: #dcdcdc; }
.edit-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 26px; min-height: 30px; padding: 0; }
.edit-btn:hover { background: #383838; color: #efefef; }
.edit-btn.edit-on { background: #ea9e24; color: #141414; }
.edit-btn.edit-on:hover { background: #f0ab3a; color: #141414; }
.edit-drawer { background: #161616; border-radius: 8px; padding: 8px 10px; }
.edit-hdr { font: 700 10px sans-serif; color: #6e6e6e; }
.edit-ord { font: 600 11px monospace; color: #888888; }
.edit-scene-group { background: #222222; border-radius: 6px; padding: 2px; }
.edit-sc { background: transparent; color: #888888; border-radius: 4px; font-size: 11px; font-weight: bold; min-width: 20px; min-height: 22px; padding: 0; }
.edit-sc:hover { background: #2e2e2e; color: #efefef; }
.edit-sc.sc-on-1 { background: #eb9e24; color: #141414; }
.edit-sc.sc-on-2 { background: #e07557; color: #141414; }
.edit-sc.sc-on-3 { background: #5cbdb8; color: #141414; }
.edit-sc.sc-on-4 { background: #eb5752; color: #141414; }
.edit-time { background: #222222; color: #efefef; border: 1px solid #363636; border-radius: 6px; font: 600 12px monospace; min-height: 24px; min-width: 58px; padding: 0 4px; caret-color: #ea9e24; outline: none; box-shadow: none; }
.edit-time:focus-within { border-color: #ea9e24; outline: none; box-shadow: none; }
.edit-time > text { outline: none; }
.edit-time > text > selection,
.edit-time > text > selection:focus-within,
.edit-time selection { background-color: #ea9e24; color: #141414; }
.edit-del { background: transparent; color: #888888; border-radius: 6px; font-size: 13px; font-weight: bold; min-width: 22px; min-height: 24px; padding: 0; }
.edit-del:hover { background: rgba(235, 87, 82, 0.22); color: #eb5752; }
.edit-add { background: #2c2c2c; color: #b0b0b0; border-radius: 6px; font-size: 15px; font-weight: bold; min-height: 26px; padding: 0 10px; }
.edit-add:hover { background: #383838; color: #efefef; }
.edit-empty { font: 12px sans-serif; color: #6e6e6e; padding: 6px 0; }
.edit-scroll scrollbar,
.edit-scroll scrollbar.overlay-indicator,
.edit-scroll scrollbar.overlay-indicator.hovering,
.edit-scroll scrollbar.overlay-indicator.dragging { background: transparent; border: none; box-shadow: none; margin: 0; padding: 0; transition: none; }
.edit-scroll scrollbar trough { background: transparent; border: none; box-shadow: none; margin: 0; padding: 0; min-width: 6px; }
.edit-scroll scrollbar slider,
.edit-scroll scrollbar.hovering slider,
.edit-scroll scrollbar.dragging slider { background: #484848; border: none; box-shadow: none; border-radius: 99px; min-width: 4px; min-height: 24px; margin: 2px 1px; transition: none; }
.edit-scroll scrollbar slider:hover { background: #707070; }
.edit-scroll scrollbar slider:active { background: #ea9e24; }
.edit-scroll overshoot,
.edit-scroll undershoot { background: none; border: none; box-shadow: none; }
.loop-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 26px; min-height: 30px; padding: 0; }
.loop-btn:hover { background: #383838; color: #efefef; }
.loop-btn.loop-on { background: #ea9e24; color: #141414; }
.loop-btn.loop-on:hover { background: #f0ab3a; color: #141414; }
.loop-drawer { background: #161616; border-radius: 8px; padding: 8px 10px; }
.loop-ab-lbl { font: 700 10px sans-serif; color: #888888; }
.loop-dash { font: 600 12px monospace; color: #6e6e6e; }
.loop-nudge { background: #2c2c2c; color: #b0b0b0; border-radius: 5px; font-size: 13px; font-weight: bold; min-width: 22px; min-height: 24px; padding: 0; }
.loop-nudge:hover { background: #383838; color: #efefef; }
.loop-row-box { background: #222222; border: 1px solid transparent; border-radius: 6px; padding: 2px 6px; }
.loop-row-box.in-loop { background: rgba(234, 158, 36, 0.10); border-color: rgba(234, 158, 36, 0.35); }
.loop-ab-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 5px; font-size: 11px; font-weight: bold; min-width: 26px; min-height: 22px; padding: 0; }
.loop-ab-btn:hover { background: #383838; color: #efefef; }
.loop-ab-btn.ab-on { background: #ea9e24; color: #141414; }
.loop-ab-btn.ab-on:hover { background: #f0ab3a; color: #141414; }
.loop-badge { border-radius: 4px; font-size: 11px; font-weight: bold; min-width: 22px; min-height: 20px; padding: 0 4px; }
.loop-badge.sc-on-1 { background: #eb9e24; color: #141414; }
.loop-badge.sc-on-2 { background: #e07557; color: #141414; }
.loop-badge.sc-on-3 { background: #5cbdb8; color: #141414; }
.loop-badge.sc-on-4 { background: #eb5752; color: #141414; }
.loop-range { font: 600 12px monospace; color: #efefef; }
.tabs-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 26px; min-height: 30px; padding: 0; }
.tabs-btn:hover { background: #383838; color: #efefef; }
.tabs-btn.tabs-on { background: #ea9e24; color: #141414; }
.tabs-btn.tabs-on:hover { background: #f0ab3a; color: #141414; }
.tabs-drawer { background: #161616; border-radius: 8px; padding: 8px 10px; }
.tab-frame { background: #161616; border: 1px solid #262626; border-radius: 6px; }
.tab-icon-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 6px; min-width: 26px; min-height: 26px; padding: 0; }
.tab-icon-btn:hover { background: #383838; color: #efefef; }
.tab-icon-btn:disabled { background: #222222; color: #555555; }
.tab-icon-btn.tab-icon-on { background: #ea9e24; color: #141414; }
.tab-icon-btn.tab-icon-on:hover { background: #f0ab3a; color: #141414; }
.tab-part-btn { background: #222222; color: #efefef; border: 1px solid #363636; border-radius: 6px; font: 600 12px sans-serif; min-height: 26px; padding: 0 10px; box-shadow: none; }
.tab-part-btn:hover { background: #2d2d2d; border-color: #484848; }
.tab-part-btn.tab-on { background: #ea9e24; color: #141414; border-color: #ea9e24; }
.tab-parts-box { background: #1e1e1e; border: 1px solid #444444; border-radius: 8px; padding: 5px; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.65); }
.tab-part-item { background: #262626; color: #cfcfcf; border-radius: 5px; font: 600 11px sans-serif; min-height: 24px; padding: 0 8px; }
.tab-part-item:hover { background: #333333; color: #efefef; }
.tab-part-item.tab-part-active { background: #ea9e24; color: #141414; }
.tab-part-meta { font: 600 10px monospace; color: #888888; }
.tab-part-item.tab-part-active .tab-part-meta { color: #2a2010; }
.tab-setup-entry { background: #222222; color: #efefef; border: 1px solid #363636; border-radius: 6px; font: 12px sans-serif; min-height: 26px; padding: 0 8px; caret-color: #ea9e24; outline: none; box-shadow: none; }
.tab-setup-entry:focus-within { border-color: #ea9e24; outline: none; box-shadow: none; }
.tab-setup-entry > text { outline: none; }
.tab-setup-entry > text > selection,
.tab-setup-entry selection { background-color: #ea9e24; color: #141414; }
.tab-import-btn { background: #2c2c2c; color: #efefef; border-radius: 6px; font: 600 12px sans-serif; min-height: 28px; padding: 0 12px; }
.tab-import-btn:hover { background: #383838; }
.tab-small-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 6px; font: 600 11px sans-serif; min-height: 26px; padding: 0 8px; }
.tab-small-btn:hover { background: #383838; color: #efefef; }
.tab-small-btn.tab-on { background: #ea9e24; color: #141414; }
.tab-small-btn.tab-on:hover { background: #f0ab3a; color: #141414; }
.tab-settings-box { background: #1e1e1e; border: 1px solid #444444; border-radius: 8px; padding: 8px; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.65); }
.tab-anchor-bar { font: 600 11px monospace; color: #cfcfcf; }
.tab-status { font: 11px sans-serif; color: #eb5752; }
.app-settings-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 26px; min-height: 26px; padding: 0; }
.app-settings-btn:hover { background: #383838; color: #efefef; }
.app-settings-btn.app-settings-on { background: #ea9e24; color: #141414; }
.app-settings-btn.app-settings-on:hover { background: #f0ab3a; color: #141414; }
.app-settings-drawer { background: #1e1e1e; border: 1px solid #444444; border-radius: 8px; padding: 10px 12px; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.65); }
.width-val { font: 600 11px monospace; color: #efefef; }
.width-preset { background: #262626; color: #b0b0b0; border-radius: 6px; font: 600 11px monospace; min-height: 24px; padding: 0 6px; }
.width-preset:hover { background: #333333; color: #efefef; }
.width-preset.width-preset-on { background: #ea9e24; color: #141414; }
.settings-sep { background: #333333; min-height: 1px; margin: 2px 0; }
""")
Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, 800)

loop = GLib.MainLoop()
_init_prefs = load_prefs()

_ui = {
    "layout": None,
    "pos": None,
    "last_mon": None,
    "anchor_side": "left",
    "last_margins": None,
    "size": (_init_prefs["card_width"], 200),
    "card_width": _init_prefs["card_width"],
    "card_height": _init_prefs["card_height"],
    "app_settings_open": False,
    "syncing_width": False,
    "syncing_height": False,
    "width_save_timer": None,
    "app_settings_btn": None,
    "app_settings_icon": None,
    "app_settings_drawer": None,
    "width_scale": None,
    "width_val_lbl": None,
    "width_preset_btns": [],
    "height_scale": None,
    "height_val_lbl": None,
    "height_preset_btns": [],
    "edit_scroll": None,
    "preset_uuid": "",
    "active_preset": ("", "", ""),
    "active_preset_linked_slug": "",
    "manual_slug": None,
    "linked_presets": {"bass": (), "guitar": ()},
    "songs_open": False,
    "songs_btn": None,
    "songs_drawer": None,
    "songs_scroll": None,
    "songs_rows_box": None,
    "songs_link_box": None,
    "songs_expand": None,
    "card_overlay": None,
    "song": None,
    "play_btn": None,
    "play_icon": None,
    "mode_btns": {},
    "mode_icons": {},
    "mix_inst": "bass",
    "timeline_inst": "bass",
    "bank_inst": "bass",
    "timelines": {"bass": (), "guitar": ()},
    "time_cur": None,
    "time_tot": None,
    "timeline": None,
    "player_overlay": None,
    "tl_hover_lbl": None,
    "vol_btn": None,
    "vol_icon": None,
    "vol_scale": None,
    "vol_pct": None,
    "vol_drawer": None,
    "vol_open": False,
    "vol_dragging": False,
    "vol_hide_timer": None,
    "nudge_timer": None,
    "loop_btn": None,
    "loop_icon": None,
    "loop_drawer": None,
    "loop_rows_box": None,
    "loop_sgs": None,
    "loop_a_entry": None,
    "loop_b_entry": None,
    "loop_start_idx": None,
    "loop_end_idx": None,
    "loop_open": False,
    "loop_range": None,
    "auto_btn": None,
    "auto_icon": None,
    "edit_btn": None,
    "edit_icon": None,
    "edit_drawer": None,
    "edit_rows_box": None,
    "edit_sgs": None,
    "edit_open": False,
    "root_box": None,
    "loop_scroll": None,
    "tabs_open": False,
    "tabs_settings_open": False,
    "tabs_btn": None,
    "tabs_icon": None,
    "tabs_drawer": None,
    "tab_canvas": None,
    "tabs_scroll": None,
    "tab_score": None,
    "tab_score_key": None,
    "tab_view_sig": None,
    "tab_base_slots": [],
    "tab_slots": [],
    "tab_part_idx": 0,
    "tab_parts_open": False,
    "tab_part_btn": None,
    "tab_parts_box": None,
    "tab_parts_list": None,
    "tab_follow_btn": None,
    "tab_follow_icon": None,
    "tab_open_url_btn": None,
    "tab_setup_open_btn": None,
    "tab_url_entry": None,
    "tab_url_setup_entry": None,
    "tab_settings_btn": None,
    "tab_settings_icon": None,
    "tab_settings_box": None,
    "tab_setup_box": None,
    "tab_loaded_box": None,
    "tab_unroll_btn": None,
    "tab_offset_entry": None,
    "tab_anchors_box": None,
    "tab_status_lbl": None,
    "last_poll_mono": 0.0,
    "tab_smooth_pos": 0.0,
    "tab_smooth_mono": 0.0,
    "tab_smooth_frame_us": 0,
    "tab_clock_rate": 1.0,
    "anim_timer_id": None,
    "kbd_focused": False,
    "auto_switch": _init_prefs["auto_switch"],
    "auto_last_key": None,
    "hover_x": None,
    "dragging": False,
    "drag_start_x": 0.0,
    "cur_pos": 0.0,
    "cur_dur": 0.0,
    "cur_playing": False,
    "cur_mode": "full",
    "timer_id": None,
}

TIMELINE_PAD = 5.5
BAR_Y = 5.5
BAR_H = 11.0
SEEK_STEP = 5.0
VOL_STEP = 5.0
LOOP_NUDGE = 0.25
TAB_NUDGE = 0.05
COMPACT_INNER_W = 336
COMPACT_CARD_W = 368
WIDE_INNER_W = 1008
WIDE_CARD_W = 1040
MODE_ORDER = ("full", "no_bass", "bass")


def _set_kbd_focus(active):
    active = bool(active)
    if _ui["kbd_focused"] == active:
        return
    _ui["kbd_focused"] = active
    Layer.set_keyboard_mode(win, Layer.KeyboardMode.EXCLUSIVE if active else Layer.KeyboardMode.NONE)
    win.queue_draw()


def _cancel_vol_hide_timer():
    tid = _ui["vol_hide_timer"]
    if tid is not None:
        GLib.source_remove(tid)
        _ui["vol_hide_timer"] = None


def _stop_nudge_repeat():
    tid = _ui["nudge_timer"]
    if tid is not None:
        GLib.source_remove(tid)
        _ui["nudge_timer"] = None


def _stop_tab_anim():
    tid = _ui["anim_timer_id"]
    if tid is not None:
        tc = _ui["tab_canvas"]
        if tc is not None:
            tc.remove_tick_callback(tid)
        _ui["anim_timer_id"] = None
    _ui["tab_smooth_frame_us"] = 0
    _ui["tab_clock_rate"] = 1.0


def _snap_tab_clock(pos=None):
    _ui["tab_smooth_pos"] = float(_ui["cur_pos"] if pos is None else pos)
    _ui["tab_smooth_mono"] = time.monotonic()
    _ui["tab_smooth_frame_us"] = 0
    _ui["tab_clock_rate"] = 1.0


def _refresh_tab_canvas_pos(interpolated=False):
    tc = _ui["tab_canvas"]
    if tc is None or not _ui["tabs_open"] or _ui["tab_score"] is None:
        return
    pos = float(_ui["tab_smooth_pos"] if interpolated else _ui["cur_pos"])
    lr = _ui["loop_range"]
    if lr is not None:
        pos = max(lr[0], min(lr[1], pos))
    else:
        dur = float(_ui["cur_dur"] or (_ui["song"][2] if _ui["song"] else 0.0))
        if dur > 0.0:
            pos = max(0.0, min(dur, pos))
    tc.set_state(pos, _ui["loop_range"])


def _on_tab_anim_tick(_widget, frame_clock):
    if not _ui["tabs_open"] or not _ui["cur_playing"] or not win.get_visible() or _ui["tab_score"] is None:
        _ui["anim_timer_id"] = None
        _ui["tab_smooth_frame_us"] = 0
        _ui["tab_clock_rate"] = 1.0
        return GLib.SOURCE_REMOVE
    ft_us = frame_clock.get_frame_time()
    prev_us = _ui["tab_smooth_frame_us"]
    dt = max(0.0, min(0.05, (ft_us - prev_us) / 1_000_000.0)) if prev_us > 0 else 0.0
    _ui["tab_smooth_frame_us"] = ft_us

    playing, mpv_pos, mpv_dur, _mode, mpv_mono = player.snapshot()
    if not playing:
        _ui["anim_timer_id"] = None
        _ui["tab_smooth_frame_us"] = 0
        _ui["tab_clock_rate"] = 1.0
        return GLib.SOURCE_REMOVE
    audio_pos = (mpv_pos + max(0.0, min(0.25, time.monotonic() - mpv_mono))) if mpv_mono > 0.0 else mpv_pos
    err = audio_pos - _ui["tab_smooth_pos"]
    if abs(err) > 0.22:
        _ui["tab_smooth_pos"] = audio_pos
        _ui["tab_clock_rate"] = 1.0
    else:
        if abs(err) <= 0.018:
            target_rate = 1.0
        else:
            target_rate = max(0.97, min(1.03, 1.0 + 0.35 * (err - math.copysign(0.018, err))))
        _ui["tab_clock_rate"] += 0.08 * (target_rate - _ui["tab_clock_rate"])
        _ui["tab_smooth_pos"] += dt * _ui["tab_clock_rate"]

    pos = _ui["tab_smooth_pos"]
    lr = _ui["loop_range"]
    if lr is not None:
        pos = max(lr[0], min(lr[1], pos))
    else:
        dur = float(mpv_dur or _ui["cur_dur"] or (_ui["song"][2] if _ui["song"] else 0.0))
        if dur > 0.0:
            pos = max(0.0, min(dur, pos))
    tc = _ui["tab_canvas"]
    if tc is not None:
        tc.set_state(pos, lr)
    return GLib.SOURCE_CONTINUE


def _ensure_tab_anim_timer():
    tc = _ui["tab_canvas"]
    if _ui["anim_timer_id"] is None and tc is not None and _ui["tabs_open"] and _ui["cur_playing"] and win.get_visible() and _ui["tab_score"] is not None:
        _ui["anim_timer_id"] = tc.add_tick_callback(_on_tab_anim_tick)


def _update_window_geometry():
    root_box = _ui["root_box"]
    if root_box is None:
        return
    tabs_open = bool(_ui["tabs_open"])
    loop_open = bool(_ui["loop_open"])
    card_w = max(MIN_CARD_W, min(MAX_CARD_W, int(_ui["card_width"])))
    card_h = max(MIN_CARD_H, min(MAX_CARD_H, int(_ui["card_height"])))
    inner_w = max(320, card_w - CARD_PAD_X)
    avail_tab_h = max(160, card_h - CARD_CHROME_H)
    tab_h = max(150, int(avail_tab_h * 0.60)) if (tabs_open and loop_open) else avail_tab_h
    loop_max_h = max(160, int(avail_tab_h * 0.55)) if (tabs_open and loop_open) else max(320, avail_tab_h + 170)
    edit_max_h = max(300, avail_tab_h + 120)

    root_box.set_size_request(inner_w, -1)
    win.set_default_size(card_w, -1)

    t_scroll = _ui["tabs_scroll"]
    l_scroll = _ui["loop_scroll"]
    e_scroll = _ui["edit_scroll"]
    if t_scroll is not None:
        # Reset min before max so GTK never asserts min <= max during shrink.
        t_scroll.set_min_content_height(0)
        t_scroll.set_max_content_height(tab_h)
        t_scroll.set_min_content_height(tab_h if tabs_open else 0)
    if l_scroll is not None:
        l_scroll.set_max_content_height(loop_max_h)
    if e_scroll is not None:
        e_scroll.set_max_content_height(edit_max_h)

    win.queue_resize()
    eff_h = card_h if tabs_open else _ui["size"][1]
    if _ui["pos"] is not None:
        px, py, pw, ph, _pmon = _ui["pos"]
        _position(px, py, pw, ph, card_w, eff_h)
    _ui["size"] = (card_w, _ui["size"][1])
    if _ui["timeline"] is not None:
        _ui["timeline"].queue_draw()
    if _ui["tab_canvas"] is not None:
        _ui["tab_canvas"].queue_draw()
    if _ui["kbd_focused"]:
        def _reassert_kbd():
            if _ui["kbd_focused"] and win.get_visible():
                Layer.set_keyboard_mode(win, Layer.KeyboardMode.EXCLUSIVE)
            return False
        GLib.idle_add(_reassert_kbd)


def _cancel_width_save_timer():
    tid = _ui["width_save_timer"]
    if tid is not None:
        GLib.source_remove(tid)
        _ui["width_save_timer"] = None


def _flush_prefs_save():
    tid = _ui["width_save_timer"]
    if tid is not None:
        GLib.source_remove(tid)
        _ui["width_save_timer"] = None
        save_prefs()


def _schedule_prefs_save(save_now=False):
    _cancel_width_save_timer()
    if save_now:
        save_prefs()
    else:
        def _save_later():
            _ui["width_save_timer"] = None
            save_prefs()
            return False
        _ui["width_save_timer"] = GLib.timeout_add(200, _save_later)


def _refresh_size_widgets():
    w = int(_ui["card_width"])
    h = int(_ui["card_height"])
    _ui["syncing_width"] = True
    _ui["syncing_height"] = True
    try:
        wl = _ui["width_val_lbl"]
        if wl is not None:
            wl.set_label(f"{w} px")
        ws = _ui["width_scale"]
        if ws is not None and abs(ws.get_value() - w) > 0.5:
            ws.set_value(float(w))
        for pw, btn in _ui["width_preset_btns"]:
            if pw == w:
                btn.add_css_class("width-preset-on")
            else:
                btn.remove_css_class("width-preset-on")
        hl = _ui["height_val_lbl"]
        if hl is not None:
            hl.set_label(f"{h} px")
        hs = _ui["height_scale"]
        if hs is not None and abs(hs.get_value() - h) > 0.5:
            hs.set_value(float(h))
        for ph, btn in _ui["height_preset_btns"]:
            if ph == h:
                btn.add_css_class("width-preset-on")
            else:
                btn.remove_css_class("width-preset-on")
    finally:
        _ui["syncing_width"] = False
        _ui["syncing_height"] = False


def _set_card_width(new_w, save_now=False):
    snapped = max(MIN_CARD_W, min(MAX_CARD_W, int(round(new_w / 10.0) * 10)))
    _ui["card_width"] = snapped
    _refresh_size_widgets()
    _update_window_geometry()
    _schedule_prefs_save(save_now=save_now)


def _set_card_height(new_h, save_now=False):
    snapped = max(MIN_CARD_H, min(MAX_CARD_H, int(round(new_h / 10.0) * 10)))
    _ui["card_height"] = snapped
    _refresh_size_widgets()
    _update_window_geometry()
    _schedule_prefs_save(save_now=save_now)


def _set_app_settings_open(open_state):
    open_state = bool(open_state)
    if open_state:
        if _ui["songs_open"]:
            _set_songs_open(False)
        if _ui["vol_open"]:
            _set_vol_open(False)
        _close_tab_popups()
        _refresh_size_widgets()
    else:
        _stop_nudge_repeat()
        _flush_prefs_save()
    _ui["app_settings_open"] = open_state
    drawer = _ui["app_settings_drawer"]
    btn = _ui["app_settings_btn"]
    ov = _ui["card_overlay"]
    if drawer is not None:
        if open_state and btn is not None and ov is not None:
            ok, pt = btn.compute_point(ov, Graphene.Point().init(0.0, float(btn.get_height())))
            top_y = max(4, int(round(pt.y + 4.0)) if ok else 44)
            if drawer.get_margin_top() != top_y:
                drawer.set_margin_top(top_y)
        drawer.set_visible(open_state)
    if btn is not None:
        if open_state:
            btn.add_css_class("app-settings-on")
        else:
            btn.remove_css_class("app-settings-on")
    if _ui["app_settings_icon"] is not None:
        _ui["app_settings_icon"].queue_draw()


def _attach_hold_repeat(btn, callback, active_check, delay_ms=350, interval_ms=80):
    gest = Gtk.GestureClick()
    gest.set_button(1)
    gest.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    held = [False]

    def _stop(*_a):
        held[0] = False
        _stop_nudge_repeat()

    def _on_press(*_a):
        _stop_nudge_repeat()
        held[0] = True
        callback()
        if not held[0] or not gest.is_active():
            held[0] = False
            return

        def _repeat():
            if not held[0] or not gest.is_active() or not btn.get_mapped() or not active_check() or not _ui["song"] or not win.get_visible():
                held[0] = False
                _ui["nudge_timer"] = None
                return False
            callback()
            if not held[0] or not gest.is_active():
                held[0] = False
                _ui["nudge_timer"] = None
                return False
            return True

        def _start_repeat():
            if not held[0] or not gest.is_active() or not btn.get_mapped() or not active_check() or not _ui["song"] or not win.get_visible():
                held[0] = False
                _ui["nudge_timer"] = None
                return False
            callback()
            if not held[0] or not gest.is_active():
                held[0] = False
                _ui["nudge_timer"] = None
                return False
            _ui["nudge_timer"] = GLib.timeout_add(interval_ms, _repeat)
            return False

        _ui["nudge_timer"] = GLib.timeout_add(delay_ms, _start_repeat)

    gest.connect("pressed", _on_press)
    gest.connect("released", _stop)
    gest.connect("cancel", _stop)
    gest.connect("stopped", _stop)
    gest.connect("unpaired-release", _stop)
    btn.add_controller(gest)

    mot = Gtk.EventControllerMotion()
    mot.connect("leave", lambda *_a: _stop() if held[0] else None)
    btn.add_controller(mot)


def _is_descendant(widget, ancestor):
    if widget is None or ancestor is None:
        return False
    cur = widget
    while cur is not None:
        if cur is ancestor:
            return True
        cur = cur.get_parent()
    return False


def _close_tab_popups():
    changed = False
    if _ui["tab_parts_open"]:
        _ui["tab_parts_open"] = False
        changed = True
    if _ui["tabs_settings_open"]:
        _ui["tabs_settings_open"] = False
        fw = win.get_focus()
        if isinstance(fw, Gtk.Editable) and _is_descendant(fw, _ui["tab_settings_box"]):
            win.set_focus(None)
        changed = True
    if changed:
        _refresh_tabs_widgets()


def _position_card_popup(drawer, scroll, anchor, extra_h=0):
    ov = _ui["card_overlay"]
    if drawer is None or scroll is None or anchor is None or ov is None:
        return
    ok, pt = anchor.compute_point(ov, Graphene.Point().init(0.0, float(anchor.get_height())))
    top_y = int(round(pt.y + 4.0)) if ok else 44
    top_y = max(4, top_y)
    ov_h = int(ov.get_height() or _ui["size"][1] or 260)
    scroll.set_max_content_height(max(84, min(320, ov_h - top_y - 26 - extra_h)))
    if drawer.get_margin_top() != top_y:
        drawer.set_margin_top(top_y)


def _set_vol_open(open_state):
    _cancel_vol_hide_timer()
    open_state = bool(open_state)
    if open_state:
        if _ui["songs_open"]:
            _set_songs_open(False)
        if _ui["app_settings_open"]:
            _set_app_settings_open(False)
        _close_tab_popups()
    _ui["vol_open"] = open_state
    drawer = _ui["vol_drawer"]
    ov = _ui["player_overlay"]
    vol_btn = _ui["vol_btn"]
    if drawer is not None:
        if open_state and ov is not None and vol_btn is not None:
            ok, pt = vol_btn.compute_point(ov, Graphene.Point().init(0.0, 0.0))
            if ok:
                _, raw_h, _, _ = drawer.measure(Gtk.Orientation.VERTICAL, -1)
                vol_h = max(1, raw_h - drawer.get_margin_top() - drawer.get_margin_bottom())
                top_y = max(4, int(round(pt.y - vol_h - 6.0)))
                if drawer.get_margin_top() != top_y:
                    drawer.set_margin_top(top_y)
        drawer.set_visible(open_state)
    if vol_btn is not None:
        if open_state:
            vol_btn.add_css_class("vol-open")
        else:
            vol_btn.remove_css_class("vol-open")
    if _ui["vol_icon"] is not None:
        _ui["vol_icon"].queue_draw()


def _set_songs_open(open_state):
    open_state = bool(open_state)
    if open_state:
        _set_vol_open(False)
        if _ui["app_settings_open"]:
            _set_app_settings_open(False)
        _close_tab_popups()
        _rebuild_songs_rows()
    else:
        _ui["songs_expand"] = None
    _ui["songs_open"] = open_state
    drawer = _ui["songs_drawer"]
    if drawer is not None:
        if open_state:
            extra_h = 38 if (_ui["songs_link_box"] is not None and _ui["songs_link_box"].get_visible()) else 0
            _position_card_popup(drawer, _ui["songs_scroll"], _ui["songs_btn"], extra_h=extra_h)
        drawer.set_visible(open_state)
    btn = _ui["songs_btn"]
    if btn is not None:
        song = _ui["song"]
        if song:
            btn.set_label(f"{song[1]} {'▴' if open_state else '▾'}")
        if open_state:
            btn.add_css_class("songs-open")
        else:
            btn.remove_css_class("songs-open")


def _pick_song_preset(slug, inst_k, puuid):
    _ui["manual_slug"] = slug
    _set_songs_open(False)
    cur_song = _ui["song"]
    if cur_song and cur_song[0] == slug:
        _set_timeline_inst(inst_k, auto_preset=False)
        if song_store.instrument_has_mix(inst_k, dict(cur_song[3])):
            _set_mix_inst(inst_k)
        send_preset_midi(puuid)
        return
    info = find_song_by_slug(slug, default_inst=inst_k)
    if info is None or _ui["pos"] is None:
        send_preset_midi(puuid)
        return
    px, py, pw, ph, pmon = _ui["pos"]
    _render_song_info(info, px, py, pw, ph, pmon, force_rebuild=False)
    send_preset_midi(puuid)


def _clear_box_children(box):
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _select_song_no_preset(slug):
    _ui["manual_slug"] = slug
    _set_songs_open(False)
    info = find_song_by_slug(slug, default_inst=_ui["timeline_inst"])
    if info is None or _ui["pos"] is None:
        return
    px, py, pw, ph, pmon = _ui["pos"]
    _render_song_info(info, px, py, pw, ph, pmon, force_rebuild=False)


def _rebuild_songs_rows():
    rows_box = _ui["songs_rows_box"]
    link_box = _ui["songs_link_box"]
    if rows_box is None:
        return
    _clear_box_children(rows_box)
    cfg = load_songs_config()
    presets_all = all_presets_list()
    pc_map = load_preset_pc_map()
    cur_uuid = _ui["preset_uuid"]
    items = song_store.list_playable_songs(cfg, songs_dir, presets_all)
    cur_slug = _ui["song"][0] if _ui["song"] else ""
    cur_expand = _ui["songs_expand"]
    if not items:
        empty = Gtk.Label(label="No playable songs found", xalign=0.5, hexpand=True)
        empty.add_css_class("edit-empty")
        rows_box.append(empty)
    for item in items:
        slug = item["slug"]
        title = item["title"]
        dur = item["duration"]
        linked = item["linked_presets"]
        expanded = cur_expand == slug

        btn = Gtk.Button()
        btn.add_css_class("song-row")
        btn.set_focusable(False)
        btn.set_focus_on_click(False)
        if slug == cur_slug:
            btn.add_css_class("song-row-on")

        row = Gtk.Box(spacing=6, hexpand=True)
        t_lbl = Gtk.Label(label=title, xalign=0, hexpand=True)
        t_lbl.add_css_class("song-row-title")
        t_lbl.set_ellipsize(3)  # Pango.EllipsizeMode.END
        row.append(t_lbl)
        if dur > 0:
            d_lbl = Gtk.Label(label=fmt_time(dur))
            d_lbl.add_css_class("song-row-dur")
            row.append(d_lbl)
        chev_lbl = Gtk.Label(label="▴" if expanded else "▾")
        chev_lbl.add_css_class("song-row-dur")
        row.append(chev_lbl)
        btn.set_child(row)

        def _toggle_expand(_b, s=slug):
            _ui["songs_expand"] = None if _ui["songs_expand"] == s else s
            _rebuild_songs_rows()

        btn.connect("clicked", _toggle_expand)
        rows_box.append(btn)

        if expanded:
            song_entry = next((s for s in cfg.get("songs") or [] if s.get("slug") == slug), {"slug": slug, "title": title})
            match_prefixes = song_entry.get("match") or ()
            effects = [("bass", p) for p in linked.get("bass", ())] + [("guitar", p) for p in linked.get("guitar", ())]
            missing_pc = False

            sub = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            sub.add_css_class("song-presets-sub")

            for inst_k, (pname, puuid, _bname) in effects:
                inst_lbl = "Guitar" if inst_k == "guitar" else "Bass"
                short = song_store.preset_short_label(pname, song_entry.get("title", title), match_prefixes)
                has_pc = puuid in pc_map
                if not has_pc:
                    missing_pc = True
                ibtn = Gtk.Button()
                ibtn.add_css_class("song-sub-item")
                ibtn.set_focusable(False)
                ibtn.set_focus_on_click(False)
                if puuid == cur_uuid:
                    ibtn.add_css_class("song-row-on")
                irow = Gtk.Box(spacing=6, hexpand=True)
                ilbl = Gtk.Label(label=short, xalign=0, hexpand=True)
                ilbl.add_css_class("song-row-title")
                ilbl.set_ellipsize(3)
                irow.append(ilbl)
                ipill = Gtk.Label(label=inst_lbl if has_pc else "Sync MIDI")
                ipill.add_css_class("song-pill")
                if not has_pc:
                    ipill.add_css_class("song-pill-warn")
                irow.append(ipill)
                ibtn.set_child(irow)
                ibtn.connect("clicked", lambda _b, s=slug, ik=inst_k, u=puuid: _pick_song_preset(s, ik, u))
                sub.append(ibtn)

            none_btn = Gtk.Button()
            none_btn.add_css_class("song-sub-item")
            none_btn.set_focusable(False)
            none_btn.set_focus_on_click(False)
            none_lbl = Gtk.Label(label="No effect", xalign=0, hexpand=True)
            none_lbl.add_css_class("song-row-dur")
            none_btn.set_child(none_lbl)
            none_btn.connect("clicked", lambda _b, s=slug: _select_song_no_preset(s))
            sub.append(none_btn)

            if missing_pc:
                hint = Gtk.Label(
                    label="Close BIAS FX 2, run `./sync-data sync-midi --live`, and relaunch to switch presets via MIDI.",
                    xalign=0,
                )
                hint.set_wrap(True)
                hint.add_css_class("preset-hint")
                hint.set_margin_top(2)
                sub.append(hint)

            rows_box.append(sub)

    if link_box is not None:
        _clear_box_children(link_box)
        puuid, pname, bname = _ui["active_preset"]
        song = _ui["song"]
        show_link = bool(puuid and song and _ui["active_preset_linked_slug"] != song[0])
        link_box.set_visible(show_link)
        if show_link:
            inst_lbl = "Guitar" if song_store.infer_instrument_from_bank(bname) == "guitar" else "Bass"
            lbtn = Gtk.Button(label=f'Connect "{pname}" ({inst_lbl}) to this song')
            lbtn.add_css_class("song-link-btn")
            lbtn.set_focusable(False)
            lbtn.set_focus_on_click(False)
            lbtn.connect("clicked", lambda _b, u=puuid, s=song[0], t=song[1]: link_active_preset_to_song(u, s, t))
            link_box.append(lbtn)


def _set_edit_open(open_state):
    open_state = bool(open_state)
    if open_state:
        _set_vol_open(False)
        if _ui["songs_open"]:
            _set_songs_open(False)
        if _ui["loop_open"]:
            _set_loop_open(False)
        if _ui["tabs_open"]:
            _set_tabs_open(False)
        _rebuild_edit_rows()
    else:
        _stop_nudge_repeat()
        if isinstance(win.get_focus(), Gtk.Editable):
            win.set_focus(None)
    _ui["edit_open"] = open_state
    drawer = _ui["edit_drawer"]
    if drawer is not None:
        drawer.set_visible(open_state)
    edit_btn = _ui["edit_btn"]
    if edit_btn is not None:
        if open_state:
            edit_btn.add_css_class("edit-on")
        else:
            edit_btn.remove_css_class("edit-on")
    if _ui["edit_icon"] is not None:
        _ui["edit_icon"].queue_draw()
    win.queue_resize()


def _refresh_loop_btn():
    loop_btn = _ui["loop_btn"]
    active = _ui["loop_open"] or _ui["loop_range"] is not None
    if loop_btn is not None:
        if active:
            loop_btn.add_css_class("loop-on")
        else:
            loop_btn.remove_css_class("loop-on")
    if _ui["loop_icon"] is not None:
        _ui["loop_icon"].queue_draw()


def _set_loop_open(open_state):
    open_state = bool(open_state)
    if open_state:
        _set_vol_open(False)
        if _ui["songs_open"]:
            _set_songs_open(False)
        if _ui["edit_open"]:
            _set_edit_open(False)
        _ui["loop_open"] = True
        _update_loop_entries()
        _rebuild_loop_rows()
        if _ui["loop_range"] is None:
            player.set_file_loop(True)
    else:
        _stop_nudge_repeat()
        _ui["loop_open"] = False
        if isinstance(win.get_focus(), Gtk.Editable):
            win.set_focus(None)
        _ui["loop_start_idx"] = None
        _ui["loop_end_idx"] = None
        _ui["loop_range"] = None
        player.clear_ab_loop(keep_file_loop=False)
        _update_loop_entries()
        _refresh_player_widgets()
    drawer = _ui["loop_drawer"]
    if drawer is not None:
        drawer.set_visible(open_state)
    _refresh_loop_btn()
    _update_window_geometry()


def _refresh_tabs_btn():
    btn = _ui["tabs_btn"]
    if btn is not None:
        if _ui["tabs_open"]:
            btn.add_css_class("tabs-on")
        else:
            btn.remove_css_class("tabs-on")
    if _ui["tabs_icon"] is not None:
        _ui["tabs_icon"].queue_draw()


def _set_tabs_open(open_state):
    open_state = bool(open_state)
    if open_state:
        _set_vol_open(False)
        if _ui["songs_open"]:
            _set_songs_open(False)
        if _ui["edit_open"]:
            _set_edit_open(False)
        _ui["tabs_open"] = True
        _load_song_tabs_state(force_reload=False)
        _refresh_tabs_widgets()
        playing, mpv_pos, _dur, _mode, mpv_mono = player.snapshot()
        live_pos = (mpv_pos + max(0.0, min(0.25, time.monotonic() - mpv_mono))) if (playing and mpv_mono > 0.0) else mpv_pos
        _snap_tab_clock(live_pos)
        _refresh_tab_canvas_pos(interpolated=playing)
        _ensure_tab_anim_timer()
    else:
        _stop_nudge_repeat()
        _stop_tab_anim()
        if _ui["tab_canvas"] is not None:
            _ui["tab_canvas"]._cancel_scroll_anim()
        _ui["tabs_open"] = False
        _ui["tabs_settings_open"] = False
        _ui["tab_parts_open"] = False
        if _ui["tab_settings_box"] is not None:
            _ui["tab_settings_box"].set_visible(False)
        if _ui["tab_parts_box"] is not None:
            _ui["tab_parts_box"].set_visible(False)
        if isinstance(win.get_focus(), Gtk.Editable):
            if _is_descendant(win.get_focus(), _ui["tabs_drawer"]):
                win.set_focus(None)
    drawer = _ui["tabs_drawer"]
    if drawer is not None:
        drawer.set_visible(open_state)
    _refresh_tabs_btn()
    _update_window_geometry()


def _set_visible(visible):
    if not visible:
        if not win.get_visible():
            return
        _stop_nudge_repeat()
        _stop_tab_anim()
        if _ui["tab_canvas"] is not None:
            _ui["tab_canvas"]._cancel_scroll_anim()
        _set_vol_open(False)
        _set_songs_open(False)
        _set_app_settings_open(False)
        _set_edit_open(False)
        _set_kbd_focus(False)
    win.set_visible(visible)
    if visible and _ui["tabs_open"] and _ui["cur_playing"]:
        _ensure_tab_anim_timer()


def rounded_rect(cr, x, y, w, h, r):
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _draw_play_icon(_area, cr, w, h):
    if _ui["cur_playing"]:
        cr.set_source_rgba(0.08, 0.08, 0.08, 1.0)
        bw, bh, gap, r = 3.6, 11.4, 3.2, 1.0
        x0 = (w - (2.0 * bw + gap)) / 2.0
        y0 = (h - bh) / 2.0
        rounded_rect(cr, x0, y0, bw, bh, r)
        cr.fill()
        rounded_rect(cr, x0 + bw + gap, y0, bw, bh, r)
        cr.fill()
    else:
        cr.set_source_rgba(0.69, 0.69, 0.69, 1.0)
        tw, th = 9.6, 11.4
        cy = h / 2.0
        x0 = w / 2.0 - tw * 0.43
        cr.move_to(x0, cy - th / 2.0)
        cr.line_to(x0 + tw, cy)
        cr.line_to(x0, cy + th / 2.0)
        cr.close_path()
        cr.fill_preserve()
        cr.set_line_join(1)
        cr.set_line_width(0.8)
        cr.stroke()


def _make_step_draw_func(direction):
    def _draw(_area, cr, w, h):
        cr.set_source_rgba(0.69, 0.69, 0.69, 1.0)
        bw, bh, gap, tw, th = 2.2, 9.6, 1.4, 7.2, 9.6
        total_w = bw + gap + tw
        x0 = (w - total_w) / 2.0
        cy = h / 2.0
        cr.set_line_join(1)
        cr.set_line_width(0.7)
        if direction < 0:
            rounded_rect(cr, x0, cy - bh / 2.0, bw, bh, 0.8)
            cr.fill()
            cr.move_to(x0 + bw + gap, cy)
            cr.line_to(x0 + total_w, cy - th / 2.0)
            cr.line_to(x0 + total_w, cy + th / 2.0)
            cr.close_path()
            cr.fill_preserve()
            cr.stroke()
        else:
            cr.move_to(x0, cy - th / 2.0)
            cr.line_to(x0 + tw, cy)
            cr.line_to(x0, cy + th / 2.0)
            cr.close_path()
            cr.fill_preserve()
            cr.stroke()
            rounded_rect(cr, x0 + tw + gap, cy - bh / 2.0, bw, bh, 0.8)
            cr.fill()
    return _draw


def _make_seek_draw_func(direction):
    def _draw(_area, cr, w, h):
        cr.set_source_rgba(0.69, 0.69, 0.69, 1.0)
        tw, th, gap = 6.2, 9.2, 0.4
        total_w = 2.0 * tw + gap
        x0 = (w - total_w) / 2.0
        cy = h / 2.0
        cr.set_line_join(1)
        cr.set_line_width(0.7)
        for i in range(2):
            tx = x0 + i * (tw + gap)
            if direction < 0:
                cr.move_to(tx, cy)
                cr.line_to(tx + tw, cy - th / 2.0)
                cr.line_to(tx + tw, cy + th / 2.0)
            else:
                cr.move_to(tx, cy - th / 2.0)
                cr.line_to(tx + tw, cy)
                cr.line_to(tx, cy + th / 2.0)
            cr.close_path()
            cr.fill_preserve()
            cr.stroke()
    return _draw


def _draw_vol_icon(_area, cr, w, h):
    muted = player._muted or player._volume <= 0.5
    col = (0.08, 0.08, 0.08, 1.0) if _ui["vol_open"] else (0.69, 0.69, 0.69, 1.0)
    cy = h / 2.0
    ox = (w - 16.0) / 2.0
    cr.set_source_rgba(*col)
    cr.set_line_cap(1)
    cr.set_line_join(1)
    cr.move_to(ox + 1.5, cy - 2.4)
    cr.line_to(ox + 4.3, cy - 2.4)
    cr.line_to(ox + 7.8, cy - 5.4)
    cr.line_to(ox + 7.8, cy + 5.4)
    cr.line_to(ox + 4.3, cy + 2.4)
    cr.line_to(ox + 1.5, cy + 2.4)
    cr.close_path()
    cr.fill()
    cr.set_line_width(1.5)
    if muted:
        cr.move_to(ox + 10.6, cy - 2.5)
        cr.line_to(ox + 14.8, cy + 2.5)
        cr.move_to(ox + 14.8, cy - 2.5)
        cr.line_to(ox + 10.6, cy + 2.5)
        cr.stroke()
    else:
        span = math.radians(42.0)
        cr.new_sub_path()
        cr.arc(ox + 7.8, cy, 3.2, -span, span)
        cr.stroke()
        cr.new_sub_path()
        cr.arc(ox + 7.8, cy, 5.6, -span, span)
        cr.stroke()


def _draw_auto_icon(_area, cr, w, h):
    on = bool(_ui["auto_switch"])
    col = (0.08, 0.08, 0.08, 1.0) if on else (0.69, 0.69, 0.69, 1.0)
    ox = (w - 18.0) / 2.0
    oy = (h - 16.0) / 2.0
    cr.set_source_rgba(*col)
    cr.set_line_join(1)
    cr.set_line_width(0.7)
    cr.move_to(ox + 10.4, oy + 1.3)
    cr.line_to(ox + 4.1, oy + 9.0)
    cr.line_to(ox + 8.6, oy + 9.0)
    cr.line_to(ox + 7.5, oy + 14.7)
    cr.line_to(ox + 13.9, oy + 7.0)
    cr.line_to(ox + 9.4, oy + 7.0)
    cr.close_path()
    cr.fill_preserve()
    cr.stroke()


def _draw_edit_icon(_area, cr, w, h):
    col = (0.08, 0.08, 0.08, 1.0) if _ui["edit_open"] else (0.69, 0.69, 0.69, 1.0)
    cr.save()
    cr.translate(w / 2.0, h / 2.0)
    cr.rotate(-math.pi / 4.0)
    cr.set_source_rgba(*col)
    cr.set_line_cap(1)
    cr.set_line_join(1)
    rounded_rect(cr, -3.4, -1.9, 8.6, 3.8, 0.8)
    cr.fill()
    cr.move_to(-3.8, -1.8)
    cr.line_to(-6.6, 0.0)
    cr.line_to(-3.8, 1.8)
    cr.close_path()
    cr.fill()
    cr.restore()


def _draw_loop_icon(_area, cr, w, h):
    active = _ui["loop_open"] or _ui["loop_range"] is not None
    col = (0.08, 0.08, 0.08, 1.0) if active else (0.69, 0.69, 0.69, 1.0)
    cx, cy = w / 2.0, h / 2.0
    r = 5.2
    cr.set_source_rgba(*col)
    cr.set_line_width(1.6)
    cr.set_line_cap(1)
    cr.set_line_join(1)
    arcs = (
        (-math.radians(150.0), -math.radians(25.0)),
        (math.radians(30.0), math.radians(155.0)),
    )
    for a0, a1 in arcs:
        cr.new_sub_path()
        cr.arc(cx, cy, r, a0, a1)
        cr.stroke()
        tx = cx + r * math.cos(a1)
        ty = cy + r * math.sin(a1)
        dir_x = -math.sin(a1)
        dir_y = math.cos(a1)
        out_x = math.cos(a1)
        out_y = math.sin(a1)
        head = 3.0
        wing = 2.4
        cr.move_to(tx + dir_x * head * 0.55, ty + dir_y * head * 0.55)
        cr.line_to(tx - dir_x * head * 0.85 + out_x * wing, ty - dir_y * head * 0.85 + out_y * wing)
        cr.line_to(tx - dir_x * head * 0.85 - out_x * wing, ty - dir_y * head * 0.85 - out_y * wing)
        cr.close_path()
        cr.fill()


def _draw_tabs_icon(_area, cr, w, h):
    col = (0.08, 0.08, 0.08, 1.0) if _ui["tabs_open"] else (0.69, 0.69, 0.69, 1.0)
    ox = (w - 16.0) / 2.0
    oy = (h - 12.0) / 2.0
    cr.set_source_rgba(*col)
    cr.set_line_width(1.3)
    cr.set_line_cap(1)
    ys = [oy + i * 3.8 for i in range(4)]
    for y in ys:
        cr.move_to(ox + 0.5, y)
        cr.line_to(ox + 15.5, y)
    cr.stroke()
    for dx, line_idx in ((3.6, 1), (8.2, 0), (12.6, 2)):
        cr.arc(ox + dx, ys[line_idx], 2.05, 0, 2.0 * math.pi)
        cr.fill()


def _draw_mix_glyph(cr, w, h, kind, col):
    cx, cy = w / 2.0, h / 2.0
    cr.save()
    cr.set_source_rgba(*col)
    cr.set_line_cap(1)
    cr.set_line_join(1)
    if kind == "full":
        # F2: Vinyl record disc with punched-out grooves & spindle hole
        cr.push_group()
        cr.set_source_rgba(*col)
        cr.arc(cx, cy, 7.5, 0, 2.0 * math.pi)
        cr.fill()
        cr.set_operator(cairo.OPERATOR_DEST_OUT)
        cr.set_line_cap(1)
        cr.set_line_width(1.05)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.65)
        cr.arc(cx, cy, 5.4, math.radians(205), math.radians(265))
        cr.stroke()
        cr.arc(cx, cy, 5.4, math.radians(25), math.radians(85))
        cr.stroke()
        cr.set_source_rgba(0.0, 0.0, 0.0, 1.0)
        cr.arc(cx, cy, 2.1, 0, 2.0 * math.pi)
        cr.fill()
        cr.pop_group_to_source()
        cr.paint()
    elif kind == "bass":
        # B1: Fender 4-in-line bass headstock (4 big knobs)
        cr.translate(cx - 12.0, cy - 9.0)
        cr.move_to(10.4, 16.9)
        cr.line_to(10.4, 9.5)
        cr.curve_to(10.4, 6.2, 9.4, 4.2, 10.6, 2.1)
        cr.curve_to(11.4, 0.8, 14.3, 0.9, 15.1, 2.4)
        cr.curve_to(15.9, 4.0, 15.4, 6.0, 16.2, 8.2)
        cr.curve_to(17.0, 10.3, 15.3, 12.6, 14.6, 14.4)
        cr.line_to(14.4, 16.9)
        cr.close_path()
        cr.fill()
        cr.set_line_width(1.35)
        for py in (3.1, 6.7, 10.3, 13.9):
            cr.move_to(7.8, py)
            cr.line_to(10.8, py)
            cr.stroke()
            cr.arc(6.5, py, 1.95, 0, 2.0 * math.pi)
            cr.fill()
    elif kind == "guitar":
        # G2: Classic 3+3 open-book guitar headstock (6 compact knobs)
        cr.translate(cx - 12.0, cy - 9.0)
        cr.move_to(9.6, 17.0)
        cr.line_to(8.5, 11.8)
        cr.line_to(7.9, 2.9)
        cr.curve_to(9.3, 1.9, 10.67, 1.77, 12.0, 2.5)
        cr.curve_to(13.33, 1.77, 14.7, 1.9, 16.1, 2.9)
        cr.line_to(15.5, 11.8)
        cr.line_to(14.4, 17.0)
        cr.close_path()
        cr.fill()
        cr.set_line_width(1.05)
        for py in (4.4, 8.2, 12.0):
            cr.move_to(6.4, py)
            cr.line_to(8.8, py)
            cr.stroke()
            cr.arc(5.4, py, 1.28, 0, 2.0 * math.pi)
            cr.fill()
            cr.move_to(15.2, py)
            cr.line_to(17.6, py)
            cr.stroke()
            cr.arc(18.6, py, 1.28, 0, 2.0 * math.pi)
            cr.fill()
    elif kind == "vocals":
        # Studio condenser microphone
        rounded_rect(cr, cx - 2.7, cy - 7.1, 5.4, 8.6, 2.7)
        cr.fill()
        cr.set_line_width(1.55)
        cr.arc(cx, cy - 1.1, 4.7, 0.05, math.pi - 0.05)
        cr.stroke()
        cr.move_to(cx, cy + 3.6)
        cr.line_to(cx, cy + 6.5)
        cr.move_to(cx - 3.3, cy + 6.5)
        cr.line_to(cx + 3.3, cy + 6.5)
        cr.stroke()
    elif kind == "drums":
        # Solid-filled snare/tom shell + crisp top rim + crossed drumsticks
        cr.set_line_width(1.6)
        cr.move_to(cx - 6.1, cy - 7.1)
        cr.line_to(cx + 4.1, cy - 2.0)
        cr.move_to(cx + 6.1, cy - 7.1)
        cr.line_to(cx - 4.1, cy - 2.0)
        cr.stroke()
        # Top drumhead rim
        cr.save()
        cr.translate(cx, cy - 0.6)
        cr.scale(6.6, 1.9)
        cr.arc(0, 0, 1.0, 0, 2.0 * math.pi)
        cr.restore()
        cr.set_line_width(1.55)
        cr.stroke()
        # Solid filled drum shell below the front rim
        cr.new_path()
        cr.save()
        cr.translate(cx, cy - 0.6)
        cr.scale(6.6, 1.9)
        cr.arc_negative(0, 0, 1.0, math.pi, 0.0)
        cr.restore()
        cr.save()
        cr.translate(cx, cy + 4.8)
        cr.scale(6.6, 2.2)
        cr.arc(0, 0, 1.0, 0.0, math.pi)
        cr.restore()
        cr.close_path()
        cr.fill()
    cr.restore()


def _make_mix_icon_draw_func(m_key):
    crossed = m_key.startswith("no_")
    kind = m_key.removeprefix("no_")

    def _draw(_area, cr, w, h):
        active = _ui["cur_mode"] == m_key
        btn = _ui["mode_btns"].get(m_key)
        enabled = btn is None or btn.get_sensitive()
        if active:
            col = (0.08, 0.08, 0.08, 1.0)
            knockout = (0.918, 0.620, 0.141, 1.0)
            slash_col = (0.08, 0.08, 0.08, 1.0)
        elif enabled:
            col = (0.69, 0.69, 0.69, 1.0)
            knockout = (0.086, 0.086, 0.086, 1.0)
            slash_col = (0.80, 0.80, 0.80, 1.0)
        else:
            col = (0.33, 0.33, 0.33, 1.0)
            knockout = (0.086, 0.086, 0.086, 1.0)
            slash_col = (0.33, 0.33, 0.33, 1.0)

        glyph_col = (col[0], col[1], col[2], col[3] * (0.55 if crossed else 1.0))
        _draw_mix_glyph(cr, w, h, kind, glyph_col)

        if crossed:
            cx, cy = w / 2.0, h / 2.0
            cr.set_line_cap(1)
            cr.set_source_rgba(*knockout)
            cr.set_line_width(3.8)
            cr.move_to(cx - 8.2, cy - 6.2)
            cr.line_to(cx + 8.2, cy + 6.2)
            cr.stroke()
            cr.set_source_rgba(*slash_col)
            cr.set_line_width(1.9)
            cr.move_to(cx - 8.2, cy - 6.2)
            cr.line_to(cx + 8.2, cy + 6.2)
            cr.stroke()

    return _draw


def _draw_follow_icon(_area, cr, w, h):
    tc = _ui["tab_canvas"]
    detached = tc is not None and not tc.get_auto_follow()
    col = (0.08, 0.08, 0.08, 1.0) if detached else (0.69, 0.69, 0.69, 1.0)
    cx, cy = w / 2.0, h / 2.0
    cr.set_source_rgba(*col)
    cr.set_line_width(1.5)
    cr.arc(cx, cy, 4.5, 0, 2.0 * math.pi)
    cr.stroke()
    cr.arc(cx, cy, 1.6, 0, 2.0 * math.pi)
    cr.fill()
    cr.set_line_cap(1)
    for dx, dy in ((0, -6.5), (0, 6.5), (-6.5, 0), (6.5, 0)):
        cr.move_to(cx + dx * 0.65, cy + dy * 0.65)
        cr.line_to(cx + dx, cy + dy)
    cr.stroke()


def _make_extlink_draw_func(get_btn):
    def _draw(_area, cr, w, h):
        btn = get_btn()
        enabled = btn is not None and btn.get_sensitive()
        col = (0.69, 0.69, 0.69, 1.0) if enabled else (0.35, 0.35, 0.35, 1.0)
        cx, cy = w / 2.0, h / 2.0
        cr.set_source_rgba(*col)
        cr.set_line_width(1.5)
        cr.set_line_cap(1)
        cr.set_line_join(1)
        cr.move_to(cx - 0.5, cy - 4.5)
        cr.line_to(cx - 5.0, cy - 4.5)
        cr.line_to(cx - 5.0, cy + 4.8)
        cr.line_to(cx + 4.3, cy + 4.8)
        cr.line_to(cx + 4.3, cy + 0.5)
        cr.stroke()
        cr.move_to(cx + 0.6, cy - 4.5)
        cr.line_to(cx + 5.0, cy - 4.5)
        cr.line_to(cx + 5.0, cy - 0.1)
        cr.stroke()
        cr.move_to(cx - 1.0, cy + 1.0)
        cr.line_to(cx + 4.8, cy - 4.3)
        cr.stroke()
    return _draw


def _resume_tab_follow():
    tc = _ui["tab_canvas"]
    if tc is not None:
        tc.set_auto_follow(True)
        _refresh_tab_follow_btn()


def _draw_gear_icon_state(cr, w, h, active):
    col = (0.08, 0.08, 0.08, 1.0) if active else (0.69, 0.69, 0.69, 1.0)
    cx, cy = w / 2.0, h / 2.0
    cr.set_source_rgba(*col)
    cr.set_line_width(1.5)
    cr.arc(cx, cy, 3.6, 0, 2.0 * math.pi)
    cr.stroke()
    cr.set_line_cap(1)
    cr.set_line_width(1.8)
    for i in range(6):
        ang = i * (math.pi / 3.0)
        cr.move_to(cx + math.cos(ang) * 4.4, cy + math.sin(ang) * 4.4)
        cr.line_to(cx + math.cos(ang) * 6.0, cy + math.sin(ang) * 6.0)
    cr.stroke()


def _draw_gear_icon(_area, cr, w, h):
    _draw_gear_icon_state(cr, w, h, _ui["tabs_settings_open"])


def _set_tab_status(msg=""):
    lbl = _ui["tab_status_lbl"]
    if lbl is None:
        return
    lbl.set_text(str(msg or ""))
    lbl.set_visible(bool(msg))


def _recompute_tab_slots():
    song = _ui["song"]
    score = _ui["tab_score"]
    if not song or score is None:
        _ui["tab_slots"] = []
        _ui["tab_view_sig"] = None
        return
    tcfg = get_song_tabs_cfg(song[0])
    p_idx = max(0, min(len(score.parts) - 1, _ui["tab_part_idx"])) if score.parts else 0
    _ui["tab_part_idx"] = p_idx
    anchors = tcfg.get("sync_anchors") or ()
    offset = float(tcfg.get("offset") or 0.0)
    unroll = bool(tcfg.get("unroll_repeats", False))
    sig = (
        _ui["tab_score_key"],
        p_idx,
        offset,
        unroll,
        tuple((a["bar"], a["pass"], a["time"]) for a in anchors),
    )
    tc = _ui["tab_canvas"]
    if _ui["tab_view_sig"] == sig and _ui["tab_slots"]:
        if tc is not None:
            tc.set_state(_ui["cur_pos"], _ui["loop_range"])
        return
    slots = gp_parser.compute_slot_timings(
        _ui["tab_base_slots"],
        sync_anchors=anchors,
        offset=offset,
    )
    _ui["tab_slots"] = slots
    _ui["tab_view_sig"] = sig
    if tc is not None and score.parts:
        tc.set_data(score.parts[p_idx], slots, unroll=unroll)
        tc.set_state(_ui["cur_pos"], _ui["loop_range"])


def _load_song_tabs_state(force_reload=False):
    song = _ui["song"]
    if not song:
        _ui["tab_score"] = None
        _ui["tab_score_key"] = None
        _ui["tab_base_slots"] = []
        _ui["tab_slots"] = []
        return
    slug = song[0]
    tcfg = get_song_tabs_cfg(slug)
    rel = tcfg.get("file") or ""
    if not rel:
        _ui["tab_score"] = None
        _ui["tab_score_key"] = None
        _ui["tab_base_slots"] = []
        _ui["tab_slots"] = []
        _set_tab_status("")
        return
    tab_path = (songs_dir / rel).resolve()
    key = (slug, str(tab_path), _mtime(tab_path))
    if not force_reload and _ui["tab_score_key"] == key and _ui["tab_score"] is not None:
        _recompute_tab_slots()
        return
    if not tab_path.is_file():
        _ui["tab_score"] = None
        _ui["tab_score_key"] = key
        _ui["tab_base_slots"] = []
        _ui["tab_slots"] = []
        _set_tab_status(f"Missing local tab file: {rel}")
        return
    try:
        score = gp_parser.parse_tab_file(tab_path)
    except Exception as exc:
        _ui["tab_score"] = None
        _ui["tab_score_key"] = key
        _ui["tab_base_slots"] = []
        _ui["tab_slots"] = []
        _set_tab_status(f"Failed to read tab: {exc}")
        return
    _ui["tab_score"] = score
    _ui["tab_score_key"] = key
    _ui["tab_base_slots"] = gp_parser.build_playback_slots(score)
    pref_part = get_preset_tab_part(_ui["preset_uuid"])
    if pref_part is None:
        pref_part = tcfg.get("default_part")
    if pref_part is None and score.parts:
        bass_idx = next((p.index for p in score.parts if "bass" in p.name.lower()), 0)
        pref_part = bass_idx
    _ui["tab_part_idx"] = max(0, min(len(score.parts) - 1, int(pref_part or 0))) if score.parts else 0
    _set_tab_status("")
    _recompute_tab_slots()


def _refresh_tab_follow_btn():
    btn = _ui["tab_follow_btn"]
    tc = _ui["tab_canvas"]
    detached = tc is not None and not tc.get_auto_follow()
    if btn is not None:
        if detached:
            btn.add_css_class("tab-icon-on")
        else:
            btn.remove_css_class("tab-icon-on")
    if _ui["tab_follow_icon"] is not None:
        _ui["tab_follow_icon"].queue_draw()


def _select_tab_part(idx):
    score = _ui["tab_score"]
    if score is None or idx < 0 or idx >= len(score.parts):
        return
    _ui["tab_part_idx"] = int(idx)
    _ui["tab_parts_open"] = False
    save_preset_tab_part(_ui["preset_uuid"], int(idx))
    if _ui["song"]:
        tcfg = get_song_tabs_cfg(_ui["song"][0])
        tcfg["default_part"] = int(idx)
        save_song_tabs(_ui["song"][0], tcfg)
    _recompute_tab_slots()
    _refresh_tabs_widgets()


def _rebuild_tab_parts():
    box = _ui["tab_parts_list"]
    score = _ui["tab_score"]
    if box is None:
        return
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt
    if score is None or not score.parts:
        return
    active_idx = _ui["tab_part_idx"]
    for p in score.parts:
        btn = Gtk.Button()
        btn.add_css_class("tab-part-item")
        if p.index == active_idx:
            btn.add_css_class("tab-part-active")
        btn.set_focusable(False)
        btn.set_focus_on_click(False)
        row = Gtk.Box(spacing=8)
        name_lbl = Gtk.Label(label=f"{p.index + 1}. {p.name}", xalign=0, hexpand=True)
        row.append(name_lbl)
        if p.is_percussion:
            meta_txt = "Drums"
        elif p.is_fretted and p.tuning_labels:
            meta_txt = gp_parser.format_tuning_short(p.tuning_labels)
        else:
            meta_txt = "Notes"
        meta_lbl = Gtk.Label(label=meta_txt, xalign=1)
        meta_lbl.add_css_class("tab-part-meta")
        row.append(meta_lbl)
        btn.set_child(row)
        btn.connect("clicked", lambda _b, pi=p.index: _select_tab_part(pi))
        box.append(btn)


def _refresh_tabs_widgets():
    song = _ui["song"]
    if not song:
        return
    tcfg = get_song_tabs_cfg(song[0])
    score = _ui["tab_score"]
    loaded = score is not None and bool(score.parts)
    if _ui["tab_setup_box"] is not None:
        _ui["tab_setup_box"].set_visible(not loaded)
    if _ui["tab_loaded_box"] is not None:
        _ui["tab_loaded_box"].set_visible(loaded)

    url = tcfg.get("songsterr_url") or ""
    focus = win.get_focus()
    for ent in (_ui["tab_url_entry"], _ui["tab_url_setup_entry"]):
        if ent is not None and not _is_descendant(focus, ent):
            ent.set_text(url)
    for btn in (_ui["tab_open_url_btn"], _ui["tab_setup_open_btn"]):
        if btn is not None:
            btn.set_sensitive(bool(url))
            child = btn.get_child()
            if child is not None:
                child.queue_draw()

    pbtn = _ui["tab_part_btn"]
    if pbtn is not None:
        if loaded:
            cur_p = score.parts[max(0, min(len(score.parts) - 1, _ui["tab_part_idx"]))]
            arrow = "▴" if _ui["tab_parts_open"] else "▾"
            pbtn.set_label(f"{cur_p.index + 1}. {cur_p.name} {arrow}")
        if _ui["tab_parts_open"]:
            pbtn.add_css_class("tab-on")
        else:
            pbtn.remove_css_class("tab-on")
    if _ui["tab_parts_box"] is not None:
        show_parts = loaded and _ui["tab_parts_open"]
        _ui["tab_parts_box"].set_visible(show_parts)
        if show_parts:
            _rebuild_tab_parts()

    ub = _ui["tab_unroll_btn"]
    if ub is not None:
        if tcfg.get("unroll_repeats"):
            ub.add_css_class("tab-on")
        else:
            ub.remove_css_class("tab-on")

    off_ent = _ui["tab_offset_entry"]
    if off_ent is not None and not _is_descendant(focus, off_ent):
        off_ent.set_text(fmt_offset(tcfg.get("offset") or 0.0))

    sb = _ui["tab_settings_btn"]
    if sb is not None:
        if _ui["tabs_settings_open"]:
            sb.add_css_class("tab-icon-on")
        else:
            sb.remove_css_class("tab-icon-on")
    if _ui["tab_settings_icon"] is not None:
        _ui["tab_settings_icon"].queue_draw()
    if _ui["tab_settings_box"] is not None:
        _ui["tab_settings_box"].set_visible(loaded and _ui["tabs_settings_open"])

    _refresh_tab_follow_btn()
    _rebuild_tab_anchors()


def _commit_tab_url(text):
    song = _ui["song"]
    if not song:
        return
    slug = song[0]
    tcfg = get_song_tabs_cfg(slug)
    cleaned = str(text or "").strip()
    if cleaned == (tcfg.get("songsterr_url") or ""):
        return
    tcfg["songsterr_url"] = cleaned
    save_song_tabs(slug, tcfg)
    _refresh_tabs_widgets()


def _open_songsterr_url():
    song = _ui["song"]
    if not song:
        return
    url = (get_song_tabs_cfg(song[0]).get("songsterr_url") or "").strip()
    if not url:
        return
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    try:
        subprocess.Popen(
            ["xdg-open", url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _open_tab_file_dialog():
    song = _ui["song"]
    if not song:
        return
    slug = song[0]
    dialog = Gtk.FileDialog()
    dialog.set_title("Import Guitar Pro Tab")
    flt = Gtk.FileFilter()
    flt.set_name("Guitar Pro (*.gp, *.gpx, *.gp5, *.gp4, *.gp3)")
    for pat in ("*.gp", "*.gpx", "*.gp5", "*.gp4", "*.gp3", "*.GP", "*.GPX", "*.GP5", "*.GP4", "*.GP3"):
        flt.add_pattern(pat)
    store = Gio.ListStore.new(Gtk.FileFilter)
    store.append(flt)
    dialog.set_filters(store)
    dialog.set_default_filter(flt)

    _set_kbd_focus(False)
    Layer.set_layer(win, Layer.Layer.BOTTOM)

    def _on_done(dlg, res):
        Layer.set_layer(win, Layer.Layer.OVERLAY)
        try:
            gfile = dlg.open_finish(res)
        except Exception:
            return
        if gfile is None:
            return
        src_path = gfile.get_path()
        if not src_path:
            return
        src = Path(src_path)
        try:
            rel_path = tab_store.import_tab_file(songs_dir, slug, src)
        except (gp_parser.TabParseError, OSError) as exc:
            _set_tab_status(f"Could not import tab: {exc}")
            return
        tcfg = get_song_tabs_cfg(slug)
        tcfg["file"] = rel_path
        save_song_tabs(slug, tcfg)
        _load_song_tabs_state(force_reload=True)
        _refresh_tabs_widgets()
        _refresh_tab_canvas_pos(interpolated=False)
        _ensure_tab_anim_timer()
        win.queue_resize()

    dialog.open(None, None, _on_done)


def _remove_tab_file():
    song = _ui["song"]
    if not song:
        return
    slug = song[0]
    tcfg = get_song_tabs_cfg(slug)
    rel = tcfg.get("file") or ""
    tab_store.remove_tab_file(songs_dir, rel)
    tcfg["file"] = ""
    save_song_tabs(slug, tcfg)
    _ui["tabs_settings_open"] = False
    _ui["tab_parts_open"] = False
    _ui["tab_score"] = None
    _ui["tab_score_key"] = None
    _ui["tab_view_sig"] = None
    _ui["tab_base_slots"] = []
    _ui["tab_slots"] = []
    _stop_tab_anim()
    _refresh_tabs_widgets()
    win.queue_resize()


def _toggle_tab_unroll():
    song = _ui["song"]
    if not song:
        return
    slug = song[0]
    tcfg = get_song_tabs_cfg(slug)
    tcfg["unroll_repeats"] = not bool(tcfg.get("unroll_repeats", False))
    save_song_tabs(slug, tcfg)
    _recompute_tab_slots()
    _refresh_tabs_widgets()


def _set_tab_offset(new_off):
    song = _ui["song"]
    if not song:
        return
    slug = song[0]
    tcfg = get_song_tabs_cfg(slug)
    tcfg["offset"] = round(max(-600.0, min(600.0, float(new_off))), 2)
    save_song_tabs(slug, tcfg)
    _recompute_tab_slots()
    off_ent = _ui["tab_offset_entry"]
    if off_ent is not None:
        off_ent.set_text(fmt_offset(tcfg["offset"]))
    _rebuild_tab_anchors()


def _nudge_tab_offset(delta):
    song = _ui["song"]
    if not song:
        return
    if isinstance(win.get_focus(), Gtk.Editable):
        win.set_focus(None)
    cur = float(get_song_tabs_cfg(song[0]).get("offset") or 0.0)
    _set_tab_offset(cur + delta)


def _add_tab_anchor():
    song = _ui["song"]
    if not song or not _ui["tab_slots"]:
        return
    slug = song[0]
    tc = _ui["tab_canvas"]
    slot = tc.get_active_slot() if tc is not None else None
    if slot is None:
        idx, _ = gp_parser.locate_time(_ui["tab_slots"], _ui["cur_pos"])
        slot = _ui["tab_slots"][idx]
    tcfg = get_song_tabs_cfg(slug)
    off = float(tcfg.get("offset") or 0.0)
    base_time = round(float(_ui["cur_pos"]) - off, 2)
    anchors = list(tcfg.get("sync_anchors") or [])
    anchors = [a for a in anchors if not (a["bar"] == slot.bar_number and a["pass"] == slot.pass_num)]
    anchors.append({"bar": slot.bar_number, "pass": slot.pass_num, "time": base_time})
    anchors.sort(key=lambda a: (a["bar"], a["pass"]))
    tcfg["sync_anchors"] = anchors
    save_song_tabs(slug, tcfg)
    _recompute_tab_slots()
    _rebuild_tab_anchors()


def _set_tab_anchor_time(idx, eff_time):
    song = _ui["song"]
    if not song:
        return
    slug = song[0]
    tcfg = get_song_tabs_cfg(slug)
    anchors = list(tcfg.get("sync_anchors") or [])
    if idx < 0 or idx >= len(anchors):
        return
    off = float(tcfg.get("offset") or 0.0)
    anchors[idx]["time"] = round(float(eff_time) - off, 2)
    tcfg["sync_anchors"] = anchors
    save_song_tabs(slug, tcfg)
    _recompute_tab_slots()


def _nudge_tab_anchor(idx, delta):
    song = _ui["song"]
    if not song:
        return
    if isinstance(win.get_focus(), Gtk.Editable):
        win.set_focus(None)
    tcfg = get_song_tabs_cfg(song[0])
    anchors = list(tcfg.get("sync_anchors") or [])
    if idx < 0 or idx >= len(anchors):
        return
    off = float(tcfg.get("offset") or 0.0)
    cur_eff = float(anchors[idx]["time"]) + off
    new_eff = round(max(0.0, cur_eff + delta), 2)
    _set_tab_anchor_time(idx, new_eff)
    _rebuild_tab_anchors()


def _delete_tab_anchor(idx):
    song = _ui["song"]
    if not song:
        return
    slug = song[0]
    tcfg = get_song_tabs_cfg(slug)
    anchors = list(tcfg.get("sync_anchors") or [])
    if idx < 0 or idx >= len(anchors):
        return
    anchors.pop(idx)
    tcfg["sync_anchors"] = anchors
    save_song_tabs(slug, tcfg)
    _recompute_tab_slots()
    _rebuild_tab_anchors()


def _rebuild_tab_anchors():
    box = _ui["tab_anchors_box"]
    song = _ui["song"]
    if box is None or not song:
        return
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt
    tcfg = get_song_tabs_cfg(song[0])
    anchors = tcfg.get("sync_anchors") or []
    off = float(tcfg.get("offset") or 0.0)
    if not anchors:
        lbl = Gtk.Label(label="No sync anchors yet", xalign=0.5)
        lbl.add_css_class("edit-empty")
        box.append(lbl)
        return
    for idx, a in enumerate(anchors):
        row = Gtk.Box(spacing=4)
        row.set_valign(Gtk.Align.CENTER)
        bar_txt = f"Bar {a['bar']}" + (f" ×{a['pass']}" if a.get("pass", 1) > 1 else "")
        blbl = Gtk.Label(label=bar_txt, xalign=0)
        blbl.add_css_class("tab-anchor-bar")
        blbl.set_size_request(62, -1)
        row.append(blbl)

        m_btn = Gtk.Button(label="−")
        m_btn.add_css_class("loop-nudge")
        m_btn.set_focusable(False)
        m_btn.set_focus_on_click(False)
        _attach_hold_repeat(
            m_btn,
            lambda i=idx: _nudge_tab_anchor(i, -TAB_NUDGE),
            active_check=lambda: _ui["tabs_open"] and _ui["tabs_settings_open"],
        )
        row.append(m_btn)

        eff = max(0.0, float(a["time"]) + off)
        ent = Gtk.Entry()
        ent.add_css_class("edit-time")
        ent.set_alignment(0.5)
        ent.set_width_chars(7)
        ent.set_hexpand(True)
        ent.set_text(fmt_time_cs(eff))

        def _commit_anchor(unfocus=False, i=idx, e=ent):
            if not _ui["song"] or not _ui["tabs_settings_open"]:
                return
            max_dur = _ui["cur_dur"] or _ui["song"][2]
            parsed = parse_time(e.get_text(), max_dur)
            if parsed is None:
                cur_cfg = get_song_tabs_cfg(_ui["song"][0])
                cur_a = cur_cfg.get("sync_anchors") or []
                if i < len(cur_a):
                    e.set_text(fmt_time_cs(max(0.0, cur_a[i]["time"] + float(cur_cfg.get("offset") or 0.0))))
                if unfocus:
                    win.set_focus(None)
                return
            e.set_text(fmt_time_cs(parsed))
            _set_tab_anchor_time(i, parsed)
            if unfocus:
                win.set_focus(None)

        ent.connect("activate", lambda _e, fn=_commit_anchor: fn(unfocus=True))
        ef = Gtk.EventControllerFocus()
        ef.connect("leave", lambda _c, fn=_commit_anchor: fn(unfocus=False))
        ent.add_controller(ef)
        row.append(ent)

        p_btn = Gtk.Button(label="+")
        p_btn.add_css_class("loop-nudge")
        p_btn.set_focusable(False)
        p_btn.set_focus_on_click(False)
        _attach_hold_repeat(
            p_btn,
            lambda i=idx: _nudge_tab_anchor(i, TAB_NUDGE),
            active_check=lambda: _ui["tabs_open"] and _ui["tabs_settings_open"],
        )
        row.append(p_btn)

        d_btn = Gtk.Button(label="×")
        d_btn.add_css_class("edit-del")
        d_btn.set_focusable(False)
        d_btn.set_focus_on_click(False)
        d_btn.connect("clicked", lambda _b, i=idx: _delete_tab_anchor(i))
        row.append(d_btn)
        box.append(row)


def _make_loop_mark_draw_func(kind):
    def _draw(_area, cr, w, h):
        cx, cy = w / 2.0, h / 2.0
        cr.set_line_cap(1)
        cr.set_line_join(1)
        if kind == "start":
            cr.set_source_rgba(0.08, 0.08, 0.08, 1.0)
            cr.set_line_width(2.0)
            cr.move_to(cx + 2.4, cy - 4.4)
            cr.line_to(cx - 1.8, cy - 4.4)
            cr.line_to(cx - 1.8, cy + 4.4)
            cr.line_to(cx + 2.4, cy + 4.4)
            cr.stroke()
        elif kind == "end":
            cr.set_source_rgba(0.08, 0.08, 0.08, 1.0)
            cr.set_line_width(2.0)
            cr.move_to(cx - 2.4, cy - 4.4)
            cr.line_to(cx + 1.8, cy - 4.4)
            cr.line_to(cx + 1.8, cy + 4.4)
            cr.line_to(cx - 2.4, cy + 4.4)
            cr.stroke()
        elif kind == "single":
            cr.set_source_rgba(0.08, 0.08, 0.08, 1.0)
            cr.set_line_width(2.0)
            cr.rectangle(cx - 4.2, cy - 4.2, 8.4, 8.4)
            cr.stroke()
        else:
            cr.set_source_rgba(0.43, 0.43, 0.43, 1.0)
            cr.set_line_width(1.4)
            cr.arc(cx, cy, 3.2, 0, 2 * math.pi)
            cr.stroke()
    return _draw


def _row_span(markers, idx, dur):
    start_t = float(markers[idx][0])
    end_t = float(markers[idx + 1][0]) if idx + 1 < len(markers) else float(dur)
    return (start_t, end_t)


def _next_loop_indices(start_idx, end_idx, clicked_idx):
    if start_idx is None:
        return (clicked_idx, None, "start")
    if end_idx is None:
        if clicked_idx == start_idx:
            return (start_idx, start_idx, "single")
        lo, hi = (start_idx, clicked_idx) if clicked_idx > start_idx else (clicked_idx, start_idx)
        return (lo, hi, "range")
    if start_idx == end_idx:
        if clicked_idx == start_idx:
            return (None, None, "clear")
        lo, hi = (start_idx, clicked_idx) if clicked_idx > start_idx else (clicked_idx, start_idx)
        return (lo, hi, "range")
    if clicked_idx == start_idx:
        return (None, None, "clear")
    if clicked_idx == end_idx:
        return (start_idx, None, "drop_end")
    if clicked_idx > start_idx:
        return (start_idx, clicked_idx, "range")
    return (clicked_idx, end_idx, "range")


def _on_toggle_loop_row(idx):
    song = _ui["song"]
    if not song:
        return
    if isinstance(win.get_focus(), Gtk.Editable):
        win.set_focus(None)
    markers = song[4]
    if idx < 0 or idx >= len(markers):
        return
    dur = float(_ui["cur_dur"] or song[2])
    old_s = _ui["loop_start_idx"]
    new_s, new_e, action = _next_loop_indices(old_s, _ui["loop_end_idx"], idx)
    if action == "clear":
        _reset_loop_full()
        return
    _ui["loop_start_idx"] = new_s
    _ui["loop_end_idx"] = new_e
    if action in ("start", "drop_end"):
        a = _row_span(markers, new_s, dur)[0]
        _apply_loop_range(a, dur, autoplay=_ui["cur_playing"], seek_to_start=(action == "start"))
    elif action == "single":
        a, b = _row_span(markers, new_s, dur)
        _apply_loop_range(a, b, autoplay=_ui["cur_playing"], seek_to_start=True)
    else:
        a = _row_span(markers, new_s, dur)[0]
        b = _row_span(markers, new_e, dur)[1]
        _apply_loop_range(a, b, autoplay=_ui["cur_playing"], seek_to_start=True)


def _is_full_range(a, b, dur):
    return a <= 0.02 and (dur <= 0.0 or b >= dur - 0.02)


def _current_loop_bounds():
    song = _ui["song"]
    dur = float(_ui["cur_dur"] or (song[2] if song else 0.0))
    if _ui["loop_range"] is not None:
        return _ui["loop_range"]
    return (0.0, dur)


def _update_loop_entries(force=False):
    a, b = _current_loop_bounds()
    ea = _ui["loop_a_entry"]
    eb = _ui["loop_b_entry"]
    focus = win.get_focus()
    if ea is not None and (force or not _is_descendant(focus, ea)):
        ea.set_text(fmt_time_cs(a))
    if eb is not None and (force or not _is_descendant(focus, eb)):
        eb.set_text(fmt_time_cs(b))


def _apply_loop_range(a, b, autoplay=False, seek_to_start=False, rebuild_rows=True):
    song = _ui["song"]
    if not song:
        return
    dur = float(_ui["cur_dur"] or song[2])
    a = float(a)
    b = float(b)
    if dur > 0.0:
        a = max(0.0, min(a, dur))
        b = max(0.0, min(b, dur))
    else:
        a = max(0.0, a)
        b = max(0.0, b)
    if b <= a + 0.1:
        return
    if _is_full_range(a, b, dur):
        _ui["loop_range"] = None
        player.clear_ab_loop(keep_file_loop=_ui["loop_open"])
        if seek_to_start:
            _ui["cur_pos"] = a
            player.seek(a)
    else:
        _ui["loop_range"] = (a, b)
        need_seek = seek_to_start or _ui["cur_pos"] < a - 0.1 or _ui["cur_pos"] >= b - 0.1
        if need_seek:
            _ui["cur_pos"] = a
        if autoplay:
            _ui["cur_playing"] = True
        player.set_ab_loop(a, b, autoplay=autoplay, seek=need_seek)
    _update_loop_entries(force=True)
    _refresh_loop_btn()
    _refresh_player_widgets()
    _maybe_auto_switch(force=True)
    if rebuild_rows and _ui["loop_open"]:
        _rebuild_loop_rows()


def _reset_loop_full():
    if isinstance(win.get_focus(), Gtk.Editable):
        win.set_focus(None)
    _ui["loop_start_idx"] = None
    _ui["loop_end_idx"] = None
    _ui["loop_range"] = None
    player.clear_ab_loop(keep_file_loop=_ui["loop_open"])
    _update_loop_entries(force=True)
    _refresh_loop_btn()
    _refresh_player_widgets()
    if _ui["loop_open"]:
        _rebuild_loop_rows()


def _set_loop_a(new_a):
    song = _ui["song"]
    if not song:
        return
    dur = float(_ui["cur_dur"] or song[2])
    markers = song[4]
    _cur_a, cur_b = _current_loop_bounds()
    new_a = max(0.0, min(float(new_a), dur)) if dur > 0.0 else max(0.0, float(new_a))
    if new_a >= cur_b - 0.1:
        nxt = next((float(m[0]) for m in markers if float(m[0]) > new_a + 0.1), dur)
        cur_b = nxt
    if new_a >= cur_b - 0.1:
        return
    _apply_loop_range(new_a, cur_b, autoplay=_ui["cur_playing"], seek_to_start=True)


def _set_loop_b(new_b):
    song = _ui["song"]
    if not song:
        return
    dur = float(_ui["cur_dur"] or song[2])
    markers = song[4]
    cur_a, _cur_b = _current_loop_bounds()
    new_b = max(0.0, min(float(new_b), dur)) if dur > 0.0 else max(0.0, float(new_b))
    if new_b <= cur_a + 0.1:
        prev = 0.0
        for m in markers:
            mt = float(m[0])
            if mt < new_b - 0.1:
                prev = mt
            else:
                break
        cur_a = prev
    if new_b <= cur_a + 0.1:
        return
    _apply_loop_range(cur_a, new_b, autoplay=_ui["cur_playing"], seek_to_start=False)


def _nudge_loop_a(delta):
    if not _ui["song"]:
        return
    if isinstance(win.get_focus(), Gtk.Editable):
        win.set_focus(None)
    cur_a, cur_b = _current_loop_bounds()
    new_a = round(max(0.0, min(cur_a + delta, max(0.0, cur_b - 0.1))), 2)
    if abs(new_a - cur_a) < 1e-6:
        return
    _apply_loop_range(
        new_a, cur_b,
        autoplay=_ui["cur_playing"],
        seek_to_start=True,
        rebuild_rows=(_ui["loop_start_idx"] is None),
    )


def _nudge_loop_b(delta):
    song = _ui["song"]
    if not song:
        return
    if isinstance(win.get_focus(), Gtk.Editable):
        win.set_focus(None)
    cur_a, cur_b = _current_loop_bounds()
    dur = float(_ui["cur_dur"] or song[2])
    max_b = dur if dur > 0.0 else cur_b + max(0.0, delta)
    new_b = round(max(cur_a + 0.1, min(cur_b + delta, max_b)), 2)
    if abs(new_b - cur_b) < 1e-6:
        return
    _apply_loop_range(
        cur_a, new_b,
        autoplay=_ui["cur_playing"],
        seek_to_start=False,
        rebuild_rows=(_ui["loop_start_idx"] is None),
    )


def _sync_loop_after_markers():
    song = _ui["song"]
    if not song:
        return
    dur = float(_ui["cur_dur"] or song[2])
    n = len(song[4])
    if _ui["loop_start_idx"] is not None and _ui["loop_start_idx"] >= n:
        _ui["loop_start_idx"] = None
        _ui["loop_end_idx"] = None
    elif _ui["loop_end_idx"] is not None and _ui["loop_end_idx"] >= n:
        _ui["loop_end_idx"] = None
    lr = _ui["loop_range"]
    if lr is not None and dur > 0.0:
        a = max(0.0, min(lr[0], dur))
        b = max(0.0, min(lr[1], dur))
        if b <= a + 0.1 or _is_full_range(a, b, dur):
            _ui["loop_range"] = None
            player.clear_ab_loop(keep_file_loop=_ui["loop_open"])
        elif abs(a - lr[0]) > 1e-3 or abs(b - lr[1]) > 1e-3:
            _ui["loop_range"] = (a, b)
            player.set_ab_loop(a, b, autoplay=False, seek=False)
    _update_loop_entries()
    _refresh_loop_btn()
    if _ui["loop_open"]:
        _rebuild_loop_rows()


def _rebuild_loop_rows():
    rows_box = _ui["loop_rows_box"]
    song = _ui["song"]
    if rows_box is None or not song:
        return False
    child = rows_box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        rows_box.remove(child)
        child = nxt

    markers = list(song[4])
    dur = float(_ui["cur_dur"] or song[2])
    if not markers:
        empty = Gtk.Label(label="No scenes in timeline", xalign=0.5, hexpand=True)
        empty.add_css_class("edit-empty")
        rows_box.append(empty)
        win.queue_resize()
        return False

    s_idx = _ui["loop_start_idx"]
    e_idx = _ui["loop_end_idx"]
    lr = _ui["loop_range"]
    sgs = _ui["loop_sgs"]

    for row_idx, (t, sc, _lbl) in enumerate(markers):
        row_start = float(t)
        row_end = float(markers[row_idx + 1][0]) if row_idx + 1 < len(markers) else dur
        if s_idx is not None and e_idx is not None:
            in_loop = s_idx <= row_idx <= e_idx
        elif s_idx is not None:
            in_loop = row_idx == s_idx
        else:
            in_loop = lr is not None and (row_end > lr[0] + 0.1 and row_start < lr[1] - 0.1)

        row_box = Gtk.Box(spacing=6)
        row_box.add_css_class("loop-row-box")
        row_box.set_valign(Gtk.Align.CENTER)
        if in_loop:
            row_box.add_css_class("in-loop")

        ord_lbl = Gtk.Label(label=f"{row_idx + 1}.", xalign=1)
        ord_lbl.add_css_class("edit-ord")
        ord_lbl.set_size_request(22, -1)
        if sgs is not None:
            sgs[0].add_widget(ord_lbl)
        row_box.append(ord_lbl)

        sc_lbl = Gtk.Label(label=str(sc), xalign=0.5)
        sc_lbl.add_css_class("loop-badge")
        sc_lbl.add_css_class(f"sc-on-{sc}")
        sc_lbl.set_size_request(22, -1)
        if sgs is not None:
            sgs[1].add_widget(sc_lbl)
        row_box.append(sc_lbl)

        rng_lbl = Gtk.Label(label=f"{fmt_time(row_start)} – {fmt_time(row_end)}", xalign=0.5, hexpand=True)
        rng_lbl.add_css_class("loop-range")
        row_box.append(rng_lbl)

        if s_idx is not None and s_idx == e_idx and row_idx == s_idx:
            kind = "single"
        elif row_idx == s_idx:
            kind = "start"
        elif row_idx == e_idx:
            kind = "end"
        else:
            kind = "none"

        sel_btn = Gtk.Button()
        sel_btn.add_css_class("loop-ab-btn")
        if kind != "none":
            sel_btn.add_css_class("ab-on")
        sel_btn.set_focusable(False)
        sel_btn.set_focus_on_click(False)
        if sgs is not None:
            sgs[2].add_widget(sel_btn)
        sel_icon = Gtk.DrawingArea()
        sel_icon.set_content_width(14)
        sel_icon.set_content_height(14)
        sel_icon.set_halign(Gtk.Align.CENTER)
        sel_icon.set_valign(Gtk.Align.CENTER)
        sel_icon.set_draw_func(_make_loop_mark_draw_func(kind))
        sel_btn.set_child(sel_icon)
        sel_btn.connect("clicked", lambda _b, i=row_idx: _on_toggle_loop_row(i))
        row_box.append(sel_btn)
        rows_box.append(row_box)

    win.queue_resize()
    return False


def _apply_markers(new_markers, rebuild_rows=True, focus_time=None):
    song = _ui["song"]
    if not song:
        return
    slug, title, dur, tracks, _old_markers = song
    tl_inst = _ui["timeline_inst"]
    saved = save_song_timeline(slug, new_markers, instrument=tl_inst)
    _ui["timelines"][tl_inst] = saved
    _ui["song"] = (slug, title, dur, tracks, saved)
    _ui["auto_last_key"] = None
    auto_btn = _ui["auto_btn"]
    if auto_btn is not None:
        auto_btn.set_visible(bool(saved))
    _sync_loop_after_markers()
    _refresh_player_widgets()
    if _ui["auto_switch"] and saved:
        _maybe_auto_switch(force=True)
    if rebuild_rows:
        _rebuild_edit_rows(focus_time=focus_time)


def _set_timeline_inst(inst, auto_preset=True):
    if inst not in song_store.TIMELINE_INST_KEYS:
        return
    if _ui["timeline_inst"] == inst:
        _refresh_player_widgets()
        return
    _ui["timeline_inst"] = inst
    song = _ui["song"]
    if song:
        slug, title, dur, tracks, _old = song
        markers = _ui["timelines"].get(inst, ())
        _ui["song"] = (slug, title, dur, tracks, markers)
        _ui["auto_last_key"] = None
        if _ui["auto_btn"] is not None:
            _ui["auto_btn"].set_visible(bool(markers))
        _sync_loop_after_markers()
        if _ui["edit_open"]:
            _rebuild_edit_rows()
        if _ui["loop_open"]:
            _rebuild_loop_rows()
        if _ui["auto_switch"] and markers:
            _maybe_auto_switch(force=True)
    if _ui["songs_open"]:
        _rebuild_songs_rows()
    _refresh_player_widgets()
    if auto_preset:
        _maybe_open_matching_preset(inst=inst)


def _set_mix_inst(inst):
    song = _ui["song"]
    if not song or inst not in song_store.MIX_INST_KEYS:
        return
    tracks_dict = dict(song[3])
    if not song_store.instrument_has_mix(inst, tracks_dict):
        return
    _ui["mix_inst"] = inst
    nxt_mode = song_store.resolve_mix_mode_for_instrument(_ui["cur_mode"], inst, tracks_dict)
    if nxt_mode != _ui["cur_mode"] and nxt_mode in tracks_dict:
        player.set_mode(nxt_mode)
        _ui["cur_mode"] = nxt_mode
    _refresh_player_widgets()


def _cycle_mix_inst(delta):
    song = _ui["song"]
    if not song:
        return
    tracks_dict = dict(song[3])
    avail = [i for i in song_store.MIX_INST_KEYS if song_store.instrument_has_mix(i, tracks_dict)]
    if len(avail) <= 1:
        return
    cur = _ui["mix_inst"]
    idx = avail.index(cur) if cur in avail else 0
    _set_mix_inst(avail[(idx + delta) % len(avail)])


def _rebuild_edit_rows(focus_time=None):
    rows_box = _ui["edit_rows_box"]
    song = _ui["song"]
    if rows_box is None or not song:
        return False
    child = rows_box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        rows_box.remove(child)
        child = nxt

    markers = list(song[4])
    if not markers:
        empty = Gtk.Label(label="No scene switches yet", xalign=0.5, hexpand=True)
        empty.add_css_class("edit-empty")
        rows_box.append(empty)
        win.queue_resize()
        return False

    sgs = _ui["edit_sgs"]
    focused_once = False
    for row_idx, (t, sc, lbl) in enumerate(markers):
        row = Gtk.Box(spacing=5)
        row.set_valign(Gtk.Align.CENTER)
        row_state = {"t": t, "sc": sc, "lbl": lbl}

        ord_lbl = Gtk.Label(label=f"{row_idx + 1}.", xalign=1)
        ord_lbl.add_css_class("edit-ord")
        ord_lbl.set_size_request(20, -1)
        if sgs is not None:
            sgs[0].add_widget(ord_lbl)
        row.append(ord_lbl)

        sc_group = Gtk.Box(spacing=2)
        sc_group.add_css_class("edit-scene-group")
        if sgs is not None:
            sgs[1].add_widget(sc_group)
        sc_btns = {}
        for s in (1, 2, 3, 4):
            sb = Gtk.Button(label=str(s))
            sb.add_css_class("edit-sc")
            if s == sc:
                sb.add_css_class(f"sc-on-{s}")
            sb.set_focusable(False)
            sb.set_focus_on_click(False)

            def _on_pick_scene(_b, new_sc=s, idx=row_idx, rs=row_state, btns=sc_btns, rbox=row):
                if rbox.get_parent() is None or not _ui["song"]:
                    return
                cur_markers = list(_ui["song"][4])
                if idx >= len(cur_markers):
                    return
                old_sc = rs["sc"]
                old_lbl = rs["lbl"]
                new_lbl = f"Scene {new_sc}" if old_lbl == f"Scene {old_sc}" else old_lbl
                rs["sc"] = new_sc
                rs["lbl"] = new_lbl
                cur_markers[idx] = (rs["t"], new_sc, new_lbl)
                for k_sc, k_btn in btns.items():
                    for c_sc in (1, 2, 3, 4):
                        k_btn.remove_css_class(f"sc-on-{c_sc}")
                    if k_sc == new_sc:
                        k_btn.add_css_class(f"sc-on-{k_sc}")
                _apply_markers(cur_markers, rebuild_rows=False)

            sb.connect("clicked", _on_pick_scene)
            sc_group.append(sb)
            sc_btns[s] = sb
        row.append(sc_group)

        time_box = Gtk.Box(spacing=2, hexpand=True)
        t_minus = Gtk.Button(label="−")
        t_minus.add_css_class("loop-nudge")
        t_minus.set_focusable(False)
        t_minus.set_focus_on_click(False)
        time_box.append(t_minus)

        entry = Gtk.Entry()
        entry.add_css_class("edit-time")
        entry.set_alignment(0.5)
        entry.set_width_chars(7)
        entry.set_max_width_chars(9)
        entry.set_hexpand(True)
        entry.set_text(fmt_time_cs(t))

        def _commit_entry(unfocus=False, idx=row_idx, rs=row_state, ent=entry, rbox=row):
            if rbox.get_parent() is None or not _ui["song"]:
                return
            max_dur = _ui["cur_dur"] or _ui["song"][2]
            parsed = parse_time(ent.get_text(), max_dur)
            if parsed is None:
                ent.set_text(fmt_time_cs(rs["t"]))
                if unfocus:
                    win.set_focus(None)
                return
            ent.set_text(fmt_time_cs(parsed))
            if abs(parsed - rs["t"]) < 1e-6:
                if unfocus:
                    win.set_focus(None)
                return
            cur_markers = list(_ui["song"][4])
            if idx >= len(cur_markers):
                return
            cur_markers[idx] = (parsed, rs["sc"], rs["lbl"])
            sorted_markers = sorted(cur_markers, key=lambda m: (m[0], m[1]))
            order_changed = sorted_markers != cur_markers
            rs["t"] = parsed
            _apply_markers(cur_markers, rebuild_rows=False)
            if order_changed:
                GLib.idle_add(_rebuild_edit_rows)
            if unfocus:
                win.set_focus(None)

        def _nudge_row(delta, idx=row_idx, rs=row_state, ent=entry, rbox=row):
            if rbox.get_parent() is None or not _ui["song"]:
                return
            if isinstance(win.get_focus(), Gtk.Editable):
                win.set_focus(None)
            cur_markers = list(_ui["song"][4])
            if idx >= len(cur_markers):
                return
            max_dur = _ui["cur_dur"] or _ui["song"][2]
            new_t = round(max(0.0, rs["t"] + delta), 2)
            if max_dur > 0.0:
                new_t = round(min(new_t, max_dur), 2)
            if abs(new_t - rs["t"]) < 1e-6:
                return
            cur_markers[idx] = (new_t, rs["sc"], rs["lbl"])
            sorted_markers = sorted(cur_markers, key=lambda m: (m[0], m[1]))
            order_changed = sorted_markers != cur_markers
            rs["t"] = new_t
            ent.set_text(fmt_time_cs(new_t))
            _apply_markers(cur_markers, rebuild_rows=False)
            if order_changed:
                _stop_nudge_repeat()
                GLib.idle_add(_rebuild_edit_rows)

        entry.connect("activate", lambda _e, fn=_commit_entry: fn(unfocus=True))
        entry_focus = Gtk.EventControllerFocus()
        entry_focus.connect("leave", lambda _c, fn=_commit_entry: fn(unfocus=False))
        entry.add_controller(entry_focus)
        time_box.append(entry)

        t_plus = Gtk.Button(label="+")
        t_plus.add_css_class("loop-nudge")
        t_plus.set_focusable(False)
        t_plus.set_focus_on_click(False)
        time_box.append(t_plus)

        _attach_hold_repeat(t_minus, lambda fn=_nudge_row: fn(-LOOP_NUDGE), active_check=lambda: _ui["edit_open"])
        _attach_hold_repeat(t_plus, lambda fn=_nudge_row: fn(LOOP_NUDGE), active_check=lambda: _ui["edit_open"])
        row.append(time_box)

        if not focused_once and focus_time is not None and abs(t - focus_time) < 1e-6:
            focused_once = True
            GLib.idle_add(lambda e=entry: (e.grab_focus(), e.select_region(0, -1), False)[2])

        del_btn = Gtk.Button(label="×")
        del_btn.add_css_class("edit-del")
        del_btn.set_focusable(False)
        del_btn.set_focus_on_click(False)

        def _on_delete(_b, idx=row_idx, rbox=row):
            if rbox.get_parent() is None or not _ui["song"]:
                return
            cur_markers = list(_ui["song"][4])
            if idx >= len(cur_markers):
                return
            cur_markers.pop(idx)
            _apply_markers(cur_markers, rebuild_rows=True)

        del_btn.connect("clicked", _on_delete)
        if sgs is not None:
            sgs[2].add_widget(del_btn)
        row.append(del_btn)
        rows_box.append(row)

    win.queue_resize()
    return False


def _on_add_marker():
    song = _ui["song"]
    if not song:
        return
    dur = _ui["cur_dur"] or song[2]
    markers = list(song[4])
    t = float(int(round(_ui["cur_pos"])))
    t = max(0.0, min(t, dur)) if dur > 0.0 else max(0.0, t)
    while any(abs(m[0] - t) < 0.5 for m in markers):
        if dur > 0.0 and t + 1.0 > dur:
            t = dur
            break
        t += 1.0
    if not markers:
        sc = 1
    else:
        tgt = _target_scene_at(markers, t)
        active_sc = tgt[1] if tgt is not None else markers[-1][1]
        sc = (active_sc % 4) + 1
    markers.append((t, sc, f"Scene {sc}"))
    _apply_markers(markers, rebuild_rows=True, focus_time=t)


def label(box, text, style, expand=False, xalign=0):
    obj = Gtk.Label(label=text, xalign=xalign, hexpand=expand)
    if style:
        obj.add_css_class(style)
    box.append(obj)
    return obj


def _position(x, y, width, height, card_w, card_h):
    monitors = Gdk.Display.get_default().get_monitors()
    mon = None
    best_area = -1
    for m in monitors:
        g = m.get_geometry()
        ox = max(0, min(x + width, g.x + g.width) - max(x, g.x))
        oy = max(0, min(y + height, g.y + g.height) - max(y, g.y))
        area = ox * oy
        if area > best_area:
            best_area = area
            mon = m
    if mon is None:
        mon = monitors[0]
    if _ui["last_mon"] is not mon:
        Layer.set_monitor(win, mon)
        _ui["last_mon"] = mon
    g = mon.get_geometry()
    gap = 16
    edge = 8
    rel_x = x - g.x
    rel_y = y - g.y
    space_left = rel_x - edge
    space_right = (g.width - edge) - (rel_x + width)
    need = card_w + gap
    if space_left >= need or (space_right < need and space_left >= space_right):
        # Anchor to RIGHT edge so widening leftward keeps the right edge (and [Tabs] button) pinned
        side = "right"
        horiz = max(edge, min(g.width - (rel_x - gap), g.width - card_w - edge))
    else:
        side = "left"
        if space_right >= need:
            horiz = max(edge, min(rel_x + width + gap, g.width - card_w - edge))
        else:
            horiz = max(edge, g.width - card_w - edge)
    top = max(edge, min(rel_y, g.height - card_h - edge))
    horiz_i = int(round(horiz))
    top_i = int(round(top))
    if _ui["anchor_side"] != side:
        if side == "right":
            Layer.set_anchor(win, Layer.Edge.LEFT, False)
            Layer.set_anchor(win, Layer.Edge.RIGHT, True)
            Layer.set_margin(win, Layer.Edge.LEFT, 0)
        else:
            Layer.set_anchor(win, Layer.Edge.RIGHT, False)
            Layer.set_anchor(win, Layer.Edge.LEFT, True)
            Layer.set_margin(win, Layer.Edge.RIGHT, 0)
        _ui["anchor_side"] = side
        _ui["last_margins"] = None
    margins_key = (side, horiz_i, top_i)
    if _ui["last_margins"] != margins_key:
        edge_enum = Layer.Edge.RIGHT if side == "right" else Layer.Edge.LEFT
        Layer.set_margin(win, edge_enum, horiz_i)
        Layer.set_margin(win, Layer.Edge.TOP, top_i)
        _ui["last_margins"] = margins_key


def _target_scene_at(markers, pos, lead=0.12, max_t=None):
    if not markers:
        return None
    target = None
    for t, sc, _lbl in markers:
        if max_t is not None and t >= max_t - 0.05:
            break
        if t <= pos + lead:
            target = (t, sc)
        else:
            break
    if target is None:
        return (-1.0, markers[0][1])
    return target


def _preset_connected_for_auto_switch():
    song = _ui["song"]
    if not song:
        return False
    if _ui["active_preset_linked_slug"] != song[0]:
        return False
    return song_store.infer_instrument_from_bank(_ui["active_preset"][2]) == _ui["timeline_inst"]


def _maybe_auto_switch(force=False, on_seek=False):
    if not _ui["auto_switch"] or not _ui["song"] or _ui["dragging"]:
        return
    if not _preset_connected_for_auto_switch():
        return
    slug, _title, _dur, _tracks, markers = _ui["song"]
    if not markers:
        return
    max_t = _ui["loop_range"][1] if _ui["loop_range"] is not None else None
    target = _target_scene_at(markers, _ui["cur_pos"], max_t=max_t)
    if target is None:
        return
    key = (slug, target[0], target[1])
    if force or (key != _ui["auto_last_key"] and (_ui["cur_playing"] or on_seek)):
        send_scene_midi(target[1])
        _ui["auto_last_key"] = key


def _toggle_play():
    if not _ui["song"]:
        return
    player.toggle_play()
    _ui["cur_playing"] = player._playing
    _ui["cur_pos"] = player._pos
    _ui["last_poll_mono"] = time.monotonic()
    _snap_tab_clock(_ui["cur_pos"])
    _refresh_player_widgets()
    if _ui["cur_playing"]:
        _resume_tab_follow()
        _maybe_auto_switch(force=True)
        _ensure_tab_anim_timer()
    else:
        _stop_tab_anim()


def _seek_by(delta):
    if not _ui["song"]:
        return
    dur = _ui["cur_dur"] or _ui["song"][2]
    target = max(0.0, min(_ui["cur_pos"] + delta, max(0.0, dur - 0.1) if dur > 0 else max(0.0, _ui["cur_pos"] + delta)))
    _ui["cur_pos"] = target
    _ui["last_poll_mono"] = time.monotonic()
    _snap_tab_clock(target)
    player.seek(target)
    _resume_tab_follow()
    _refresh_player_widgets()
    _maybe_auto_switch(on_seek=True)


def _jump_marker(delta):
    song = _ui["song"]
    if not song:
        return
    markers = song[4]
    pos = _ui["cur_pos"]
    lr = _ui["loop_range"]
    if not markers:
        if delta < 0:
            target = lr[0] if lr is not None else 0.0
        else:
            return
    elif lr is not None:
        in_pts = [float(t) for t, _sc, _lbl in markers if lr[0] - 0.05 <= float(t) < lr[1] - 0.1]
        if delta > 0:
            nxt = next((t for t in in_pts if t > pos + 0.25), None)
            if nxt is None:
                return
            target = nxt
        else:
            grace = 2.0 if _ui["cur_playing"] else 0.5
            prev = None
            for t in in_pts:
                if t < pos - grace:
                    prev = t
                else:
                    break
            target = prev if prev is not None else lr[0]
    elif delta > 0:
        nxt = next((t for t, _sc, _lbl in markers if t > pos + 0.25), None)
        if nxt is None:
            return
        target = nxt
    else:
        grace = 2.0 if _ui["cur_playing"] else 0.5
        prev = None
        for t, _sc, _lbl in markers:
            if t < pos - grace:
                prev = t
            else:
                break
        target = prev if prev is not None else markers[0][0]
    _ui["cur_pos"] = target
    _ui["last_poll_mono"] = time.monotonic()
    _snap_tab_clock(target)
    player.seek(target)
    _resume_tab_follow()
    _refresh_player_widgets()
    _maybe_auto_switch(force=True)


def _adjust_volume(delta):
    new_vol = max(0.0, min(100.0, round(player._volume + delta)))
    if _ui["vol_scale"] is not None:
        _ui["vol_scale"].set_value(new_vol)
    else:
        player.set_volume(new_vol)


def _cycle_mode(delta):
    song = _ui["song"]
    if not song:
        return
    tracks_dict = dict(song[3])
    avail = [m for m in song_store.ALL_TRACK_MODES if m in tracks_dict]
    if len(avail) <= 1:
        return
    cur = _ui["cur_mode"]
    idx = avail.index(cur) if cur in avail else 0
    nxt = avail[(idx + delta) % len(avail)]
    if nxt != "full":
        _ui["mix_inst"] = nxt.removeprefix("no_")
    player.set_mode(nxt)
    _ui["cur_mode"] = nxt
    _refresh_player_widgets()


def _set_muted(muted):
    m = player.set_mute(muted)
    vol_btn = _ui["vol_btn"]
    if vol_btn is not None:
        if m:
            vol_btn.add_css_class("muted")
        else:
            vol_btn.remove_css_class("muted")
    if _ui["vol_icon"] is not None:
        _ui["vol_icon"].queue_draw()


def _toggle_mute():
    m = player.toggle_mute()
    vol_btn = _ui["vol_btn"]
    if vol_btn is not None:
        if m:
            vol_btn.add_css_class("muted")
        else:
            vol_btn.remove_css_class("muted")
    if _ui["vol_icon"] is not None:
        _ui["vol_icon"].queue_draw()


def _toggle_auto():
    if not _ui["song"] or not _ui["song"][4]:
        return
    _ui["auto_switch"] = not _ui["auto_switch"]
    auto_btn = _ui["auto_btn"]
    if _ui["auto_switch"]:
        if auto_btn is not None:
            auto_btn.add_css_class("auto-on")
        _maybe_auto_switch(force=True)
    else:
        if auto_btn is not None:
            auto_btn.remove_css_class("auto-on")
        _ui["auto_last_key"] = None
    if _ui["auto_icon"] is not None:
        _ui["auto_icon"].queue_draw()
    save_prefs()


def _on_key_pressed(_ctrl, keyval, _keycode, state):
    if not _ui["song"] or not _ui["kbd_focused"]:
        return False
    if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SUPER_MASK):
        return False
    alt = bool(state & Gdk.ModifierType.ALT_MASK)
    shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
    k = Gdk.keyval_to_lower(keyval)
    if k == Gdk.KEY_Escape:
        if _ui["tab_parts_open"]:
            _ui["tab_parts_open"] = False
            _refresh_tabs_widgets()
            return True
        if _ui["tabs_settings_open"]:
            _ui["tabs_settings_open"] = False
            fw = win.get_focus()
            if isinstance(fw, Gtk.Editable) and _is_descendant(fw, _ui["tab_settings_box"]):
                win.set_focus(None)
            _refresh_tabs_widgets()
            return True
        if _ui["app_settings_open"]:
            _set_app_settings_open(False)
            return True
        if _ui["edit_open"]:
            _set_edit_open(False)
            return True
        if _ui["songs_open"]:
            _set_songs_open(False)
            return True
        if _ui["tabs_open"]:
            _set_tabs_open(False)
            return True
        if _ui["loop_open"]:
            _set_loop_open(False)
            return True
        if _ui["vol_open"]:
            _set_vol_open(False)
            return True
    fw = win.get_focus()
    if isinstance(fw, Gtk.Editable) and fw.get_mapped():
        return False
    if alt:
        if k in (Gdk.KEY_h, Gdk.KEY_Left, Gdk.KEY_KP_Left):
            _cycle_mode(-1)
            return True
        if k in (Gdk.KEY_l, Gdk.KEY_Right, Gdk.KEY_KP_Right):
            _cycle_mode(1)
            return True
        if k in (Gdk.KEY_k, Gdk.KEY_Up, Gdk.KEY_KP_Up):
            _cycle_mix_inst(-1)
            return True
        if k in (Gdk.KEY_j, Gdk.KEY_Down, Gdk.KEY_KP_Down):
            _cycle_mix_inst(1)
            return True
        if k == Gdk.KEY_m:
            _toggle_auto()
            return True
        return False
    if shift:
        if k in (Gdk.KEY_Left, Gdk.KEY_KP_Left, Gdk.KEY_h):
            _jump_marker(-1)
            return True
        if k in (Gdk.KEY_Right, Gdk.KEY_KP_Right, Gdk.KEY_l):
            _jump_marker(1)
            return True
    if k in (Gdk.KEY_space, Gdk.KEY_KP_Space):
        _toggle_play()
        return True
    if k in (Gdk.KEY_Left, Gdk.KEY_KP_Left, Gdk.KEY_h):
        _seek_by(-SEEK_STEP)
        return True
    if k in (Gdk.KEY_Right, Gdk.KEY_KP_Right, Gdk.KEY_l):
        _seek_by(SEEK_STEP)
        return True
    if k in (Gdk.KEY_Up, Gdk.KEY_KP_Up, Gdk.KEY_k):
        _adjust_volume(VOL_STEP)
        return True
    if k in (Gdk.KEY_Down, Gdk.KEY_KP_Down, Gdk.KEY_j):
        _adjust_volume(-VOL_STEP)
        return True
    if k == Gdk.KEY_m:
        _toggle_mute()
        return True
    if k == Gdk.KEY_t:
        _set_tabs_open(not _ui["tabs_open"])
        return True
    if k == Gdk.KEY_s:
        _set_songs_open(not _ui["songs_open"])
        return True
    if k == Gdk.KEY_p:
        if _ui["songs_open"] and _ui["songs_expand"] is not None:
            _set_songs_open(False)
        elif _ui["song"]:
            _ui["songs_expand"] = _ui["song"][0]
            _set_songs_open(True)
        return True
    return False


def _on_win_enter(*_a):
    _cancel_vol_hide_timer()
    _set_kbd_focus(True)


def _on_win_leave(*_a):
    _set_kbd_focus(False)
    if _ui["vol_open"]:
        _cancel_vol_hide_timer()

        def _maybe_close():
            _ui["vol_hide_timer"] = None
            scale = _ui["vol_scale"]
            if _ui["vol_dragging"] or (scale is not None and bool(scale.get_state_flags() & Gtk.StateFlags.ACTIVE)):
                return False
            if not _ui["kbd_focused"] and _ui["vol_open"]:
                _set_vol_open(False)
            return False

        _ui["vol_hide_timer"] = GLib.timeout_add(200, _maybe_close)


def _on_win_capture_click(_g, _n_press, x, y):
    picked = win.pick(x, y, Gtk.PickFlags.DEFAULT)
    if _ui["vol_open"]:
        if not _is_descendant(picked, _ui["vol_btn"]) and not _is_descendant(picked, _ui["vol_drawer"]):
            _set_vol_open(False)
    if _ui["songs_open"]:
        if not _is_descendant(picked, _ui["songs_btn"]) and not _is_descendant(picked, _ui["songs_drawer"]):
            _set_songs_open(False)
    if _ui["app_settings_open"]:
        if not _is_descendant(picked, _ui["app_settings_btn"]) and not _is_descendant(picked, _ui["app_settings_drawer"]):
            _set_app_settings_open(False)
    if _ui["tabs_settings_open"]:
        if not _is_descendant(picked, _ui["tab_settings_btn"]) and not _is_descendant(picked, _ui["tab_settings_box"]):
            _ui["tabs_settings_open"] = False
            fw = win.get_focus()
            if isinstance(fw, Gtk.Editable) and _is_descendant(fw, _ui["tab_settings_box"]):
                win.set_focus(None)
            _refresh_tabs_widgets()
    if _ui["tab_parts_open"]:
        if not _is_descendant(picked, _ui["tab_part_btn"]) and not _is_descendant(picked, _ui["tab_parts_box"]):
            _ui["tab_parts_open"] = False
            _refresh_tabs_widgets()
    focus_w = win.get_focus()
    if isinstance(focus_w, Gtk.Editable):
        focus_entry = focus_w.get_parent() if isinstance(focus_w, Gtk.Text) else focus_w
        if not _is_descendant(picked, focus_entry) and not _is_descendant(picked, focus_w):
            picked_parent = picked.get_parent() if picked is not None else None
            is_other_editable = isinstance(picked, Gtk.Editable) or isinstance(picked_parent, Gtk.Entry)
            if not is_other_editable:
                if (
                    _is_descendant(picked, _ui["edit_drawer"])
                    or _is_descendant(picked, _ui["loop_drawer"])
                    or _is_descendant(picked, _ui["tabs_drawer"])
                ):
                    GLib.idle_add(lambda fe=focus_w: (win.set_focus(None) if win.get_focus() is fe else None, False)[1])
                else:
                    win.set_focus(None)


def _on_win_motion(_c, _x, _y):
    if not _ui["kbd_focused"]:
        _on_win_enter()


_win_motion = Gtk.EventControllerMotion()
_win_motion.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
_win_motion.connect("enter", _on_win_enter)
_win_motion.connect("motion", _on_win_motion)
_win_motion.connect("leave", _on_win_leave)
win.add_controller(_win_motion)

_win_click = Gtk.GestureClick()
_win_click.set_button(1)
_win_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
_win_click.connect("pressed", _on_win_capture_click)
_win_click.connect("released", lambda *_a: _stop_nudge_repeat())
_win_click.connect("stopped", lambda *_a: _stop_nudge_repeat())
_win_click.connect("unpaired-release", lambda *_a: _stop_nudge_repeat())
win.add_controller(_win_click)

_key_ctrl = Gtk.EventControllerKey()
_key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
_key_ctrl.connect("key-pressed", _on_key_pressed)
win.add_controller(_key_ctrl)


def _draw_timeline(_area, cr, width, _height):
    song = _ui["song"]
    if not song:
        return
    _slug, _title, song_dur, _tracks, markers = song
    dur = max(1.0, _ui["cur_dur"] or song_dur)
    pos = max(0.0, min(_ui["cur_pos"], dur))
    track_w = max(1.0, width - 2.0 * TIMELINE_PAD)
    play_x = TIMELINE_PAD + (pos / dur) * track_w

    spans = []
    for i, (t, sc, _lbl) in enumerate(markers):
        start_t = 0.0 if i == 0 else max(0.0, t)
        end_t = markers[i + 1][0] if i + 1 < len(markers) else dur
        if end_t > start_t:
            spans.append((start_t, min(dur, end_t), sc))
    if not spans:
        spans.append((0.0, dur, 1))

    cr.save()
    rounded_rect(cr, TIMELINE_PAD, BAR_Y, track_w, BAR_H, BAR_H / 2.0)
    cr.clip()
    for s0, s1, sc in spans:
        x0 = TIMELINE_PAD + (s0 / dur) * track_w
        x1 = TIMELINE_PAD + (s1 / dur) * track_w
        r, g, b = SCENE_COLORS.get(sc, SCENE_COLORS[0])
        cr.set_source_rgba(r, g, b, 0.34 if sc != 0 else 0.72)
        cr.rectangle(x0, BAR_Y, max(1.0, x1 - x0), BAR_H)
        cr.fill()
    cr.save()
    cr.rectangle(TIMELINE_PAD, BAR_Y, max(0.0, play_x - TIMELINE_PAD), BAR_H)
    cr.clip()
    for s0, s1, sc in spans:
        x0 = TIMELINE_PAD + (s0 / dur) * track_w
        x1 = TIMELINE_PAD + (s1 / dur) * track_w
        r, g, b = SCENE_COLORS.get(sc, SCENE_COLORS[0])
        cr.set_source_rgba(r, g, b, 0.96 if sc != 0 else 0.95)
        cr.rectangle(x0, BAR_Y, max(1.0, x1 - x0), BAR_H)
        cr.fill()
    cr.restore()
    cr.restore()

    for idx, (t, _sc, _lbl) in enumerate(markers):
        if idx > 0:
            tx = TIMELINE_PAD + (max(0.0, min(t, dur)) / dur) * track_w
            cr.set_source_rgba(0.08, 0.09, 0.12, 0.88)
            cr.set_line_width(1.6)
            cr.move_to(tx, BAR_Y)
            cr.line_to(tx, BAR_Y + BAR_H)
            cr.stroke()

    lr = _ui["loop_range"]
    if lr is not None:
        lx0 = TIMELINE_PAD + (max(0.0, min(lr[0], dur)) / dur) * track_w
        lx1 = TIMELINE_PAD + (max(0.0, min(lr[1], dur)) / dur) * track_w
        if lx1 > lx0:
            rounded_rect(cr, lx0, BAR_Y, max(2.0, lx1 - lx0), BAR_H, BAR_H / 2.0)
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.85)
            cr.set_line_width(1.5)
            cr.stroke()

    hx = _ui["hover_x"]
    if hx is not None and TIMELINE_PAD <= hx <= width - TIMELINE_PAD:
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.35)
        cr.set_line_width(1.0)
        cr.move_to(hx, BAR_Y - 3)
        cr.line_to(hx, BAR_Y + BAR_H + 3)
        cr.stroke()

    cr.set_source_rgba(1.0, 1.0, 1.0, 0.98)
    cr.set_line_width(2.0)
    cr.move_to(play_x, BAR_Y - 3)
    cr.line_to(play_x, BAR_Y + BAR_H + 3)
    cr.stroke()
    cr.arc(play_x, BAR_Y + BAR_H / 2.0, 4.5, 0, 2 * math.pi)
    cr.set_source_rgba(1.0, 1.0, 1.0, 1.0)
    cr.fill_preserve()
    cr.set_source_rgba(0.09, 0.10, 0.12, 0.9)
    cr.set_line_width(1.2)
    cr.stroke()


def _x_to_time(area, x):
    song = _ui["song"]
    if not song:
        return 0.0
    w = max(1.0, float(area.get_width()))
    dur = max(1.0, _ui["cur_dur"] or song[2])
    track_w = max(1.0, w - 2.0 * TIMELINE_PAD)
    frac = max(0.0, min(1.0, (x - TIMELINE_PAD) / track_w))
    return frac * dur


def _update_timeline_hover_pill():
    lbl = _ui["tl_hover_lbl"]
    if lbl is None:
        return
    tl = _ui["timeline"]
    ov = _ui["player_overlay"]
    hx = _ui["hover_x"]
    tl_w = float(tl.get_width()) if tl is not None else 0.0
    if hx is None or tl is None or ov is None or not (TIMELINE_PAD <= hx <= tl_w - TIMELINE_PAD):
        if lbl.get_visible():
            lbl.set_visible(False)
        return
    txt = fmt_time(_x_to_time(tl, hx))
    if lbl.get_text() != txt:
        lbl.set_text(txt)
    _, raw_w, _, _ = lbl.measure(Gtk.Orientation.HORIZONTAL, -1)
    _, raw_h, _, _ = lbl.measure(Gtk.Orientation.VERTICAL, -1)
    pill_w = max(1, raw_w - lbl.get_margin_start() - lbl.get_margin_end())
    pill_h = max(1, raw_h - lbl.get_margin_top() - lbl.get_margin_bottom())
    ok, pt = tl.compute_point(ov, Graphene.Point().init(float(hx), 0.0))
    if not ok:
        if lbl.get_visible():
            lbl.set_visible(False)
        return
    ov_w = float(ov.get_width() or (tl_w + 24.0))
    px = int(round(max(4.0, min(ov_w - pill_w - 4.0, pt.x - pill_w / 2.0))))
    py = int(round(max(2.0, pt.y + BAR_Y - pill_h - 5.0)))
    if lbl.get_margin_start() != px:
        lbl.set_margin_start(px)
    if lbl.get_margin_top() != py:
        lbl.set_margin_top(py)
    if not lbl.get_visible():
        lbl.set_visible(True)


def _refresh_player_widgets():
    song = _ui["song"]
    if not song or not _ui["play_btn"]:
        return
    _slug, _title, song_dur, tracks, markers = song
    tracks_dict = dict(tracks)
    playing = _ui["cur_playing"]
    pos = _ui["cur_pos"]
    dur = _ui["cur_dur"] or song_dur
    mode = _ui["cur_mode"]

    pb = _ui["play_btn"]
    if playing:
        pb.add_css_class("playing")
    else:
        pb.remove_css_class("playing")
    if _ui["play_icon"] is not None:
        _ui["play_icon"].queue_draw()

    for m_key, btn in _ui["mode_btns"].items():
        btn.set_sensitive(m_key in tracks_dict)
        if mode == m_key:
            btn.add_css_class("seg-on")
        else:
            btn.remove_css_class("seg-on")
    for icon in _ui["mode_icons"].values():
        icon.queue_draw()

    auto_btn = _ui["auto_btn"]
    if auto_btn is not None:
        if _preset_connected_for_auto_switch():
            auto_btn.remove_css_class("auto-unlinked")
        else:
            auto_btn.add_css_class("auto-unlinked")

    if _ui["time_cur"]:
        _ui["time_cur"].set_text(fmt_time(pos))
    if _ui["time_tot"]:
        _ui["time_tot"].set_text(fmt_time(dur))

    if _ui["timeline"]:
        _ui["timeline"].queue_draw()
    _update_timeline_hover_pill()
    if not (_ui["cur_playing"] and _ui["anim_timer_id"] is not None):
        _refresh_tab_canvas_pos(interpolated=False)


def _on_tick():
    if not _ui["song"]:
        _ui["timer_id"] = None
        return False
    if _ui["dragging"]:
        _refresh_player_widgets()
        return True
    was_playing = _ui["cur_playing"]
    playing, pos, dur, mode, _pos_mono = player.snapshot()
    now = time.monotonic()
    _ui["cur_playing"] = playing
    _ui["cur_pos"] = pos
    _ui["last_poll_mono"] = now
    if playing and not was_playing:
        _snap_tab_clock(pos)
    elif not playing:
        _ui["tab_smooth_pos"] = pos
        _ui["tab_smooth_mono"] = now
    if dur > 0:
        _ui["cur_dur"] = dur
    _ui["cur_mode"] = mode
    _refresh_player_widgets()
    _maybe_auto_switch()
    if playing and _ui["tabs_open"]:
        _ensure_tab_anim_timer()
    elif not playing:
        _stop_tab_anim()
    return True


def _ensure_timer():
    if _ui["timer_id"] is None:
        _ui["timer_id"] = GLib.timeout_add(100, _on_tick)


def _stop_timer():
    if _ui["timer_id"] is not None:
        GLib.source_remove(_ui["timer_id"])
        _ui["timer_id"] = None


def _build_player(song):
    slug, _title, song_dur, tracks_tuple, markers = song
    tracks_dict = dict(tracks_tuple)
    player.load_song(slug, tracks_tuple, fallback_duration=song_dur)
    _ui["cur_dur"] = song_dur
    _ui["cur_pos"] = player._pos
    _ui["cur_playing"] = player._playing
    _ui["cur_mode"] = player._mode

    panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    panel.add_css_class("player")

    # Row 1: Single-line Audio Mix switch (all 9 modes as Cairo vector icons)
    seg = Gtk.Box(spacing=2, hexpand=True)
    seg.add_css_class("seg-group")
    mode_btns = {}
    mode_icons = {}
    sep_before = {"no_bass", "no_guitar", "no_vocals", "no_drums"}
    for m_key in song_store.ALL_TRACK_MODES:
        if m_key in sep_before:
            sep = Gtk.Box()
            sep.add_css_class("seg-sep")
            seg.append(sep)
        b = Gtk.Button()
        b.add_css_class("seg-btn")
        b.add_css_class("seg-mix")
        b.set_hexpand(True)
        b.set_focusable(False)
        b.set_focus_on_click(False)
        b.set_sensitive(m_key in tracks_dict)
        if m_key == player._mode:
            b.add_css_class("seg-on")
        icon = Gtk.DrawingArea()
        icon.set_content_width(24)
        icon.set_content_height(18)
        icon.set_halign(Gtk.Align.CENTER)
        icon.set_valign(Gtk.Align.CENTER)
        icon.set_draw_func(_make_mix_icon_draw_func(m_key))
        b.set_child(icon)

        def _on_mode(_b, mk=m_key):
            if mk not in tracks_dict:
                return
            if mk != "full":
                _ui["mix_inst"] = mk.removeprefix("no_")
            player.set_mode(mk)
            _ui["cur_mode"] = mk
            _refresh_player_widgets()

        b.connect("clicked", _on_mode)
        seg.append(b)
        mode_btns[m_key] = b
        mode_icons[m_key] = icon
    panel.append(seg)

    # Row 2: Interactive Cairo timeline
    timeline = Gtk.DrawingArea()
    timeline.set_content_height(22)
    timeline.set_hexpand(True)
    timeline.set_draw_func(_draw_timeline)

    drag = Gtk.GestureDrag()
    drag.set_button(1)

    def _on_drag_begin(_g, start_x, _start_y):
        _ui["dragging"] = True
        _ui["drag_start_x"] = start_x
        _ui["cur_pos"] = _x_to_time(timeline, start_x)
        _refresh_player_widgets()

    def _on_drag_update(_g, off_x, _off_y):
        if not _ui["dragging"]:
            return
        x = _ui["drag_start_x"] + off_x
        _ui["hover_x"] = max(TIMELINE_PAD, min(float(timeline.get_width()) - TIMELINE_PAD, x))
        _ui["cur_pos"] = _x_to_time(timeline, x)
        _refresh_player_widgets()

    def _on_drag_end(_g, off_x, _off_y):
        if not _ui["dragging"]:
            return
        _ui["dragging"] = False
        end_x = _ui["drag_start_x"] + off_x
        if end_x < 0 or end_x > float(timeline.get_width()):
            _ui["hover_x"] = None
        target = _x_to_time(timeline, end_x)
        lr = _ui["loop_range"]
        if lr is not None and (target < lr[0] - 0.5 or target > lr[1] + 0.5):
            _reset_loop_full()
        _ui["cur_pos"] = target
        _ui["last_poll_mono"] = time.monotonic()
        _snap_tab_clock(target)
        player.seek(target)
        _resume_tab_follow()
        _refresh_player_widgets()
        _maybe_auto_switch(force=True)

    def _on_drag_cancel(_g, _seq):
        _ui["dragging"] = False

    drag.connect("drag-begin", _on_drag_begin)
    drag.connect("drag-update", _on_drag_update)
    drag.connect("drag-end", _on_drag_end)
    drag.connect("cancel", _on_drag_cancel)
    timeline.add_controller(drag)

    motion = Gtk.EventControllerMotion()

    def _on_motion(_c, x, _y):
        _ui["hover_x"] = x
        _refresh_player_widgets()

    def _on_leave(_c):
        _ui["hover_x"] = None
        _refresh_player_widgets()

    motion.connect("motion", _on_motion)
    motion.connect("leave", _on_leave)
    timeline.add_controller(motion)
    panel.append(timeline)

    # Row 3: Timestamps aligned flush with button edges
    meta = Gtk.Box(spacing=6)
    time_cur = label(meta, fmt_time(_ui["cur_pos"]), "tcode", expand=True)
    time_tot = label(meta, fmt_time(song_dur), "tcode", xalign=1)
    panel.append(meta)

    # Row 4: Bottom controls ([Vol] [Auto] | [|◀] [◀◀] [▶] [▶▶] [▶|] | [Edit] [Loop])
    controls = Gtk.Box(spacing=0)

    left_ctrls = Gtk.Box(spacing=3)
    vol_btn = Gtk.Button()
    vol_btn.add_css_class("vol-btn")
    vol_btn.set_focusable(False)
    vol_btn.set_focus_on_click(False)
    if player._muted:
        vol_btn.add_css_class("muted")
    vol_icon = Gtk.DrawingArea()
    vol_icon.set_content_width(18)
    vol_icon.set_content_height(16)
    vol_icon.set_halign(Gtk.Align.CENTER)
    vol_icon.set_valign(Gtk.Align.CENTER)
    vol_icon.set_draw_func(_draw_vol_icon)
    vol_btn.set_child(vol_icon)
    vol_btn.connect("clicked", lambda _b: _set_vol_open(not _ui["vol_open"]))

    vol_rclick = Gtk.GestureClick()
    vol_rclick.set_button(3)
    vol_rclick.connect("pressed", lambda *_a: _toggle_mute())
    vol_btn.add_controller(vol_rclick)

    vol_scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
    vol_scroll.connect("scroll", lambda _c, _dx, dy: (_adjust_volume(-VOL_STEP if dy > 0 else VOL_STEP), True)[1])
    vol_btn.add_controller(vol_scroll)
    left_ctrls.append(vol_btn)

    auto_btn = Gtk.Button()
    auto_btn.add_css_class("auto-btn")
    auto_btn.set_focusable(False)
    auto_btn.set_focus_on_click(False)
    if _ui["auto_switch"]:
        auto_btn.add_css_class("auto-on")
    auto_icon = Gtk.DrawingArea()
    auto_icon.set_content_width(18)
    auto_icon.set_content_height(16)
    auto_icon.set_halign(Gtk.Align.CENTER)
    auto_icon.set_valign(Gtk.Align.CENTER)
    auto_icon.set_draw_func(_draw_auto_icon)
    auto_btn.set_child(auto_icon)
    auto_btn.connect("clicked", lambda _b: _toggle_auto())
    auto_btn.set_visible(bool(markers))
    left_ctrls.append(auto_btn)
    controls.append(left_ctrls)
    controls.append(Gtk.Box(hexpand=True))

    transport = Gtk.Box(spacing=3)
    prev_btn = Gtk.Button()
    prev_btn.add_css_class("step-btn")
    prev_btn.set_focusable(False)
    prev_btn.set_focus_on_click(False)
    prev_icon = Gtk.DrawingArea()
    prev_icon.set_content_width(18)
    prev_icon.set_content_height(16)
    prev_icon.set_halign(Gtk.Align.CENTER)
    prev_icon.set_valign(Gtk.Align.CENTER)
    prev_icon.set_draw_func(_make_step_draw_func(-1))
    prev_btn.set_child(prev_icon)
    prev_btn.connect("clicked", lambda _b: _jump_marker(-1))
    transport.append(prev_btn)

    rew_btn = Gtk.Button()
    rew_btn.add_css_class("step-btn")
    rew_btn.set_focusable(False)
    rew_btn.set_focus_on_click(False)
    rew_icon = Gtk.DrawingArea()
    rew_icon.set_content_width(18)
    rew_icon.set_content_height(16)
    rew_icon.set_halign(Gtk.Align.CENTER)
    rew_icon.set_valign(Gtk.Align.CENTER)
    rew_icon.set_draw_func(_make_seek_draw_func(-1))
    rew_btn.set_child(rew_icon)
    rew_btn.connect("clicked", lambda _b: _seek_by(-SEEK_STEP))
    transport.append(rew_btn)

    play_btn = Gtk.Button()
    play_btn.add_css_class("play-btn")
    play_btn.set_focusable(False)
    play_btn.set_focus_on_click(False)
    if player._playing:
        play_btn.add_css_class("playing")
    play_icon = Gtk.DrawingArea()
    play_icon.set_content_width(18)
    play_icon.set_content_height(16)
    play_icon.set_halign(Gtk.Align.CENTER)
    play_icon.set_valign(Gtk.Align.CENTER)
    play_icon.set_draw_func(_draw_play_icon)
    play_btn.set_child(play_icon)
    play_btn.connect("clicked", lambda _b: _toggle_play())
    transport.append(play_btn)

    fwd_btn = Gtk.Button()
    fwd_btn.add_css_class("step-btn")
    fwd_btn.set_focusable(False)
    fwd_btn.set_focus_on_click(False)
    fwd_icon = Gtk.DrawingArea()
    fwd_icon.set_content_width(18)
    fwd_icon.set_content_height(16)
    fwd_icon.set_halign(Gtk.Align.CENTER)
    fwd_icon.set_valign(Gtk.Align.CENTER)
    fwd_icon.set_draw_func(_make_seek_draw_func(1))
    fwd_btn.set_child(fwd_icon)
    fwd_btn.connect("clicked", lambda _b: _seek_by(SEEK_STEP))
    transport.append(fwd_btn)

    next_btn = Gtk.Button()
    next_btn.add_css_class("step-btn")
    next_btn.set_focusable(False)
    next_btn.set_focus_on_click(False)
    next_icon = Gtk.DrawingArea()
    next_icon.set_content_width(18)
    next_icon.set_content_height(16)
    next_icon.set_halign(Gtk.Align.CENTER)
    next_icon.set_valign(Gtk.Align.CENTER)
    next_icon.set_draw_func(_make_step_draw_func(1))
    next_btn.set_child(next_icon)
    next_btn.connect("clicked", lambda _b: _jump_marker(1))
    transport.append(next_btn)
    controls.append(transport)
    controls.append(Gtk.Box(hexpand=True))

    right_ctrls = Gtk.Box(spacing=3)
    edit_btn = Gtk.Button()
    edit_btn.add_css_class("edit-btn")
    edit_btn.set_focusable(False)
    edit_btn.set_focus_on_click(False)
    edit_icon = Gtk.DrawingArea()
    edit_icon.set_content_width(18)
    edit_icon.set_content_height(16)
    edit_icon.set_halign(Gtk.Align.CENTER)
    edit_icon.set_valign(Gtk.Align.CENTER)
    edit_icon.set_draw_func(_draw_edit_icon)
    edit_btn.set_child(edit_icon)
    edit_btn.connect("clicked", lambda _b: _set_edit_open(not _ui["edit_open"]))
    right_ctrls.append(edit_btn)

    loop_btn = Gtk.Button()
    loop_btn.add_css_class("loop-btn")
    loop_btn.set_focusable(False)
    loop_btn.set_focus_on_click(False)
    loop_icon = Gtk.DrawingArea()
    loop_icon.set_content_width(18)
    loop_icon.set_content_height(16)
    loop_icon.set_halign(Gtk.Align.CENTER)
    loop_icon.set_valign(Gtk.Align.CENTER)
    loop_icon.set_draw_func(_draw_loop_icon)
    loop_btn.set_child(loop_icon)
    loop_btn.connect("clicked", lambda _b: _set_loop_open(not _ui["loop_open"]))
    loop_rclick = Gtk.GestureClick()
    loop_rclick.set_button(3)
    loop_rclick.connect("pressed", lambda *_a: _reset_loop_full())
    loop_btn.add_controller(loop_rclick)
    right_ctrls.append(loop_btn)

    tabs_btn = Gtk.Button()
    tabs_btn.add_css_class("tabs-btn")
    tabs_btn.set_focusable(False)
    tabs_btn.set_focus_on_click(False)
    tabs_icon = Gtk.DrawingArea()
    tabs_icon.set_content_width(18)
    tabs_icon.set_content_height(16)
    tabs_icon.set_halign(Gtk.Align.CENTER)
    tabs_icon.set_valign(Gtk.Align.CENTER)
    tabs_icon.set_draw_func(_draw_tabs_icon)
    tabs_btn.set_child(tabs_icon)
    tabs_btn.connect("clicked", lambda _b: _set_tabs_open(not _ui["tabs_open"]))
    right_ctrls.append(tabs_btn)
    controls.append(right_ctrls)
    panel.append(controls)

    # Row 5: Collapsible volume drawer (hidden by default)
    vol_drawer = Gtk.Box(spacing=8)
    vol_drawer.add_css_class("vol-drawer")
    vol_drawer.set_visible(False)

    adj = Gtk.Adjustment(value=player._volume, lower=0, upper=100, step_increment=5, page_increment=10)
    scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
    scale.set_draw_value(False)
    scale.set_hexpand(True)
    scale.set_focusable(False)
    scale.set_focus_on_click(False)
    scale.add_css_class("vol-scale")

    def _on_scale_event(ctrl, event):
        if event is None:
            event = ctrl.get_current_event()
        if event is None:
            return False
        et = event.get_event_type()
        if et == Gdk.EventType.BUTTON_PRESS:
            _ui["vol_dragging"] = True
        elif et == Gdk.EventType.BUTTON_RELEASE:
            _ui["vol_dragging"] = False
            if not _ui["kbd_focused"] and _ui["vol_open"]:
                _set_vol_open(False)
        return False

    scale_ev = Gtk.EventControllerLegacy()
    scale_ev.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    scale_ev.connect("event", _on_scale_event)
    scale.add_controller(scale_ev)

    vol_drawer.append(scale)
    vol_pct = label(vol_drawer, f"{int(round(player._volume))}%", "vol-pct", xalign=1)
    vol_pct.set_width_chars(4)

    def _on_vol(s):
        v = s.get_value()
        player.set_volume(v)
        vol_pct.set_text(f"{int(round(v))}%")
        if player._muted and v > 0.5:
            _set_muted(False)
        elif _ui["vol_icon"] is not None:
            _ui["vol_icon"].queue_draw()

    scale.connect("value-changed", _on_vol)
    vol_drawer.set_halign(Gtk.Align.START)
    vol_drawer.set_valign(Gtk.Align.START)
    vol_drawer.set_margin_start(10)
    vol_drawer.set_size_request(240, -1)

    # Row 6: Collapsible timeline editor drawer (hidden by default)
    edit_drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    edit_drawer.add_css_class("edit-drawer")
    edit_drawer.set_visible(False)

    sg_ord = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
    sg_sc = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
    sg_del = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

    hdr = Gtk.Box(spacing=5)
    hdr.set_margin_end(12)
    ord_hdr = Gtk.Label(label="#", xalign=1)
    ord_hdr.add_css_class("edit-hdr")
    ord_hdr.set_size_request(20, -1)
    sg_ord.add_widget(ord_hdr)
    hdr.append(ord_hdr)
    sc_hdr = Gtk.Label(label="SCENE", xalign=0.5)
    sc_hdr.add_css_class("edit-hdr")
    sc_hdr.set_size_request(90, -1)
    sg_sc.add_widget(sc_hdr)
    hdr.append(sc_hdr)
    time_hdr = Gtk.Label(label="TIME", xalign=0.5, hexpand=True)
    time_hdr.add_css_class("edit-hdr")
    hdr.append(time_hdr)
    del_sp = Gtk.Box()
    del_sp.set_size_request(22, -1)
    sg_del.add_widget(del_sp)
    hdr.append(del_sp)
    edit_drawer.append(hdr)

    edit_scroll = Gtk.ScrolledWindow()
    edit_scroll.add_css_class("edit-scroll")
    edit_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    edit_scroll.set_overlay_scrolling(True)
    edit_scroll.set_kinetic_scrolling(False)
    edit_scroll.set_propagate_natural_height(True)
    edit_scroll.set_max_content_height(460)
    edit_scroll.set_focusable(False)
    edit_rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    edit_rows_box.set_margin_end(12)
    edit_scroll.set_child(edit_rows_box)
    edit_drawer.append(edit_scroll)

    add_btn = Gtk.Button(label="+")
    add_btn.add_css_class("edit-add")
    add_btn.set_focusable(False)
    add_btn.set_focus_on_click(False)
    add_btn.connect("clicked", lambda _b: _on_add_marker())
    edit_drawer.append(add_btn)
    panel.append(edit_drawer)

    # Row 7: Collapsible live Tabs drawer (hidden by default; widens card & coexists with Loop)
    tabs_drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    tabs_drawer.add_css_class("tabs-drawer")
    tabs_drawer.set_visible(False)

    tab_status_lbl = Gtk.Label(label="", xalign=0)
    tab_status_lbl.add_css_class("tab-status")
    tab_status_lbl.set_wrap(True)
    tab_status_lbl.set_visible(False)

    # Empty / Setup view (when no valid .gp file attached)
    tab_setup_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    setup_url_row = Gtk.Box(spacing=4)
    tab_url_setup_entry = Gtk.Entry()
    tab_url_setup_entry.add_css_class("tab-setup-entry")
    tab_url_setup_entry.set_placeholder_text("Songsterr URL (optional)")
    tab_url_setup_entry.set_hexpand(True)
    tab_url_setup_entry.connect("activate", lambda e: (_commit_tab_url(e.get_text()), win.set_focus(None)))
    su_focus = Gtk.EventControllerFocus()
    su_focus.connect("leave", lambda _c: _commit_tab_url(tab_url_setup_entry.get_text()))
    tab_url_setup_entry.add_controller(su_focus)
    setup_url_row.append(tab_url_setup_entry)

    setup_open_btn = Gtk.Button()
    setup_open_btn.add_css_class("tab-icon-btn")
    setup_open_btn.set_focusable(False)
    setup_open_btn.set_focus_on_click(False)
    setup_ext_icon = Gtk.DrawingArea()
    setup_ext_icon.set_content_width(16)
    setup_ext_icon.set_content_height(16)
    setup_ext_icon.set_halign(Gtk.Align.CENTER)
    setup_ext_icon.set_valign(Gtk.Align.CENTER)
    setup_ext_icon.set_draw_func(_make_extlink_draw_func(lambda: _ui["tab_setup_open_btn"]))
    setup_open_btn.set_child(setup_ext_icon)
    setup_open_btn.connect("clicked", lambda _b: _open_songsterr_url())
    setup_url_row.append(setup_open_btn)
    tab_setup_box.append(setup_url_row)

    import_btn = Gtk.Button(label="+ Import Guitar Pro (.gp / .gpx / .gp5)")
    import_btn.add_css_class("tab-import-btn")
    import_btn.set_focusable(False)
    import_btn.set_focus_on_click(False)
    import_btn.connect("clicked", lambda _b: _open_tab_file_dialog())
    tab_setup_box.append(import_btn)
    tabs_drawer.append(tab_setup_box)
    tabs_drawer.append(tab_status_lbl)

    # Loaded view (slim toolbar + collapsible Sync/Setup + live TabCanvas)
    tab_loaded_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    tab_loaded_box.set_visible(False)

    tab_toolbar = Gtk.Box(spacing=4)
    tab_part_btn = Gtk.Button(label="Part ▾")
    tab_part_btn.add_css_class("tab-part-btn")
    tab_part_btn.set_focusable(False)
    tab_part_btn.set_focus_on_click(False)

    def _toggle_tab_parts(_b):
        _ui["tab_parts_open"] = not _ui["tab_parts_open"]
        if _ui["tab_parts_open"]:
            _ui["tabs_settings_open"] = False
            if _ui["app_settings_open"]:
                _set_app_settings_open(False)
            fw = win.get_focus()
            if isinstance(fw, Gtk.Editable) and _is_descendant(fw, _ui["tab_settings_box"]):
                win.set_focus(None)
        _refresh_tabs_widgets()

    tab_part_btn.connect("clicked", _toggle_tab_parts)
    tab_toolbar.append(tab_part_btn)
    tab_toolbar.append(Gtk.Box(hexpand=True))

    tab_follow_btn = Gtk.Button()
    tab_follow_btn.add_css_class("tab-icon-btn")
    tab_follow_btn.set_focusable(False)
    tab_follow_btn.set_focus_on_click(False)
    tab_follow_icon = Gtk.DrawingArea()
    tab_follow_icon.set_content_width(16)
    tab_follow_icon.set_content_height(16)
    tab_follow_icon.set_halign(Gtk.Align.CENTER)
    tab_follow_icon.set_valign(Gtk.Align.CENTER)
    tab_follow_icon.set_draw_func(_draw_follow_icon)
    tab_follow_btn.set_child(tab_follow_icon)
    tab_follow_btn.connect("clicked", lambda _b: (_ui["tab_canvas"].set_auto_follow(True) if _ui["tab_canvas"] else None, _refresh_tab_follow_btn()))
    tab_toolbar.append(tab_follow_btn)

    tab_open_url_btn = Gtk.Button()
    tab_open_url_btn.add_css_class("tab-icon-btn")
    tab_open_url_btn.set_focusable(False)
    tab_open_url_btn.set_focus_on_click(False)
    tab_ext_icon = Gtk.DrawingArea()
    tab_ext_icon.set_content_width(16)
    tab_ext_icon.set_content_height(16)
    tab_ext_icon.set_halign(Gtk.Align.CENTER)
    tab_ext_icon.set_valign(Gtk.Align.CENTER)
    tab_ext_icon.set_draw_func(_make_extlink_draw_func(lambda: _ui["tab_open_url_btn"]))
    tab_open_url_btn.set_child(tab_ext_icon)
    tab_open_url_btn.connect("clicked", lambda _b: _open_songsterr_url())
    tab_toolbar.append(tab_open_url_btn)

    tab_settings_btn = Gtk.Button()
    tab_settings_btn.add_css_class("tab-icon-btn")
    tab_settings_btn.set_focusable(False)
    tab_settings_btn.set_focus_on_click(False)
    tab_settings_icon = Gtk.DrawingArea()
    tab_settings_icon.set_content_width(16)
    tab_settings_icon.set_content_height(16)
    tab_settings_icon.set_halign(Gtk.Align.CENTER)
    tab_settings_icon.set_valign(Gtk.Align.CENTER)
    tab_settings_icon.set_draw_func(_draw_gear_icon)
    tab_settings_btn.set_child(tab_settings_icon)

    def _toggle_tab_settings(_b):
        _ui["tabs_settings_open"] = not _ui["tabs_settings_open"]
        if _ui["tabs_settings_open"]:
            _ui["tab_parts_open"] = False
            if _ui["app_settings_open"]:
                _set_app_settings_open(False)
        else:
            fw = win.get_focus()
            if isinstance(fw, Gtk.Editable) and _is_descendant(fw, _ui["tab_settings_box"]):
                win.set_focus(None)
        _refresh_tabs_widgets()

    tab_settings_btn.connect("clicked", _toggle_tab_settings)
    tab_toolbar.append(tab_settings_btn)
    tab_loaded_box.append(tab_toolbar)

    # Floating inline instrument Part picker (rendered as Gtk.Overlay over tabs; zero layout shift)
    tab_parts_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    tab_parts_box.add_css_class("tab-parts-box")
    tab_parts_box.set_halign(Gtk.Align.START)
    tab_parts_box.set_valign(Gtk.Align.START)
    tab_parts_box.set_margin_top(2)
    tab_parts_box.set_size_request(260, -1)
    tab_parts_box.set_visible(False)
    tab_parts_scroll = Gtk.ScrolledWindow()
    tab_parts_scroll.add_css_class("edit-scroll")
    tab_parts_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    tab_parts_scroll.set_overlay_scrolling(True)
    tab_parts_scroll.set_kinetic_scrolling(False)
    tab_parts_scroll.set_propagate_natural_height(True)
    tab_parts_scroll.set_max_content_height(210)
    tab_parts_scroll.set_focusable(False)
    tab_parts_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    tab_parts_list.set_margin_end(6)
    tab_parts_scroll.set_child(tab_parts_list)
    tab_parts_box.append(tab_parts_scroll)

    # Collapsible Sync & Setup sub-panel
    tab_settings_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    tab_settings_box.add_css_class("tab-settings-box")
    tab_settings_box.set_visible(False)

    set_row_a = Gtk.Box(spacing=4)
    tab_url_entry = Gtk.Entry()
    tab_url_entry.add_css_class("tab-setup-entry")
    tab_url_entry.set_placeholder_text("Songsterr URL (optional)")
    tab_url_entry.set_hexpand(True)
    tab_url_entry.connect("activate", lambda e: (_commit_tab_url(e.get_text()), win.set_focus(None)))
    tu_focus = Gtk.EventControllerFocus()
    tu_focus.connect("leave", lambda _c: _commit_tab_url(tab_url_entry.get_text()))
    tab_url_entry.add_controller(tu_focus)
    set_row_a.append(tab_url_entry)

    rep_btn = Gtk.Button(label="Replace .gp")
    rep_btn.add_css_class("tab-small-btn")
    rep_btn.set_focusable(False)
    rep_btn.set_focus_on_click(False)
    rep_btn.connect("clicked", lambda _b: _open_tab_file_dialog())
    set_row_a.append(rep_btn)

    rm_btn = Gtk.Button(label="×")
    rm_btn.add_css_class("edit-del")
    rm_btn.set_focusable(False)
    rm_btn.set_focus_on_click(False)
    rm_btn.connect("clicked", lambda _b: _remove_tab_file())
    set_row_a.append(rm_btn)
    tab_settings_box.append(set_row_a)

    set_row_b = Gtk.Box(spacing=6)
    tab_unroll_btn = Gtk.Button(label="Unroll")
    tab_unroll_btn.add_css_class("tab-small-btn")
    tab_unroll_btn.set_focusable(False)
    tab_unroll_btn.set_focus_on_click(False)
    tab_unroll_btn.connect("clicked", lambda _b: _toggle_tab_unroll())
    set_row_b.append(tab_unroll_btn)
    set_row_b.append(Gtk.Box(hexpand=True))

    off_hdr = Gtk.Label(label="OFFSET", xalign=1)
    off_hdr.add_css_class("edit-hdr")
    set_row_b.append(off_hdr)

    off_minus = Gtk.Button(label="−")
    off_minus.add_css_class("loop-nudge")
    off_minus.set_focusable(False)
    off_minus.set_focus_on_click(False)
    _attach_hold_repeat(
        off_minus,
        lambda: _nudge_tab_offset(-TAB_NUDGE),
        active_check=lambda: _ui["tabs_open"] and _ui["tabs_settings_open"],
    )
    set_row_b.append(off_minus)

    tab_offset_entry = Gtk.Entry()
    tab_offset_entry.add_css_class("edit-time")
    tab_offset_entry.set_alignment(0.5)
    tab_offset_entry.set_width_chars(7)
    tab_offset_entry.set_max_width_chars(9)
    tab_offset_entry.set_text("+0.00s")

    def _commit_offset(unfocus=False):
        if not _ui["song"]:
            return
        parsed = parse_offset(tab_offset_entry.get_text())
        if parsed is None:
            cur = float(get_song_tabs_cfg(_ui["song"][0]).get("offset") or 0.0)
            tab_offset_entry.set_text(fmt_offset(cur))
        else:
            _set_tab_offset(parsed)
        if unfocus:
            win.set_focus(None)

    tab_offset_entry.connect("activate", lambda _e: _commit_offset(unfocus=True))
    to_focus = Gtk.EventControllerFocus()
    to_focus.connect("leave", lambda _c: _commit_offset(unfocus=False))
    tab_offset_entry.add_controller(to_focus)
    set_row_b.append(tab_offset_entry)

    off_plus = Gtk.Button(label="+")
    off_plus.add_css_class("loop-nudge")
    off_plus.set_focusable(False)
    off_plus.set_focus_on_click(False)
    _attach_hold_repeat(
        off_plus,
        lambda: _nudge_tab_offset(TAB_NUDGE),
        active_check=lambda: _ui["tabs_open"] and _ui["tabs_settings_open"],
    )
    set_row_b.append(off_plus)
    tab_settings_box.append(set_row_b)

    anc_hdr = Gtk.Box(spacing=6)
    anc_lbl = Gtk.Label(label="SYNC ANCHORS", xalign=0, hexpand=True)
    anc_lbl.add_css_class("edit-hdr")
    anc_hdr.append(anc_lbl)
    anc_add = Gtk.Button(label="+")
    anc_add.add_css_class("loop-nudge")
    anc_add.set_focusable(False)
    anc_add.set_focus_on_click(False)
    anc_add.connect("clicked", lambda _b: _add_tab_anchor())
    anc_hdr.append(anc_add)
    tab_settings_box.append(anc_hdr)

    tab_anchors_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    tab_settings_box.append(tab_anchors_box)
    tab_settings_box.set_halign(Gtk.Align.FILL)
    tab_settings_box.set_valign(Gtk.Align.START)
    tab_settings_box.set_margin_top(2)
    tab_settings_box.set_margin_start(4)
    tab_settings_box.set_margin_end(4)

    # Live TabCanvas inside a non-expanding scrollable frame
    tab_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    tab_frame.add_css_class("tab-frame")
    tabs_scroll = Gtk.ScrolledWindow()
    tabs_scroll.add_css_class("edit-scroll")
    tabs_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    tabs_scroll.set_overlay_scrolling(True)
    tabs_scroll.set_kinetic_scrolling(False)
    tabs_scroll.set_propagate_natural_height(True)
    _init_tab_h = max(160, int(_ui["card_height"]) - CARD_CHROME_H)
    tabs_scroll.set_min_content_height(0)
    tabs_scroll.set_max_content_height(_init_tab_h)
    tabs_scroll.set_focusable(False)

    def _on_tab_seek(target):
        if isinstance(win.get_focus(), Gtk.Editable):
            win.set_focus(None)
        song_cur = _ui["song"]
        if not song_cur:
            return
        dur = _ui["cur_dur"] or song_cur[2]
        target = max(0.0, min(float(target), max(0.0, dur - 0.1) if dur > 0 else float(target)))
        lr = _ui["loop_range"]
        if lr is not None and (target < lr[0] - 0.5 or target > lr[1] + 0.5):
            _reset_loop_full()
        _ui["cur_pos"] = target
        _ui["last_poll_mono"] = time.monotonic()
        _snap_tab_clock(target)
        player.seek(target)
        _refresh_player_widgets()
        _maybe_auto_switch(force=True)

    tab_canvas = TabCanvas(
        on_seek=_on_tab_seek,
        on_follow_changed=lambda _f: _refresh_tab_follow_btn(),
    )
    tab_canvas.attach_scroll_window(tabs_scroll)
    tabs_scroll.set_child(tab_canvas)
    tab_frame.append(tabs_scroll)
    tab_overlay = Gtk.Overlay()
    tab_overlay.set_child(tab_frame)
    tab_overlay.add_overlay(tab_parts_box)
    tab_overlay.set_measure_overlay(tab_parts_box, False)
    tab_overlay.add_overlay(tab_settings_box)
    tab_overlay.set_measure_overlay(tab_settings_box, False)
    tab_loaded_box.append(tab_overlay)

    tabs_drawer.append(tab_loaded_box)
    panel.append(tabs_drawer)

    # Row 8: Collapsible custom A-B & milestone loop drawer (hidden by default)
    loop_drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    loop_drawer.add_css_class("loop-drawer")
    loop_drawer.set_visible(False)

    ab_bar = Gtk.Box(spacing=6)

    col_a = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
    lbl_a = Gtk.Label(label="START", xalign=0.5)
    lbl_a.add_css_class("loop-ab-lbl")
    col_a.append(lbl_a)
    row_a = Gtk.Box(spacing=3)

    a_minus = Gtk.Button(label="−")
    a_minus.add_css_class("loop-nudge")
    a_minus.set_focusable(False)
    a_minus.set_focus_on_click(False)
    _attach_hold_repeat(a_minus, lambda: _nudge_loop_a(-LOOP_NUDGE), active_check=lambda: _ui["loop_open"])
    row_a.append(a_minus)

    entry_a = Gtk.Entry()
    entry_a.add_css_class("edit-time")
    entry_a.set_alignment(0.5)
    entry_a.set_width_chars(7)
    entry_a.set_max_width_chars(9)
    entry_a.set_hexpand(True)
    entry_a.set_text("0:00.00")

    def _commit_loop_a(unfocus=False):
        if not _ui["loop_open"] or not _ui["song"]:
            return
        max_dur = _ui["cur_dur"] or _ui["song"][2]
        parsed = parse_time(entry_a.get_text(), max_dur)
        cur_a, _ = _current_loop_bounds()
        if parsed is None:
            _update_loop_entries(force=True)
            if unfocus:
                win.set_focus(None)
            return
        if abs(parsed - cur_a) < 1e-6:
            entry_a.set_text(fmt_time_cs(cur_a))
            if unfocus:
                win.set_focus(None)
            return
        if unfocus:
            win.set_focus(None)
        _set_loop_a(parsed)

    entry_a.connect("activate", lambda _e: _commit_loop_a(unfocus=True))
    ea_focus = Gtk.EventControllerFocus()
    ea_focus.connect("leave", lambda _c: _commit_loop_a(unfocus=False))
    entry_a.add_controller(ea_focus)
    row_a.append(entry_a)

    a_plus = Gtk.Button(label="+")
    a_plus.add_css_class("loop-nudge")
    a_plus.set_focusable(False)
    a_plus.set_focus_on_click(False)
    _attach_hold_repeat(a_plus, lambda: _nudge_loop_a(LOOP_NUDGE), active_check=lambda: _ui["loop_open"])
    row_a.append(a_plus)
    col_a.append(row_a)
    ab_bar.append(col_a)

    dash_lbl = Gtk.Label(label="–")
    dash_lbl.add_css_class("loop-dash")
    dash_lbl.set_valign(Gtk.Align.END)
    dash_lbl.set_margin_bottom(4)
    ab_bar.append(dash_lbl)

    col_b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
    lbl_b = Gtk.Label(label="END", xalign=0.5)
    lbl_b.add_css_class("loop-ab-lbl")
    col_b.append(lbl_b)
    row_b = Gtk.Box(spacing=3)

    b_minus = Gtk.Button(label="−")
    b_minus.add_css_class("loop-nudge")
    b_minus.set_focusable(False)
    b_minus.set_focus_on_click(False)
    _attach_hold_repeat(b_minus, lambda: _nudge_loop_b(-LOOP_NUDGE), active_check=lambda: _ui["loop_open"])
    row_b.append(b_minus)

    entry_b = Gtk.Entry()
    entry_b.add_css_class("edit-time")
    entry_b.set_alignment(0.5)
    entry_b.set_width_chars(7)
    entry_b.set_max_width_chars(9)
    entry_b.set_hexpand(True)
    entry_b.set_text(fmt_time_cs(song_dur))

    def _commit_loop_b(unfocus=False):
        if not _ui["loop_open"] or not _ui["song"]:
            return
        max_dur = _ui["cur_dur"] or _ui["song"][2]
        parsed = parse_time(entry_b.get_text(), max_dur)
        _, cur_b = _current_loop_bounds()
        if parsed is None:
            _update_loop_entries(force=True)
            if unfocus:
                win.set_focus(None)
            return
        if abs(parsed - cur_b) < 1e-6:
            entry_b.set_text(fmt_time_cs(cur_b))
            if unfocus:
                win.set_focus(None)
            return
        if unfocus:
            win.set_focus(None)
        _set_loop_b(parsed)

    entry_b.connect("activate", lambda _e: _commit_loop_b(unfocus=True))
    eb_focus = Gtk.EventControllerFocus()
    eb_focus.connect("leave", lambda _c: _commit_loop_b(unfocus=False))
    entry_b.add_controller(eb_focus)
    row_b.append(entry_b)

    b_plus = Gtk.Button(label="+")
    b_plus.add_css_class("loop-nudge")
    b_plus.set_focusable(False)
    b_plus.set_focus_on_click(False)
    _attach_hold_repeat(b_plus, lambda: _nudge_loop_b(LOOP_NUDGE), active_check=lambda: _ui["loop_open"])
    row_b.append(b_plus)
    col_b.append(row_b)
    ab_bar.append(col_b)
    loop_drawer.append(ab_bar)

    loop_sg_ord = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
    loop_sg_sc = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
    loop_sg_sel = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

    loop_hdr = Gtk.Box(spacing=6)
    loop_hdr.set_margin_start(7)
    loop_hdr.set_margin_end(19)
    l_ord_hdr = Gtk.Label(label="#", xalign=1)
    l_ord_hdr.add_css_class("edit-hdr")
    l_ord_hdr.set_size_request(22, -1)
    loop_sg_ord.add_widget(l_ord_hdr)
    loop_hdr.append(l_ord_hdr)
    l_sc_hdr = Gtk.Label(label="SCENE", xalign=0.5)
    l_sc_hdr.add_css_class("edit-hdr")
    l_sc_hdr.set_size_request(28, -1)
    loop_sg_sc.add_widget(l_sc_hdr)
    loop_hdr.append(l_sc_hdr)
    l_rng_hdr = Gtk.Label(label="RANGE", xalign=0.5, hexpand=True)
    l_rng_hdr.add_css_class("edit-hdr")
    loop_hdr.append(l_rng_hdr)
    l_sel_sp = Gtk.Box()
    l_sel_sp.set_size_request(26, -1)
    loop_sg_sel.add_widget(l_sel_sp)
    loop_hdr.append(l_sel_sp)
    loop_drawer.append(loop_hdr)

    loop_scroll = Gtk.ScrolledWindow()
    loop_scroll.add_css_class("edit-scroll")
    loop_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    loop_scroll.set_overlay_scrolling(True)
    loop_scroll.set_kinetic_scrolling(False)
    loop_scroll.set_propagate_natural_height(True)
    loop_scroll.set_max_content_height(510)
    loop_scroll.set_focusable(False)
    loop_rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    loop_rows_box.set_margin_end(12)
    loop_scroll.set_child(loop_rows_box)
    loop_drawer.append(loop_scroll)
    panel.append(loop_drawer)

    _ui["play_btn"] = play_btn
    _ui["play_icon"] = play_icon
    _ui["mode_btns"] = mode_btns
    _ui["mode_icons"] = mode_icons
    _ui["time_cur"] = time_cur
    _ui["time_tot"] = time_tot
    _ui["timeline"] = timeline
    _ui["vol_btn"] = vol_btn
    _ui["vol_icon"] = vol_icon
    _ui["vol_scale"] = scale
    _ui["vol_pct"] = vol_pct
    _ui["vol_drawer"] = vol_drawer
    _ui["vol_open"] = False
    _ui["vol_dragging"] = False
    _ui["loop_btn"] = loop_btn
    _ui["loop_icon"] = loop_icon
    _ui["loop_drawer"] = loop_drawer
    _ui["loop_rows_box"] = loop_rows_box
    _ui["loop_sgs"] = (loop_sg_ord, loop_sg_sc, loop_sg_sel)
    _ui["loop_a_entry"] = entry_a
    _ui["loop_b_entry"] = entry_b
    _ui["loop_start_idx"] = None
    _ui["loop_end_idx"] = None
    _ui["loop_open"] = False
    _ui["loop_range"] = None
    _ui["auto_btn"] = auto_btn
    _ui["auto_icon"] = auto_icon
    _ui["edit_btn"] = edit_btn
    _ui["edit_icon"] = edit_icon
    _ui["edit_drawer"] = edit_drawer
    _ui["edit_scroll"] = edit_scroll
    _ui["edit_rows_box"] = edit_rows_box
    _ui["edit_sgs"] = (sg_ord, sg_sc, sg_del)
    _ui["edit_open"] = False
    _ui["loop_scroll"] = loop_scroll
    _ui["tabs_btn"] = tabs_btn
    _ui["tabs_icon"] = tabs_icon
    _ui["tabs_drawer"] = tabs_drawer
    _ui["tab_canvas"] = tab_canvas
    _ui["tabs_scroll"] = tabs_scroll
    _ui["tab_parts_open"] = False
    _ui["tab_part_btn"] = tab_part_btn
    _ui["tab_parts_box"] = tab_parts_box
    _ui["tab_parts_list"] = tab_parts_list
    _ui["tab_follow_btn"] = tab_follow_btn
    _ui["tab_follow_icon"] = tab_follow_icon
    _ui["tab_open_url_btn"] = tab_open_url_btn
    _ui["tab_setup_open_btn"] = setup_open_btn
    _ui["tab_url_entry"] = tab_url_entry
    _ui["tab_url_setup_entry"] = tab_url_setup_entry
    _ui["tab_settings_btn"] = tab_settings_btn
    _ui["tab_settings_icon"] = tab_settings_icon
    _ui["tab_settings_box"] = tab_settings_box
    _ui["tab_setup_box"] = tab_setup_box
    _ui["tab_loaded_box"] = tab_loaded_box
    _ui["tab_unroll_btn"] = tab_unroll_btn
    _ui["tab_offset_entry"] = tab_offset_entry
    _ui["tab_anchors_box"] = tab_anchors_box
    _ui["tab_status_lbl"] = tab_status_lbl
    player_overlay = Gtk.Overlay()
    player_overlay.set_child(panel)
    tl_hover_lbl = Gtk.Label(label="")
    tl_hover_lbl.add_css_class("tl-hover-pill")
    tl_hover_lbl.set_halign(Gtk.Align.START)
    tl_hover_lbl.set_valign(Gtk.Align.START)
    tl_hover_lbl.set_can_target(False)
    tl_hover_lbl.set_visible(False)
    player_overlay.add_overlay(tl_hover_lbl)
    player_overlay.set_measure_overlay(tl_hover_lbl, False)
    player_overlay.add_overlay(vol_drawer)
    player_overlay.set_measure_overlay(vol_drawer, False)
    _ui["player_overlay"] = player_overlay
    _ui["tl_hover_lbl"] = tl_hover_lbl
    _ui["tabs_open"] = False
    _ui["tabs_settings_open"] = False
    _refresh_player_widgets()
    _ensure_timer()
    return player_overlay


def _render_song_info(song_info, x, y, width, height, monitor, bank_changed=False, preset_changed=False, force_rebuild=False):
    slug, title, song_dur, tracks, timelines_tuple, default_inst, linked_tuple = song_info
    timelines_dict = dict(timelines_tuple)
    linked_dict = dict(linked_tuple)
    layout_key = (slug, title, song_dur, tracks)
    pos_key = (x, y, width, height, monitor)
    if not force_rebuild and _ui["layout"] == layout_key:
        _ui["timelines"] = timelines_dict
        _ui["linked_presets"] = linked_dict
        if bank_changed:
            _ui["bank_inst"] = default_inst
            _ui["timeline_inst"] = default_inst
        active_markers = _ui["timelines"].get(_ui["timeline_inst"], ())
        song = (slug, title, song_dur, tracks, active_markers)
        if _ui["song"] != song:
            _ui["song"] = song
            _ui["auto_last_key"] = None
            if _ui["auto_btn"] is not None:
                _ui["auto_btn"].set_visible(bool(song[4]))
            _sync_loop_after_markers()
            if _ui["edit_open"] and not isinstance(win.get_focus(), Gtk.Editable):
                _rebuild_edit_rows()
            if _ui["loop_open"]:
                _rebuild_loop_rows()
        if bank_changed:
            _set_mix_inst(default_inst)
        if _ui["songs_open"]:
            _rebuild_songs_rows()
        _refresh_player_widgets()
        if _ui["pos"] != pos_key:
            _position(x, y, width, height, *_ui["size"])
            _ui["pos"] = pos_key
        if preset_changed and _ui["auto_switch"] and song[4]:
            GLib.timeout_add(200, lambda: (_maybe_auto_switch(force=True), False)[1])
        if preset_changed and _ui["tab_score"] is not None:
            pref = get_preset_tab_part(_ui["preset_uuid"])
            if pref is not None and 0 <= pref < len(_ui["tab_score"].parts):
                _ui["tab_part_idx"] = pref
                _recompute_tab_slots()
                if _ui["tabs_open"]:
                    _refresh_tabs_widgets()
        if not win.get_visible():
            win.set_visible(True)
        return

    _ui["timelines"] = timelines_dict
    _ui["linked_presets"] = linked_dict
    _ui["bank_inst"] = default_inst
    _ui["timeline_inst"] = default_inst
    _ui["mix_inst"] = song_store.pick_default_mix_instrument(default_inst, [m for m, _ in tracks])
    song = (slug, title, song_dur, tracks, _ui["timelines"].get(_ui["timeline_inst"], ()))

    _cancel_vol_hide_timer()
    _stop_nudge_repeat()
    _stop_tab_anim()
    _cancel_width_save_timer()
    player.clear_ab_loop()
    _ui["play_btn"] = None
    _ui["play_icon"] = None
    _ui["mode_btns"] = {}
    _ui["mode_icons"] = {}
    _ui["songs_open"] = False
    _ui["songs_btn"] = None
    _ui["app_settings_open"] = False
    _ui["app_settings_btn"] = None
    _ui["app_settings_icon"] = None
    _ui["app_settings_drawer"] = None
    _ui["width_scale"] = None
    _ui["width_val_lbl"] = None
    _ui["width_preset_btns"] = []
    _ui["height_scale"] = None
    _ui["height_val_lbl"] = None
    _ui["height_preset_btns"] = []
    _ui["songs_drawer"] = None
    _ui["songs_scroll"] = None
    _ui["songs_rows_box"] = None
    _ui["songs_link_box"] = None
    _ui["songs_expand"] = None
    _ui["card_overlay"] = None
    _ui["time_cur"] = None
    _ui["time_tot"] = None
    _ui["timeline"] = None
    _ui["player_overlay"] = None
    _ui["tl_hover_lbl"] = None
    _ui["vol_btn"] = None
    _ui["vol_icon"] = None
    _ui["vol_scale"] = None
    _ui["vol_pct"] = None
    _ui["vol_drawer"] = None
    _ui["vol_open"] = False
    _ui["vol_dragging"] = False
    _ui["loop_btn"] = None
    _ui["loop_icon"] = None
    _ui["loop_drawer"] = None
    _ui["loop_rows_box"] = None
    _ui["loop_sgs"] = None
    _ui["loop_a_entry"] = None
    _ui["loop_b_entry"] = None
    _ui["loop_start_idx"] = None
    _ui["loop_end_idx"] = None
    _ui["loop_open"] = False
    _ui["loop_range"] = None
    _ui["auto_btn"] = None
    _ui["auto_icon"] = None
    _ui["edit_btn"] = None
    _ui["edit_icon"] = None
    _ui["edit_drawer"] = None
    _ui["edit_scroll"] = None
    _ui["edit_rows_box"] = None
    _ui["edit_sgs"] = None
    _ui["edit_open"] = False
    _ui["loop_scroll"] = None
    _ui["tabs_open"] = False
    _ui["tabs_settings_open"] = False
    _ui["tabs_btn"] = None
    _ui["tabs_icon"] = None
    _ui["tabs_drawer"] = None
    _ui["tab_canvas"] = None
    _ui["tabs_scroll"] = None
    _ui["tab_score"] = None
    _ui["tab_score_key"] = None
    _ui["tab_view_sig"] = None
    _ui["tab_base_slots"] = []
    _ui["tab_slots"] = []
    _ui["tab_part_idx"] = 0
    _ui["tab_parts_open"] = False
    _ui["tab_part_btn"] = None
    _ui["tab_parts_box"] = None
    _ui["tab_parts_list"] = None
    _ui["tab_follow_btn"] = None
    _ui["tab_follow_icon"] = None
    _ui["tab_open_url_btn"] = None
    _ui["tab_setup_open_btn"] = None
    _ui["tab_url_entry"] = None
    _ui["tab_url_setup_entry"] = None
    _ui["tab_settings_btn"] = None
    _ui["tab_settings_icon"] = None
    _ui["tab_settings_box"] = None
    _ui["tab_setup_box"] = None
    _ui["tab_loaded_box"] = None
    _ui["tab_unroll_btn"] = None
    _ui["tab_offset_entry"] = None
    _ui["tab_anchors_box"] = None
    _ui["tab_status_lbl"] = None
    _ui["auto_last_key"] = None
    _ui["hover_x"] = None
    _ui["dragging"] = False
    _ui["song"] = song

    init_card_w = max(MIN_CARD_W, min(MAX_CARD_W, int(_ui["card_width"])))
    init_card_h = max(MIN_CARD_H, min(MAX_CARD_H, int(_ui["card_height"])))
    init_inner_w = max(320, init_card_w - CARD_PAD_X)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    for side in ["top", "bottom", "start", "end"]:
        getattr(box, "set_margin_" + side)(16)
    box.set_size_request(init_inner_w, -1)
    _ui["root_box"] = box

    songs_btn = Gtk.Button(label=f"{song[1]} ▾")
    songs_btn.add_css_class("song-btn")
    songs_btn.set_halign(Gtk.Align.CENTER)
    songs_btn.set_focusable(False)
    songs_btn.set_focus_on_click(False)
    songs_btn.connect("clicked", lambda _b: _set_songs_open(not _ui["songs_open"]))
    btn_child = songs_btn.get_child()
    if isinstance(btn_child, Gtk.Label):
        btn_child.set_justify(Gtk.Justification.CENTER)
        btn_child.set_wrap(True)
        btn_child.set_max_width_chars(26)
    _ui["songs_btn"] = songs_btn

    app_settings_btn = Gtk.Button()
    app_settings_btn.add_css_class("app-settings-btn")
    app_settings_btn.set_valign(Gtk.Align.CENTER)
    app_settings_btn.set_focusable(False)
    app_settings_btn.set_focus_on_click(False)
    app_settings_icon = Gtk.DrawingArea()
    app_settings_icon.set_content_width(16)
    app_settings_icon.set_content_height(16)
    app_settings_icon.set_halign(Gtk.Align.CENTER)
    app_settings_icon.set_valign(Gtk.Align.CENTER)
    app_settings_icon.set_draw_func(lambda _a, cr, w, h: _draw_gear_icon_state(cr, w, h, _ui["app_settings_open"]))
    app_settings_btn.set_child(app_settings_icon)
    app_settings_btn.connect("clicked", lambda _b: _set_app_settings_open(not _ui["app_settings_open"]))
    _ui["app_settings_btn"] = app_settings_btn
    _ui["app_settings_icon"] = app_settings_icon

    header_row = Gtk.CenterBox(hexpand=True)
    header_row.set_center_widget(songs_btn)
    header_row.set_end_widget(app_settings_btn)
    box.append(header_row)

    app_settings_drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    app_settings_drawer.add_css_class("app-settings-drawer")
    app_settings_drawer.set_halign(Gtk.Align.END)
    app_settings_drawer.set_valign(Gtk.Align.START)
    app_settings_drawer.set_margin_end(16)
    app_settings_drawer.set_size_request(272, -1)
    app_settings_drawer.set_visible(False)

    width_hdr = Gtk.Box(spacing=8)
    width_title = Gtk.Label(label="WINDOW WIDTH", xalign=0.0, hexpand=True)
    width_title.add_css_class("edit-hdr")
    width_val_lbl = Gtk.Label(label=f"{init_card_w} px", xalign=1.0)
    width_val_lbl.add_css_class("width-val")
    width_val_lbl.set_width_chars(7)
    width_hdr.append(width_title)
    width_hdr.append(width_val_lbl)
    app_settings_drawer.append(width_hdr)

    width_ctrl = Gtk.Box(spacing=6)
    w_minus = Gtk.Button(label="−")
    w_minus.add_css_class("loop-nudge")
    w_minus.set_focusable(False)
    w_minus.set_focus_on_click(False)
    _attach_hold_repeat(
        w_minus,
        lambda: _set_card_width(_ui["card_width"] - 20, save_now=False),
        active_check=lambda: _ui["app_settings_open"],
    )
    width_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, float(MIN_CARD_W), float(MAX_CARD_W), 10.0)
    width_scale.add_css_class("vol-scale")
    width_scale.set_hexpand(True)
    width_scale.set_draw_value(False)
    width_scale.set_focusable(False)
    width_scale.set_value(float(init_card_w))

    def _on_width_scale_changed(sc):
        if _ui["syncing_width"]:
            return
        _set_card_width(int(round(sc.get_value())), save_now=False)

    width_scale.connect("value-changed", _on_width_scale_changed)
    w_plus = Gtk.Button(label="+")
    w_plus.add_css_class("loop-nudge")
    w_plus.set_focusable(False)
    w_plus.set_focus_on_click(False)
    _attach_hold_repeat(
        w_plus,
        lambda: _set_card_width(_ui["card_width"] + 20, save_now=False),
        active_check=lambda: _ui["app_settings_open"],
    )
    width_ctrl.append(w_minus)
    width_ctrl.append(width_scale)
    width_ctrl.append(w_plus)
    app_settings_drawer.append(width_ctrl)

    preset_row = Gtk.Box(spacing=4, homogeneous=True)
    width_preset_btns = []
    for pw in WIDTH_PRESETS:
        pb = Gtk.Button(label=str(pw))
        pb.add_css_class("width-preset")
        if pw == init_card_w:
            pb.add_css_class("width-preset-on")
        pb.set_focusable(False)
        pb.set_focus_on_click(False)
        pb.connect("clicked", lambda _b, w=pw: _set_card_width(w, save_now=True))
        preset_row.append(pb)
        width_preset_btns.append((pw, pb))
    app_settings_drawer.append(preset_row)

    sep = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
    sep.add_css_class("settings-sep")
    app_settings_drawer.append(sep)

    height_hdr = Gtk.Box(spacing=8)
    height_title = Gtk.Label(label="WINDOW HEIGHT", xalign=0.0, hexpand=True)
    height_title.add_css_class("edit-hdr")
    height_val_lbl = Gtk.Label(label=f"{init_card_h} px", xalign=1.0)
    height_val_lbl.add_css_class("width-val")
    height_val_lbl.set_width_chars(7)
    height_hdr.append(height_title)
    height_hdr.append(height_val_lbl)
    app_settings_drawer.append(height_hdr)

    height_ctrl = Gtk.Box(spacing=6)
    h_minus = Gtk.Button(label="−")
    h_minus.add_css_class("loop-nudge")
    h_minus.set_focusable(False)
    h_minus.set_focus_on_click(False)
    _attach_hold_repeat(
        h_minus,
        lambda: _set_card_height(_ui["card_height"] - 20, save_now=False),
        active_check=lambda: _ui["app_settings_open"],
    )
    height_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, float(MIN_CARD_H), float(MAX_CARD_H), 10.0)
    height_scale.add_css_class("vol-scale")
    height_scale.set_hexpand(True)
    height_scale.set_draw_value(False)
    height_scale.set_focusable(False)
    height_scale.set_value(float(init_card_h))

    def _on_height_scale_changed(sc):
        if _ui["syncing_height"]:
            return
        _set_card_height(int(round(sc.get_value())), save_now=False)

    height_scale.connect("value-changed", _on_height_scale_changed)
    h_plus = Gtk.Button(label="+")
    h_plus.add_css_class("loop-nudge")
    h_plus.set_focusable(False)
    h_plus.set_focus_on_click(False)
    _attach_hold_repeat(
        h_plus,
        lambda: _set_card_height(_ui["card_height"] + 20, save_now=False),
        active_check=lambda: _ui["app_settings_open"],
    )
    height_ctrl.append(h_minus)
    height_ctrl.append(height_scale)
    height_ctrl.append(h_plus)
    app_settings_drawer.append(height_ctrl)

    h_preset_row = Gtk.Box(spacing=4, homogeneous=True)
    height_preset_btns = []
    for ph in HEIGHT_PRESETS:
        pb = Gtk.Button(label=str(ph))
        pb.add_css_class("width-preset")
        if ph == init_card_h:
            pb.add_css_class("width-preset-on")
        pb.set_focusable(False)
        pb.set_focus_on_click(False)
        pb.connect("clicked", lambda _b, h=ph: _set_card_height(h, save_now=True))
        h_preset_row.append(pb)
        height_preset_btns.append((ph, pb))
    app_settings_drawer.append(h_preset_row)

    _ui["app_settings_drawer"] = app_settings_drawer
    _ui["width_scale"] = width_scale
    _ui["width_val_lbl"] = width_val_lbl
    _ui["width_preset_btns"] = width_preset_btns
    _ui["height_scale"] = height_scale
    _ui["height_val_lbl"] = height_val_lbl
    _ui["height_preset_btns"] = height_preset_btns

    songs_drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    songs_drawer.add_css_class("songs-drawer")
    songs_drawer.set_halign(Gtk.Align.CENTER)
    songs_drawer.set_valign(Gtk.Align.START)
    songs_drawer.set_size_request(460, -1)
    songs_drawer.set_visible(False)
    songs_scroll = Gtk.ScrolledWindow()
    songs_scroll.add_css_class("edit-scroll")
    songs_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    songs_scroll.set_overlay_scrolling(True)
    songs_scroll.set_kinetic_scrolling(False)
    songs_scroll.set_propagate_natural_height(True)
    songs_scroll.set_max_content_height(260)
    songs_scroll.set_focusable(False)
    songs_rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    songs_scroll.set_child(songs_rows_box)
    songs_drawer.append(songs_scroll)

    songs_link_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    songs_link_box.set_visible(False)
    songs_drawer.append(songs_link_box)
    _ui["songs_drawer"] = songs_drawer
    _ui["songs_scroll"] = songs_scroll
    _ui["songs_rows_box"] = songs_rows_box
    _ui["songs_link_box"] = songs_link_box

    box.append(_build_player(song))

    card_overlay = Gtk.Overlay()
    card_overlay.set_child(box)
    card_overlay.add_overlay(songs_drawer)
    card_overlay.set_measure_overlay(songs_drawer, False)
    card_overlay.add_overlay(app_settings_drawer)
    card_overlay.set_measure_overlay(app_settings_drawer, False)
    _ui["card_overlay"] = card_overlay

    win.set_child(card_overlay)
    _, nat_w, _, _ = box.measure(Gtk.Orientation.HORIZONTAL, -1)
    card_w = max(init_card_w, nat_w + 2)
    _, nat_h, _, _ = box.measure(Gtk.Orientation.VERTICAL, card_w)
    card_h = max(140, nat_h + 2)
    _ui["layout"] = layout_key
    _ui["pos"] = pos_key
    _ui["size"] = (card_w, card_h)
    win.set_default_size(card_w, -1)
    _position(x, y, width, height, card_w, card_h)
    win.set_visible(True)


def show(active_preset, preset_song, x, y, width, height, monitor):
    preset_uuid, _preset_name, bank_name = active_preset
    prev_uuid = _ui["preset_uuid"]
    # Zero-I/O fast path when returning to the workspace with the same preset & unchanged songs.json.
    if (
        not win.get_visible()
        and _ui["song"] is not None
        and preset_uuid == prev_uuid
        and _mtime(songs_file) == _songs_cache[0]
    ):
        pos_key = (x, y, width, height, monitor)
        if _ui["pos"] != pos_key:
            _position(x, y, width, height, *_ui["size"])
            _ui["pos"] = pos_key
        win.set_visible(True)
        _refresh_player_widgets()
        if _ui["tabs_open"] and _ui["cur_playing"]:
            _ensure_tab_anim_timer()
        return

    preset_changed = bool(preset_uuid and preset_uuid != prev_uuid)
    _ui["preset_uuid"] = preset_uuid
    _ui["active_preset"] = active_preset
    _ui["active_preset_linked_slug"] = preset_song[0] if preset_song else ""
    bank_inst = song_store.infer_instrument_from_bank(bank_name)

    song_info = None
    if preset_changed and preset_song is not None:
        _ui["manual_slug"] = None
        song_info = preset_song
    elif _ui["manual_slug"]:
        song_info = find_song_by_slug(_ui["manual_slug"], default_inst=_ui["timeline_inst"])
        if song_info is None:
            _ui["manual_slug"] = None
    if song_info is None and preset_song is not None:
        song_info = preset_song
    if song_info is None and _ui["song"] is not None:
        song_info = find_song_by_slug(_ui["song"][0], default_inst=bank_inst)
    if song_info is None:
        all_songs = song_store.list_playable_songs(load_songs_config(), songs_dir, all_presets_list())
        if all_songs:
            song_info = find_song_by_slug(all_songs[0]["slug"], default_inst=bank_inst)
    if not song_info:
        _set_visible(False)
        return

    bank_changed = bool(preset_changed and preset_song is not None and song_info[5] != _ui["bank_inst"])
    _render_song_info(
        song_info,
        x,
        y,
        width,
        height,
        monitor,
        bank_changed=bank_changed,
        preset_changed=preset_changed,
    )


threading.Thread(target=watch, daemon=True).start()
loop.run()
