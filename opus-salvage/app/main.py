"""FastAPI service for salvaging damaged mono Ogg Opus oral-history recordings."""

from __future__ import annotations

import os
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.responses import FileResponse, JSONResponse

from . import replacement as replacement_mod
from . import salvage as salvage_mod
from .replacement import ReplacementRejected
from .salvage import HeaderRejected
from .storage import JobMetrics, JobStore, Timer

MAX_UPLOAD_BYTES = int(os.environ.get("SALVAGE_MAX_BYTES", str(200 * 1024 * 1024)))


def _data_dir() -> Path:
    return Path(os.environ.get("SALVAGE_DATA_DIR", "/data"))


def _store() -> JobStore:
    # Built lazily so tests (and env changes) get a store rooted at the current
    # SALVAGE_DATA_DIR without reloading the module.
    return JobStore(_data_dir())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # After a hard kill the source symlink and the manifest may disagree;
    # reconcile every job before the first request is served.
    _store().reconcile_all()
    yield


app = FastAPI(
    title="Ogg Opus Salvage Service",
    version="1.1.0",
    description=(
        "Accepts single-logical-stream mono Ogg Opus uploads, reports every "
        "recoverable defect with byte offsets, exposes the salvageable audio "
        "as gap-free segments downloadable as 16-bit PCM WAV, and lets the "
        "archive swap in a re-muxed (re-paginated, re-tagged) replacement as "
        "long as its audio packets and decoded PCM stay sample-identical."
    ),
    lifespan=lifespan,
)


@app.get("/health", tags=["service"])
def health() -> dict:
    return {"status": "ok", "data_dir": str(_data_dir())}


@app.post("/upload", tags=["salvage"])
async def upload(file: UploadFile = File(..., description="mono Ogg Opus recording")) -> dict:
    raw = await file.read()
    if len(raw) == 0:
        raise HTTPException(status_code=400, detail="uploaded file is empty")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"file is {len(raw)} bytes, limit is {MAX_UPLOAD_BYTES} bytes",
        )

    store = _store()
    # Header damage must reject the upload without leaving job state behind,
    # so the next upload is unaffected.
    try:
        with Timer() as parse_timer:
            report, _segments, _head, _tags = salvage_mod.salvage(raw)
    except HeaderRejected as exc:
        return JSONResponse(
            status_code=422,
            content={
                "accepted": False,
                "status": "rejected",
                "filename": file.filename,
                "reason": exc.reason,
                "defects": [d.to_dict() for d in exc.defects],
            },
        )

    job_id, _jdir = store.create_job()
    store.install_initial_source(job_id, raw)
    meter = store.disk_meter(job_id)

    metrics = JobMetrics(manifest_ms=parse_timer.elapsed_ms)
    store.save_manifest(job_id, file.filename or "upload.ogg", report, metrics)
    current, peak = meter.snapshot()
    metrics.extra_disk_current_bytes = current
    metrics.extra_disk_peak_bytes = peak
    store.save_manifest(job_id, file.filename or "upload.ogg", report, metrics)

    return {
        "accepted": True,
        "job_id": job_id,
        "filename": file.filename,
        "manifest": f"/jobs/{job_id}/manifest",
        "original": f"/jobs/{job_id}/original",
        "report": {
            "source_size": report.source_size,
            "retained_packet_count": report.retained_packet_count,
            "discarded_packet_count": report.discarded_packet_count,
            "segments": report.segments,
            "defects": report.defects,
        },
        "metrics": metrics.to_dict(),
    }


@app.get("/jobs", tags=["salvage"])
def list_jobs() -> dict:
    return {"jobs": _store().list_jobs()}


@app.get("/jobs/{job_id}/manifest", tags=["salvage"])
def get_manifest(job_id: str) -> dict:
    store = _store()
    if not store.exists(job_id):
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    # Finish any swap that a hard kill interrupted before serving state.
    store.reconcile_job(job_id)
    return store.load_manifest(job_id)


@app.get("/jobs/{job_id}/original", tags=["replacement"])
def get_original(job_id: str):
    """Download the *current* original (the confirmed replacement, once swapped)."""
    store = _store()
    if not store.exists(job_id):
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    store.reconcile_job(job_id)
    manifest = store.load_manifest(job_id)
    filename = manifest.get("current_source", {}).get(
        "filename", manifest.get("source_filename", "source.ogg")
    )
    quoted = urllib.parse.quote(filename)
    return FileResponse(
        store.source_path(job_id),
        media_type="audio/ogg",
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{quoted}"; filename*=UTF-8\'\'{quoted}'},
    )


@app.post("/jobs/{job_id}/replacement", tags=["replacement"])
async def submit_replacement(
    job_id: str,
    file: UploadFile = File(..., description="re-muxed mono Ogg Opus replacement"),
) -> dict:
    """Submit a re-packaged replacement for one job.

    The candidate may change pagination and tags, but must be a complete
    single-logical-stream mono Ogg Opus whose audio packets and decoded PCM
    are identical to the current original.  On any rule violation the old
    original and the manifest are left exactly as they were.
    """
    store = _store()
    if not store.exists(job_id):
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    store.reconcile_job(job_id)

    candidate = await file.read()
    if len(candidate) == 0:
        raise HTTPException(status_code=400, detail="uploaded file is empty")
    if len(candidate) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"file is {len(candidate)} bytes, limit is {MAX_UPLOAD_BYTES} bytes",
        )

    current_bytes = store.source_path(job_id).read_bytes()
    try:
        current_info, candidate_info = replacement_mod.verify_replacement(
            current_bytes, candidate
        )
    except ReplacementRejected as exc:
        return JSONResponse(
            status_code=422,
            content={
                "accepted": False,
                "status": "rejected",
                "job_id": job_id,
                "filename": file.filename,
                "reason": exc.reason,
                "detail": exc.detail,
                "defects": exc.defects,
            },
        )

    # Re-run the salvage analysis so the refreshed manifest describes the new
    # container (new pagination/tags) while its segment PCM stays unchanged.
    report, _segments, _head, _tags = salvage_mod.salvage(candidate)
    if report.defects or report.discarded_packet_count:
        # verify_replacement already proved integrity; this is a defensive guard.
        return JSONResponse(
            status_code=422,
            content={
                "accepted": False,
                "status": "rejected",
                "job_id": job_id,
                "filename": file.filename,
                "reason": "container_defect",
                "detail": "the replacement did not pass the salvage analysis as a defect-free stream",
                "defects": report.defects,
            },
        )

    filename = file.filename or f"replacement_v{store.current_version_number(job_id) + 1}.ogg"
    manifest = store.commit_replacement(
        job_id,
        candidate,
        filename,
        report,
        candidate_summary=candidate_info.to_summary(),
        current_summary=current_info.to_summary(),
    )
    current = manifest["current_source"]
    return {
        "accepted": True,
        "status": "replaced",
        "job_id": job_id,
        "filename": filename,
        "version": current["version"],
        "size": current["size"],
        "sha256": current["sha256"],
        "manifest": f"/jobs/{job_id}/manifest",
        "original": f"/jobs/{job_id}/original",
        "audio_packet_count": len(candidate_info.audio_packets),
        "pcm_sample_count": candidate_info.pcm_sample_count,
        "pagination_changed": candidate_info.page_count != current_info.page_count,
        "tags_changed": candidate_info.opus_tags != current_info.opus_tags,
    }


@app.get("/jobs/{job_id}/segments/{index}/wav", tags=["salvage"])
def get_segment_wav(job_id: str, index: int):
    store = _store()
    if not store.exists(job_id):
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    manifest = store.load_manifest(job_id)
    segments_meta = manifest["report"]["segments"]
    if index < 0 or index >= len(segments_meta):
        raise HTTPException(
            status_code=404,
            detail=f"segment {index} does not exist; manifest has {len(segments_meta)} segment(s)",
        )
    meta = segments_meta[index]

    # Re-run the salvage analysis from the stored original to obtain the PCM,
    # then cache the rendered WAV.  Timing covers the full first fetch.
    with Timer() as fetch_timer:
        raw = store.source_path(job_id).read_bytes()
        _report, parsed_segments, _h, _t = salvage_mod.salvage(raw)
        if index >= len(parsed_segments):
            raise HTTPException(status_code=500, detail="segment disappeared on re-analysis")
        meter = store.disk_meter(job_id)
        path = store.render_wav_if_needed(job_id, parsed_segments[index])
        current, peak = meter.snapshot()

    metrics = manifest.get("metrics", {})
    if metrics.get("first_segment_fetch_ms") is None:
        metrics["first_segment_fetch_ms"] = round(fetch_timer.elapsed_ms, 3)
    metrics["extra_disk_current_bytes"] = current
    metrics["extra_disk_peak_bytes"] = max(peak, metrics.get("extra_disk_peak_bytes", 0))
    manifest["metrics"] = metrics
    store.write_manifest(job_id, manifest)

    return FileResponse(
        path,
        media_type="audio/wav",
        filename=f"{job_id}_segment_{index}_{meta['start_sample']}-{meta['end_sample']}.wav",
    )


@app.get("/jobs/{job_id}/metrics", tags=["salvage"])
def get_metrics(job_id: str) -> dict:
    store = _store()
    if not store.exists(job_id):
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    manifest = store.load_manifest(job_id)
    current, peak = store.disk_meter(job_id).snapshot()
    metrics = dict(manifest.get("metrics", {}))
    metrics["extra_disk_peak_bytes"] = max(peak, metrics.get("extra_disk_peak_bytes", 0))
    metrics["extra_disk_current_bytes"] = current
    return {"job_id": job_id, "metrics": metrics}
