"""On-disk job storage and disk-peak accounting.

Layout under DATA_DIR
---------------------
jobs/<job_id>/
    source.ogg           verbatim upload (the "original")
    manifest.json        analysis result and timings
    segments/<i>.wav     lazily rendered PCM WAV (cached after first fetch)

Disk accounting measures everything a job creates *in addition to* the
original upload, recording the high-water mark across the job's life.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .salvage import Segment

if TYPE_CHECKING:
    from .salvage import SalvageReport


@dataclass
class JobMetrics:
    manifest_ms: float | None = None          # time to parse + build the manifest
    first_segment_ms: float | None = None     # time of the first segment fetch
    extra_disk_peak_bytes: int = 0            # high-water mark excluding the original
    extra_disk_current_bytes: int = 0

    def to_dict(self) -> dict:
        return {
            "manifest_generation_ms": round(self.manifest_ms, 3) if self.manifest_ms is not None else None,
            "first_segment_fetch_ms": round(self.first_segment_ms, 3) if self.first_segment_ms is not None else None,
            "extra_disk_peak_bytes": self.extra_disk_peak_bytes,
            "extra_disk_current_bytes": self.extra_disk_current_bytes,
        }


class DiskMeter:
    """Tracks extra bytes (all files except the source) and their peak."""

    def __init__(self, job_dir: Path, source_name: str):
        self._job_dir = job_dir
        self._source = job_dir / source_name
        self._lock = threading.Lock()
        self.peak = self._measure()

    def _measure(self) -> int:
        total = 0
        if not self._job_dir.exists():
            return 0
        for root, _dirs, files in os.walk(self._job_dir):
            for name in files:
                path = Path(root) / name
                if path == self._source:
                    continue
                try:
                    total += path.stat().st_size
                except FileNotFoundError:
                    pass
        return total

    def sample(self) -> int:
        with self._lock:
            current = self._measure()
            self.peak = max(self.peak, current)
            return current

    def snapshot(self) -> tuple[int, int]:
        with self._lock:
            current = self._measure()
            self.peak = max(self.peak, current)
            return current, self.peak


class JobStore:
    def __init__(self, data_dir: str | os.PathLike):
        self.data_dir = Path(data_dir)
        self.jobs_dir = self.data_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._locks_guard = threading.Lock()
        self._job_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, job_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._job_locks.get(job_id)
            if lock is None:
                lock = threading.Lock()
                self._job_locks[job_id] = lock
            return lock

    def job_dir(self, job_id: str) -> Path:
        return self.jobs_dir / job_id

    def create_job(self) -> tuple[str, Path]:
        job_id = uuid.uuid4().hex
        jdir = self.job_dir(job_id)
        (jdir / "segments").mkdir(parents=True)
        return job_id, jdir

    def source_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "source.ogg"

    def manifest_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "manifest.json"

    def wav_path(self, job_id: str, index: int) -> Path:
        return self.job_dir(job_id) / "segments" / f"{index}.wav"

    def exists(self, job_id: str) -> bool:
        return self.manifest_path(job_id).exists()

    def disk_meter(self, job_id: str) -> DiskMeter:
        return DiskMeter(self.job_dir(job_id), "source.ogg")

    def save_manifest(
        self,
        job_id: str,
        filename: str,
        report: "SalvageReport",
        metrics: JobMetrics,
    ) -> None:
        payload = {
            "job_id": job_id,
            "source_filename": filename,
            "sample_rate_hz": 48000,
            "coordinate_origin": (
                "sample 0 is the first playable sample of the original recording "
                "(encoder pre-skip removed); positions are 48 kHz PCM sample indices"
            ),
            "report": {
                "accepted": report.accepted,
                "source_size": report.source_size,
                "serial": f"0x{report.serial:08x}" if report.serial is not None else None,
                "channels": report.channels,
                "pre_skip": report.pre_skip,
                "defects": report.defects,
                "retained_packet_count": report.retained_packet_count,
                "discarded_packet_count": report.discarded_packet_count,
                "segments": report.segments,
            },
            "metrics": metrics.to_dict(),
        }
        tmp = self.manifest_path(job_id).with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.manifest_path(job_id))

    def load_manifest(self, job_id: str) -> dict:
        with open(self.manifest_path(job_id), encoding="utf-8") as fh:
            return json.load(fh)

    def list_jobs(self) -> list[dict]:
        out = []
        if not self.jobs_dir.exists():
            return out
        for jdir in sorted(self.jobs_dir.iterdir()):
            mpath = jdir / "manifest.json"
            if mpath.exists():
                with open(mpath, encoding="utf-8") as fh:
                    manifest = json.load(fh)
                out.append(
                    {
                        "job_id": manifest["job_id"],
                        "source_filename": manifest["source_filename"],
                        "segments": manifest["report"]["segments"],
                        "defect_count": len(manifest["report"]["defects"]),
                    }
                )
        return out

    def render_wav_if_needed(self, job_id: str, segment: Segment) -> Path:
        """Render (once) and cache a segment as 16-bit PCM WAV via ffmpeg."""
        path = self.wav_path(job_id, segment.index)
        lock = self._lock_for(job_id)
        with lock:
            if path.exists() and path.stat().st_size == 44 + segment.sample_count * 2:
                return path
            # ffmpeg decodes the rebuilt (or original, for intact streams) Ogg
            # and does the s16 conversion itself, so PCM matches `ffmpeg -i`
            # directly; only the canonical 44-byte WAV header is added here.
            from .salvage import _wav_via_ffmpeg

            wav = _wav_via_ffmpeg(segment.rebuilt_ogg, segment.sample_count)
            if len(wav) != 44 + segment.sample_count * 2:
                raise RuntimeError(
                    f"rendered WAV has {len(wav)} bytes, expected "
                    f"{44 + segment.sample_count * 2} for {segment.sample_count} samples"
                )
            tmp = path.with_suffix(".wav.tmp")
            with open(tmp, "wb") as fh:
                fh.write(wav)
            os.replace(tmp, path)
        return path


class Timer:
    def __enter__(self) -> "Timer":
        self.start = time.perf_counter()
        return self

    def __exit__(self, *exc) -> None:
        self.elapsed_ms = (time.perf_counter() - self.start) * 1000.0
