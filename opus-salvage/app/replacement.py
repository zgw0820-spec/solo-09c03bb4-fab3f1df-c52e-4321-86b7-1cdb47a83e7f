"""Verification rules for swapping a re-muxed Ogg Opus file into an existing job.

The archive allows a replacement container only when it is a *repackaging* of
the exact same recording:

* both the current original and the replacement are **complete** single
  logical stream, single channel (mono) Ogg Opus files — no bad pages, no
  missing tail, no foreign logical streams;
* the replacement may change page boundaries (pagination) and the OpusTags
  header, but the **audio packet bytes and their order must be identical**;
* the PCM obtained by decoding the two files must match **sample for sample**.

Any failure raises :class:`ReplacementRejected` carrying a stable machine
readable ``reason`` code and a human explanation; the caller then keeps the
old original and its manifest untouched.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import opus as opus_mod
from .ogg import parse_pages, reassemble_packets
from .salvage import _decode_ogg


class ReplacementRejected(Exception):
    """A candidate replacement fails the archive's swap-in rules."""

    def __init__(self, reason: str, detail: str, defects: list[dict] | None = None):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail
        self.defects = defects or []


@dataclass
class StreamInfo:
    """Result of the strict, defect-free analysis of one Ogg Opus file."""

    serial: int
    opus_head: bytes
    opus_tags: bytes
    audio_packets: list[bytes]
    channels: int
    pre_skip: int
    page_count: int
    pcm: np.ndarray
    pcm_sample_count: int
    size: int

    def to_summary(self) -> dict:
        return {
            "serial": f"0x{self.serial:08x}",
            "channels": self.channels,
            "pre_skip": self.pre_skip,
            "page_count": self.page_count,
            "audio_packet_count": len(self.audio_packets),
            "pcm_sample_count": self.pcm_sample_count,
            "size": self.size,
        }


def analyze_intact_stream(data: bytes, label: str) -> StreamInfo:
    """Parse one file and prove it is a complete single-stream mono Ogg Opus.

    ``label`` ("original"/"replacement") only flavours error messages.
    """
    if not data:
        raise ReplacementRejected("empty_file", f"the {label} file is empty")

    pages, defects = parse_pages(data)
    packets, defects = reassemble_packets(pages, defects)

    if defects:
        first = defects[0]
        raise ReplacementRejected(
            "container_defect",
            f"the {label} is not a complete Ogg stream: {first.type} at byte "
            f"{first.offset} ({first.reason})",
            [d.to_dict() for d in defects],
        )
    if not pages:
        raise ReplacementRejected("not_ogg_opus", f"the {label} contains no Ogg pages")

    serials = {p.serial for p in pages}
    if len(serials) != 1:
        raise ReplacementRejected(
            "multiple_logical_streams",
            f"the {label} carries {len(serials)} logical stream serials "
            f"({sorted(f'0x{s:08x}' for s in serials)}); exactly one is required",
        )
    if not pages[0].is_bos:
        raise ReplacementRejected(
            "incomplete_stream", f"the {label} does not begin with a beginning-of-stream page"
        )
    if not pages[-1].is_eos:
        raise ReplacementRejected(
            "missing_end_of_stream",
            f"the {label} has no end-of-stream page; the tail of the recording is missing",
        )
    expected = list(range(len(pages)))
    actual = [p.sequence for p in pages]
    if actual != expected:
        raise ReplacementRejected(
            "incomplete_stream",
            f"the {label} page sequence {actual} is not the contiguous range {expected}",
        )

    head_pkt = tags_pkt = None
    audio_packets: list[bytes] = []
    for pkt in packets:
        if pkt.data[:8] == opus_mod.OPUS_HEAD_MAGIC:
            head_pkt = pkt
        elif pkt.data[:8] == opus_mod.OPUS_TAGS_MAGIC:
            tags_pkt = pkt
        else:
            audio_packets.append(pkt.data)

    if head_pkt is None:
        raise ReplacementRejected(
            "not_ogg_opus", f"the {label} has no OpusHead identification header"
        )
    try:
        head = opus_mod.parse_opus_head(head_pkt.data)
    except opus_mod.OpusError as exc:
        raise ReplacementRejected(
            "invalid_opus_head", f"the {label} carries an invalid OpusHead: {exc}"
        ) from exc
    if not head.is_mono:
        raise ReplacementRejected(
            "not_mono",
            f"only mono recordings are accepted; the {label} declares {head.channels} channel(s)",
        )
    if not audio_packets:
        raise ReplacementRejected(
            "no_audio_packets", f"the {label} contains no Opus audio packets"
        )
    for index, packet in enumerate(audio_packets):
        if not opus_mod.structurally_valid(packet):
            raise ReplacementRejected(
                "invalid_opus_packet",
                f"audio packet {index} of the {label} fails Opus structural checks",
            )

    # The decoder is the final judge that the stream is whole and playable.
    try:
        pcm = _decode_ogg(data)
    except RuntimeError as exc:
        raise ReplacementRejected(
            "undecodable_stream", f"ffmpeg cannot decode the {label}: {exc}"
        ) from exc

    return StreamInfo(
        serial=serials.pop(),
        opus_head=head_pkt.data,
        opus_tags=tags_pkt.data if tags_pkt is not None else b"",
        audio_packets=audio_packets,
        channels=head.channels,
        pre_skip=head.pre_skip,
        page_count=len(pages),
        pcm=pcm,
        pcm_sample_count=len(pcm),
        size=len(data),
    )


def verify_replacement(current: bytes, candidate: bytes) -> tuple[StreamInfo, StreamInfo]:
    """Validate a replacement against the job's current original.

    Returns ``(current_info, candidate_info)`` on success; raises
    :class:`ReplacementRejected` with a reason code otherwise.
    """
    current_info = analyze_intact_stream(current, "current original")
    candidate_info = analyze_intact_stream(candidate, "replacement")

    if len(candidate_info.audio_packets) != len(current_info.audio_packets):
        raise ReplacementRejected(
            "audio_changed",
            f"audio packet count changed: original has "
            f"{len(current_info.audio_packets)}, replacement has "
            f"{len(candidate_info.audio_packets)}",
        )

    for index, (old_packet, new_packet) in enumerate(
        zip(current_info.audio_packets, candidate_info.audio_packets)
    ):
        if old_packet != new_packet:
            raise ReplacementRejected(
                "audio_changed",
                f"audio packet {index} differs between the original and the "
                "replacement; the audio packets must be identical and in the "
                "same order",
            )

    if candidate_info.pcm_sample_count != current_info.pcm_sample_count:
        raise ReplacementRejected(
            "audio_changed",
            f"decoded PCM length changed: original decodes to "
            f"{current_info.pcm_sample_count} sample(s), replacement to "
            f"{candidate_info.pcm_sample_count}",
        )
    if not np.array_equal(candidate_info.pcm, current_info.pcm):
        diff = int(np.count_nonzero(candidate_info.pcm != current_info.pcm))
        raise ReplacementRejected(
            "pcm_mismatch",
            f"decoded PCM is not sample-identical: {diff} of "
            f"{current_info.pcm_sample_count} sample(s) differ",
        )

    return current_info, candidate_info
