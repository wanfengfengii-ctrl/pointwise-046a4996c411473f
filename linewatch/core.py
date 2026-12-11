"""Persistent line-watch station library.

The public entry point is :func:`linewatch.open`.  All state is stored in the
single directory supplied by the caller; each station is independent.
"""

from __future__ import annotations

import fcntl
import os
import struct
import threading
import zlib
from pathlib import Path
from typing import Iterable, Optional

__all__ = ["Station", "open"]

CARD_MAGIC = b"LWCD"
CARD_VERSION = 1
CARD_MAX_SIZE = 256

JOURNAL_MAGIC = b"LWJ2"
JOURNAL_KIND_INIT = 1
JOURNAL_KIND_FLAG = 2
JOURNAL_KIND_CLEAR = 3
JOURNAL_KIND_TAKE = 4
JOURNAL_KIND_SEND = 5

SNAPSHOT_MAGIC = b"LWSN"
SNAPSHOT_VERSION = 1
BLOCK_SIZE = 512
HALF_BLOCK = 256


class LinewatchError(ValueError):
    """Base class for invalid linewatch arguments/records."""


def _check_channel(i: int) -> None:
    if isinstance(i, bool) or not isinstance(i, int):
        raise TypeError("channel number must be an integer")
    if not 0 <= i < 64:
        raise ValueError("channel number must satisfy 0 <= i < 64")


def _check_block(k: int) -> None:
    if isinstance(k, bool) or not isinstance(k, int):
        raise TypeError("segment number must be an integer")
    if not 0 <= k < 8:
        raise ValueError("segment number must satisfy 0 <= k < 8")


def _check_range(lo: int, hi: int) -> None:
    if isinstance(lo, bool) or isinstance(hi, bool) or not isinstance(lo, int) or not isinstance(hi, int):
        raise TypeError("query endpoints must be integers")
    if not 0 <= lo <= hi <= 64:
        raise ValueError("query endpoints must satisfy 0 <= lo <= hi <= 64")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:  # pragma: no cover - defensive
            raise OSError("short write to linewatch storage")
        view = view[written:]


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def encode_card(station: str, card_seq: int, block: int, mask: int) -> bytes:
    """Encode a self-contained eight-channel handover card."""
    _check_block(block)
    if not isinstance(card_seq, int) or card_seq < 0:
        raise ValueError("card sequence must be a non-negative integer")
    if not 0 <= mask <= 0xFF:
        raise ValueError("channel mask must fit in one byte")

    station_bytes = station.encode("utf-8")
    # Fixed overhead is 20 bytes, so the complete card stays at <= 256.
    if len(station_bytes) > CARD_MAX_SIZE - 20:
        raise ValueError("station identifier is too long for a 256-byte card")

    unsigned = (
        CARD_MAGIC
        + bytes((CARD_VERSION, len(station_bytes)))
        + station_bytes
        + struct.pack(">QBB", card_seq, block, mask)
    )
    card = unsigned + struct.pack(">I", zlib.crc32(unsigned) & 0xFFFFFFFF)
    if len(card) > CARD_MAX_SIZE:  # pragma: no cover - guarded above
        raise ValueError("handover card exceeds 256 bytes")
    return card


def decode_card(record: bytes) -> tuple[str, int, int, int, bytes]:
    """Decode and validate a card.

    Returns ``(station, card_seq, block, mask, raw_record)``.
    """
    if isinstance(record, memoryview):
        record = record.tobytes()
    elif isinstance(record, bytearray):
        record = bytes(record)
    elif not isinstance(record, bytes):
        raise ValueError("handover record must be bytes")

    if len(record) > CARD_MAX_SIZE or len(record) < 20:
        raise ValueError("invalid handover card length")
    if record[:4] != CARD_MAGIC or record[4] != CARD_VERSION:
        raise ValueError("invalid handover card magic or version")

    station_len = record[5]
    pos = 6
    fixed_end = pos + station_len + 10 + 4
    if fixed_end > len(record):
        raise ValueError("truncated handover card")

    try:
        station = record[pos : pos + station_len].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid station identifier in card") from exc
    pos += station_len

    card_seq, block, mask = struct.unpack_from(">QBB", record, pos)
    pos += 10
    stored_crc = struct.unpack_from(">I", record, pos)[0]
    pos += 4

    if pos != len(record) or block >= 8:
        raise ValueError("invalid handover card fields")
    if (zlib.crc32(record[:-4]) & 0xFFFFFFFF) != stored_crc:
        raise ValueError("handover card checksum mismatch")
    return station, card_seq, block, mask, record


def encode_journal_frame(kind: int, payload: bytes) -> bytes:
    body = bytes((kind,)) + struct.pack(">I", len(payload)) + payload
    return JOURNAL_MAGIC + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def read_journal_events(path: Path) -> tuple[list[tuple[int, bytes]], int]:
    """Return valid committed events and the offset of the valid prefix."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return [], 0

    events: list[tuple[int, bytes]] = []
    offset = 0
    data_len = len(data)

    while offset < data_len:
        # magic(4) + kind(1) + length(4) + crc(4)
        if data_len - offset < 13 or data[offset : offset + 4] != JOURNAL_MAGIC:
            break

        kind = data[offset + 4]
        payload_len = struct.unpack_from(">I", data, offset + 5)[0]
        payload_start = offset + 9
        payload_end = payload_start + payload_len
        frame_end = payload_end + 4

        if payload_len > 1024 * 1024 or frame_end > data_len:
            break

        payload = data[payload_start:payload_end]
        stored_crc = struct.unpack_from(">I", data, payload_end)[0]
        body = data[offset + 4 : payload_end]
        if (zlib.crc32(body) & 0xFFFFFFFF) != stored_crc:
            break

        events.append((kind, payload))
        offset = frame_end

    return events, offset


def serialize_snapshot(
    station: str,
    card_seq: int,
    faults: bytearray,
    known_cards: Iterable[bytes],
) -> bytes:
    station_bytes = station.encode("utf-8")
    if len(station_bytes) > 65535:
        raise ValueError("station identifier is too long")

    cards = sorted(set(known_cards))
    core = (
        bytes((SNAPSHOT_VERSION,))
        + struct.pack(">H", len(station_bytes))
        + station_bytes
        + struct.pack(">Q", card_seq)
        + bytes(faults)
        + struct.pack(">I", len(cards))
    )
    for card in cards:
        if len(card) > 65535:
            raise ValueError("card record is too large")
        core += struct.pack(">H", len(card)) + card

    snapshot = bytearray(SNAPSHOT_MAGIC + struct.pack(">I", 0) + core)
    snapshot += struct.pack(">I", zlib.crc32(core) & 0xFFFFFFFF)
    struct.pack_into(">I", snapshot, 4, len(snapshot))
    return bytes(snapshot)


def parse_snapshot(data: bytes) -> dict:
    if len(data) < 13 or data[:4] != SNAPSHOT_MAGIC:
        raise ValueError("invalid snapshot magic")
    total = struct.unpack_from(">I", data, 4)[0]
    if total < 13 or total > len(data):
        raise ValueError("invalid snapshot length")

    snapshot = data[:total]
    stored_crc = struct.unpack_from(">I", snapshot, total - 4)[0]
    core = snapshot[8 : total - 4]
    if (zlib.crc32(core) & 0xFFFFFFFF) != stored_crc:
        raise ValueError("snapshot checksum mismatch")

    pos = 0
    version = core[pos]
    pos += 1
    if version != SNAPSHOT_VERSION:
        raise ValueError("unsupported snapshot version")

    station_len = struct.unpack_from(">H", core, pos)[0]
    pos += 2
    station = core[pos : pos + station_len].decode("utf-8")
    pos += station_len

    card_seq = struct.unpack_from(">Q", core, pos)[0]
    pos += 8
    faults = bytearray(core[pos : pos + 64])
    pos += 64
    if len(faults) != 64:
        raise ValueError("snapshot does not contain 64 channels")

    card_count = struct.unpack_from(">I", core, pos)[0]
    pos += 4
    cards: list[bytes] = []
    for _ in range(card_count):
        card_len = struct.unpack_from(">H", core, pos)[0]
        pos += 2
        cards.append(bytes(core[pos : pos + card_len]))
        pos += card_len

    if pos != len(core):
        raise ValueError("trailing bytes in snapshot")
    return {"station": station, "card_seq": card_seq, "faults": faults, "cards": cards}


def pad_to_block(data: bytes) -> bytes:
    padding = (-len(data)) % BLOCK_SIZE
    return data + b"\0" * padding


class Journal:
    def __init__(self, path: Path):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)

    def append(self, kind: int, payload: bytes) -> None:
        _write_all(self.fd, encode_journal_frame(kind, payload))

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class Station:
    """A station's persistent 64-channel inspection state."""

    def __init__(self, directory: str | os.PathLike[str], station: str):
        self.directory = Path(directory)
        self.station = str(station)
        if len(self.station.encode("utf-8")) > CARD_MAX_SIZE - 20:
            raise ValueError("station identifier is too long for a 256-byte card")

        self._lock = threading.RLock()
        self._compact_lock = threading.RLock()
        self._closed = False
        self._lock_fd = -1
        self.journal: Optional[Journal] = None

        self.faults = bytearray(64)
        self.known_cards: set[bytes] = set()
        self.card_seq = 0

        self._open_directory()

    # ------------------------------------------------------------------ open

    def _open_directory(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)

        lock_path = self.directory / "lock"
        self._lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self._lock_fd)
            self._lock_fd = -1
            raise RuntimeError(f"linewatch directory is already in use: {self.directory}") from exc

        journal_path = self.directory / "journal.log"
        events, valid_end = read_journal_events(journal_path)
        try:
            actual_size = journal_path.stat().st_size
        except FileNotFoundError:
            actual_size = 0
        if valid_end < actual_size:
            recovery_fd = os.open(journal_path, os.O_RDWR | os.O_CREAT)
            try:
                os.ftruncate(recovery_fd, valid_end)
                os.fsync(recovery_fd)
            finally:
                os.close(recovery_fd)

        self.journal = Journal(journal_path)

        snapshot_path = self.directory / "snapshot.bin"
        if snapshot_path.exists():
            snapshot = parse_snapshot(snapshot_path.read_bytes())
            if snapshot["station"] != self.station:
                raise ValueError(
                    f"directory {self.directory} belongs to station "
                    f"{snapshot['station']!r}, not {self.station!r}"
                )
            self.faults = snapshot["faults"]
            self.card_seq = snapshot["card_seq"]
            self.known_cards = set(snapshot["cards"])

        if not events and not snapshot_path.exists():
            station_bytes = self.station.encode("utf-8")
            init_payload = struct.pack(">H", len(station_bytes)) + station_bytes
            self.journal.append(JOURNAL_KIND_INIT, init_payload)

        for kind, payload in events:
            self._replay_event(kind, payload)

        stale_temp = self.directory / ".linewatch-compact.tmp"
        try:
            stale_temp.unlink()
        except FileNotFoundError:
            pass

    def _replay_event(self, kind: int, payload: bytes) -> None:
        if kind == JOURNAL_KIND_INIT:
            if len(payload) >= 2:
                station_len = struct.unpack_from(">H", payload, 0)[0]
                station_bytes = payload[2 : 2 + station_len]
                try:
                    persisted_station = station_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    persisted_station = None
                if persisted_station is not None and persisted_station != self.station:
                    raise ValueError("journal belongs to a different station")
        elif kind == JOURNAL_KIND_FLAG:
            if len(payload) == 1 and 0 <= payload[0] < 64:
                self.faults[payload[0]] = 1
        elif kind == JOURNAL_KIND_CLEAR:
            if len(payload) == 1 and 0 <= payload[0] < 64:
                self.faults[payload[0]] = 0
        elif kind in (JOURNAL_KIND_TAKE, JOURNAL_KIND_SEND):
            card = decode_card(payload)
            _, card_seq, block, mask, raw = card
            self.known_cards.add(raw)
            if card_seq > self.card_seq and kind == JOURNAL_KIND_SEND:
                self.card_seq = card_seq
            if kind == JOURNAL_KIND_TAKE:
                base = block * 8
                for j in range(8):
                    if mask & (1 << j):
                        self.faults[base + j] = 1

    # ------------------------------------------------------------- public API

    def flag(self, i: int) -> None:
        """Register one new local fault report for channel ``i``."""
        _check_channel(i)
        with self._lock:
            self.journal.append(JOURNAL_KIND_FLAG, bytes((i,)))
            self.faults[i] = 1
        return None

    def clear(self, i: int) -> None:
        """Clear every report for channel ``i`` known at this station now."""
        _check_channel(i)
        with self._lock:
            self.journal.append(JOURNAL_KIND_CLEAR, bytes((i,)))
            self.faults[i] = 0
        return None

    def best(self, lo: int, hi: int) -> list[int]:
        """Return the longest available run in ``[lo, hi)`` as ``[start, end)``."""
        _check_range(lo, hi)
        with self._lock:
            best_start = -1
            best_len = 0
            run_start = -1
            run_len = 0
            for i in range(lo, hi):
                if self.faults[i] == 0:
                    if run_len == 0:
                        run_start = i
                    run_len += 1
                    if run_len > best_len:
                        best_len = run_len
                        best_start = run_start
                else:
                    run_len = 0
                    run_start = -1
        if best_len == 0:
            return []
        return [best_start, best_start + best_len]

    def send(self, k: int) -> bytes:
        """Return the <=256-byte complete card for channels ``8k..8k+7``."""
        _check_block(k)
        with self._lock:
            self.card_seq += 1
            mask = 0
            base = k * 8
            for j in range(8):
                if self.faults[base + j]:
                    mask |= 1 << j
            record = encode_card(self.station, self.card_seq, k, mask)
            self.journal.append(JOURNAL_KIND_SEND, record)
            self.known_cards.add(record)
            return record

    def take(self, record: bytes) -> None:
        """Apply a card received from any station/relay.

        A card is an additive report for exactly its eight channels.  The same
        byte-for-byte card is applied only once, making repeats safe.
        """
        card = decode_card(record)
        _, _, block, mask, raw = card
        with self._lock:
            if raw in self.known_cards:
                return None
            self.journal.append(JOURNAL_KIND_TAKE, raw)
            base = block * 8
            for j in range(8):
                if mask & (1 << j):
                    self.faults[base + j] = 1
            self.known_cards.add(raw)
        return None

    def compact(self, on_half=None) -> None:
        """Rewrite the station library into a small snapshot.

        ``on_half`` is called after the first 256 bytes of the first 512-byte
        compact block have been written and synced, and before the second half
        is written.  It runs without the station state lock, so other threads
        can keep calling :meth:`flag`, :meth:`take` and :meth:`best`.
        """
        if on_half is not None and not callable(on_half):
            raise TypeError("on_half must be callable or None")

        with self._compact_lock:
            if self._closed:
                raise RuntimeError("station is closed")

            temp_path = self.directory / ".linewatch-compact.tmp"
            snapshot_path = self.directory / "snapshot.bin"

            with self._lock:
                base_snapshot = serialize_snapshot(
                    self.station, self.card_seq, self.faults, self.known_cards
                )
            base_block = pad_to_block(base_snapshot)

            fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            committed = False
            try:
                # Exact required checkpoint: first half of the first 512B block.
                _write_all(fd, base_block[:HALF_BLOCK])
                os.fsync(fd)

                if on_half is not None:
                    on_half()

                with self._lock:
                    final_snapshot = serialize_snapshot(
                        self.station, self.card_seq, self.faults, self.known_cards
                    )
                    final_block = pad_to_block(final_snapshot)

                    os.ftruncate(fd, 0)
                    os.lseek(fd, 0, os.SEEK_SET)
                    _write_all(fd, final_block)
                    os.fsync(fd)
                    os.close(fd)
                    fd = -1

                    os.replace(temp_path, snapshot_path)
                    _fsync_directory(self.directory)

                    # The snapshot now contains all committed state and card
                    # identities.  Reset the append-only journal in place.
                    os.ftruncate(self.journal.fd, 0)
                    os.fsync(self.journal.fd)
                    committed = True
            finally:
                if fd >= 0:
                    os.close(fd)
                if not committed:
                    # Leave a partial temp for forensics?  Open removes it.
                    # Remove a failed temporary so callers do not confuse it.
                    try:
                        temp_path.unlink()
                    except FileNotFoundError:
                        pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self.journal is not None:
                try:
                    os.fsync(self.journal.fd)
                except OSError:
                    pass
                self.journal.close()
                self.journal = None
            if self._lock_fd >= 0:
                try:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(self._lock_fd)
                self._lock_fd = -1

    def __enter__(self) -> "Station":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        # Raw file descriptors and the advisory directory lock must not leak
        # if a caller discards a Station without calling close().
        try:
            self.close()
        except Exception:
            pass


def open(directory: str | os.PathLike[str], station: str) -> Station:
    """Open (or reopen) the independent library for ``station`` in ``directory``."""
    return Station(directory, station)
