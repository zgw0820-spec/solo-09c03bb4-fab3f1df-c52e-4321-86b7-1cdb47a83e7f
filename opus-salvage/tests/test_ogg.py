"""Unit tests for the Ogg container layer (no decoder needed)."""

from __future__ import annotations

import struct

from app.ogg import (
    build_ogg_stream,
    parse_pages,
    reassemble_packets,
)
from app.opus import packet_nominal_samples, parse_opus_head, structurally_valid

from conftest import (
    bump_sequence,
    break_magic,
    corrupt_head_packet,
    flip_payload_byte,
    page_at,
    truncate_at_page,
)


def test_crc_agrees_with_real_encoder_pages(good_bytes):
    # Every page written by a conforming encoder must validate under our CRC.
    pages, defects = parse_pages(good_bytes)
    assert defects == []
    assert all(p.crc_ok for p in pages)
    # And flipping one byte must make exactly that page fail.
    from conftest import flip_payload_byte

    damaged = flip_payload_byte(good_bytes, pages[2].sequence)
    dpages, ddefects = parse_pages(damaged)
    assert sum(1 for p in dpages if not p.crc_ok) == 1
    assert any(d.type == "bad_crc" for d in ddefects)


def test_good_file_pages_all_valid(good_bytes):
    pages, defects = parse_pages(good_bytes)
    assert pages
    assert all(p.good for p in pages)
    assert defects == []
    assert [p.sequence for p in pages] == list(range(len(pages)))


def test_bad_crc_is_reported_with_offset(good_bytes):
    damaged = flip_payload_byte(good_bytes, 2)
    pages, defects = parse_pages(damaged)
    bad = [p for p in pages if not p.crc_ok]
    assert len(bad) == 1
    assert bad[0].offset == page_at(damaged, 2)
    assert any(d.type == "bad_crc" and d.offset == bad[0].offset for d in defects)
    assert all("0x" in d.reason for d in defects if d.type == "bad_crc")


def test_bad_magic_resyncs_and_reports_offset(good_bytes):
    target_offset = page_at(good_bytes, 3)
    damaged = break_magic(good_bytes, 3)
    pages, defects = parse_pages(damaged)
    types = [d.type for d in defects]
    assert "bad_magic" in types
    bad_magic = next(d for d in defects if d.type == "bad_magic")
    assert bad_magic.offset == target_offset
    # Parsing recovers and still reads later pages.
    assert pages[-1].good


def test_sequence_gap_detected(good_bytes):
    damaged = bump_sequence(good_bytes, 3, delta=2)
    _pages, defects = parse_pages(damaged)
    gaps = [d for d in defects if d.type == "sequence_gap"]
    assert gaps
    assert gaps[0].offset == page_at(damaged, 5)  # page that breaks the expected sequence


def test_truncation_is_reported(good_bytes):
    damaged = truncate_at_page(good_bytes, 4)
    pages, defects = parse_pages(damaged)
    assert any(d.type == "truncation" for d in defects)
    # The final incomplete page is flagged, not silently accepted.
    assert pages[-1].complete is False


def test_cross_page_packet_discarded_whole(corrupted_bytes):
    pages, defects = parse_pages(corrupted_bytes)
    packets, _extra = reassemble_packets(pages, defects)
    tainted = [p for p in packets if p.tainted]
    # Exactly one audio packet crosses the corrupted continuation page.
    audio_tainted = [p for p in tainted if p.data[:8] not in (b"OpusHead", b"OpusTags")]
    assert len(audio_tainted) == 1
    victim = audio_tainted[0]
    # It spans multiple pages and is marked incomplete/untreatable.
    assert len(victim.page_span) >= 2


def test_rebuild_roundtrips_through_parser(good_bytes):
    pages, defects = parse_pages(good_bytes)
    packets, defects = reassemble_packets(pages, defects)
    head = next(p for p in packets if p.data[:8] == b"OpusHead")
    tags = next(p for p in packets if p.data[:8] == b"OpusTags")
    audio = [p for p in packets if p.data[:8] not in (b"OpusHead", b"OpusTags")]
    payload = build_ogg_stream(
        head.data, tags.data,
        [(p.data, packet_nominal_samples(p.data)) for p in audio],
        pre_skip=0,
    )
    new_pages, new_defects = parse_pages(payload)
    assert new_defects == []
    assert all(p.good for p in new_pages)
    assert new_pages[0].is_bos and new_pages[-1].is_eos


def test_rebuilt_pages_respect_255_segment_limit(good_bytes):
    # A deliberately huge packet forces multiple pages and continuation flags.
    head = bytearray(19)
    head[0:8] = b"OpusHead"
    head[8] = 1
    head[9] = 1
    giant = bytes([0xF8]) + b"\x00" * 70000
    blob = build_ogg_stream(bytes(head), b"", [(giant, 960)], pre_skip=0)
    pages, defects = parse_pages(blob)
    assert defects == []
    assert all(len(p.segment_lacing) <= 255 for p in pages)
    assert any(p.is_continued for p in pages)


def test_opus_head_and_toc():
    head = bytearray(19)
    head[0:8] = b"OpusHead"
    head[8] = 1
    head[9] = 1
    struct.pack_into("<H", head, 10, 312)
    parsed = parse_opus_head(bytes(head))
    assert parsed.is_mono and parsed.pre_skip == 312
    # TOC config 0 -> 60 ms = 2880 samples; config 16 -> 20 ms = 960 samples.
    assert packet_nominal_samples(bytes([0x00])) == 2880
    assert packet_nominal_samples(bytes([0x00 | (16 << 3)])) == 960
    assert not structurally_valid(b"")
    # code 3 needs the frame-count byte; code 0 (single frame) is valid alone.
    assert not structurally_valid(bytes([0x03]))
    assert structurally_valid(bytes([0x00]))


def test_corrupt_head_packet_is_parse_level_defect(good_bytes):
    damaged = corrupt_head_packet(good_bytes)
    pages, defects = parse_pages(damaged)
    assert any(d.type == "bad_crc" for d in defects)
    assert not pages[0].good
