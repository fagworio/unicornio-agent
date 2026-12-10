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
}
_POST_REASON_GROUPS = {
    "editorial_structure": {
        "insufficient_paragraph_slots", "insufficient_substantive_paragraphs",
        "multi_game_media_targets_unbound", "multi_game_media_slots_unavailable",
        "list_media_items_mismatch", "editorial_layout_retry",
        "editorial_layout_deferred", "layout_retry_deferred", "layout_deferred",
    },
    "editorial_content": {
        "editorial_needs_retry", "editorial_defaults_invalid", "html_cleanup_failed",
    },
    "media": {"retained_media_input_invalid"},
    "protection": {
        "v1_deferral_invalid", "invalid_v1_deferral", "partial_resume_subject_changed",
        "partial_resume_editorial_changed", "featured_inline_repair_source_changed",
        "post_lock_blocked", "epoch_protected_transaction", "duplicate_coverage_review",
    },
    "readback_integrity": {"ready_readback_mismatch"},
    "dependency": {"editorial_provider_retry", "post_unavailable"},
    "time_budget": {"apply_time_deferred"},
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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _run_id() -> str:
    if os.environ.get("HERMES_SESSION_ID", "").strip():
        value = run_context().get("root_session_id")
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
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


def _outcomes(value) -> list[dict]:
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
        result.append(item)
    return result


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
    for event in receipt["stages"]:
        stage = event["stage"]
        inputs = set(event["input_post_ids"])
        rows = event.get("post_results", [])
        sets["remaining"].update(inputs - handled)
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
    receipt["id_limit_reached"] = any(len(values) > _MAX_ROWS for values in sets.values())
    known = sorted(revision for revision in revisions if revision)
    receipt["checkout_source_revisions"] = known
    receipt["single_checkout_source_sha"] = known[0] if len(known) == 1 and None not in revisions else None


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
) -> None:
    if command not in _STAGES or not invocation or not (run_id := _run_id()):
        return
    result = result if isinstance(result, dict) else {}
    error_kind = error_kind if error_kind in _ERRORS else None
    patch = {"state": "failed" if error_kind else "returned", "ended_at": _now()}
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
        if any(marker in stopped.casefold() for marker in ("budget", "teto de posts", "orçamento")):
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
        patch["post_results"] = _outcomes(result.get("posts"))
    else:
        patch["post_results"] = _outcomes(result.get("posts") if command == "apply-batch" else [result])
        remainder = result.get("remaining_post_ids")
        patch["remaining_post_ids"] = _ids(remainder) if isinstance(remainder, list) else []
    inputs = _ids([*(input_post_ids or ()), *_post_ids(_artifact(root, input_path, "posts", "results", "items"))])

    def record(receipt):
        for stage in reversed(receipt["stages"]):
            if stage.get("invocation_id") == invocation and stage.get("state") == "started":
                stage.update(patch)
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
                return True
        return False

    return _update(root, run_id, interrupt) is not None


def finish_v1_cycle(root: Path, reason: str) -> dict:
    if reason not in V1_CYCLE_FINISH_REASONS or not (run_id := _run_id()):
        return {"status": "not_recorded"}

    def finish(receipt):
        if not receipt["stages"]:
            return False
        _summary(receipt)
        actual = reason
        if reason == "complete":
            last = receipt["stages"][-1]
            last_signal = last.get("command_stop_kind")
            if last_signal in {"budget", "timeout", "provider", "global"}:
                actual = {
                    "budget": "budget_exhausted", "timeout": "deadline_reached",
                    "provider": "provider_backoff", "global": "global_failure",
                }[last_signal]
            elif (
                receipt["remaining_post_ids"] or receipt["unreconciled_commands"]
                or receipt.get("stage_limit_reached") or receipt["id_limit_reached"]
                or last.get("state") == "failed" or last_signal == "unclassified"
            ):
                actual = "work_remaining"
        terminal = {"reported_reason": reason, "source": "explicit_session_end", "at": _now()}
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
        "receipt": str(_path(root, run_id)),
    }
