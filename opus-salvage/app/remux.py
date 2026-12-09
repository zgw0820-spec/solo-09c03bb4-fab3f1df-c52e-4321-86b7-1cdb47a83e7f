"""Canonical re-muxing of an intact mono Ogg Opus file.

This is what the archive's "repackaging" step looks like: the exact Opus
audio packets are copied byte-for-byte and in order, while the container is
regenerated — new serial, fresh page boundaries (pagination) and a replacement
OpusTags header.  The OpusHead (including its encoder pre-skip) is preserved so
the decoded PCM remains sample-identical.
"""

from __future__ import annotations

import os
import uuid

from . import opus as opus_mod
from .ogg import build_ogg_stream, parse_pages, reassemble_packets


def remux(
    data: bytes,
    *,
    vendor: str = "opus-salvage-remux",
    extra_comments: list[tuple[str, str]] | None = None,
    serial: int | None = None,
    page_cap: int = 32,
) -> tuple[bytes, dict]:
    """Return ``(remuxed_bytes, facts)`` for a defect-free mono Ogg Opus input.

    ``facts`` describes what changed versus the input (page count, serial, tag
    packet) so callers can prove pagination and tags really did move while the
    audio did not.  ``page_cap`` bounds the segments per rebuilt audio page,
    guaranteeing a different pagination from typical encoders (which pack many
    more packets per page).  Raises ``ValueError`` if the input is not a clean
    stream.
    """
    pages, defects = parse_pages(data)
    if defects:
        raise ValueError(f"cannot remux a defective stream: {defects[0].type}")
    packets, _ = reassemble_packets(pages, defects)

    head_pkt = tags_pkt = None
    audio: list[bytes] = []
    for pkt in packets:
        if pkt.data[:8] == opus_mod.OPUS_HEAD_MAGIC:
            head_pkt = pkt
        elif pkt.data[:8] == opus_mod.OPUS_TAGS_MAGIC:
            tags_pkt = pkt
        else:
            audio.append(pkt.data)
    if head_pkt is None:
        raise ValueError("input has no OpusHead")
    head = opus_mod.parse_opus_head(head_pkt.data)
    if not head.is_mono:
        raise ValueError("only mono streams can be remuxed")

    comments = list(extra_comments or [])
    comments.append(("REPACKAGED_BY", vendor))
    new_tags = opus_mod.build_opus_tags(vendor, comments)

    new_serial = serial if serial is not None else uuid.uuid4().int & 0x7FFFFFFF
    # The encoder lead-in lives only in the OpusHead pre-skip field: the
    # original page granules already run on the post-pre-skip timeline
    # (EOS granule = sum of nominal frame durations minus any end trim).
    # Rebuild with the same convention — bias 0 and the original EOS granule
    # verbatim — so ffmpeg keeps the pre-skip lead-in and renders exactly the
    # same number of output samples, final short frame included.
    final_granule = pages[-1].granule
    rebuilt = build_ogg_stream(
        head_pkt.data,
        new_tags,
        [(packet, opus_mod.packet_nominal_samples(packet)) for packet in audio],
        serial=new_serial,
        pre_skip=head.pre_skip,
        granule_bias=0,
        final_granule=final_granule,
        page_cap=page_cap,
    )
    new_pages, new_defects = parse_pages(rebuilt)
    if new_defects:  # pragma: no cover - builder always emits valid pages
        raise RuntimeError("remuxer produced a defective stream")

    facts = {
        "old_serial": pages[0].serial,
        "new_serial": new_serial,
        "old_page_count": len(pages),
        "new_page_count": len(new_pages),
        "old_tags": tags_pkt.data if tags_pkt is not None else b"",
        "new_tags": new_tags,
        "audio_packet_count": len(audio),
        "final_granule": final_granule,
    }
    return rebuilt, facts
