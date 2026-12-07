"""Production adapter for the resumable V2 cycle orchestrator."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from time import monotonic
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..locking import LockError, LockManager
from .cycle import CycleConfig, CycleReport, CycleRoundRequest, CycleRoundResult, run_cycle
from .cycle_state import CycleState, CycleStateStore
from .journal_reader import CycleJournalError, read_cycle_journal
from .lock import RunSessionLock
from .model import LifecycleState, WorkState
from .production import ProductionCandidateReader
from .runtime import (
    _media_effect_evidence,
    _verify_acquisition_checkpoint_for_resume,
    recover_interrupted_journal,
    run_v2,
)


def _request_dict(request: CycleRoundRequest) -> dict[str, Any]:
    return {
        "round_number": request.round_number,
        "batch_size": request.batch_size,
        "max_new_posts": request.max_new_posts,
        "seen_post_ids": list(request.seen_post_ids),
        "excluded_post_ids": sorted(request.excluded_post_ids),
        "attempts_by_post": {
            str(post_id): int(count)
            for post_id, count in request.attempts_by_post.items()
        },
    }


def _reserve_post_lock_batch(
    root: Path,
    selected_ids: list[int],
    *,
    lock_ttl: int,
) -> tuple[dict[int, Any], int | None, str]:
    """Reserve a complete batch or release it without leaving partial locks."""
    if not selected_ids:
        return {}, None, ""
    manager = LockManager(Path(root) / "work" / "locks", ttl=int(lock_ttl))
    handles: dict[int, Any] = {}
    current_post_id: int | None = None
    try:
        for post_id in sorted({int(value) for value in selected_ids}):
            current_post_id = post_id
            handle = manager.acquire(post_id)
            handles[post_id] = handle
            handle.__enter__()
        for handle in handles.values():
            handle.assert_owned()
        return handles, None, ""
    except (LockError, OSError, RuntimeError, ValueError) as exc:
        _release_post_lock_batch(handles)
        return {}, current_post_id, str(exc)[:240]


def _release_post_lock_batch(handles: Mapping[int, Any]) -> None:
    failures: list[Exception] = []
    active_exception = sys.exc_info()[1]
    exit_args = sys.exc_info()
    for handle in reversed(list(handles.values())):
        try:
            handle.__exit__(*exit_args)
        except Exception as exc:  # release every handle, but surface cleanup failure
            failures.append(exc)
    if failures:
        if active_exception is not None:
            if hasattr(active_exception, "add_note"):
                active_exception.add_note(
                    "post lock cleanup also failed: "
                    + ", ".join(type(error).__name__ for error in failures)
                )
            return
        raise LockError(
            f"failed to release {len(failures)} post lock(s): "
            + ", ".join(type(error).__name__ for error in failures)
        ) from failures[0]


def _selection_budget_violation(
    selected_ids: list[int],
    *,
    seen_post_ids: list[int] | tuple[int, ...],
    max_new_posts: int,
    batch_size: int,
    excluded_post_ids: list[int] | tuple[int, ...] | set[int] = (),
) -> str | None:
    """Validate admission before the write-mode V2 executor is called."""
    if len(selected_ids) != len(set(selected_ids)):
        return "duplicate_selection"
    if len(selected_ids) > int(batch_size):
        return "attempt_budget_violation"
    if {int(value) for value in selected_ids}.intersection(
        int(value) for value in excluded_post_ids
    ):
        return "attempt_budget_violation"
    new_ids = set(selected_ids) - {int(value) for value in seen_post_ids}
    if len(new_ids) > int(max_new_posts):
        return "unique_post_budget_violation"
    return None


def _selection_mismatch_evidence(
    selected_ids: list[int],
    preview: dict[str, Any],
) -> dict[str, Any]:
    """Explain why an authorized selection no longer matches the queue."""
    queue = preview.get("queue") if isinstance(preview.get("queue"), dict) else {}
    eligible_ids = {int(value) for value in queue.get("eligible_ids", ())}
    cooldown_ids = {int(value) for value in queue.get("cooldown_ids", ())}
    quarantined_ids = {int(value) for value in queue.get("quarantined_ids", ())}
    excluded_ids = {int(value) for value in queue.get("cycle_excluded_ids", ())}
    actual_ids = [int(value) for value in preview.get("actual_selected_ids", ())]
    policy_error = queue.get("quarantine_policy_error")
    reason_by_post: dict[str, str] = {}
    for post_id in selected_ids:
        if policy_error and post_id not in eligible_ids:
            reason = "quarantine_policy_error"
        elif post_id in quarantined_ids:
            reason = "quarantined"
        elif post_id in cooldown_ids:
            reason = "cooldown_active"
        elif post_id in excluded_ids:
            reason = "attempt_budget_excluded"
        elif post_id not in eligible_ids:
            reason = "not_eligible"
        else:
            reason = "selection_order_changed"
        reason_by_post[str(post_id)] = reason
    return {
        "expected_selected_ids": [int(value) for value in selected_ids],
        "actual_selected_ids": actual_ids,
        "eligible_ids": sorted(eligible_ids),
        "lost_eligibility_ids": sorted(
            post_id for post_id in selected_ids if post_id not in eligible_ids
        ),
        "reason_by_post": reason_by_post,
        "quarantine_policy_error": str(policy_error or ""),
        "selection_drift": bool(queue.get("selection_drift")),
    }


def _round_authorized_at(
    root: Path,
    cycle_id: str,
    round_number: int,
    *,
    authorization_id: str | None = None,
    event_name: str = "round_authorized",
) -> str | None:
    path = Path(root) / "work" / "v2-cycle" / "journal.jsonl"
    if not path.is_file():
        return None
    try:
        events = read_cycle_journal(path).events
    except CycleJournalError as exc:
        raise RuntimeError(f"cannot establish round authorization time: {exc}") from exc
    for event in reversed(events):
        if (
            event.get("event") == event_name
            and str(event.get("cycle_id") or "") == str(cycle_id)
            and int(event.get("round_number", -1)) == int(round_number)
            and (
                authorization_id is None
                or str(event.get("authorization_id") or "") == str(authorization_id)
            )
        ):
            return str(event.get("at") or "") or None
    return None


def _parse_registry_timestamp(value: Any) -> datetime | None:
    """Parse Registry timestamps into UTC-aware datetimes.

    Historical Registry rows are naive UTC strings; new rows may use ISO-8601
    offsets or ``Z``. Invalid and missing values remain unknown, never zero.
    """
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _timestamp_resolution_overlaps_authorization(
    value: Any, authorized_at: datetime
) -> bool:
    """Return true when a coarse timestamp in the same second is ambiguous.

    Legacy SQLite timestamps commonly have only whole-second precision. If
    authorization happened within that same second, the stored value cannot
    establish whether the event preceded or followed it.
    """
    parsed = _parse_registry_timestamp(value)
    if parsed is None or parsed.replace(microsecond=0) != authorized_at.replace(microsecond=0):
        return False
    raw = str(value).strip()
    fractional = re.search(r"\d{2}:\d{2}:\d{2}\.(\d+)", raw)
    return fractional is None or len(fractional.group(1)) < 6


def _registry_timestamp_audit(
    rows: list[tuple[str, Any, Any]], *, authorized_at: str | None
) -> dict[str, Any] | None:
    authorized = _parse_registry_timestamp(authorized_at)
    if authorized is None:
        return None
    missing_or_invalid = [
        {"table": table, "post_id": int(post_id), "timestamp": timestamp}
        for table, post_id, timestamp in rows
        if _parse_registry_timestamp(timestamp) is None
    ]
    current_rows = [
        {"table": table, "post_id": int(post_id), "timestamp": str(timestamp)}
        for table, post_id, timestamp in rows
        if (parsed := _parse_registry_timestamp(timestamp)) is not None
        and parsed >= authorized
    ]
    return {
        "authorized_at_utc": authorized.isoformat(),
        "missing_or_invalid_timestamps": missing_or_invalid,
        "current_round_rows": current_rows,
        "proof_of_absence": not missing_or_invalid and not current_rows,
    }


def _registry_has_round_evidence(
    root: Path,
    selected_ids: list[int],
    *,
    authorized_at: str | None,
    expected_cycle_id: str | None = None,
    expected_cycle_round: int | None = None,
    expected_authorization_id: str | None = None,
) -> dict[str, Any] | None:
    """Classify Registry evidence without treating accepted media as applied.

    Legacy rows deliberately remain temporally unknown when they have no
    operation identity.  ``applied_at`` is authoritative only for an
    ``applied`` usage; an accepted usage with ``applied_at=NULL`` is retained
    as ``accepted_not_applied`` plus ``evidence_temporally_unavailable``.
    """
    path = Path(root) / "work" / "media_registry.sqlite"
    if not path.is_file():
        return None
    placeholders = ",".join("?" for _ in selected_ids)
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            tables = {
                str(row[0])
                for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            required_columns = {
                "media_runs": {"run_id", "post_id", "created_at"},
                "media_decisions": {"run_id", "post_id", "created_at"},
                "media_usage": {
                    "post_id", "status", "applied_at", "run_id", "cycle_id",
                    "cycle_round", "authorization_id", "accepted_at",
                },
                "media_operations": {
                    "post_id", "run_id", "cycle_id", "cycle_round",
                    "authorization_id", "started_at", "operation_status",
                },
            }
            if set(required_columns) - tables:
                return None
            for table, required in required_columns.items():
                columns = {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})")}
                if required - columns:
                    return None
            runs = [dict(row) for row in db.execute(
                f"SELECT * FROM media_runs WHERE post_id IN ({placeholders})", selected_ids
            ).fetchall()]
            decisions = [dict(row) for row in db.execute(
                f"SELECT * FROM media_decisions WHERE post_id IN ({placeholders})", selected_ids
            ).fetchall()]
            usages = [dict(row) for row in db.execute(
                f"SELECT * FROM media_usage WHERE post_id IN ({placeholders})", selected_ids
            ).fetchall()]
            operations = [dict(row) for row in db.execute(
                f"SELECT * FROM media_operations WHERE post_id IN ({placeholders})", selected_ids
            ).fetchall()]
    except (OSError, sqlite3.Error):
        return None
    parsed_authorized = _parse_registry_timestamp(authorized_at)
    if parsed_authorized is None:
        if not (runs or decisions or usages or operations):
            return {
                "media_registry_checked": True,
                "media_registry_rows": 0,
                "media_registry_current_round_rows": 0,
                "media_registry_timestamp_audit": {
                    "authorized_at_utc": None,
                    "missing_or_invalid_timestamps": [],
                    "current_round_rows": [],
                    "proof_of_absence": True,
                },
                "temporal_classification": {
                    "accepted_not_applied": [],
                    "applied_readback_required": [],
                    "historical_operation": [],
                    "current_round_operation": [],
                    "evidence_temporally_unavailable": [],
                },
                "proof_of_absence": True,
            }
        return None
    classification: dict[str, list[int]] = {
        "accepted_not_applied": [],
        "applied_readback_required": [],
        "historical_operation": [],
        "historical_started_operation": [],
        "current_round_operation": [],
        "evidence_temporally_unavailable": [],
    }
    current_rows: list[dict[str, Any]] = []
    missing_or_invalid: list[dict[str, Any]] = []
    has_expected_identity = bool(
        expected_cycle_id
        and expected_cycle_round is not None
        and expected_authorization_id
    )
    current_run_ids = {
        str(row.get("run_id") or "")
        for row in operations
        if has_expected_identity
        and str(row.get("run_id") or "").strip()
        and str(row.get("cycle_id") or "") == str(expected_cycle_id or "")
        and row.get("cycle_round") == expected_cycle_round
        and str(row.get("authorization_id") or "") == str(expected_authorization_id or "")
    }
    identity_conflict_run_ids = {
        str(row.get("run_id") or "")
        for row in operations
        if str(row.get("run_id") or "").strip()
        and str(row.get("authorization_id") or "") == str(expected_authorization_id or "")
        and (
            not has_expected_identity
            or str(row.get("cycle_id") or "") != str(expected_cycle_id or "")
            or row.get("cycle_round") != expected_cycle_round
        )
    }
    def add_once(key: str, post_id: int) -> None:
        if post_id not in classification[key]:
            classification[key].append(post_id)
    for table_name, rows in (("media_runs", runs), ("media_decisions", decisions)):
        for row in rows:
            post_id = int(row.get("post_id") or 0)
            timestamp = row.get("created_at")
            parsed = _parse_registry_timestamp(timestamp)
            if str(row.get("run_id") or "") in current_run_ids:
                current_rows.append({"table": table_name, "post_id": post_id, "timestamp": str(timestamp or "")})
                add_once("current_round_operation", post_id)
                if parsed is None:
                    missing_or_invalid.append({"table": table_name, "post_id": post_id, "timestamp": timestamp})
                    add_once("evidence_temporally_unavailable", post_id)
            elif str(row.get("run_id") or "") in identity_conflict_run_ids:
                add_once("evidence_temporally_unavailable", post_id)
            elif parsed is None:
                missing_or_invalid.append({"table": table_name, "post_id": post_id, "timestamp": timestamp})
                add_once("evidence_temporally_unavailable", post_id)
            elif _timestamp_resolution_overlaps_authorization(timestamp, parsed_authorized):
                add_once("evidence_temporally_unavailable", post_id)
            elif parsed >= parsed_authorized:
                current_rows.append({"table": table_name, "post_id": post_id, "timestamp": str(timestamp)})
                add_once("current_round_operation", post_id)
            else:
                add_once("historical_operation", post_id)
    for row in usages:
        post_id = int(row.get("post_id") or 0)
        status = str(row.get("status") or "").casefold()
        usage_identity_matches = bool(
            has_expected_identity
            and str(row.get("authorization_id") or "") == str(expected_authorization_id)
            and str(row.get("cycle_id") or "") == str(expected_cycle_id or "")
            and (expected_cycle_round is None or row.get("cycle_round") == expected_cycle_round)
        )
        usage_authorization_matches = bool(
            expected_authorization_id
            and str(row.get("authorization_id") or "") == str(expected_authorization_id)
        )
        usage_identity_conflicts = usage_authorization_matches and not usage_identity_matches
        if status == "accepted":
            add_once("accepted_not_applied", post_id)
            if not str(row.get("run_id") or "").strip():
                add_once("evidence_temporally_unavailable", post_id)
            else:
                accepted_at = _parse_registry_timestamp(row.get("accepted_at"))
                if usage_identity_matches:
                    add_once("current_round_operation", post_id)
                    current_rows.append({
                        "table": "media_usage",
                        "post_id": post_id,
                        "timestamp": str(row.get("accepted_at") or ""),
                    })
                elif usage_identity_conflicts:
                    add_once("evidence_temporally_unavailable", post_id)
                elif accepted_at is not None and _timestamp_resolution_overlaps_authorization(
                    row.get("accepted_at"), parsed_authorized
                ):
                    add_once("evidence_temporally_unavailable", post_id)
                elif accepted_at is not None and accepted_at >= parsed_authorized:
                    current_rows.append({
                        "table": "media_usage",
                        "post_id": post_id,
                        "timestamp": str(row.get("accepted_at") or ""),
                    })
                    add_once("current_round_operation", post_id)
                elif accepted_at is None:
                    add_once("evidence_temporally_unavailable", post_id)
                else:
                    add_once("historical_operation", post_id)
        elif status == "applied":
            add_once("applied_readback_required", post_id)
            parsed = _parse_registry_timestamp(row.get("applied_at"))
            if parsed is None:
                missing_or_invalid.append({"table": "media_usage", "post_id": post_id, "timestamp": row.get("applied_at")})
                add_once("evidence_temporally_unavailable", post_id)
            elif usage_identity_matches:
                current_rows.append({"table": "media_usage", "post_id": post_id, "timestamp": str(row.get("applied_at"))})
                add_once("current_round_operation", post_id)
            elif usage_identity_conflicts:
                add_once("evidence_temporally_unavailable", post_id)
            elif _timestamp_resolution_overlaps_authorization(row.get("applied_at"), parsed_authorized):
                add_once("evidence_temporally_unavailable", post_id)
            elif parsed >= parsed_authorized:
                current_rows.append({"table": "media_usage", "post_id": post_id, "timestamp": str(row.get("applied_at"))})
                add_once("current_round_operation", post_id)
            else:
                add_once("historical_operation", post_id)
    for row in operations:
        post_id = int(row.get("post_id") or 0)
        operation_status = str(row.get("operation_status") or row.get("outcome") or "").casefold()
        started = _parse_registry_timestamp(row.get("started_at"))
        identity_matches = bool(
            has_expected_identity
            and str(row.get("authorization_id") or "") == str(expected_authorization_id)
            and str(row.get("cycle_id") or "") == str(expected_cycle_id or "")
            and (expected_cycle_round is None or row.get("cycle_round") == expected_cycle_round)
        )
        authorization_matches = bool(
            expected_authorization_id
            and str(row.get("authorization_id") or "") == str(expected_authorization_id)
        )
        if identity_matches:
            current_rows.append({"table": "media_operations", "post_id": post_id, "timestamp": str(row.get("started_at") or "")})
            add_once("current_round_operation", post_id)
            if started is None:
                add_once("evidence_temporally_unavailable", post_id)
        elif authorization_matches:
            add_once("evidence_temporally_unavailable", post_id)
        elif started is None:
            add_once("evidence_temporally_unavailable", post_id)
        elif _timestamp_resolution_overlaps_authorization(row.get("started_at"), parsed_authorized):
            add_once("evidence_temporally_unavailable", post_id)
        elif started < parsed_authorized:
            add_once("historical_operation", post_id)
            if operation_status == "started":
                # A prior operation that never reached a terminal state is
                # not harmless historical metadata.  It may represent an
                # upload/write whose journal was replaced or belongs to a
                # different run, so it blocks no-write proof and replay.
                add_once("historical_started_operation", post_id)
        else:
            add_once("evidence_temporally_unavailable", post_id)
    proof = bool(
        not current_rows
        and not missing_or_invalid
        and not classification["evidence_temporally_unavailable"]
        and not classification["historical_started_operation"]
    )
    return {
        "media_registry_checked": True,
        "media_registry_rows": len(runs) + len(decisions) + len(usages) + len(operations),
        "media_registry_current_round_rows": len(current_rows),
        "media_registry_timestamp_audit": {
            "authorized_at_utc": parsed_authorized.isoformat(),
            "missing_or_invalid_timestamps": missing_or_invalid,
            "current_round_rows": current_rows,
            "proof_of_absence": proof,
        },
        "temporal_classification": classification,
        "proof_of_absence": proof,
    }


def _confirm_round_has_no_write(
    client,
    root: Path,
    selected_ids: list[int],
    *,
    cycle_id: str,
    round_number: int,
    authorization_id: str | None = None,
    selection_evidence: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return evidence for invalidating a round only when no write is known.

    A journal carrying this authorization is treated as possible write
    evidence, including prepared or partial journals. Journals from a
    different authorization are historical evidence and do not block this
    recovery; a legacy journal with the same cycle/round remains ambiguous and
    fails closed.
    """
    journal_dir = Path(root) / "work" / "v2-journal"
    historical_journal_ids: list[int] = []
    wordpress_statuses: dict[str, str] = {}
    for post_id in selected_ids:
        journal_path = journal_dir / f"{int(post_id)}.json"
        if journal_path.exists():
            if not authorization_id:
                return None
            try:
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                return None
            journal_authorization_id = str(journal.get("authorization_id") or "").strip()
            try:
                same_legacy_round = (
                    not journal_authorization_id
                    and str(journal.get("cycle_id") or "") == str(cycle_id)
                    and int(journal.get("cycle_round", -1)) == int(round_number)
                )
            except (TypeError, ValueError):
                same_legacy_round = False
            if journal_authorization_id == str(authorization_id) or same_legacy_round:
                return None
            historical_journal_ids.append(int(post_id))
        try:
            post = client.get_post(int(post_id))
        except Exception:
            return None
        if not isinstance(post, dict):
            return None
        status = str(post.get("status") or "")
        if status != "pending":
            return None
        wordpress_statuses[str(int(post_id))] = status
    authorized_at = _round_authorized_at(
        root,
        cycle_id,
        round_number,
        authorization_id=authorization_id,
    )
    if authorization_id and not authorized_at:
        return None
    registry_evidence = _registry_has_round_evidence(
        root,
        selected_ids,
        authorized_at=authorized_at,
        expected_cycle_id=cycle_id,
        expected_cycle_round=round_number,
        expected_authorization_id=authorization_id,
    )
    if registry_evidence is None or registry_evidence.get("proof_of_absence") is not True:
        return None
    return {
        "journal_files_absent": not historical_journal_ids,
        "current_authorization_journal_absent": True,
        "wordpress_readback_checked": True,
        "wordpress_statuses": wordpress_statuses,
        "authorization_id": str(authorization_id or ""),
        "historical_journal_ids": historical_journal_ids,
        "selection": dict(selection_evidence or {}),
        **registry_evidence,
        "post_ids": [int(post_id) for post_id in selected_ids],
    }


def _post_no_write_evidence(
    client,
    root: Path,
    post_id: int,
    *,
    cycle_id: str,
    round_number: int,
    authorization_id: str | None = None,
    baseline_event: str = "round_authorized",
) -> dict[str, Any] | None:
    """Prove that one post has no effect belonging to the current round."""
    try:
        post = client.get_post(int(post_id))
    except Exception:
        return None
    if not isinstance(post, dict) or str(post.get("status") or "") != "pending":
        return None
    authorized_at = _round_authorized_at(
        root,
        cycle_id,
        round_number,
        authorization_id=authorization_id,
        event_name=baseline_event,
    )
    if authorization_id and not authorized_at:
        return None
    registry_evidence = _registry_has_round_evidence(
        root,
        [int(post_id)],
        authorized_at=authorized_at,
        expected_cycle_id=cycle_id,
        expected_cycle_round=round_number,
        expected_authorization_id=authorization_id,
    )
    if registry_evidence is None or registry_evidence.get("proof_of_absence") is not True:
        return None
    return {
        "post_id": int(post_id),
        "cycle_id": str(cycle_id),
        "cycle_round": int(round_number),
        "authorization_id": str(authorization_id or ""),
        "wordpress_status": "pending",
        **registry_evidence,
    }


def _registry_diagnosis_for_post(
    root: Path,
    post_id: int,
    *,
    cycle_id: str,
    round_number: int,
    authorization_id: str | None,
) -> dict[str, Any] | None:
    authorized_at = _round_authorized_at(
        root,
        cycle_id,
        round_number,
        authorization_id=authorization_id,
    )
    return _registry_has_round_evidence(
        root,
        [int(post_id)],
        authorized_at=authorized_at,
        expected_cycle_id=cycle_id,
        expected_cycle_round=round_number,
        expected_authorization_id=authorization_id,
    )


def _historical_journal_evidence(
    root: Path,
    post_id: int,
    journal: dict[str, Any],
    *,
    authorized_at: str | None,
) -> dict[str, Any] | None:
    """Prove that an identity-less journal predates the current authorization."""
    if not str(journal.get("run_id") or "").strip() or not authorized_at:
        return None
    if any(str(journal.get(key) or "").strip() for key in ("cycle_id", "cycle_round", "authorization_id")):
        return None
    path = Path(root) / "work" / "media_registry.sqlite"
    if not path.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            tables = {
                str(row[0])
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if {"media_runs", "media_decisions", "media_usage"} - tables:
                return None
            row = db.execute(
                """SELECT post_id, created_at FROM media_runs
                   WHERE run_id = ? AND post_id = ?""",
                (str(journal["run_id"]), int(post_id)),
            ).fetchone()
    except (OSError, sqlite3.Error):
        return None
    if not row or not row[1]:
        return None
    run_created_at = _parse_registry_timestamp(row[1])
    current_authorized_at = _parse_registry_timestamp(authorized_at)
    if (
        run_created_at is None
        or current_authorized_at is None
        or _timestamp_resolution_overlaps_authorization(row[1], current_authorized_at)
        or run_created_at >= current_authorized_at
    ):
        return None
    return {
        "historical_run_id": str(journal["run_id"]),
        "historical_run_created_at_utc": run_created_at.isoformat(),
        "current_authorized_at_utc": current_authorized_at.isoformat(),
        "post_id": int(post_id),
    }


def _journal_correlation(
    journal: dict[str, Any],
    *,
    expected_cycle_id: str,
    expected_cycle_round: int,
    expected_authorization_id: str | None,
) -> str:
    """Classify a journal as current, historical, or unsafe to infer."""
    journal_authorization_id = str(journal.get("authorization_id") or "").strip()
    try:
        has_cycle_round = (
            journal.get("cycle_id") is not None
            and journal.get("cycle_round") is not None
        )
        same_cycle_round = (
            str(journal.get("cycle_id") or "") == str(expected_cycle_id)
            and int(journal.get("cycle_round")) == int(expected_cycle_round)
        )
    except (TypeError, ValueError):
        has_cycle_round = False
        same_cycle_round = False
    if journal_authorization_id:
        if journal_authorization_id != str(expected_authorization_id or ""):
            return "historical"
        return "current" if same_cycle_round else "uncertain"
    if not journal_authorization_id and same_cycle_round:
        return "current"
    if journal_authorization_id or has_cycle_round:
        return "historical"
    return "uncertain"


def _reconciled_detail(
    post_id: int,
    journal: dict[str, Any],
    state,
    *,
    wordpress_status: str = "",
) -> dict[str, Any] | None:
    if state is None or state.state not in {
        LifecycleState.READY,
        LifecycleState.PENDING,
        LifecycleState.HUMAN_REQUIRED,
        LifecycleState.SKIPPED,
    }:
        return None
    outcome = {
        LifecycleState.READY: "ready",
        LifecycleState.HUMAN_REQUIRED: "human_required",
        LifecycleState.SKIPPED: "skipped",
    }.get(state.state, "retry")
    media_readback = journal.get("media_readback_status") == "confirmed"
    pre_writer_recovery = (
        journal.get("status") in {"interrupted_pre_writer", "failed_pre_writer"}
        and journal.get("writer_started") is False
    )
    transaction_readback = bool(
        not pre_writer_recovery
        and journal.get("status") == "committed"
        and journal.get("readback") is True
    )
    apply_records = journal.get("apply_media_records")
    apply_statuses = [
        str(record.get("readback_status") or "")
        for record in apply_records
        if isinstance(record, Mapping)
    ] if isinstance(apply_records, list) else []
    media_application_status = str(journal.get("media_application_status") or "")
    if not media_application_status:
        if media_readback or (apply_statuses and all(value == "confirmed" for value in apply_statuses)):
            media_application_status = "confirmed_legacy"
        elif "failed" in apply_statuses or journal.get("media_readback_status") == "failed":
            media_application_status = "failed"
        elif any(value in {"not_attempted", "pending"} for value in apply_statuses):
            media_application_status = "not_attempted"
        else:
            media_application_status = "not_recorded"
    html_readback_status = str(journal.get("html_readback_status") or "")
    if not html_readback_status:
        html_readback_status = "confirmed_legacy" if media_readback else "not_recorded"
    diagnostic = journal.get("failure_diagnostic")
    same_attempt = (
        isinstance(diagnostic, dict)
        and diagnostic.get("post_id") == int(post_id)
        and bool(journal.get("run_id"))
        and diagnostic.get("run_id") == journal.get("run_id")
    )
    return {
        "post_id": int(post_id),
        "initial_state": "pending",
        "outcome": outcome,
        **({"failure_diagnostic": diagnostic} if same_attempt else {}),
        "ready_verified": state.state is LifecycleState.READY,
        "journal_status": str(journal.get("status") or "unknown"),
        "journal_transaction_readback": journal.get("readback") is True,
        "wordpress_post_status": str(wordpress_status or "unknown"),
        "wordpress_v2_state": state.state.value,
        "wordpress_v2_phase": state.phase.value,
        # ``readback`` is retained as the historical compatibility flag.  The
        # explicit fields below distinguish reading current WordPress state
        # from proving a write/readback for this transaction.
        "readback": True,
        "wordpress_state_readback": True,
        "write_started": not pre_writer_recovery,
        "transaction_readback": transaction_readback,
        "write_readback_confirmed": transaction_readback,
        "state": state.to_dict(),
        "media_readback": media_readback,
        "media_readback_status": journal.get("media_readback_status"),
        "media_application_status": media_application_status,
        "html_readback_status": html_readback_status,
        "progress": bool(
            media_readback
            or state.state is not LifecycleState.PENDING
            or state.phase.value != "relevance"
        ),
        "detail": journal.get("detail"),
        "reconciled": True,
    }


def _reconcile_completed_round(
    client,
    root: Path,
    selected_ids: list[int],
    *,
    expected_cycle_id: str,
    expected_cycle_round: int,
    expected_authorization_id: str | None = None,
    preauthorized_new_post_ids: tuple[int, ...] = (),
    historical_out_of_budget: bool = False,
    lock_ttl: int = 900,
) -> CycleRoundResult | None:
    """Reconcile each authorized post without replaying any write."""
    reader = ProductionCandidateReader(client, root)
    contexts = dict(reader.snapshot(page_size=max(10, len(selected_ids))))
    load_errors = {
        int(item["post_id"]): item
        for item in reader.load_errors
        if isinstance(item, Mapping) and item.get("post_id") is not None
    }
    details: list[dict[str, Any]] = []
    executed_ids: list[int] = []
    unresolved: list[dict[str, Any]] = []
    has_journal_evidence = False
    journal_dir = Path(root) / "work" / "v2-journal"

    for post_id in selected_ids:
        context = contexts.get(int(post_id))
        if context is None and int(post_id) in load_errors:
            unresolved.append({
                "post_id": int(post_id),
                "reason": "candidate_context_invalid",
                "load_error": load_errors[int(post_id)],
            })
            continue
        if context is None:
            try:
                post = client.get_post(int(post_id))
                if isinstance(post, dict):
                    context = reader.context_loader.load(post)
                    context["v2_state"] = reader._recovered_state(
                        int(post_id), reader.state_store.load(int(post_id)), context
                    )
            except Exception:
                context = None
        state = context.get("v2_state") if context else None
        journal_path = journal_dir / f"{int(post_id)}.json"
        if not journal_path.is_file():
            no_write = _post_no_write_evidence(
                client,
                root,
                int(post_id),
                cycle_id=expected_cycle_id,
                round_number=expected_cycle_round,
                authorization_id=expected_authorization_id,
            )
            if no_write is not None:
                details.append({
                    "post_id": int(post_id),
                    "initial_state": "pending",
                    "outcome": "not_executed",
                    "readback": True,
                    "wordpress_state_readback": True,
                    "write_started": False,
                    "transaction_readback": False,
                    "write_readback_confirmed": False,
                    "progress": False,
                    "reconciled": True,
                    "no_write_evidence": no_write,
                })
            else:
                unresolved.append({"post_id": int(post_id), "reason": "missing_evidence"})
            continue

        has_journal_evidence = True
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            unresolved.append({"post_id": int(post_id), "reason": "journal_unreadable"})
            continue
        correlation = _journal_correlation(
            journal,
            expected_cycle_id=expected_cycle_id,
            expected_cycle_round=expected_cycle_round,
            expected_authorization_id=expected_authorization_id,
        )
        if correlation == "uncertain":
            historical = _historical_journal_evidence(
                root,
                int(post_id),
                journal,
                authorized_at=_round_authorized_at(
                    root,
                    expected_cycle_id,
                    expected_cycle_round,
                    authorization_id=expected_authorization_id,
                ),
            )
            if historical is None:
                # A legacy journal may not contain any usable identity at all.
                # It is safe to close the current authorization as not executed
                # only when the current WordPress state and registry provide a
                # complete, temporally scoped proof that this authorization had
                # no effects.  This deliberately does not try to prove what the
                # old journal did; it only prevents replay of the current round.
                if journal.get("status") in {
                    "running", "validated", "interrupted_pre_writer", "failed_pre_writer",
                }:
                    unresolved.append({"post_id": int(post_id), "reason": "journal_uncorrelated"})
                    continue
                no_write = _post_no_write_evidence(
                    client,
                    root,
                    int(post_id),
                    cycle_id=expected_cycle_id,
                    round_number=expected_cycle_round,
                    authorization_id=expected_authorization_id,
                )
                if no_write is None:
                    unresolved.append({"post_id": int(post_id), "reason": "journal_uncorrelated"})
                    continue
                details.append({
                    "post_id": int(post_id),
                    "initial_state": "pending",
                    "outcome": "not_executed",
                    "readback": True,
                    "wordpress_state_readback": True,
                    "write_started": False,
                    "transaction_readback": False,
                    "write_readback_confirmed": False,
                    "progress": False,
                    "reconciled": True,
                    "journal_identity_uncertain": True,
                    "no_write_evidence": no_write,
                })
                continue
            no_write = _post_no_write_evidence(
                client,
                root,
                int(post_id),
                cycle_id=expected_cycle_id,
                round_number=expected_cycle_round,
                authorization_id=expected_authorization_id,
            )
            if no_write is None:
                unresolved.append({
                    "post_id": int(post_id),
                    "reason": "historical_effect_uncertain",
                    "historical_journal_evidence": historical,
                    "registry_evidence": _registry_diagnosis_for_post(
                        root,
                        int(post_id),
                        cycle_id=expected_cycle_id,
                        round_number=expected_cycle_round,
                        authorization_id=expected_authorization_id,
                    ),
                })
                continue
            details.append({
                "post_id": int(post_id),
                "initial_state": "pending",
                "outcome": "not_executed",
                "readback": True,
                "wordpress_state_readback": True,
                "write_started": False,
                "transaction_readback": False,
                "write_readback_confirmed": False,
                "progress": False,
                "reconciled": True,
                "historical_journal": True,
                "historical_journal_evidence": historical,
                "no_write_evidence": no_write,
            })
            continue
        if correlation == "historical":
            no_write = _post_no_write_evidence(
                client,
                root,
                int(post_id),
                cycle_id=expected_cycle_id,
                round_number=expected_cycle_round,
                authorization_id=expected_authorization_id,
            )
            if no_write is not None:
                details.append({
                    "post_id": int(post_id),
                    "initial_state": "pending",
                    "outcome": "not_executed",
                    "readback": True,
                    "wordpress_state_readback": True,
                    "write_started": False,
                    "transaction_readback": False,
                    "write_readback_confirmed": False,
                    "progress": False,
                    "reconciled": True,
                    "historical_journal": True,
                    "no_write_evidence": no_write,
                })
            else:
                unresolved.append({
                    "post_id": int(post_id),
                    "reason": "historical_effect_uncertain",
                    "registry_evidence": _registry_diagnosis_for_post(
                        root,
                        int(post_id),
                        cycle_id=expected_cycle_id,
                        round_number=expected_cycle_round,
                        authorization_id=expected_authorization_id,
                    ),
                })
            continue
        if journal.get("status") in {"running", "validated"} and (
            journal.get("writer_started") is False
        ):
            media_evidence = _media_effect_evidence(root, int(post_id), journal)
            media_resume = None
            recovery = None
            if media_evidence.get("evidence_status") == "acquisition_checkpoint_correlated":
                handles, locked_post_id, lock_error = _reserve_post_lock_batch(
                    root, [int(post_id)], lock_ttl=lock_ttl
                )
                if locked_post_id is not None:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        locked=True,
                        reconciliation_blocking_info={
                            "reason": "post_lock_busy",
                            "locked_post_id": locked_post_id,
                            "lock_error": lock_error,
                        },
                    )
                try:
                    media_resume = _verify_acquisition_checkpoint_for_resume(
                        client, root, int(post_id), journal, context or {}
                    )
                    if media_resume is not None:
                        handle = handles[int(post_id)]
                        recovery = recover_interrupted_journal(
                            root,
                            int(post_id),
                            apply=True,
                            lock_held=True,
                            lock_handle=handle,
                            expected_identity={
                                "run_id": str(journal.get("run_id") or ""),
                                "cycle_id": str(journal.get("cycle_id") or ""),
                                "cycle_round": str(journal.get("cycle_round") or ""),
                                "authorization_id": str(journal.get("authorization_id") or ""),
                            },
                            media_checkpoint_resume=media_resume,
                        )
                finally:
                    _release_post_lock_batch(handles)
                if media_resume is None:
                    unresolved.append({
                        "post_id": int(post_id),
                        "reason": "media_checkpoint_readback_unverified",
                        "recovery_classification": "MEDIA_EFFECTS_PRE_WRITER",
                        "media_effect_evidence": media_evidence,
                    })
                    continue
                if recovery is None or recovery.get("locked"):
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        locked=True,
                        reconciliation_blocking_info={
                            "reason": str((recovery or {}).get("reason") or "post_lock_lost"),
                            "locked_post_id": int(post_id),
                            "lock_error": str((recovery or {}).get("error") or ""),
                        },
                    )
                if not recovery.get("recovered"):
                    unresolved.append({
                        "post_id": int(post_id),
                        "reason": "journal_not_recoverable",
                        "recovery": recovery,
                    })
                    continue
            elif media_evidence.get("evidence_status") != "no_effects_detected":
                unresolved.append({
                    "post_id": int(post_id),
                    "reason": "media_effects_pre_writer",
                    "recovery_classification": "MEDIA_EFFECTS_PRE_WRITER",
                    "media_effect_evidence": media_evidence,
                })
                continue
            else:
                recovery = recover_interrupted_journal(
                    root, int(post_id), apply=True, lock_ttl=lock_ttl
                )
                if recovery.get("locked"):
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        locked=True,
                        reconciliation_blocking_info={
                            "reason": str(recovery.get("reason") or "post_lock_unavailable"),
                            "locked_post_id": int(post_id),
                            "lock_error": str(recovery.get("error") or ""),
                        },
                    )
                if not recovery.get("recovered"):
                    unresolved.append({
                        "post_id": int(post_id),
                        "reason": "journal_not_recoverable",
                        "recovery": recovery,
                    })
                    continue
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            wp_post = context.get("post") if isinstance(context, Mapping) else None
            detail = _reconciled_detail(
                int(post_id), journal, state,
                wordpress_status=str(wp_post.get("status") or "")
                if isinstance(wp_post, Mapping) else "",
            )
            if detail is None:
                unresolved.append({
                    "post_id": int(post_id),
                    "reason": "state_readback_invalid",
                })
                continue
            detail.update({
                "outcome": "retry",
                "ready_verified": False,
                "progress": True,
                "write_replayed": False,
                "recovery_status": "interrupted_pre_writer",
                "recovery_classification": (
                    "ACCEPTED_MEDIA_CHECKPOINT_RESUMABLE"
                    if media_resume is not None
                    else "INTERRUPTED_PRE_WRITER"
                ),
                "failure_class": "process_interrupted",
            })
            if media_resume is not None:
                detail.update({
                    "accepted_media_ids": list(media_resume["wordpress_readback_media_ids"]),
                    "media_application": "not_attempted",
                })
            details.append(detail)
            executed_ids.append(int(post_id))
            continue
        if journal.get("status") in {"interrupted_pre_writer", "failed_pre_writer"} and (
            journal.get("resumable") is True
            and journal.get("writer_started") is False
            and journal.get("readback") is not True
        ):
            media_evidence = _media_effect_evidence(root, int(post_id), journal)
            media_resume = None
            if media_evidence.get("evidence_status") == "acquisition_checkpoint_correlated":
                handles, locked_post_id, lock_error = _reserve_post_lock_batch(
                    root, [int(post_id)], lock_ttl=lock_ttl
                )
                if locked_post_id is not None:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        locked=True,
                        reconciliation_blocking_info={
                            "reason": "post_lock_busy",
                            "locked_post_id": locked_post_id,
                            "lock_error": lock_error,
                        },
                    )
                try:
                    media_resume = _verify_acquisition_checkpoint_for_resume(
                        client, root, int(post_id), journal, context or {}
                    )
                finally:
                    _release_post_lock_batch(handles)
                if media_resume is None:
                    unresolved.append({
                        "post_id": int(post_id),
                        "reason": "media_checkpoint_readback_unverified",
                        "recovery_classification": "MEDIA_EFFECTS_PRE_WRITER",
                        "media_effect_evidence": media_evidence,
                    })
                    continue
            elif media_evidence.get("evidence_status") != "no_effects_detected":
                unresolved.append({
                    "post_id": int(post_id),
                    "reason": "media_effects_pre_writer",
                    "recovery_classification": "MEDIA_EFFECTS_PRE_WRITER",
                    "media_effect_evidence": media_evidence,
                })
                continue
            wp_post = context.get("post") if isinstance(context, Mapping) else None
            detail = _reconciled_detail(
                int(post_id), journal, state,
                wordpress_status=str(wp_post.get("status") or "")
                if isinstance(wp_post, Mapping) else "",
            )
            if detail is None:
                unresolved.append({"post_id": int(post_id), "reason": "state_readback_invalid"})
                continue
            detail.update({
                "outcome": "retry",
                "ready_verified": False,
                "progress": True,
                "reconciled": True,
                "write_replayed": False,
                "recovery_status": str(journal.get("status")),
                "failure_class": str(journal.get("failure_class") or "process_interrupted"),
            })
            if media_resume is not None:
                detail.update({
                    "recovery_classification": "ACCEPTED_MEDIA_CHECKPOINT_RESUMABLE",
                    "accepted_media_ids": list(media_resume["wordpress_readback_media_ids"]),
                    "media_application": "not_attempted",
                })
            details.append(detail)
            executed_ids.append(int(post_id))
            continue
        if journal.get("status") != "committed" or journal.get("readback") is not True:
            unresolved.append({
                "post_id": int(post_id),
                "reason": "journal_not_committed",
                "journal_status": journal.get("status"),
            })
            continue
        wp_post = context.get("post") if isinstance(context, Mapping) else None
        detail = _reconciled_detail(
            int(post_id), journal, state,
            wordpress_status=str(wp_post.get("status") or "")
            if isinstance(wp_post, Mapping) else "",
        )
        if detail is None:
            unresolved.append({"post_id": int(post_id), "reason": "state_readback_invalid"})
            continue
        details.append(detail)
        executed_ids.append(int(post_id))

    if unresolved:
        return CycleRoundResult(
            preview_selected_ids=tuple(selected_ids),
            executed_ids=tuple(executed_ids),
            details=tuple(details),
            preauthorized_new_post_ids=tuple(preauthorized_new_post_ids),
            reconciliation_blocked=True,
            reconciliation_blocking_info={
                "authorization_status": "partially_reconciled",
                "write_replayed": False,
                "unresolved_posts": unresolved,
                "reconciled_post_ids": [int(detail["post_id"]) for detail in details],
            },
        )
    if not has_journal_evidence:
        return None
    if historical_out_of_budget and all(detail.get("outcome") != "not_executed" for detail in details):
        return CycleRoundResult(
            preview_selected_ids=tuple(selected_ids),
            executed_ids=tuple(selected_ids),
            details=tuple(details),
            preauthorized_new_post_ids=tuple(preauthorized_new_post_ids),
            historical_reconciliation=True,
            historical_reconciliation_info={
                "reason": "unique_post_budget_violation",
                "authorization_status": "invalid_historical_execution",
                "write_replayed": False,
            },
        )
    return CycleRoundResult(
        preview_selected_ids=tuple(selected_ids),
        executed_ids=tuple(executed_ids),
        details=tuple(details),
        preauthorized_new_post_ids=tuple(preauthorized_new_post_ids),
        reconciled_without_replay=True,
        reconciled_execution=bool(executed_ids),
        reconciliation_info={
            "authorization_status": "fully_reconciled",
            "write_replayed": False,
            "reconciled_post_ids": [int(detail["post_id"]) for detail in details],
            "counted_post_ids": [int(post_id) for post_id in executed_ids],
            "transaction_readback_post_ids": [
                int(detail["post_id"])
                for detail in details
                if detail.get("transaction_readback") is True
            ],
            "state_readback_only_post_ids": [
                int(detail["post_id"])
                for detail in details
                if detail.get("wordpress_state_readback") is True
                and detail.get("transaction_readback") is not True
            ],
            "not_executed_post_ids": [
                int(detail["post_id"])
                for detail in details
                if detail.get("outcome") == "not_executed"
            ],
        },
    )


def _cycle_config_from_config(config) -> CycleConfig:
    return CycleConfig(
        ready_target=int(getattr(config, "v2_cycle_ready_target", 5)),
        new_batch_size=int(getattr(config, "v2_cycle_new_batch_size", 5)),
        max_unique_posts=int(getattr(config, "v2_cycle_max_unique_posts", 25)),
        max_lock_reselections=int(getattr(config, "v2_cycle_max_lock_reselections", 100)),
        max_total_attempts=int(getattr(config, "v2_cycle_max_total_attempts", 50)),
        max_attempts_per_post_per_cycle=int(
            getattr(config, "v2_cycle_max_attempts_per_post", 2)
        ),
        max_stagnant_rounds=int(getattr(config, "v2_cycle_max_stagnant_rounds", 3)),
        max_drain_rounds=int(getattr(config, "v2_cycle_max_drain_rounds", 3)),
        max_duration_seconds=float(
            getattr(config, "v2_cycle_max_duration_seconds", 3600.0)
        ),
    )


def _project_resolved_round_without_replay(
    client,
    root: Path,
    state: CycleState,
    authorization_id: str,
    selected_ids: list[int],
    recovery: Mapping[str, Any],
    *,
    lock_ttl: int,
    preauthorized_new_post_ids: Iterable[int] = (),
) -> tuple[CycleRoundResult | None, dict[str, Any] | None]:
    """Revalidate and project an already-classified round while post locks are held."""
    handles, locked_post_id, lock_error = _reserve_post_lock_batch(
        root, selected_ids, lock_ttl=lock_ttl
    )
    if locked_post_id is not None:
        return None, {
            "reason": "post_lock_busy_during_round_projection",
            "locked_post_id": int(locked_post_id),
            "lock_error": lock_error,
        }
    try:
        from .transaction_admin import (
            _hash_value,
            _journal_matches_authorized_round,
            _round_post_evidence,
            _wp_state,
        )

        evidence_rows = recovery.get("evidence")
        if not isinstance(evidence_rows, list):
            raise ValueError("classified round evidence is missing")
        evidence_ids = [int(row["post_id"]) for row in evidence_rows if isinstance(row, Mapping)]
        if len(evidence_ids) != len(evidence_rows) or sorted(evidence_ids) != sorted(selected_ids):
            raise ValueError("classified round evidence does not match the authorized selection")

        pending_round = int((state.pending_round or {}).get("round_number") or 0)
        if pending_round < 1:
            raise ValueError("pending round identity is invalid")
        details: list[dict[str, Any]] = []
        executed_ids: list[int] = []
        for evidence in evidence_rows:
            post_id = int(evidence["post_id"])
            classification = str(evidence.get("classification") or "")
            fresh = _round_post_evidence(
                root,
                client,
                post_id=post_id,
                cycle_id=state.cycle_id,
                authorization_id=authorization_id,
                pending_round=pending_round,
                capture_media_artifacts=False,
            )
            if fresh != evidence:
                raise ValueError(f"evidence changed while reconciling post {post_id}")

            if classification == "NOT_EXECUTED":
                no_write = evidence.get("no_write_evidence")
                if not isinstance(no_write, Mapping) or no_write.get("proof_of_absence") is not True:
                    raise ValueError(f"post {post_id} lacks complete no-write proof")
                details.append({
                    "post_id": post_id,
                    "initial_state": "pending",
                    "outcome": "not_executed",
                    "readback": True,
                    "wordpress_state_readback": True,
                    "write_started": False,
                    "transaction_readback": False,
                    "write_readback_confirmed": False,
                    "progress": False,
                    "reconciled": True,
                    "recovery_classification": classification,
                    "no_write_evidence": dict(no_write),
                    "write_replayed": False,
                })
                continue

            if classification not in {"COMMITTED_NO_REPLAY", "PRE_WRITER_RECOVERABLE"}:
                raise ValueError(f"post {post_id} is not safely reconcilable")
            journal_info = evidence.get("journal")
            if not isinstance(journal_info, Mapping):
                raise ValueError(f"post {post_id} journal evidence is missing")
            journal_path = root / "work" / "v2-journal" / f"{post_id}.json"
            journal_bytes = journal_path.read_bytes()
            if hashlib.sha256(journal_bytes).hexdigest() != journal_info.get("sha256"):
                raise ValueError(f"post {post_id} journal changed during reconciliation")
            journal = json.loads(journal_bytes.decode("utf-8"))
            if not isinstance(journal, dict) or not _journal_matches_authorized_round(
                journal,
                post_id=post_id,
                cycle_id=state.cycle_id,
                authorization_id=authorization_id,
                pending_round=pending_round,
            ):
                raise ValueError(f"post {post_id} journal identity changed")
            post = client.get_post(post_id)
            if not isinstance(post, dict) or int(post.get("id") or 0) != post_id:
                raise ValueError(f"post {post_id} WordPress readback identity changed")
            journal_state = journal.get("state")
            current_state = _wp_state(post)
            wordpress_evidence = evidence.get("wordpress")
            if (
                not isinstance(journal_state, Mapping)
                or current_state != dict(journal_state)
                or not isinstance(wordpress_evidence, Mapping)
                or _hash_value(dict(journal_state)) != wordpress_evidence.get("work_state_sha256")
            ):
                raise ValueError(f"post {post_id} WordPress state diverged from journal")
            work_state = WorkState.from_dict(dict(journal_state))
            detail = _reconciled_detail(
                post_id,
                journal,
                work_state,
                wordpress_status=str(post.get("status") or ""),
            )
            if detail is None:
                raise ValueError(f"post {post_id} lifecycle state is unsupported")
            if classification == "COMMITTED_NO_REPLAY" and (
                journal.get("status") != "committed" or journal.get("readback") is not True
            ):
                raise ValueError(f"post {post_id} lacks committed transactional readback")
            if classification == "PRE_WRITER_RECOVERABLE" and not (
                journal.get("status") in {"interrupted_pre_writer", "failed_pre_writer"}
                and journal.get("writer_started") is False
                and journal.get("resumable") is True
                and journal.get("readback") is not True
            ):
                raise ValueError(f"post {post_id} pre-writer proof changed")
            detail.update({"recovery_classification": classification, "write_replayed": False})
            details.append(detail)
            executed_ids.append(post_id)

        return CycleRoundResult(
            preview_selected_ids=tuple(selected_ids),
            executed_ids=tuple(executed_ids),
            details=tuple(details),
            reconciled_without_replay=True,
            reconciled_execution=bool(executed_ids),
            preauthorized_new_post_ids=tuple(int(value) for value in preauthorized_new_post_ids),
            reconciliation_info={
                "authorization_status": "fully_reconciled_without_isolation",
                "round_classifications": recovery.get("round_classifications"),
                "reconciled_post_ids": [int(row["post_id"]) for row in details],
                "not_executed_post_ids": [
                    int(row["post_id"]) for row in details
                    if row.get("recovery_classification") == "NOT_EXECUTED"
                ],
                "write_replayed": False,
            },
        ), None
    except Exception as exc:
        return None, {
            "reason": "resolved_round_projection_failed",
            "error_class": type(exc).__name__,
        }
    finally:
        _release_post_lock_batch(handles)


def run_v2_cycle(
    client,
    config,
    root: Path,
    *,
    cycle_config: CycleConfig | None = None,
    fresh: bool = False,
) -> CycleReport | dict[str, Any]:
    """Run or resume one production V2 cycle under the global V2 lock."""
    root = Path(root)
    lock = RunSessionLock(root / "work" / "v2-run.lock")
    if not lock.acquire():
        try:
            from ..observability import append_telemetry

            append_telemetry(
                root,
                "v2_cycle_skipped_locked",
                status="skipped",
                stop_reason="skipped_locked",
                reason="v2_run_lock_busy",
            )
        except Exception:
            pass
        return {
            "selected": 0,
            "locked": True,
            "status": "skipped",
            "stop_reason": "skipped_locked",
            "reason": "v2_run_lock_busy",
        }

    store = CycleStateStore(root)

    def checkpoint(current: CycleState, event: str, fields: dict[str, Any]) -> None:
        if event == "round_completed":
            store.complete_round(current, report=fields.get("report") or {})
            return
        if event == "round_authorization_invalidated":
            report = fields.get("report") or {}
            store.invalidate_round_authorization(
                current,
                reason=str(report.get("reason") or "invalid_authorization"),
                selected_ids=[int(value) for value in report.get("preview_selected_ids", ())],
                evidence=report.get("evidence") or {},
            )
            return
        if event == "round_reconciled_out_of_budget":
            store.reconcile_historical_round(
                current,
                report=fields.get("report") or {},
            )
            return
        if event == "round_reconciled":
            store.reconcile_round(current, report=fields.get("report") or {})
            return
        if event == "cycle_finished":
            stop_reason = str(fields.get("stop_reason") or "")
            current.stop_reason = stop_reason
            # Unsafe executor/authorization failures remain resumable. Normal
            # budget/drainage stops are completed cycles and start fresh next
            # time, while the pending round is retained for a retry.
            resumable = {
                "executor_error",
                "selection_mismatch",
                "incomplete_round",
                "duplicate_selection",
                "attempt_budget_violation",
                "unique_post_budget_violation",
                "recovery_uncertain",
                "skipped_locked",
            }
            if stop_reason in resumable or (
                stop_reason == "duration_limit" and current.pending_round is not None
            ):
                current.status = "running"
                current.active_started_at = None
                store.save(current, event="cycle_paused", stop_reason=stop_reason)
            else:
                store.finish(current, status="completed", stop_reason=stop_reason)
            return
        store.save(current, event=event, **fields)

    def auto_isolate_blocked_round(
        result: CycleRoundResult,
        selected_ids: list[int] | tuple[int, ...],
        authorization_id: str | None,
    ) -> CycleRoundResult:
        if not result.reconciliation_blocked or result.locked or not authorization_id:
            return result
        ids = [int(value) for value in selected_ids]
        handles, locked_post_id, lock_error = _reserve_post_lock_batch(
            root,
            ids,
            lock_ttl=int(getattr(config, "lock_ttl", 900)),
        )
        if locked_post_id is not None:
            return replace(
                result,
                locked=True,
                reconciliation_blocking_info={
                    **dict(result.reconciliation_blocking_info or {}),
                    "automatic_isolation": {
                        "status": "blocked",
                        "reason": "post_lock_busy",
                        "locked_post_id": int(locked_post_id),
                        "lock_error": lock_error,
                        "wordpress_writes": 0,
                    },
                },
            )
        try:
            from .cycle_recovery_v2 import auto_recover_blocked_cycle

            recovery = auto_recover_blocked_cycle(
                root,
                client,
                cycle_id=state.cycle_id,
                authorization_id=str(authorization_id),
                pending_round=int(state.pending_round.get("round_number") or 0),
                selected_ids=ids,
                session_lock=lock,
                post_lock_handles=handles,
            )
        except Exception as exc:
            recovery = {
                "status": "blocked",
                "reason": "automatic_recovery_failed",
                "error_class": type(exc).__name__,
                "wordpress_writes": 0,
            }
        finally:
            _release_post_lock_batch(handles)
        if recovery.get("status") == "reconciled":
            projected, projection_error = _project_resolved_round_without_replay(
                client,
                root,
                state,
                str(authorization_id),
                ids,
                recovery,
                lock_ttl=int(getattr(config, "lock_ttl", 900)),
                preauthorized_new_post_ids=result.preauthorized_new_post_ids,
            )
            if projected is not None:
                return projected
            else:
                recovery = {
                    "status": "blocked",
                    **(projection_error or {"reason": "resolved_round_projection_failed"}),
                    "wordpress_writes": 0,
                    "registry_writes": 0,
                    "replay": False,
                }
        if recovery.get("status") in {"applied", "already_applied"}:
            return CycleRoundResult(
                preview_selected_ids=tuple(ids),
                cycle_transitioned=True,
                cycle_transition_info=recovery,
            )
        return replace(
            result,
            reconciliation_blocking_info={
                **dict(result.reconciliation_blocking_info or {}),
                "automatic_isolation": recovery,
            },
        )

    def execute_round(request: CycleRoundRequest) -> CycleRoundResult:
        pending = state.pending_round if isinstance(state.pending_round, dict) else None
        if pending and int(pending.get("round_number", -1)) != request.round_number:
            return CycleRoundResult(
                reconciliation_blocked=True,
                reconciliation_blocking_info={
                    "authorization_status": "pending_round_number_mismatch",
                    "pending_round": pending.get("round_number"),
                    "requested_round": request.round_number,
                    "write_replayed": False,
                },
            )
        pending_ids = (
            [int(value) for value in pending.get("preview_selected_ids")]
            if pending
            and isinstance(pending.get("preview_selected_ids"), list)
            else None
        )
        authorized_pending = pending_ids is not None
        preauthorization_pending = bool(
            pending is not None and pending.get("preview_selected_ids") is None
        )
        authorization_id = None
        if authorized_pending:
            try:
                authorization_id = store.ensure_round_authorization_id(state)
            except RuntimeError as exc:
                return CycleRoundResult(
                    preview_selected_ids=tuple(pending_ids or ()),
                    reconciliation_blocked=True,
                    reconciliation_blocking_info={
                        "authorization_status": "round_authorization_journal_mismatch",
                        "error": str(exc)[:240],
                        "write_replayed": False,
                    },
                )
        elif preauthorization_pending:
            try:
                store.validate_pre_authorization(state)
                store.archive_pre_authorization(state)
            except Exception as exc:
                return CycleRoundResult(
                    reconciliation_blocked=True,
                    reconciliation_blocking_info={
                        "authorization_status": "preauthorization_recovery_evidence_invalid",
                        "error": str(exc)[:240],
                        "error_class": type(exc).__name__,
                        "write_replayed": False,
                    },
                )
        authorization_request = (
            pending.get("request")
            if (authorized_pending or preauthorization_pending)
            and pending
            and isinstance(pending.get("request"), dict)
            else {}
        )
        authorized_seen_ids = [
            int(value)
            for value in authorization_request.get("seen_post_ids", request.seen_post_ids)
        ]
        authorized_max_new_posts = int(
            authorization_request.get("max_new_posts", request.max_new_posts)
        )
        authorized_batch_size = int(
            authorization_request.get("batch_size", request.batch_size)
        )
        authorized_excluded_ids = authorization_request.get(
            "excluded_post_ids", request.excluded_post_ids
        )
        pending_request_exists = authorized_pending or preauthorization_pending
        executor_limit = authorized_batch_size if pending_request_exists else request.batch_size
        executor_retry_ids = (
            tuple(authorized_seen_ids)
            if pending_request_exists
            else request.seen_post_ids
        )
        executor_excluded_ids = (
            authorized_excluded_ids
            if pending_request_exists
            else request.excluded_post_ids
        )
        executor_max_new_posts = (
            authorized_max_new_posts
            if pending_request_exists
            else request.max_new_posts
        )
        if pending_ids is not None:
            preview = run_v2(
                client,
                config,
                root,
                limit=executor_limit,
                preview=True,
                expected_selected_ids=pending_ids,
                retry_post_ids=executor_retry_ids,
                excluded_post_ids=executor_excluded_ids,
                max_new_posts=executor_max_new_posts,
                lock_held=True,
                cycle_id=state.cycle_id,
                cycle_round=request.round_number,
                authorization_id=authorization_id,
                deadline=request.deadline,
                return_candidate_snapshot=True,
            )
            if preview.get("budget_violation"):
                return CycleRoundResult(
                    budget_violation=str(preview["budget_violation"]),
                )
            if preview.get("selection_mismatch"):
                budget_violation = _selection_budget_violation(
                    pending_ids,
                    seen_post_ids=authorized_seen_ids,
                    max_new_posts=authorized_max_new_posts,
                    batch_size=authorized_batch_size,
                    excluded_post_ids=authorized_excluded_ids,
                )
                reconciled = _reconcile_completed_round(
                    client,
                    root,
                    pending_ids,
                    expected_cycle_id=state.cycle_id,
                    expected_cycle_round=request.round_number,
                    expected_authorization_id=authorization_id,
                    preauthorized_new_post_ids=(
                        ()
                        if budget_violation == "unique_post_budget_violation"
                        else tuple(
                            int(post_id)
                            for post_id in set(pending_ids) - set(authorized_seen_ids)
                        )
                    ),
                    historical_out_of_budget=(
                        budget_violation == "unique_post_budget_violation"
                    ),
                    lock_ttl=int(getattr(config, "lock_ttl", 900)),
                )
                if reconciled is not None:
                    return auto_isolate_blocked_round(
                        reconciled, pending_ids, authorization_id
                    )
                if budget_violation:
                    evidence = _confirm_round_has_no_write(
                        client,
                        root,
                        pending_ids,
                        cycle_id=state.cycle_id,
                        round_number=request.round_number,
                        authorization_id=authorization_id,
                        selection_evidence=_selection_mismatch_evidence(pending_ids, preview),
                    )
                    if evidence is not None:
                        return CycleRoundResult(
                            preview_selected_ids=tuple(pending_ids),
                            authorization_invalidated=True,
                            authorization_invalidation={
                                "reason": budget_violation,
                                "evidence": evidence,
                            },
                        )
                    return CycleRoundResult(
                        preview_selected_ids=tuple(pending_ids),
                        budget_violation=budget_violation,
                    )
                evidence = _confirm_round_has_no_write(
                    client,
                    root,
                    pending_ids,
                    cycle_id=state.cycle_id,
                    round_number=request.round_number,
                    authorization_id=authorization_id,
                    selection_evidence=_selection_mismatch_evidence(pending_ids, preview),
                )
                if evidence is not None:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(pending_ids),
                        authorization_invalidated=True,
                        authorization_invalidation={
                            "reason": "selection_mismatch",
                            "evidence": evidence,
                        },
                    )
                return CycleRoundResult(
                    preview_selected_ids=tuple(pending_ids),
                    selection_mismatch=True,
                )
            selected_ids = [int(value) for value in preview.get("queue", {}).get("selected_ids", ())]
        else:
            if not preauthorization_pending:
                store.start_round(
                    state,
                    round_number=request.round_number,
                    request=_request_dict(request),
                )
            preview = run_v2(
                client,
                config,
                root,
                limit=executor_limit,
                preview=True,
                retry_post_ids=executor_retry_ids,
                excluded_post_ids=executor_excluded_ids,
                max_new_posts=executor_max_new_posts,
                lock_held=True,
                cycle_id=state.cycle_id,
                cycle_round=request.round_number,
                authorization_id=None,
                deadline=request.deadline,
                return_candidate_snapshot=True,
            )
            if preview.get("budget_violation"):
                return CycleRoundResult(
                    budget_violation=str(preview["budget_violation"]),
                )
            selected_ids = [int(value) for value in preview.get("queue", {}).get("selected_ids", ())]
            store.record_round_preview(
                state,
                selected_ids,
                preview_sha256=hashlib.sha256(
                    json.dumps(preview, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest(),
            )
            if preview.get("selection_mismatch"):
                return CycleRoundResult(selection_mismatch=True)

        budget_violation = _selection_budget_violation(
            selected_ids,
            seen_post_ids=authorized_seen_ids,
            max_new_posts=authorized_max_new_posts,
            batch_size=authorized_batch_size,
            excluded_post_ids=authorized_excluded_ids,
        )
        if budget_violation:
            if authorized_pending and budget_violation == "unique_post_budget_violation":
                reconciled = _reconcile_completed_round(
                    client,
                    root,
                    selected_ids,
                    expected_cycle_id=state.cycle_id,
                    expected_cycle_round=request.round_number,
                    expected_authorization_id=authorization_id,
                    historical_out_of_budget=True,
                    lock_ttl=int(getattr(config, "lock_ttl", 900)),
                )
                if reconciled is not None:
                    return auto_isolate_blocked_round(
                        reconciled, selected_ids, authorization_id
                    )
                evidence = _confirm_round_has_no_write(
                    client,
                    root,
                    selected_ids,
                    cycle_id=state.cycle_id,
                    round_number=request.round_number,
                    authorization_id=authorization_id,
                    selection_evidence=_selection_mismatch_evidence(selected_ids, preview),
                )
                if evidence is not None:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        authorization_invalidated=True,
                        authorization_invalidation={
                            "reason": budget_violation,
                            "evidence": evidence,
                        },
                    )
            return CycleRoundResult(
                preview_selected_ids=tuple(selected_ids),
                budget_violation=budget_violation,
            )
        if authorized_pending:
            # A pending authorization is already an admitted write plan. If
            # its journals prove that the plan completed, reconcile it before
            # entering write mode so a resumed cron cannot replay WordPress
            # operations merely because the cycle checkpoint lagged behind.
            journal_dir = Path(root) / "work" / "v2-journal"
            if any(
                (journal_dir / f"{int(post_id)}.json").is_file()
                for post_id in pending_ids
            ):
                reconciled = _reconcile_completed_round(
                    client,
                    root,
                    pending_ids,
                    expected_cycle_id=state.cycle_id,
                    expected_cycle_round=request.round_number,
                    expected_authorization_id=authorization_id,
                    lock_ttl=int(getattr(config, "lock_ttl", 900)),
                )
                if reconciled is not None:
                    return auto_isolate_blocked_round(
                        reconciled, pending_ids, authorization_id
                    )

        reserved_post_locks: dict[int, Any] = {}
        round_excluded_post_ids = executor_excluded_ids
        lock_examined_ids: set[int] = set()
        locked_candidate_ids: list[int] = []
        if selected_ids:
            lock_ttl = int(getattr(config, "lock_ttl", 900))
            excluded_for_lock_retry = {
                int(value) for value in (executor_excluded_ids or ())
            }
            lock_reselection_count = 0
            while selected_ids:
                lock_examined_ids.update(int(value) for value in selected_ids)
                if request.deadline is not None and monotonic() >= request.deadline:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        budget_violation="duration_limit",
                    )
                handles, locked_post_id, lock_error = _reserve_post_lock_batch(
                    root, selected_ids, lock_ttl=lock_ttl
                )
                if locked_post_id is None:
                    reserved_post_locks = handles
                    if request.deadline is not None and monotonic() >= request.deadline:
                        _release_post_lock_batch(reserved_post_locks)
                        reserved_post_locks = {}
                        return CycleRoundResult(
                            preview_selected_ids=tuple(selected_ids),
                            budget_violation="duration_limit",
                        )
                    break
                if int(locked_post_id) not in locked_candidate_ids:
                    locked_candidate_ids.append(int(locked_post_id))
                if authorized_pending:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(pending_ids or selected_ids),
                        locked=True,
                        selection_stats={
                            "candidates_examined": len(lock_examined_ids),
                            "locked_candidates": len(locked_candidate_ids),
                            "locked_candidate_ids": list(locked_candidate_ids),
                            "selected_candidates": 0,
                            "processed_candidates": 0,
                        },
                        reconciliation_blocking_info={
                            "reason": "post_lock_busy",
                            "locked_post_id": locked_post_id,
                            "lock_error": lock_error,
                            "authorization_preserved": True,
                        },
                    )
                if locked_post_id in excluded_for_lock_retry:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        locked=True,
                        selection_stats={
                            "candidates_examined": len(lock_examined_ids),
                            "locked_candidates": len(locked_candidate_ids),
                            "locked_candidate_ids": list(locked_candidate_ids),
                            "selected_candidates": 0,
                            "processed_candidates": 0,
                        },
                        reconciliation_blocking_info={
                            "reason": "post_lock_reselection_exhausted",
                            "locked_post_id": locked_post_id,
                            "lock_error": lock_error,
                            "selection_stats": {
                                "candidates_examined": len(lock_examined_ids),
                                "locked_candidates": len(locked_candidate_ids),
                                "locked_candidate_ids": list(locked_candidate_ids),
                                "selected_candidates": 0,
                                "processed_candidates": 0,
                            },
                        },
                    )
                excluded_for_lock_retry.add(locked_post_id)
                round_excluded_post_ids = tuple(sorted(excluded_for_lock_retry))
                lock_reselection_count += 1
                if request.deadline is not None and monotonic() >= request.deadline:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        budget_violation="duration_limit",
                    )
                if lock_reselection_count > int(cycle_config.max_lock_reselections):
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        locked=True,
                        selection_stats={
                            "candidates_examined": len(lock_examined_ids),
                            "locked_candidates": len(locked_candidate_ids),
                            "locked_candidate_ids": list(locked_candidate_ids),
                            "selected_candidates": 0,
                            "processed_candidates": 0,
                        },
                        reconciliation_blocking_info={
                            "reason": "post_lock_scan_exhausted",
                            "locked_post_id": locked_post_id,
                            "lock_error": lock_error,
                            "lock_scan_limit": int(cycle_config.max_lock_reselections),
                            "selection_stats": {
                                "candidates_examined": len(lock_examined_ids),
                                "locked_candidates": len(locked_candidate_ids),
                                "locked_candidate_ids": list(locked_candidate_ids),
                                "selected_candidates": 0,
                                "processed_candidates": 0,
                            },
                        },
                    )
                preview = run_v2(
                    client,
                    config,
                    root,
                    limit=executor_limit,
                    preview=True,
                    retry_post_ids=executor_retry_ids,
                    excluded_post_ids=excluded_for_lock_retry,
                    max_new_posts=executor_max_new_posts,
                    lock_held=True,
                    cycle_id=state.cycle_id,
                    cycle_round=request.round_number,
                    authorization_id=authorization_id,
                    deadline=request.deadline,
                    candidate_snapshot=preview.get("_candidate_snapshot"),
                    return_candidate_snapshot=True,
                )
                if preview.get("budget_violation"):
                    return CycleRoundResult(
                        budget_violation=str(preview["budget_violation"]),
                    )
                if preview.get("selection_mismatch"):
                    return CycleRoundResult(selection_mismatch=True)
                selected_ids = [
                    int(value)
                    for value in preview.get("queue", {}).get("selected_ids", ())
                ]
                if not authorized_pending:
                    store.record_round_preview(
                        state,
                        selected_ids,
                        preview_sha256=hashlib.sha256(
                            json.dumps(preview, sort_keys=True, default=str).encode("utf-8")
                        ).hexdigest(),
                    )
                budget_violation = _selection_budget_violation(
                    selected_ids,
                    seen_post_ids=authorized_seen_ids,
                    max_new_posts=authorized_max_new_posts,
                    batch_size=authorized_batch_size,
                    excluded_post_ids=authorized_excluded_ids,
                )
                if budget_violation:
                    return CycleRoundResult(
                        preview_selected_ids=tuple(selected_ids),
                        budget_violation=budget_violation,
                    )
        if not authorized_pending:
            if not selected_ids:
                if preauthorization_pending:
                    store.close_empty_pre_authorization_round(state)
                return CycleRoundResult()
            pending_request = state.pending_round.get("request")
            if isinstance(pending_request, dict):
                pending_request["excluded_post_ids"] = sorted(
                    int(value) for value in (round_excluded_post_ids or ())
                )
            authorization_id = store.authorize_round(state, selected_ids)

        if not selected_ids:
            return CycleRoundResult()
        if request.deadline is not None and monotonic() >= request.deadline:
            return CycleRoundResult(
                preview_selected_ids=tuple(selected_ids),
                budget_violation="duration_limit",
            )
        if not authorization_id:
            return CycleRoundResult(
                preview_selected_ids=tuple(selected_ids),
                reconciliation_blocked=True,
                reconciliation_blocking_info={
                    "authorization_status": "authorization_identity_missing",
                    "write_replayed": False,
                },
            )
        try:
            result = run_v2(
                client,
                config,
                root,
                limit=executor_limit,
                preview=False,
                expected_selected_ids=selected_ids,
                retry_post_ids=executor_retry_ids,
                excluded_post_ids=round_excluded_post_ids,
                max_new_posts=executor_max_new_posts,
                lock_held=True,
                cycle_id=state.cycle_id,
                cycle_round=request.round_number,
                authorization_id=authorization_id,
                deadline=request.deadline,
                reserved_post_locks=reserved_post_locks,
            )
        finally:
            _release_post_lock_batch(reserved_post_locks)
        if result.get("journal_conflict"):
            blocked = CycleRoundResult(
                preview_selected_ids=tuple(selected_ids),
                reconciliation_blocked=True,
                reconciliation_blocking_info={
                    "authorization_status": "incomplete_journal",
                    "write_replayed": False,
                    "journal_conflicts": list(result.get("journal_conflicts") or []),
                },
                selection_stats={
                    "candidates_examined": len(lock_examined_ids),
                    "locked_candidates": len(locked_candidate_ids),
                    "locked_candidate_ids": list(locked_candidate_ids),
                    "selected_candidates": len(selected_ids),
                    "processed_candidates": 0,
                },
            )
            return auto_isolate_blocked_round(
                blocked, selected_ids, authorization_id
            )
        executed_ids = tuple(
            int(detail["post_id"])
            for detail in result.get("details", ())
            if isinstance(detail, dict) and detail.get("post_id") is not None
        )
        return CycleRoundResult(
            preview_selected_ids=tuple(selected_ids),
            executed_ids=executed_ids,
            details=tuple(
                detail for detail in result.get("details", ())
                if isinstance(detail, dict)
            ),
            locked=bool(result.get("locked")),
            reconciliation_blocking_info=(
                {
                    "reason": "post_lock_busy",
                    "locked_post_id": result.get("locked_post_id"),
                    "lock_error": result.get("lock_error"),
                }
                if result.get("locked")
                else None
            ),
            selection_mismatch=bool(result.get("selection_mismatch")),
            budget_violation=(
                str(result.get("budget_violation"))
                if result.get("budget_violation")
                else None
            ),
            preauthorized_new_post_ids=(
                tuple(
                    int(post_id)
                    for post_id in set(selected_ids) - set(authorized_seen_ids)
                )
                if authorized_pending
                else ()
            ),
            selection_stats={
                "candidates_examined": len(lock_examined_ids),
                "locked_candidates": len(locked_candidate_ids),
                "locked_candidate_ids": list(locked_candidate_ids),
                "selected_candidates": len(selected_ids),
                "processed_candidates": len(executed_ids),
            },
        )

    try:
        # No checkpoint read/create is allowed before the global lock. This
        # prevents two Hermes invocations from racing on state.json.
        from .cycle_recovery_v2 import resume_staged_cycle_recovery

        staged_recovery = resume_staged_cycle_recovery(
            root,
            session_lock=lock,
            client=client,
        )
        if staged_recovery is not None:
            recovered = staged_recovery.get("status") == "resumed"
            try:
                from ..observability import append_telemetry

                append_telemetry(
                    root,
                    "v2_cycle_recovery_transition_resumed"
                    if recovered
                    else "v2_cycle_recovery_transition_blocked",
                    status="recovered" if recovered else "blocked",
                    stop_reason=(
                        "recovery_transition_resumed"
                        if recovered
                        else "recovery_uncertain"
                    ),
                    recovery={
                        key: value
                        for key, value in staged_recovery.items()
                        if key != "status"
                    },
                )
            except Exception:
                pass
            return {
                "selected": 0,
                "status": "recovered" if recovered else "blocked",
                "stop_reason": (
                    "recovery_transition_resumed"
                    if recovered
                    else "recovery_uncertain"
                ),
                "recovery": staged_recovery,
                "wordpress_writes": 0,
                "replay": False,
            }
        existing = store.load()
        if existing is not None:
            try:
                if existing.pending_round is not None:
                    if existing.status != "running":
                        raise RuntimeError("non-running cycle contains a pending round")
                    pending_selection = existing.pending_round.get("preview_selected_ids")
                    if pending_selection is None:
                        store.validate_pre_authorization(existing)
                        store.archive_pre_authorization(existing)
                    elif isinstance(pending_selection, list):
                        store.validate_round_authorization(existing)
                    else:
                        raise RuntimeError("pending round selection has an invalid shape")
                else:
                    store.validate_no_unresolved_authorizations(existing)
            except Exception as exc:
                return {
                    "selected": 0,
                    "status": "blocked",
                    "stop_reason": "recovery_uncertain",
                    "reason": "cycle_checkpoint_journal_preflight_failed",
                    "error": str(exc)[:240],
                    "error_class": type(exc).__name__,
                    "checkpoint_transitioned": False,
                    "wordpress_writes": 0,
                    "registry_writes": 0,
                    "replay": False,
                }
        if existing and existing.status == "running":
            if fresh:
                raise ValueError("an interrupted V2 cycle exists; resume it or remove it explicitly")
            state = existing
            cycle_config = (
                CycleConfig(**{**CycleConfig().__dict__, **state.config})
                if state.config
                else (cycle_config or _cycle_config_from_config(config))
            )
        else:
            cycle_config = cycle_config or _cycle_config_from_config(config)
            state = store.create(cycle_config.__dict__)
        store.begin_run(state)
        report = run_cycle(
            execute_round,
            config=cycle_config,
            state=state,
            checkpoint=checkpoint,
        )
        report.status = state.status
        try:
            from ..observability import append_telemetry

            append_telemetry(
                root,
                (
                    "v2_cycle_skipped_locked"
                    if report.stop_reason == "skipped_locked"
                    else "v2_cycle_recovery_auto_isolated"
                    if report.stop_reason == "recovery_transition_applied"
                    else "v2_cycle"
                ),
                status=(
                    "skipped"
                    if report.stop_reason == "skipped_locked"
                    else "recovered"
                    if report.stop_reason == "recovery_transition_applied"
                    else "paused"
                    if state.status == "running"
                    else "completed"
                ),
                cycle_id=state.cycle_id,
                stop_reason=report.stop_reason,
                recovery_transition=(
                    report.round_reports[-1]
                    if report.stop_reason == "recovery_transition_applied"
                    and report.round_reports
                    else None
                ),
                ready=report.ready_count,
                unique_posts=report.unique_posts,
                attempts=report.attempts_total,
                rounds=report.rounds,
                phase=report.phase,
                drain_rounds=report.drain_rounds,
                elapsed_seconds=report.elapsed_seconds,
                ready_conversion_rate=report.ready_conversion_rate,
                attempts_per_ready=report.attempts_per_ready,
            )
        except Exception:
            pass
        return report
    finally:
        lock.release()


__all__ = ["run_v2_cycle"]
