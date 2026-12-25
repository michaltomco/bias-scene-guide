# Pre-rendered Audio Mixes and private separator repository

BIAS Scene Guide consumes up to 9 pre-rendered 16-bit 48 kHz FLAC **Audio Mixes** per **Song** (`Full`, plus `Isolated <Instrument>` and `No <Instrument>` for `Bass`, `Guitar`, `Vocals`, and `Drums`) from the user's local song directory, while song downloading and multi-model separation live in a separate private repository (`bias-stems`). This keeps `Full` as the untouched original recording and lets each **Instrument** use whichever separation model performs best without introducing cross-model summing artifacts or putting media-downloading workflows in the public repo.

## Considered Options

- **Live stem mixing in `mpv`**: Rejected because summing separated stems does not reproduce the untouched `Full` mix identically (especially across a multi-model cascade) and does not provide standalone backing/isolated files on disk.
- **Housing separation scripts inside `bias-scene-guide`**: Rejected to keep `bias-scene-guide` public, lightweight, and free of media-downloading or copyrighted-audio workflows.

## Consequences

- `Full` is always the untouched original recording, and each `No <Instrument>` mix is exact phase-aligned subtraction from `Full`, allowing different separation models per **Instrument** without cross-model summing artifacts.
- Storage is ~300–550 MB per **Song** in 16-bit 48 kHz FLAC; public users bring their own local **Audio Mixes** without depending on the private separator.
