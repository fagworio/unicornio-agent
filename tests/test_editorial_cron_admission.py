from contextlib import closing
from pathlib import Path
import json
import runpy
import sqlite3
import subprocess
import sys

import pytest


check = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "hermes" / "editorial-cron-admission.py")
)["check"]
JOB = "job"
SESSION = "local-" + "b" * 64
OWN = "a" * 32
OTHER = "c" * 32


def sql(path, statement, args=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement, args)


@pytest.fixture
def ledger(tmp_path):
    (tmp_path / "cron").mkdir()
    state = tmp_path / "state.db"
    executions = tmp_path / "cron" / "executions.db"
    sql(state, "CREATE TABLE session_admissions (target_session_id, principal_id, status, request_id)")
    sql(state, "INSERT INTO session_admissions VALUES (?, 'cron-owner', 'started', ?)",
        (SESSION, f"cron:{JOB}:{OWN}"))
    sql(executions, "CREATE TABLE executions (id PRIMARY KEY, status, job_id)")
    sql(executions, "INSERT INTO executions VALUES (?, 'running', ?)", (OWN, JOB))
    return tmp_path, state, executions


def test_only_current_execution_is_not_overlap(ledger):
    home, _, executions = ledger
    sql(executions, "INSERT INTO executions VALUES (?, 'running', 'other-job')", (OTHER,))
    assert check(home, JOB, SESSION) == {"status": "self_only", "execution_id": OWN}


@pytest.mark.parametrize("status", ["claimed", "running"])
def test_another_execution_blocks_even_with_proven_identity(ledger, status):
    home, _, executions = ledger
    sql(executions, "INSERT INTO executions VALUES (?, ?, ?)", (OTHER, status, JOB))
    assert check(home, JOB, SESSION)["reason"] == "another_cron_execution"


@pytest.mark.parametrize("session", ["", "cron_job_20261212_070302", "local-" + "e" * 64])
def test_no_guessing_when_session_is_missing_or_unbound(ledger, session):
    assert check(ledger[0], JOB, session)["status"] == "unknown"


def test_job_id_or_execution_state_cannot_be_substituted(ledger):
    home, _, executions = ledger
    assert check(home, "other-job", SESSION)["status"] == "unknown"
    sql(executions, "UPDATE executions SET status = 'completed'")
    assert check(home, JOB, SESSION)["status"] == "unknown"


def test_ambiguous_admission_fails_closed(ledger):
    home, state, _ = ledger
    sql(state, "INSERT INTO session_admissions SELECT * FROM session_admissions")
    assert check(home, JOB, SESSION)["status"] == "unknown"


def test_does_not_create_missing_database(ledger):
    home, _, executions = ledger
    executions.unlink()
    assert check(home, JOB, SESSION)["reason"] == "cron_evidence_unavailable"
    assert not executions.exists()

HELPER = Path(__file__).resolve().parents[1] / "hermes" / "editorial-cron-admission.py"


@pytest.fixture
def installed_job(ledger):
    home, _, _ = ledger
    entry = {
        "id": JOB,
        "name": "UnicornioHater editorial pending",
        "workdir": str(HELPER.parents[1]),
    }
    catalog = home / "cron" / "jobs.json"
    catalog.write_text(json.dumps({"jobs": [entry]}))
    return home, catalog, entry


def invoke(home, *args, session=SESSION):
    result = subprocess.run(
        [sys.executable, str(HELPER), *args],
        env={"HERMES_HOME": str(home), "HERMES_SESSION_ID": session},
        cwd=home,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, json.loads(result.stdout)


def test_cli_does_not_depend_on_job_id_in_subprocess_environment(installed_job):
    home, _, _ = installed_job
    assert invoke(home) == (0, {"status": "self_only", "execution_id": OWN})


def test_cli_rejects_wrong_asserted_job_and_session(installed_job):
    home, _, _ = installed_job
    assert invoke(home, "--job-id", "") == (
        1, {"status": "unknown", "reason": "cron_job_argument_mismatch"}
    )
    assert invoke(home, session="") == (
        1, {"status": "unknown", "reason": "cron_session_unverified"}
    )


@pytest.mark.parametrize("problem", ["duplicate", "other_workdir", "invalid", "missing"])
def test_cli_fails_closed_when_catalog_cannot_bind_the_job(installed_job, problem):
    home, catalog, entry = installed_job
    if problem == "missing":
        catalog.unlink()
    elif problem == "invalid":
        catalog.write_text("not JSON")
    else:
        jobs = [entry, {**entry, "id": "other"}] if problem == "duplicate" else [
            {**entry, "workdir": "/other/checkout"}
        ]
        catalog.write_text(json.dumps({"jobs": jobs}))
    assert invoke(home) == (1, {"status": "unknown", "reason": "cron_catalog_unverified"})


def test_cli_does_not_exclude_another_running_execution(installed_job, ledger):
    home, _, _ = installed_job
    _, _, executions = ledger
    sql(executions, "INSERT INTO executions VALUES (?, 'claimed', ?)", (OTHER, JOB))
    assert invoke(home) == (1, {"status": "blocked", "reason": "another_cron_execution"})


def test_cli_does_not_trust_the_catalog_without_live_own_execution(installed_job, ledger):
    home, _, _ = installed_job
    _, _, executions = ledger
    sql(executions, "UPDATE executions SET status = 'completed'")
    assert invoke(home) == (1, {"status": "unknown", "reason": "cron_execution_not_running"})

# The bounded wait is opt-in; the default CLI and unrelated job semantics stay intact.
wait_publisher = runpy.run_path(str(HELPER))["wait_publisher"]
PUB = "publisher"
PUB_EXECUTION = "d" * 32


@pytest.fixture
def overlap(installed_job, ledger):
    home, catalog, entry = installed_job
    _, _, executions = ledger
    pub = {"id": PUB, "name": "UnicornioHater publicacao"}
    catalog.write_text(json.dumps({"jobs": [entry, pub]}))
    sql(executions, "INSERT INTO executions VALUES (?, 'running', ?)",
        (PUB_EXECUTION, PUB))
    return home, catalog, executions


def fake_wait(overlap, change=lambda *_: None):
    home, catalog, executions = overlap
    elapsed = [0]
    sleeps = []

    def pause(seconds):
        sleeps.append(seconds)
        elapsed[0] += seconds
        change(catalog, executions, len(sleeps))

    result = wait_publisher(home, HELPER.parents[1], JOB, SESSION, PUB_EXECUTION,
                            clock=lambda: elapsed[0], pause=pause)
    return result, sleeps


def test_publisher_finishes_during_short_wait(overlap):
    def finish(_, executions, count):
        assert count == 1
        sql(executions, "UPDATE executions SET status='completed' WHERE id=?",
            (PUB_EXECUTION,))

    result, sleeps = fake_wait(overlap, finish)
    assert result == {"status": "publisher_completed", "execution_id": PUB_EXECUTION,
                      "editorial_execution_id": OWN}
    assert sleeps == [5]


def test_wait_is_bounded_when_publisher_remains_running(overlap):
    result, sleeps = fake_wait(overlap)
    assert result == {"status": "blocked", "reason": "publisher_wait_exhausted"}
    assert sum(sleeps) == 60


def test_publisher_already_completed_returns_without_wait(overlap):
    sql(overlap[2], "UPDATE executions SET status='completed' WHERE id=?", (PUB_EXECUTION,))
    result, sleeps = fake_wait(overlap)
    assert result["status"] == "publisher_completed"
    assert sleeps == []
    assert invoke(overlap[0], "--wait-publisher-execution", PUB_EXECUTION) == (0, result)


@pytest.mark.parametrize("status", ["failed", "cancelled", "interrupted", "unknown"])
def test_uncertain_publisher_terminal_does_not_release(overlap, status):
    sql(overlap[2], "UPDATE executions SET status=? WHERE id=?", (status, PUB_EXECUTION))
    result, sleeps = fake_wait(overlap)
    assert result == {"status": "blocked", "reason": "publisher_terminal_uncertain"}
    assert sleeps == []


def test_publisher_execution_must_be_observed_and_match_catalog(overlap):
    sql(overlap[2], "UPDATE executions SET job_id='other' WHERE id=?", (PUB_EXECUTION,))
    result, sleeps = fake_wait(overlap)
    assert result["reason"] == "publisher_execution_unverified"
    assert sleeps == []


def test_another_publisher_appearing_during_wait_blocks(overlap):
    def new_run(_, executions, count):
        sql(executions, "UPDATE executions SET status='completed' WHERE id=?",
            (PUB_EXECUTION,))
        sql(executions, "INSERT INTO executions VALUES (?, 'claimed', ?)", (OTHER, PUB))

    result, sleeps = fake_wait(overlap, new_run)
    assert result["reason"] == "another_publisher_execution"
    assert sleeps == [5]


def test_own_cron_ended_during_publisher_wait_blocks(overlap):
    def stop_own(_, executions, count):
        sql(executions, "UPDATE executions SET status='completed' WHERE id=?", (OWN,))

    result, sleeps = fake_wait(overlap, stop_own)
    assert result["reason"] == "cron_execution_not_running"
    assert sleeps == [5]


def test_own_cron_competitor_during_publisher_wait_blocks(overlap):
    def another_editorial(_, executions, count):
        sql(executions, "INSERT INTO executions VALUES (?, 'claimed', ?)", (OTHER, JOB))

    result, sleeps = fake_wait(overlap, another_editorial)
    assert result["reason"] == "another_cron_execution"
    assert sleeps == [5]


def test_catalog_changed_during_publisher_wait_blocks(overlap):
    def change_catalog(catalog, _, count):
        catalog.write_text('{"jobs": []}')

    result, sleeps = fake_wait(overlap, change_catalog)
    assert result["reason"] == "cron_catalog_changed"
    assert sleeps == [5]


def test_duplicate_publisher_catalog_is_unknown(overlap):
    _, catalog, _ = overlap
    data = json.loads(catalog.read_text())
    data["jobs"].append({**data["jobs"][-1], "id": "duplicate"})
    catalog.write_text(json.dumps(data))
    result, sleeps = fake_wait(overlap)
    assert result["reason"] == "publisher_catalog_unverified"
    assert sleeps == []


def test_bad_id_is_fail_closed_and_manual_session_is_not_admitted(overlap):
    assert invoke(overlap[0], "--wait-publisher-execution", "unknown") == (
        1, {"status": "unknown", "reason": "publisher_execution_id_invalid"})
    assert invoke(overlap[0], "--wait-publisher-execution", PUB_EXECUTION, session="") == (
        1, {"status": "unknown", "reason": "cron_session_unverified"})


def test_no_publisher_evidence_never_becomes_success(overlap):
    overlap[2].unlink()
    result, sleeps = fake_wait(overlap)
    assert result["status"] == "unknown"
    assert sleeps == []
    assert not overlap[2].exists()

# Receipt mutex is a persistent inode, not a durable post/transaction fence.
probe_receipt_mutex = runpy.run_path(str(HELPER))["probe_receipt_mutex"]


def test_receipt_mutex_absence_does_not_create_files(tmp_path):
    assert probe_receipt_mutex(tmp_path) == {"status": "receipt_mutex_absent"}
    assert not (tmp_path / "work").exists()
    (tmp_path / "work").mkdir()
    assert probe_receipt_mutex(tmp_path) == {"status": "receipt_mutex_absent"}
    assert not list((tmp_path / "work").iterdir())


def test_actual_receipt_writer_leaves_available_mutex_without_changing_inode(tmp_path, monkeypatch):
    from unicornio_editor import v1_cycle_receipt as receipt

    monkeypatch.setenv("HERMES_SESSION_ID", "local-fixture-cycle")
    monkeypatch.setattr(receipt, "_checked_out_revision", lambda _: None)
    invocation = receipt.start_v1_cycle_stage(tmp_path, "cards")
    assert invocation
    path = tmp_path / "work" / ".editorial-cycle-receipt.lock"
    before = path.stat()
    assert before.st_size == 0
    original_receipt = next((tmp_path / "work").glob("editorial-cycle-*.json"))
    content = original_receipt.read_bytes()
    assert probe_receipt_mutex(tmp_path) == {"status": "receipt_mutex_available"}
    after = path.stat()
    assert (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    assert original_receipt.read_bytes() == content
    # The real writer still acquires and releases its own lock after the probe.
    receipt.record_v1_cycle_stage(tmp_path, "cards", invocation, {"cards": []})
    assert probe_receipt_mutex(tmp_path) == {"status": "receipt_mutex_available"}
    assert path.stat().st_ino == before.st_ino


def test_held_flock_is_blocked_without_releasing_another_writer(tmp_path):
    import fcntl

    work = tmp_path / "work"
    work.mkdir()
    path = work / ".editorial-cycle-receipt.lock"
    with path.open("a+b") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert probe_receipt_mutex(tmp_path) == {"status": "blocked", "reason": "receipt_mutex_busy"}
        with path.open("rb") as independent:
            with pytest.raises(BlockingIOError):
                fcntl.flock(independent, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert probe_receipt_mutex(tmp_path) == {"status": "receipt_mutex_available"}


@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo", "nonempty"])
def test_unknown_receipt_mutex_path_is_not_touched(tmp_path, kind):
    import os

    work = tmp_path / "work"
    work.mkdir()
    path = work / ".editorial-cycle-receipt.lock"
    if kind == "symlink":
        target = tmp_path / "other"
        target.write_text("untouched")
        path.symlink_to(target)
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.write_text("unexpected marker")
    original = path.lstat()
    assert probe_receipt_mutex(tmp_path)["status"] == "unknown"
    assert path.lstat().st_ino == original.st_ino
    assert path.lstat().st_size == original.st_size


def test_symlinked_work_directory_is_unknown(tmp_path):
    outside = tmp_path / "other"
    outside.mkdir()
    marker = outside / ".editorial-cycle-receipt.lock"
    marker.touch()
    (tmp_path / "work").symlink_to(outside, target_is_directory=True)
    assert probe_receipt_mutex(tmp_path)["status"] == "unknown"
    assert marker.exists()


def test_receipt_mutex_cli_requires_live_self_admission(ledger, tmp_path):
    import shutil

    home, _, executions = ledger
    checkout = tmp_path / "checkout"
    (checkout / "hermes").mkdir(parents=True)
    helper = checkout / "hermes" / HELPER.name
    shutil.copy2(HELPER, helper)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [{
        "id": JOB, "name": "UnicornioHater editorial pending", "workdir": str(checkout),
    }]}))
    work = checkout / "work"
    work.mkdir()
    path = work / ".editorial-cycle-receipt.lock"
    path.touch()

    def run(session):
        result = subprocess.run(
            [sys.executable, str(helper), "--probe-receipt-mutex"],
            env={"HERMES_HOME": str(home), "HERMES_SESSION_ID": session},
            capture_output=True, text=True, check=False,
        )
        return result.returncode, json.loads(result.stdout)

    assert run(SESSION) == (0, {"status": "receipt_mutex_available"})
    assert run("") == (1, {"status": "unknown", "reason": "cron_session_unverified"})
    sql(executions, "UPDATE executions SET status='completed' WHERE id=?", (OWN,))
    assert run(SESSION)[0] == 1
    assert path.exists() and path.stat().st_size == 0


def test_receipt_mutex_replaced_during_probe_fails_closed(tmp_path, monkeypatch):
    import fcntl

    work = tmp_path / "work"
    work.mkdir()
    path = work / ".editorial-cycle-receipt.lock"
    path.touch()
    old = work / "previous-inode"
    real_flock = fcntl.flock

    def replace_after_lock(fd, operation):
        real_flock(fd, operation)
        path.rename(old)
        path.touch()

    monkeypatch.setattr(fcntl, "flock", replace_after_lock)
    assert probe_receipt_mutex(tmp_path) == {
        "status": "unknown", "reason": "receipt_mutex_inode_changed"}
    assert old.exists() and path.exists()
    assert old.stat().st_ino != path.stat().st_ino


def test_receipt_time_probe_normalizes_offsets_and_never_closes_receipt(installed_job, tmp_path):
    from datetime import datetime, timezone

    # This is a synthetic read-only fixture, not an imported production receipt.
    inspect_time = runpy.run_path(str(HELPER))["inspect_receipt_time"]
    root = tmp_path / "sandbox"
    work = root / "work"
    work.mkdir(parents=True)
    name = "editorial-cycle-" + "a" * 32 + ".json"
    path = work / name
    path.write_text(json.dumps({
        "schema_version": 1, "status": "open",
        "started_at": "2026-12-07T22:02:11.080Z",
        "updated_at": "2026-12-31T08:44:10.726Z",
        "stages": [{"started_at": "2026-12-31T05:44:09-03:00",
                    "ended_at": "2026-12-31T05:44:10.725-03:00"}],
    }))
    before = path.read_bytes(), path.stat().st_mtime_ns
    now = datetime(2026, 12, 31, 12, 26, tzinfo=timezone.utc)
    result = inspect_time(root, name, now=lambda: now)
    assert result["status"] == "receipt_time_observed"
    assert result["time_relation"] == "not_future"
    assert result["receipt_status"] == "open"
    assert result["latest_timestamp_utc"] == "2026-12-31T08:44:10.726000+00:00"
    assert not result.get("write_authorized")
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    # Same timestamps but actual current time is earlier: preserve the block.
    result = inspect_time(root, name, now=lambda: datetime(2026, 12, 31, 8, tzinfo=timezone.utc))
    assert result["status"] == "blocked" and result["reason"] == "receipt_timestamp_future"


def test_receipt_time_probe_unknown_for_invalid_timestamp_or_path(tmp_path):
    inspect_time = runpy.run_path(str(HELPER))["inspect_receipt_time"]
    work = tmp_path / "work"
    work.mkdir()
    name = "editorial-cycle-" + "b" * 32 + ".json"
    path = work / name
    path.write_text(json.dumps({"schema_version": 1, "status": "open",
                                "started_at": "2026-12-31T08:44:10",
                                "updated_at": "2026-12-31T08:44:11Z", "stages": []}))
    assert inspect_time(tmp_path, name)["status"] == "unknown"
    assert inspect_time(tmp_path, "../" + name)["status"] == "unknown"
    path.unlink()
    outside = tmp_path / "outside"
    outside.write_text("{}")
    path.symlink_to(outside)
    assert inspect_time(tmp_path, name)["status"] == "unknown"
    assert outside.read_text() == "{}"


def test_receipt_time_cli_requires_self_only(ledger, tmp_path):
    import shutil

    home, _, executions = ledger
    checkout = tmp_path / "checkout"
    (checkout / "hermes").mkdir(parents=True)
    helper = checkout / "hermes" / HELPER.name
    shutil.copy2(HELPER, helper)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [{
        "id": JOB, "name": "UnicornioHater editorial pending", "workdir": str(checkout),
    }]}))
    work = checkout / "work"
    work.mkdir()
    name = "editorial-cycle-" + "a" * 32 + ".json"
    path = work / name
    path.write_text(json.dumps({"schema_version": 1, "status": "open",
                                "started_at": "2020-01-01T00:00:00Z",
                                "updated_at": "2020-01-01T00:00:01Z", "stages": []}))
    before = path.read_bytes()

    def run(session):
        process = subprocess.run(
            [sys.executable, str(helper), "--inspect-receipt-time", name],
            env={"HERMES_HOME": str(home), "HERMES_SESSION_ID": session},
            capture_output=True, text=True, check=False,
        )
        return process.returncode, json.loads(process.stdout)

    code, result = run(SESSION)
    assert code == 0 and result["status"] == "receipt_time_observed"
    assert result["receipt_status"] == "open"
    assert run("") == (1, {"status": "unknown", "reason": "cron_session_unverified"})
    sql(executions, "UPDATE executions SET status='completed' WHERE id=?", (OWN,))
    assert run(SESSION)[0] == 1
    assert path.read_bytes() == before
