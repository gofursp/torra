# Torra

**Torra** — a fast, lightweight streaming player in the spirit of
Stremio: catalog, addons, and instant torrent playback, without
Electron and without transcoding.

This repository currently contains the playback core prototype:
efficient torrent streaming with deadline piece scheduling. Goal:
playback starts in 1–3 s and never stalls again as long as swarm
speed exceeds the video bitrate. (Literal zero-buffer is impossible:
the first piece must arrive before the first frame.) Catalog and
addon layers are on the roadmap below.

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
sudo apt install python3-libtorrent mpv
python3 -m torrent_player.cli "magnet:?xt=urn:btih:..." [--file-index N]
```

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Core tests need no libtorrent/mpv: scheduler plan shape, seek window,
range parsing, blocking store reads, and an end-to-end HTTP 206 range
request through the bridge.

## Roadmap

- Catalog layer: browse/search movies and series with metadata
  (Stremio-style home screen, library, continue watching)
- Addon system: installable content sources that feed the catalog
  and resolve streams, isolated from the playback core
- Peer scoring / fast disconnect of slow peers
- Web-seed (HTTP) parallel fallback
- BitTorrent v2 hybrid magnets
- libmpv embedding + native UI (replace mpv subprocess)
- Seek-pattern prediction prefetch

## License

MIT
