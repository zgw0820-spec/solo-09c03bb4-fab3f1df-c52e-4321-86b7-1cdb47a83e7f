"""Engine-level salvage tests (require a working ffmpeg on SALVAGE_FFMPEG/PATH)."""

from __future__ import annotations

import shutil
import subprocess

import numpy as np
import pytest

from app.salvage import HeaderRejected, salvage

from conftest import (
    bump_sequence,
    break_magic,
    corrupt_head_packet,
    flip_payload_byte,
    truncate_at_page,
)

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None
    and not __import__("os").environ.get("SALVAGE_FFMPEG"),
    reason="ffmpeg not available",
)


def ffmpeg_f32(path) -> np.ndarray:
    proc = subprocess.run(
        [
            __import__("os").environ.get("SALVAGE_FFMPEG", "ffmpeg"),
            "-hide_banner", "-loglevel", "error", "-i", str(path),
            "-ac", "1", "-ar", "48000", "-f", "f32le", "pipe:1",
        ],
        capture_output=True, check=True,
    )
    return np.frombuffer(proc.stdout, dtype="<f4").copy()


def test_intact_file_single_segment_matches_ffmpeg(good_bytes, tmp_path):
    report, segments, _h, _t = salvage(good_bytes)
    assert report.discarded_packet_count == 0
    assert report.defects == []
    assert len(segments) == 1
    seg = segments[0]
    assert seg.start_sample == 0
    assert seg.sample_count == seg.end_sample - seg.start_sample

    ref_path = tmp_path / "ref.ogg"
    ref_path.write_bytes(good_bytes)
    ref = ffmpeg_f32(ref_path)
    assert len(seg.pcm) == len(ref)
    assert np.array_equal(seg.pcm, ref)  # bit-exact vs `ffmpeg -i original`


def test_corrupted_cross_page_cut_produces_two_segments(corrupted_bytes):
    report, segments, _h, _t = salvage(corrupted_bytes)
    assert len(segments) == 2
    assert report.discarded_packet_count == 1
    first, second = segments
    # Coordinates are original-timeline positions, so the dropped packet leaves
    # a real, positive gap between the two segments rather than abutting them.
    assert first.start_sample == 0
    assert second.start_sample > first.end_sample
    gap = second.start_sample - first.end_sample
    assert gap > 0
    # Each segment still decodes to exactly its declared interval length.
    for seg in segments:
        assert len(seg.pcm) == seg.sample_count
        assert seg.sample_count > 0
        assert seg.end_sample - seg.start_sample == seg.sample_count
    # Defect is offset-anchored and explains the CRC failure.
    assert any(d["type"] == "bad_crc" for d in report.defects)
    bad = next(d for d in report.defects if d["type"] == "bad_crc")
    assert bad["offset"] >= 0 and "CRC" in bad["reason"]


def test_packets_on_both_sides_of_bad_page_are_kept(good_bytes):
    damaged = flip_payload_byte(good_bytes, 3)  # an interior audio page
    report, segments, _h, _t = salvage(damaged)
    # Audio still exists both before and after the defect.
    assert len(segments) >= 2
    assert segments[0].start_sample == 0
    assert all(s.sample_count == len(s.pcm) for s in segments)
    assert any(d["type"] == "bad_crc" for d in report.defects)


def test_sequence_jump_splits_segments(good_bytes):
    damaged = bump_sequence(good_bytes, 3, delta=2)
    report, segments, _h, _t = salvage(damaged)
    assert any(d["type"] == "sequence_gap" for d in report.defects)
    assert len(segments) >= 2
    for seg in segments:
        assert len(seg.pcm) == seg.sample_count


def test_bad_magic_still_salvages_later_audio(good_bytes):
    damaged = break_magic(good_bytes, 3)
    report, segments, _h, _t = salvage(damaged)
    assert any(d["type"] == "bad_magic" for d in report.defects)
    # Later, fully locatable packets remain downloadable.
    assert segments
    assert all(len(s.pcm) == s.sample_count for s in segments)


def test_truncation_drops_unterminated_packet(good_bytes):
    damaged = truncate_at_page(good_bytes, 4)
    report, segments, _h, _t = salvage(damaged)
    assert any(d["type"] == "truncation" for d in report.defects)
    assert segments
    for seg in segments:
        assert len(seg.pcm) == seg.sample_count


def test_damaged_header_is_rejected(good_bytes):
    with pytest.raises(HeaderRejected) as exc:
        salvage(corrupt_head_packet(good_bytes))
    assert "OpusHead" in exc.value.reason or "header" in exc.value.reason.lower()


def test_missing_header_rejected():
    with pytest.raises(HeaderRejected):
        salvage(b"this is not an ogg file at all" * 10)


def test_stereo_rejected(stereo_ogg):
    from app.salvage import HeaderRejected as HR

    with pytest.raises(HR):
        salvage(stereo_ogg.read_bytes())


def test_segment_wav_is_16bit_pcm_exact_length(good_bytes):
    from app.salvage import _wav_bytes, float_to_pcm16

    _r, segments, *_ = salvage(good_bytes)
    seg = segments[0]
    wav = _wav_bytes(float_to_pcm16(seg.pcm), seg.sample_count)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    assert wav[20:22] == b"\x01\x00"  # PCM
    assert wav[22:24] == b"\x01\x00"  # mono
    assert int.from_bytes(wav[24:28], "little") == 48000
    assert int.from_bytes(wav[34:36], "little") == 16  # bits per sample
    data_bytes = int.from_bytes(wav[40:44], "little")
    assert data_bytes == seg.sample_count * 2
