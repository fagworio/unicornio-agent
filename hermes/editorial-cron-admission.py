#!/usr/bin/env python3
"""Check scheduler overlap without mistaking this invocation for another writer."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

SESSION = re.compile(r"local-[0-9a-f]{64}")
EXECUTION = re.compile(r"[0-9a-f]{32}")
JOB_ID = re.compile(r"[A-Za-z0-9_-]+")
EDITORIAL_NAME = "UnicornioHater editorial pending"
PUBLISHER_NAME = "UnicornioHater publicacao"
PUBLISHER_WAIT_SECONDS = 60
PUBLISHER_POLL_SECONDS = 5


def read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)


def catalog_job_id(
    home: Path, root: Path | None, *, name: str = EDITORIAL_NAME
) -> str | None:
    """Resolve a unique installed job; Editorial also requires its workdir."""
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
        and job.get("name") == name
        and (root is None or job.get("workdir") == str(root))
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

def wait_publisher(
    home: Path, root: Path, job_id: str, session_id: str, execution_id: str,
    *, clock=time.monotonic, pause=time.sleep,
) -> dict:
    """Recheck one observed Publisher execution, never acquire a write lock."""
    if not EXECUTION.fullmatch(execution_id):
        return {"status": "unknown", "reason": "publisher_execution_id_invalid"}
    publisher = catalog_job_id(home, None, name=PUBLISHER_NAME)
    if publisher is None or publisher == job_id:
        return {"status": "unknown", "reason": "publisher_catalog_unverified"}
    deadline = clock() + PUBLISHER_WAIT_SECONDS
    own = None
    while True:
        if (
            catalog_job_id(home, root) != job_id
            or catalog_job_id(home, None, name=PUBLISHER_NAME) != publisher
        ):
            return {"status": "unknown", "reason": "cron_catalog_changed"}
        admission = check(home, job_id, session_id)
        if admission["status"] != "self_only":
            return admission
        if own is not None and own != admission["execution_id"]:
            return {"status": "unknown", "reason": "cron_execution_changed"}
        own = admission["execution_id"]
        try:
            with closing(read_only(home / "cron" / "executions.db")) as ledger:
                ledger.execute("BEGIN")
                row = ledger.execute(
                    "SELECT status FROM executions WHERE id = ? AND job_id = ?",
                    (execution_id, publisher),
                ).fetchall()
                active = ledger.execute(
                    "SELECT id FROM executions WHERE job_id = ? "
                    "AND status IN ('claimed', 'running')", (publisher,),
                ).fetchall()
        except (OSError, sqlite3.Error):
            return {"status": "unknown", "reason": "publisher_evidence_unavailable"}
        if len(row) != 1:
            return {"status": "unknown", "reason": "publisher_execution_unverified"}
        if any(item[0] != execution_id for item in active):
            return {"status": "blocked", "reason": "another_publisher_execution"}
        if clock() >= deadline:
            return {"status": "blocked", "reason": "publisher_wait_exhausted"}
        if row[0][0] == "completed" and not active:
            # The caller still has to recheck all independent mutation guards.
            return {
                "status": "publisher_completed",
                "execution_id": execution_id,
                "editorial_execution_id": own,
            }
        if row[0][0] not in ("claimed", "running"):
            return {"status": "blocked", "reason": "publisher_terminal_uncertain"}
        pause(min(PUBLISHER_POLL_SECONDS, max(0, deadline - clock())))


def probe_receipt_mutex(root: Path) -> dict:
    """Observe the receipt writer's flock on its existing inode, without writing."""
    work = root / "work"
    name = ".editorial-cycle-receipt.lock"
    try:
        work_fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {"status": "receipt_mutex_absent"}
    except OSError:
        return {"status": "unknown", "reason": "receipt_mutex_path_unverified"}
    try:
        work_identity = os.fstat(work_fd)
        try:
            before = os.stat(name, dir_fd=work_fd, follow_symlinks=False)
        except FileNotFoundError:
            return {"status": "receipt_mutex_absent"}
        if not stat.S_ISREG(before.st_mode) or before.st_size != 0:
            return {"status": "unknown", "reason": "receipt_mutex_path_unverified"}
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=work_fd)
        try:
            opened = os.fstat(fd)
            identity = (before.st_dev, before.st_ino)
            if (
                not stat.S_ISREG(opened.st_mode) or opened.st_size != 0
                or (opened.st_dev, opened.st_ino) != identity
            ):
                return {"status": "unknown", "reason": "receipt_mutex_inode_changed"}
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "blocked", "reason": "receipt_mutex_busy"}
            after = os.stat(name, dir_fd=work_fd, follow_symlinks=False)
            current_work = work.lstat()
            if (
                (after.st_dev, after.st_ino) != identity
                or not stat.S_ISREG(after.st_mode) or after.st_size != 0
                or (current_work.st_dev, current_work.st_ino) != (work_identity.st_dev, work_identity.st_ino)
            ):
                return {"status": "unknown", "reason": "receipt_mutex_inode_changed"}
            # Closing this descriptor releases ONLY our own probe lock.
            # This instantaneous observation is not admission to write.
            return {"status": "receipt_mutex_available"}
        finally:
            os.close(fd)
    except OSError:
        return {"status": "unknown", "reason": "receipt_mutex_evidence_unavailable"}
    finally:
        os.close(work_fd)


def inspect_receipt_time(root: Path, name: str, *, now=lambda: datetime.now(timezone.utc)) -> dict:
    """Normalize the observed receipt's dates without inferring writer ownership."""
    unknown = {"status": "unknown", "reason": "receipt_time_evidence_unavailable"}
    if not re.fullmatch(r"editorial-cycle-[0-9a-f]{32}\.json", name):
        return unknown
    try:
        work = os.open(root / "work", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=work)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_size > 4 * 1024 * 1024:
                    return unknown
                raw = stream.read(4 * 1024 * 1024 + 1)
                after = os.stat(name, dir_fd=work, follow_symlinks=False)
                def identity(item):
                    return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns

                if len(raw) != before.st_size or identity(before) != identity(after):
                    return unknown
            receipt = json.loads(raw)
        finally:
            os.close(work)
        if (not isinstance(receipt, dict) or receipt.get("schema_version") != 1
                or receipt.get("status") not in {"open", "closed"}):
            return unknown
        stages = receipt.get("stages")
        if not isinstance(stages, list) or len(stages) > 96:
            return unknown
        values = [receipt.get("started_at"), receipt.get("updated_at")]
        for stage in stages:
            if not isinstance(stage, dict):
                return unknown
            values.append(stage.get("started_at"))
            if "ended_at" in stage:
                values.append(stage["ended_at"])
        terminal = receipt.get("terminal")
        if terminal is not None:
            if not isinstance(terminal, dict):
                return unknown
            values.append(terminal.get("at"))
        parsed = []
        for value in values:
            if not isinstance(value, str) or not 10 <= len(value) <= 40:
                return unknown
            date = datetime.fromisoformat(value)
            if date.tzinfo is None:
                return unknown
            parsed.append(date.astimezone(timezone.utc))
        observed = now()
        if observed.tzinfo is None or parsed[1] < parsed[0]:
            return unknown
        observed = observed.astimezone(timezone.utc)
        latest = max(parsed)
        info = {
            "receipt_status": receipt["status"],
            "observed_utc": observed.isoformat(), "latest_timestamp_utc": latest.isoformat(),
            "time_relation": "future" if latest > observed else "not_future",
        }
        if latest > observed:
            return {"status": "blocked", "reason": "receipt_timestamp_future", **info}
        # A timestamp in the past is NOT proof a prior writer is absent,
        # terminal, reconciled or safe to replay.
        return {"status": "receipt_time_observed", **info}
    except (OSError, ValueError, TypeError, OverflowError):
        return unknown


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-id", help="assert the installed Editorial job ID")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--wait-publisher-execution", help="bounded read-only recheck of the observed Publisher execution")
    mode.add_argument("--probe-receipt-mutex", action="store_true", help="inspect the existing receipt mutex without writing")
    mode.add_argument("--inspect-receipt-time", metavar="BASENAME", help="normalize one existing receipt timestamp without writing")
    args = parser.parse_args()
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    root = Path(__file__).resolve().parents[1]
    job_id = catalog_job_id(home, root)
    if job_id is None:
        result = {"status": "unknown", "reason": "cron_catalog_unverified"}
    elif args.job_id is not None and args.job_id != job_id:
        result = {"status": "unknown", "reason": "cron_job_argument_mismatch"}
    elif args.wait_publisher_execution is not None:
        result = wait_publisher(
            home, root, job_id, os.environ.get("HERMES_SESSION_ID", ""),
            args.wait_publisher_execution,
        )
    else:
        result = check(home, job_id, os.environ.get("HERMES_SESSION_ID", ""))
        if args.probe_receipt_mutex and result["status"] == "self_only":
            result = probe_receipt_mutex(root)
        elif args.inspect_receipt_time is not None and result["status"] == "self_only":
            result = inspect_receipt_time(root, args.inspect_receipt_time)
    print(json.dumps(result))
    if args.probe_receipt_mutex:
        expected = {"receipt_mutex_available", "receipt_mutex_absent"}
    elif args.inspect_receipt_time is not None:
        expected = {"receipt_time_observed"}
    elif args.wait_publisher_execution is not None:
        expected = {"publisher_completed"}
    else:
        expected = {"self_only"}
    return 0 if result["status"] in expected else 1


if __name__ == "__main__":
    raise SystemExit(main())
