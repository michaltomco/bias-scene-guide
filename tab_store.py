"""Pure-Python tab persistence and file management helpers (zero GTK imports)."""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

import gp_parser

SUPPORTED_TAB_EXTS = (".gp", ".gpx", ".gp5", ".gp4", ".gp3")


def fmt_offset(sec: float) -> str:
    val = float(sec or 0.0)
    if abs(val) < 1e-4:
        val = 0.0
    return f"{val:+.2f}s"


def parse_offset(text: str) -> float | None:
    s = str(text or "").strip().lower().rstrip("s").strip()
    if not s:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return round(max(-600.0, min(600.0, val)), 2)


def normalize_tabs_cfg(raw: dict | None) -> dict:
    if not isinstance(raw, dict):
        return {}
    anchors = []
    for item in raw.get("sync_anchors") or []:
        try:
            bar = int(item["bar"])
            pass_num = max(1, int(item.get("pass", 1)))
            t_val = round(float(item["time"]), 2)
            anchors.append({"bar": bar, "pass": pass_num, "time": t_val})
        except (KeyError, TypeError, ValueError):
            continue
    return {
        "file": str(raw.get("file") or ""),
        "songsterr_url": str(raw.get("songsterr_url") or ""),
        "default_part": int(raw["default_part"]) if raw.get("default_part") is not None else None,
        "offset": round(float(raw.get("offset") or 0.0), 2),
        "unroll_repeats": bool(raw.get("unroll_repeats", False)),
        "sync_anchors": anchors,
    }


def _clean_tabs_dict(tabs_dict: dict) -> dict:
    clean: dict = {}
    if tabs_dict.get("file"):
        clean["file"] = str(tabs_dict["file"])
    if tabs_dict.get("songsterr_url"):
        url = str(tabs_dict["songsterr_url"]).strip()
        if url:
            clean["songsterr_url"] = url
    if tabs_dict.get("default_part") is not None:
        clean["default_part"] = int(tabs_dict["default_part"])
    off = round(float(tabs_dict.get("offset") or 0.0), 2)
    if abs(off) >= 1e-4:
        clean["offset"] = off
    if tabs_dict.get("unroll_repeats"):
        clean["unroll_repeats"] = True
    anchors = []
    for a in tabs_dict.get("sync_anchors") or []:
        try:
            anchors.append({
                "bar": int(a["bar"]),
                "pass": max(1, int(a.get("pass", 1))),
                "time": round(float(a["time"]), 2),
            })
        except (KeyError, TypeError, ValueError):
            continue
    if anchors:
        clean["sync_anchors"] = anchors
    return clean


def get_song_tabs_cfg(cfg: dict, slug: str) -> dict:
    if not slug:
        return {}
    entry = next((s for s in (cfg.get("songs") or []) if s.get("slug") == slug), None)
    if not entry:
        return {}
    return normalize_tabs_cfg(entry.get("tabs"))


def get_preset_tab_part(cfg: dict, preset_uuid: str) -> int | None:
    if not preset_uuid:
        return None
    val = (cfg.get("preset_tab_parts") or {}).get(preset_uuid)
    try:
        return int(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _atomic_write_json(songs_file: Path, raw: dict) -> None:
    target = Path(songs_file).resolve()
    tmp = target.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(raw, indent=2) + "\n")
    tmp.replace(target)


def save_song_tabs(songs_file: Path, slug: str, tabs_dict: dict) -> dict:
    clean = _clean_tabs_dict(tabs_dict)
    if not slug:
        return clean
    target = Path(songs_file).resolve()
    raw = json.loads(target.read_bytes())
    for entry in raw.get("songs") or []:
        if entry.get("slug") == slug:
            if clean:
                entry["tabs"] = clean
            else:
                entry.pop("tabs", None)
            break
    _atomic_write_json(target, raw)
    return clean


def save_preset_tab_part(songs_file: Path, preset_uuid: str, part_idx: int) -> None:
    if not preset_uuid:
        return
    target = Path(songs_file).resolve()
    raw = json.loads(target.read_bytes())
    ptp = raw.setdefault("preset_tab_parts", {})
    ptp[preset_uuid] = int(part_idx)
    _atomic_write_json(target, raw)


def import_tab_file(songs_dir: Path, slug: str, src_path: Path) -> str:
    src = Path(src_path)
    ext = src.suffix.lower()
    if ext not in SUPPORTED_TAB_EXTS:
        raise gp_parser.TabParseError(f"Unsupported file type: {ext}")
    # Validate before touching destination directory
    gp_parser.parse_tab_file(src)
    dest_dir = Path(songs_dir) / slug
    dest_dir.mkdir(parents=True, exist_ok=True)
    for old in dest_dir.glob("tab.*"):
        if old.suffix.lower() in SUPPORTED_TAB_EXTS:
            try:
                old.unlink()
            except OSError:
                pass
    dest = dest_dir / f"tab{ext}"
    shutil.copy2(src, dest)
    return f"{slug}/tab{ext}"


def remove_tab_file(songs_dir: Path, rel_path: str) -> bool:
    if not rel_path:
        return False
    root = Path(songs_dir).resolve()
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return False
    if not target.is_file():
        return False
    try:
        target.unlink()
    except OSError:
        return False
    return True
