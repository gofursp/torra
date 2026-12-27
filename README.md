# Torra

**Torra** — a fast, lightweight streaming player with catalog, addons, and instant torrent playback, without
Electron and without transcoding.

Goal: playback starts in 1–3 s and never stalls again as long as
swarm speed exceeds the video bitrate. (Literal zero-buffer is
impossible: the first piece must arrive before the first frame.)

Phase 2 adds the application layer on top of the playback core:
catalog browse/search, library + continue watching, an addon
protocol client/server, subtitle aggregation, settings + addon
management, optional local accounts with sync bundles, and a web
UI with a write API — all stdlib-only Python, persisted to one
local JSON state file.

## Architecture

```
magnet ──> libtorrent ──> MemoryPieceStore (RAM, zero disk writes)
              ▲                    │
              │ deadlines          ▼
        PieceScheduler      RangeBridge (127.0.0.1 HTTP range server)
              ▲                    │
              └── demand ──────────┤
                                   ▼
                              mpv (hw decode, 150 MiB demuxer cache)
```

1. **PieceScheduler** (`torrent_player/scheduler.py`) — deadline
   scheduling: every piece gets the millisecond playback will need it;
   priority decays from 7 at the playhead to 2 at the buffer-window
   edge. Header/tail pieces (container headers, MKV cues) are fetched
   first. The window is adaptive: 60 s of video, doubled when the
   swarm is >2× bitrate; downloading throttles when the buffer is fat.
2. **RangeBridge** (`torrent_player/range_bridge.py`) — local HTTP
   server translating player range requests into piece demand. The
   player sees a slow local server, never an error, while pieces are
   fetched. Responses stream piece-by-piece so playback starts on the
   first piece, not the whole range. Seek = new demand = scheduler
   window reset.
3. **MemoryPieceStore** (`torrent_player/store.py`) — RAM-only piece
   cache, blocking reads, eviction behind the playhead.
4. **Adapters** (`torrent_player/adapters/`) — libtorrent
   (`set_piece_deadline` / `piece_priority`, sequential download) and
   mpv (`--hwdec=auto-safe`, big demuxer cache). Optional deps; the
   core has zero dependencies and is fully unit-tested without them.

## Efficiency choices

- No transcoding when the codec is hardware-supported (the #1 cost).
- Zero-copy RAM pipeline; no disk writes unless the user saves.
- Deadline scheduling beats plain sequential: urgent pieces always
  win peer request slots.
- Adaptive window + throttle: absorb swarm variance, don't waste
  bandwidth once the buffer is fat.

## Usage

```sh
# Play a magnet end to end (needs the optional runtime deps):
sudo apt install python3-libtorrent mpv
python3 -m torrent_player.cli "magnet:?xt=urn:btih:..." [--file-index N]
                     [--subtitle URL ...]

# Web UI + write API (no optional deps needed):
python3 -m torrent_player.cli serve [--port 8765]
                     [--state ~/.torra/state.json]
```

Without libtorrent/mpv the play path fails fast with a clear
`DependencyError` naming what is missing and the install command;
catalog, library, settings, addons, accounts, and subtitles work
regardless.

### Write API (phase 2)

| Endpoint | Effect |
|---|---|
| `POST /api/library` `{item_id, favorite}` | add to library |
| `DELETE /api/library/{id}` | remove from library |
| `POST /api/progress` `{item_id, position_seconds, duration_seconds}` | record progress (>95% = finished) |
| `DELETE /api/progress/{id}` | clear progress |
| `GET/PUT /api/settings` | subtitle langs, buffer, hwdec, player, theme |
| `GET/POST /api/addons`, `DELETE /api/addons/{id}` | install/remove addon by manifest URL (`torra://` install links accepted) |
| `GET /api/subtitles/{type}/{id}` | subtitles aggregated from installed addons |
| `POST /api/play` `{magnet\|stream\|url}` | start playback (503 when deps missing) |
| `POST /api/auth/register\|login\|logout`, `GET /api/auth/me` | optional local account |
| `GET/POST /api/sync` | export/import settings+addons bundle (no secrets) |

Writes are open while no account exists; once one is registered
they require the session token (`Authorization: Bearer` or cookie).
The player page reports progress to the server every 10 s, so
continue-watching survives across browsers/devices on the LAN.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests need no libtorrent/mpv: scheduler, range bridge, catalog,
addon protocol, state/accounts, playback orchestration (fake
engine/bridge/player), subtitles, and the write API end to end.

## Roadmap

- Peer scoring / fast disconnect of slow peers
- Web-seed (HTTP) parallel fallback
- BitTorrent v2 hybrid magnets
- libmpv embedding + native UI (replace mpv subprocess)
- Seek-pattern prediction prefetch

## License

MIT
