#!/usr/bin/env python3
"""Check scheduler overlap without mistaking this invocation for another writer."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3

SESSION = re.compile(r"local-[0-9a-f]{64}")
EXECUTION = re.compile(r"[0-9a-f]{32}")
JOB_ID = re.compile(r"[A-Za-z0-9_-]+")
EDITORIAL_NAME = "UnicornioHater editorial pending"


def read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)


def catalog_job_id(home: Path, root: Path) -> str | None:
    """Resolve the installed Editorial job independently of the caller's session."""
    try:
        catalog = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    jobs = catalog.get("jobs") if isinstance(catalog, dict) else None
    if not isinstance(jobs, list):
        return None
    matches = [
        job.get("id")
        for job in jobs
        if isinstance(job, dict)
        and job.get("name") == EDITORIAL_NAME
        and job.get("workdir") == str(root)
    ]
    if len(matches) == 1 and isinstance(matches[0], str) and JOB_ID.fullmatch(matches[0]):
        return matches[0]
    return None


def check(home: Path, job_id: str, session_id: str) -> dict:
    if not SESSION.fullmatch(session_id):
        return {"status": "unknown", "reason": "cron_session_unverified"}
    prefix = f"cron:{job_id}:"
    try:
        with closing(read_only(home / "state.db")) as store:
            admissions = store.execute(
                "SELECT request_id FROM session_admissions "
                "WHERE target_session_id = ? AND principal_id = 'cron-owner' "
                "AND status = 'started' LIMIT 2",
                (session_id,),
            ).fetchall()
        if len(admissions) != 1:
            return {"status": "unknown", "reason": "cron_admission_unverified"}
        request_id = admissions[0][0]
        if not isinstance(request_id, str) or not request_id.startswith(prefix):
            return {"status": "unknown", "reason": "cron_job_mismatch"}
        own = request_id[len(prefix):]
        if not EXECUTION.fullmatch(own):
            return {"status": "unknown", "reason": "cron_execution_id_invalid"}
        with closing(read_only(home / "cron" / "executions.db")) as ledger:
            running = dict(ledger.execute(
                "SELECT id, status FROM executions WHERE job_id = ? "
                "AND status IN ('claimed', 'running')",
                (job_id,),
            ))
    except (OSError, sqlite3.Error):
        return {"status": "unknown", "reason": "cron_evidence_unavailable"}

    if running.get(own) != "running":
        return {"status": "unknown", "reason": "cron_execution_not_running"}
    if len(running) != 1:
        return {"status": "blocked", "reason": "another_cron_execution"}
    # This is not a lock or authorization to write: other editorial fences still apply.
    return {"status": "self_only", "execution_id": own}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-id", help="assert the installed Editorial job ID")
    args = parser.parse_args()
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    job_id = catalog_job_id(home, Path(__file__).resolve().parents[1])
    if job_id is None:
        result = {"status": "unknown", "reason": "cron_catalog_unverified"}
    elif args.job_id is not None and args.job_id != job_id:
        result = {"status": "unknown", "reason": "cron_job_argument_mismatch"}
    else:
        result = check(home, job_id, os.environ.get("HERMES_SESSION_ID", ""))
    print(json.dumps(result))
    return 0 if result["status"] == "self_only" else 1


if __name__ == "__main__":
    raise SystemExit(main())
