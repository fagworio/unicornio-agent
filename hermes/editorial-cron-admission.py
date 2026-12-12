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


def read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)


def check(home: Path, job_id: str, session_id: str) -> dict:
    unknown = {"status": "unknown", "reason": "cron_identity_unverified"}
    if not SESSION.fullmatch(session_id):
        return unknown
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
            return unknown
        request_id = admissions[0][0]
        if not isinstance(request_id, str) or not request_id.startswith(prefix):
            return unknown
        own = request_id[len(prefix):]
        if not EXECUTION.fullmatch(own):
            return unknown
        with closing(read_only(home / "cron" / "executions.db")) as ledger:
            running = dict(ledger.execute(
                "SELECT id, status FROM executions WHERE job_id = ? "
                "AND status IN ('claimed', 'running')",
                (job_id,),
            ))
    except (OSError, sqlite3.Error):
        return {"status": "unknown", "reason": "cron_evidence_unavailable"}

    if running.get(own) != "running":
        return unknown
    if len(running) != 1:
        return {"status": "blocked", "reason": "another_cron_execution"}
    # This is not a lock or authorization to write: other editorial fences still apply.
    return {"status": "self_only", "execution_id": own}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args()
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    result = check(home, args.job_id, os.environ.get("HERMES_SESSION_ID", ""))
    print(json.dumps(result))
    return 0 if result["status"] == "self_only" else 1


if __name__ == "__main__":
    raise SystemExit(main())
