"""Pure song/mix/timeline persistence and helpers for BIAS Scene Guide.

Kept free of GTK imports so guide.py and unit tests share the same logic.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

MIX_INSTRUMENTS = (
    ("bass", "Bass"),
    ("guitar", "Guitar"),
    ("vocals", "Vocals"),
    ("drums", "Drums"),
)
MIX_INST_KEYS = ("bass", "guitar", "vocals", "drums")
MIX_INST_LABELS = dict(MIX_INSTRUMENTS)

ALL_TRACK_MODES = (
    "full",
    "no_bass",
    "bass",
    "no_guitar",
    "guitar",
    "no_vocals",
    "vocals",
    "no_drums",
    "drums",
)
TRACK_TITLES = {
    "full": "Full",
    "no_bass": "No Bass",
    "bass": "Bass",
    "no_guitar": "No Guitar",
    "guitar": "Guitar",
    "no_vocals": "No Vocals",
    "vocals": "Vocals",
    "no_drums": "No Drums",
    "drums": "Drums",
}

TIMELINE_INSTRUMENTS = (
    ("bass", "Bass"),
    ("guitar", "Guitar"),
)
TIMELINE_INST_KEYS = ("bass", "guitar")


def infer_instrument_from_bank(bank_name: str) -> str:
    """Default to 'guitar' for guitar banks, 'bass' otherwise."""
    return "guitar" if "guitar" in str(bank_name or "").lower() else "bass"


def parse_markers(raw_list) -> tuple[tuple[float, int, str], ...]:
    """Parse and sort a raw list of timeline marker dicts."""
    markers = []
    for item in raw_list or []:
        try:
            t = float(item["time"])
            sc = int(item["scene"])
            lbl = str(item.get("label") or f"Scene {sc}")
            markers.append((t, sc, lbl))
        except (KeyError, TypeError, ValueError):
            continue
    markers.sort(key=lambda m: (m[0], m[1]))
    return tuple(markers)


def parse_song_timelines(entry: dict) -> tuple[tuple[str, tuple], ...]:
    """Return (('bass', (...)), ('guitar', (...))) supporting legacy 'timeline'."""
    raw_tls = entry.get("timelines")
    if isinstance(raw_tls, dict):
        bass = parse_markers(raw_tls.get("bass") or [])
        guitar = parse_markers(raw_tls.get("guitar") or [])
    else:
        bass = parse_markers(entry.get("timeline") or [])
        guitar = ()
    return (("bass", bass), ("guitar", guitar))


def discover_song_tracks(songs_dir: Path, entry: dict) -> tuple[tuple[str, str], ...]:
    """Resolve explicit tracks plus any standard <slug>/<mode>.flac files on disk."""
    raw_tracks = entry.get("tracks") or {}
    slug = str(entry.get("slug") or "")
    tracks = []
    for mode in ALL_TRACK_MODES:
        rel = raw_tracks.get(mode)
        cand = (songs_dir / rel).resolve() if rel else None
        if cand is not None and cand.is_file():
            tracks.append((mode, str(cand)))
            continue
        if slug:
            fallback = (songs_dir / slug / f"{mode}.flac").resolve()
            if fallback.is_file():
                tracks.append((mode, str(fallback)))
    if not any(m == "full" for m, _ in tracks):
        return ()
    return tuple(tracks)


def instrument_has_mix(inst: str, available_modes) -> bool:
    modes = set(available_modes)
    return inst in modes or f"no_{inst}" in modes


def pick_default_mix_instrument(preferred_inst: str, available_modes) -> str:
    """Return preferred instrument if any of its mixes exist, else first available."""
    if preferred_inst in MIX_INST_KEYS and instrument_has_mix(preferred_inst, available_modes):
        return preferred_inst
    for inst in MIX_INST_KEYS:
        if instrument_has_mix(inst, available_modes):
            return inst
    return preferred_inst if preferred_inst in MIX_INST_KEYS else "bass"


def resolve_mix_mode_for_instrument(current_mode: str, target_inst: str, available_modes) -> str:
    """Map the current Full / No <Inst> / <Inst> selection onto target_inst."""
    modes = set(available_modes)
    if current_mode == "full":
        return "full" if "full" in modes else next(iter(modes), "full")
    if str(current_mode or "").startswith("no_"):
        cand = f"no_{target_inst}"
        return cand if cand in modes else ("full" if "full" in modes else current_mode)
    return target_inst if target_inst in modes else ("full" if "full" in modes else current_mode)


def serialize_markers(markers) -> list[dict]:
    sorted_markers = sorted(
        [(float(t), int(sc), str(lbl or f"Scene {int(sc)}")) for t, sc, lbl in markers],
        key=lambda m: (m[0], m[1]),
    )
    return [
        {
            "time": int(round(t)) if abs(t - round(t)) < 1e-6 else round(float(t), 2),
            "scene": int(sc),
            "label": str(lbl or f"Scene {int(sc)}"),
        }
        for t, sc, lbl in sorted_markers
    ]


def save_song_timeline_to_file(
    songs_file: Path,
    slug: str,
    markers,
    instrument: str = "bass",
) -> tuple[tuple[float, int, str], ...]:
    """Persist markers under entry['timelines'][instrument], migrating legacy 'timeline'."""
    inst = instrument if instrument in TIMELINE_INST_KEYS else "bass"
    sorted_markers = tuple(
        sorted(
            [(float(t), int(sc), str(lbl or f"Scene {int(sc)}")) for t, sc, lbl in markers],
            key=lambda m: (m[0], m[1]),
        )
    )
    payload_timeline = serialize_markers(sorted_markers)
    target = songs_file.resolve()
    raw = json.loads(target.read_bytes())
    for entry in raw.get("songs") or []:
        if entry.get("slug") != slug:
            continue
        raw_tls = entry.get("timelines")
        if isinstance(raw_tls, dict):
            tls = {
                "bass": serialize_markers(parse_markers(raw_tls.get("bass") or [])),
                "guitar": serialize_markers(parse_markers(raw_tls.get("guitar") or [])),
            }
        else:
            tls = {
                "bass": serialize_markers(parse_markers(entry.get("timeline") or [])),
                "guitar": [],
            }
        tls[inst] = payload_timeline
        entry["timelines"] = tls
        entry.pop("timeline", None)
        break
    tmp = target.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(raw, indent=2) + "\n")
    tmp.replace(target)
    return sorted_markers


def norm_name(s: str) -> str:
    """Normalize a preset or match string for loose prefix matching."""
    return re.sub(r"[^a-z0-9()]", "", str(s or "").lower())


def ai_bank_instrument(bank_name: str) -> str | None:
    """Return 'bass'/'guitar' for BIAS FX 2 AI Bass / AI Guitar banks, else None."""
    key = str(bank_name or "").strip().lower()
    if key == "ai bass":
        return "bass"
    if key == "ai guitar":
        return "guitar"
    return None


def extract_preset_model_suffix(
    preset_name: str,
    song_title: str = "",
    match_prefixes=(),
) -> str | None:
    """Return the model suffix when preset_name matches '<Song Title> - <Model Suffix>'."""
    pname = str(preset_name or "").strip()
    if not pname:
        return None
    seen = set()
    bases = []
    for raw in (song_title, *(match_prefixes or ())):
        b = str(raw or "").strip()
        if not b:
            continue
        k = b.lower()
        if k not in seen:
            seen.add(k)
            bases.append(b)
    bases.sort(key=len, reverse=True)
    for base in bases:
        pat = r"^" + r"\s+".join(re.escape(tok) for tok in base.split()) + r"\s*-\s*(.+?)\s*$"
        m = re.match(pat, pname, flags=re.IGNORECASE)
        if m:
            suffix = m.group(1).strip()
            if suffix:
                return suffix
    return None


def preset_short_label(
    preset_name: str,
    song_title: str = "",
    match_prefixes=(),
) -> str:
    """Return the concise model suffix if matched, otherwise the full preset name."""
    suffix = extract_preset_model_suffix(preset_name, song_title, match_prefixes)
    return suffix if suffix else str(preset_name or "")


def song_linked_presets(cfg: dict, song_entry: dict, all_presets) -> tuple[tuple[str, tuple], ...]:
    """Return (('bass', ((name, uuid, bank), ...)), ('guitar', (...))) matched to song_entry.

    Matches either explicit preset_links[uuid] == slug OR AI Bass / AI Guitar
    presets named '<Song Title> - <Model Suffix>'.
    """
    slug = str(song_entry.get("slug") or "")
    title = str(song_entry.get("title") or "")
    preset_links = cfg.get("preset_links") or {}
    matches = song_entry.get("match") or ()
    by_inst: dict[str, dict[str, tuple[str, str, str]]] = {"bass": {}, "guitar": {}}
    for pname, puuid, bname in all_presets or ():
        if not puuid:
            continue
        explicit = preset_links.get(puuid) == slug
        ai_inst = ai_bank_instrument(bname)
        auto_ai = (
            not explicit
            and puuid not in preset_links
            and ai_inst is not None
            and extract_preset_model_suffix(pname, title, matches) is not None
        )
        if not explicit and not auto_ai:
            continue
        inst = ai_inst if ai_inst is not None else infer_instrument_from_bank(bname)
        by_inst[inst][puuid] = (str(pname), str(puuid), str(bname))
    return (
        ("bass", tuple(sorted(by_inst["bass"].values(), key=lambda x: x[0].lower()))),
        ("guitar", tuple(sorted(by_inst["guitar"].values(), key=lambda x: x[0].lower()))),
    )


def list_ai_bank_presets(
    all_presets,
    instrument: str | None = None,
    include_placeholders: bool = False,
) -> list[tuple[str, str, str]]:
    """Return sorted (name, uuid, bank_name) presets from AI Bass / AI Guitar banks."""
    out = []
    seen = set()
    for pname, puuid, bname in all_presets or ():
        if not puuid or puuid in seen:
            continue
        ai_inst = ai_bank_instrument(bname)
        if ai_inst is None:
            continue
        if instrument is not None and ai_inst != instrument:
            continue
        if not include_placeholders and re.match(r"^zzz\s*\d*$", str(pname or "").strip(), flags=re.I):
            continue
        seen.add(puuid)
        out.append((str(pname), str(puuid), str(bname)))
    out.sort(key=lambda x: (x[2].lower(), x[0].lower()))
    return out


def parse_midi_program_changes(raw_midi: dict) -> dict[str, int]:
    """Return {preset_uuid: pc_num} for 'preset.goto' entries in BIAS FX 2 midi.json."""
    out: dict[str, int] = {}
    pc_map = (raw_midi or {}).get("program_change") or {}
    if not isinstance(pc_map, dict):
        return out
    for pc_str, actions in pc_map.items():
        try:
            pc = int(pc_str)
        except (TypeError, ValueError):
            continue
        if not (0 <= pc <= 127) or not isinstance(actions, list):
            continue
        for act in actions:
            if not isinstance(act, dict):
                continue
            if act.get("behavior") == "preset.goto" and act.get("preset_id"):
                out[str(act["preset_id"])] = pc
    return out


def build_midi_program_changes(
    raw_midi: dict,
    bank_presets: list[tuple[str, str]],
) -> dict:
    """Return a copy of raw_midi assigning unused PC 0..127 to unmapped (bank_id, preset_id)."""
    import copy

    result = copy.deepcopy(raw_midi or {})
    result.setdefault("control_number", {})
    result.setdefault("enabled", True)
    result.setdefault("listen_channels", list(range(1, 17)))
    pc_map = result.setdefault("program_change", {})
    if not isinstance(pc_map, dict):
        pc_map = {}
        result["program_change"] = pc_map

    existing_presets = set(parse_midi_program_changes(result).keys())
    used_pcs: set[int] = set()
    for k in pc_map.keys():
        try:
            n = int(k)
            if 0 <= n <= 127:
                used_pcs.add(n)
        except (TypeError, ValueError):
            continue

    next_pc = 0
    for bank_id, preset_id in bank_presets:
        if not bank_id or not preset_id or preset_id in existing_presets:
            continue
        while next_pc in used_pcs and next_pc <= 127:
            next_pc += 1
        if next_pc > 127:
            break
        pc_map[str(next_pc)] = [
            {
                "bank_id": str(bank_id),
                "behavior": "preset.goto",
                "preset_id": str(preset_id),
            }
        ]
        used_pcs.add(next_pc)
        existing_presets.add(preset_id)
        next_pc += 1
    return result


def list_playable_songs(cfg: dict, songs_dir: Path, all_presets=()) -> list[dict]:
    """Return all registered songs and auto-discovered <slug>/full.flac folders."""
    out: list[dict] = []
    seen_slugs: set[str] = set()
    for entry in cfg.get("songs") or []:
        slug = str(entry.get("slug") or "")
        if not slug or slug in seen_slugs:
            continue
        tracks = discover_song_tracks(songs_dir, entry)
        if not tracks:
            continue
        seen_slugs.add(slug)
        out.append(
            {
                "slug": slug,
                "title": str(entry.get("title") or slug),
                "duration": float(entry.get("duration") or 0.0),
                "tracks": tracks,
                "timelines": parse_song_timelines(entry),
                "linked_presets": dict(song_linked_presets(cfg, entry, all_presets)),
            }
        )
    if songs_dir.is_dir():
        for child in sorted(songs_dir.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or child.name in seen_slugs:
                continue
            synth_entry = {"slug": child.name}
            tracks = discover_song_tracks(songs_dir, synth_entry)
            if not tracks:
                continue
            seen_slugs.add(child.name)
            out.append(
                {
                    "slug": child.name,
                    "title": child.name.replace("-", " ").title(),
                    "duration": 0.0,
                    "tracks": tracks,
                    "timelines": (("bass", ()), ("guitar", ())),
                    "linked_presets": {"bass": (), "guitar": ()},
                }
            )
    return out


def load_song_by_slug(
    cfg: dict,
    songs_dir: Path,
    slug: str,
    all_presets=(),
    default_inst: str = "bass",
):
    """Resolve a song by slug (registered or auto-discovered) into a 7-tuple."""
    if not slug:
        return None
    entry = next((s for s in (cfg.get("songs") or []) if s.get("slug") == slug), None)
    if entry is None:
        entry = {"slug": slug, "title": slug.replace("-", " ").title(), "duration": 0.0}
    tracks = discover_song_tracks(songs_dir, entry)
    if not tracks:
        return None
    dur = float(entry.get("duration") or 0.0)
    timelines = parse_song_timelines(entry)
    linked = song_linked_presets(cfg, entry, all_presets)
    title = str(entry.get("title") or slug.replace("-", " ").title())
    inst = default_inst if default_inst in TIMELINE_INST_KEYS else "bass"
    return (slug, title, dur, tracks, timelines, inst, linked)


def link_preset_to_song(
    songs_file: Path,
    preset_uuid: str,
    slug: str,
    title: str = "",
) -> None:
    """Link a BIAS FX 2 preset UUID to a song slug (symlink-safe atomic write)."""
    if not preset_uuid or not slug:
        return
    target = songs_file.resolve()
    raw = json.loads(target.read_bytes()) if target.exists() else {"preset_links": {}, "songs": []}
    raw.setdefault("preset_links", {})[preset_uuid] = slug
    songs = raw.setdefault("songs", [])
    if not any(s.get("slug") == slug for s in songs):
        display_title = title or slug.replace("-", " ").title()
        songs.append(
            {
                "slug": slug,
                "title": display_title,
                "match": [display_title.lower()],
                "duration": 0.0,
                "tracks": {"full": f"{slug}/full.flac"},
                "timelines": {"bass": [], "guitar": []},
            }
        )
    tmp = target.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(raw, indent=2) + "\n")
    tmp.replace(target)
