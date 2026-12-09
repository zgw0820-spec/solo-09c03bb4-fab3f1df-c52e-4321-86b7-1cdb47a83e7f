#!/usr/bin/env python3
"""Build a valid re-muxed replacement for the good sample recording.

Run from the repository root:

    python scripts/make_replacement_sample.py

Outputs
-------
samples/replacement/interview_good_remuxed.ogg
    The same mono recording as ``samples/good/interview_good.ogg`` repackaged
    with a new Ogg serial, different page boundaries and a rewritten OpusTags
    header.  Every Opus audio packet is copied byte-for-byte in the same order,
    so the decoded PCM is sample-identical.  This is the kind of file the
    replacement API accepts.

The script verifies the result with ffmpeg before writing it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.remux import remux  # noqa: E402

FFMPEG = str(ROOT.parent / "tools" / "ffmpeg" / "ffmpeg")


def ffmpeg_decode(path: Path) -> np.ndarray:
    proc = subprocess.run(
        [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path),
            "-ac", "1", "-ar", "48000", "-f", "f32le", "pipe:1",
        ],
        capture_output=True, check=True,
    )
    return np.frombuffer(proc.stdout, dtype="<f4").copy()


def main() -> int:
    good = ROOT / "samples" / "good" / "interview_good.ogg"
    out_dir = ROOT / "samples" / "replacement"
    out = out_dir / "interview_good_remuxed.ogg"

    original = good.read_bytes()
    rebuilt, facts = remux(
        original,
        extra_comments=[
            ("TITLE", "Interview (repackaged with corrected catalog tags)"),
            ("ARTIST", "Oral History Archive"),
        ],
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    out.write_bytes(rebuilt)

    ref = ffmpeg_decode(good)
    got = ffmpeg_decode(out)
    assert len(ref) == len(got), (len(ref), len(got))
    assert np.array_equal(ref, got), "remuxed file must decode to identical PCM"
    assert facts["new_tags"] != facts["old_tags"], "tags must change"
    print(f"wrote {out.relative_to(ROOT)} ({len(rebuilt)} bytes)")
    print(
        f"pages {facts['old_page_count']} -> {facts['new_page_count']}, "
        f"serial 0x{facts['old_serial']:08x} -> 0x{facts['new_serial']:08x}, "
        f"audio packets {facts['audio_packet_count']} (unchanged), "
        f"PCM samples {len(got)} (sample-identical, maxdiff=0)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
