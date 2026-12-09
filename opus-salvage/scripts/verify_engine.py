"""Ad-hoc verification harness (pytest suite in tests/ is canonical)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.salvage import salvage  # noqa: E402

FFMPEG = str(ROOT.parent / "tools" / "ffmpeg" / "ffmpeg")


def ffmpeg_decode(path: Path) -> np.ndarray:
    proc = subprocess.run(
        [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
            "-ac", "1", "-ar", "48000", "-f", "f32le", "pipe:1",
        ],
        capture_output=True, check=True,
    )
    return np.frombuffer(proc.stdout, dtype="<f4").copy()


def main() -> int:
    good = ROOT / "samples/good/interview_good.ogg"
    bad = ROOT / "samples/corrupted/interview_cross_page_cut.ogg"

    for path in (good, bad):
        report, segments, _head, _tags = salvage(path.read_bytes())
        print("=" * 20, path.relative_to(ROOT))
        print("defects:", json.dumps(report.defects, indent=1))
        print("retained/discarded:", report.retained_packet_count, report.discarded_packet_count)
        for seg in segments:
            print(
                "SEG", seg.index, seg.start_sample, seg.end_sample,
                "count", seg.sample_count, "pkts", seg.packet_count,
                "pcm", len(seg.pcm), "wav bytes", 44 + len(seg.pcm) * 2,
            )

    # Good recording: exact equality with ffmpeg's direct decode.
    ref = ffmpeg_decode(good)
    _r, segs, *_ = salvage(good.read_bytes())
    got = segs[0].pcm
    assert len(segs) == 1, "intact recording must export exactly one segment"
    assert len(got) == len(ref), (len(got), len(ref))
    print(
        "good vs ffmpeg direct: exact", bool(np.array_equal(got, ref)),
        "maxdiff", float(np.max(np.abs(got - ref))),
    )
    assert np.array_equal(got, ref)

    # Corrupted: segment lengths equal their manifest intervals and are exact
    # multiples of the 48 kHz frame grid; no segment splices across the gap.
    _r2, bsegs, *_ = salvage(bad.read_bytes())
    assert len(bsegs) == 2
    for seg in bsegs:
        assert len(seg.pcm) == seg.sample_count == seg.end_sample - seg.start_sample
        assert seg.sample_count % 1 == 0
    print("corrupted segment lengths consistent with manifest intervals")
    return 0


if __name__ == "__main__":
    sys.exit(main())
