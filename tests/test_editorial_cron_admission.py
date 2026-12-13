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
