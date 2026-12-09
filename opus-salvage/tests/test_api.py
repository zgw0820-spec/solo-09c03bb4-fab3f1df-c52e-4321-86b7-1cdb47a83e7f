"""End-to-end HTTP tests for the FastAPI service."""

from __future__ import annotations

import os
import shutil

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not os.environ.get("SALVAGE_FFMPEG"),
    reason="ffmpeg not available",
)

os.environ.setdefault("SALVAGE_DATA_DIR", "/tmp/salvage_api_test_data")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # Isolated data dir per test so jobs never leak between cases.
    monkeypatch.setenv("SALVAGE_DATA_DIR", str(tmp_path / "data"))
    # Re-import the app module so it picks up the env-driven data directory.
    import importlib

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


def _upload(client, data: bytes, name="rec.ogg"):
    return client.post(
        "/upload",
        files={"file": (name, data, "audio/ogg")},
    )


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_upload_good_file_returns_manifest_and_metrics(client, good_bytes):
    r = _upload(client, good_bytes)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accepted"] is True
    assert body["report"]["discarded_packet_count"] == 0
    segments = body["report"]["segments"]
    assert len(segments) == 1
    metrics = body["metrics"]
    assert metrics["manifest_generation_ms"] is not None
    assert metrics["manifest_generation_ms"] >= 0
    job_id = body["job_id"]

    # First segment fetch is timed and renders a WAV.
    r2 = client.get(f"/jobs/{job_id}/segments/0/wav")
    assert r2.status_code == 200
    assert r2.headers["content-type"] == "audio/wav"
    wav = r2.content
    assert wav[:4] == b"RIFF"
    data_bytes = int.from_bytes(wav[40:44], "little")
    assert data_bytes == segments[0]["sample_count"] * 2

    r3 = client.get(f"/jobs/{job_id}/metrics")
    m = r3.json()["metrics"]
    assert m["first_segment_fetch_ms"] is not None
    assert m["extra_disk_peak_bytes"] >= data_bytes  # WAV exists beyond the source


def test_corrupted_upload_two_segments_and_wavs(client, corrupted_bytes):
    r = _upload(client, corrupted_bytes)
    assert r.status_code == 200
    body = r.json()
    segments = body["report"]["segments"]
    assert len(segments) == 2
    assert any(d["type"] == "bad_crc" for d in body["report"]["defects"])
    job_id = body["job_id"]

    for i, meta in enumerate(segments):
        w = client.get(f"/jobs/{job_id}/segments/{i}/wav")
        assert w.status_code == 200
        assert int.from_bytes(w.content[40:44], "little") == meta["sample_count"] * 2

    # Out-of-range segment is a clean 404.
    assert client.get(f"/jobs/{job_id}/segments/9/wav").status_code == 404


def test_header_damage_rejected_and_next_upload_ok(client, good_bytes):
    from conftest import corrupt_head_packet

    bad = corrupt_head_packet(good_bytes)
    r = _upload(client, bad)
    assert r.status_code == 422
    assert r.json()["accepted"] is False
    assert "header" in r.json()["reason"].lower() or "OpusHead" in r.json()["reason"]

    # A rejected header leaves no job behind and the next upload works normally.
    assert client.get("/jobs").json()["jobs"] == []
    r2 = _upload(client, good_bytes)
    assert r2.status_code == 200
    assert r2.json()["accepted"] is True


def test_bad_magic_reports_offset(client, good_bytes):
    from conftest import break_magic

    r = _upload(client, break_magic(good_bytes, 3))
    # Header (page 0) is intact, so the upload is accepted with offset defects.
    assert r.status_code == 200
    defects = r.json()["report"]["defects"]
    assert any(d["type"] == "bad_magic" for d in defects)
    bad = next(d for d in defects if d["type"] == "bad_magic")
    assert isinstance(bad["offset"], int) and bad["offset"] >= 0


def test_sequence_gap_reported(client, good_bytes):
    from conftest import bump_sequence

    r = _upload(client, bump_sequence(good_bytes, 3))
    assert r.status_code == 200
    assert any(d["type"] == "sequence_gap" for d in r.json()["report"]["defects"])


def test_truncation_reported(client, good_bytes):
    from conftest import truncate_at_page

    r = _upload(client, truncate_at_page(good_bytes, 4))
    assert r.status_code == 200
    assert any(d["type"] == "truncation" for d in r.json()["report"]["defects"])


def test_empty_upload_rejected(client):
    r = client.post("/upload", files={"file": ("x.ogg", b"", "audio/ogg")})
    assert r.status_code == 400


def test_unknown_job_404(client):
    assert client.get("/jobs/doesnotexist/manifest").status_code == 404


def test_stereo_rejected(client, stereo_ogg):
    r = _upload(client, stereo_ogg.read_bytes())
    assert r.status_code == 422
    assert "mono" in r.json()["reason"].lower()
