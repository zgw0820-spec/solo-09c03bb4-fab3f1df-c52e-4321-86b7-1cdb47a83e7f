"""Low level Ogg (RFC 3533) page parsing, packet reassembly and stream building.

The parser is deliberately defensive: every page is classified as good or bad
with an explicit, file-offset-anchored reason, so callers can salvage the
packets that are still fully trustworthy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import struct

OGG_MAGIC = b"OggS"
HEADER_FIXED_LEN = 27
# CRC32 polynomial per RFC 3533 section 8.14 (MSB first, no reflection, no xorout).
_CRC_POLY = 0x04C11DB7


def _build_crc_table() -> list[int]:
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ _CRC_POLY) & 0xFFFFFFFF if r & 0x80000000 else (r << 1) & 0xFFFFFFFF
        table.append(r)
    return table


_CRC_TABLE = _build_crc_table()


def ogg_crc(page: bytes) -> int:
    crc = 0
    for b in page:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) & 0xFF) ^ b]
    return crc


@dataclass
class Defect:
    """A single stream defect, anchored to a byte offset in the uploaded file."""

    type: str
    offset: int
    reason: str
    page_sequence: int | None = None

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "offset": self.offset,
            "reason": self.reason,
            "page_sequence": self.page_sequence,
        }


@dataclass
class OggPage:
    offset: int
    header_len: int
    total_len: int
    magic_ok: bool
    version_ok: bool
    crc_ok: bool
    complete: bool  # whole page (header + payload) present in the file
    header_type: int
    granule: int
    serial: int
    sequence: int
    segment_lacing: list[int]
    segments: list[bytes]
    defects: list[Defect] = field(default_factory=list)

    @property
    def is_bos(self) -> bool:
        return bool(self.header_type & 0x02)

    @property
    def is_eos(self) -> bool:
        return bool(self.header_type & 0x04)

    @property
    def is_continued(self) -> bool:
        return bool(self.header_type & 0x01)

    @property
    def good(self) -> bool:
        return self.magic_ok and self.version_ok and self.crc_ok and self.complete and not self.defects


def parse_pages(data: bytes) -> tuple[list[OggPage], list[Defect]]:
    """Parse every Ogg page reachable by (re)synchronisation.

    Returns the pages in stream order and a flat defect list.  Truncated
    trailing pages are emitted with ``complete=False`` so packet reassembly can
    discard anything still open at EOF.
    """
    pages: list[OggPage] = []
    defects: list[Defect] = []
    pos = 0
    n = len(data)
    expected_seq: int | None = None

    while pos < n:
        page_offset = pos
        if n - pos < HEADER_FIXED_LEN:
            defects.append(
                Defect(
                    "truncation",
                    page_offset,
                    f"file ends with {n - pos} byte(s), an Ogg page header needs at least "
                    f"{HEADER_FIXED_LEN} bytes",
                )
            )
            break

        magic = data[pos : pos + 4]
        if magic != OGG_MAGIC:
            defects.append(
                Defect(
                    "bad_magic",
                    page_offset,
                    f"expected capture pattern 'OggS' at page boundary, found {magic!r}",
                )
            )
            nxt = data.find(OGG_MAGIC, pos + 1)
            if nxt < 0:
                defects.append(
                    Defect(
                        "truncation",
                        n,
                        "no further 'OggS' sync word found after bad magic; remainder is unrecoverable",
                    )
                )
                break
            # Bytes between the bad boundary and the next sync word are lost,
            # which necessarily cuts any packet that was still open.
            defects.append(
                Defect(
                    "resync_gap",
                    page_offset,
                    f"resynchronised at byte {nxt}, {nxt - pos} byte(s) between sync words lost",
                )
            )
            pos = nxt
            continue

        version = data[pos + 4]
        header_type = data[pos + 5]
        granule = struct.unpack_from("<q", data, pos + 6)[0]
        serial = struct.unpack_from("<I", data, pos + 14)[0]
        sequence = struct.unpack_from("<I", data, pos + 18)[0]
        stored_crc = struct.unpack_from("<I", data, pos + 22)[0]
        nseg = data[pos + 26]
        header_len = HEADER_FIXED_LEN + nseg

        if n - pos < header_len:
            defects.append(
                Defect(
                    "truncation",
                    page_offset,
                    f"segment table needs {header_len} bytes but only {n - pos} remain",
                    sequence,
                )
            )
            pages.append(
                OggPage(
                    offset=page_offset,
                    header_len=n - pos,
                    total_len=n - pos,
                    magic_ok=True,
                    version_ok=data[pos + 4] == 0,
                    crc_ok=False,
                    complete=False,
                    header_type=header_type if n - pos > 5 else 0,
                    granule=granule if n - pos >= 14 else -1,
                    serial=serial if n - pos >= 18 else 0,
                    sequence=sequence if n - pos >= 22 else -1,
                    segment_lacing=[],
                    segments=[],
                    defects=[defects[-1]],
                )
            )
            break

        lacing = list(data[pos + 27 : pos + header_len])
        payload_len = sum(lacing)
        total_len = header_len + payload_len

        page_defects: list[Defect] = []
        if version != 0:
            reason = f"unsupported Ogg stream structure version {version} (only 0 is defined)"
            defects.append(Defect("bad_version", page_offset, reason, sequence))
            page_defects.append(defects[-1])
            version_ok = False
        else:
            version_ok = True

        if expected_seq is not None and sequence != expected_seq:
            reason = (
                f"page sequence number jumped from {expected_seq - 1} to {sequence}; "
                f"{sequence - expected_seq} page(s) missing"
                if sequence > expected_seq
                else f"page sequence number {sequence} out of order (expected {expected_seq})"
            )
            defects.append(Defect("sequence_gap", page_offset, reason, sequence))
            page_defects.append(defects[-1])
        expected_seq = sequence + 1

        if n - pos < total_len:
            available = n - pos - header_len
            defects.append(
                Defect(
                    "truncation",
                    page_offset,
                    f"page declares {payload_len} payload byte(s) but only {max(available, 0)} remain; "
                    "page is cut off by end of file",
                    sequence,
                )
            )
            pages.append(
                OggPage(
                    offset=page_offset,
                    header_len=header_len,
                    total_len=n - pos,
                    magic_ok=True,
                    version_ok=version_ok,
                    crc_ok=False,
                    complete=False,
                    header_type=header_type,
                    granule=granule,
                    serial=serial,
                    sequence=sequence,
                    segment_lacing=lacing,
                    segments=[],
                    defects=page_defects + [defects[-1]],
                )
            )
            break

        raw = data[pos : pos + total_len]
        zeroed = raw[:22] + b"\x00\x00\x00\x00" + raw[26:]
        crc_ok = ogg_crc(zeroed) == stored_crc
        if not crc_ok:
            reason = (
                f"stored CRC 0x{stored_crc:08x} does not match computed CRC "
                f"0x{ogg_crc(zeroed):08x}; page payload is corrupt"
            )
            defects.append(Defect("bad_crc", page_offset, reason, sequence))
            page_defects.append(defects[-1])

        segments: list[bytes] = []
        cursor = pos + header_len
        for length in lacing:
            segments.append(data[cursor : cursor + length])
            cursor += length

        pages.append(
            OggPage(
                offset=page_offset,
                header_len=header_len,
                total_len=total_len,
                magic_ok=True,
                version_ok=version_ok,
                crc_ok=crc_ok,
                complete=True,
                header_type=header_type,
                granule=granule,
                serial=serial,
                sequence=sequence,
                segment_lacing=lacing,
                segments=segments,
                defects=page_defects,
            )
        )
        pos += total_len

    return pages, defects


@dataclass
class Packet:
    """A reassembled logical packet and the pages its bytes came from."""

    index: int
    data: bytes
    start_offset: int
    end_offset: int  # exclusive, in file coordinates
    page_span: list[int]  # page sequence numbers carrying the packet
    completes_on_page: int
    tainted: bool = False
    taint_reasons: list[str] = field(default_factory=list)
    complete: bool = True  # terminated by a lacing value < 255

    def add_taint(self, reason: str) -> None:
        self.tainted = True
        if reason not in self.taint_reasons:
            self.taint_reasons.append(reason)


def _page_leaves_open(page: "OggPage") -> bool:
    """True when the page's final lacing value 255 leaves a packet open."""
    return bool(page.segment_lacing) and page.segment_lacing[-1] == 255


def reassemble_packets(pages: list[OggPage], defects: list[Defect]) -> tuple[list[Packet], list[Defect]]:
    """Reassemble packets across page boundaries (two-pass, gap-aware).

    Pass 1 walks every page's segment table and emits *fragments* keyed to a
    running packet id, honouring the continuation flag and the 255=open rule.
    Pass 2 joins the fragments of each packet.  A packet is *tainted* when any
    page it touches is bad/incomplete, a resync/sequence gap occurs while it is
    open, or it never terminates before EOF.  Tainted packets are discarded
    whole so audio is never spliced across a gap.
    """
    extra_defects: list[Defect] = []

    # ---- Pass 1: fragments -------------------------------------------------
    @dataclass
    class _Frag:
        packet_id: int
        data: bytes
        page_seq: int
        offset: int
        end_offset: int

    fragments: list[_Frag] = []
    next_id = 0
    open_id: int | None = None  # packet physically open across the boundary
    # Whether each page is immediately followed (in page order) by a
    # continuation page; if so its final packet stays open across the edge.
    next_is_continuation = {
        pages[i].sequence: pages[i + 1].is_continued and not pages[i + 1].is_bos
        for i in range(len(pages) - 1)
    }

    for page in pages:
        if not page.segment_lacing:
            # Incomplete/truncated page with no usable lacing: anything open is
            # irrecoverable.
            if open_id is not None:
                extra_defects.append(
                    Defect(
                        "unterminated_packet",
                        page.offset,
                        "open packet reaches a truncated page; discarding it whole",
                        page.sequence,
                    )
                )
                open_id = None
            continue

        cont = page.is_continued and not page.is_bos
        if cont and open_id is None:
            extra_defects.append(
                Defect(
                    "stranded_continuation",
                    page.offset,
                    "continuation flag set but no packet is open; origin unknown",
                    page.sequence,
                )
            )
            open_id = next_id
            next_id += 1
        elif not cont:
            # A non-continuation page starts a fresh packet.  If one was still
            # notionally open, the preceding page already accounts for it.
            if open_id is not None:
                open_id = None
            open_id = next_id
            next_id += 1

        cursor = page.offset + page.header_len
        if page.good:
            # Trustworthy page: a lacing value < 255 ends a packet, except that
            # the page's final packet stays open when the next page is a
            # continuation (a packet spanning the boundary).
            last_idx = len(page.segment_lacing) - 1
            for seg_idx, (lacing, piece) in enumerate(
                zip(page.segment_lacing, page.segments)
            ):
                if open_id is None:
                    open_id = next_id
                    next_id += 1
                fragments.append(
                    _Frag(open_id, piece, page.sequence, cursor, cursor + lacing)
                )
                cursor += lacing
                if lacing < 255:
                    keep_open = (
                        seg_idx == last_idx
                        and next_is_continuation.get(page.sequence, False)
                    )
                    if not keep_open:
                        open_id = None
        else:
            # Corrupt page: its segment table is untrusted.  Aggregate its
            # segments into physical runs: a run continues across 255 values and
            # only a final value < 255 (when the page is not itself continued)
            # can close a packet.  Every packet touching this page is tainted at
            # join time, so aggregation never resurrects untrusted audio.
            run_values: list[int] = []
            run_pieces: list[bytes] = []
            run_start = cursor

            def flush_run(close: bool) -> None:
                nonlocal open_id, next_id, run_values, run_pieces, run_start
                if not run_values:
                    return
                if open_id is None:
                    open_id = next_id
                    next_id += 1
                joined = b"".join(run_pieces)
                fragments.append(
                    _Frag(open_id, joined, page.sequence, run_start, run_start + len(joined))
                )
                if close:
                    open_id = None
                run_values, run_pieces = [], []
                run_start = cursor

            for lacing, piece in zip(page.segment_lacing, page.segments):
                if not run_values:
                    run_start = cursor
                run_values.append(lacing)
                run_pieces.append(piece)
                cursor += lacing
                if lacing < 255:
                    # Tentative packet boundary.  If the page is continued, the
                    # packet physically flows on, so keep it open.
                    flush_run(close=not page.is_continued)
            # A trailing run exists when the page ends on a 255 value: the
            # packet is physically open into the next page, never close it.
            flush_run(close=not page.is_continued and not _page_leaves_open(page))

        # Carry an open packet into the next page.  This happens when the page
        # physically leaves a packet open, when a continued bad page must keep
        # its (tainted) packet, or simply when the next page is a continuation.
        keep_open = (
            (page.is_continued and not page.good)
            or _page_leaves_open(page)
            or next_is_continuation.get(page.sequence, False)
        )
        if not keep_open:
            open_id = None

    if open_id is not None:
        extra_defects.append(
            Defect(
                "unterminated_packet",
                fragments[-1].offset if fragments else 0,
                "last packet is not terminated before EOF; discarding it whole",
                fragments[-1].page_seq if fragments else None,
            )
        )

    # ---- Pass 2: join fragments and apply taint ---------------------------
    good_seq = {p.sequence: p.good for p in pages}
    gap_seqs = {
        d.page_sequence
        for d in defects
        if d.type in ("sequence_gap", "resync_gap") and d.page_sequence is not None
    }
    by_id: dict[int, list[_Frag]] = {}
    for frag in fragments:
        by_id.setdefault(frag.packet_id, []).append(frag)

    packets: list[Packet] = []
    for index, pid in enumerate(sorted(by_id)):
        frags = by_id[pid]
        data = b"".join(f.data for f in frags)
        page_span = sorted({f.page_seq for f in frags})
        completes_on_page = page_span[-1]
        # A packet is complete only when its last fragment ends a lacing run.
        last_page = next((p for p in pages if p.sequence == completes_on_page), None)
        is_complete = bool(
            last_page is not None
            and last_page.good
            and last_page.segment_lacing
            and last_page.segment_lacing[-1] < 255
        )

        pkt = Packet(
            index=index,
            data=data,
            start_offset=frags[0].offset,
            end_offset=frags[-1].end_offset,
            page_span=page_span,
            completes_on_page=completes_on_page,
            complete=is_complete,
        )
        for seq in page_span:
            if not good_seq.get(seq, False):
                page = next((p for p in pages if p.sequence == seq), None)
                kinds = ",".join(sorted({d.type for d in (page.defects if page else [])})) or "bad page"
                pkt.add_taint(f"touches bad page seq={seq} ({kinds})")
            if seq in gap_seqs:
                pkt.add_taint(f"gap on page seq={seq}")
        if not is_complete:
            pkt.add_taint("packet is not cleanly terminated")
        packets.append(pkt)

    return packets, defects + extra_defects


def _encode_header_page(packet: bytes, serial: int, sequence: int, granule: int, header_type: int) -> bytes:
    return _encode_page(_lacing_for_packet(packet), packet, serial, sequence, granule, header_type)


def _lacing_for_packet(packet: bytes) -> list[int]:
    lacing: list[int] = []
    remaining = len(packet)
    while remaining >= 255:
        lacing.append(255)
        remaining -= 255
    lacing.append(remaining)
    return lacing


def _encode_page(
    lacing: list[int],
    payload: bytes,
    serial: int,
    sequence: int,
    granule: int,
    header_type: int,
) -> bytes:
    """Build one Ogg page from an already prepared segment table and payload."""
    assert len(lacing) <= 255
    header = bytearray(HEADER_FIXED_LEN + len(lacing))
    header[0:4] = OGG_MAGIC
    header[4] = 0
    header[5] = header_type
    struct.pack_into("<q", header, 6, granule)
    struct.pack_into("<I", header, 14, serial)
    struct.pack_into("<I", header, 18, sequence)
    header[26] = len(lacing)
    header[27:] = bytes(lacing)
    page = bytearray(header) + bytearray(payload)
    crc = ogg_crc(bytes(page[:22]) + b"\x00\x00\x00\x00" + bytes(page[26:]))
    struct.pack_into("<I", page, 22, crc)
    return bytes(page)


def build_ogg_stream(
    opus_head: bytes,
    opus_tags: bytes,
    audio_packets: list[tuple[bytes, int]],
    serial: int = 0x53414C56,
    pre_skip: int = 0,
    granule_bias: int = 0,
    final_granule: int | None = None,
    page_cap: int = 255,
) -> bytes:
    """Build a fresh, valid single-logical-stream Ogg Opus file.

    ``audio_packets`` is a list of ``(packet_bytes, duration_48k_samples)``.
    The rebuilt header uses ``pre_skip``.  Audio page granule positions are
    written as ``granule_bias + cumulative_samples``; pass the same value as
    pre-skip when the rebuilt stream keeps the original encoder lead-in.
    When ``final_granule`` is given it overrides the granule of the last audio
    page, preserving a trimmed end-of-stream position so the decoded length
    matches the original exactly.
    """
    import struct as _struct

    if opus_head[:8] != b"OpusHead":
        raise ValueError("opus_head must start with the OpusHead magic")
    head = bytearray(opus_head)
    _struct.pack_into("<H", head, 10, pre_skip & 0xFFFF)

    out = bytearray()
    out += _encode_header_page(bytes(head), serial, 0, 0, 0x02)
    seq = 1
    if opus_tags:
        out += _encode_header_page(opus_tags, serial, seq, 0, 0)
        seq += 1

    # Flatten every packet into (packet_index, lacing_value) entries, then walk
    # them 255 at a time.  A packet that alone exceeds a page is split across
    # pages; the second page gets the continuation flag automatically.
    entries: list[tuple[int, int]] = []
    for idx, (packet, _duration) in enumerate(audio_packets):
        for value in _lacing_for_packet(packet):
            entries.append((idx, value))

    pos = 0
    completed_packets: set[int] = set()
    while pos < len(entries):
        chunk_start = pos
        # ``page_cap`` lets a remuxer shrink pages (re-pagination) while the
        # 255-entry Ogg limit remains a hard upper bound.
        chunk = entries[pos : pos + min(255, max(1, page_cap))]
        pos += len(chunk)
        lacing = [value for _idx, value in chunk]

        # Rebuild this page's payload by copying the exact byte ranges.
        offsets: dict[int, int] = {}
        payload = bytearray()
        for pkt_idx, value in chunk:
            start = offsets.get(pkt_idx, 0)
            payload += audio_packets[pkt_idx][0][start : start + value]
            offsets[pkt_idx] = start + value

        # A packet contributes its duration once, when it terminates here
        # (its final lacing value is < 255).
        ends_here = {pkt_idx for pkt_idx, value in chunk if value < 255}
        completed_packets.update(ends_here)
        cumulative = sum(audio_packets[k][1] for k in completed_packets)

        # Continuation when the first entry continues a packet that began
        # on the previous page.
        starts_mid = (
            chunk_start > 0
            and lacing[0] == 255
            and entries[chunk_start - 1][0] == chunk[0][0]
        )
        is_final = pos >= len(entries) and lacing[-1] < 255
        flags = (0x01 if starts_mid else 0) | (0x04 if is_final else 0)
        page_granule = cumulative + granule_bias
        if is_final and final_granule is not None:
            # ``final_granule`` is expressed in the same coordinates as the
            # running cumulative (i.e. excluding any granule bias).
            page_granule = final_granule
        out += _encode_page(
            lacing, bytes(payload), serial, seq, page_granule, flags
        )
        seq += 1
    return bytes(out)
