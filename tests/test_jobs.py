import os
from datetime import datetime, timedelta

import pytest

from laserbeakd.jobs import (
    clear_tmp,
    create_job,
    list_jobs,
    make_job_id,
    open_job,
    parse_job_time,
    prune_incoming,
    purge_jobs,
    rotate_logs,
    slugify,
)
from laserbeakd.paths import resolve_roots

NOW = datetime(2026, 12, 21, 14, 15, 0)


def test_make_job_id():
    assert make_job_id("My Logo!", NOW) == "20261221-141500-my-logo"
    assert make_job_id("", NOW) == "20261221-141500-job"
    assert slugify("a/b c") == "a-b-c"
    assert parse_job_time("20261221-141500-my-logo") == NOW
    assert parse_job_time("garbage") is None


def test_create_job_with_bytes(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    job = create_job(roots, slug="logo", now=NOW, input_name="logo.png", input_bytes=b"abc")
    assert job.job_id == "20261221-141500-logo"
    assert job.path == tmp_path / "jobs" / job.job_id
    assert job.input_file is not None
    assert job.input_file.name == "input.png"
    assert job.input_file.read_bytes() == b"abc"
    assert job.gcode_path.name == "job.gcode"
    assert job.preview_path.name == "preview.png"
    job.write_result({"lines": 3})
    assert job.read_result() == {"lines": 3}
    job.append_evidence("ok 1")
    job.append_evidence("ok 2\n")
    assert job.evidence_path.read_text(encoding="utf-8").splitlines() == ["ok 1", "ok 2"]


def test_create_job_moves_input_and_collides(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    incoming = roots.incoming_dir / "art.svg"
    incoming.write_text("<svg/>", encoding="utf-8")
    j1 = create_job(roots, slug="art", now=NOW, input_name=incoming)
    assert not incoming.exists()
    assert j1.input_file is not None
    assert j1.input_file.read_text(encoding="utf-8") == "<svg/>"
    j2 = create_job(roots, slug="art", now=NOW, input_bytes=b"x", input_name="art.svg")
    assert j2.job_id == "20261221-141500-art-2"
    assert [j.job_id for j in list_jobs(roots)] == [j2.job_id, j1.job_id]
    assert open_job(roots, j1.job_id).path == j1.path
    with pytest.raises(KeyError):
        open_job(roots, "nope")


def test_purge_jobs(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    old = create_job(roots, slug="old", now=NOW - timedelta(days=10))
    new = create_job(roots, slug="new", now=NOW)
    removed = purge_jobs(roots, older_than_days=7, now=NOW)
    assert removed == [old.job_id]
    assert not old.path.exists() and new.path.exists()


def test_prune_incoming(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    stale = roots.incoming_dir / "stale.png"
    fresh = roots.incoming_dir / "fresh.png"
    stale.write_bytes(b"a")
    fresh.write_bytes(b"b")
    old_t = (NOW - timedelta(hours=25)).timestamp()
    os.utime(stale, (old_t, old_t))
    os.utime(fresh, (NOW.timestamp(), NOW.timestamp()))
    assert prune_incoming(roots, now=NOW) == ["stale.png"]
    assert fresh.exists()


def test_clear_tmp(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    (roots.tmp_dir / "a.tmp").write_bytes(b"x")
    (roots.tmp_dir / "sub").mkdir()
    (roots.tmp_dir / "sub" / "b").write_bytes(b"y")
    removed = clear_tmp(roots)
    assert sorted(removed) == ["a.tmp", "sub"]
    assert list(roots.tmp_dir.iterdir()) == []


def test_rotate_logs_by_size_and_age(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    log = roots.logs_dir / "daemon.log"
    log.write_bytes(b"x" * 100)
    assert rotate_logs(roots, max_bytes=50, now=NOW) == ["daemon.log"]
    assert (roots.logs_dir / "daemon.log.1").exists()
    # small + fresh log not rotated
    log.write_bytes(b"y")
    assert rotate_logs(roots, max_bytes=50, now=NOW) == []
    # old rotated file pruned
    old_t = (NOW - timedelta(days=8)).timestamp()
    os.utime(roots.logs_dir / "daemon.log.1", (old_t, old_t))
    rotate_logs(roots, max_bytes=10_000, keep_days=7, now=NOW)
    assert not (roots.logs_dir / "daemon.log.1").exists()
