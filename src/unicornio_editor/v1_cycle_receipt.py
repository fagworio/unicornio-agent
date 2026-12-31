"""Bounded V1 receipts: command facts, not inferred Hermes session exits."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .observability import run_context

V1_CYCLE_FINISH_REASONS = (
    "complete", "budget_exhausted", "deadline_reached", "provider_backoff",
    "global_failure", "work_remaining",
)
_STAGES = {
    "cards": "selection", "prepare-batch": "preparation",
    "editorial-generate-batch": "generation", "media-resolve-batch": "media",
    "apply-batch": "apply", "apply": "apply",
}
_ERRORS = {"budget", "timeout", "provider", "global", "error"}
_MAX_STAGES = 96
_MAX_ROWS = 100
_APPLIED = {"ready", "partial", "needs_rework", "skipped", "uncertain", "awaiting_human"}
_REFUSED = {"lock_blocked", "quarantined", "not_eligible", "blocked", "preflight_blocked"}
_DISPOSED = _APPLIED | _REFUSED | {"noop", "needs_retry"}
_STATUSES = _DISPOSED | {
    "prepared", "ok", "preflight_error", "budget_blocked", "integrity_blocked", "dry_run", "error", "deferred",
    "reservation_blocked", "session_budget_exhausted", "discovery_reported",
}
_POST_REASON_GROUPS = {
    "editorial_structure": {
        "insufficient_paragraph_slots", "insufficient_substantive_paragraphs",
        "multi_game_media_targets_unbound", "multi_game_media_slots_unavailable",
        "list_media_items_mismatch", "list_media_target_limit", "editorial_layout_retry",
        "editorial_layout_deferred", "layout_retry_deferred", "layout_deferred",
    },
    "editorial_content": {
        "editorial_needs_retry", "editorial_defaults_invalid", "html_cleanup_failed",
        "editorial_text_preflight_focus_keyword_mismatch", "editorial_text_preflight_editorial_dash",
        "editorial_text_preflight_generic_editorial_phrase", "editorial_text_preflight_descriptive_headings_missing",
        "editorial_text_preflight_list_text_structure_invalid", "list_text_structure_invalid",
        "partial_resume_text_review_required",
    },
    "media": {"retained_media_input_invalid"},
    "protection": {
        "v1_deferral_invalid", "invalid_v1_deferral", "partial_resume_subject_changed",
        "partial_resume_editorial_changed", "featured_inline_repair_source_changed",
        "post_lock_blocked", "epoch_protected_transaction", "duplicate_coverage_review",
    },
    "readback_integrity": {"ready_readback_mismatch"},
    "dependency": {"editorial_provider_retry", "post_unavailable"},
    "time_budget": {"apply_time_deferred", "prepare_session_capacity_deferred"},
    "continuation": {"blocked_disposition_requires_fresh_prepare", "blocked_disposition_requires_explicit_apply"},
}
_POST_REASONS = {
    code: group for group, codes in _POST_REASON_GROUPS.items() for code in codes
}
_COMMAND_FAILURES = {
    "batch_conflict", "session_budget_ledger", "selection_timeout",
    "wordpress", "editorial_provider", "workflow", "post_lock",
    "configuration", "filesystem", "invalid_data",
}
_COMMAND_CODES = {
    "batch_already_initialized", "session_budget_error", "ledger_corrupt",
    "ledger_lock_timeout", "ledger_lock_error", "ledger_read_error", "ledger_persistence_error",
    "cards_selection_timeout", "wordpress_error", "wordpress_timeout",
    "post_lock_blocked", "partial_resume_subject_changed", "partial_resume_editorial_changed",
    "request_input_invalid", "invalid_response", "retry_state_invalid", "batch_resume_required",
    "rate_limited", "batch_output_invalid", "batch_output_conflict", "configuration_error",
    "api_http_error", "timeout", "network_error", "editorial_schema_invalid",
}


_APPLY_PHASES = {
    "post_read", "editorial_preflight", "media_preflight", "media_candidate",
    "media_download", "inline_upload", "featured_and_composition",
    "featured_download", "featured_vision", "featured_upload",
    "legacy_inline_normalization", "checklist", "checklist_commit",
    "ready_commit", "resume_ready_commit",
}
_CHECKLIST_FAILURES = {
    "qualidade_texto", "estrutura_lista", "html_semantics", "imagens_no_corpo",
    "imagens_webp", "imagens_visao", "destaque_1280x720", "destaque_relevancia", "destaque_formato",
    "featured_inline_position",
}
_BUDGET_COUNTS = (
    "remaining_posts", "max_posts_touched", "posts_touched_count", "posts_reserved_capacity_count",
    "target_ready", "ready", "context_bytes_used", "context_bytes_budget",
)
_SELECTION_COUNTS = (
    "cards_selection_elapsed_ms", "cards_selection_filter_elapsed_ms",
    "cards_selection_pages_scanned", "cards_selection_candidates",
    "cards_selection_details_fetched", "cards_selection_featured_lookups",
)
_CARD_STATES = {"new", "blocked", "partial", "uncertain", "awaiting_human", "ready"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


_MANUAL_CYCLE_ENV = "UNICORNIO_V1_MANUAL_CYCLE_ID"
_HERMES_LOCAL_SESSION = re.compile(r"local-[0-9a-f]{64}")
_CYCLE_ID = re.compile(r"[0-9a-f]{32}")


def _manual_scope_required(context: dict) -> bool:
    # Hermes can reuse a local root across multiple independent peer dispatches.
    # Cron roots remain pinned to their existing scheduler identity. Older CLI
    # identifiers remain compatible; an explicitly supplied scope must be valid.
    return (
        context.get("run_source") not in {"cron", "test"}
        and (bool(_HERMES_LOCAL_SESSION.fullmatch(str(context.get("root_session_id") or "")))
             or bool(os.environ.get(_MANUAL_CYCLE_ENV)))
    )


def manual_receipt_scope_required(command: str) -> bool:
    return (
        (command in _STAGES or command == "editorial-cycle-finish")
        and bool(os.environ.get("HERMES_SESSION_ID", "").strip())
        and _manual_scope_required(run_context())
    )


def manual_receipt_scope_missing(command: str) -> bool:
    return manual_receipt_scope_required(command) and not _CYCLE_ID.fullmatch(
        os.environ.get(_MANUAL_CYCLE_ENV, "")
    )


def _run_id() -> str:
    if os.environ.get("HERMES_SESSION_ID", "").strip():
        context = run_context()
        value = context.get("root_session_id")
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
            if _manual_scope_required(context):
                scope = os.environ.get(_MANUAL_CYCLE_ENV, "")
                return f"{value}.manual.{scope}" if _CYCLE_ID.fullmatch(scope) else ""
            return value
    return ""


def _path(root: Path, run_id: str) -> Path:
    key = hashlib.sha256(run_id.encode()).hexdigest()[:32]
    return root / "work" / f"editorial-cycle-{key}.json"


def _checked_out_revision(root: Path) -> str | None:
    """Only stamp the HEAD of the checkout that supplies this source module."""
    try:
        src = root.resolve() / "src" / "unicornio_editor"
        if Path(__file__).resolve().parent != src:
            return None
        command = ["git", "-C", str(root)]
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            env.pop(key, None)
        checkout, head = subprocess.check_output(
            [*command, "rev-parse", "--show-toplevel", "HEAD"], stderr=subprocess.DEVNULL,
            env=env, timeout=0.2, text=True,
        ).splitlines()
        if Path(checkout).resolve() != root.resolve() or not re.fullmatch(r"[0-9a-f]{40,64}", head):
            return None
        present = subprocess.run(
            [*command, "cat-file", "-e", f"{head}:src/unicornio_editor/v1_cycle_receipt.py"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=0.2,
        )
        if present.returncode != 0:
            return None
        pristine = subprocess.run(
            [*command, "diff", "--quiet", "--no-ext-diff", head, "--", "src/unicornio_editor/"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=0.2,
        )
        return head if pristine.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _ids(values: Iterable) -> list[int]:
    return sorted({value for value in values if type(value) is int and value > 0})[:_MAX_ROWS]


def _rows(value) -> list[dict]:
    return [row for row in value[:_MAX_ROWS] if isinstance(row, dict)] if isinstance(value, list) else []


def _post_ids(value) -> list[int]:
    return _ids(row.get("post_id", row.get("id")) for row in _rows(value))


def _as_timestamp(value) -> datetime | None:
    if not isinstance(value, str) or not 10 <= len(value) <= 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _event_duration(event: dict) -> None:
    started, ended = (_as_timestamp(event.get(key)) for key in ("started_at", "ended_at"))
    if started is not None and ended is not None and ended >= started:
        event["command_duration_ms"] = round((ended - started).total_seconds() * 1000)


def _counts(source, keys) -> dict:
    if not isinstance(source, dict):
        return {}
    return {key: source[key] for key in keys if type(source.get(key)) is int and 0 <= source[key] <= 2**53}


def _budget_snapshot(session) -> dict:
    snapshot = _counts(session, _BUDGET_COUNTS)
    if not isinstance(session, dict):
        return snapshot
    if "remaining_posts" in session and session["remaining_posts"] is None:
        snapshot["remaining_posts"] = None
    if type(session.get("context_budget_exceeded")) is bool:
        snapshot["context_budget_exceeded"] = session["context_budget_exceeded"]
    used, cap = snapshot.get("context_bytes_used"), snapshot.get("context_bytes_budget")
    if used is not None and cap:
        snapshot["remaining_context_bytes"] = max(0, cap - used)
    return snapshot


def _retry_data(row: dict) -> dict:
    # Dates, modes and counts only. Never copy a provider reason or post text.
    retry = _counts(row, ("attempts", "processing_passes", "no_progress_attempts"))
    for key in ("not_before", "next_retry_at"):
        if (present := _as_timestamp(row.get(key))) is not None:
            retry[key] = present.isoformat()
    mode = row.get("retry_mode")
    if isinstance(mode, str) and mode in {"featured_only", "uncertain_second_pass"}:
        retry["mode"] = mode
    editorial_mode = row.get("editorial_mode")
    if isinstance(editorial_mode, str) and editorial_mode in {"verified_media_resume", "standard"}:
        retry["editorial_mode"] = editorial_mode
    if type(row.get("retryable")) is bool:
        retry["retryable"] = row["retryable"]
    return retry


def _outcomes(value, timings: dict[int, int] | None = None) -> list[dict]:
    result = []
    for row in _rows(value):
        pk = row.get("post_id", row.get("id"))
        if type(pk) is not int or pk <= 0:
            continue
        status, code = row.get("status"), row.get("error_code")
        if row.get("dry_run") is True:
            status = "dry_run"
        item = {"post_id": pk, "status": status if isinstance(status, str) and status in _STATUSES else "unknown"}
        if isinstance(code, str) and code in _POST_REASONS:
            item["reason_code"] = code
            item["reason_category"] = _POST_REASONS[code]
        if status == "deferred" or any(isinstance(row.get(k), str) and row[k] for k in ("not_before", "next_retry_at")):
            item["deferred"] = True
        if retry := _retry_data(row):
            item["retry"] = retry
        phase = row.get("phase")
        if code == "apply_time_deferred" and isinstance(phase, str) and phase in _APPLY_PHASES:
            item["deferred_phase"] = phase
            budget = row.get("budget")
            if isinstance(budget, dict) and budget.get("kind") in {"writer_phase", "media_window"}:
                observation = {key: budget[key] for key in ("remaining_ms", "required_ms", "http_timeout_ms")
                               if type(budget.get(key)) is int and -3600000 <= budget[key] <= 3600000}
                if len(observation) == 3:
                    item["deferred_budget"] = {"kind": budget["kind"], **observation}
        duration = (timings or {}).get(pk)
        if type(duration) is int and 0 <= duration <= 2**53:
            item["apply_duration_ms"] = duration
        missing = _counts(row.get("images"), ("required", "valid", "missing"))
        partial = _counts(row.get("partial"), ("required", "completed", "missing"))
        if partial and status == "partial":
            if "completed" in partial:
                partial["valid"] = partial.pop("completed")
            missing = {**missing, **partial}
        if missing:
            item["images"] = missing
        failed = [item.get("name") for item in _rows(row.get("failed"))]
        if isinstance(checklist := row.get("checklist"), dict):
            failed.extend(
                item.get("name") for item in _rows(checklist.get("items"))
                if item.get("status") in ("fail", "error")
            )
        failed.extend(row["blocked_reasons"][:_MAX_ROWS] if isinstance(row.get("blocked_reasons"), list) else [])
        failed = sorted({name for name in failed if isinstance(name, str) and name in _CHECKLIST_FAILURES})
        if failed:
            item["failed_checks"] = failed
        result.append(item)
    return result


def _media_outcomes(result: dict) -> list[dict]:
    # The media command reports discoveries, not accepted/uploaded images.
    discovered = [
        {"post_id": row.get("post_id"), "status": "discovery_reported"}
        for row in _rows(result.get("posts"))
    ]
    rejected = [
        {"post_id": row.get("post_id"), "status": "preflight_blocked", "error_code": row.get("error_code")}
        for row in _rows(result.get("rejected_posts"))
    ]
    return _outcomes(discovered + rejected)


def _selection_rows(value) -> list[dict]:
    rows = []
    for card in _rows(value):
        pk = card.get("id", card.get("post_id"))
        if type(pk) is not int or pk <= 0:
            continue
        entry = {"post_id": pk, "status": "selected"}
        state = card.get("state")
        if isinstance(state, str) and state in _CARD_STATES:
            entry["queue_state"] = state
        if retry := _retry_data(card):
            entry["retry"] = retry
        rows.append(entry)
    return rows


def _artifact_payload(root: Path, path) -> dict:
    # Only inspect bounded files under the project, and copy no prose, URLs, or paths.
    if not isinstance(path, (str, Path)) or not path:
        return {}
    try:
        source = Path(path).resolve(strict=True)
        if not source.is_relative_to(root.resolve()) or not source.is_file():
            return {}
        with source.open("rb") as handle:
            data = handle.read(1_000_001)
        payload = json.loads(data) if len(data) <= 1_000_000 else None
        if isinstance(payload, dict):
            return payload
    except (OSError, ValueError, RuntimeError):
        pass
    return {}


def _artifact(root: Path, path, *keys: str) -> list[dict]:
    payload = _artifact_payload(root, path)
    for key in keys:
        if isinstance(payload.get(key), list):
            return _rows(payload[key])
    return []


def _summary(receipt: dict) -> None:
    sets = {key: set() for key in (
        "selected", "prepared", "generation_input", "generated", "media_planned",
        "media_resolve", "apply_reported", "applied", "ready", "deferred", "remaining",
    )}
    handled, revisions = set(), set()
    running = []
    progress = {}
    for event in receipt["stages"]:
        stage = event["stage"]
        inputs = set(event["input_post_ids"])
        rows = event.get("post_results", [])
        sets["remaining"].update(inputs - handled)
        _observe_post_progress(event, progress)
        revisions.add(event.get("checkout_source_sha"))
        if event["state"] in {"started", "interrupted"}:
            running.append(event["command"])
        if stage == "selection":
            offered = set(event.get("selected_post_ids", []))
            sets["selected"].update(offered)
            sets["remaining"].update(offered - handled)
        if stage == "preparation":
            sets["prepared"].update(row["post_id"] for row in rows if row["status"] == "prepared")
            refused = {row["post_id"] for row in rows if row["status"] in _REFUSED}
            handled.update(refused)
            sets["remaining"].difference_update(refused)
        if stage == "generation":
            sets["generation_input"].update(inputs)
            sets["generated"].update(event.get("generated_post_ids", []))
            sets["media_planned"].update(event.get("media_planned_post_ids", []))
        if stage == "media":
            sets["media_resolve"].update(inputs | {row["post_id"] for row in rows})
        if stage == "apply":
            for row in rows:
                pk, status = row["post_id"], row["status"]
                sets["apply_reported"].add(pk)
                if status in _APPLIED:
                    sets["applied"].add(pk)
                if status == "ready":
                    sets["ready"].add(pk)
                if row.get("deferred"):
                    sets["deferred"].add(pk)
                if status in _DISPOSED:
                    handled.add(pk)
                    sets["remaining"].discard(pk)
            sets["remaining"].update(event.get("remaining_post_ids", []))
    receipt.update({f"{name}_post_ids": _ids(values) for name, values in sets.items()})
    receipt["unreconciled_commands"] = running
    receipt["post_progress"] = [progress[pid] for pid in _ids(progress)]
    receipt["post_progress_limit_reached"] = len(progress) > _MAX_ROWS
    receipt["id_limit_reached"] = any(len(values) > _MAX_ROWS for values in sets.values())
    known = sorted(revision for revision in revisions if revision)
    receipt["checkout_source_revisions"] = known
    receipt["single_checkout_source_sha"] = known[0] if len(known) == 1 and None not in revisions else None


def _observe_post_progress(event: dict, progress: dict) -> None:
    """Project latest evidence by ID/stage; full invocations remain in stages."""
    stage = event["stage"]
    rows = {row["post_id"]: row for row in event.get("post_results", [])}
    states = {pk: "no_post_result" for pk in event["input_post_ids"]}
    if event["state"] in {"started", "interrupted", "failed"}:
        states = dict.fromkeys(states, event["state"])
    states.update({pk: row["status"] for pk, row in rows.items()})
    if stage == "selection":
        states.update(dict.fromkeys(event.get("selected_post_ids", []), "selected"))
    if stage == "generation":
        states.update(dict.fromkeys(event.get("generated_post_ids", []), "generated"))
    if stage == "apply":
        for pk in event.get("unresolved_post_ids", []):
            states[pk] = "reconciliation_required"
        for pk in event.get("remaining_post_ids", []):
            states.setdefault(pk, "not_processed")
            if states[pk] == "no_post_result":
                states[pk] = "not_processed"
    for pk, status in states.items():
        post = progress.setdefault(pk, {"post_id": pk, "stages": {}})
        observed = {
            "invocation_id": event["invocation_id"], "status": status,
            **{key: value for key, value in rows.get(pk, {}).items() if key not in {"post_id", "status"}},
        }
        # A missing result does not disprove an earlier successful attempt;
        # it records only what this invocation did (or did not) report.
        post["stages"][stage] = observed
        post["latest_stage"] = stage
        if stage == "apply" and observed.get("reason_code") == "apply_time_deferred":
            post["apply_time_deferred_count"] = post.get("apply_time_deferred_count", 0) + 1


def _update(root: Path, run_id: str, change) -> dict | None:
    path = _path(root, run_id)
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with (path.parent / ".editorial-cycle-receipt.lock").open("a+b") as lock:
            for attempt in range(5):
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if attempt == 4:
                        return None
                    time.sleep(0.015)
            try:
                receipt = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                receipt = {"schema_version": 1, "run_id": run_id, "started_at": _now(), "stages": []}
            if (
                not isinstance(receipt, dict) or receipt.get("schema_version") != 1
                or receipt.get("run_id") != run_id or not isinstance(receipt.get("stages"), list)
                or not change(receipt)
            ):
                return None
            receipt["updated_at"] = _now()
            _summary(receipt)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".editorial-cycle-", delete=False) as out:
                temporary = out.name
                out.write(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
            temporary = None
            return receipt
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def start_v1_cycle_stage(
    root: Path, command: str, *, input_post_ids: Iterable[int] | None = None, input_path: str | Path | None = None,
) -> str | None:
    if command not in _STAGES or not (run_id := _run_id()):
        return None
    invocation = uuid4().hex
    keys = ("results", "items") if command == "apply-batch" else ("posts",)
    inputs = _ids([*(input_post_ids or ()), *_post_ids(_artifact(root, input_path, *keys))])
    sha = _checked_out_revision(root)
    batch_id = _artifact_payload(root, input_path).get("batch_id") if command == "apply-batch" else None
    batch_identity = (
        {"batch_id": batch_id}
        if isinstance(batch_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", batch_id)
        else {}
    )

    def start(receipt):
        # A new invocation must never reopen a terminal receipt. Preserve
        # historical classifications, even when the same root is reused.
        if receipt.get("status") == "closed" or receipt.get("terminal") is not None:
            return False
        receipt.update(status="open", terminal_reason="unconfirmed")
        receipt.pop("terminal", None)
        if len(receipt["stages"]) >= _MAX_STAGES:
            receipt["stage_limit_reached"] = True
            return True
        receipt["stages"].append({
            "invocation_id": invocation, "command": command, "stage": _STAGES[command],
            "state": "started", "started_at": _now(), "input_post_ids": inputs,
            "checkout_source_sha": sha, **batch_identity,
        })
        return True

    receipt = _update(root, run_id, start)
    return invocation if receipt is not None and not receipt.get("stage_limit_reached") else None


def record_v1_cycle_stage(
    root: Path, command: str, invocation: str | None, result=None, *,
    input_post_ids: Iterable[int] | None = None, input_path: str | Path | None = None,
    generated_post_ids: Iterable[int] = (), output_path: str | Path | None = None, error_kind: str | None = None,
    failure_category: str | None = None, failure_code: str | None = None,
    http_status: int | None = None, exit_code: int | None = None,
    budget_before: dict | None = None, budget_after: dict | None = None,
    apply_timings_ms: dict[int, int] | None = None,
    timeout_measurements: dict | None = None,
) -> None:
    if command not in _STAGES or not invocation or not (run_id := _run_id()):
        return
    result = result if isinstance(result, dict) else {}
    error_kind = error_kind if error_kind in _ERRORS else None
    patch = {"state": "failed" if error_kind else "returned", "ended_at": _now()}
    if budget := _budget_snapshot(budget_before):
        patch["budget_before"] = budget
    if budget := _budget_snapshot(budget_after if budget_after is not None else result.get("session")):
        patch["budget_after"] = budget
    if error_kind:
        patch["error_kind"] = error_kind
        failure = {}
        if type(exit_code) is int and 1 <= exit_code <= 255:
            failure["exit_code"] = exit_code
        if isinstance(failure_category, str) and failure_category in _COMMAND_FAILURES:
            failure["category"] = failure_category
        if isinstance(failure_code, str) and failure_code in _COMMAND_CODES:
            failure["code"] = failure_code
        if type(http_status) is int and 100 <= http_status <= 599:
            failure["http_status"] = http_status
        if command == "editorial-generate-batch" and failure.get("code") == "timeout" and isinstance(
            timeout_measurements, dict
        ):
            measures = {}
            for name in (
                "configured_timeout_seconds", "process_spawn_elapsed_ms",
                "provider_call_elapsed_ms", "total_elapsed_ms",
            ):
                value = timeout_measurements.get(name)
                if type(value) in (int, float) and 0 <= value <= 86_400_000:
                    measures[name] = value
            returncode = timeout_measurements.get("process_returncode")
            if type(returncode) is int and -255 <= returncode <= 255:
                measures["process_returncode"] = returncode
            if measures:
                failure["timeout_measurements"] = measures
        if failure:
            patch["command_failure"] = failure
    batch_id = result.get("batch_id")
    if isinstance(batch_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", batch_id):
        patch["batch_id"] = batch_id
    signal = error_kind if error_kind in {"budget", "timeout", "provider", "global"} else None
    stopped = result.get("stopped")
    if result.get("error_code") == "budget_exhausted":
        signal = "budget"
    elif not signal and isinstance(stopped, str) and stopped:
        # A normal cooperative start_post stop exhausts only this apply's
        # supervised window, not the whole Editorial session. The separately
        # observed supervisor interruption remains an actual timeout.
        if command == "apply-batch" and stopped == "deadline_reached":
            signal = "batch_time"
        elif any(marker in stopped.casefold() for marker in ("budget", "teto de posts", "orçamento")):
            signal = "budget"
        else:
            signal = {
                "timeout": "timeout", "cards_selection_timeout": "timeout", "deadline_reached": "timeout",
                "rate_limited": "provider", "provider_backoff": "provider",
            }.get(stopped, "unclassified")
    if signal:
        patch["command_stop_kind"] = signal
    if command == "cards":
        patch["selected_post_ids"] = _post_ids(result.get("cards"))
        patch["post_results"] = _selection_rows(result.get("cards"))
        if counts := _counts(result, _SELECTION_COUNTS):
            patch["selection_measures"] = counts
        complete = result.get("pending_scan_complete")
        patch["pending_scan_complete"] = complete if type(complete) is bool else None
    elif command == "prepare-batch":
        patch["post_results"] = _outcomes(result.get("items"))
    elif command == "editorial-generate-batch":
        rows = _artifact(root, output_path or result.get("output"), "results")
        patch["post_results"] = _outcomes(rows)
        patch["generated_post_ids"] = _ids([
            *generated_post_ids, *(row["post_id"] for row in patch["post_results"] if row["status"] == "ok"),
        ])
        media = result.get("media_input")
        if isinstance(media, dict):
            patch["media_planned_post_ids"] = _post_ids(media.get("posts"))
    elif command == "media-resolve-batch":
        patch["post_results"] = _media_outcomes(result)
    else:
        patch["post_results"] = _outcomes(
            result.get("posts") if command == "apply-batch" else [result], apply_timings_ms,
        )
        remainder = result.get("remaining_post_ids")
        patch["remaining_post_ids"] = _ids(remainder) if isinstance(remainder, list) else []
        if command == "apply-batch" and result.get("disposition_only") is True:
            patch["disposition_only"] = True
        unresolved = result.get("unresolved_post_ids")
        if isinstance(unresolved, list) and result.get("stopped") == "apply_batch_requires_reconciliation":
            patch["unresolved_post_ids"] = _ids(unresolved)
    inputs = _ids([*(input_post_ids or ()), *_post_ids(_artifact(root, input_path, "posts", "results", "items"))])

    def record(receipt):
        for stage in reversed(receipt["stages"]):
            if stage.get("invocation_id") == invocation and stage.get("state") == "started":
                stage.update(patch)
                _event_duration(stage)
                stage["input_post_ids"] = _ids([*stage["input_post_ids"], *inputs])
                return True
        return False

    _update(root, run_id, record)


def interrupt_v1_apply(root: Path, invocation: str | None, deadline_seconds: int) -> bool:
    """Record only a deadline observed by the supervising process."""
    if not invocation or not (run_id := _run_id()):
        return False

    def interrupt(receipt):
        for stage in receipt["stages"]:
            if stage.get("invocation_id") == invocation and stage.get("command") == "apply-batch":
                # The child may have persisted its result just before termination.
                # Never overwrite that evidence, even if its process did not exit.
                if stage.get("state") != "started":
                    return False
                stage.update(
                    state="interrupted", ended_at=_now(), command_stop_kind="timeout",
                    interruption={"exit_code": 124, "deadline_seconds": deadline_seconds,
                                  "effects_unknown": True},
                )
                _event_duration(stage)
                return True
        return False

    return _update(root, run_id, interrupt) is not None


def _observe_terminal(receipt: dict, reported: str) -> dict:
    """Describe the stop from bounded command evidence, not caller assurances.

    Closing a receipt is always safe: the classification is not permission to
    resume or to write. A resource observed exhausted after a command is an
    objective stop condition, not proof that it caused that command to fail.
    """
    last = receipt["stages"][-1]
    signal = last.get("command_stop_kind")
    observed = {
        "budget": "budget_exhausted", "timeout": "deadline_reached",
        "provider": "provider_backoff", "global": "global_failure",
    }.get(signal)
    source = "last_command_signal" if observed else None
    budget = last.get("budget_after") or {}
    remaining = receipt["remaining_post_ids"]
    unreconciled = bool(receipt["unreconciled_commands"] or any(
        stage.get("unresolved_post_ids") for stage in receipt["stages"]
    ))
    bounded = bool(receipt.get("stage_limit_reached") or receipt.get("id_limit_reached"))
    if observed is None and last.get("state") == "returned" and not unreconciled and not bounded:
        used, limit = budget.get("context_bytes_used"), budget.get("context_bytes_budget")
        touched, cap = budget.get("posts_touched_count"), budget.get("max_posts_touched")
        if (type(used) is int and type(limit) is int and limit > 0 and used >= limit
                and budget.get("context_budget_exceeded") is True):
            observed, source = "budget_exhausted", "observed_context_limit"
        elif (type(touched) is int and type(cap) is int and cap > 0 and touched >= cap
                and budget.get("remaining_posts") == budget.get("posts_reserved_capacity_count") == 0):
            observed, source = "budget_exhausted", "observed_touch_limit"
        elif (type(budget.get("ready")) is int and type(budget.get("target_ready")) is int
                and budget["target_ready"] > 0 and budget["ready"] >= budget["target_ready"]):
            observed, source = "target_reached", "observed_ready_target"
        elif (last.get("stage") == "selection" and last.get("pending_scan_complete") is True
                and last.get("selected_post_ids") == [] and not remaining and not signal):
            observed, source = "complete", "complete_selection_empty"
    if observed is None and reported in {"complete", "work_remaining"} and (remaining or unreconciled or bounded):
        observed, source = "work_remaining", "remaining_work_observed"
    if observed is None:
        observed, source = "interrupted_undiagnosed", "no_conclusive_evidence"
        evidence = "insufficient"
    else:
        evidence = "proven" if reported == observed or (reported == "complete" and observed == "target_reached") else "contradictory"
    if unreconciled:
        action = "reconcile"
    elif observed in {"budget_exhausted", "deadline_reached", "provider_backoff", "target_reached"}:
        action = "wait"
    elif observed == "global_failure" or bounded:
        action = "reconcile"
    elif observed == "complete":
        action = "close"
    else:
        action = "resume"
    return {
        "observed_reason": observed, "evidence_status": evidence,
        "observation_source": source, "next_action": action,
    }


def finish_v1_cycle(root: Path, reason: str) -> dict:
    if reason not in V1_CYCLE_FINISH_REASONS or not (run_id := _run_id()):
        return {"status": "not_recorded"}

    def finish(receipt):
        if receipt.get("status") == "closed" or receipt.get("terminal") is not None or not receipt["stages"]:
            return False
        _summary(receipt)
        observation = _observe_terminal(receipt, reason)
        actual = reason
        if reason == "complete":
            observed = observation["observed_reason"]
            # Keep legacy reason vocabulary, but never claim complete from an
            # incomplete or unobserved scan. The new fields are authoritative
            # for automation and diagnostic consumers.
            if observed == "target_reached":
                actual = "complete"
            else:
                actual = observed if observed in V1_CYCLE_FINISH_REASONS else "work_remaining"
        terminal = {"reported_reason": reason, "source": "explicit_session_end", "at": _now(), **observation}
        if actual == "global_failure":
            last = receipt["stages"][-1]
            diagnostic = {"evidence": "not_recorded"}
            if last.get("command_stop_kind") == "global":
                diagnostic = {
                    "evidence": "last_command_failure", "command": last["command"],
                    "stage": last["stage"], "invocation_id": last["invocation_id"],
                    **last.get("command_failure", {}),
                }
            terminal["diagnostic"] = diagnostic
        if actual in {"budget_exhausted", "deadline_reached", "provider_backoff"}:
            last = receipt["stages"][-1]
            expected = {"budget_exhausted": "budget", "deadline_reached": "timeout", "provider_backoff": "provider"}[actual]
            diagnostic = {"evidence": "not_recorded"}
            if last.get("command_stop_kind") == expected:
                diagnostic = {
                    "evidence": "supervisor_deadline" if last.get("interruption") else "last_command_signal",
                    "invocation_id": last["invocation_id"], "command": last["command"],
                    "stage": last["stage"], "signal": expected,
                }
                if expected == "budget":
                    observed_budget = last.get("budget_before") or {}
                    if observed_budget.get("context_budget_exceeded") is True:
                        diagnostic["resource"] = "context_bytes"
                    elif observed_budget.get("remaining_posts") == observed_budget.get("posts_reserved_capacity_count") == 0:
                        diagnostic["resource"] = "posts_touched"
            terminal["diagnostic"] = diagnostic
            if expected == "budget":
                # Post-command usage is an observation, not a stop cause.
                observed_after = _budget_snapshot(last.get("budget_after"))
                if observed_after:
                    terminal["budget_after_last_command"] = observed_after
        interrupted = [
            {"invocation_id": stage["invocation_id"],
             **({"batch_id": stage["batch_id"]} if "batch_id" in stage else {}),
             "input_post_ids": stage["input_post_ids"]}
            for stage in receipt["stages"] if stage.get("state") == "interrupted"
        ]
        if interrupted:
            terminal["interrupted_apply"] = interrupted
        receipt.update(status="closed", terminal_reason=actual, terminal=terminal)
        return True

    receipt = _update(root, run_id, finish)
    if receipt is None:
        return {"status": "not_recorded"}
    return {
        "status": "closed", "run_id": run_id, "terminal_reason": receipt["terminal_reason"],
        "remaining_post_ids": receipt["remaining_post_ids"], "ready_post_ids": receipt["ready_post_ids"],
        **{key: receipt["terminal"][key] for key in (
            "reported_reason", "observed_reason", "evidence_status", "next_action",
        )},
        "receipt": str(_path(root, run_id)),
    }
