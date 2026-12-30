"""Batch editorial and media resolution CLI orchestration."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

def _cli_mod():
    from . import cli
    return cli

from .config import ConfigError
from .wordpress import WordPressClient, WordPressError


def preflight_apply_candidate(
    client: WordPressClient,
    config: Any,
    post_id: int,
    editorial: dict[str, Any],
    root: Path | None = None,
) -> tuple[bool, str]:
    """Validate admission before reserving a session-touch slot.

    This is deliberately shared by single-post and batch apply paths: a stale
    post or malformed editorial is not effective work and must not consume the
    session cap.
    """
    current_post = client.get_post(post_id)
    if not isinstance(current_post, dict):
        return True, ""  # lightweight test doubles/legacy clients
    if current_post.get("id") != post_id:
        raise WordPressError(
            f"WordPress returned invalid details for post {post_id}", error_code="wordpress_integrity",
        )
    if current_post.get("status") != "pending":
        return False, f"post status is {current_post.get('status')}, expected pending"
    if root is not None:
        from .eligibility import resolve_post_eligibility

        eligibility = resolve_post_eligibility(current_post, root)
        if eligibility.is_v2:
            return False, f"V2 state requires the V2 executor ({eligibility.reason})"
        if not eligibility.eligible_for_v1:
            return False, f"post is not eligible ({eligibility.reason})"
    try:
        _cli_mod().validate_editorial(
            editorial,
            min_confidence=config.min_relevance_confidence,
            media_source_policy=str(getattr(config, "media_source_policy", "strict")),
        )
    except (ValueError, TypeError, KeyError) as exc:
        return False, f"editorial invalido: {exc}"
    relevance = editorial.get("site_relevance") or {}
    allowed_topics = {
        str(topic).strip().casefold()
        for topic in (getattr(config, "site_topics", ()) or ())
        if str(topic).strip()
    }
    matched_topics = {
        str(topic).strip().casefold()
        for topic in (relevance.get("matched_topics") or [])
        if str(topic).strip()
    }
    if (
        relevance.get("decision") == "process"
        and allowed_topics
        and not allowed_topics.intersection(matched_topics)
    ):
        return False, "relevancia invalida: process sem matched_topics permitido pela pauta"
    return True, ""


def _defer_v1_layout_failure(
    client: WordPressClient, config: Any, root: Path, batch_id: str,
    post_id: int, error: dict[str, Any],
) -> dict[str, Any]:
    """Defer an unchanged structural refusal without spending an apply slot."""
    from .batch import V1_LAYOUT_BLOCK_CODES
    from .eligibility import resolve_post_eligibility
    from .retry_policy import V1DeferralCorruptError, record_v1_deferral, v1_deferral

    layout_signature = error.get("layout_signature")
    if (
        error.get("error_code") not in V1_LAYOUT_BLOCK_CODES
        or not isinstance(layout_signature, str)
        or re.fullmatch(r"[a-f0-9]{64}", layout_signature) is None
    ):
        return {}
    context_path = _cli_mod().batch_directory(root, batch_id) / f"post-{post_id}.json"
    latest_path = root / "backups" / str(post_id) / "prepared.json"
    try:
        context_path.stat()
    except FileNotFoundError:
        return {}
    try:
        with _cli_mod()._acquire_post_lock(root, config, post_id) as lock:
            try:
                context = json.loads(context_path.read_text(encoding="utf-8"))
                latest = json.loads(latest_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return {}
            if not isinstance(context, dict) or not isinstance(latest, dict):
                raise _cli_mod().WorkflowError(f"invalid batch context for layout refusal on post {post_id}")
            if (context.get("post_id") != post_id or latest.get("post_id") != post_id
                    or latest.get("queue_batch_id") != batch_id):
                return {"stale": True}
            current = client.get_post(post_id)
            if not isinstance(current, dict) or current.get("id") != post_id:
                raise WordPressError(f"WordPress returned invalid details for post {post_id}",
                                     error_code="wordpress_integrity")
            eligibility = resolve_post_eligibility(current, root)
            signature = _cli_mod()._post_write_guard_signature(current)
            if (
                current.get("status") != "pending" or not eligibility.eligible_for_v1
                or eligibility.is_v2 or not current.get("modified_gmt")
                or context.get("queue_source_signature") != signature
            ):
                return {"stale": True}
            _cli_mod().load_epoch_protection(root).assert_writable(post_id, effect="v1_queue_deferral")
            lock.assert_owned()
            try:
                row = v1_deferral(root, current, digest=lambda _post: signature) or record_v1_deferral(
                    root, current, batch_id=batch_id, signature=signature,
                    reason_code=error["error_code"], delay_minutes=min(30, config.rework_cooldown_minutes),
                    structure_signature=layout_signature,
                )
            except V1DeferralCorruptError:
                return {"deferral_error_code": "invalid_v1_deferral"}
            return {"not_before": row["not_before"], "deferral_reason": row["reason_code"]}
    except _cli_mod().PostLockContention:
        return {"deferral_error_code": "post_lock_blocked"}


def _prepared_headline_signature(root: Path, batch_id: str, post_id: int, editorial: dict[str, Any]) -> str | None:
    """Do not let an unbound title proposal write over a WordPress title."""
    proposed = editorial.get("title")
    if not isinstance(proposed, str) or not _cli_mod().sanitize_title(proposed):
        return None
    source = _cli_mod().batch_directory(root, batch_id) / f"post-{post_id}.json"
    try:
        context = json.loads(source.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(context, dict) or context.get("post_id") != post_id or context.get("batch_id") != batch_id:
        return None
    if (context.get("state") == "partial" or context.get("partial_resume")
            or (context.get("v1_media_progress") or {}).get("resume_draft")
            or _cli_mod().sanitize_title(proposed) == _cli_mod().sanitize_title(context.get("title"))):
        return None
    signature = context.get("queue_source_signature")
    return signature if isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{64}", signature) else None


def _apply_editorial_batch(
    client: WordPressClient,
    config: Any,
    root: Path,
    batch: dict[str, Any],
    *,
    dry_run: bool = False,
    compact: bool = True,
    cycle_invocation: str | None = None,
    apply_deadline: float | None = None,
    receipt_apply_timings: dict[int, int] | None = None,
    disposition_only: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Apply a validated batch one post at a time.

    This is intentionally not a multi-post transaction.  Each item keeps the
    existing snapshot, lock, checklist, state and manifest guarantees.  A
    session budget stops the batch before the next untouched post; an already
    touched post remains eligible for rework, matching the single-post apply.
    """
    from . import session_budget
    from .eligibility import resolve_post_eligibility
    from .retry_policy import (
        V1DeferralStorageError, editorial_backoff_status, record_v1_deferral, v1_deferral,
    )

    apply_dry_run = dry_run or config.dry_run
    batch_id = str(batch["batch_id"])
    if not apply_dry_run:
        unresolved = []
        for item in batch["items"]:
            post_id = int(item["post_id"])
            for attempt in _cli_mod().batch_directory(root, batch_id).glob(f"apply-{post_id}-*.json"):
                try:
                    saved = json.loads(attempt.read_text(encoding="utf-8"))
                    interrupted_attempt = (
                        saved.get("post_id") == post_id and saved.get("batch_id") == batch_id
                        and saved.get("status") == "in_progress" and saved.get("deadline_interrupted") is True
                    )
                except (OSError, ValueError, AttributeError):
                    continue  # Not positive evidence of a supervisor-observed deadline.
                if interrupted_attempt:
                    unresolved.append(post_id)
                    break
        if unresolved:
            return {
                "status": "blocked", "batch_id": batch_id, "posts": [],
                "stopped": "apply_batch_requires_reconciliation",
                "remaining_post_ids": [int(item["post_id"]) for item in batch["items"]],
                "unresolved_post_ids": unresolved,
            }
    lock_skips = session_budget.skipped_locked_posts(root, config)
    epoch = _cli_mod().load_epoch_protection(root)
    outcomes: list[dict[str, Any]] = []
    stopped = ""
    stop_budget = None
    remaining: list[int] = []
    disposition_deferred: list[int] = []
    previous_batch = os.environ.get("UNICORNIO_BATCH_ID")
    previous_stage = os.environ.get("UNICORNIO_BATCH_STAGE")
    os.environ["UNICORNIO_BATCH_ID"] = batch_id
    os.environ["UNICORNIO_BATCH_STAGE"] = "apply"
    try:
        for index, item in enumerate(batch["items"]):
            post_id = int(item["post_id"])
            if apply_deadline is not None:
                budget = _cli_mod().ApplyBudget(apply_deadline, config.http_timeout, index + 1 < len(batch["items"]))
                try:
                    budget.require("start_post", requests=2)
                except _cli_mod().ApplyDeferred as exc:
                    stopped = "deadline_reached"
                    if exc.observation is not None:
                        stop_budget = {"phase": exc.phase, **exc.observation}
                    remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                    break
            else:
                budget = None
            if epoch.is_protected(post_id):
                outcomes.append({
                    "post_id": post_id, "status": "quarantined", "error_code": "epoch_protected_transaction",
                    "wordpress_changed": False,
                })
                continue
            if post_id in lock_skips:
                outcomes.append({
                    "post_id": post_id, "status": "lock_blocked", "error_code": "post_lock_blocked",
                    "wordpress_changed": False, "session_skipped": True,
                })
                continue
            from .pipeline_v2.quarantine import (
                PostQuarantinedError,
                QuarantinePolicyError,
                assert_post_not_quarantined,
            )

            try:
                assert_post_not_quarantined(root, post_id, operation="apply_batch")
            except (PostQuarantinedError, QuarantinePolicyError) as exc:
                outcomes.append({
                    "post_id": post_id,
                    "status": "quarantined",
                    "wordpress_changed": False,
                    "error": str(exc)[:240],
                })
                continue
            if disposition_only is not None and str(item.get("status") or "ok") != "needs_retry":
                # This mode is a local disposition, never permission to publish,
                # upload, or apply an editorial. Re-evaluate the exact refusal
                # on the current WordPress snapshot; a disappeared or changed
                # refusal cannot authorise an implicit writer.
                expected = disposition_only.get(post_id)
                found = (item.get("media_assembly_error") or {}).get("error_code")
                if not expected or found != expected:
                    outcomes.append({
                        "post_id": post_id, "status": "deferred",
                        "error_code": "blocked_disposition_requires_fresh_prepare",
                        "wordpress_changed": False, "retryable": True,
                    })
                    disposition_deferred.append(post_id)
                    continue
            if str(item.get("status") or "ok") == "needs_retry":
                retry_mode = str(item.get("retry_mode") or "")
                try:
                    with _cli_mod()._acquire_post_lock(root, config, post_id) as retry_lock:
                        current = client.get_post(post_id)
                        if not apply_dry_run and (not isinstance(current, dict) or current.get("id") != post_id):
                            raise WordPressError(
                                f"WordPress returned invalid details for post {post_id}",
                                error_code="wordpress_integrity",
                            )
                        current_state = _cli_mod().read_state(current)
                        if retry_mode == "uncertain_second_pass" and not _cli_mod().uncertain_second_pass_eligible(current):
                            outcomes.append({
                                "post_id": post_id,
                                "status": "noop",
                                "state": current_state.get("state"),
                                "wordpress_changed": False,
                                "stale": True,
                                "idempotent": True,
                            })
                            continue
                        if (
                            current_state.get("state") == "uncertain"
                            and current_state.get("attempts", 0) >= 1
                            and retry_mode in {"uncertain_second_pass", ""}
                        ):
                            if disposition_only is not None:
                                # A second UNCERTAIN pass can write WordPress.
                                # Leave it for the normal, explicitly admitted apply.
                                outcomes.append({
                                    "post_id": post_id, "status": "deferred",
                                    "error_code": "blocked_disposition_requires_explicit_apply",
                                    "wordpress_changed": False, "retryable": True,
                                })
                                disposition_deferred.append(post_id)
                                continue
                            projection = session_budget.status(root, config)
                            owner_id = session_budget.current_owner_id()
                            allowed, projection = session_budget.reserve_touch(
                                root, post_id, config, owner_id=owner_id
                            )
                            if not allowed:
                                stopped = projection.get("error_code") or session_budget.stop_reason(root, config) or (
                                    "teto de posts tocados por sessao atingido "
                                    f"({projection['posts_touched_count']}/{projection['max_posts_touched']})"
                                )
                                remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                                break
                            work_started = False

                            def on_uncertain_work_started() -> None:
                                nonlocal work_started
                                retry_lock.assert_owned()
                                committed, _ = session_budget.commit_touch(
                                    root, post_id, config, owner_id=owner_id
                                )
                                if not committed:
                                    raise session_budget.SessionBudgetError(
                                        "session budget reservation could not be committed by its owner"
                                    )
                                work_started = True

                            try:
                                escalated = _cli_mod().mark_uncertain(
                                    client,
                                    config,
                                    root,
                                    post_id,
                                    str(item.get("reason") or "segunda passagem editorial sem resultado")[:240],
                                    on_work_started=on_uncertain_work_started,
                                    lock_handle=retry_lock,
                                )
                                escalated["status"] = "awaiting_human"
                                escalated["action"] = "decisão humana necessária após segunda passagem"
                                if compact:
                                    escalated = {
                                        "post_id": escalated.get("post_id"),
                                        "status": "awaiting_human",
                                        "state": escalated.get("state"),
                                        "attempts": escalated.get("attempts"),
                                        "wordpress_changed": bool(escalated.get("wordpress_changed")),
                                        "action": escalated.get("action"),
                                    }
                                outcomes.append(escalated)
                            except session_budget.SessionBudgetError as exc:
                                outcomes.append({
                                    "post_id": post_id,
                                    "status": "budget_blocked",
                                    "wordpress_changed": False,
                                    "error_code": exc.error_code,
                                    "error": str(exc)[:240],
                                })
                                stopped = exc.error_code
                                remaining = [
                                    int(row["post_id"])
                                    for row in batch["items"][index if not work_started else index + 1:]
                                ]
                                break
                            except Exception as exc:  # noqa: BLE001 - isolate one post
                                if _cli_mod().is_post_lock_blocked(exc):
                                    outcomes.append({
                                        "post_id": post_id,
                                        "status": "lock_blocked",
                                        "error_code": "post_lock_blocked",
                                        "wordpress_changed": False,
                                        "error": str(exc)[:240],
                                    })
                                else:
                                    outcomes.append({"post_id": post_id, "status": "error", "wordpress_changed": False, "error": str(exc)[:240]})
                            finally:
                                if not work_started:
                                    session_budget.release_reservation(
                                        root, post_id, config, owner_id=owner_id
                                    )
                            if stopped:
                                break
                        else:
                            outcome = {
                                "post_id": post_id, "status": "needs_retry", "wordpress_changed": False,
                                "reason": str(item.get("reason") or "editorial batch marcou retry")[:240],
                            }
                            if not apply_dry_run:
                                eligibility = resolve_post_eligibility(current, root)
                                if current.get("status") != "pending" or not eligibility.eligible_for_v1:
                                    outcomes.append({
                                        "post_id": post_id,
                                        "status": "noop" if not eligibility.is_v2 and eligibility.state == "ready" else "preflight_blocked",
                                        "state": eligibility.state, "wordpress_changed": False,
                                    })
                                    continue
                                _cli_mod().load_epoch_protection(root).assert_writable(post_id, effect="v1_queue_deferral")
                                global_backoff = editorial_backoff_status(root)
                                verified_global_backoff = (
                                    global_backoff.get("active") and global_backoff.get("batch_id") == batch_id
                                )
                                if not verified_global_backoff:
                                    try:
                                        latest_path = root / "backups" / str(post_id) / "prepared.json"
                                        latest = json.loads(latest_path.read_text(encoding="utf-8"))
                                        source_path = _cli_mod().batch_directory(root, batch_id) / f"post-{post_id}.json"
                                        source = json.loads(source_path.read_text(encoding="utf-8"))
                                    except FileNotFoundError:
                                        latest, source = {}, {}
                                    signature = _cli_mod()._post_write_guard_signature(current)
                                    if (
                                        latest.get("queue_batch_id") == batch_id
                                        and current.get("modified_gmt")
                                        and source.get("queue_source_signature") == signature
                                    ):
                                        retry_lock.assert_owned()
                                        operational = item.get("failure_class") in {"timeout", "transport_error", "api_http_error"}
                                        reason_code = "editorial_provider_retry" if operational else "editorial_needs_retry"
                                        if item.get("failure_class") == "editorial_text_preflight" and item.get("error_code"):
                                            reason_code = item["error_code"]
                                        if (
                                            item.get("failure_class") == "duplicate_coverage_review"
                                            and eligibility.state == "new" and eligibility.attempts == 0
                                        ):
                                            published_id = _cli_mod().duplicate_coverage_id(outcome["reason"], source, post_id)
                                            if published_id is not None:
                                                reason_code = "duplicate_coverage_review"
                                                outcome["related_published_id"] = published_id
                                        row = v1_deferral(root, current, digest=lambda _post: signature) or record_v1_deferral(
                                            root, current, batch_id=batch_id, signature=signature,
                                            reason_code=reason_code,
                                            delay_minutes=(120 if operational else config.rework_cooldown_minutes),
                                        )
                                        outcome.update(
                                            not_before=row["not_before"], error_code=row["reason_code"],
                                            action=("revise a pauta comparando com o post publicado"
                                                    if row["reason_code"] == "duplicate_coverage_review"
                                                    else "aguarde o adiamento antes de selecionar novamente"),
                                        )
                                    else:
                                        outcome.update(stale=True, action="prepare o post na revisão atual")
                                else:
                                    outcome["action"] = "respeite o cooldown global do provedor editorial"
                            outcomes.append(outcome)
                except (session_budget.SessionBudgetError, V1DeferralStorageError):
                    raise
                except WordPressError as exc:
                    if _cli_mod().wordpress_read_stops_batch(client, exc):
                        stopped = exc.error_code or "wordpress_retry_preflight_failed"
                        remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                        break
                    outcomes.append({
                        "post_id": post_id, "status": "preflight_error", "wordpress_changed": False,
                        "error_code": exc.error_code, "error": str(exc)[:240],
                    })
                except Exception as exc:  # noqa: BLE001 - isolate one post
                    if _cli_mod().is_post_lock_blocked(exc):
                        if isinstance(exc, _cli_mod().PostLockContention) and not apply_dry_run:
                            session_budget.skip_locked_post(root, config, post_id)
                            lock_skips.add(post_id)
                        outcomes.append({
                            "post_id": post_id,
                            "status": "lock_blocked",
                            "error_code": "post_lock_blocked",
                            "wordpress_changed": False,
                            "error": str(exc)[:240],
                        })
                    else:
                        outcomes.append({
                            "post_id": post_id,
                            "status": "error",
                            "wordpress_changed": False,
                            "error": str(exc)[:240],
                        })
                if stopped:
                    break
                continue
            # Retry do mesmo batch é idempotente: um item que já terminou READY
            # não deve ser reaplicado só porque o parceiro do batch falhou.
            if not dry_run:
                prior_path = root / "backups" / str(post_id) / "apply.latest.json"
                try:
                    prior = json.loads(prior_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    prior = {}
                if (
                    isinstance(prior, dict)
                    and prior.get("batch_id") == batch_id
                    and prior.get("status") == "ready"
                ):
                    outcomes.append({
                        "post_id": post_id,
                        "status": "noop",
                        "state": "ready",
                        "wordpress_changed": False,
                        "idempotent": True,
                    })
                    continue
            if defaults_error := item.get("defaults_error"):
                outcomes.append({
                    "post_id": post_id, "status": "preflight_error",
                    "wordpress_changed": False, **defaults_error,
                })
                continue
            media_assembly_error = item.get("media_assembly_error")
            if media_assembly_error:
                # Only the bounded local deferral may take the established lock.
                deferred = {}
                if not apply_dry_run:
                    try:
                        deferred = _cli_mod()._defer_v1_layout_failure(
                            client, config, root, batch_id, post_id, media_assembly_error,
                        )
                    except WordPressError as exc:
                        if _cli_mod().wordpress_read_stops_batch(client, exc):
                            stopped = exc.error_code or "wordpress_preflight_failed"
                            remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                            break
                        deferred = {"deferral_error_code": exc.error_code or "wordpress_post_read_failed"}
                outcomes.append({
                    "post_id": post_id,
                    "status": "preflight_blocked",
                    "wordpress_changed": False,
                    "error_code": media_assembly_error["error_code"],
                    "reason": media_assembly_error["reason"],
                    **deferred,
                    **({
                        "action_code": "verify_partial_resume",
                        "action": "verifique o rascunho e os anexos retidos; não recrie nem apague automaticamente",
                        **({"action_code": "manual_review_required", "retryable": False,
                            "action": "revise o texto e o vínculo do checkpoint sem recriar ou apagar os anexos"}
                           if media_assembly_error["error_code"] == "partial_resume_text_review_required" else {}),
                    } if media_assembly_error["error_code"].startswith(("partial_", "retained_media_")) else {
                        "action_code": "editorial_restructure_required",
                        "action": "revise a estrutura editorial deste post sem reduzir a cota ou o espaçamento",
                    }),
                })
                continue
            if disposition_only is not None:
                # A disposition is allowed only through the refusal/retry
                # branches above. Never fall through to reserve_touch or apply.
                outcomes.append({
                    "post_id": post_id, "status": "deferred",
                    "error_code": "blocked_disposition_requires_fresh_prepare",
                    "wordpress_changed": False, "retryable": True,
                })
                disposition_deferred.append(post_id)
                continue
            try:
                admissible, preflight_reason = _cli_mod().preflight_apply_candidate(
                    client, config, post_id, item["editorial"], root
                )
            except WordPressError as exc:
                if _cli_mod().wordpress_read_stops_batch(client, exc):
                    stopped = exc.error_code or "wordpress_preflight_failed"
                    remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                    break
                outcomes.append({
                    "post_id": post_id, "status": "preflight_error", "wordpress_changed": False,
                    "error_code": "post_unavailable" if _cli_mod().known_wordpress_entity_missing(exc) else exc.error_code,
                    "error": str(exc)[:240],
                })
                continue
            if not admissible:
                if preflight_reason == "post is not eligible (v1_ready_not_eligible)":
                    marker = root / "backups" / str(post_id) / "editorial.partial.json"
                    if marker.is_file():
                        try:
                            confirmed = _cli_mod().apply_editorial(client, config, root, post_id, item["editorial"])
                        except (_cli_mod().V1PartialResumeError, WordPressError, _cli_mod().PostLockContention) as exc:
                            outcomes.append({
                                "post_id": post_id, "status": "retry",
                                "error_code": getattr(exc, "error_code", "post_lock_blocked"),
                                "wordpress_changed": False, "reason": str(exc)[:240],
                            })
                            continue
                        outcomes.append(confirmed)
                        continue
                    outcomes.append({
                        "post_id": post_id, "status": "noop", "state": "ready",
                        "wordpress_changed": False, "idempotent": True,
                    })
                    continue
                outcomes.append({
                    "post_id": post_id,
                    "status": "preflight_blocked",
                    "wordpress_changed": False,
                    "reason": preflight_reason,
                    "action": "corrija o payload/status; nenhuma vaga da sessao foi consumida",
                })
                continue
            projection = session_budget.status(root, config)
            already_touched = post_id in projection["posts_touched"]
            reason = session_budget.stop_reason(root, config)
            owner_id = session_budget.current_owner_id()
            if dry_run:
                allowed, projection = session_budget.touch_allowed(root, post_id, config)
                no_slot = not allowed
            elif reason and not already_touched:
                allowed, projection, no_slot = False, projection, True
            else:
                allowed, projection = session_budget.reserve_touch(
                    root, post_id, config, owner_id=owner_id
                )
                no_slot = not allowed
            if not dry_run and no_slot:
                stopped = projection.get("error_code") or reason or (
                    "teto de posts tocados por sessao atingido "
                    f"({projection['posts_touched_count']}/{projection['max_posts_touched']})"
                )
                remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                break

            work_started = False
            attempt_started_at = time.monotonic()
            attempt_path = None

            def on_work_started() -> None:
                nonlocal work_started, attempt_path
                if dry_run:
                    return
                committed, _ = session_budget.commit_touch(
                    root, post_id, config, owner_id=owner_id
                )
                if not committed:
                    raise session_budget.SessionBudgetError(
                        "session budget reservation could not be committed by its owner"
                    )
                work_started = True
                # Keep each attempt separate from apply.latest.json: killing
                # the process must not leave an earlier success as its receipt.
                from uuid import uuid4

                attempt_path = _cli_mod().batch_directory(root, batch_id) / f"apply-{post_id}-{uuid4().hex}.json"
                _cli_mod()._write_audit(attempt_path, {
                    "batch_id": batch_id, "post_id": post_id, "status": "in_progress",
                    "effects_unknown": True, "started_at_unix": time.time(),
                    **({"cycle_invocation_id": cycle_invocation} if cycle_invocation else {}),
                })

            result = None
            try:
                headline_signature = _cli_mod()._prepared_headline_signature(root, batch_id, post_id, item["editorial"])
                budget_token = _cli_mod().current_apply_budget.set(budget)
                try:
                    result = _cli_mod().apply_editorial(
                        client,
                        config,
                        root,
                        post_id,
                        item["editorial"],
                        media_fallback_candidates=item.get("media_fallback_candidates"),
                        **({"post_validation_media_query": item["post_validation_media_query"]}
                           if item.get("post_validation_media_query") else {}),
                        on_work_started=on_work_started if not dry_run else None,
                        **({"headline_source_signature": headline_signature} if headline_signature else {}),
                        **(
                            {"media_layout_source_signature": item["media_layout_source_signature"]}
                            if item.get("media_layout_source_signature") else {}
                        ),
                        **(
                            {"cover_repair_source_signature": item["cover_repair_source_signature"]}
                            if item.get("cover_repair_source_signature") else {}
                        ),
                    )
                finally:
                    _cli_mod().current_apply_budget.reset(budget_token)
                audit = root / "backups" / str(post_id) / "apply.latest.json"
                _cli_mod()._write_audit(audit, {
                    **result, "batch_id": batch_id,
                    **({"attempt_receipt": attempt_path.stem} if attempt_path else {}),
                })
                if attempt_path is not None:
                    _cli_mod()._write_audit(attempt_path, {
                        "batch_id": batch_id, "post_id": post_id, "status": "returned",
                        **({"cycle_invocation_id": cycle_invocation} if cycle_invocation else {}),
                        "result_status": result.get("status"),
                        "wordpress_changed": result.get("wordpress_changed"),
                        "effects": result.get("effects"),
                        "effects_unknown": (
                            True if result.get("error_code") == "retained_media_upload_uncertain"
                            else (result.get("effects") or {}).get("effects_unknown")
                        ),
                        "duration_ms": round((time.monotonic() - attempt_started_at) * 1000),
                    })
                if not result.get("dry_run") and result.get("status") == "ready":
                    session_budget.record_ready(root, config)
                outcomes.append(_cli_mod()._compact_apply(result) if compact else result)
            except session_budget.SessionBudgetError as exc:
                if isinstance(result, dict):
                    outcome = _cli_mod()._compact_apply(result) if compact else dict(result)
                    outcome["session_budget_error"] = exc.error_code
                    outcomes.append(outcome)
                else:
                    outcomes.append({
                        "post_id": post_id,
                        "status": "budget_blocked",
                        "wordpress_changed": False,
                        "error_code": exc.error_code,
                        "error": str(exc)[:240],
                    })
                stopped = exc.error_code
                remaining = [int(row["post_id"]) for row in batch["items"][index + 1:]]
                break
            except _cli_mod().ApplyDeferred as exc:
                # Only raised before a new phase. Media uploads that already
                # completed keep their existing per-attachment checkpoints.
                outcome = {
                    "post_id": post_id, "status": "deferred",
                    "error_code": "apply_time_deferred", "phase": exc.phase,
                    "retryable": True, "wordpress_changed": None if work_started else False,
                    **({"budget": exc.observation} if exc.observation is not None else {}),
                }
                if attempt_path is not None:
                    _cli_mod()._write_audit(attempt_path, {
                        **outcome, "batch_id": batch_id, "status": "returned",
                        "result_status": "deferred", "cycle_invocation_id": cycle_invocation,
                        "duration_ms": round((time.monotonic() - attempt_started_at) * 1000),
                    })
                _cli_mod()._write_audit(root / "backups" / str(post_id) / "apply.latest.json", {
                    **outcome, "batch_id": batch_id,
                })
                outcomes.append(outcome)
            except _cli_mod().V1PartialResumeError as exc:
                outcomes.append({
                    "post_id": post_id, "status": "preflight_blocked",
                    "wordpress_changed": None if exc.error_code in {
                        "ready_readback_mismatch", "retained_media_upload_uncertain",
                    } else False,
                    "error_code": exc.error_code, "reason": str(exc),
                    "action_code": "verify_partial_resume",
                })
            except Exception as exc:  # noqa: BLE001 - isolate one post
                if _cli_mod().is_post_lock_blocked(exc):
                    if work_started:
                        stopped = "post_lock_integrity_unverified"
                        outcomes.append({
                            "post_id": post_id, "status": "integrity_blocked",
                            "error_code": stopped, "wordpress_changed": None,
                            "error": str(exc)[:240],
                        })
                        remaining = [int(row["post_id"]) for row in batch["items"][index + 1:]]
                        break
                    if isinstance(exc, _cli_mod().PostLockContention) and not apply_dry_run:
                        session_budget.skip_locked_post(root, config, post_id)
                        lock_skips.add(post_id)
                    outcomes.append(
                        {
                            "post_id": post_id,
                            "status": "lock_blocked",
                            "error_code": "post_lock_blocked",
                            "wordpress_changed": False,
                            "error": str(exc)[:240],
                        }
                    )
                else:
                    outcomes.append(
                        {
                            "post_id": post_id,
                            "status": "error",
                            "wordpress_changed": None if work_started else False,
                            **({"effects_unknown": True} if work_started else {}),
                            "error": str(exc)[:240],
                        }
                    )
            finally:
                if receipt_apply_timings is not None:
                    receipt_apply_timings[post_id] = round((time.monotonic() - attempt_started_at) * 1000)
                if not dry_run and not work_started:
                    session_budget.release_reservation(
                        root, post_id, config, owner_id=owner_id
                    )
    finally:
        if previous_batch is None:
            os.environ.pop("UNICORNIO_BATCH_ID", None)
        else:
            os.environ["UNICORNIO_BATCH_ID"] = previous_batch
        if previous_stage is None:
            os.environ.pop("UNICORNIO_BATCH_STAGE", None)
        else:
            os.environ["UNICORNIO_BATCH_STAGE"] = previous_stage

    summary = {
        "schema_version": batch["schema_version"],
        "batch_id": batch_id,
        **({"disposition_only": True} if disposition_only is not None else {}),
        "count": len(batch["items"]),
        "processed": len(outcomes),
        "ready": sum(1 for item in outcomes if item.get("status") == "ready"),
        "lock_blocked": sum(1 for item in outcomes if item.get("status") == "lock_blocked"),
        "partial": sum(1 for item in outcomes if item.get("status") == "partial"),
        "noop": sum(1 for item in outcomes if item.get("status") == "noop"),
        "preflight_blocked": sum(1 for item in outcomes if item.get("status") == "preflight_blocked"),
        "preflight_errors": sum(1 for item in outcomes if item.get("status") == "preflight_error"),
        "needs_retry": sum(1 for item in outcomes if item.get("status") == "needs_retry"),
        "needs_rework": sum(
            1 for item in outcomes if item.get("status") == "needs_rework"
        ),
        "errors": sum(item.get("status") in {"error", "integrity_blocked"} for item in outcomes),
        "integrity_blocked": sum(item.get("status") == "integrity_blocked" for item in outcomes),
        "quarantined": sum(1 for item in outcomes if item.get("status") == "quarantined"),
        "stopped": stopped,
        **({"stop_budget": stop_budget} if stop_budget is not None else {}),
        "remaining_post_ids": list(dict.fromkeys([*disposition_deferred, *remaining])),
        "posts": outcomes,
        "session": session_budget.status(root, config),
    }
    if not stopped and not summary["errors"] and disposition_only is None:
        local_deferrals = [row for row in outcomes if row.get("error_code") == "apply_time_deferred"]
        if local_deferrals:
            summary["continuation"] = {
                "action": "continue_distinct_if_admitted",
                "local_deferred_post_ids": [row["post_id"] for row in local_deferrals],
                "reconcile_before_retry_post_ids": [
                    row["post_id"] for row in local_deferrals if row.get("wordpress_changed") is None
                ],
                "cycle_stop": False,
            }
    _cli_mod()._write_audit(
        root / "work" / "batches" / batch_id / "apply.manifest.json", summary
    )
    return summary


def _safe_provider_stage_details(report: dict[str, Any]) -> dict[str, Any]:
    """Allow-list bounded DDGS stage telemetry; never copy URLs or bodies."""
    empty = {
        "failure_stage": "",
        "outcome": "",
        "results_verified": False,
        "request_observations": [],
    }
    if report.get("backend") != "duckduckgo":
        return empty
    stages = {"vqd_bootstrap", "image_search"}
    outcomes = {
        "not_started", "budget_exhausted", "provider_unavailable",
        "results_found", "verified_no_results",
    }
    failure_stage = str(report.get("failure_stage") or "")
    outcome = str(report.get("outcome") or "")
    observations = []
    raw_observations = report.get("request_observations")
    if isinstance(raw_observations, (list, tuple)):
        for row in raw_observations[:2]:
            if not isinstance(row, dict) or row.get("stage") not in stages:
                continue
            try:
                status = max(0, min(599, int(row.get("http_status") or 0)))
            except (TypeError, ValueError, OverflowError):
                status = 0
            observation = {"stage": row["stage"], "http_status": status}
            content_type = str(row.get("content_type") or "").split(";", 1)[0].lower()
            if re.fullmatch(r"[a-z0-9.+-]{1,40}/[a-z0-9.+-]{1,40}", content_type):
                observation["content_type"] = content_type
            try:
                body_bytes = max(0, min(10_000_000, int(row.get("body_bytes"))))
            except (TypeError, ValueError, OverflowError):
                body_bytes = None
            if body_bytes is not None:
                observation["body_bytes"] = body_bytes
            if isinstance(row.get("challenge_marker_present"), bool):
                observation["challenge_marker_present"] = row["challenge_marker_present"]
            observations.append(observation)
    cooldown_reason = str(report.get("cooldown_reason") or "")
    if cooldown_reason != "bot_challenge_suspected":
        cooldown_reason = ""
    skip_reason = str(report.get("skip_reason") or "")
    if skip_reason not in {"cooldown", "attempt_in_progress", "state_unavailable"}:
        skip_reason = ""

    def _bounded_seconds(key: str) -> int:
        try:
            return max(0, min(86400, int(report.get(key) or 0)))
        except (TypeError, ValueError, OverflowError):
            return 0
    return {
        "failure_stage": failure_stage if failure_stage in stages else "",
        "outcome": outcome if outcome in outcomes else "",
        "results_verified": bool(report.get("results_verified")),
        "request_observations": observations,
        "cooldown_reason": cooldown_reason,
        "cooldown_seconds": _bounded_seconds("cooldown_seconds"),
        "cooldown_remaining_seconds": _bounded_seconds("cooldown_remaining_seconds"),
        "skip_reason": skip_reason,
        "recovery_probe_remaining_seconds": max(
            0, min(900, _bounded_seconds("recovery_probe_remaining_seconds"))
        ),
    }


def _emit_engine_health(
    root: str | Path,
    reports: dict[str, dict[str, Any]] | None,
    *,
    query: str = "",
) -> None:
    """Telemetria POR ENGINE tentada: status, bytes, objetos parseados e motivo.

    Antes só existia evento para a engine que ENTREGAVA candidato: uma engine que
    parou de funcionar (Google devolvendo a página "ative o JavaScript") sumia da
    telemetria sem deixar rastro — foi assim que o Google ficou meses fora do ar
    contado como "rate-limit". O evento é separado do funil
    (``media_engine_yield``) para não inflar ``discovered`` do agregador.
    """
    if not reports:
        return
    from .observability import append_telemetry

    try:
        for engine, relatorio in reports.items():
            if not isinstance(relatorio, dict):
                continue
            stage_details = _cli_mod()._safe_provider_stage_details(relatorio)
            append_telemetry(
                root, "media_engine_health",
                engine=str(engine),
                query=str(query or "")[:200],
                http_status=int(relatorio.get("http_status") or 0),
                html_bytes=int(relatorio.get("html_bytes") or 0),
                objects_parsed=int(relatorio.get("objects_parsed") or 0),
                candidates=int(relatorio.get("candidates") or 0),
                pair_unresolved=int(relatorio.get("pair_unresolved") or 0),
                failure_kind=str(relatorio.get("failure_kind") or ""),
                **stage_details,
                final_domain=_cli_mod().diagnostic_url_domain(relatorio.get("final_url")),
                consent_detected=bool(relatorio.get("consent_detected")),
                consent_handled=bool(relatorio.get("consent_handled")),
                captcha_detected=bool(relatorio.get("captcha_detected")),
                unusual_traffic_detected=bool(relatorio.get("unusual_traffic_detected")),
                parser_version=int(relatorio.get("parser_version") or 0),
            )
    except Exception:  # noqa: BLE001 - telemetria nunca quebra a busca
        pass


def _v1_previous_rejected_urls(root: Path, item: dict[str, Any], config: Any) -> set[str]:
    """Bounded, advisory exclusions from the last real apply, for the same target."""
    from .media.vision_cache import vision_model_identity

    post_id = int(item["post_id"])
    audit = root / "backups" / str(post_id) / "apply.latest.json"
    try:
        stat = audit.stat()
        if not 0 <= time.time() - stat.st_mtime <= 6 * 3600 or stat.st_size > 2_000_000:
            return set()
        previous = json.loads(audit.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return set()
    if not isinstance(previous, dict) or previous.get("post_id") != post_id or previous.get("dry_run"):
        return set()
    model_identity = vision_model_identity(
        str(getattr(config, "vision_base_url", "")), str(getattr(config, "vision_model", ""))
    )
    subject = str(item["subject"]).strip().casefold()
    target_id = str(item.get("recovery_target_id") or "")
    results = previous.get("media_plan_results")
    if not isinstance(results, list):
        return set()
    hashes: set[str] = set()
    for result in results[:20]:
        if not isinstance(result, dict) or result.get("reason_code") != "subject_mismatch":
            continue
        evidence = result.get("vision_evidence")
        if (
            not isinstance(evidence, dict) or evidence.get("verdict") != "reject"
            or str(evidence.get("subject") or "").strip().casefold() != subject
            or evidence.get("image_role") != "inline"
            or evidence.get("model_identity") != model_identity
            or str(result.get("target_id") or "") != target_id
        ):
            continue
        value = str(result.get("candidate_url_sha256") or "")
        if re.fullmatch(r"[0-9a-f]{64}", value):
            hashes.add(value)
    return hashes


def _resolve_media_batch(
    client: WordPressClient,
    config: Any,
    root: Path,
    batch: dict[str, Any],
    *,
    full: bool = False,
    allow_reuse: bool = True,
    excluded_urls: dict[int, set[str]] | None = None,
    excluded_source_page_urls: dict[int, set[str]] | None = None,
    excluded_fingerprints: dict[int, set[str]] | None = None,
    excluded_url_hashes: dict[int, set[str]] | None = None,
    excluded_source_page_url_hashes: dict[int, set[str]] | None = None,
    attempt_id: str = "",
    v1_visual_fallback: bool = False,
    v1_recovery_deadline: float | None = None,
    persist_artifacts: bool = True,
) -> dict[str, Any]:
    """Resolve media for all posts without another Hermes/LLM turn.

    Search discovery is parallelized by ``search_web_images_batch``. The
    expensive/safety-sensitive enrichment remains deterministic and isolated
    per post: source-page proof, relevance, pHash and local-library reuse.
    The result is a media plan input for the editorial batch; it never uploads
    or mutates WordPress.
    """
    from .media.search import (
        FAILURE_KINDS_TRANSITORIOS,
        http_request_count,
        reset_http_request_count,
        search_web_images_batch,
        search_engine_strategy,
        summarize_engine_reports,
    )
    from .observability import append_telemetry
    from .media.diagnostics import (
        measure_media_capacity,
        sanitize_candidate_diagnostic,
        summarize_candidate_diagnostics,
    )

    posts = batch["posts"]
    from .pipeline_v2.quarantine import assert_post_not_quarantined

    for item in posts:
        assert_post_not_quarantined(
            root, int(item["post_id"]), operation="media_resolve_batch"
        )
    excluded_urls = excluded_urls or {}
    excluded_source_page_urls = excluded_source_page_urls or {}
    excluded_fingerprints = excluded_fingerprints or {}
    excluded_url_hashes = excluded_url_hashes or {}
    excluded_source_page_url_hashes = excluded_source_page_url_hashes or {}
    media_source_policy = str(getattr(config, "media_source_policy", "strict"))
    recovery_enabled = v1_visual_fallback and media_source_policy == "credit_only"
    attempt_id = attempt_id or (str(batch["batch_id"]) if recovery_enabled else "")
    if recovery_enabled:
        excluded_url_hashes = {
            **excluded_url_hashes,
            **{
                int(row["post_id"]): (
                    excluded_url_hashes.get(int(row["post_id"]), set())
                    | _cli_mod()._v1_previous_rejected_urls(root, row, config)
                )
                for row in posts
                if row.get("role") != "featured" and row.get("featured_required") is not True
            },
        }
    reuse_by_post: dict[int, list[dict]] = {}
    pending_reuse_by_post: dict[int, list[dict]] = {}
    needed_web_by_post: dict[int, int] = {}
    candidate_capacity_by_post: dict[int, int] = {}
    searchable = []
    for item in posts:
        post_id = int(item["post_id"])
        reuse_options = {"visual_before_relevance": True} if (
            v1_visual_fallback and media_source_policy == "credit_only"
        ) else {}
        reuse = _cli_mod()._reuse_from_library(
            client, root, str(item["subject"]), limit=int(item["needed"]), **reuse_options,
        ) if allow_reuse else []
        blocked_urls = excluded_urls.get(post_id, set()) | set(item.get("excluded_direct_image_urls") or [])
        blocked_source_page_urls = excluded_source_page_urls.get(post_id, set())
        blocked_fingerprints = excluded_fingerprints.get(post_id, set())
        blocked_url_hashes = excluded_url_hashes.get(post_id, set())
        blocked_source_page_url_hashes = excluded_source_page_url_hashes.get(post_id, set())
        existing_urls = set(item.get("existing_media_urls") or [])
        existing_fingerprints = set((item.get("existing_media_phashes") or {}).values())
        reuse = [
            asset for asset in reuse
            if asset.get("media_id") not in (item.get("existing_media_ids") or ())
            and str(asset.get("url") or asset.get("media_url") or "") not in blocked_urls
            and str(asset.get("source") or asset.get("source_page_url") or "") not in blocked_source_page_urls
            and hashlib.sha256(str(asset.get("url") or asset.get("media_url") or "").encode("utf-8")).hexdigest() not in blocked_url_hashes
            and hashlib.sha256(str(asset.get("source") or asset.get("source_page_url") or "").encode("utf-8")).hexdigest() not in blocked_source_page_url_hashes
            and str(asset.get("url") or asset.get("media_url") or "") not in existing_urls
            and not blocked_fingerprints.intersection({str(asset.get("phash") or ""), str(asset.get("sha256") or "")})
            and not existing_fingerprints.intersection({str(asset.get("phash") or ""), str(asset.get("sha256") or "")})
        ]
        # A historical library match is not current-use authorization. Re-run
        # source membership, subject relevance and duplicate checks before it
        # can consume capacity or suppress external discovery.
        reuse_candidates = [
            {
                **asset,
                "candidate_id": f"library-{asset.get('media_id') or index}",
                "direct_image_url": str(asset.get("url") or ""),
                "source_page_url": str(asset.get("source") or ""),
                "media_library_id": asset.get("media_id"),
                "usable": True,
                "engine": "library_reuse",
                "query": str(item["query"] or item["subject"]),
            }
            for index, asset in enumerate(reuse)
        ]
        reuse_accepted, _reuse_rejected, _reuse_deferred = _cli_mod()._enriquecer_candidatos(
            reuse_candidates,
            subject=str(item["subject"]),
            termo=str(item["query"] or item["subject"]),
            verify=True,
            root=root,
            capacity=int(item["needed"]),
            existing_media_urls=item.get("existing_media_urls") or [],
            existing_media_phashes=item.get("existing_media_phashes") or {},
            excluded_urls=blocked_urls,
            excluded_source_page_urls=blocked_source_page_urls,
            excluded_fingerprints=blocked_fingerprints,
            excluded_url_hashes=blocked_url_hashes,
            excluded_source_page_url_hashes=blocked_source_page_url_hashes,
            emit_terminal=False,
            url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
            attempt_id=attempt_id,
            role=str(item.get("role") or ""),
            media_source_policy=media_source_policy,
            v1_visual_fallback=v1_visual_fallback,
        )
        pending_by_id = {
            candidate["candidate_id"]: candidate for candidate in reuse_accepted
            if (candidate.get("evidence") or {}).get("verdict") == "vision_pending"
        }
        # Keep the original index-first lookup order. Text score is not a
        # suitable priority for provisionals that have not been seen by Vision.
        pending_reuse_by_post[post_id] = [
            pending_by_id[candidate["candidate_id"]] for candidate in reuse_candidates
            if candidate["candidate_id"] in pending_by_id
        ]
        reuse = [
            candidate for candidate in reuse_accepted
            if candidate.get("valid") is True
            and (candidate.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
        ]
        reuse_by_post[post_id] = reuse
        needed_web_by_post[post_id] = max(0, int(item["needed"]) - len(reuse))
        try:
            requested_reserve = max(0, int(item.get("replacement_reserve") or 0))
        except (TypeError, ValueError, OverflowError):
            requested_reserve = 0
        reserve = min(_cli_mod().MEDIA_CANDIDATE_REPLACEMENT_RESERVE, requested_reserve)
        candidate_capacity_by_post[post_id] = (
            needed_web_by_post[post_id] + reserve
            if int(item["needed"]) > 0
            else 0
        )
        if candidate_capacity_by_post[post_id] > 0:
            searchable.append(item)
    queries = [str(item["query"] or item["subject"]) for item in searchable]
    limit = max((
        max(int(item["limit"]), candidate_capacity_by_post[int(item["post_id"])])
        for item in searchable
    ), default=1)
    first = searchable[0] if searchable else posts[0]
    spec_by_query = {str(item["query"] or item["subject"]): item for item in searchable}
    memo_by_query = {query: {} for query in queries}
    accepted_candidates_by_query: dict[str, list[dict[str, Any]]] = {query: [] for query in queries}

    def accept(novos: list[dict], query: str) -> int:
        spec = spec_by_query.get(str(query))
        if not spec:
            return 0
        post_id = int(spec["post_id"])
        blocked_urls = excluded_urls.get(post_id, set()) | set(spec.get("excluded_direct_image_urls") or [])
        blocked_source_page_urls = excluded_source_page_urls.get(post_id, set())
        blocked_fingerprints = excluded_fingerprints.get(post_id, set())
        blocked_url_hashes = excluded_url_hashes.get(post_id, set())
        blocked_source_page_url_hashes = excluded_source_page_url_hashes.get(post_id, set())
        novos = [
            candidate for candidate in novos
            if str(candidate.get("direct_image_url") or "") not in blocked_urls
            and str(candidate.get("source_page_url") or candidate.get("source") or "") not in blocked_source_page_urls
            and hashlib.sha256(str(candidate.get("direct_image_url") or "").encode("utf-8")).hexdigest() not in blocked_url_hashes
            and hashlib.sha256(str(candidate.get("source_page_url") or candidate.get("source") or "").encode("utf-8")).hexdigest() not in blocked_source_page_url_hashes
            and not blocked_fingerprints.intersection({
                str(candidate.get("phash") or ""),
                str(candidate.get("sha256") or ""),
                str(candidate.get("visual_group_id") or ""),
            })
        ]
        aprovados, _rejeitados, _deferidos = _cli_mod()._enriquecer_candidatos(
            novos,
            subject=str(spec["subject"]),
            termo=str(spec["query"]),
            verify=True,
            root=root,
            capacity=candidate_capacity_by_post[post_id],
            enriched_cache=memo_by_query[str(query)],
            post_id=post_id,
            existing_media_urls=spec.get("existing_media_urls") or [],
            existing_media_phashes=spec.get("existing_media_phashes") or {},
            excluded_urls=blocked_urls,
            excluded_source_page_urls=blocked_source_page_urls,
            excluded_fingerprints=blocked_fingerprints,
            excluded_url_hashes=blocked_url_hashes,
            excluded_source_page_url_hashes=blocked_source_page_url_hashes,
            emit_terminal=False,
            url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
            attempt_id=attempt_id,
            role=str(spec.get("role") or ""),
            media_source_policy=media_source_policy,
            v1_visual_fallback=v1_visual_fallback,
        )
        accepted = [
            candidate for candidate in aprovados
            if (candidate.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
        ]
        accepted_candidates_by_query[str(query)] = [dict(candidate) for candidate in accepted]
        from .media.visual_hash import canonical_visual_representatives
        return len(canonical_visual_representatives(accepted_candidates_by_query[str(query)]))

    reset_http_request_count()
    search_budget = float(getattr(config, "media_operation_timeout_seconds", 180.0) or 0.0)
    search_deadline = time.monotonic() + search_budget if search_budget > 0 else None
    supplemental_queries = 0
    found = search_web_images_batch(
        queries,
        size=str(first.get("size") or "xga"),
        ratio=str(first.get("ratio") or "w"),
        limit=limit,
        timeout=config.http_timeout,
        engine=str(first.get("engine") or "auto"),
        accept=accept if searchable else None,
        budget_seconds=search_budget,
    )
    by_query = {str(row.get("query")): row.get("candidates") or [] for row in found}
    found_row_by_query = {str(row.get("query")): row for row in found}
    for row in found:
        _emit_engine_health(
            root, row.get("engine_reports") or {}, query=str(row.get("query") or "")
        )
    output: list[dict[str, Any]] = []
    vision_items: list[dict[str, Any]] = []
    total_candidates = 0
    total_rejected = 0
    for item in posts:
        post_id = int(item["post_id"])
        subject = str(item["subject"])
        needed = int(item["needed"])
        reuso = reuse_by_post[post_id]
        needed_web = needed_web_by_post[post_id]
        candidates = list(by_query.get(str(item["query"]), []))
        aprovados, rejeitados, deferidos = _cli_mod()._enriquecer_candidatos(
            candidates,
            subject=subject,
            termo=str(item["query"]),
            verify=True,
            root=root,
            capacity=candidate_capacity_by_post[post_id],
            enriched_cache=memo_by_query.get(str(item["query"]), {}),
            post_id=post_id,
            existing_media_urls=item.get("existing_media_urls") or [],
            existing_media_phashes=item.get("existing_media_phashes") or {},
            excluded_urls=excluded_urls.get(post_id, set()) | set(item.get("excluded_direct_image_urls") or []),
            excluded_source_page_urls=excluded_source_page_urls.get(post_id, set()),
            excluded_fingerprints=excluded_fingerprints.get(post_id, set()),
            excluded_url_hashes=excluded_url_hashes.get(post_id, set()),
            excluded_source_page_url_hashes=excluded_source_page_url_hashes.get(post_id, set()),
            url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
            attempt_id=attempt_id,
            role=str(item.get("role") or ""),
            media_source_policy=str(getattr(config, "media_source_policy", "strict")),
            v1_visual_fallback=v1_visual_fallback,
        )
        pending_reuse = pending_reuse_by_post[post_id]
        recovery: dict[str, Any] | None = None
        primary_urls = {
            str(candidate.get("direct_image_url") or candidate.get("url") or "")
            for candidate in [*aprovados, *pending_reuse]
        } - {""}
        missing_candidates = max(0, needed_web - len(primary_urls))
        time_left = search_deadline - time.monotonic() if search_deadline is not None else 0
        if v1_recovery_deadline is not None:
            time_left = min(time_left, v1_recovery_deadline - time.monotonic())
        # The alternative can supply only the unfilled candidate slots. A
        # provisional hit still needs pixel approval; do not launch another
        # query merely to replace provisionals or fill optional reserves.
        if (
            recovery_enabled and missing_candidates and time_left >= 1
            and item.get("role") != "featured" and item.get("featured_required") is not True
        ):
            title = str(item.get("article_title") or "").casefold()
            context = next(
                (term for term in ("gameplay", "trailer", "episódio", "personagem", "anime")
                 if re.search(rf"\b{term}\b", title) and term not in subject.casefold()),
                "",
            )
            query = " ".join(filter(None, (subject.strip()[:180], context, "imagens oficiais")))
            if query.casefold() != str(item["query"]).casefold():
                supplemental_queries += 1
                alternate = search_web_images_batch(
                    [query], size=str(item.get("size") or "xga"), ratio=str(item.get("ratio") or "w"),
                    limit=min(3, missing_candidates), timeout=min(config.http_timeout, time_left),
                    engine=str(item.get("engine") or "auto"), budget_seconds=min(30.0, time_left),
                )
                extra_row = alternate[0] if alternate else {}
                already_examined = {
                    str(candidate.get("direct_image_url") or candidate.get("url") or "")
                    for candidate in [*candidates, *pending_reuse, *reuso]
                } - {""}
                extras = list(extra_row.get("candidates") or [])
                extra_accepted, extra_rejected, extra_deferred = _cli_mod()._enriquecer_candidatos(
                    extras, subject=subject, termo=query, verify=True, root=root,
                    capacity=min(3, missing_candidates), post_id=post_id,
                    existing_media_urls=item.get("existing_media_urls") or [],
                    existing_media_phashes=item.get("existing_media_phashes") or {},
                    excluded_urls=(excluded_urls.get(post_id, set())
                                   | set(item.get("excluded_direct_image_urls") or []) | already_examined),
                    excluded_source_page_urls=excluded_source_page_urls.get(post_id, set()),
                    excluded_fingerprints=excluded_fingerprints.get(post_id, set()) | {
                        str(candidate["phash"]) for candidate in aprovados if candidate.get("phash")
                    },
                    excluded_url_hashes=excluded_url_hashes.get(post_id, set()),
                    excluded_source_page_url_hashes=excluded_source_page_url_hashes.get(post_id, set()),
                    url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
                    attempt_id=attempt_id, role=str(item.get("role") or ""),
                    media_source_policy=media_source_policy, v1_visual_fallback=True,
                )
                aprovados.extend(extra_accepted)
                rejeitados.extend(extra_rejected)
                deferidos.extend(extra_deferred)
                candidates.extend(extras)
                recovery = {
                    "query": query, "requested": min(3, missing_candidates),
                    "found": len(extras), "eligible_candidates": len(extra_accepted),
                    "completion_reason": str(extra_row.get("completion_reason") or "INCOMPLETE_PROVIDER"),
                }
                append_telemetry(
                    root, "media_recovery_search", post_id=post_id, attempt_id=attempt_id,
                    target_id=str(item.get("recovery_target_id") or ""), **recovery,
                )
        total_candidates += len(candidates)
        total_rejected += len(rejeitados)
        # A library lookup returned real candidates, not verified capacity.
        # Prefer bounded local candidates without suppressing web discovery.
        if pending_reuse:
            projected: dict[str, dict] = {}
            # Give the archive its first opportunity without crowding all
            # the bounded primary/reserve capacity with unassessed WP results.
            for candidate in [*pending_reuse[:1], *aprovados, *pending_reuse[1:]]:
                projected.setdefault(str(candidate.get("direct_image_url") or ""), candidate)
            compact_candidates = [_cli_mod()._media_candidate(candidate) for candidate in projected.values()]
        else:
            compact_candidates = [_cli_mod()._media_candidate(candidate) for candidate in aprovados]
        for index, candidate in enumerate(aprovados):
            if (
                candidate.get("needs_vision")
                and (candidate.get("evidence") or {}).get("verdict") != "vision_pending"
                and len(vision_items) < 20
            ):
                vision_items.append({
                    "candidate_id": f"{post_id}-{index}",
                    "post_id": post_id,
                    "image_url": str(candidate.get("direct_image_url") or ""),
                    "subject": subject,
                    "require_key_art": False,
                })
        # Relatório por post: a contagem deixa explícito em qual gate o funil
        # perdeu candidatos, sem expor bytes ou o payload completo da imagem.
        all_examined = pending_reuse + aprovados + rejeitados + deferidos
        diagnostic_groups = (
            ("accepted", pending_reuse + aprovados),
            ("rejected", rejeitados),
            ("deferred", deferidos),
        )
        candidate_order = {}
        for index, candidate in enumerate(candidates):
            candidate_id = str(candidate.get("candidate_id") or "")
            if candidate_id:
                candidate_order.setdefault(candidate_id, index)
        decision_by_object = {
            id(candidate): (
                "deferred" if (candidate.get("evidence") or {}).get("verdict") == "vision_pending" else decision
            )
            for decision, group in diagnostic_groups
            for candidate in group
        }
        diagnostic_candidates = sorted(
            all_examined,
            key=lambda candidate: candidate_order.get(
                str(candidate.get("candidate_id") or ""), len(candidate_order)
            ),
        )
        candidate_diagnostics = [
            sanitize_candidate_diagnostic(
                candidate,
                decision=decision_by_object.get(id(candidate), ""),
                attempt_id=attempt_id,
                role=str(item.get("role") or ""),
            )
            for candidate in diagnostic_candidates
        ]
        media_capacity = measure_media_capacity(
            reuso,
            diagnostic_candidates,
            required_total=needed,
            search_requested_web=needed_web,
        )
        candidate_diagnostic_summary = summarize_candidate_diagnostics(
            candidate_diagnostics,
            needed=media_capacity["media_required_web"],
            media_capacity=media_capacity,
        )
        candidate_verification_incomplete = any(
            not candidate.get("capacity_deferred")
            and bool((candidate.get("evidence") or {}).get("recoverable"))
            for candidate in deferidos
        )
        verdicts = [str((candidate.get("evidence") or {}).get("verdict") or "") for candidate in all_examined]
        distinct = {
            str(candidate.get("phash") or candidate.get("direct_image_url") or "")
            for candidate in aprovados
            if (candidate.get("phash") or candidate.get("direct_image_url"))
            and (candidate.get("evidence") or {}).get("verdict") != "vision_pending"
        }
        search_row = found_row_by_query.get(str(item["query"])) or {}
        engine_reports = search_row.get("engine_reports") or {}
        requested_engine = str(item.get("engine") or first.get("engine") or "auto")
        engine_strategy = search_engine_strategy(requested_engine)
        expected_engines = list(engine_strategy["expected_engines"])
        configured_engines = list(engine_strategy["execution_engines"])
        optional_engines = list(engine_strategy["optional_engines"])
        engines_disabled = list(engine_strategy["disabled_engines"])
        provider_config_valid = bool(engine_strategy["valid"])
        if needed_web <= 0:
            expected_engines = []
            configured_engines = []
            optional_engines = []
        if needed_web > 0:
            provider_health = search_row.get("engine_summary") or summarize_engine_reports(
                engine_reports,
                expected_engines=expected_engines,
                configured_engines=configured_engines,
            )
            provider_stop_reason = str(
                search_row.get("completion_reason")
                or provider_health.get("completion_reason")
                or "INCOMPLETE_PROVIDER"
            )
        else:
            # Reuse completou a necessidade sem consultar providers; isso não
            # deve aparecer como provider incompleto na telemetria.
            provider_health = {}
            provider_stop_reason = "NOT_REQUIRED"
        engines_attempted = tuple(
            [name for name in configured_engines if name in engine_reports]
            + sorted(set(engine_reports) - set(configured_engines))
        )
        from .media.visual_hash import canonical_visual_representatives
        accepted_count = len(canonical_visual_representatives(
            accepted_candidates_by_query.get(str(item["query"]), [])
        ))
        all_engines_reported = bool(
            expected_engines
            and all(name in engine_reports for name in expected_engines)
        )
        # Only a clean provider result proves exhaustion. A reported engine
        # with CAPTCHA/JS/parser drift is not a completed search strategy.
        verified_result_kinds = {"ok", "no_results_legitimate"}
        technical_failure_kinds = {
            "captcha", "js_required", "parser_schema_drift", "cooldown_skip",
            "bot_challenge_suspected",
        }
        non_verified_engine_failures = {
            str((engine_reports.get(name) or {}).get("failure_kind") or "")
            for name in expected_engines
            if str((engine_reports.get(name) or {}).get("failure_kind") or "")
            not in verified_result_kinds
        }
        all_engines_verified = bool(
            all_engines_reported and not non_verified_engine_failures
        )
        diagnostic_engines = configured_engines + sorted(
            set(engine_reports) - set(configured_engines)
        )
        provider_strategy_complete = bool(expected_engines and all_engines_verified)
        engine_diagnostics = {
            name: {
                "attempted": name in engine_reports,
                "required": name in expected_engines,
                "failure_kind": str((engine_reports.get(name) or {}).get("failure_kind") or "unknown"),
                "error": str((engine_reports.get(name) or {}).get("error") or "")[:200],
                "http_status": int((engine_reports.get(name) or {}).get("http_status") or 0),
                "objects_parsed": int((engine_reports.get(name) or {}).get("objects_parsed") or 0),
                "candidates": int((engine_reports.get(name) or {}).get("candidates") or 0),
                "usable_candidates": int((engine_reports.get(name) or {}).get("usable_candidates") or 0),
                "discovery_source_counts": dict(
                    (engine_reports.get(name) or {}).get("discovery_source_counts") or {}
                ),
                **_cli_mod()._safe_provider_stage_details(
                    engine_reports.get(name) or {}
                ),
            }
            for name in diagnostic_engines
        }
        next_fallback_engines = [
            name for name in configured_engines if name not in engine_reports
        ]
        technical_engine_failure = not provider_config_valid or bool(
            non_verified_engine_failures.intersection(technical_failure_kinds)
        ) or bool(
            non_verified_engine_failures - technical_failure_kinds - FAILURE_KINDS_TRANSITORIOS
        )
        transient_engine_failure = any(
            str((engine_reports.get(name) or {}).get("failure_kind") or "")
            in FAILURE_KINDS_TRANSITORIOS
            for name in expected_engines
        )
        budget_exhausted = any(
            str((engine_reports.get(name) or {}).get("failure_kind") or "")
            == "budget_exhausted"
            for name in expected_engines
        ) or provider_stop_reason == "STOPPED_BY_BUDGET"
        optional_engine_failures = {
            name: str((engine_reports.get(name) or {}).get("failure_kind") or "unknown")
            for name in optional_engines
            if name in engine_reports
            and str((engine_reports.get(name) or {}).get("failure_kind") or "unknown")
            not in verified_result_kinds
        }
        if needed_web <= 0:
            completion_reason = "NOT_REQUIRED"
            search_completed = True
        elif accepted_count >= candidate_capacity_by_post[post_id]:
            # A candidate-level quota can be met after every required provider
            # was already exhausted and verified. Preserve that stronger proof
            # so a later conversion/upload rejection can still use the
            # legitimate article-only exhaustion waiver. V2 may request a
            # small bounded replacement reserve; reaching only the base quota
            # while that reserve was not filled is not a completed strategy.
            completion_reason = (
                "EXHAUSTED_VERIFIED"
                if provider_stop_reason == "EXHAUSTED_VERIFIED" and all_engines_verified
                else "TARGET_REACHED"
            )
            search_completed = True
        elif (
            accepted_count >= needed_web
            and provider_stop_reason == "EXHAUSTED_VERIFIED"
            and all_engines_verified
        ):
            # All required providers were verified, even though they could not
            # fill the optional downstream replacement buffer.
            completion_reason = "EXHAUSTED_VERIFIED"
            search_completed = True
        elif candidate_verification_incomplete:
            completion_reason = "SOURCE_VERIFICATION_INCOMPLETE"
            search_completed = False
        elif budget_exhausted:
            completion_reason = "BUDGET_EXHAUSTED"
            search_completed = False
        elif transient_engine_failure:
            completion_reason = "PROVIDER_ERROR"
            search_completed = False
        elif all_engines_verified:
            completion_reason = "EXHAUSTED_VERIFIED"
            search_completed = True
        elif technical_engine_failure or all_engines_reported:
            completion_reason = "SEARCH_INCOMPLETE"
            search_completed = False
        elif expected_engines:
            completion_reason = "INTERRUPTED"
            search_completed = False
        else:
            completion_reason = "PROVIDER_ERROR"
            search_completed = False
        if recovery and (
            recovery["completion_reason"] != "EXHAUSTED_VERIFIED"
            or candidate_verification_incomplete
        ) and completion_reason == "EXHAUSTED_VERIFIED":
            # No new waiver: incomplete secondary traversal cannot be
            # presented as verified exhaustion of the combined discovery.
            completion_reason = "SEARCH_INCOMPLETE"
            search_completed = False
        candidates_attempted = len(aprovados) + len(rejeitados)
        candidates_remaining = max(0, len(candidates) - candidates_attempted)
        search_progress = {
            "completed": search_completed,
            # This is discovery evidence only.  The runtime replaces
            # ``exhausted`` after the media plan has been converted/uploaded
            # and final pHashes are available.
            "exhausted": False,
            "queries_attempted": int(needed_web > 0) + int(recovery is not None),
            **({"recovery": recovery} if recovery is not None else {}),
            "engines_attempted": list(engines_attempted),
            "engines_disabled": engines_disabled,
            "candidates_seen": len(candidates),
            "candidates_rejected": len(rejeitados),
            "distinct_valid_frames": len(distinct),
            "completion_reason": completion_reason,
            "coverage": {
                "version": 1,
                "query": str(item["query"]),
                "expected_engines": list(expected_engines),
                "required_engines": list(expected_engines),
                "configured_engines": list(configured_engines),
                "optional_engines": list(optional_engines),
                "attempted_engines": list(engines_attempted),
                "reported_engines": sorted(engine_reports),
                "engine_reports": engine_diagnostics,
                "optional_engine_failures": optional_engine_failures,
                "provider_health": provider_health,
                "provider_stop_reason": provider_stop_reason,
                "provider_config_valid": provider_config_valid,
                "invalid_engines": list(engine_strategy["invalid_engines"]),
                "capacity_reached": completion_reason == "TARGET_REACHED",
                # Provider traversal and source verification are independent
                # evidence dimensions. A candidate with an inconclusive source
                # must keep the overall query incomplete, but must not rewrite
                # healthy provider reports as an incomplete provider strategy.
                "provider_strategy_complete": provider_strategy_complete,
                "provider_queries_completed": int(provider_strategy_complete),
                # Compatibilidade com o contrato consumido por pipeline_v2:
                # somente a exaustão verificada pode provar a estratégia
                # completa e autorizar a reconciliação de coverage.
                "strategy_complete": bool(
                    completion_reason == "EXHAUSTED_VERIFIED"
                    and expected_engines
                    and all_engines_verified
                    and search_completed
                ),
                "engine_results": {
                    name: str((engine_reports.get(name) or {}).get("failure_kind") or "unknown")
                    for name in expected_engines
                },
                "provider_results": {
                    name: str((engine_reports.get(name) or {}).get("failure_kind") or "not_attempted")
                    for name in configured_engines
                },
                "next_fallback_engines": next_fallback_engines,
                "fallback_available": bool(next_fallback_engines),
                "technical_failures": sorted(non_verified_engine_failures),
                "planned_queries": int(needed_web > 0) + int(recovery is not None),
                "completed_queries": (
                    int(needed_web > 0 and search_completed)
                    + int(bool(recovery) and recovery["completion_reason"] == "EXHAUSTED_VERIFIED")
                ),
                "verified": completion_reason == "EXHAUSTED_VERIFIED",
                "accepted_visual_representatives": accepted_count,
                "candidate_capacity": candidate_capacity_by_post[post_id],
                "replacement_reserve_requested": max(
                    0, candidate_capacity_by_post[post_id] - needed_web
                ),
                "candidate_verification_incomplete": candidate_verification_incomplete,
            },
        }
        append_telemetry(
            root,
            "media_search_query_summary",
            post_id=post_id,
            role=str(item.get("role") or ""),
            attempt_id=str(attempt_id or "")[:64],
            query_id=hashlib.sha256(str(item["query"]).casefold().encode("utf-8", "ignore")).hexdigest()[:16],
            query=str(item["query"])[:200],
            results_found=len(candidates),
            candidates_attempted=candidates_attempted,
            candidates_remaining=candidates_remaining,
            accepted=accepted_count,
            completion_reason=completion_reason,
            completed=search_completed,
            provider_stop_reason=provider_stop_reason,
            providers_reported=len(provider_health.get("reported_engines") or []),
            providers_completed=len(provider_health.get("completed_engines") or []),
            provider_failures=int(provider_health.get("provider_failures") or 0),
            transient_provider_failures=int(provider_health.get("transient_failures") or 0),
            provider_failure_kinds=provider_health.get("failure_kinds") or {},
            providers_missing=provider_health.get("missing_engines") or [],
        )
        append_telemetry(
            root,
            "media_search_summary",
            post_id=post_id,
            role=str(item.get("role") or ""),
            attempt_id=str(attempt_id or "")[:64],
            query_id=hashlib.sha256(str(item["query"]).casefold().encode("utf-8", "ignore")).hexdigest()[:16],
            required=needed,
            found=len(candidates),
            with_source=sum(bool(str(candidate.get("source_page_url") or "").strip()) for candidate in all_examined),
            source_verified=sum(
                bool(candidate.get("valid")) and candidate.get("provenance_mode") != "credit_only"
                for candidate in all_examined
            ),
            source_mismatch=verdicts.count("source_mismatch"),
            missing_source_page=verdicts.count("unresolved_source") + verdicts.count("missing_source_page"),
            relevance_match=verdicts.count("deterministic_match"),
            credit_only_accepted=verdicts.count("credit_only_accepted"),
            relevance_ambiguous=verdicts.count("ambiguous"),
            relevance_reject=verdicts.count("reject"),
            duplicate_frame=verdicts.count("duplicate_frame") + verdicts.count("duplicate_existing_frame"),
            vision_approved=0,
            vision_rejected=0,
            vision_input_unavailable=0,
            distinct=len(distinct),
            discovery_approved=len(reuso) + sum(
                (candidate.get("evidence") or {}).get("verdict") != "vision_pending"
                for candidate in aprovados
            ),
            deterministic_match=verdicts.count("deterministic_match"),
            ambiguous=verdicts.count("ambiguous"),
            downloaded=0,
            converted=0,
            uploaded=0,
            candidate_diagnostics=candidate_diagnostics[:20],
            candidate_diagnostic_summary=candidate_diagnostic_summary,
        )
        output.append({
            "post_id": post_id,
            "subject": subject,
            "role": str(item.get("role") or ""),
            "featured_required": bool(item.get("featured_required", True)),
            "needed": needed,
            "required_inline_images": item.get("required_inline_images"),
            "inline_deficit": item.get("inline_deficit"),
            "replacement_reserve": max(
                0, candidate_capacity_by_post[post_id] - needed_web
            ),
            "reuse": reuso,
            "needed_web": needed_web,
            "candidates": compact_candidates[:candidate_capacity_by_post[post_id]],
            "deferred": len(deferidos),
            "rejected": len(rejeitados),
            "candidate_diagnostics": candidate_diagnostics[:20],
            "candidate_diagnostic_summary": candidate_diagnostic_summary,
            "audit_candidates": all_examined,
            "search": search_progress,
        })
    result = {
        "schema_version": batch["schema_version"],
        "batch_id": batch["batch_id"],
        "count": len(output),
        "posts": output,
        **({"rejected_posts": batch["rejected_posts"]} if batch.get("rejected_posts") else {}),
        "vision_items": vision_items,
        "economics": {
            "posts": len(output),
            "attempt_id": str(attempt_id or "")[:64],
            "search_queries": len(queries) + supplemental_queries,
            "external_http_requests": http_request_count(),
            "candidates_examined": total_candidates,
            "candidates_rejected": total_rejected,
            "llm_requests": 0,
            "tool_calls": 1,
        },
    }
    append_telemetry(
        root,
        "media_resolve_batch",
        batch_size=len(output),
        posts=len(output),
        attempt_id=str(attempt_id or "")[:64],
        search_queries=len(queries) + supplemental_queries,
        external_http_requests=http_request_count(),
        candidates_examined=total_candidates,
        candidates_rejected=total_rejected,
        llm_requests=0,
        tool_calls=1,
    )
    if persist_artifacts:
        audit_payload = {
            **result,
            "posts": [
                {**post, "audit_candidates": post["audit_candidates"]}
                for post in output
            ],
        }
        audit = _cli_mod()._write_audit(
            root / "work" / "batches" / batch["batch_id"] / "media.manifest.json",
            audit_payload,
        )
        if batch.get("rejected_posts") and not audit:
            raise _cli_mod().WorkflowError("não foi possível persistir as rejeições de mídia do lote")
        result["audit"] = audit
        if vision_items:
            result["vision_batch_file"] = _cli_mod()._write_audit(
                root / "work" / "batches" / batch["batch_id"] / "vision.input.json",
                {
                    "schema_version": batch["schema_version"],
                    "batch_id": batch["batch_id"],
                    "items": vision_items,
                },
            )
    if not full:
        result["posts"] = [
            {key: value for key, value in post.items() if key != "audit_candidates"}
            for post in output
        ]
    return result


def _resolve_media_targets_batch(
    client: WordPressClient,
    config: Any,
    root: Path,
    batch: dict[str, Any],
    *,
    full: bool = False,
    allow_reuse: bool = True,
    excluded_urls: dict[int, set[str]] | None = None,
    excluded_source_page_urls: dict[int, set[str]] | None = None,
    excluded_fingerprints: dict[int, set[str]] | None = None,
    excluded_url_hashes: dict[int, set[str]] | None = None,
    excluded_source_page_url_hashes: dict[int, set[str]] | None = None,
    attempt_id: str = "",
    v1_visual_fallback: bool = False,
) -> dict[str, Any]:
    """Resolve listicle media per item/H2, preserving each target boundary."""
    posts = batch.get("posts") or []
    output_by_id: dict[int, dict[str, Any]] = {}
    all_vision_items: list[dict[str, Any]] = []
    recovery_budget = float(getattr(config, "media_operation_timeout_seconds", 180.0) or 0.0)
    recovery_deadline = time.monotonic() + recovery_budget if recovery_budget > 0 else None
    economics = {
        "posts": len(posts),
        "search_queries": 0,
        "external_http_requests": 0,
        "candidates_examined": 0,
        "candidates_rejected": 0,
        "llm_requests": 0,
        "tool_calls": 1,
    }

    def resolve_flat(rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        resolved = _cli_mod()._resolve_media_batch(
            client,
            config,
            root,
            {"schema_version": batch["schema_version"], "batch_id": batch["batch_id"], "posts": rows},
            full=True,
            persist_artifacts=False,
            allow_reuse=allow_reuse,
            excluded_urls=excluded_urls,
            excluded_source_page_urls=excluded_source_page_urls,
            excluded_fingerprints=excluded_fingerprints,
            excluded_url_hashes=excluded_url_hashes,
            excluded_source_page_url_hashes=excluded_source_page_url_hashes,
            attempt_id=attempt_id,
            v1_visual_fallback=v1_visual_fallback,
        )
        for row in resolved.get("posts") or []:
            if isinstance(row, dict) and isinstance(row.get("post_id"), int):
                output_by_id[int(row["post_id"])] = row
        all_vision_items.extend(
            row for row in (resolved.get("vision_items") or []) if isinstance(row, dict)
        )
        for key in ("search_queries", "external_http_requests", "candidates_examined", "candidates_rejected"):
            economics[key] += int((resolved.get("economics") or {}).get(key) or 0)

    resolve_flat([row for row in posts if not row.get("targets")])
    for post in posts:
        targets = post.get("targets")
        if not isinstance(targets, list):
            continue
        target_outputs: list[dict[str, Any]] = []
        target_search: list[dict[str, Any]] = []
        for target in targets:
            target_id = str(target["target_id"])
            target_role = str(target["role"])
            subject = str(target["subject"])
            query = str(target["query"])
            target_reserve = int(target.get("replacement_reserve") or 0)
            request = {
                "post_id": int(post["post_id"]),
                "subject": subject,
                "query": query,
                "article_title": str(post.get("article_title") or ""),
                "needed": 1,
                "limit": min(10, max(3, 1 + target_reserve)),
                "size": str(post.get("size") or "xga"),
                "ratio": str(post.get("ratio") or "w"),
                "engine": str(post.get("engine") or "auto"),
                "role": target_role,
                "recovery_target_id": target_id,
                "featured_required": target_role == "featured",
                "replacement_reserve": target_reserve,
                "existing_media_ids": post.get("existing_media_ids") or [],
                "existing_media_urls": post.get("existing_media_urls") or [],
                "existing_media_phashes": post.get("existing_media_phashes") or {},
                "excluded_direct_image_urls": post.get("excluded_direct_image_urls") or [],
            }
            resolved = _cli_mod()._resolve_media_batch(
                client,
                config,
                root,
                {
                    "schema_version": batch["schema_version"],
                    "batch_id": batch["batch_id"],
                    "posts": [request],
                },
                full=True,
                persist_artifacts=False,
                allow_reuse=allow_reuse,
                excluded_urls=excluded_urls,
                excluded_source_page_urls=excluded_source_page_urls,
                excluded_fingerprints=excluded_fingerprints,
                excluded_url_hashes=excluded_url_hashes,
                excluded_source_page_url_hashes=excluded_source_page_url_hashes,
                attempt_id=f"{attempt_id or batch['batch_id']}:{target_id}"[:64],
                v1_visual_fallback=v1_visual_fallback,
                v1_recovery_deadline=recovery_deadline,
            )
            child_economics = resolved.get("economics") or {}
            economics["search_queries"] += int(child_economics.get("search_queries") or 0)
            economics["external_http_requests"] += int(child_economics.get("external_http_requests") or 0)
            economics["candidates_examined"] += int(child_economics.get("candidates_examined") or 0)
            economics["candidates_rejected"] += int(child_economics.get("candidates_rejected") or 0)
            row = next(
                (entry for entry in (resolved.get("posts") or []) if isinstance(entry, dict)),
                {},
            )
            id_map: dict[str, str] = {}

            def project_candidates(name: str) -> list[dict[str, Any]]:
                projected: list[dict[str, Any]] = []
                for index, raw_candidate in enumerate(row.get(name) or []):
                    if not isinstance(raw_candidate, dict):
                        continue
                    candidate = dict(raw_candidate)
                    original_id = str(candidate.get("candidate_id") or f"candidate-{index + 1}")
                    candidate_id = f"{target_id}--{original_id}"
                    id_map[original_id] = candidate_id
                    candidate.update({
                        "candidate_id": candidate_id,
                        "target_id": target_id,
                        "role": target_role,
                        "subject": subject,
                        "search_query": query,
                    })
                    for key in (
                        "paragraph_index", "placement", "item_identity", "item_title",
                        "item_group", "item_number", "section_heading", "section_slot",
                        "html_position",
                    ):
                        if key in target:
                            candidate[key] = target[key]
                    projected.append(candidate)
                return projected

            reused = project_candidates("reuse")
            candidates = project_candidates("candidates")
            audit_candidates = project_candidates("audit_candidates")
            for raw_vision in resolved.get("vision_items") or []:
                if not isinstance(raw_vision, dict):
                    continue
                vision = dict(raw_vision)
                original_id = str(vision.get("candidate_id") or "")
                vision["candidate_id"] = id_map.get(original_id, f"{target_id}--{original_id}")
                vision["post_id"] = int(post["post_id"])
                vision["subject"] = subject
                vision["target_id"] = target_id
                all_vision_items.append(vision)
            target_output = {
                **target,
                "reuse": reused,
                "candidates": candidates,
                "audit_candidates": audit_candidates,
                "search": row.get("search") or {},
                "candidate_diagnostics": row.get("candidate_diagnostics") or [],
                "candidate_diagnostic_summary": row.get("candidate_diagnostic_summary") or {},
            }
            target_outputs.append(target_output)
            target_search.append({
                "target_id": target_id,
                "subject": subject,
                "query": query,
                **(dict(row.get("search") or {})),
            })
        output_by_id[int(post["post_id"])] = {
            key: value for key, value in post.items() if key != "targets"
        } | {
            "targets": target_outputs,
            "target_search": target_search,
            "candidate_diagnostic_summary": {
                "targets": len(target_outputs),
                "accepted": sum(len(row["reuse"]) + len(row["candidates"]) for row in target_outputs),
            },
        }

    output = [output_by_id[int(post["post_id"])] for post in posts]
    result: dict[str, Any] = {
        "schema_version": batch["schema_version"],
        "batch_id": batch["batch_id"],
        "count": len(output),
        "posts": output,
        **({"rejected_posts": batch["rejected_posts"]} if batch.get("rejected_posts") else {}),
        "vision_items": all_vision_items,
        "economics": economics,
    }
    audit = _cli_mod()._write_audit(
        root / "work" / "batches" / batch["batch_id"] / "media.manifest.json",
        result,
    )
    if batch.get("rejected_posts") and not audit:
        raise _cli_mod().WorkflowError("não foi possível persistir as rejeições de mídia do lote")
    result["audit"] = audit
    if all_vision_items:
        result["vision_batch_file"] = _cli_mod()._write_audit(
            root / "work" / "batches" / batch["batch_id"] / "vision.input.json",
            {
                "schema_version": batch["schema_version"],
                "batch_id": batch["batch_id"],
                "items": all_vision_items,
            },
        )
    if not full:
        result["posts"] = [
            {
                **post,
                "targets": [
                    {key: value for key, value in target.items() if key != "audit_candidates"}
                    for target in post.get("targets") or []
                ],
            }
            for post in output
        ]
    return result


def _resolve_media_batch_dispatch(
    client: WordPressClient,
    config: Any,
    root: Path,
    batch: dict[str, Any],
    *,
    full: bool = False,
) -> dict[str, Any]:
    """Route listicle target envelopes through item-scoped discovery."""
    if not batch["posts"] and batch.get("rejected_posts"):
        result = {
            **batch, "status": "blocked", "count": 0, "vision_items": [],
        }
        result["audit"] = _cli_mod()._write_audit(
            root / "work" / "batches" / batch["batch_id"] / "media.manifest.json", result,
        )
        if not result["audit"]:
            raise _cli_mod().WorkflowError("não foi possível persistir as rejeições de mídia do lote")
        return result
    if getattr(config, "v1_original_cover_only", False):
        outdated = [
            str(post["post_id"]) for post in batch.get("posts") or []
            if post.get("featured_required") or post.get("role") == "featured"
            or any(target.get("role") == "featured" for target in post.get("targets") or [])
        ]
        if outdated:
            raise _cli_mod().WorkflowError(
                "stale_media_plan_requests_featured: regenerate media input for " + ", ".join(outdated)
            )
    resolver = (
        _cli_mod()._resolve_media_targets_batch
        if any(post.get("targets") for post in batch.get("posts") or [])
        else _cli_mod()._resolve_media_batch
    )
    return resolver(client, config, root, batch, full=full, v1_visual_fallback=True)
