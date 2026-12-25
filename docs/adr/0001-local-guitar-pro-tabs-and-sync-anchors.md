# Local Guitar Pro tabs with Songsterr links and Sync Anchors

Songsterr returns `403` to automated requests under its licensed-content access policy, and this repository is public. We therefore persist only per-**Song** Songsterr reference URLs, per-**Preset** **Part** preferences, global offsets, and piecewise **Sync Anchors** in public `data/songs.json`, while user-imported Guitar Pro files (`.gp`/`.gpx`/`.gp5`/`.gp4`/`.gp3`) live locally alongside audio stems under `~/Documents/BIAS-FX2/songs/<slug>/` and are gitignored.

## Considered Options

- **Automated Songsterr fetching**: Rejected because Songsterr explicitly disallows automated fetching and scraping of licensed tabs.
- **Committing `.gp` files to a private repository**: Deferred so `bias-scene-guide` stays public and lightweight, matching how local audio files are handled.

## Consequences

- Zero external scraping or unofficial API dependencies; files are parsed locally in pure Python.
- Fresh machines restore Songsterr links, **Part** preferences, offsets, and **Sync Anchors** automatically from `data/songs.json`, requiring only re-import of the local `.gp` files.
