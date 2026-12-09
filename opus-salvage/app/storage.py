"""On-disk job storage and disk-peak accounting.

Layout under DATA_DIR
---------------------
jobs/<job_id>/
    source.ogg           the *current* original: a symlink into versions/
    manifest.json        analysis result, metrics and the full source history
    versions/
        v1.ogg, v2.ogg, ...   every original ever confirmed (immutable bytes)
    segments/<i>.wav     lazily rendered PCM WAV (cached after first fetch)

Replacement commits follow a manifest-first protocol so a hard kill at any
point leaves a restart-recoverable state (see :meth:`JobStore.reconcile_job`):
the new version file is written first, the manifest is atomically repointed
second, and only then is the ``source.ogg`` symlink swapped.  Disk accounting
measures everything a job creates *in addition to* the current original,
recording the high-water mark across the job's life.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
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
        versions = self._job_dir / "versions"
        for root, dirs, files in os.walk(self._job_dir):
            root_path = Path(root)
            # The version store holds the original recording's own bytes (the
            # source symlink points into it); neither counts as "extra" disk.
            if root_path == versions or versions in root_path.parents:
                dirs[:] = []
                continue
            for name in files:
                path = root_path / name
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

    def versions_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "versions"

    def version_path(self, job_id: str, version: int) -> Path:
        return self.versions_dir(job_id) / f"v{version}.ogg"

    @staticmethod
    def sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _atomic_write(self, path: Path, data: bytes) -> None:
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def install_initial_source(self, job_id: str, raw: bytes) -> Path:
        """Persist the first original as ``versions/v1.ogg`` + ``source.ogg``."""
        vdir = self.versions_dir(job_id)
        vdir.mkdir(parents=True, exist_ok=True)
        target = self.version_path(job_id, 1)
        self._atomic_write(target, raw)
        link = self.source_path(job_id)
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(Path("versions") / "v1.ogg")
        return link

    def current_version_number(self, job_id: str) -> int:
        manifest = self.load_manifest(job_id)
        return int(manifest.get("current_source", {}).get("version", 1))

    def commit_replacement(
        self,
        job_id: str,
        candidate: bytes,
        candidate_filename: str,
        report: "SalvageReport",
        candidate_summary: dict,
        current_summary: dict,
    ) -> dict:
        """Atomically commit a verified replacement and return the new manifest.

        The manifest is repointed before the symlink, so after a hard restart
        :meth:`reconcile_job` can finish or roll the swap forward without ever
        serving bytes that disagree with the manifest.
        """
        with self._lock_for(job_id):
            manifest = self.load_manifest(job_id)
            history = manifest.setdefault("source_history", [])
            next_version = max(1, len(history)) + 1
            vpath = self.version_path(job_id, next_version)
            if vpath.exists():  # stale staging data from a previous hard kill
                vpath.unlink()
            self._atomic_write(vpath, candidate)
            sha = self.sha256_file(vpath)

            entry = {
                "version": next_version,
                "filename": candidate_filename,
                "size": len(candidate),
                "sha256": sha,
                "committed_at": self._utc_now(),
                "stream": candidate_summary,
                "replaces": {
                    "version": manifest.get("current_source", {}).get("version", 1),
                    "stream": current_summary,
                },
            }
            # Manifest first: it now names a version whose bytes are durable.
            manifest["source_history"] = history + [entry]
            manifest["current_source"] = {
                "version": next_version,
                "filename": candidate_filename,
                "size": len(candidate),
                "sha256": sha,
                "committed_at": entry["committed_at"],
            }
            manifest["source_filename"] = candidate_filename
            manifest["report"] = {
                "accepted": report.accepted,
                "source_size": report.source_size,
                "serial": f"0x{report.serial:08x}" if report.serial is not None else None,
                "channels": report.channels,
                "pre_skip": report.pre_skip,
                "defects": report.defects,
                "retained_packet_count": report.retained_packet_count,
                "discarded_packet_count": report.discarded_packet_count,
                "segments": report.segments,
            }
            self.write_manifest(job_id, manifest)

            # Point the served original at the confirmed version, then drop any
            # cached WAV: they are regenerated on demand from the new source and
            # are sample-identical, so old segment URLs keep working.
            link = self.source_path(job_id)
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to(Path("versions") / f"v{next_version}.ogg")
            self._clear_segment_wavs(job_id)
            return manifest

    def _clear_segment_wavs(self, job_id: str) -> None:
        seg_dir = self.job_dir(job_id) / "segments"
        if not seg_dir.exists():
            return
        for wav in seg_dir.glob("*.wav"):
            wav.unlink()

    def reconcile_job(self, job_id: str) -> None:
        """Recover the source/manifest pairing after a hard kill or an upgrade.

        The manifest is the authority on which version is current.  The
        ``source.ogg`` symlink is (re)built to match it; legacy jobs whose
        original is still a plain file are migrated into the version store
        without changing any bytes.
        """
        with self._lock_for(job_id):
            manifest_path = self.manifest_path(job_id)
            if not manifest_path.exists():
                return
            with open(manifest_path, encoding="utf-8") as fh:
                manifest = json.load(fh)
            link = self.source_path(job_id)
            history = manifest.get("source_history")
            vdir = self.versions_dir(job_id)

            if not history:
                # Legacy layout (or a job killed before its first manifest write
                # finished): materialise the existing original as immutable v1.
                if not link.exists():
                    return
                raw = link.read_bytes()
                vdir.mkdir(parents=True, exist_ok=True)
                v1 = self.version_path(job_id, 1)
                if not v1.exists():
                    self._atomic_write(v1, raw)
                entry = {
                    "version": 1,
                    "filename": manifest.get("source_filename", "upload.ogg"),
                    "size": len(raw),
                    "sha256": self.sha256_file(v1),
                    "committed_at": self._utc_now(),
                    "stream": None,
                }
                manifest["source_history"] = [entry]
                manifest.setdefault(
                    "current_source",
                    {
                        "version": 1,
                        "filename": entry["filename"],
                        "size": entry["size"],
                        "sha256": entry["sha256"],
                        "committed_at": entry["committed_at"],
                    },
                )
                if link.is_symlink() or link.is_file():
                    link.unlink()
                link.symlink_to(Path("versions") / "v1.ogg")
                self.write_manifest(job_id, manifest)
                return

            current = manifest["current_source"]
            version = int(current["version"])
            target = self.version_path(job_id, version)
            if not target.exists():
                # Killed while staging, before the manifest repoint: the entry
                # cannot be current, fall back to the previous confirmed version.
                version = max(1, version - 1)
                target = self.version_path(job_id, version)
                previous = next(
                    (e for e in history if int(e["version"]) == version), None
                )
                if previous is None or not target.exists():
                    raise RuntimeError(
                        f"job {job_id}: cannot recover a confirmed source version"
                    )
                manifest["current_source"] = {
                    "version": version,
                    "filename": previous["filename"],
                    "size": previous["size"],
                    "sha256": previous["sha256"],
                    "committed_at": previous["committed_at"],
                }
                self.write_manifest(job_id, manifest)

            expected_target = Path("versions") / f"v{version}.ogg"
            if not link.is_symlink() or os.readlink(link) != str(expected_target):
                if link.exists() or link.is_symlink():
                    link.unlink()
                link.symlink_to(expected_target)

    def reconcile_all(self) -> None:
        if not self.jobs_dir.exists():
            return
        for jdir in sorted(self.jobs_dir.iterdir()):
            if not (jdir / "manifest.json").exists():
                continue
            # Remove staging leftovers from processes killed mid-atomic-write;
            # a surviving *.tmp never participated in a committed state.
            for tmp in jdir.rglob("*.tmp"):
                try:
                    tmp.unlink()
                except FileNotFoundError:
                    pass
            self.reconcile_job(jdir.name)

    def manifest_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "manifest.json"

    def wav_path(self, job_id: str, index: int) -> Path:
        return self.job_dir(job_id) / "segments" / f"{index}.wav"

    def exists(self, job_id: str) -> bool:
        return self.manifest_path(job_id).exists()

    def disk_meter(self, job_id: str) -> DiskMeter:
        return DiskMeter(self.job_dir(job_id), "source.ogg")

    def write_manifest(self, job_id: str, payload: dict) -> None:
        """Atomically replace the whole manifest document."""
        tmp = self.manifest_path(job_id).with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.manifest_path(job_id))

    def save_manifest(
        self,
        job_id: str,
        filename: str,
        report: "SalvageReport",
        metrics: JobMetrics,
    ) -> None:
        source = self.version_path(job_id, 1)
        sha = self.sha256_file(source)
        committed_at = self._utc_now()
        payload = {
            "job_id": job_id,
            "source_filename": filename,
            "current_source": {
                "version": 1,
                "filename": filename,
                "size": report.source_size,
                "sha256": sha,
                "committed_at": committed_at,
            },
            "source_history": [
                {
                    "version": 1,
                    "filename": filename,
                    "size": report.source_size,
                    "sha256": sha,
                    "committed_at": committed_at,
                    "stream": None,
                }
            ],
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
        self.write_manifest(job_id, payload)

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
                current = manifest.get("current_source", {})
                out.append(
                    {
                        "job_id": manifest["job_id"],
                        "source_filename": manifest["source_filename"],
                        "current_version": current.get("version", 1),
                        "current_size": current.get(
                            "size", manifest["report"]["source_size"]
                        ),
                        "history_length": len(manifest.get("source_history", [])),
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
