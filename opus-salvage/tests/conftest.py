"""Shared pytest fixtures and byte-level Ogg corruption helpers."""

from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Point the engine at the local static ffmpeg when present; container uses PATH.
local_ffmpeg = ROOT.parent / "tools" / "ffmpeg" / "ffmpeg"
if local_ffmpeg.exists():
    os.environ.setdefault("SALVAGE_FFMPEG", str(local_ffmpeg))

from app.ogg import OGG_MAGIC, ogg_crc  # noqa: E402

GOOD = ROOT / "samples" / "good" / "interview_good.ogg"
CORRUPTED = ROOT / "samples" / "corrupted" / "interview_cross_page_cut.ogg"


@pytest.fixture(scope="session")
def good_bytes() -> bytes:
    return GOOD.read_bytes()


@pytest.fixture(scope="session")
def corrupted_bytes() -> bytes:
    return CORRUPTED.read_bytes()


def iter_page_offsets(data: bytes):
    pos = 0
    while pos < len(data):
        if data[pos : pos + 4] != OGG_MAGIC:
            break
        nseg = data[pos + 26]
        total = 27 + nseg + sum(data[pos + 27 : pos + 27 + nseg])
        yield pos, total
        pos += total


def page_at(data: bytes, sequence: int) -> int:
    """Return the file offset of the page carrying the given sequence number."""
    for offset, _size in iter_page_offsets(data):
        if struct.unpack_from("<I", data, offset + 18)[0] == sequence:
            return offset
    raise KeyError(sequence)


def flip_payload_byte(data: bytes, sequence: int) -> bytes:
    """Corrupt one payload byte without fixing the CRC -> bad_crc defect."""
    out = bytearray(data)
    offset = page_at(out, sequence)
    nseg = out[offset + 26]
    victim = offset + 27 + nseg + 2
    out[victim] ^= 0xFF
    return bytes(out)


def bump_sequence(data: bytes, from_sequence: int, delta: int = 2) -> bytes:
    """Increase the sequence number of one page and all following pages."""
    out = bytearray(data)
    start = page_at(out, from_sequence)
    for offset, _size in iter_page_offsets(bytes(out)):
        if offset >= start:
            seq = struct.unpack_from("<I", out, offset + 18)[0]
            struct.pack_into("<I", out, offset + 18, (seq + delta) & 0xFFFFFFFF)
            # Recompute CRC so the only defect is the sequence jump.
            nseg = out[offset + 26]
            end = offset + 27 + nseg + sum(out[offset + 27 : offset + 27 + nseg])
            page = bytes(out[offset:end])
            crc = ogg_crc(page[:22] + b"\x00\x00\x00\x00" + page[26:])
            struct.pack_into("<I", out, offset + 22, crc)
    return bytes(out)


def break_magic(data: bytes, sequence: int) -> bytes:
    out = bytearray(data)
    offset = page_at(out, sequence)
    out[offset : offset + 4] = b"NOgg"
    return bytes(out)


def truncate_at_page(data: bytes, sequence: int) -> bytes:
    # Keep the full page header + segment table but drop half the declared
    # payload, producing an incomplete page with a populated lacing table.
    offset = page_at(data, sequence)
    nseg = data[offset + 26]
    payload_start = offset + 27 + nseg
    return data[: payload_start + 5]


def corrupt_head_packet(data: bytes) -> bytes:
    """Flip a byte inside the OpusHead payload (page 0); CRC then fails too."""
    out = bytearray(data)
    nseg = out[26]
    victim = 27 + nseg + 9  # inside OpusHead, e.g. the channel/version area
    out[victim] ^= 0x01
    return bytes(out)


@pytest.fixture
def stereo_ogg(tmp_path: Path) -> Path:
    import soundfile as sf

    path = tmp_path / "stereo.ogg"
    x = np.zeros((4800, 2), dtype=np.float32)
    sf.write(str(path), x, 48000, format="OGG", subtype="OPUS")
    return path
