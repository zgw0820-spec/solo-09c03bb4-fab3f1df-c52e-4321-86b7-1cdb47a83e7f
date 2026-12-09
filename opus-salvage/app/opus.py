"""Opus packet/header parsing (RFC 6716 / RFC 7845).

Only what the salvager needs: the identification header, the TOC-based
nominal duration of a packet at 48 kHz, and a structural sanity check so a
garbage packet is never mistaken for audio.
"""

from __future__ import annotations

from dataclasses import dataclass

OPUS_HEAD_MAGIC = b"OpusHead"
OPUS_TAGS_MAGIC = b"OpusTags"
SAMPLE_RATE = 48000

# RFC 6716 section 3.1 table 1: configs 0..15 use 60 ms frames, 16..31 use 20 ms.
_FRAME_MS = (60,) * 16 + (20,) * 16


class OpusError(ValueError):
    pass


@dataclass
class OpusHead:
    raw: bytes
    version: int
    channels: int
    pre_skip: int
    input_sample_rate: int
    output_gain: int
    mapping_family: int

    @property
    def is_mono(self) -> bool:
        return self.channels == 1


def parse_opus_head(packet: bytes) -> OpusHead:
    if packet[:8] != OPUS_HEAD_MAGIC:
        raise OpusError("identification header does not start with 'OpusHead'")
    if len(packet) < 19:
        raise OpusError(f"OpusHead packet is {len(packet)} bytes, at least 19 are required")
    version = packet[8]
    if version != 1:
        raise OpusError(f"unsupported OpusHead version {version} (only 1 is defined)")
    channels = packet[9]
    if channels < 1:
        raise OpusError("OpusHead declares zero channels")
    pre_skip = int.from_bytes(packet[10:12], "little")
    input_rate = int.from_bytes(packet[12:16], "little")
    gain = int.from_bytes(packet[16:18], "little", signed=True)
    mapping_family = packet[18]
    if mapping_family != 0:
        needed = 19 + (2 + channels) if mapping_family in (1, 255) else 19 + 4 + channels
        if len(packet) < needed:
            raise OpusError(
                f"channel mapping family {mapping_family} needs {needed} header bytes, got {len(packet)}"
            )
    return OpusHead(packet, version, channels, pre_skip, input_rate, gain, mapping_family)


def nominal_frame_count(toc: int) -> int:
    """Number of frames in a packet according to its TOC code."""
    code = toc & 0x03
    if code in (0, 1, 2):
        return 1 if code == 0 else 2
    return -1  # arbitrary number of frames; needs the padding byte


def packet_nominal_samples(packet: bytes) -> int:
    """Nominal PCM duration of an Opus packet, expressed in 48 kHz samples.

    For arbitrary-frame VBR packets the true final frame can be shorter than
    nominal; callers should prefer granule-position anchors when available.
    """
    if len(packet) < 1:
        raise OpusError("empty packet cannot be an Opus packet")
    toc = packet[0]
    config = toc >> 3
    frame_ms = _FRAME_MS[config]
    nominal = frame_ms * SAMPLE_RATE // 1000
    code = toc & 0x03
    if code == 0:
        return nominal
    if code in (1, 2):
        return nominal * 2
    if len(packet) < 2:
        raise OpusError("arbitrary-frame packet is missing its frame-count byte")
    frame_count = packet[1] & 0x3F
    if frame_count == 0:
        raise OpusError("arbitrary-frame packet declares zero frames")
    return nominal * frame_count


def structurally_valid(packet: bytes) -> bool:
    """Cheap checks independent of a decoder; the decoder remains the final judge."""
    if len(packet) < 1:
        return False
    toc = packet[0]
    code = toc & 0x03
    if code == 3:
        if len(packet) < 2:
            return False
        if packet[1] & 0x3F == 0:
            return False
    return True


def build_opus_tags(vendor_string: str, comments: list[tuple[str, str]] | None = None) -> bytes:
    """Build a conforming OpusTags comment header packet (RFC 7845 section 5).

    Used to produce remuxed replacements whose *tags* differ while every audio
    packet stays byte-identical.
    """
    vendor = vendor_string.encode("utf-8")
    if len(vendor) > 0xFFFFFFFF:
        raise OpusError("vendor string is too long")
    out = bytearray(OPUS_TAGS_MAGIC)
    out += len(vendor).to_bytes(4, "little") + vendor
    out += len(comments or []).to_bytes(4, "little")
    for key, value in comments or []:
        comment = f"{key}={value}".encode("utf-8")
        if len(comment) > 0xFFFFFFFF:
            raise OpusError(f"comment {key!r} is too long")
        out += len(comment).to_bytes(4, "little") + comment
    return bytes(out)
