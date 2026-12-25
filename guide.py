import atexit
import difflib
import fcntl
import io
import json
import math
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk4LayerShell", "1.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell as Layer
from PIL import Image, ImageOps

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
_songs_cache = (None, {"preset_links": {}, "songs": []})
_midi_cache = (None, {1: 0, 2: 1, 3: 2, 4: 3})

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


def load_songs_config():
    global _songs_cache
    mt = _mtime(songs_file)
    if _songs_cache[0] == mt:
        return _songs_cache[1]
    cfg = {"preset_links": {}, "songs": []}
    try:
        if songs_file.exists():
            raw = json.loads(songs_file.read_bytes())
            cfg = {
                "preset_links": raw.get("preset_links") or {},
                "songs": raw.get("songs") or [],
            }
    except (OSError, ValueError, AttributeError):
        pass
    _songs_cache = (mt, cfg)
    return cfg


def find_song(preset_name, preset_uuid):
    cfg = load_songs_config()
    songs = cfg["songs"]
    entry = None
    linked_slug = cfg["preset_links"].get(preset_uuid)
    if linked_slug:
        entry = next((s for s in songs if s.get("slug") == linked_slug), None)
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
    raw_tracks = entry.get("tracks") or {}
    tracks = []
    for mode in ("full", "no_bass", "bass"):
        rel = raw_tracks.get(mode)
        if not rel:
            continue
        p = (songs_dir / rel).resolve()
        if p.is_file():
            tracks.append((mode, str(p)))
    if not any(m == "full" for m, _ in tracks):
        return None
    dur = float(entry.get("duration") or 0.0)
    markers = []
    for item in entry.get("timeline") or []:
        try:
            t = float(item["time"])
            sc = int(item["scene"])
            lbl = str(item.get("label") or f"Scene {sc}")
            markers.append((t, sc, lbl))
        except (KeyError, TypeError, ValueError):
            continue
    markers.sort(key=lambda m: (m[0], m[1]))
    slug = str(entry.get("slug") or "")
    title = str(entry.get("title") or slug)
    return (slug, title, dur, tuple(tracks), tuple(markers))


def save_song_timeline(slug, markers):
    global _songs_cache
    sorted_markers = sorted(
        [(float(t), int(sc), str(lbl or f"Scene {int(sc)}")) for t, sc, lbl in markers],
        key=lambda m: (m[0], m[1]),
    )
    payload_timeline = [
        {
            "time": int(round(t)) if abs(t - round(t)) < 1e-6 else round(float(t), 2),
            "scene": int(sc),
            "label": str(lbl or f"Scene {int(sc)}"),
        }
        for t, sc, lbl in sorted_markers
    ]
    try:
        raw = json.loads(songs_file.read_bytes())
        songs = raw.get("songs") or []
        for entry in songs:
            if entry.get("slug") == slug:
                entry["timeline"] = payload_timeline
                break
        tmp = songs_file.with_suffix(".tmp.json")
        tmp.write_text(json.dumps(raw, indent=2) + "\n")
        tmp.replace(songs_file)
        _songs_cache = (None, {"preset_links": {}, "songs": []})
    except (OSError, ValueError, AttributeError):
        pass
    return tuple(sorted_markers)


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


def load_prefs():
    try:
        if state_file.exists():
            raw = json.loads(state_file.read_bytes())
            return {"auto_switch": bool(raw.get("auto_switch", False))}
    except (OSError, ValueError, AttributeError):
        pass
    return {"auto_switch": False}


def save_prefs():
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(".tmp.json")
        tmp.write_text(json.dumps({"auto_switch": bool(_ui["auto_switch"])}, indent=2) + "\n")
        tmp.replace(state_file)
    except OSError:
        pass


class MpvPlayer:
    MODE_AID = {"full": 1, "no_bass": 2, "bass": 3}

    def __init__(self):
        self.sock_path = str(runtime_dir / "bias-guide-mpv.sock")
        self._proc = None
        self._lock = threading.Lock()
        self._gen = 0
        self._loaded_slug = None
        self._tracks = {}
        self._mode = "full"
        self._volume = 50.0
        self._muted = False
        self._playing = False
        self._pos = 0.0
        self._duration = 0.0
        self._ready = False
        self._seek_inflight = 0
        self._seek_seq = 0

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
            self._duration = float(fallback_duration or 0.0)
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
            for mode_key, title in (("no_bass", "No Bass"), ("bass", "Bass")):
                p = tracks.get(mode_key)
                if not p:
                    continue
                with self._lock:
                    if gen != self._gen:
                        return
                self._ipc("audio-add", p, "auto", title, timeout=1.5)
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
            self._ipc("set_property", "aid", aid)
            self._ipc("set_property", "pause", True)

        threading.Thread(target=_worker, daemon=True).start()

    def set_mode(self, mode):
        with self._lock:
            if mode not in self._tracks:
                return
            self._mode = mode
            ready = self._ready
            aid = getattr(self, "_mode_aid", self.MODE_AID).get(mode)
        if ready and aid is not None:
            threading.Thread(target=lambda: self._ipc("set_property", "aid", aid), daemon=True).start()

    def toggle_play(self):
        with self._lock:
            if not self._ready:
                return
            want_play = not self._playing
            at_end = self._duration > 1.0 and self._pos >= self._duration - 0.5
            self._playing = want_play
            if want_play and at_end:
                self._pos = 0.0

        def _do():
            if want_play and at_end:
                self._ipc("seek", 0.0, "absolute", "exact")
            self._ipc("set_property", "pause", not want_play)

        threading.Thread(target=_do, daemon=True).start()

    def seek(self, sec):
        with self._lock:
            dur = self._duration
            target = max(0.0, min(sec, max(0.0, dur - 0.1))) if dur > 0 else max(0.0, sec)
            self._pos = target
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
            cached = (self._playing, self._pos, self._duration, self._mode)
        if not ready or not self._alive():
            return cached
        pos_r = self._ipc("get_property", "time-pos", timeout=0.12)
        pause_r = self._ipc("get_property", "pause", timeout=0.12)
        eof_r = self._ipc("get_property", "eof-reached", timeout=0.12)
        with self._lock:
            if self._seek_inflight == 0 and pos_r and pos_r.get("error") == "success" and pos_r.get("data") is not None:
                self._pos = float(pos_r["data"])
            if pause_r and pause_r.get("error") == "success" and pause_r.get("data") is not None:
                self._playing = not bool(pause_r["data"])
            if eof_r and eof_r.get("error") == "success" and bool(eof_r.get("data")):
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
    _set_kbd_focus(False)
    player.stop_and_close()
    loop.quit()


_HYPR_WAKE_PREFIXES = (
    "workspace>>",
    "workspacev2>>",
    "focusedmon>>",
    "focusedmonv2>>",
    "activespecial>>",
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


def watch():
    wake_ev = threading.Event()
    threading.Thread(target=_watch_hypr_events, args=(wake_ev,), daemon=True).start()
    last = None
    missing = time.monotonic()
    previous = None
    found = None
    last_geom = None
    miss_count = 0
    while True:
        sleep_s = 0.08
        try:
            clients = hypr_json("clients")
            w = next(
                (c for c in clients if c.get("class", "").lower() == "bias fx 2_x64.exe" and c["size"][0] >= 650),
                None,
            )
            if not w:
                GLib.idle_add(_set_visible, False)
                previous = found = last = last_geom = None
                miss_count = 0
                if time.monotonic() - missing > 30:
                    if not any(c.get("class", "").lower() == "bias fx 2_x64.exe" for c in clients):
                        GLib.idle_add(shutdown)
                        return
                    missing = time.monotonic()
                time.sleep(1.0)
                continue
            missing = time.monotonic()
            ws = hypr_json("activeworkspace")
            rects = monitor_rects()
            geom = (w["at"][0], w["at"][1], w["size"][0], w["size"][1])
            if w.get("workspace", {}).get("id") != ws.get("id") or w.get("hidden") or not rect_overlaps_any(*geom, rects):
                GLib.idle_add(_set_visible, False)
                previous = None
                last_geom = None
                wake_ev.wait(0.45)
                wake_ev.clear()
                continue
            moving = last_geom is not None and geom != last_geom
            returning = previous is None and found is not None
            last_geom = geom
            if (moving or returning) and found is not None:
                sleep_s = 0.016 if moving else 0.08
            else:
                act = hypr_json("activewindow")
                focused = act.get("address") == w.get("address")
                try:
                    title, t_vis = readtitle(w, rects)
                except (OSError, ValueError, subprocess.SubprocessError):
                    title, t_vis = None, False
                if t_vis and title is not None:
                    sig_im = title.resize((180, 26), Image.Resampling.NEAREST)
                    signature = sig_im.point(lambda p: 255 if p < 120 else 0).tobytes()
                    if signature == last and found is not None:
                        miss_count = 0
                    else:
                        resolved = resolve(ocr(title), index())
                        if resolved:
                            found = resolved
                            last = signature
                            miss_count = 0
                        elif focused:
                            miss_count += 1
                            if miss_count >= 4:
                                found = None
                                last = signature
                elif found is not None:
                    miss_count = 0
            preset_uuid = found[1].name if found else ""
            song = find_song(found[0], preset_uuid) if found else None
            state = (
                preset_uuid,
                song,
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
            GLib.idle_add(_set_visible, False)
            previous = last = last_geom = None
            sleep_s = 0.45
        wake_ev.wait(sleep_s)
        wake_ev.clear()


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
.play-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 36px; min-height: 30px; padding: 0; }
.play-btn:hover { background: #383838; color: #efefef; }
.play-btn.playing { background: #ea9e24; color: #141414; }
.step-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 28px; min-height: 30px; padding: 0; }
.step-btn:hover { background: #383838; color: #efefef; }
.seg-group { background: #161616; border-radius: 8px; padding: 2px; }
.seg-btn { background: transparent; color: #b0b0b0; border-radius: 6px; font-size: 12px; font-weight: bold; min-height: 26px; padding: 0 10px; }
.seg-btn:hover { color: #efefef; background: #2a2a2a; }
.seg-btn:disabled { color: #555555; }
.seg-btn.seg-on { background: #ea9e24; color: #141414; }
.tcode { font: 600 11px monospace; color: #888888; }
.vol-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 28px; min-height: 30px; padding: 0; }
.vol-btn:hover { background: #383838; color: #efefef; }
.vol-btn.muted { background: #2c2c2c; color: #b0b0b0; }
.vol-btn.muted:hover { background: #383838; color: #efefef; }
.vol-btn.vol-open { background: #ea9e24; color: #141414; }
.vol-btn.vol-open:hover { background: #f0ab3a; color: #141414; }
.auto-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 28px; min-height: 30px; padding: 0; }
.auto-btn:hover { background: #383838; color: #efefef; }
.auto-btn.auto-on { background: #ea9e24; color: #141414; }
.vol-drawer { background: #161616; border-radius: 8px; padding: 5px 10px; }
.vol-pct { font: 600 10px monospace; color: #888888; padding: 0; margin: 0; }
.vol-scale { padding: 0; margin: 0; min-height: 16px; border: none; outline: none; }
.vol-scale contents { padding: 0; margin: 0; border: none; }
.vol-scale trough { background: #161616; border: none; outline: none; box-shadow: none; border-radius: 2px; min-height: 4px; margin: 0; }
.vol-scale highlight { background: #ea9e24; border: none; box-shadow: none; border-radius: 2px; min-height: 4px; }
.vol-scale slider { background: #b0b0b0; border: none; outline: none; box-shadow: none; border-radius: 50%; min-width: 10px; min-height: 10px; margin: -3px 0; }
.vol-scale slider:hover { background: #dcdcdc; }
.edit-btn { background: #2c2c2c; color: #b0b0b0; border-radius: 8px; min-width: 28px; min-height: 30px; padding: 0; }
.edit-btn:hover { background: #383838; color: #efefef; }
.edit-btn.edit-on { background: #ea9e24; color: #141414; }
.edit-btn.edit-on:hover { background: #f0ab3a; color: #141414; }
.edit-drawer { background: #161616; border-radius: 8px; padding: 8px 10px; }
.edit-hdr { font: 700 10px sans-serif; color: #6e6e6e; }
.edit-ord { font: 600 11px monospace; color: #888888; }
.edit-scene-group { background: #222222; border-radius: 6px; padding: 2px; }
.edit-sc { background: transparent; color: #888888; border-radius: 4px; font-size: 11px; font-weight: bold; min-width: 22px; min-height: 22px; padding: 0; }
.edit-sc:hover { background: #2e2e2e; color: #efefef; }
.edit-sc.sc-on-1 { background: #eb9e24; color: #141414; }
.edit-sc.sc-on-2 { background: #e07557; color: #141414; }
.edit-sc.sc-on-3 { background: #5cbdb8; color: #141414; }
.edit-sc.sc-on-4 { background: #eb5752; color: #141414; }
.edit-time { background: #222222; color: #efefef; border: 1px solid #363636; border-radius: 6px; font: 600 12px monospace; min-height: 24px; min-width: 58px; padding: 0 6px; caret-color: #ea9e24; outline: none; box-shadow: none; }
.edit-time:focus-within { border-color: #ea9e24; outline: none; box-shadow: none; }
.edit-time > text { outline: none; }
.edit-time > text > selection,
.edit-time > text > selection:focus-within,
.edit-time selection { background-color: #ea9e24; color: #141414; }
.edit-del { background: transparent; color: #888888; border-radius: 6px; font-size: 13px; font-weight: bold; min-width: 24px; min-height: 24px; padding: 0; }
.edit-del:hover { background: rgba(235, 87, 82, 0.22); color: #eb5752; }
.edit-add { background: #2c2c2c; color: #d8d8d8; border-radius: 6px; font-size: 12px; font-weight: bold; min-height: 26px; padding: 0 10px; }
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
""")
Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, 800)

loop = GLib.MainLoop()

_ui = {
    "layout": None,
    "pos": None,
    "size": (342, 220),
    "preset_uuid": "",
    "song": None,
    "play_btn": None,
    "play_icon": None,
    "mode_btns": {},
    "time_cur": None,
    "time_tot": None,
    "timeline": None,
    "vol_btn": None,
    "vol_icon": None,
    "vol_scale": None,
    "vol_pct": None,
    "vol_drawer": None,
    "vol_open": False,
    "vol_dragging": False,
    "vol_hide_timer": None,
    "auto_btn": None,
    "auto_icon": None,
    "edit_btn": None,
    "edit_icon": None,
    "edit_drawer": None,
    "edit_rows_box": None,
    "edit_sgs": None,
    "edit_open": False,
    "kbd_focused": False,
    "auto_switch": load_prefs()["auto_switch"],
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


def _is_descendant(widget, ancestor):
    if widget is None or ancestor is None:
        return False
    cur = widget
    while cur is not None:
        if cur is ancestor:
            return True
        cur = cur.get_parent()
    return False


def _set_vol_open(open_state):
    _cancel_vol_hide_timer()
    open_state = bool(open_state)
    if open_state and _ui["edit_open"]:
        _set_edit_open(False)
    _ui["vol_open"] = open_state
    drawer = _ui["vol_drawer"]
    if drawer is not None:
        drawer.set_visible(open_state)
    vol_btn = _ui["vol_btn"]
    if vol_btn is not None:
        if open_state:
            vol_btn.add_css_class("vol-open")
        else:
            vol_btn.remove_css_class("vol-open")
    if _ui["vol_icon"] is not None:
        _ui["vol_icon"].queue_draw()
    win.queue_resize()


def _set_edit_open(open_state):
    open_state = bool(open_state)
    if open_state:
        _set_vol_open(False)
        _rebuild_edit_rows()
    else:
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


def _set_visible(visible):
    if not visible:
        _set_vol_open(False)
        _set_edit_open(False)
        _set_kbd_focus(False)
    win.set_visible(visible)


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


def _apply_markers(new_markers, rebuild_rows=True, focus_time=None):
    song = _ui["song"]
    if not song:
        return
    slug, title, dur, tracks, _old_markers = song
    saved = save_song_timeline(slug, new_markers)
    _ui["song"] = (slug, title, dur, tracks, saved)
    _ui["auto_last_key"] = None
    auto_btn = _ui["auto_btn"]
    if auto_btn is not None:
        auto_btn.set_visible(bool(saved))
    _refresh_player_widgets()
    if _ui["auto_switch"] and saved:
        _maybe_auto_switch(force=True)
    if rebuild_rows:
        _rebuild_edit_rows(focus_time=focus_time)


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
        row = Gtk.Box(spacing=6)
        row.set_valign(Gtk.Align.CENTER)
        row_state = {"t": t, "sc": sc, "lbl": lbl}

        ord_lbl = Gtk.Label(label=f"{row_idx + 1}.", xalign=1)
        ord_lbl.add_css_class("edit-ord")
        ord_lbl.set_size_request(22, -1)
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

        entry = Gtk.Entry()
        entry.add_css_class("edit-time")
        entry.set_alignment(0.5)
        entry.set_width_chars(6)
        entry.set_max_width_chars(7)
        entry.set_hexpand(True)
        entry.set_text(fmt_time(t))

        def _commit_entry(unfocus=False, idx=row_idx, rs=row_state, ent=entry, rbox=row):
            if rbox.get_parent() is None or not _ui["song"]:
                return
            max_dur = _ui["cur_dur"] or _ui["song"][2]
            parsed = parse_time(ent.get_text(), max_dur)
            if parsed is None:
                ent.set_text(fmt_time(rs["t"]))
                if unfocus:
                    win.set_focus(None)
                return
            ent.set_text(fmt_time(parsed))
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

        entry.connect("activate", lambda _e, fn=_commit_entry: fn(unfocus=True))
        entry_focus = Gtk.EventControllerFocus()
        entry_focus.connect("leave", lambda _c, fn=_commit_entry: fn(unfocus=False))
        entry.add_controller(entry_focus)
        row.append(entry)

        if not focused_once and focus_time is not None and abs(t - focus_time) < 1e-6:
            focused_once = True
            GLib.idle_add(lambda e=entry: (e.grab_focus(), e.select_region(0, -1), False)[2])

        del_btn = Gtk.Button(label="×")
        del_btn.add_css_class("edit-del")
        del_btn.set_focusable(False)
        del_btn.set_focus_on_click(False)
        del_btn.set_tooltip_text("Delete scene switch")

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
    Layer.set_monitor(win, mon)
    g = mon.get_geometry()
    gap = 16
    edge = 8
    rel_x = x - g.x
    rel_y = y - g.y
    space_left = rel_x - edge
    space_right = (g.width - edge) - (rel_x + width)
    need = card_w + gap
    if space_left >= need:
        left = rel_x - card_w - gap
    elif space_right >= need:
        left = rel_x + width + gap
    elif space_right >= space_left:
        left = g.width - card_w - edge
    else:
        left = edge
    left = max(edge, min(left, g.width - card_w - edge))
    top = max(edge, min(rel_y, g.height - card_h - edge))
    Layer.set_margin(win, Layer.Edge.LEFT, int(round(left)))
    Layer.set_margin(win, Layer.Edge.TOP, int(round(top)))


def _target_scene_at(markers, pos, lead=0.12):
    if not markers:
        return None
    target = None
    for t, sc, _lbl in markers:
        if t <= pos + lead:
            target = (t, sc)
        else:
            break
    if target is None:
        return (-1.0, markers[0][1])
    return target


def _maybe_auto_switch(force=False, on_seek=False):
    if not _ui["auto_switch"] or not _ui["song"] or _ui["dragging"]:
        return
    slug, _title, _dur, _tracks, markers = _ui["song"]
    if not markers:
        return
    target = _target_scene_at(markers, _ui["cur_pos"])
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
    _refresh_player_widgets()
    if _ui["cur_playing"]:
        _maybe_auto_switch(force=True)


def _seek_by(delta):
    if not _ui["song"]:
        return
    dur = _ui["cur_dur"] or _ui["song"][2]
    target = max(0.0, min(_ui["cur_pos"] + delta, max(0.0, dur - 0.1) if dur > 0 else max(0.0, _ui["cur_pos"] + delta)))
    _ui["cur_pos"] = target
    player.seek(target)
    _refresh_player_widgets()
    _maybe_auto_switch(on_seek=True)


def _jump_marker(delta):
    song = _ui["song"]
    if not song:
        return
    markers = song[4]
    pos = _ui["cur_pos"]
    if not markers:
        if delta < 0:
            target = 0.0
        else:
            return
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
    player.seek(target)
    _refresh_player_widgets()
    _maybe_auto_switch(force=True)


def _adjust_volume(delta):
    new_vol = max(0.0, min(100.0, round(player._volume + delta)))
    if _ui["vol_scale"] is not None:
        _ui["vol_scale"].set_value(new_vol)
    else:
        player.set_volume(new_vol)


def _cycle_mode(delta):
    avail = [m for m in MODE_ORDER if m in _ui["mode_btns"] and _ui["mode_btns"][m].get_sensitive()]
    if len(avail) <= 1:
        return
    cur = _ui["cur_mode"]
    idx = avail.index(cur) if cur in avail else 0
    nxt = avail[(idx + delta) % len(avail)]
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
        if _ui["edit_open"]:
            _set_edit_open(False)
            return True
        if _ui["vol_open"]:
            _set_vol_open(False)
            return True
    if isinstance(win.get_focus(), Gtk.Editable):
        return False
    if alt:
        if k in (Gdk.KEY_h, Gdk.KEY_Left, Gdk.KEY_KP_Left):
            _cycle_mode(-1)
            return True
        if k in (Gdk.KEY_l, Gdk.KEY_Right, Gdk.KEY_KP_Right):
            _cycle_mode(1)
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
    if isinstance(win.get_focus(), Gtk.Editable):
        if not _is_descendant(picked, _ui["edit_drawer"]):
            win.set_focus(None)


_win_motion = Gtk.EventControllerMotion()
_win_motion.connect("enter", _on_win_enter)
_win_motion.connect("leave", _on_win_leave)
win.add_controller(_win_motion)

_win_click = Gtk.GestureClick()
_win_click.set_button(1)
_win_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
_win_click.connect("pressed", _on_win_capture_click)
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


def _refresh_player_widgets():
    song = _ui["song"]
    if not song or not _ui["play_btn"]:
        return
    _slug, _title, song_dur, _tracks, markers = song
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

    for m, btn in _ui["mode_btns"].items():
        if m == mode:
            btn.add_css_class("seg-on")
        else:
            btn.remove_css_class("seg-on")

    if _ui["time_cur"]:
        _ui["time_cur"].set_text(fmt_time(pos))
    if _ui["time_tot"]:
        _ui["time_tot"].set_text(fmt_time(dur))

    if _ui["timeline"]:
        _ui["timeline"].queue_draw()


def _on_tick():
    if not _ui["song"]:
        _ui["timer_id"] = None
        return False
    if _ui["dragging"]:
        _refresh_player_widgets()
        return True
    playing, pos, dur, mode = player.poll()
    _ui["cur_playing"] = playing
    _ui["cur_pos"] = pos
    if dur > 0:
        _ui["cur_dur"] = dur
    _ui["cur_mode"] = mode
    _refresh_player_widgets()
    _maybe_auto_switch()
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

    # Row 1: Full-width segmented track switch above timeline
    seg = Gtk.Box(spacing=2, hexpand=True, homogeneous=True)
    seg.add_css_class("seg-group")
    mode_btns = {}
    for m_key, m_lbl in (("full", "Full"), ("no_bass", "No Bass"), ("bass", "Bass")):
        b = Gtk.Button(label=m_lbl)
        b.add_css_class("seg-btn")
        b.set_focusable(False)
        b.set_focus_on_click(False)
        b.set_sensitive(m_key in tracks_dict)
        if m_key == player._mode:
            b.add_css_class("seg-on")

        def _on_mode(_b, mk=m_key):
            player.set_mode(mk)
            _ui["cur_mode"] = mk
            _refresh_player_widgets()

        b.connect("clicked", _on_mode)
        seg.append(b)
        mode_btns[m_key] = b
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
        _ui["cur_pos"] = _x_to_time(timeline, x)
        _refresh_player_widgets()

    def _on_drag_end(_g, off_x, _off_y):
        if not _ui["dragging"]:
            return
        _ui["dragging"] = False
        target = _x_to_time(timeline, _ui["drag_start_x"] + off_x)
        _ui["cur_pos"] = target
        player.seek(target)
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

    # Row 4: Bottom controls ([Vol] | [|◀] [◀◀] [▶] [▶▶] [▶|] | [Auto] [Edit])
    controls = Gtk.Box(spacing=0)

    vol_btn = Gtk.Button()
    vol_btn.add_css_class("vol-btn")
    vol_btn.set_focusable(False)
    vol_btn.set_focus_on_click(False)
    vol_btn.set_tooltip_text("Volume (click for slider, right-click to mute)")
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
    controls.append(vol_btn)
    controls.append(Gtk.Box(hexpand=True))

    transport = Gtk.Box(spacing=4)
    prev_btn = Gtk.Button()
    prev_btn.add_css_class("step-btn")
    prev_btn.set_focusable(False)
    prev_btn.set_focus_on_click(False)
    prev_btn.set_tooltip_text("Previous scene switch")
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
    rew_btn.set_tooltip_text(f"Seek back {int(SEEK_STEP)}s")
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
    fwd_btn.set_tooltip_text(f"Seek forward {int(SEEK_STEP)}s")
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
    next_btn.set_tooltip_text("Next scene switch")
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

    right_ctrls = Gtk.Box(spacing=4)
    auto_btn = Gtk.Button()
    auto_btn.add_css_class("auto-btn")
    auto_btn.set_focusable(False)
    auto_btn.set_focus_on_click(False)
    if _ui["auto_switch"]:
        auto_btn.add_css_class("auto-on")
    auto_btn.set_tooltip_text("Auto-switch BIAS FX 2 scenes at timeline markers (hands-free mode)")
    auto_icon = Gtk.DrawingArea()
    auto_icon.set_content_width(18)
    auto_icon.set_content_height(16)
    auto_icon.set_halign(Gtk.Align.CENTER)
    auto_icon.set_valign(Gtk.Align.CENTER)
    auto_icon.set_draw_func(_draw_auto_icon)
    auto_btn.set_child(auto_icon)
    auto_btn.connect("clicked", lambda _b: _toggle_auto())
    auto_btn.set_visible(bool(markers))
    right_ctrls.append(auto_btn)

    edit_btn = Gtk.Button()
    edit_btn.add_css_class("edit-btn")
    edit_btn.set_focusable(False)
    edit_btn.set_focus_on_click(False)
    edit_btn.set_tooltip_text("Edit scene timeline")
    edit_icon = Gtk.DrawingArea()
    edit_icon.set_content_width(18)
    edit_icon.set_content_height(16)
    edit_icon.set_halign(Gtk.Align.CENTER)
    edit_icon.set_valign(Gtk.Align.CENTER)
    edit_icon.set_draw_func(_draw_edit_icon)
    edit_btn.set_child(edit_icon)
    edit_btn.connect("clicked", lambda _b: _set_edit_open(not _ui["edit_open"]))
    right_ctrls.append(edit_btn)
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
    panel.append(vol_drawer)

    # Row 6: Collapsible timeline editor drawer (hidden by default)
    edit_drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    edit_drawer.add_css_class("edit-drawer")
    edit_drawer.set_visible(False)

    sg_ord = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
    sg_sc = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
    sg_del = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

    hdr = Gtk.Box(spacing=6)
    hdr.set_margin_end(12)
    ord_hdr = Gtk.Label(label="#", xalign=1)
    ord_hdr.add_css_class("edit-hdr")
    ord_hdr.set_size_request(22, -1)
    sg_ord.add_widget(ord_hdr)
    hdr.append(ord_hdr)
    sc_hdr = Gtk.Label(label="SCENE", xalign=0.5)
    sc_hdr.add_css_class("edit-hdr")
    sc_hdr.set_size_request(98, -1)
    sg_sc.add_widget(sc_hdr)
    hdr.append(sc_hdr)
    time_hdr = Gtk.Label(label="TIME", xalign=0.5, hexpand=True)
    time_hdr.add_css_class("edit-hdr")
    hdr.append(time_hdr)
    del_sp = Gtk.Box()
    del_sp.set_size_request(24, -1)
    sg_del.add_widget(del_sp)
    hdr.append(del_sp)
    edit_drawer.append(hdr)

    edit_scroll = Gtk.ScrolledWindow()
    edit_scroll.add_css_class("edit-scroll")
    edit_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    edit_scroll.set_overlay_scrolling(True)
    edit_scroll.set_kinetic_scrolling(False)
    edit_scroll.set_propagate_natural_height(True)
    edit_scroll.set_max_content_height(210)
    edit_rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    edit_rows_box.set_margin_end(12)
    edit_scroll.set_child(edit_rows_box)
    edit_drawer.append(edit_scroll)

    add_btn = Gtk.Button(label="+ Add")
    add_btn.add_css_class("edit-add")
    add_btn.set_focusable(False)
    add_btn.set_focus_on_click(False)
    add_btn.connect("clicked", lambda _b: _on_add_marker())
    edit_drawer.append(add_btn)
    panel.append(edit_drawer)

    _ui["play_btn"] = play_btn
    _ui["play_icon"] = play_icon
    _ui["mode_btns"] = mode_btns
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
    _ui["auto_btn"] = auto_btn
    _ui["auto_icon"] = auto_icon
    _ui["edit_btn"] = edit_btn
    _ui["edit_icon"] = edit_icon
    _ui["edit_drawer"] = edit_drawer
    _ui["edit_rows_box"] = edit_rows_box
    _ui["edit_sgs"] = (sg_ord, sg_sc, sg_del)
    _ui["edit_open"] = False
    _refresh_player_widgets()
    _ensure_timer()
    return panel


def show(preset_uuid, song, x, y, width, height, monitor):
    if not song:
        _set_visible(False)
        return
    prev_uuid = _ui["preset_uuid"]
    _ui["preset_uuid"] = preset_uuid
    layout_key = (song[0], song[1], song[2], song[3])
    pos_key = (x, y, width, height, monitor)
    if _ui["layout"] == layout_key:
        if _ui["song"] != song:
            _ui["song"] = song
            _ui["auto_last_key"] = None
            if _ui["auto_btn"] is not None:
                _ui["auto_btn"].set_visible(bool(song[4]))
            _refresh_player_widgets()
            if _ui["edit_open"] and not isinstance(win.get_focus(), Gtk.Editable):
                _rebuild_edit_rows()
        if _ui["pos"] != pos_key:
            _position(x, y, width, height, *_ui["size"])
            _ui["pos"] = pos_key
        if preset_uuid and preset_uuid != prev_uuid and _ui["auto_switch"] and song[4]:
            GLib.timeout_add(200, lambda: (_maybe_auto_switch(force=True), False)[1])
        if not win.get_visible():
            win.set_visible(True)
        return

    _cancel_vol_hide_timer()
    _ui["play_btn"] = None
    _ui["play_icon"] = None
    _ui["mode_btns"] = {}
    _ui["time_cur"] = None
    _ui["time_tot"] = None
    _ui["timeline"] = None
    _ui["vol_btn"] = None
    _ui["vol_icon"] = None
    _ui["vol_scale"] = None
    _ui["vol_pct"] = None
    _ui["vol_drawer"] = None
    _ui["vol_open"] = False
    _ui["vol_dragging"] = False
    _ui["auto_btn"] = None
    _ui["auto_icon"] = None
    _ui["edit_btn"] = None
    _ui["edit_icon"] = None
    _ui["edit_drawer"] = None
    _ui["edit_rows_box"] = None
    _ui["edit_sgs"] = None
    _ui["edit_open"] = False
    _ui["auto_last_key"] = None
    _ui["hover_x"] = None
    _ui["dragging"] = False
    _ui["song"] = song

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    for side in ["top", "bottom", "start", "end"]:
        getattr(box, "set_margin_" + side)(16)
    box.set_size_request(310, -1)

    head = Gtk.Box(spacing=8)
    box.append(head)
    song_lbl = label(head, song[1], "song", True)
    song_lbl.set_wrap(True)
    song_lbl.set_max_width_chars(22)
    close = Gtk.Button(label="×")
    close.set_valign(Gtk.Align.START)
    close.set_focusable(False)
    close.set_focus_on_click(False)
    close.connect("clicked", lambda *_: shutdown())
    head.append(close)

    box.append(_build_player(song))

    win.set_child(box)
    _, nat_w, _, _ = box.measure(Gtk.Orientation.HORIZONTAL, -1)
    card_w = max(342, nat_w + 2)
    _, nat_h, _, _ = box.measure(Gtk.Orientation.VERTICAL, card_w)
    card_h = max(140, nat_h + 2)
    _ui["layout"] = layout_key
    _ui["pos"] = pos_key
    _ui["size"] = (card_w, card_h)
    _position(x, y, width, height, card_w, card_h)
    win.set_visible(True)


threading.Thread(target=watch, daemon=True).start()
loop.run()
