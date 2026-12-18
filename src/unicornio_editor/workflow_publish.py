"""WordPress publishing, readback reconciliation, and uncertain-publication recovery."""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any

from . import workflow as _wf
from .backup import SnapshotStore, atomic_write_text
from .config import Config
from .editorial_schema import validate_editorial
from .language import editorial_language_report
from .manifest import (
    META_READY_MANIFEST,
    build_ready_manifest,
    manifest_hash,
    manifest_matches,
    parse_manifest,
    serialize_manifest,
)
from .media.relevance import iter_content_images
from .observability import append_telemetry
from .state import (
    META_READY_HASH,
    META_STATE,
    STATE_BLOCKED,
    STATE_PUBLISHED,
    STATE_READY,
    build_state_markers,
    read_state,
)
from .wordpress import WordPressClient, WordPressError


def publish_post(
    client: WordPressClient,
    config: Config,
    root: Path,
    post_id: int,
) -> dict[str, Any]:
    """Publish one post while excluding a concurrent editorial mutation."""
    _wf.assert_post_not_quarantined(root, post_id, operation="publish")
    with _wf._acquire_post_lock(root, config, post_id) as lock_handle:
        guarded_client = _wf._guard_post_client(client, lock_handle, root=root, post_id=post_id)
        return _publish_post_unlocked(guarded_client, config, root, post_id)


def _rest_empty_v1_work_state(post: dict[str, Any]) -> bool:
    """WordPress exposes unset string meta as empty, even on explicit V1 posts."""
    meta = post.get("meta")
    return (
        isinstance(meta, dict)
        and meta.get("_hermes_work_state") == ""
        and meta.get(META_STATE) in (STATE_READY, STATE_PUBLISHED)
    )


def _read_v2_work_state(
    post: dict[str, Any], *, allow_rest_empty_v1: bool | None = None,
) -> dict[str, Any] | None:
    meta = post.get("meta")
    if not isinstance(meta, dict):
        meta = {}
    raw = meta.get("_hermes_work_state")
    if raw is None or (allow_rest_empty_v1 and _rest_empty_v1_work_state(post)):
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        return {"state": "invalid"}
    return value if isinstance(value, dict) else {"state": "invalid"}


def _publish_v2_media_context(
    v2_state: dict[str, Any] | None,
    post: dict[str, Any],
    *,
    root: Path | None = None,
) -> dict[str, Any] | None:
    """Return fail-closed V2 media evidence for publisher checklist validation.

    ``inline.accepted`` is the verified working set, not necessarily the set
    written to the current WordPress body.  A valid normal-article layout
    reduction may preserve a bounded surplus as ``accepted_working_not_applied``;
    every applied asset still needs current HTML/readback and journal proof.
    """
    if v2_state is None:
        return None
    raw_media = v2_state.get("media")
    media = raw_media if isinstance(raw_media, dict) else {}
    raw_inline = media.get("inline")
    inline = raw_inline if isinstance(raw_inline, dict) else {}
    required = inline.get("required", 0)
    if not isinstance(required, int) or isinstance(required, bool) or required < 0:
        required = 0
    raw_accepted = inline.get("accepted")
    accepted_is_list = isinstance(raw_accepted, list)
    accepted = raw_accepted if accepted_is_list else []
    featured = media.get("featured")
    featured_is_mapping = isinstance(featured, dict)
    if not featured_is_mapping:
        featured = {}
    accepted = [item for item in accepted if isinstance(item, dict)]
    accepted_urls = {
        _wf._canonical_image_url(str(item.get("media_url") or ""))
        for item in accepted
        if str(item.get("media_url") or "").strip()
        and isinstance(item.get("media_id"), int)
        and not isinstance(item.get("media_id"), bool)
        and item["media_id"] > 0
    }
    current_urls = {
        _wf._canonical_image_url(str(item.get("src") or ""))
        for item in iter_content_images(_wf._raw_content(post))
        if str(item.get("src") or "").strip()
    }
    current_featured_id = post.get("featured_media")
    featured_matches = (
        isinstance(current_featured_id, int)
        and not isinstance(current_featured_id, bool)
        and current_featured_id > 0
        and featured.get("status") == "valid"
        and featured.get("media_id") == current_featured_id
    )
    accepted_ids = {
        int(item["media_id"])
        for item in accepted
        if isinstance(item.get("media_id"), int)
        and not isinstance(item.get("media_id"), bool)
        and item["media_id"] > 0
    }
    applied_urls = accepted_urls & current_urls
    surplus_urls = accepted_urls - current_urls
    layout_policy = media.get("layout_policy")
    layout_policy = layout_policy if isinstance(layout_policy, dict) else {}
    target_ideal = layout_policy.get("target_ideal")
    target_effective = layout_policy.get("target_effective")
    try:
        from .pipeline_v2.media_layout import _layout_sha256

        layout_hash_valid = layout_policy.get("layout_sha256") == _layout_sha256(layout_policy)
    except (TypeError, ValueError, KeyError):
        layout_hash_valid = False
    reduction_authorized = (
        layout_policy.get("schema_version") == 2
        and layout_policy.get("policy") == "normal-article-layout-v2"
        and layout_policy.get("layout") == "normal_article"
        and isinstance(target_ideal, int)
        and not isinstance(target_ideal, bool)
        and isinstance(target_effective, int)
        and not isinstance(target_effective, bool)
        and target_ideal >= target_effective >= 1
        and target_effective == required
        and layout_policy.get("reduction_reason") == "layout_limited"
        and layout_hash_valid
    )
    reduction_limit = (
        max(0, int(target_ideal) - int(target_effective))
        if reduction_authorized else 0
    )
    surplus_authorized = (
        reduction_authorized
        and len(surplus_urls) <= reduction_limit
        and len(applied_urls) == int(target_effective)
    )
    journal_proof = False
    journal = None
    if root is not None:
        journal_path = Path(root) / "work" / "v2-journal" / f"{int(post.get('id') or 0)}.json"
        try:
            journal_value = json.loads(journal_path.read_text(encoding="utf-8"))
            journal = journal_value if isinstance(journal_value, dict) else None
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            journal = None
    if surplus_urls:
        apply_records = journal.get("apply_media_records") if isinstance(journal, dict) else None
        media_records = journal.get("media_records") if isinstance(journal, dict) else None
        confirmed_ids = {
            int(record.get("media_id"))
            for record in (apply_records or [])
            if isinstance(record, dict)
            and str(record.get("role") or "") == "inline"
            and record.get("readback_status") == "confirmed"
            and str(record.get("destination") or "") == "applied_readback_confirmed"
            and str(record.get("media_id") or "").isdigit()
        }
        unapplied_ids = {
            int(record.get("media_id"))
            for record in (media_records or [])
            if isinstance(record, dict)
            and str(record.get("role") or "") == "inline"
            and str(record.get("destination") or "") == "accepted_working_not_applied"
            and str(record.get("media_id") or "").isdigit()
        }
        surplus_ids = {
            int(item["media_id"])
            for item in accepted
            if _wf._canonical_image_url(str(item.get("media_url") or "")) in surplus_urls
        }
        current_hash = hashlib.sha256(
            str((post.get("content") or {}).get("raw") or "").encode("utf-8")
        ).hexdigest()
        journal_proof = bool(
            journal
            and journal.get("status") == "committed"
            and journal.get("readback") is True
            and journal.get("media_application_status") == "confirmed"
            and journal.get("html_readback_status") == "confirmed"
            and confirmed_ids == accepted_ids - surplus_ids
            and unapplied_ids == surplus_ids
            and journal.get("candidate_hash") == current_hash
        )
    evidence_matches_current_media = (
        isinstance(raw_media, dict)
        and isinstance(raw_inline, dict)
        and accepted_is_list
        and isinstance(raw_inline.get("accepted"), list)
        and len(accepted) == len(raw_inline["accepted"])
        and len(accepted_urls) == len(accepted)
        and featured_is_mapping
        and bool(applied_urls) == bool(accepted_urls)
        and accepted_urls.issubset(current_urls | surplus_urls)
        and (not surplus_urls or surplus_authorized and journal_proof)
        and featured_matches
    )
    # Keep the exact persisted V2 media contract (including search and waiver
    # evidence) and add only the read-back fact that the publisher can know.
    # ProductionValidateStage passes this same serialized shape to the
    # checklist before READY is written; rebuilding a reduced mapping here was
    # a source of validation drift.
    context: dict[str, Any] = dict(media)
    context["visual_identity_policy"] = 4
    context["visual_identity_evidence_valid"] = evidence_matches_current_media
    context["accepted_media_ids"] = sorted(accepted_ids)
    context["applied_inline_ids"] = sorted(
        int(item["media_id"])
        for item in accepted
        if _wf._canonical_image_url(str(item.get("media_url") or "")) in applied_urls
        and isinstance(item.get("media_id"), int)
        and not isinstance(item.get("media_id"), bool)
    )
    context["accepted_working_not_applied_ids"] = sorted(
        int(item["media_id"])
        for item in accepted
        if _wf._canonical_image_url(str(item.get("media_url") or "")) in surplus_urls
        and isinstance(item.get("media_id"), int)
        and not isinstance(item.get("media_id"), bool)
    )
    context["media_application_contract"] = {
        "accepted": sorted(accepted_ids),
        "applied": context["applied_inline_ids"],
        "accepted_working_not_applied": context["accepted_working_not_applied_ids"],
        "layout_reduction_authorized": bool(reduction_authorized),
        "journal_readback_proven": bool(journal_proof),
    }
    context["inline"] = {**inline, "required": required, "accepted": accepted}
    context["featured"] = featured
    return context


def _uncertain_publication_path(root: Path, post_id: int) -> Path:
    return root / "work" / "v2-publication-uncertain" / f"{int(post_id)}.json"


def _persist_publish_intent(
    root: Path,
    post_id: int,
    *,
    ready_hash: str,
    ready_manifest: str | None,
    publication_operation_id: str,
    rest_empty_v1: bool | None = None,
) -> None:
    """Durably fence a publication before sending its remote write."""
    path = _uncertain_publication_path(root, post_id)
    directory_preexisted = path.parent.is_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "post_id": int(post_id),
        "status": "intent",
        "intent_persisted": True,
        "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "ready_hash": str(ready_hash or ""),
        "ready_manifest_sha256": hashlib.sha256(
            ready_manifest.encode("utf-8")
        ).hexdigest() if ready_manifest is not None else "",
        "publication_operation_id": str(publication_operation_id),
        **({"rest_empty_v1": rest_empty_v1} if rest_empty_v1 is not None else {}),
    }
    _wf.atomic_write_text(
        path, json.dumps(payload, ensure_ascii=False, indent=2)
    )
    # _wf.atomic_write_text fsyncs the file before rename; fsync the directory too
    # so a sudden process/host interruption cannot lose the new fence entry.
    directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    if not directory_preexisted:
        parent_fd = os.open(
            path.parent.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
        )
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)


class _PublishedReadbackConflict(_wf.WorkflowError):
    """An authenticated GET confirmed publish, but not our operation."""


def _mark_uncertain_publication(
    root: Path,
    post_id: int,
    error: Exception | str,
    *,
    ready_hash: str = "",
    ready_manifest: str | None = None,
    publication_operation_id: str = "",
    rest_empty_v1: bool | None = None,
    published_observed: bool = False,
) -> None:
    """Persist a local fence after a publish request with unknown outcome.

    A timeout can happen after WordPress commits the post but before the client
    receives the response.  The marker makes the next invocation reconcile the
    remote status first instead of issuing a blind second publish request.
    """
    try:
        _wf.atomic_write_text(
            _uncertain_publication_path(root, post_id),
            json.dumps(
                {
                    "post_id": int(post_id),
                    "status": "uncertain",
                    "error_type": type(error).__name__ if isinstance(error, Exception) else "Error",
                    "error": str(error)[:240],
                    "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                    "ready_hash": str(ready_hash or ""),
                    "ready_manifest_sha256": hashlib.sha256(
                        ready_manifest.encode("utf-8")
                    ).hexdigest() if ready_manifest is not None else "",
                    "publication_operation_id": str(publication_operation_id or ""),
                    **(
                        {"published_observed": True}
                        if published_observed or isinstance(error, _PublishedReadbackConflict)
                        else {}
                    ),
                    **({"rest_empty_v1": rest_empty_v1} if rest_empty_v1 is not None else {}),
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
    except OSError:
        # The remote read-back below remains the primary safety mechanism.  A
        # filesystem failure must not turn a known pending post into a publish.
        pass


def _clear_uncertain_publication(root: Path, post_id: int) -> None:
    try:
        _uncertain_publication_path(root, post_id).unlink(missing_ok=True)
    except OSError:
        pass


def _append_publish_telemetry(root: str | Path, event: str, **fields: Any) -> None:
    """Keep telemetry auxiliary to the WordPress publication transaction."""
    try:
        _wf.append_telemetry(root, event, **fields)
    except Exception as exc:  # noqa: BLE001 - never change a publish decision
        logging.getLogger(__name__).warning(
            "publication telemetry unavailable for %s: %s", event, type(exc).__name__
        )


def _publication_operation_outcome(observed: Any, expected: str) -> str:
    if observed == expected:
        return "matched"
    if observed is None or (isinstance(observed, str) and not observed.strip()):
        return "operation_id_missing"
    return "operation_id_mismatch"


def _publication_id_fingerprint(value: Any) -> str | None:
    # WordPress meta is not trusted log data. Only report a fingerprint of the
    # exact lowercase hexadecimal shape produced by uuid4().hex, never raw meta.
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
        return hashlib.sha256(value.encode("ascii")).hexdigest()
    return None


def _transient_publish_read_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    return isinstance(exc, WordPressError) and (
        exc.error_code == "wordpress_timeout" or exc.status_code in {408, 500, 502, 503, 504}
    )


def _sync_published_readback(
    client: WordPressClient,
    config: Config,
    post_id: int,
    *,
    root: Path | None,
    ready_hash: str,
    ready_manifest: str | None,
    expected_operation_id: str = "",
    rest_empty_v1: bool | None = None,
    initial_post: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synchronize V2 state and verify an already-published WordPress post."""
    from dataclasses import replace as _replace
    from .pipeline_v2.model import LifecycleState as _LifecycleState, Phase as _Phase, WorkState
    from .pipeline_v2.operational import WordPressStateBackend as _V2Backend
    from .pipeline_v2.state_store import StateStore as _V2Store

    def observed_v2(post: dict[str, Any]) -> WorkState | None:
        meta = post.get("meta") if isinstance(post.get("meta"), dict) else {}
        if rest_empty_v1 is True:
            if not _rest_empty_v1_work_state(post):
                raise _wf.WorkflowError("V1 work state changed during publish read-back")
            return None
        if rest_empty_v1 is not False and meta.get("_hermes_work_state") is None:
            return None
        # Never load through StateStore's legacy fallback: corrupt, removed
        # or blank V2 metadata is not the authorized V2 READY transaction.
        raw = _read_v2_work_state(post)
        if not raw or raw.get("state") not in {"ready", "published"}:
            raise _wf.WorkflowError("V2 publish reconciliation requires READY or PUBLISHED state")
        return WorkState.from_dict(raw)

    def checked_snapshot(
        phase: str, first_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # One additional authenticated GET is allowed only at the first
        # confirmation boundary. A contradictory identity is not transient.
        max_reads = 2 if phase == "initial" else 1
        publish_seen = phase != "initial"
        for attempt in range(1, max_reads + 1):
            try:
                post = (
                    first_snapshot if attempt == 1 and first_snapshot is not None
                    else client.get_post(post_id)
                )
            except (WordPressError, OSError) as exc:
                transient = _transient_publish_read_error(exc)
                http_status = exc.status_code if isinstance(exc, WordPressError) else None
                _append_publish_telemetry(
                    root or Path("."), "publish_readback", post_id=post_id, phase=phase,
                    attempt=attempt, outcome="transient_read_error" if transient else "read_error",
                    http_status=http_status if type(http_status) is int and 100 <= http_status <= 599 else None,
                )
                if transient and attempt < max_reads:
                    continue
                error_type = _PublishedReadbackConflict if publish_seen else _wf.WorkflowError
                raise error_type("WordPress publish read-back unavailable") from exc
            if post.get("status") != "publish":
                _append_publish_telemetry(
                    root or Path("."), "publish_readback", post_id=post_id, phase=phase,
                    attempt=attempt, outcome="status_mismatch", wordpress_published=False,
                )
                error_type = _PublishedReadbackConflict if publish_seen else _wf.WorkflowError
                raise error_type("WordPress publish read-back mismatch")
            publish_seen = True
            if not expected_operation_id:
                return post
            meta = post.get("meta") if isinstance(post.get("meta"), dict) else {}
            observed = meta.get(_wf.META_PUBLISH_OPERATION_ID)
            outcome = _publication_operation_outcome(observed, expected_operation_id)
            if phase == "initial" or outcome != "matched":
                _append_publish_telemetry(
                    root or Path("."), "publish_readback", post_id=post_id, phase=phase,
                    attempt=attempt, outcome=outcome, wordpress_published=True,
                    expected_operation_id_sha256=_publication_id_fingerprint(expected_operation_id),
                    observed_operation_id_sha256=_publication_id_fingerprint(observed),
                )
            if outcome == "matched":
                return post
            if outcome == "operation_id_mismatch":
                raise _PublishedReadbackConflict(
                    "publication operation identity read-back mismatch" if phase == "initial"
                    else "publication operation identity changed during read-back"
                )
            if attempt == max_reads:
                raise _PublishedReadbackConflict("publication operation identity missing in read-back")
        raise AssertionError("bounded publish read-back exhausted without outcome")

    v2_post = checked_snapshot("initial", initial_post)
    initial_meta = v2_post.get("meta") if isinstance(v2_post.get("meta"), dict) else {}
    v2_current = observed_v2(v2_post)
    if rest_empty_v1 is not None:
        if ready_hash and initial_meta.get(META_READY_HASH) != ready_hash:
            raise _wf.WorkflowError("ready hash read-back mismatch after publish")
        if ready_manifest is not None and initial_meta.get(META_READY_MANIFEST) != ready_manifest:
            raise _wf.WorkflowError("ready manifest read-back mismatch after publish")
    legacy_state = read_state(v2_post).get("state")
    if legacy_state != STATE_PUBLISHED:
        # A publish request can commit the WordPress status while the legacy
        # marker is omitted by a partial/older REST meta response. The remote
        # status is already the write-side effect, so reconcile only the safe
        # READY/legacy-empty states instead of issuing a second publication.
        if legacy_state not in (None, STATE_READY):
            raise _wf.WorkflowError("legacy publish read-back mismatch")
        client.update_post(post_id, {"meta": {"_hermes_state": STATE_PUBLISHED}})
        v2_post = checked_snapshot("legacy_sync")
        if read_state(v2_post).get("state") != STATE_PUBLISHED:
            raise _wf.WorkflowError("legacy publish state reconciliation read-back mismatch")
        v2_current = observed_v2(v2_post)
    if v2_current is not None:
        _V2Store(_V2Backend(client)).mark_published(
            post_id,
            _replace(v2_current, state=_LifecycleState.PUBLISHED, phase=_Phase.PUBLISH, blocker=None),
        )
    verified_post = checked_snapshot("final")
    verified_meta = verified_post.get("meta") if isinstance(verified_post.get("meta"), dict) else {}
    if read_state(verified_post).get("state") != STATE_PUBLISHED:
        raise _wf.WorkflowError("publication read-back mismatch")
    v2_verified = observed_v2(verified_post)
    if v2_current is not None and (
        v2_verified is None
        or v2_verified.state is not _LifecycleState.PUBLISHED
        or v2_verified.phase is not _Phase.PUBLISH
    ):
        raise _wf.WorkflowError("V2 state read-back mismatch after publish")
    if ready_hash and verified_meta.get(META_READY_HASH) != ready_hash:
        raise _wf.WorkflowError("ready hash read-back mismatch after publish")
    if ready_manifest is not None and verified_meta.get(META_READY_MANIFEST) != ready_manifest:
        raise _wf.WorkflowError("ready manifest read-back mismatch after publish")
    return verified_post


def _reconcile_uncertain_publication(
    client: WordPressClient,
    config: Config,
    root: Path,
    post: dict[str, Any],
    post_id: int,
    *,
    ready_hash: str,
    ready_manifest: str | None,
) -> dict[str, Any] | None:
    """Resolve a previous ambiguous publish before allowing another write.

    Returns an outcome when the request must stop.  ``None`` means the remote
    post was read as pending and it is safe for the caller to try publishing.
    """
    marker = _uncertain_publication_path(root, post_id)
    if not marker.is_file():
        return None
    try:
        marker_data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": "marcador de publicação incerta ilegível; reconciliação bloqueada",
            "state": STATE_READY,
            "uncertain": True,
        }
    if not isinstance(marker_data, dict):
        marker_data = {}
    if post.get("status") == "pending":
        if marker_data.get("published_observed") is True:
            # A pending projection cannot disprove a publication that an
            # authenticated read already observed. Keep the original fence.
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": "status pending diverge de publicação anteriormente observada",
                "state": STATE_READY,
                "uncertain": True,
            }
        _clear_uncertain_publication(root, post_id)
        return None
    if post.get("status") != "publish":
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": "resultado anterior da publicação permanece incerto; status remoto não confirma publicação",
            "state": STATE_READY,
        }
    if marker_data.get("published_observed") is not True:
        # This may be the first positive status seen after a crash or an
        # unavailable read. Keep that fact even if the identity below fails.
        try:
            _wf.atomic_write_text(
                marker, json.dumps({**marker_data, "published_observed": True}, ensure_ascii=False, indent=2),
            )
        except OSError:
            _append_publish_telemetry(root, "publish_fence_observation_write_failed", post_id=post_id)
    legacy_state = read_state(post).get("state")
    meta = post.get("meta") if isinstance(post.get("meta"), dict) else {}
    raw_mode = marker_data.get("rest_empty_v1")
    rest_empty_v1 = raw_mode if type(raw_mode) is bool else None
    v2_state = _read_v2_work_state(post, allow_rest_empty_v1=rest_empty_v1 is True)
    marker_has_identity = bool(
        marker_data.get("ready_hash") or marker_data.get("ready_manifest_sha256")
    )
    publication_operation_id = str(marker_data.get("publication_operation_id") or "")
    if not publication_operation_id:
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": "marcador antigo sem identidade de operação; autoria da publicação não comprovada",
            "state": STATE_READY,
            "uncertain": True,
        }
    observed_operation = meta.get(_wf.META_PUBLISH_OPERATION_ID)
    operation_outcome = _publication_operation_outcome(observed_operation, publication_operation_id)
    operation_identity_matches = operation_outcome == "matched"
    identity_matches = bool(
        marker_data.get("ready_hash")
        and marker_data.get("ready_hash") == ready_hash
        and marker_data.get("ready_manifest_sha256")
        and isinstance(ready_manifest, str)
        and marker_data.get("ready_manifest_sha256")
        == hashlib.sha256(ready_manifest.encode("utf-8")).hexdigest()
        and meta.get(META_READY_HASH) == ready_hash
        and meta.get(META_READY_MANIFEST) == ready_manifest
        and (
            v2_state is not None and v2_state.get("state") in {"ready", "published"}
            if rest_empty_v1 is False
            else v2_state is None or v2_state.get("state") in {"ready", "published"}
        )
    )
    # Legacy markers without identity retain the previous strict contract:
    # only an already-confirmed PUBLISHED projection is accepted. New markers
    # may reconcile READY/absent projections only when the exact READY payload
    # that preceded the ambiguous request still matches remotely.
    if not operation_identity_matches:
        _append_publish_telemetry(
            root, "publish_readback", post_id=post_id, phase="reconcile_fence", attempt=1,
            outcome=operation_outcome, wordpress_published=True,
            expected_operation_id_sha256=_publication_id_fingerprint(publication_operation_id),
            observed_operation_id_sha256=_publication_id_fingerprint(observed_operation),
        )
        reason = "operação remota não corresponde ao identificador de publicação autorizado"
        if operation_outcome == "operation_id_missing":
            reason += " (identificador ausente na leitura)"
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": reason,
            "state": STATE_READY,
            "uncertain": True,
        }
    if legacy_state != STATE_PUBLISHED and not (
        marker_has_identity and identity_matches and operation_identity_matches
    ):
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": "publicação remota sem identidade READY comprovada; reconciliação bloqueada",
            "state": STATE_READY,
            "uncertain": True,
        }
    if legacy_state not in {None, STATE_READY, STATE_PUBLISHED}:
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": "estado legado incompatível com reconciliação de publicação",
            "state": STATE_READY,
            "uncertain": True,
        }
    if marker_has_identity and not identity_matches:
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": "identidade READY diverge do marcador de publicação incerta",
            "state": STATE_READY,
            "uncertain": True,
        }
    try:
        _sync_published_readback(
            client, config, post_id, root=root,
            ready_hash=ready_hash,
            ready_manifest=ready_manifest,
            expected_operation_id=publication_operation_id,
            rest_empty_v1=rest_empty_v1,
        )
    except Exception as exc:  # noqa: BLE001 - preserve the no-blind-retry fence
        _mark_uncertain_publication(
            root, post_id, exc, ready_hash=ready_hash, ready_manifest=ready_manifest,
            publication_operation_id=publication_operation_id,
            rest_empty_v1=rest_empty_v1,
            published_observed=True,
        )
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": f"publicação já pode ter ocorrido, mas a reconciliação falhou: {exc}",
            "state": STATE_READY,
            "uncertain": True,
        }
    _clear_uncertain_publication(root, post_id)
    _append_publish_telemetry(root, "post_publication_reconciled", post_id=post_id)
    _append_publish_telemetry(root, "post_published_reconciled", post_id=post_id)
    _append_publish_telemetry(
        root,
        "v2_funnel",
        stage="published",
        post_id=int(post_id),
        integrity="reconciled_after_uncertain_write",
    )
    return {
        "post_id": post_id,
        "wordpress_changed": True,
        "status": "published",
        "status_after": "publish",
        "integrity": "reconciled_after_uncertain_write",
        "state": STATE_PUBLISHED,
        "reconciled": True,
        "publication_kind": "reconciled",
    }


def _reopen_v2_ready_after_publish_block(
    client: WordPressClient,
    config: Config,
    root: Path,
    post_id: int,
    post: dict[str, Any],
    checklist: dict[str, Any],
) -> bool:
    """Move a V2 READY post back to pending after a publish-gate failure.

    The publisher writes the legacy ``blocked`` marker for compatibility, but
    V2 is the queue's source of truth.  Leaving its state as READY makes the
    scheduler discard the post forever.  Reopen V2 first and verify the
    round-trip before writing the legacy marker, so a failed V2 write cannot
    create a second inconsistent terminal state.
    """
    if config.dry_run:
        return True
    raw_v2 = _read_v2_work_state(post)
    if not isinstance(raw_v2, dict) or raw_v2.get("state") != "ready":
        return True

    from .pipeline_v2.classifier import (
        EDITORIAL_BLOCKERS,
        MEDIA_BLOCKERS,
        OPERATIONAL_BLOCKERS,
        blocker_for_gate,
    )
    from .pipeline_v2.model import BlockerCode, LifecycleState, Phase, WorkState
    from .pipeline_v2.operational import WordPressStateBackend
    from .pipeline_v2.state_store import StateStore

    def _failure_target(item: dict[str, Any]) -> tuple[int, Phase, BlockerCode]:
        raw_blocker = str(item.get("blocker") or "")
        try:
            blocker = BlockerCode(raw_blocker) if raw_blocker else None
        except ValueError:
            blocker = None
        blocker = blocker or blocker_for_gate(str(item.get("name") or ""))
        blocker = blocker or BlockerCode.WORDPRESS_ERROR
        raw_phase = str(item.get("phase") or "")
        try:
            phase = Phase(raw_phase)
        except ValueError:
            phase = Phase.MEDIA if raw_phase.startswith("media") else None
        if phase is None:
            if blocker in MEDIA_BLOCKERS:
                phase = Phase.MEDIA
            elif blocker in EDITORIAL_BLOCKERS:
                phase = Phase.EDITORIAL
            elif blocker is BlockerCode.RELEVANCE_UNCERTAIN:
                phase = Phase.RELEVANCE
            else:
                phase = Phase.VALIDATE
        # Operational failures have precedence because they should be retried
        # before asking editorial/media rework to compensate for an unavailable
        # provider. Within a category, checklist order is the deterministic
        # tiebreaker; alphabetical gate names are never used.
        priority = (
            0 if blocker in OPERATIONAL_BLOCKERS else
            1 if blocker in MEDIA_BLOCKERS else
            2 if blocker in EDITORIAL_BLOCKERS else
            3 if blocker is BlockerCode.RELEVANCE_UNCERTAIN else
            4
        )
        return priority, phase, blocker

    failures = [
        item for item in (checklist.get("items") or [])
        if isinstance(item, dict) and item.get("status") in {"fail", "error"}
    ]
    if failures:
        _priority, phase, blocker, _index = min(
            (
                (*_failure_target(item), index)
                for index, item in enumerate(failures)
            ),
            key=lambda candidate: (candidate[0], candidate[3]),
        )
    else:
        phase, blocker = Phase.VALIDATE, BlockerCode.WORDPRESS_ERROR
    try:
        current = WorkState.from_dict(raw_v2)
        if current.state is not LifecycleState.READY:
            return True
        reopened = WorkState(
            state=LifecycleState.PENDING,
            phase=phase,
            blocker=blocker,
            retry=current.retry,
            relevance_approved=current.relevance_approved,
            media=current.media,
        )
        store = StateStore(WordPressStateBackend(client))
        store.commit(post_id, reopened)
        readback = client.get_post(post_id)
        verified = _read_v2_work_state(readback)
        if verified != reopened.to_dict():
            raise _wf.WorkflowError(f"V2 reabertura read-back failed for post {post_id}")
    except Exception as exc:  # noqa: BLE001 - publish remains fail-closed
        _wf.append_telemetry(
            root,
            "v2_reopen_after_publish_block_failed",
            post_id=post_id,
            error=str(exc)[:240],
        )
        return False
    _wf.append_telemetry(
        root,
        "v2_reopened_after_publish_block",
        post_id=post_id,
        phase=phase.value,
        blocker=blocker.value,
    )
    return True


def _publish_post_unlocked(
    client: WordPressClient,
    config: Config,
    root: Path,
    post_id: int,
) -> dict[str, Any]:
    """Publish de UM post, somente a partir do estado READY.

    Caminho barato (determinístico): post READY cujo Ready Manifest (hash
    SHA-256) ainda bate com o WordPress agora -> conteúdo idêntico ao do
    preflight -> publica SEM re-executar o checklist caro (nada mudou).

    Caminho de revalidação: STALE (hash mudou) ou legado (sem estado) ->
    checklist completo -> publica se 100%, senão BLOCKED (fora da fila até o
    agente re-aplicar). Estados blocked/awaiting_human/uncertain/skipped
    nunca são tocados aqui — pertencem à fila de rework/do agente.
    """
    try:
        _wf.load_epoch_protection(root).assert_writable(post_id, effect="publisher")
    except _wf.EpochProtectionError as exc:
        return {"post_id": int(post_id), "wordpress_changed": False, "status": "blocked", "reason": str(exc), "epoch_protected": True}
    post = client.get_post(post_id)
    post_meta = post.get("meta") if isinstance(post.get("meta"), dict) else {}
    uncertain_outcome = _wf._reconcile_uncertain_publication(
        client,
        config,
        root,
        post,
        post_id,
        ready_hash=str(post_meta.get(META_READY_HASH) or ""),
        ready_manifest=post_meta.get(META_READY_MANIFEST)
        if isinstance(post_meta.get(META_READY_MANIFEST), str)
        else None,
    )
    if uncertain_outcome is not None:
        return uncertain_outcome
    if post.get("status") != "pending":
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "skipped",
            "reason": f"post status is {post.get('status')}, expected pending",
        }
    v2_state = _read_v2_work_state(post, allow_rest_empty_v1=True)
    if v2_state is not None:
        if v2_state.get("state") != "ready":
            return {"post_id": post_id, "wordpress_changed": False, "status": "skipped", "reason": f"estado V2 {v2_state.get('state')} fora da fila de publicacao", "state": v2_state.get("state")}
        state_info = {"state": STATE_READY, "ready_hash": str((post.get("meta") or {}).get("_hermes_ready_hash") or "")}
    else:
        state_info = read_state(post)
    state = state_info["state"]
    if state not in (None, STATE_READY):
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "skipped",
            "reason": f"estado {state} (fora da fila de publicacao; rework/agente)",
            "state": state,
        }
    # P0 (auditoria): invariância no NÍVEL MAIS BAIXO — nenhum caminho de
    # publicação aceita envelope operacional. O sanity existia só no loop do
    # cron (publish_ready_posts); o fast-path `publish POST_ID` chama esta
    # função e ia direto ao manifest_match — era por ali que o 114180 passava.
    # E não basta pular: o post vira BLOCKED com motivo visível, senão o READY
    # volta a cada janela e é bloqueado em silêncio para sempre.
    from .content_quality import looks_like_operational_envelope

    if looks_like_operational_envelope(str(_wf._raw_content(post) or "")):
        aviso = (
            "corpo é saída de comando do CLI (envelope JSON operacional) — "
            "o post precisa de conteúdo editorial real antes de publicar"
        )
        v2_reopened = _reopen_v2_ready_after_publish_block(
            client,
            config,
            root,
            post_id,
            post,
            {"items": [{
                "status": "fail",
                "name": "conteudo_sem_metadados_operacionais",
                "phase": "editorial",
            }]},
        )
        if not v2_reopened:
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": "falha ao reabrir estado V2 após bloqueio de envelope operacional",
                "state": state,
                "retryable": True,
            }
        try:
            _wf._write_state_markers(
                client, config, post_id, STATE_BLOCKED, root=root,
                last_error="operational_envelope_in_content",
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            _telemetria = _wf.append_telemetry

            _telemetria(root, "publish_blocked_operational_envelope", post_id=post_id)
        except Exception:  # noqa: BLE001
            pass
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "blocked",
            "reason": aviso,
            "state": STATE_BLOCKED,
        }
    post_meta = post.get("meta") if isinstance(post.get("meta"), dict) else {}
    language_report = editorial_language_report(
        title=str(_wf._post_title(post) or ""),
        content=str(_wf._raw_content(post) or ""),
        seo_title=str(post_meta.get("rank_math_title") or ""),
        meta_description=str(post_meta.get("rank_math_description") or ""),
    )
    if not language_report["passed"]:
        reason = (
            "idioma_pt_br: campos predominantemente em inglês: "
            + ", ".join(language_report.get("failing_fields") or [])
        )
        v2_reopened = _reopen_v2_ready_after_publish_block(
            client,
            config,
            root,
            post_id,
            post,
            {"items": [{"status": "fail", "name": "idioma_pt_br", "phase": "editorial"}]},
        )
        if not v2_reopened:
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": "falha ao reabrir estado V2 após bloqueio de idioma",
                "state": state,
                "retryable": True,
            }
        try:
            _wf._write_state_markers(client, config, post_id, STATE_BLOCKED, root=root, last_error=reason)
        except Exception:  # noqa: BLE001
            pass
        try:
            _telemetria = _wf.append_telemetry

            _telemetria(
                root,
                "publish_blocked_language",
                post_id=post_id,
                language=language_report.get("language"),
                confidence=language_report.get("confidence"),
                failing_fields=language_report.get("failing_fields") or [],
            )
        except Exception:  # noqa: BLE001
            pass
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "blocked",
            "reason": reason,
            "state": STATE_BLOCKED,
            "language": language_report,
        }
    publish_media_context = _publish_v2_media_context(v2_state, post, root=root)
    if state == STATE_READY:
        raw_meta = post.get("meta")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        stored = parse_manifest(meta.get(META_READY_MANIFEST))
        if (
            publish_media_context is None
            and manifest_matches(post, stored, state_info["ready_hash"], policy_version=config.policy_version)
        ):
            return _publish_now(
                client,
                config,
                post_id,
                root=root,
                integrity="manifest_match",
                ready_hash=state_info["ready_hash"],
                ready_manifest=meta.get(META_READY_MANIFEST)
                if isinstance(meta.get(META_READY_MANIFEST), str)
                else None,
                expected_post=post,
            )
        # STALE: algo mudou desde o preflight -> revalida com o checklist.
    editorial_path = root / "backups" / str(post_id) / "editorial.latest.json"
    if not editorial_path.is_file():
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "skipped",
            "reason": "sem editorial.latest.json (post ainda nao passou pelo pipeline)",
            "state": state,
        }
    try:
        editorial = validate_editorial(
            json.loads(editorial_path.read_text(encoding="utf-8")),
            min_confidence=config.min_relevance_confidence,
            media_source_policy=str(getattr(config, "media_source_policy", "strict")),
        )
    except (ValueError, OSError) as exc:
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "skipped",
            "reason": f"editorial.latest.json invalido: {exc}",
            "state": state,
        }
    if editorial["site_relevance"]["decision"] != "process":
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "skipped",
            "reason": editorial["site_relevance"]["reason"],
            "state": state,
        }
    backup = SnapshotStore(root).save(post_id, post)
    checklist_media_context = publish_media_context
    checklist = _wf.run_pre_publish_checklist(
        post=post,
        editorial=editorial,
        content=_wf._raw_content(post),
        backup_path=backup,
        config=config,
        client=client,
        media_context=checklist_media_context,
        technical_cover_only=config.v1_original_cover_only and v2_state is None,
        v1_media_quota=v2_state is None,
    )
    if checklist["failed"]:
        retryable_errors = [
            item for item in checklist.get("items", [])
            if isinstance(item, dict) and item.get("status") == "error" and item.get("retryable")
        ]
        if retryable_errors:
            v2_reopened = _reopen_v2_ready_after_publish_block(
                client, config, root, post_id, post, checklist
            )
            if not v2_reopened:
                return {
                    "post_id": post_id,
                    "wordpress_changed": False,
                    "status": "retry",
                    "reason": "falha ao reabrir estado V2 após erro técnico do checklist",
                    "checklist": checklist,
                    "retryable_errors": retryable_errors,
                    "state": state,
                    "retryable": True,
                }
            try:
                append_telemetry = _wf.append_telemetry

                _wf.append_telemetry(
                    root,
                    "publish_media_validation_retry",
                    post_id=post_id,
                    failed_checks=sorted({str(item.get("name") or "media_validation") for item in retryable_errors}),
                )
            except Exception:  # noqa: BLE001 - observability never changes publish safety
                pass
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": "validação técnica da mídia inconclusiva; publicação não realizada",
                "checklist": checklist,
                "retryable_errors": retryable_errors,
                "state": "pending" if v2_state is not None else state,
                "v2_reopened": v2_state is not None,
            }
        # V2 e a fonte de verdade da fila. Reabre-o antes do marcador legado;
        # sem isso o publisher deixa _hermes_work_state=ready e o scheduler
        # descarta o post para sempre, mesmo com _hermes_state=blocked.
        v2_reopened = _reopen_v2_ready_after_publish_block(
            client, config, root, post_id, post, checklist
        )
        if not v2_reopened:
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": "falha ao reabrir estado V2 após bloqueio do checklist",
                "checklist": checklist,
                "state": state,
                "retryable": True,
            }
        # Registra o bloqueio SEM remover editorial.latest.json: o post
        # continua candidato nas proximas janelas (o conteudo no WP pode ja
        # estar bom — remover o latest orfana o post e o publish nunca mais o
        # tenta). O agente ve o editorial.blocked.json nos cards, corrige
        # (re-apply) e a proxima janela publica.
        _wf._record_blocked(root, post_id, checklist)
        legacy_state_persisted = _wf._write_state_markers(
            client,
            config,
            post_id,
            STATE_BLOCKED,
            root=root,
            last_error="checklist pre-publicacao com falhas",
        )
        if not legacy_state_persisted:
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": "V2 reaberto, mas o marcador legado blocked não foi confirmado",
                "checklist": checklist,
                "state": "pending" if v2_state is not None else STATE_BLOCKED,
                "v2_reopened": v2_state is not None,
                "legacy_state_persisted": False,
                "retryable": True,
            }
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "blocked",
            "reason": "checklist pre-publicacao com falhas (STALE/legado revalidado)",
            "checklist": checklist,
            "reopened_for_rework": True,
            "state": "pending" if v2_state is not None else STATE_BLOCKED,
            "v2_reopened": v2_state is not None,
            "legacy_state_persisted": legacy_state_persisted,
        }
    if not config.publish_enabled:
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "blocked",
            "reason": "PUBLISH_ENABLED=false (gate de publicacao desligado)",
            "checklist": checklist,
            "state": state,
        }
    refreshed_manifest = build_ready_manifest(
        post_id=post_id,
        content=_wf._raw_content(post),
        featured_media=post.get("featured_media") if isinstance(post.get("featured_media"), int) else None,
        seo=editorial["seo"],
        original_link=_wf.original_link_of(post),
        editorial=editorial,
        policy_version=config.policy_version,
    )
    return _publish_now(
        client,
        config,
        post_id,
        root=root,
        integrity="revalidated",
        ready_hash=manifest_hash(refreshed_manifest),
        ready_manifest=serialize_manifest(refreshed_manifest),
        expected_post=post,
    )


def _publish_now(
    client: WordPressClient,
    config: Config,
    post_id: int,
    *,
    root: Path | None = None,
    integrity: str,
    ready_hash: str = "",
    ready_manifest: str | None = None,
    expected_post: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Publica de fato e marca PUBLISHED (gate PUBLISH_ENABLED já verificado)."""
    if not config.publish_enabled:
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "blocked",
            "reason": "PUBLISH_ENABLED=false (gate de publicacao desligado)",
        }
    if expected_post is not None:
        try:
            current_post = client.get_post(post_id)
        except Exception as exc:  # noqa: BLE001 - no write was attempted
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": f"pre-publish concurrency read failed: {type(exc).__name__}",
                "retryable": True,
                "state": STATE_READY,
            }
        if _wf._post_write_guard_signature(current_post) != _wf._post_write_guard_signature(expected_post):
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": "WordPress post changed during publish preflight; refusing stale publish",
                "retryable": True,
                "state": STATE_READY,
            }
    # The same operation fence records one of three modes: exact V1 empty
    # sentinel (true), actual V2 READY (false), or neither / legacy (absent).
    rest_empty_v1: bool | None = None
    if expected_post is not None:
        if _rest_empty_v1_work_state(expected_post) and read_state(expected_post).get("state") == STATE_READY:
            rest_empty_v1 = True
        elif (_read_v2_work_state(expected_post) or {}).get("state") == "ready":
            rest_empty_v1 = False
    published_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    publication_operation_id = uuid.uuid4().hex
    publish_meta = {
        **build_state_markers(
            STATE_PUBLISHED,
            policy_version=config.policy_version,
            ready_hash=ready_hash,
        ),
    }
    publish_meta[_wf.META_PUBLISH_OPERATION_ID] = publication_operation_id
    if ready_manifest is not None:
        publish_meta[META_READY_MANIFEST] = ready_manifest
    try:
        _persist_publish_intent(
            root or Path("."),
            post_id,
            ready_hash=ready_hash,
            ready_manifest=ready_manifest,
            publication_operation_id=publication_operation_id,
            rest_empty_v1=rest_empty_v1,
        )
    except OSError as exc:
        return {
            "post_id": post_id,
            "wordpress_changed": False,
            "status": "retry",
            "reason": f"intenção de publicação não pôde ser persistida; write não enviado ({type(exc).__name__})",
            "retryable": True,
            "state": STATE_READY,
        }
    try:
        _append_publish_telemetry(
            root or Path("."),
            "v2_funnel",
            stage="publish_attempted",
            post_id=int(post_id),
            integrity=integrity,
            publication_operation_id=publication_operation_id,
        )
        result = client.publish(
            post_id,
            meta={"_ai_editor_published_at": published_at, **publish_meta},
            # Política do dono: post antigo em pending publica como data corrente
            # (não fica enterrado no passado do site).
            date_gmt=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        )
    except Exception as exc:  # noqa: BLE001 - POST outcome may be ambiguous
        try:
            observed = client.get_post(post_id)
        except Exception as read_exc:  # noqa: BLE001 - preserve the fence
            _mark_uncertain_publication(
                root or Path("."), post_id, exc,
                ready_hash=ready_hash, ready_manifest=ready_manifest,
                publication_operation_id=publication_operation_id,
                rest_empty_v1=rest_empty_v1,
            )
            _append_publish_telemetry(
                root or Path("."),
                "publish_outcome_uncertain",
                post_id=post_id,
                publish_error=type(exc).__name__,
                read_error=type(read_exc).__name__,
            )
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": "resultado da publicação incerto; leitura de reconciliação também falhou",
                "retryable": True,
                "uncertain": True,
                "state": STATE_READY,
            }
        if observed.get("status") == "pending":
            _clear_uncertain_publication(root or Path("."), post_id)
            _append_publish_telemetry(root or Path("."), "publish_write_not_applied", post_id=post_id)
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": f"publicação não confirmada; post continua pending ({type(exc).__name__})",
                "retryable": True,
                "state": STATE_READY,
            }
        try:
            reconciled_post = _sync_published_readback(
                client,
                config,
                post_id,
                root=root,
                ready_hash=ready_hash,
                ready_manifest=ready_manifest,
                expected_operation_id=publication_operation_id,
                rest_empty_v1=rest_empty_v1,
                initial_post=observed,
            )
        except Exception as sync_exc:  # noqa: BLE001 - do not retry blindly
            _mark_uncertain_publication(
                root or Path("."), post_id, sync_exc,
                ready_hash=ready_hash, ready_manifest=ready_manifest,
                publication_operation_id=publication_operation_id,
                rest_empty_v1=rest_empty_v1,
                published_observed=observed.get("status") == "publish",
            )
            _append_publish_telemetry(
                root or Path("."),
                "publish_outcome_uncertain",
                post_id=post_id,
                publish_error=type(exc).__name__,
                read_status=str(observed.get("status") or ""),
                reconciliation_error=type(sync_exc).__name__,
            )
            return {
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": f"post pode ter sido publicado, mas a reconciliação falhou: {sync_exc}",
                "retryable": True,
                "uncertain": True,
                "state": STATE_READY,
            }
        _clear_uncertain_publication(root or Path("."), post_id)
        _append_publish_telemetry(root or Path("."), "post_publication_reconciled", post_id=post_id)
        _append_publish_telemetry(root or Path("."), "post_published_reconciled", post_id=post_id)
        _append_publish_telemetry(
            root or Path("."),
            "v2_funnel",
            stage="published",
            post_id=int(post_id),
            integrity="reconciled_after_uncertain_write",
        )
        return {
            "post_id": post_id,
            "wordpress_changed": True,
            "status": "published",
            "status_after": reconciled_post.get("status"),
            "integrity": "reconciled_after_uncertain_write",
            "state": STATE_PUBLISHED,
            "reconciled": True,
            "publication_kind": "reconciled",
        }
    try:
        _sync_published_readback(
            client, config, post_id, root=root,
            ready_hash=ready_hash, ready_manifest=ready_manifest,
            expected_operation_id=publication_operation_id,
            rest_empty_v1=rest_empty_v1,
        )
    except Exception as exc:
        _mark_uncertain_publication(
            root or Path("."), post_id, exc,
            ready_hash=ready_hash, ready_manifest=ready_manifest,
            publication_operation_id=publication_operation_id,
            rest_empty_v1=rest_empty_v1,
            published_observed=isinstance(result, dict) and result.get("status") == "publish",
        )
        try:
            _append_publish_telemetry(
                root or Path("."), "publish_v2_sync_failed",
                post_id=post_id, error=str(exc)[:200],
            )
        except Exception:  # noqa: BLE001 - defensive; helper is already fail-soft
            pass
        raise
    _clear_uncertain_publication(root or Path("."), post_id)
    _append_publish_telemetry(
        root or Path("."),
        "v2_funnel",
        stage="published",
        post_id=int(post_id),
        integrity=integrity,
    )
    return {
        "post_id": post_id,
        "wordpress_changed": True,
        "status": "published",
        "status_after": result.get("status"),
        "link": result.get("link"),
        "published_at": published_at,
        "integrity": integrity,
        "state": STATE_PUBLISHED,
        "publication_kind": "new",
    }


def publish_ready_posts(
    client: WordPressClient,
    config: Config,
    root: Path,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """Publish dos pending prontos, até a cota da janela (PUBLISH_LIMIT).

    Fase 10: percorre apenas trabalho elegível — posts READY (caminho barato
    via manifest) e legado sem estado (revalidação). Posts blocked/
    awaiting_human/uncertain/skipped são ignorados sem custo (sem checklist).
    ``limit`` conta somente publicados; ``limit=0`` = sem cota.
    """
    protection = _wf.load_epoch_protection(root)
    outcomes: list[dict[str, Any]] = _wf._reconcile_persisted_uncertain_publications(
        client, config, root,
    )
    # The same ID can reappear in a contradictory pending projection. Its
    # unresolved fence is already counted above; do not offer it again here.
    still_uncertain = {outcome["post_id"] for outcome in outcomes if outcome.get("uncertain")}
    # Paginacao completa: a fila pode ter mais que 100 pending, e um post READY
    # alem da pagina 1 nao pode ficar invisivel na janela de publicacao.
    posts: list[dict[str, Any]] = []
    page = 1
    while True:
        chunk = client.list_pending(page=page, per_page=100)
        if page > 100:
            raise _wf.WorkflowError(
                f"pending publish queue exceeds 100 pages; resume scan at page {page}"
            )
        posts.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    for candidate in posts:
        candidate_id = candidate.get("id")
        if not isinstance(candidate_id, int) or candidate_id in still_uncertain:
            continue
        if protection.is_protected(candidate_id):
            outcomes.append({"post_id": candidate_id, "wordpress_changed": False, "status": "blocked", "reason": "epoch_protected_transaction", "epoch_protected": True})
            continue
        v2_state = _read_v2_work_state(candidate, allow_rest_empty_v1=True)
        if v2_state is not None:
            if v2_state.get("state") != "ready":
                continue
            state_info = {"state": STATE_READY, "ready_hash": str((candidate.get("meta") or {}).get("_hermes_ready_hash") or "")}
        else:
            state_info = read_state(candidate)
        if state_info["state"] not in (None, STATE_READY):
            continue  # fora da fila de publicacao — sem chamadas caras
        if state_info["state"] is None:
            # P3.7: o modo legado (post sem `_hermes_state`) continua elegivel
            # por seguranca operacional, mas nunca em silencio — cada uso fica
            # registrado para que a migracao explicita seja concluida e o gate
            # passe a exigir SOMENTE STATE_READY.
            try:
                _wf.append_telemetry(
                    root, "legacy_state_used",
                    post_id=candidate.get("id"), bucket="publish_ready",
                )
            except Exception:  # noqa: BLE001 - telemetria nunca bloqueia
                pass
        if state_info["state"] is None and (
            root / "backups" / str(candidate_id) / "editorial.blocked.json"
        ).is_file():
            # Legado ja sinalizado como rework: nao revalida a cada janela —
            # o agente corrige (re-apply) e o estado vira READY.
            continue
        # P0 (auditoria): sanity ANTES do fast-path. O caminho "hash intacto ->
        # publica sem revalidar" confiava no manifesto; se o corpo gravado for
        # um envelope operacional (o acidente do post 114180), o manifesto não
        # percebe. Aqui é barato: uma leitura do conteúdo já carregado.
        # P0 (auditoria): o sanity do envelope mora no NÍVEL MAIS BAIXO
        # (_publish_post_unlocked), que é chamado pelo _wf.publish_post logo abaixo
        # E pelo fast-path `publish POST_ID`. Antes havia um `continue` aqui:
        # não publicava, mas também não marcava BLOCKED, não gerava outcome e
        # não deixava motivo na resposta — o READY voltava a cada janela e era
        # bloqueado em silêncio para sempre. Agora o próprio _wf.publish_post
        # devolve status=blocked, grava o estado e registra a telemetria.
        published_new = sum(
            1
            for outcome in outcomes
            if outcome.get("wordpress_changed")
            and outcome.get("publication_kind") != "reconciled"
        )
        if limit and published_new >= limit:
            break
        try:
            outcome = _wf.publish_post(client, config, root, candidate_id)
        except Exception as exc:  # noqa: BLE001 - report per post, keep the loop alive
            outcome = {
                "post_id": candidate_id,
                "wordpress_changed": False,
                "status": "error",
                "reason": str(exc),
            }
        outcomes.append(outcome)
        if (
            outcome.get("status") == "published"
            and outcome.get("wordpress_changed")
            and outcome.get("publication_kind") != "reconciled"
        ):
            # Base durável do relatório: custo e publicações usam a mesma
            # janela móvel de 24h, sem inferir o denominador da janela atual.
            _append_publish_telemetry(root, "post_published", post_id=candidate_id)
    return outcomes


def _reconcile_persisted_uncertain_publications(
    client: WordPressClient,
    config: Config,
    root: Path,
) -> list[dict[str, Any]]:
    """Reconcile publish fences before scanning the pending queue.

    A post that was committed remotely can disappear from ``list_pending``.
    Its local fence is therefore an independent recovery queue and must be
    read by ID before the publisher considers new pending candidates.
    """
    marker_dir = Path(root) / "work" / "v2-publication-uncertain"
    if not marker_dir.is_dir():
        return []
    outcomes: list[dict[str, Any]] = []
    protection = _wf.load_epoch_protection(root)
    for marker in sorted(marker_dir.glob("*.json")):
        try:
            post_id = int(marker.stem)
        except ValueError:
            continue
        if protection.is_protected(post_id):
            outcomes.append({"post_id": post_id, "wordpress_changed": False, "status": "blocked", "reason": "epoch_protected_transaction", "epoch_protected": True})
            continue
        try:
            with _wf._acquire_post_lock(root, config, post_id) as lock_handle:
                guarded_client = _wf._guard_post_client(client, lock_handle, root=root, post_id=post_id)
                post = guarded_client.get_post(post_id)
                if config.dry_run:
                    outcomes.append({
                        "post_id": post_id,
                        "wordpress_changed": False,
                        "status": "skipped",
                        "reason": "dry-run: reconciliação remota não sincronizada",
                        "dry_run": True,
                        "uncertain": True,
                        "state": STATE_READY,
                    })
                    continue
                meta = post.get("meta") if isinstance(post.get("meta"), dict) else {}
                outcome = _wf._reconcile_uncertain_publication(
                    guarded_client,
                    config,
                    root,
                    post,
                    post_id,
                    ready_hash=str(meta.get(META_READY_HASH) or ""),
                    ready_manifest=meta.get(META_READY_MANIFEST)
                    if isinstance(meta.get(META_READY_MANIFEST), str)
                    else None,
                )
        except Exception as exc:  # noqa: BLE001 - keep fence for next window
            _append_publish_telemetry(
                root,
                "publish_uncertain_read_failed",
                post_id=post_id,
                error=type(exc).__name__,
            )
            outcomes.append({
                "post_id": post_id,
                "wordpress_changed": False,
                "status": "retry",
                "reason": f"leitura do marcador de publicação incerta falhou: {exc}",
                "uncertain": True,
                "state": STATE_READY,
            })
            continue
        if outcome is not None:
            outcomes.append(outcome)
        else:
            _append_publish_telemetry(
                root,
                "publish_uncertain_cleared_pending",
                post_id=post_id,
            )
    return outcomes
