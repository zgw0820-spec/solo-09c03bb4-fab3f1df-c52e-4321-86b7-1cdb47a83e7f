"""Tests for the re-muxed replacement API and its crash-safe storage protocol."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not os.environ.get("SALVAGE_FFMPEG"),
    reason="ffmpeg not available",
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from conftest import (  # noqa: E402
    break_magic,
    corrupt_head_packet,
    truncate_at_page,
)
from app.remux import remux  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SALVAGE_DATA_DIR", str(tmp_path / "data"))
    import importlib

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


@pytest.fixture()
def uploaded_job(client, good_bytes) -> tuple[str, bytes]:
    r = client.post(
        "/upload",
        files={"file": ("interview.ogg", good_bytes, "audio/ogg")},
    )
    assert r.status_code == 200, r.text
    return r.json()["job_id"], good_bytes


def _remux_bytes(good_bytes: bytes, **kwargs) -> bytes:
    blob, _facts = remux(good_bytes, **kwargs)
    return blob


def _post_replacement(client, job_id: str, data: bytes, name: str = "remuxed.ogg"):
    return client.post(
        f"/jobs/{job_id}/replacement",
        files={"file": (name, data, "audio/ogg")},
    )


# --------------------------------------------------------------------------- #
# Happy path
# --------------------------------------------------------------------------- #


def test_valid_replacement_is_accepted_and_byte_identical_on_download(
    client, uploaded_job
):
    job_id, original = uploaded_job
    remuxed = _remux_bytes(original)
    assert remuxed != original  # container really changed

    r = _post_replacement(client, job_id, remuxed, "interview_v2.ogg")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accepted"] is True
    assert body["status"] == "replaced"
    assert body["version"] == 2
    assert body["size"] == len(remuxed)
    assert body["pagination_changed"] is True
    assert body["tags_changed"] is True
    assert body["audio_packet_count"] >= 1
    assert body["pcm_sample_count"] == 144000

    # The downloaded "current original" is byte-identical to the submission.
    got = client.get(f"/jobs/{job_id}/original")
    assert got.status_code == 200
    assert got.content == remuxed
    assert "attachment" in got.headers["content-disposition"]
    assert "interview_v2.ogg" in got.headers["content-disposition"]


def test_manifest_tracks_filename_size_and_full_history(client, uploaded_job):
    job_id, original = uploaded_job
    remuxed = _remux_bytes(original)
    _post_replacement(client, job_id, remuxed, "second.ogg")

    manifest = client.get(f"/jobs/{job_id}/manifest").json()
    current = manifest["current_source"]
    assert current["version"] == 2
    assert current["filename"] == "second.ogg"
    assert current["size"] == len(remuxed)
    assert len(current["sha256"]) == 64

    history = manifest["source_history"]
    assert [entry["version"] for entry in history] == [1, 2]
    assert history[0]["filename"] == "interview.ogg"
    assert history[0]["size"] == len(original)
    assert history[1]["filename"] == "second.ogg"
    assert history[1]["size"] == len(remuxed)
    # The refreshed manifest describes the new container but still no defects.
    assert manifest["report"]["source_size"] == len(remuxed)
    assert manifest["report"]["defects"] == []
    assert manifest["report"]["discarded_packet_count"] == 0


def test_wav_endpoint_keeps_same_url_and_sample_exact_pcm(client, uploaded_job):
    job_id, original = uploaded_job
    before = client.get(f"/jobs/{job_id}/segments/0/wav")
    assert before.status_code == 200
    wav_before = before.content

    remuxed = _remux_bytes(original)
    assert _post_replacement(client, job_id, remuxed).status_code == 200

    # Same address, same WAV bytes (PCM content did not change).
    after = client.get(f"/jobs/{job_id}/segments/0/wav")
    assert after.status_code == 200
    assert after.content == wav_before
    assert int.from_bytes(after.content[40:44], "little") == 144000 * 2


def test_second_replacement_chains_versions_and_downloads_match(client, uploaded_job):
    job_id, original = uploaded_job
    v2 = _remux_bytes(original, vendor="vendor-two")
    v3 = _remux_bytes(v2, vendor="vendor-three", page_cap=16)
    assert _post_replacement(client, job_id, v2, "v2.ogg").status_code == 200
    r3 = _post_replacement(client, job_id, v3, "v3.ogg")
    assert r3.status_code == 200
    assert r3.json()["version"] == 3

    assert client.get(f"/jobs/{job_id}/original").content == v3
    manifest = client.get(f"/jobs/{job_id}/manifest").json()
    assert [e["version"] for e in manifest["source_history"]] == [1, 2, 3]
    # Every confirmed version remains on disk, immutable.
    job_dir = Path(os.environ["SALVAGE_DATA_DIR"]) / "jobs" / job_id / "versions"
    assert sorted(p.name for p in job_dir.iterdir()) == ["v1.ogg", "v2.ogg", "v3.ogg"]
    assert (job_dir / "v1.ogg").read_bytes() == original
    assert (job_dir / "v2.ogg").read_bytes() == v2
    assert (job_dir / "v3.ogg").read_bytes() == v3


def test_remux_with_identical_pagination_but_new_tags_is_accepted(client, uploaded_job):
    job_id, original = uploaded_job
    # page_cap=255 keeps one packet per page like the builder default; tags
    # still change, audio packets stay identical.
    blob, facts = remux(original, page_cap=255)
    assert facts["new_tags"] != facts["old_tags"]
    r = _post_replacement(client, job_id, blob)
    assert r.status_code == 200, r.text
    assert r.json()["tags_changed"] is True


# --------------------------------------------------------------------------- #
# Rejections: old original and manifest are preserved
# --------------------------------------------------------------------------- #


def _assert_unchanged(client, job_id: str, original: bytes) -> dict:
    assert client.get(f"/jobs/{job_id}/original").content == original
    manifest = client.get(f"/jobs/{job_id}/manifest").json()
    assert manifest["current_source"]["version"] == 1
    assert manifest["source_history"][0]["version"] == 1
    return manifest


def test_bad_page_rejected_with_reason_and_old_files_kept(client, uploaded_job):
    job_id, original = uploaded_job
    # A valid remux, then damage one interior page's magic.
    blob = bytearray(_remux_bytes(original))
    damaged = break_magic(bytes(blob), 3)
    r = _post_replacement(client, job_id, damaged)
    assert r.status_code == 422
    body = r.json()
    assert body["accepted"] is False
    assert body["reason"] == "container_defect"
    assert body["defects"]
    _assert_unchanged(client, job_id, original)


def test_truncated_tail_rejected_as_missing_tail(client, uploaded_job):
    job_id, original = uploaded_job
    blob = _remux_bytes(original)
    cut = truncate_at_page(blob, 4)  # no end-of-stream page survives
    r = _post_replacement(client, job_id, cut)
    assert r.status_code == 422
    assert r.json()["reason"] in ("missing_end_of_stream", "container_defect")
    _assert_unchanged(client, job_id, original)


def test_damaged_header_rejected(client, uploaded_job):
    job_id, original = uploaded_job
    blob = corrupt_head_packet(_remux_bytes(original))
    r = _post_replacement(client, job_id, blob)
    assert r.status_code == 422
    assert r.json()["reason"] in ("container_defect", "invalid_opus_head", "not_ogg_opus")
    _assert_unchanged(client, job_id, original)


def test_stereo_replacement_rejected(client, uploaded_job, stereo_ogg):
    job_id, original = uploaded_job
    r = _post_replacement(client, job_id, stereo_ogg.read_bytes())
    assert r.status_code == 422
    assert r.json()["reason"] == "not_mono"
    _assert_unchanged(client, job_id, original)


def test_changed_audio_packet_rejected(client, uploaded_job):
    job_id, original = uploaded_job
    blob = bytearray(_remux_bytes(original))
    # Flip one byte inside an audio packet (page 2 is the first audio page).
    from conftest import page_at

    offset = page_at(bytes(blob), 2)
    nseg = blob[offset + 26]
    victim = offset + 27 + nseg + 1
    blob[victim] ^= 0x5A
    r = _post_replacement(client, job_id, bytes(blob))
    assert r.status_code == 422
    # CRC breaks first; even with a fixed CRC the packet/PCM check would fail.
    assert r.json()["reason"] in ("container_defect", "audio_changed", "pcm_mismatch")
    _assert_unchanged(client, job_id, original)


def test_dropped_audio_packet_rejected(client, uploaded_job):
    job_id, original = uploaded_job
    # Rebuild by hand from the original packets, leaving one audio packet out.
    from app.ogg import build_ogg_stream, parse_pages, reassemble_packets
    from app.opus import packet_nominal_samples, parse_opus_head

    pages, _ = parse_pages(original)
    packets, _ = reassemble_packets(pages, [])
    head = next(p for p in packets if p.data[:8] == b"OpusHead")
    tags = next(p for p in packets if p.data[:8] == b"OpusTags")
    audio = [p for p in packets if p.data[:8] not in (b"OpusHead", b"OpusTags")]
    kept = audio[:5] + audio[6:]  # one packet removed
    hinfo = parse_opus_head(head.data)
    blob = build_ogg_stream(
        head.data,
        tags.data,
        [(p.data, packet_nominal_samples(p.data)) for p in kept],
        serial=0x11223344,
        pre_skip=hinfo.pre_skip,
        final_granule=pages[-1].granule - packet_nominal_samples(audio[5].data),
    )
    r = _post_replacement(client, job_id, blob)
    assert r.status_code == 422
    assert r.json()["reason"] == "audio_changed"
    _assert_unchanged(client, job_id, original)


def test_reordered_packets_rejected(client, uploaded_job):
    job_id, original = uploaded_job
    from app.ogg import build_ogg_stream, parse_pages, reassemble_packets
    from app.opus import packet_nominal_samples, parse_opus_head

    pages, _ = parse_pages(original)
    packets, _ = reassemble_packets(pages, [])
    head = next(p for p in packets if p.data[:8] == b"OpusHead")
    tags = next(p for p in packets if p.data[:8] == b"OpusTags")
    audio = [p for p in packets if p.data[:8] not in (b"OpusHead", b"OpusTags")]
    swapped = [audio[0], audio[2], audio[1]] + audio[3:]
    hinfo = parse_opus_head(head.data)
    blob = build_ogg_stream(
        head.data,
        tags.data,
        [(p.data, packet_nominal_samples(p.data)) for p in swapped],
        serial=0x55667788,
        pre_skip=hinfo.pre_skip,
        final_granule=pages[-1].granule,
    )
    r = _post_replacement(client, job_id, blob)
    assert r.status_code == 422
    assert r.json()["reason"] in ("audio_changed", "undecodable_stream", "pcm_mismatch")
    _assert_unchanged(client, job_id, original)


def test_empty_replacement_rejected(client, uploaded_job):
    job_id, original = uploaded_job
    r = client.post(
        f"/jobs/{job_id}/replacement",
        files={"file": ("empty.ogg", b"", "audio/ogg")},
    )
    assert r.status_code == 400
    _assert_unchanged(client, job_id, original)


def test_replacement_against_unknown_job_is_404(client, good_bytes):
    r = _post_replacement(client, "nope", _remux_bytes(good_bytes))
    assert r.status_code == 404


def test_original_download_unknown_job_404(client):
    assert client.get("/jobs/nope/original").status_code == 404


def test_job_with_corrupted_original_cannot_be_replaced(client, corrupted_bytes, good_bytes):
    up = client.post(
        "/upload",
        files={"file": ("broken.ogg", corrupted_bytes, "audio/ogg")},
    )
    assert up.status_code == 200
    job_id = up.json()["job_id"]
    r = _post_replacement(client, job_id, _remux_bytes(good_bytes))
    assert r.status_code == 422
    assert r.json()["reason"] == "container_defect"
    # The corrupted original stays exactly as uploaded.
    assert client.get(f"/jobs/{job_id}/original").content == corrupted_bytes


# --------------------------------------------------------------------------- #
# Crash safety: manifest and source always describe the same version
# --------------------------------------------------------------------------- #


def _job_paths(job_id: str) -> tuple[Path, Path, Path, Path]:
    base = Path(os.environ["SALVAGE_DATA_DIR"]) / "jobs" / job_id
    return (
        base,
        base / "source.ogg",
        base / "manifest.json",
        base / "versions",
    )


def test_restart_reconciles_legacy_plain_file_source(client, uploaded_job):
    job_id, original = uploaded_job
    _base, link, manifest_path, versions = _job_paths(job_id)
    # Simulate a pre-versioning layout: plain source file, no versions dir.
    link.unlink()
    versions_dir = versions
    for child in versions_dir.iterdir():
        child.unlink()
    versions_dir.rmdir()
    link.write_bytes(original)
    manifest = json.loads(manifest_path.read_text())
    manifest.pop("current_source", None)
    manifest.pop("source_history", None)
    manifest_path.write_text(json.dumps(manifest))

    # A fresh service start (lifespan runs reconcile_all).
    import importlib

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        assert c.get(f"/jobs/{job_id}/original").content == original
        healed = c.get(f"/jobs/{job_id}/manifest").json()
        assert healed["current_source"]["version"] == 1
        assert len(healed["source_history"]) == 1
        assert (versions_dir / "v1.ogg").read_bytes() == original


def test_kill_after_manifest_but_before_symlink_swap_recovers_new_version(
    client, uploaded_job, monkeypatch
):
    job_id, original = uploaded_job
    remuxed = _remux_bytes(original)
    _base, link, _manifest_path, versions = _job_paths(job_id)

    # Drive the verified commit up to the manifest repoint, then simulate a
    # hard kill before the symlink is swapped.
    from app import storage as storage_mod
    from app import replacement as replacement_mod
    from app import salvage as salvage_mod

    store = storage_mod.JobStore(os.environ["SALVAGE_DATA_DIR"])
    current_info, candidate_info = replacement_mod.verify_replacement(original, remuxed)
    report, _seg, _h, _t = salvage_mod.salvage(remuxed)

    v2 = versions / "v2.ogg"
    store._atomic_write(v2, remuxed)
    manifest = store.load_manifest(job_id)
    entry = {
        "version": 2,
        "filename": "killed.ogg",
        "size": len(remuxed),
        "sha256": store.sha256_file(v2),
        "committed_at": storage_mod.JobStore._utc_now(),
        "stream": candidate_info.to_summary(),
        "replaces": {"version": 1, "stream": current_info.to_summary()},
    }
    manifest["source_history"].append(entry)
    manifest["current_source"] = {
        "version": 2,
        "filename": "killed.ogg",
        "size": len(remuxed),
        "sha256": entry["sha256"],
        "committed_at": entry["committed_at"],
    }
    manifest["report"]["source_size"] = len(remuxed)
    store.write_manifest(job_id, manifest)
    # Symlink still points at v1 (the swap never happened).
    assert os.readlink(link).endswith("v1.ogg")

    import importlib

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        # Reconciliation finishes the confirmed swap: new version is readable.
        assert c.get(f"/jobs/{job_id}/original").content == remuxed
        healed = c.get(f"/jobs/{job_id}/manifest").json()
        assert healed["current_source"]["version"] == 2
        assert os.readlink(link).endswith("v2.ogg")


def test_kill_during_staging_keeps_old_version(client, uploaded_job):
    job_id, original = uploaded_job
    _base, link, manifest_path, versions = _job_paths(job_id)
    # Manifest still names v1; a half-written v2 staging file is lying around.
    (versions / "v2.ogg.tmp").write_bytes(b"OggS" + b"\x00" * 50)
    manifest_before = json.loads(manifest_path.read_text())

    import importlib

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        assert c.get(f"/jobs/{job_id}/original").content == original
        assert c.get(f"/jobs/{job_id}/manifest").json() == manifest_before
        assert os.readlink(link).endswith("v1.ogg")


def test_manifest_and_source_agree_after_restart_without_any_kill(client, uploaded_job):
    job_id, original = uploaded_job
    remuxed = _remux_bytes(original)
    assert _post_replacement(client, job_id, remuxed).status_code == 200

    import importlib

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        body = c.get(f"/jobs/{job_id}/manifest").json()
        assert body["current_source"]["version"] == 2
        assert c.get(f"/jobs/{job_id}/original").content == remuxed
        # And another replacement still works after the restart.
        v3 = _remux_bytes(remuxed, vendor="after-restart")
        r = _post_replacement(c, job_id, v3, "v3.ogg")
        assert r.status_code == 200
        assert c.get(f"/jobs/{job_id}/original").content == v3
        assert [e["version"] for e in c.get(f"/jobs/{job_id}/manifest").json()["source_history"]] == [1, 2, 3]


def test_list_jobs_reports_versions(client, uploaded_job):
    job_id, original = uploaded_job
    remuxed = _remux_bytes(original)
    _post_replacement(client, job_id, remuxed, "listed.ogg")
    jobs = client.get("/jobs").json()["jobs"]
    mine = next(j for j in jobs if j["job_id"] == job_id)
    assert mine["current_version"] == 2
    assert mine["current_size"] == len(remuxed)
    assert mine["history_length"] == 2
