"""Salvage engine: turn a possibly damaged Ogg Opus upload into safe audio segments.

Pipeline
--------
1. Parse every Ogg page, classifying each as good/bad with offset-anchored defects.
2. Reassemble packets; anything touching a bad page, a gap, or EOF is tainted
   and discarded *whole* (so cross-gap packets never get spliced).
3. Validate the Opus identification header.  Header damage rejects the upload.
4. Anchor every retained audio packet in 48 kHz sample coordinates using the
   original granule positions, zeroing the coordinate system at the first
   playable sample (the original pre-skip is subtracted out).
5. Group retained packets into contiguous runs (segments separated by drops).
6. Decode each run by rebuilding a valid single-stream Ogg file with
   pre-skip 0, and produce exact-length 16-bit PCM WAV.
"""

from __future__ import annotations

import os
import struct
import subprocess
from dataclasses import dataclass, field

import numpy as np

from . import opus as opus_mod
from .ogg import (
    OggPage,
    Packet,
    build_ogg_stream,
    parse_pages,
    reassemble_packets,
    Defect,
)

SAMPLE_RATE = opus_mod.SAMPLE_RATE
FFMPEG_BIN = os.environ.get("SALVAGE_FFMPEG", "ffmpeg")


class HeaderRejected(Exception):
    """Raised when the Opus identification header is missing or damaged."""

    def __init__(self, reason: str, defects: list[Defect] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.defects = defects or []


@dataclass
class AudioPacketInfo:
    packet: Packet
    start_sample: int
    end_sample: int  # exclusive
    duration: int
    anchored: bool  # granule anchor used (otherwise nominal TOC duration)


@dataclass
class Segment:
    index: int
    start_sample: int  # inclusive, original recording coordinates, first playable sample = 0
    end_sample: int  # exclusive
    sample_count: int
    packet_count: int
    packet_indices: list[int]
    rebuilt_ogg: bytes = field(repr=False, default=b"")
    pcm: np.ndarray | None = field(repr=False, default=None)


@dataclass
class SalvageReport:
    accepted: bool
    source_size: int
    serial: int | None
    channels: int | None
    pre_skip: int
    first_playable_sample: int
    defects: list[dict]
    retained_packet_count: int
    discarded_packet_count: int
    segments: list[dict]


def _run_ffmpeg(ogg_bytes: bytes, codec_args: list[str]) -> bytes:
    proc = subprocess.run(
        [
            FFMPEG_BIN,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            *codec_args,
            "pipe:1",
        ],
        input=ogg_bytes,
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}): {detail}")
    return proc.stdout


def _decode_ogg(ogg_bytes: bytes) -> np.ndarray:
    """Decode an in-memory Ogg Opus blob to mono float32 PCM at 48 kHz."""
    raw = _run_ffmpeg(ogg_bytes, ["-f", "f32le", "-c:a", "pcm_f32le"])
    return np.frombuffer(raw, dtype="<f4").copy()


def _wav_via_ffmpeg(ogg_bytes: bytes, sample_count: int) -> bytes:
    """Render a canonical mono 16-bit PCM WAV using ffmpeg's own conversion.

    ffmpeg produces the s16 PCM (so quantization matches a direct
    ``ffmpeg -i original.ogg -c:a pcm_s16le`` run); we only wrap its raw samples
    in a fixed 44-byte WAV header, keeping the on-disk layout predictable and
    the data length exactly ``sample_count * 2``.
    """
    pcm16 = _run_ffmpeg(ogg_bytes, ["-f", "s16le", "-c:a", "pcm_s16le"])
    return _wav_bytes(pcm16, sample_count)


def float_to_pcm16(samples: np.ndarray) -> bytes:
    """Convert float32 [-1, 1] to clipped 16-bit little-endian PCM.

    Rounding uses round-half-away-from-zero, matching ffmpeg's default
    float->s16 conversion semantics.
    """
    clipped = np.clip(samples, -1.0, 1.0)
    positive = clipped >= 0
    scaled = np.where(positive, clipped * 32767.0, clipped * 32768.0)
    rounded = np.where(positive, np.floor(scaled + 0.5), np.ceil(scaled - 0.5))
    return rounded.astype("<i2").tobytes()


def _wav_bytes(pcm16: bytes, sample_count: int) -> bytes:
    byte_rate = SAMPLE_RATE * 2
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm16)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, byte_rate, 2, 16)
    header += b"data" + struct.pack("<I", len(pcm16))
    out = header + pcm16
    if len(out) - 44 != sample_count * 2:
        raise RuntimeError("WAV length does not match segment sample count")
    return out


def _find_identification(packets: list[Packet]) -> tuple[Packet | None, Packet | None, list[Packet]]:
    head_pkt = tags_pkt = None
    audio: list[Packet] = []
    for pkt in packets:
        if pkt.data[:8] == opus_mod.OPUS_HEAD_MAGIC:
            head_pkt = pkt
        elif pkt.data[:8] == opus_mod.OPUS_TAGS_MAGIC:
            tags_pkt = pkt
        else:
            audio.append(pkt)
    return head_pkt, tags_pkt, audio


def salvage(data: bytes) -> tuple[SalvageReport, list[Segment], bytes | None, bytes | None]:
    """Analyse one upload. Returns (report, segments, opus_head, opus_tags)."""
    pages, defects = parse_pages(data)
    packets, defects = reassemble_packets(pages, defects)

    # Pages belonging to other logical bitstreams (wrong serial) are not audio
    # we may trust as part of *the* stream; mark and ignore them.
    head_pkt, tags_pkt, audio_packets = _find_identification(packets)

    if head_pkt is None:
        raise HeaderRejected(
            "no intact Opus identification header (OpusHead) found; refusing the upload",
            defects,
        )
    if head_pkt.tainted or not head_pkt.complete:
        reasons = "; ".join(head_pkt.taint_reasons) or "header packet incomplete"
        raise HeaderRejected(f"Opus identification header is damaged ({reasons})", defects)

    try:
        head = opus_mod.parse_opus_head(head_pkt.data)
    except opus_mod.OpusError as exc:
        raise HeaderRejected(f"invalid OpusHead: {exc}", defects) from exc
    if not head.is_mono:
        raise HeaderRejected(
            f"only mono streams are accepted, header declares {head.channels} channel(s)",
            defects,
        )

    serial = _serial_of_header_page(pages, head_pkt)

    if serial is not None:
        for page in pages:
            if page.serial != serial and not any(
                d.type == "foreign_logical_stream" for d in page.defects
            ):
                defect = Defect(
                    "foreign_logical_stream",
                    page.offset,
                    f"page serial 0x{page.serial:08x} differs from OpusHead serial "
                    f"0x{serial:08x}; page ignored",
                    page.sequence,
                )
                page.defects.append(defect)
                defects.append(defect)

    # Build page lookup by sequence number (all retained pages use one serial).
    page_by_seq: dict[int, OggPage] = {p.sequence: p for p in pages if serial is None or p.serial == serial}

    # Discard tainted packets whole.  Also drop structurally invalid ones.
    retained: list[Packet] = []
    discarded = 0
    for pkt in audio_packets:
        if serial is not None and pkt.page_span:
            owning = [page_by_seq.get(s) for s in pkt.page_span]
            if any(pg is not None and pg.serial != serial for pg in owning):
                pkt.add_taint("packet spans a foreign logical stream page")
        if pkt.tainted or not pkt.complete:
            discarded += 1
            continue
        if not opus_mod.structurally_valid(pkt.data):
            discarded += 1
            defects.append(
                Defect(
                    "invalid_opus_packet",
                    pkt.start_offset,
                    f"audio packet {pkt.index} fails Opus structural checks; discarded",
                    pkt.completes_on_page,
                )
            )
            continue
        retained.append(pkt)

    # Anchor packets in original-recording sample coordinates.
    infos = _anchor_packets(retained, page_by_seq, head.pre_skip)

    # A perfectly intact recording is decoded straight from the original bytes.
    # Its PCM is therefore identical to `ffmpeg -i original.ogg` by construction.
    intact = (
        discarded == 0
        and not defects
        and bool(infos)
        and infos[0].packet.index == min(p.index for p in audio_packets)
        and infos[-1].packet.index == max(p.index for p in audio_packets)
    )

    # Group into contiguous runs; any index gap (dropped packet) splits them.
    segments = _group_segments(
        infos, head, tags_pkt.data if tags_pkt else b"",
        original=data if intact else None,
    )

    report = SalvageReport(
        accepted=True,
        source_size=len(data),
        serial=serial,
        channels=head.channels,
        pre_skip=head.pre_skip,
        first_playable_sample=head.pre_skip,
        defects=[d.to_dict() for d in defects],
        retained_packet_count=len(retained),
        discarded_packet_count=discarded,
        segments=[
            {
                "index": seg.index,
                "start_sample": seg.start_sample,
                "end_sample": seg.end_sample,
                "sample_count": seg.sample_count,
                "packet_count": seg.packet_count,
                "packet_indices": seg.packet_indices,
            }
            for seg in segments
        ],
    )
    return report, segments, head.raw, tags_pkt.data if tags_pkt else None


def _serial_of_header_page(pages: list[OggPage], head_pkt: Packet) -> int | None:
    for seq in head_pkt.page_span:
        for page in pages:
            if page.sequence == seq:
                return page.serial
    return None


def _anchor_packets(
    packets: list[Packet], page_by_seq: dict[int, OggPage], pre_skip: int
) -> list[AudioPacketInfo]:
    """Locate retained packets in *original recording* sample coordinates.

    Sample 0 is the first playable sample (the encoder pre-skip is removed).
    Positions come from the good pages' granule positions, so packets dropped at
    a defect leave a genuine gap between segments instead of being compressed
    out.  The ``duration`` carried on each info is the packet's *nominal* TOC
    frame length, used when rebuilding a decodable stream; true per-segment
    output lengths are taken from the decoder afterwards.
    """
    if not packets:
        return []

    nominal = [opus_mod.packet_nominal_samples(p.data) for p in packets]

    # Group retained packets by the good page on which they complete; that
    # page's granule is the original-timeline end of the whole group.
    infos: list[AudioPacketInfo] = []
    i = 0
    fallback_cursor = 0
    while i < len(packets):
        j = i
        end_seq = packets[i].completes_on_page
        while j + 1 < len(packets) and packets[j + 1].completes_on_page == end_seq:
            j += 1

        group_nominal = sum(nominal[i : j + 1])
        end_page = page_by_seq.get(end_seq)
        anchored = bool(end_page is not None and end_page.good and end_page.granule >= 0)
        if anchored:
            group_end = end_page.granule - pre_skip
        else:
            group_end = fallback_cursor + group_nominal
        group_start = max(0, group_end - group_nominal)

        run = group_start
        for k in range(i, j + 1):
            infos.append(
                AudioPacketInfo(
                    packet=packets[k],
                    start_sample=max(0, run),
                    end_sample=max(0, run + nominal[k]),
                    duration=nominal[k],
                    anchored=anchored,
                )
            )
            run += nominal[k]
        fallback_cursor = group_end
        i = j + 1

    return infos


def _group_segments(
    infos: list[AudioPacketInfo],
    head: opus_mod.OpusHead,
    tags: bytes,
    original: bytes | None = None,
) -> list[Segment]:
    segments: list[Segment] = []
    if not infos:
        return segments

    runs: list[list[AudioPacketInfo]] = []
    current: list[AudioPacketInfo] = [infos[0]]
    for prev, info in zip(infos, infos[1:]):
        if info.packet.index == prev.packet.index + 1:
            current.append(info)
        else:
            runs.append(current)
            current = [info]
    runs.append(current)

    for seg_idx, run in enumerate(runs):
        start_sample = run[0].start_sample

        if original is not None and seg_idx == 0 and len(runs) == 1:
            # Intact whole recording: decode the original directly so the PCM
            # matches a plain `ffmpeg -i` on the uploaded file sample-for-sample.
            rebuilt = original
            pcm = _decode_ogg(rebuilt)
        else:
            audio_pkts = [(i.packet.data, i.duration) for i in run]
            # A salvage run is rebuilt as a fresh stream with pre-skip 0, so
            # the decoder output starts exactly at the run's first sample.
            # Audio packet bytes are kept verbatim; only container bookkeeping
            # is regenerated.
            rebuilt = build_ogg_stream(
                head.raw, tags, audio_pkts, serial=(seg_idx + 1) & 0x7FFFFFFF, pre_skip=0
            )
            pcm = _decode_ogg(rebuilt)

        # The decoder is the authority on the true number of output samples
        # (Opus final frames can be shorter than the nominal TOC duration).  The
        # manifest interval is taken from the actual PCM length, so every WAV
        # has exactly as many samples as its declared interval.
        sample_count = len(pcm)
        end_sample = start_sample + sample_count
        segments.append(
            Segment(
                index=seg_idx,
                start_sample=start_sample,
                end_sample=end_sample,
                sample_count=sample_count,
                packet_count=len(run),
                packet_indices=[i.packet.index for i in run],
                rebuilt_ogg=rebuilt,
                pcm=pcm,
            )
        )
    return segments
