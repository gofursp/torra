"""Deadline piece scheduler: the brain of buffer-free torrent streaming.

Pieces near the playhead get hard deadlines (when the player will need
them); pieces far ahead get low priority; pieces behind are dropped.
The adapter translates this plan into libtorrent set_piece_deadline /
piece_priority calls.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PiecePlan:
    piece: int
    priority: int          # 0 (skip) .. 7 (highest), libtorrent scale
    deadline_ms: int | None  # ms from now when playback needs this piece


class PieceScheduler:
    def __init__(self, piece_length: int, piece_count: int,
                 file_offset: int = 0, file_length: int | None = None,
                 target_buffer_s: float = 60.0):
        if piece_length <= 0 or piece_count <= 0:
            raise ValueError("piece_length/piece_count must be positive")
        self.piece_length = piece_length
        self.piece_count = piece_count
        self.file_offset = file_offset
        self.file_length = file_length
        self.target_buffer_s = target_buffer_s
        self.playhead_byte = 0
        self.bitrate_bps = 8_000_000  # refined once the player reports it

    # -- geometry -----------------------------------------------------
    def piece_for_byte(self, byte_pos: int) -> int:
        return (self.file_offset + byte_pos) // self.piece_length

    def pieces_for_range(self, start: int, end: int) -> range:
        """Pieces covering file bytes [start, end] inclusive."""
        first = self.piece_for_byte(start)
        last = self.piece_for_byte(end)
        return range(first, min(last, self.piece_count - 1) + 1)

    def header_tail_pieces(self) -> list[int]:
        """First + last pieces: container headers / MKV cues live there."""
        first = self.piece_for_byte(0)
        if self.file_length:
            last = self.piece_for_byte(self.file_length - 1)
        else:
            last = self.piece_count - 1
        return sorted({first, last})

    # -- playback state ------------------------------------------------
    def seek(self, byte_pos: int) -> None:
        self.playhead_byte = max(0, byte_pos)

    def set_bitrate(self, bps: int) -> None:
        if bps > 0:
            self.bitrate_bps = bps

    def buffer_window_bytes(self, download_bps: int | None = None) -> int:
        """Adaptive window: target_buffer_s of video, widened when the
        swarm is fast (absorb variance), never below 10 s of video."""
        base = self.bitrate_bps // 8 * self.target_buffer_s
        if download_bps and download_bps > self.bitrate_bps * 2:
            base *= 2
        return int(max(base, self.bitrate_bps // 8 * 10))

    # -- the plan ------------------------------------------------------
    def plan(self, have: set[int] | None = None,
             download_bps: int | None = None) -> list[PiecePlan]:
        have = have or set()
        start_piece = self.piece_for_byte(self.playhead_byte)
        window = self.buffer_window_bytes(download_bps)
        end_piece = self.piece_for_byte(self.playhead_byte + window)
        end_piece = min(end_piece, self.piece_count - 1)
        bytes_per_s = max(1, self.bitrate_bps // 8)

        plans: list[PiecePlan] = []
        for piece in self.header_tail_pieces():
            if piece not in have:
                plans.append(PiecePlan(piece, 7, 0))
        for piece in range(start_piece, end_piece + 1):
            if piece in have:
                continue
            ahead_bytes = piece * self.piece_length - self.file_offset \
                - self.playhead_byte
            deadline_ms = max(0, int(ahead_bytes / bytes_per_s * 1000))
            # Priority decays across the window: 7 at playhead -> 2 at edge.
            span = max(1, end_piece - start_piece)
            priority = 7 - round(5 * (piece - start_piece) / span)
            plans.append(PiecePlan(piece, max(2, priority), deadline_ms))
        # Dedupe keeping the most urgent entry per piece.
        best: dict[int, PiecePlan] = {}
        for p in plans:
            cur = best.get(p.piece)
            if cur is None or (p.deadline_ms or 0) < (cur.deadline_ms or 0):
                best[p.piece] = p
        return sorted(best.values(), key=lambda p: (p.deadline_ms or 0))

    def throttle(self, buffered_s: float) -> bool:
        """True when buffer is fat enough to slow downloading (save
        bandwidth / swarm load) without risking a stall."""
        return buffered_s > self.target_buffer_s * 2
