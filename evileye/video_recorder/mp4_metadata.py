"""Lightweight ISO movie metadata shared by playback and retention."""
from __future__ import annotations

import os
import stat
import struct

_MP4_DURATION_CACHE: dict[str, tuple[float, float | None]] = {}


def _read_mp4_box_header(fh, file_size: int, *, strict: bool = False) -> tuple[int, bytes, int] | None:
    pos = fh.tell()
    if pos + 8 > file_size:
        return None
    header = fh.read(8)
    if len(header) < 8:
        return None
    size, typ = struct.unpack(">I4s", header)
    hdr_len = 8
    if size == 1:
        if strict and pos + 16 > file_size:
            return None
        wide = fh.read(8)
        if len(wide) < 8:
            return None
        size = struct.unpack(">Q", wide)[0]
        hdr_len = 16
    elif size == 0:
        if strict:
            return None  # Extends to EOF, also used while mdat is still open.
        size = file_size - pos
    if size < hdr_len:
        return None
    return size, typ, hdr_len


def _parse_mvhd_duration(payload: bytes) -> float | None:
    if len(payload) < 20:
        return None
    version = payload[0]
    try:
        if version == 1:
            if len(payload) < 32:
                return None
            timescale = struct.unpack(">I", payload[20:24])[0]
            duration = struct.unpack(">Q", payload[24:32])[0]
        else:
            timescale = struct.unpack(">I", payload[12:16])[0]
            duration = struct.unpack(">I", payload[16:20])[0]
    except struct.error:
        return None
    if timescale <= 0 or duration <= 0:
        return None
    return duration / float(timescale)


def _closed_segment_duration(fh, size: int) -> float | None:
    """Recognize the recorder's non-fragmented, trailer-finalized MP4 layout.

    Seek over media and track tables. Only read box headers and the timestamp
    fields of the direct movie header. This is not a decoder integrity check.
    """
    media_seen = in_movie = False
    duration = None
    for _ in range(4096):
        pos = fh.tell()
        if pos == size:
            return duration if in_movie else None
        header = _read_mp4_box_header(fh, size, strict=True)
        if header is None:
            return None
        length, kind, header_length = header
        end = pos + length
        if end > size:
            return None
        if not in_movie:
            if kind == b"mdat":
                if media_seen or length == header_length:
                    return None
                media_seen = True
            elif kind == b"moov":
                if not media_seen or end != size:
                    return None
                # The final moov ends at EOF. All following direct children
                # must fit inside it and consume it exactly.
                in_movie = True
                continue
            elif kind not in (b"ftyp", b"free", b"skip", b"wide"):
                return None
        elif kind == b"mvhd":
            if duration is not None or length - header_length < 20:
                return None
            payload = fh.read(min(32, length - header_length))
            if not payload or payload[0] not in (0, 1):
                return None
            unknown = b"\xff" * (8 if payload[0] else 4)
            if (payload[24:32] if payload[0] else payload[16:20]) == unknown:
                return None
            duration = _parse_mvhd_duration(payload)
            if duration is None:
                return None
        elif kind in (b"moov", b"mdat", b"moof", b"mvex"):
            return None
        fh.seek(end)
    return None


def _open_segment(path, flags):
    # Avoid following a substituted symlink or blocking on a FIFO during a scan.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _mp4_duration_sec(path: str, *, cache: bool = True, strict: bool = False) -> float | None:
    """Read movie duration from ``mvhd`` without decoding frames.

    Closed splitmux parts have ``moov``; in-progress files often do not.
    Playback accepts alternate layouts and caches by mtime. Retention uses
    strict=True with its own identity key, never the playback cache.
    """
    if strict:
        try:
            with open(path, "rb", opener=_open_segment) as fh:
                info = os.fstat(fh.fileno())
                if not stat.S_ISREG(info.st_mode):
                    return None
                return _closed_segment_duration(fh, info.st_size)
        except OSError:
            return None
    max_boxes = 4096
    try:
        st = os.stat(path)
    except OSError:
        return None
    cached = _MP4_DURATION_CACHE.get(path) if cache else None
    if cached and cached[0] == st.st_mtime:
        return cached[1]

    duration: float | None = None
    try:
        with open(path, "rb") as fh:
            file_size = st.st_size
            stack: list[int] = [file_size]
            box_count = 0
            while True:
                pos = fh.tell()
                limit = stack[-1] if stack else file_size
                if pos + 8 > limit:
                    if len(stack) <= 1:
                        break
                    fh.seek(stack.pop())
                    continue
                parsed = _read_mp4_box_header(fh, file_size)
                if parsed is None:
                    break
                size, typ, hdr_len = parsed
                if size < hdr_len:
                    break
                box_count += 1
                if box_count > max_boxes:
                    break
                payload_end = pos + size
                if payload_end > file_size or payload_end < pos:
                    break
                if typ == b"mvhd":
                    payload = fh.read(min(40, size - hdr_len))
                    duration = _parse_mvhd_duration(payload)
                    break
                if typ == b"moov":
                    stack.append(payload_end)
                    continue
                fh.seek(payload_end)
    except OSError:
        duration = None

    if cache:
        _MP4_DURATION_CACHE[path] = (st.st_mtime, duration)
    return duration
