from contextlib import closing
from pathlib import Path
import runpy
import sqlite3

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
