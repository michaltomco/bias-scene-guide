# BIAS Scene Guide

A floating GTK4 Wayland (`gtk4-layer-shell`) play-along song player and hands-free MIDI scene auto-switcher for **BIAS FX 2** on Hyprland / Omarchy.

## Features

- **Preset-agnostic song timelines**: Songs and scene-switch markers live in `songs.json` and link to one or more BIAS FX 2 preset UUIDs via `preset_links`, so multiple tones for the same track share one timeline and audio stems.
- **Live window tracking & docking**: Tracks the BIAS FX 2 window over Hyprland's IPC socket, reads the active preset title via `grim` + `tesseract` OCR, and dynamically docks left or right without stealing focus.
- **Instant stem switching**: Seamlessly switches between `Full`, `No Bass`, and `Bass` tracks during playback using `mpv` IPC.
- **Interactive Cairo timeline**: Compact bar with color-coded scene segments from `0:00` and click/drag scrubbing.
- **Inline timeline editor**: Pencil button in the bottom-right control bar (next to Auto-switch) opens a collapsible list of scene switches (order number, scene `1`–`4` picker, editable `M:SS` timestamp, delete `×`, and `+`) that saves directly to `songs.json`.
- **Compact bottom control bar**:
  - Clickable **Volume** button opening a collapsible slider drawer (starts at 50% on launch; right-click to mute, scroll wheel to adjust ±5%).
  - **Range Loop** button (circular arrows next to Volume) loops the whole song while the menu is open; adjust custom `START` / `END` timestamps (`M:SS.cc` with `±0.25s` nudge buttons) or use the single range button on each `start – end` milestone row (`[` sets start, clicking the same row turns it into `□` to loop only that scene, clicking another row sets `]` end; clicking `□` or `[` with end clears selection, clicking `]` removes only end). Clicking the Loop button again (or `Esc`) closes the menu and stops all looping.
  - **Prev / Seek back / Play-Pause / Seek forward / Next** transport buttons (`|◀` / `◀◀` / `▶` / `▶▶` / `▶|`) jumping between scene-switch moments or seeking ±5s.
  - **Auto-switch** toggle (lightning bolt) sending ALSA MIDI CC messages via `aseqsend` (`Midi Through:0`) at timeline markers while coexisting with a hardware footswitch.
- **BIAS FX 2-matched styling**: Charcoal surfaces (`#191919` / `#222222` / `#161616` / `#2c2c2c`), `#b0b0b0` resting vector icons, and `#ea9e24` active accents.

## Keyboard Shortcuts (while hovered)

| Key | Action |
| --- | --- |
| `Space` | Play / Pause |
| `Left` / `Right` or `H` / `L` | Seek backward / forward 5s |
| `Shift+Left` / `Shift+Right` or `Shift+H` / `Shift+L` | Jump to previous / next scene switch |
| `Up` / `Down` or `K` / `J` | Increase / decrease volume |
| `Alt+H` / `Alt+L` (or `Alt+Left` / `Alt+Right`) | Cycle `Full` / `No Bass` / `Bass` stem |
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
        "bass": "pneuma/bass.flac"
      },
      "timeline": [
        { "time": 0, "scene": 1, "label": "Intro · clean echo" },
        { "time": 198, "scene": 2, "label": "Heavy Groove" }
      ]
    }
  ]
}
```

### Hyprland instant display (optional)

To avoid layer fade-in/out animations when switching workspaces, add to your Hyprland config (Lua / Omarchy format):

```lua
hl.layer_rule({ match = { namespace = "^bias-scene-guide$" }, no_anim = true, animation = "none" })
```

## Installation

```bash
mkdir -p ~/.local/bin ~/.local/share/bias-guide
ln -sf "$(pwd)/bias-scene-guide" ~/.local/bin/bias-scene-guide
ln -sf "$(pwd)/guide.py" ~/.local/share/bias-guide/guide.py
```

Auto-switch preference persists in `~/.local/share/bias-guide/state.json`.
