"""The archive cleanup parser is deliberately narrower than playback."""

import io
import struct

import pytest

from evileye.video_recorder.mp4_metadata import _closed_segment_duration, _mp4_duration_sec


def _box(name, data=b"", *, wide=False):
    if wide:
        return struct.pack(">I4sQ", 1, name, 16 + len(data)) + data
    return struct.pack(">I4s", 8 + len(data), name) + data


def _header(version=0, scale=1000, duration=37250):
    if version == 1:
        return _box(b"mvhd", struct.pack(">IQQIQ", 1 << 24, 0, 0, scale, duration))
    return _box(b"mvhd", struct.pack(">IIIII", version << 24, 0, 0, scale, duration))


MEDIA = _box(b"mdat", b"frame")
MOVIE = _box(b"moov", _header())


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("wide", [False, True])
def test_closed_splitmux_segment(tmp_path, version, wide):
    path = tmp_path / "segment.mp4"
    path.write_bytes(_box(b"ftyp", b"isom") + _box(b"free") +
                     _box(b"mdat", b"frame", wide=wide) +
                     _box(b"moov", _header(version) + _box(b"trak", b"data"), wide=wide))
    assert _mp4_duration_sec(str(path), strict=True) == 37.25
    path.write_bytes(MEDIA + MOVIE)
    assert _mp4_duration_sec(str(path), strict=True) == 37.25


def test_playback_cache_does_not_authorize_deletion(tmp_path):
    path = tmp_path / "faststart.mp4"
    path.write_bytes(MOVIE + MEDIA)
    assert _mp4_duration_sec(str(path)) == 37.25
    assert _mp4_duration_sec(str(path), strict=True) is None
    assert _mp4_duration_sec(str(path)) == 37.25


@pytest.mark.parametrize("contents", [
    b"", MEDIA, MOVIE, MEDIA + _header(), MEDIA + MOVIE[:-1], MEDIA + MOVIE + b"x",
    _box(b"mdat") + MOVIE, MEDIA + _box(b"moov", _header() + _header()),
    MEDIA + _box(b"moov", _header(version=2)), MEDIA + _box(b"moov", _header(scale=0)),
    MEDIA + _box(b"moov", _header(duration=0)), MEDIA + _box(b"moov", _header(duration=2**32-1)),
    MEDIA + _box(b"moov", _header(version=1, duration=2**64-1)),
    MEDIA + _box(b"moov", _header() + _box(b"mvex")),
    MEDIA + _box(b"moov", _header() + struct.pack(">I4s", 20, b"trak")),
    MEDIA + _box(b"moov", struct.pack(">I4s", 0, b"mvhd") + _header()[8:]),
    MEDIA + _box(b"moov", struct.pack(">I4s", 1, b"mvhd")),
    struct.pack(">I4s", 0, b"mdat") + MOVIE,
])
def test_retention_rejects_unconfirmed_files(contents):
    assert _closed_segment_duration(io.BytesIO(contents), len(contents)) is None


def test_header_scan_seeks_over_media_and_track_tables():
    class CountingFile(io.BytesIO):
        read_bytes = 0

        def read(self, size=-1):
            payload = super().read(size)
            self.read_bytes += len(payload)
            return payload

    block = bytes(1024 * 1024)
    data = _box(b"mdat", block) + _box(b"moov", _header() + _box(b"trak", block))
    stream = CountingFile(data)
    assert _closed_segment_duration(stream, len(data)) == 37.25
    assert stream.read_bytes == 4 * 8 + 20
