# BIAS Scene Guide

A floating GTK4 Wayland (`gtk4-layer-shell`) play-along song player and hands-free MIDI scene auto-switcher for **BIAS FX 2** on Hyprland / Omarchy.

## Features

- **Preset-agnostic song timelines**: Songs and scene-switch markers live in `songs.json` and link to one or more BIAS FX 2 preset UUIDs via `preset_links`, so multiple tones for the same track share one timeline and audio stems.
- **Live window tracking & docking**: Tracks the BIAS FX 2 window over Hyprland's IPC socket, reads the active preset title via `grim` + `tesseract` OCR, and dynamically docks left or right without stealing focus.
- **Instant Audio Mix switching**: Seamlessly switches between `Full`, `No <Instrument>`, and `<Instrument>` across `Bass`, `Guitar`, `Vocals`, and `Drums` during playback using `mpv` IPC (auto-discovering any standard `<slug>/<mix>.flac` files on disk).
- **Song browser & unlinked preset indicators**: Click the song title (or press `S`) to browse and play any registered or local song (`Full`, isolated, and `No <Instrument>` Audio Mixes) even if BIAS FX 2 has no matching preset loaded. **`Bass !`** / **`Guitar !`** flags an instrument that has no connected BIAS FX 2 preset (with a 1-click connect button inside the song browser), while still keeping all Audio Mixes playable.
- **Auto-matched `AI Bass` / `AI Guitar` presets & Preset picker**: Presets in BIAS FX 2's `AI Bass` / `AI Guitar` banks named `<Song Title> - <Model Suffix>` (e.g. `Tool - Pneuma - Gemini Neon High`) match automatically. Opening a song or toggling `SCENES [Bass | Guitar]` opens the first matching preset via MIDI Program Change (`./sync-data sync-midi --live` while BIAS FX 2 is closed); click **`PRESET`** (or press `P`) to pick any other matching variant or AI bank preset.
- **Per-instrument Scene Change Timestamps**: Toggle independently between `Bass` and `Guitar` scene-switch timelines (auto-defaulting from the active BIAS FX 2 preset's bank). Auto-switching only sends MIDI CC messages when the loaded preset matches the active song and instrument.
- **Interactive Cairo timeline**: Compact bar with color-coded scene segments from `0:00` and click/drag scrubbing.
- **Inline timeline editor**: Pencil button on the bottom-right control bar (next to Loop) opens a collapsible list of scene switches (order number, scene `1`–`4` picker, editable `M:SS.cc` timestamp with hold-to-repeat `±0.25s` nudge buttons, delete `×`, and `+`) that saves directly to `songs.json`.
- **Compact bottom control bar** (`[Vol] [Auto]` | `[|◀] [◀◀] [▶] [▶▶] [▶|]` | `[Edit] [Loop]`):
  - Clickable **Volume** button (far left) opening a collapsible slider drawer (starts at 50% on launch; right-click to mute, scroll wheel to adjust ±5%).
  - **Auto-switch** toggle (lightning bolt, next to Volume) sending ALSA MIDI CC messages via `aseqsend` (`Midi Through:0`) at timeline markers while coexisting with a hardware footswitch.
  - **Prev / Seek back / Play-Pause / Seek forward / Next** transport buttons (`|◀` / `◀◀` / `▶` / `▶▶` / `▶|`) jumping between scene-switch moments or seeking ±5s.
  - **Range Loop** button (circular arrows, far right) loops the whole song while the menu is open; adjust custom `START` / `END` timestamps (`M:SS.cc` with `±0.25s` nudge buttons) or use the single range button on each `start – end` milestone row (`[` sets start, clicking the same row turns it into `□` to loop only that scene, clicking another row sets `]` end; clicking `□` or `[` with end clears selection, clicking `]` removes only end). Clicking the Loop button again (or `Esc`) closes the menu and stops all looping.
- **BIAS FX 2-matched styling**: Charcoal surfaces (`#191919` / `#222222` / `#161616` / `#2c2c2c`), `#b0b0b0` resting vector icons, and `#ea9e24` active accents.

## Keyboard Shortcuts (while hovered)

| Key | Action |
| --- | --- |
| `Space` | Play / Pause |
| `Left` / `Right` or `H` / `L` | Seek backward / forward 5s |
| `Shift+Left` / `Shift+Right` or `Shift+H` / `Shift+L` | Jump to previous / next scene switch |
| `Up` / `Down` or `K` / `J` | Increase / decrease volume |
| `S` | Open / close Song Browser |
| `P` | Open / close Preset Picker |
| `Alt+H` / `Alt+L` (or `Alt+Left` / `Alt+Right`) | Cycle `Full` / `No <Instrument>` / `<Instrument>` mix |
| `Alt+K` / `Alt+J` (or `Alt+Up` / `Alt+Down`) | Cycle Audio Mix instrument (`Bass` / `Guitar` / `Vocals` / `Drums`) |
| `M` | Mute / unmute |
| `Alt+M` | Toggle auto scene switching |
| `Esc` | Close active drawer (editor / loop / volume) |

## Requirements

On Arch Linux / Omarchy:

```bash
sudo pacman -S gtk4 gtk4-layer-shell python-gobject python-pillow mpv grim tesseract alsa-utils
```

## Configuration

Song definitions and preset links are read from `~/Documents/BIAS-FX2/songs/songs.json`:

```json
{
  "preset_links": {
    "<BIAS_PRESET_UUID>": "pneuma"
  },
  "songs": [
    {
      "slug": "pneuma",
      "title": "Tool - Pneuma",
      "match": ["tool - pneuma", "pneuma - tool"],
      "duration": 714.76,
      "tracks": {
        "full": "pneuma/full.flac",
        "no_bass": "pneuma/no_bass.flac",
        "bass": "pneuma/bass.flac",
        "no_guitar": "pneuma/no_guitar.flac",
        "guitar": "pneuma/guitar.flac",
        "no_vocals": "pneuma/no_vocals.flac",
        "vocals": "pneuma/vocals.flac",
        "no_drums": "pneuma/no_drums.flac",
        "drums": "pneuma/drums.flac"
      },
      "timelines": {
        "bass": [
          { "time": 0, "scene": 1, "label": "Intro · clean echo" },
          { "time": 198, "scene": 2, "label": "Heavy Groove" }
        ],
        "guitar": []
      }
    }
  ]
}
```

### Hyprland instant display (optional)

To avoid layer fade-in/out animations when switching workspaces, add to your Hyprland config (Lua / Omarchy format):

```lua
hl.layer_rule({ match = { namespace = "^bias-scene-guide$" }, no_anim = true, animation = "none" })
```

## Backup & Restore (`./sync-data`)

Song timelines, MIDI scene mappings, and custom (non-factory) BIAS FX 2 presets are persisted as plain JSON under `data/` (no audio stems, thumbnails, or auth/license files):

- `data/songs.json` — song metadata, `preset_links`, and edited scene-switch timelines (symlinked live from `~/Documents/BIAS-FX2/songs/songs.json` so edits save straight into the repo).
- `data/midi.json` — MIDI CC mapping for scene switching.
- `data/presets/` — exported custom BIAS FX 2 banks (`preset.json`, `data.json`, and `meta.json` only).

```bash
./sync-data export    # snapshot current BIAS FX 2 custom presets & MIDI map into data/
./sync-data restore         # link songs.json and restore MIDI map + custom presets (with backups)
./sync-data sync-midi       # populate data/midi.json with AI Bass / AI Guitar program_change entries
./sync-data sync-midi --live # apply program_change map to live midi.json (with BIAS FX 2 closed)
```

## Installation

```bash
mkdir -p ~/.local/bin ~/.local/share/bias-guide
ln -sf "$(pwd)/bias-scene-guide" ~/.local/bin/bias-scene-guide
ln -sf "$(pwd)/guide.py" ~/.local/share/bias-guide/guide.py
./sync-data restore
```

Auto-switch preference persists in `~/.local/share/bias-guide/state.json`.
