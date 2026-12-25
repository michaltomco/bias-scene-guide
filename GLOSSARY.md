# BIAS Scene Guide

Floating play-along overlay that pairs BIAS FX 2 **Presets** with synced audio playback, automated scene switching, and live **Tabs**.

## Language

**Song**:
A piece of music shared across one or more **Presets**, owning its **Audio Mixes**, per-**Instrument** **Scene Change Timestamps**, and optional **Tabs**.

**Preset**:
A saved BIAS FX 2 rig configuration linked to a **Song** and remembering its preferred **Part** when viewing **Tabs**.

**Scene**:
One of four switchable pedal/amp states (`1`–`4`) inside a **Preset**.

**Instrument**:
One of the four selectable musical parts of a **Song** (`Bass`, `Guitar`, `Vocals`, or `Drums`), distinct from a **Tabs** **Part**.
_Avoid_: Channel, track

**Audio Mix**:
One of a **Song**'s pre-rendered playable audio recordings: `Full`, `No <Instrument>`, or `Isolated <Instrument>` across `Bass`, `Guitar`, `Vocals`, and `Drums`.
_Avoid_: Track, stem, copy, mode

**Scene Change Timestamp**:
A timestamped point in a **Song** for a specific **Instrument** (`Bass` or `Guitar`) where BIAS FX 2 switches to a numbered **Scene**.
_Avoid_: Marker, scene cue, timeline item

**Tabs**:
The persisted notation attached to a **Song**, composed of one or more instrument **Parts**.
_Avoid_: Tablature, tab file, sheet

**Part**:
A single instrument notation line within **Tabs** (such as Bass, Lead Guitar, or Drums), divided into measures.
_Avoid_: Tab track, channel

**Sync Anchor**:
A mapping between a specific measure in **Tabs** and an exact timestamp in the **Song**'s audio recording.
_Avoid_: Timestamp override, beat marker

**Playhead**:
The moving vertical bar showing the current playback position across the timeline and live **Tabs**.
_Avoid_: Cursor, scrubber, placement shower, tracker
