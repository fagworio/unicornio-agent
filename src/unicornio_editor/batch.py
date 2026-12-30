"""Batch envelopes for stateless editorial runs.

The batch layer is deliberately an orchestration boundary, not a second
editorial engine.  It prepares self-contained, per-post envelopes for Hermes
and records every item independently so a malformed or blocked post cannot
invalidate the rest of a batch.
"""

from __future__ import annotations

import datetime
import hashlib
import html
import json
import re
import uuid
from pathlib import Path
from typing import Any, Iterable

from . import session_budget
from .checklist import _canonical_image_url, v1_image_quota
from .content_quality import (
    V1_TEXT_PREFLIGHT_MESSAGES, V1_TEXT_PREFLIGHT_PREFIX,
    keyword_missing_fields, normalize_editorial_dashes, v1_editorial_prose_issue,
)
from .eligibility import resolve_post_eligibility
from .editorial_schema import EditorialValidationError
from .retry_policy import (
    V1DeferralCorruptError, V1DeferralStorageError, record_v1_prepare_turn,
    previous_v1_deferral_reason, record_v1_prepared, v1_deferral, v1_lane,
)
from .html_cleaner import HtmlCleanupError, remove_empty_paragraphs
from .language import detect_language, localization_required
from .media.relevance import extract_entities
from .media.inserter import (
    MediaInsertionError,
    contains_media_subject,
    minimum_normal_article_paragraphs,
    normal_media_slot_capacity,
    normalize_normal_article_paragraphs,
    ordinary_game_media_slots,
    plan_normal_media_insertions,
    remove_confirmed_cover_blocks,
    restore_game_section_headings,
    select_game_media_slots,
)
from .media.text import sanitize_title, split_game_names
from .list_quality import (
    ListContentError, ListItem, detect_list_format, extract_list_items,
    list_item_media_assets, validate_list_text_structure,
)
from .state import STATE_PARTIAL, read_state, uncertain_second_pass_eligible
from .pipeline_v2.epoch_protection import load_epoch_protection
from .wordpress import WordPressError
from .workflow import (
    V1PartialResumeError,
    PostLockContention,
    _acquire_post_lock,
    _featured_diagnosis,
    _images_summary,
    _is_v1_fresh_media_layout_source,
    _effective_partial_kind,
    _load_partial_manifest,
    _post_title,
    _post_write_guard_signature,
    _reconcile_partial_media,
    _retained_partial_candidate,
    is_post_lock_blocked,
    wordpress_read_stops_batch,
    prepare_post,
    resolve_editorial_defaults,
    place_v1_retained_media,
    bind_v1_media_progress_editorial,
    guard_v1_classic_partial_prose,
    guard_v1_partial_subject,
    _v1_original_cover_urls,
    verified_v1_media_progress,
    verified_v1_partial_resume,
)

BATCH_SCHEMA_VERSION = 1
MEDIA_BATCH_REPLACEMENT_RESERVE = 2
MEDIA_BATCH_MAX_INLINE_TARGETS = 12
# Exclusions include verified WordPress renditions, not just one URL per slot.
MEDIA_BATCH_MAX_EXCLUDED_URLS = 128
V1_LAYOUT_BLOCK_CODES = frozenset({"insufficient_paragraph_slots", "insufficient_substantive_paragraphs"})
_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_EDITORIAL_FAILURE_CLASSES = frozenset({
    "api_http_error", "rate_limited", "timeout", "transport_error", "invalid_response",
    "editorial_schema_invalid", "editorial_content_retry", "duplicate_coverage_review",
    "editorial_text_preflight",
    "request_input_invalid", "configuration_error",
})


class BatchError(ValueError):
    """Raised when a batch envelope cannot be safely created or read."""


class BatchAlreadyInitializedError(BatchError):
    """The ID is reserved, even if the original preparation was interrupted."""

    error_code = "batch_already_initialized"

    def __init__(self, batch_id: str):
        self.batch_id = batch_id
        super().__init__(f"batch_id já reservado: {batch_id}")


def _defaults_error(exc: EditorialValidationError | HtmlCleanupError) -> dict[str, str]:
    if isinstance(exc, HtmlCleanupError):
        return {"error_code": "html_cleanup_failed", "reason": str(exc)}
    return {"error_code": "editorial_defaults_invalid", "reason": "não foi possível derivar os campos editoriais"}


def resolve_batch_editorial_defaults(
    client: Any, batch: dict[str, Any], *, root: Path | None = None, config: Any = None,
) -> dict[str, Any]:
    """Fill omitted editorial fields from the current WordPress snapshot.

    Hermes may return ``cleaned_html: null`` when no rewrite is needed.  The
    deterministic media bridge still needs the current HTML to place inline
    images, so resolve the same V1 defaults used by ``apply`` before joining
    the media manifest.  This performs read-only WordPress reads only.
    """
    items: list[dict[str, Any]] = []
    for raw_item in batch.get("items") or []:
        item = dict(raw_item)
        if str(item.get("status") or "ok") == "ok":
            post_id = int(item["post_id"])
            try:
                post = client.get_post(post_id)
            except WordPressError as exc:
                if wordpress_read_stops_batch(client, exc):
                    raise
                item["defaults_error"] = {
                    "error_code": "post_unavailable", "reason": "post indisponível na leitura editorial",
                }
                items.append(item)
                continue
            item["source_post_title"] = _post_title(post)
            item["source_post_categories"] = post.get("categories") or ()
            if (
                root is not None
                and _is_v1_fresh_media_layout_source(post, root, post_id)
            ):
                item["fresh_layout_source_signature"] = _post_write_guard_signature(post)
            editorial = dict(item.get("editorial") or {})
            if getattr(config, "v1_original_cover_only", False):
                editorial["media_plan"] = [row for row in editorial.get("media_plan") or [] if not (isinstance(row, dict) and row.get("is_featured"))]
            relevance = editorial.get("site_relevance") or {}
            progress = None
            if root is not None and isinstance(relevance, dict) and relevance.get("decision") == "process":
                try:
                    progress = verified_v1_media_progress(client, config, root, post) if config is not None else None
                    resume = verified_v1_partial_resume(client, root, post) if progress is None else None
                    if progress is not None:
                        editorial = resolve_editorial_defaults(bind_v1_media_progress_editorial(progress, editorial), post)
                        guard_v1_partial_subject(progress, editorial)
                        retained, cover = place_v1_retained_media(
                            progress, editorial, title=_post_title(post),
                            categories=editorial.get("categories") or post.get("categories") or (),
                        )
                        item.update(partial_resume=retained, retained_cover=bool(cover), reflowed_progress=True)
                    elif resume is not None:
                        _bind_partial_editorial(editorial, resume, post_id)
                        item["partial_resume"] = resume["accepted"]
                except V1PartialResumeError as exc:
                    item["media_assembly_error"] = {
                        "error_code": exc.error_code,
                        "reason": str(exc),
                    }
                    items.append(item)
                    continue
                except (EditorialValidationError, HtmlCleanupError) as exc:
                    item["defaults_error"] = _defaults_error(exc)
                    items.append(item)
                    continue
            try:
                item["editorial"] = editorial = resolve_editorial_defaults(editorial, post)
            except (EditorialValidationError, HtmlCleanupError) as exc:
                item["defaults_error"] = _defaults_error(exc)
                items.append(item)
                continue
            game_names = split_game_names(editorial.get("game_name"))
            if (isinstance(relevance, dict) and relevance.get("decision") == "process"
                    and post.get("id") == post_id and post.get("status") == "pending"
                    and isinstance(editorial.get("cleaned_html"), str)
                    and resolve_post_eligibility(post, root).eligible_for_v1):
                body = editorial["cleaned_html"]
                title = sanitize_title(editorial.get("title") or _post_title(post))
                categories = editorial.get("categories") or post.get("categories") or ()
                promised_items = detect_list_format(title, body, categories)
                if promised_items is not None or len(game_names) > 1:
                    retained = item.get("partial_resume") or []
                    entities = extract_entities(title=title, content_html=body, game_name=editorial.get("game_name"))
                    coverage = (
                        _reconcile_partial_media(body, title, entities, retained)[0]
                        if retained or len(game_names) > 1 else _images_summary(body, title, entities)
                    )
                    featured_required = not (getattr(config, "v1_original_cover_only", False)
                                             or item.get("retained_cover") or post.get("featured_media"))
                    list_items = extract_list_items(title, body, categories)
                    try:
                        if len(game_names) > 1 and (
                            promised_items is not None or coverage["missing"]
                            or featured_required or editorial.get("media_plan")
                        ):
                            _multi_game_media_targets(
                                game_names, html=body, title=title,
                                source_text=f"{_post_title(post)} {_post_content(post)}",
                                list_items=list_items, promised_items=promised_items,
                                categories=categories, retained=retained,
                                inline_deficit=coverage["missing"], featured_required=featured_required,
                                media_source_policy=str(getattr(config, "media_source_policy", "strict")),
                            )
                        elif promised_items is not None:
                            _list_media_requirements(
                                title, body, categories, list_items, promised_items,
                                retained, coverage["missing"],
                            )
                    except MediaInsertionError as exc:
                        item["media_assembly_error"] = {"error_code": exc.code, "reason": str(exc)}
                elif (
                    root is not None and config is not None and not editorial.get("media_plan")
                    and not (progress or {}).get("finalization_pending")
                    and isinstance(batch.get("batch_id"), str)
                    and (batch_directory(root, batch["batch_id"]) / f"post-{post_id}.json").is_file()
                    and _is_v1_ordinary_layout(body, categories, title, item["source_post_title"])
                ):
                    retained = item.get("partial_resume") or []
                    entities = extract_entities(title=title, content_html=body, game_name=editorial.get("game_name"))
                    coverage = (
                        _reconcile_partial_media(body, title, entities, retained)[0]
                        if retained else _images_summary(body, title, entities)
                    )
                    blocked = _probe_v1_ordinary_layout(
                        body, coverage["missing"],
                        allow_restructure=bool(item.get("fresh_layout_source_signature")) and not retained,
                        retained_slots=tuple(row["paragraph_index"] for row in retained),
                    )
                    if blocked:
                        item["media_assembly_error"] = blocked
        items.append(item)
    return {**batch, "items": items}


def _bind_partial_editorial(
    editorial: dict[str, Any], resume: dict[str, Any], post_id: int,
) -> None:
    proposed = editorial.get("cleaned_html")
    game_name = str(editorial.get("game_name") or "")
    changed = (
        *(("body",) if proposed is not None and proposed != resume["body"] else ()),
        *(("game_name",) if game_name != resume["binding"]["game_name"] else ()),
    )
    if changed:
        raise V1PartialResumeError(
            "partial_resume_editorial_changed", post_id=post_id, changed_fields=changed,
        )
    guard_v1_classic_partial_prose(resume["body"], post_id)
    editorial["cleaned_html"] = resume["body"]


def _list_media_requirements(
    title: str, html: str, categories: Any, list_items: list[ListItem],
    promised_items: int, retained: list[dict[str, Any]], inline_deficit: int,
    *, multi_game: bool = False,
) -> tuple[list[ListItem], int]:
    """Validate local list shape and the number of genuinely missing targets."""
    if len(list_items) != promised_items:
        raise MediaInsertionError(
            "a contagem ou numeração dos itens não corresponde à lista prevista" if multi_game
            else f"o título promete {promised_items} itens, mas o HTML contém {len(list_items)}",
            code="multi_game_media_targets_unbound" if multi_game else "list_media_items_mismatch",
        )
    covered = {
        str(asset["item_identity"])
        for asset in list_item_media_assets(title, html, categories)
        if asset.get("item_identity")
    }
    covered.update(row["item_identity"] for row in retained if row.get("item_identity"))
    missing_items = [item for item in list_items if item.identity not in covered]
    inline_target_count = max(inline_deficit, len(missing_items))
    if inline_target_count > MEDIA_BATCH_MAX_INLINE_TARGETS:
        raise MediaInsertionError(
            f"a lista requer {inline_target_count} alvos inline; o limite seguro é {MEDIA_BATCH_MAX_INLINE_TARGETS}",
            code="multi_game_media_slots_unavailable" if multi_game else "list_media_target_limit",
        )
    if inline_target_count:
        try:
            validate_list_text_structure(html, list_items)
        except ListContentError as exc:
            raise MediaInsertionError(
                str(exc), code="multi_game_media_targets_unbound" if multi_game else "list_text_structure_invalid",
            ) from exc
    return missing_items, inline_target_count


def _multi_game_media_targets(
    game_names: list[str], *, html: str, title: str, source_text: str,
    list_items: list, promised_items: int | None, inline_deficit: int,
    featured_required: bool, categories: Any, retained: list[dict[str, Any]], media_source_policy: str,
) -> list[dict[str, Any]] | None:
    """Validate the existing list route or bind ordinary targets to real H2s."""
    if promised_items is not None:
        numbers = [item.number for item in list_items if item.number is not None]
        expected_numbers = list(range(1, promised_items + 1))
        if len(list_items) != promised_items or numbers and numbers not in (expected_numbers, expected_numbers[::-1]):
            raise MediaInsertionError(
                "a contagem ou numeração dos itens não corresponde à lista prevista",
                code="multi_game_media_targets_unbound",
            )
        matched_item_ids: set[str] = set()
        for name in game_names:
            matches = [item for item in list_items if contains_media_subject(item.heading, name)]
            if len(matches) != 1 or matches[0].identity in matched_item_ids:
                raise MediaInsertionError(
                    "cada jogo requer um item de lista próprio e inequívoco",
                    code="multi_game_media_targets_unbound",
                )
            matched_item_ids.add(matches[0].identity)
        _list_media_requirements(
            title, html, categories, list_items, promised_items, retained, inline_deficit, multi_game=True,
        )
        return None  # The existing numbered-list planner remains authoritative.
    if media_source_policy != "credit_only":
        raise MediaInsertionError(
            "múltiplos jogos exigem alvos editoriais explícitos nesta política",
            code="multi_game_media_targets_unbound",
        )
    retained_slots = tuple(row["paragraph_index"] for row in retained)
    slots = ordinary_game_media_slots(html, game_names, source_html=source_text, retained_slots=retained_slots)
    layout = normal_media_slot_capacity(html, retained_slots=retained_slots)
    targets = []
    for slot in select_game_media_slots(slots, inline_deficit):
        subject, heading = slots[slot]
        targets.append({
            "target_id": f"game-section-{slot}", "role": "inline",
            "subject": subject, "query": f"{subject} {title}".strip(),
            "paragraph_index": slot, "section_slot": slot,
            "item_identity": f"game-section-{game_names.index(subject) + 1}",
            "item_title": subject, "section_heading": heading,
            "replacement_reserve": 1,
            **({"placement": "after_editorial_body"}
               if layout["body_end_available"] and slot == layout["last_slot"] else {}),
        })
    if featured_required:
        subject = "; ".join(game_names)
        targets.append({
            "target_id": "featured", "role": "featured",
            "subject": subject, "query": " ".join(game_names), "replacement_reserve": 1,
        })
    return targets


def normalize_batch_game_headings(batch: dict[str, Any], root: Path, *, media_source_policy: str) -> None:
    """Repair fresh V1 editorial output before signing it or planning media."""
    if media_source_policy != "credit_only":
        return
    directory = batch_directory(root, batch["batch_id"])
    for item in batch["results"]:
        editorial = item.get("editorial") or {}
        if item["status"] != "ok" or (editorial.get("site_relevance") or {}).get("decision") != "process":
            continue
        names = split_game_names(editorial.get("game_name"))
        if len(names) < 2 or editorial.get("media_plan"):
            continue
        try:
            context = json.loads((directory / f'post-{item["post_id"]}.json').read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(context, dict) or context.get("post_id") != item["post_id"]:
            continue
        signature = context.get("queue_source_signature")
        if (
            context.get("fresh_media_layout_source") is not True
            or not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature)
            or context.get("partial_resume") or context.get("v1_media_progress")
        ):
            continue
        html = editorial.get("cleaned_html") or context.get("cleaned_html")
        if not isinstance(html, str):
            continue
        categories = editorial.get("categories") or context.get("categories") or ()
        original_title = str(context.get("title") or "")
        titles = (original_title, str(editorial.get("title") or original_title))
        if any(detect_list_format(title, html, categories) is not None for title in titles):
            continue
        source = f"{original_title} {context.get('source_content') or ''}"
        repaired = restore_game_section_headings(html, names, source_html=source)
        if repaired == html or any(detect_list_format(title, repaired, categories) is not None for title in titles):
            continue
        editorial["cleaned_html"] = repaired
        item["media_layout_source_signature"] = signature
        item.setdefault("normalizations", []).append("game_section_headings_restored")


def normalize_batch_editorial_copy(batch: dict[str, Any], root: Path) -> None:
    """Normalize newly generated V1 copy before hashing and media planning.

    Leave source fallbacks, media-only retries, and every prepared checkpoint
    untouched. The final checklist still validates the composed WordPress body.
    """
    batch_id = batch["batch_id"]
    directory = batch_directory(root, batch_id)
    for item in batch["results"]:
        editorial = item.get("editorial") or {}
        body = editorial.get("cleaned_html")
        if (
            item["status"] != "ok"
            or (editorial.get("site_relevance") or {}).get("decision") != "process"
            or not isinstance(body, str) or not body.strip()
            or editorial.get("media_plan")
            or "verified_media_resume_preserved" in (item.get("normalizations") or ())
        ):
            continue
        try:
            context = json.loads((directory / f'post-{item["post_id"]}.json').read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            not isinstance(context, dict)
            or context.get("batch_id") != batch_id or context.get("post_id") != item["post_id"]
            or "partial_resume" in context or "v1_media_progress" in context
        ):
            continue
        repaired = normalize_editorial_dashes(body, prose_only=True)
        if repaired != body:
            item.setdefault("normalizations", []).append("editorial_dashes_normalized")
        # Do not shift existing image positions or change the meaning of a
        # fallback/source body. This projection runs before media planning.
        if context.get("fresh_media_layout_source") is True and not re.search(r"<img\b", repaired, re.I):
            cleaned = remove_empty_paragraphs(repaired)
            if cleaned != repaired:
                item.setdefault("normalizations", []).append("empty_paragraphs_removed")
                repaired = cleaned
        if repaired != body:
            editorial["cleaned_html"] = repaired




def prevalidate_batch_editorial_prose(batch: dict[str, Any], root: Path) -> None:
    """Emit a post-local text retry before signing and before media discovery."""
    batch_id = batch["batch_id"]
    directory = batch_directory(root, batch_id)
    for item in batch["results"]:
        editorial = item.get("editorial") or {}
        if item["status"] != "ok" or (editorial.get("site_relevance") or {}).get("decision") != "process":
            continue
        try:
            context = json.loads((directory / f'post-{item["post_id"]}.json').read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # The media bridge owns validation of the prepared envelope.
        if not isinstance(context, dict) or context.get("post_id") != item["post_id"]:
            continue
        if isinstance(context.get("partial_resume"), dict):
            # The locked legacy body is independently checked by the media
            # bridge. Keep manual-review diagnostics out of model retry.
            continue
        progress = context.get("v1_media_progress") or {}
        if progress.get("finalization_pending"):
            continue  # Do not turn an already verified write into fresh editorial work.
        draft = progress.get("resume_draft") or {}
        body = editorial.get("cleaned_html") or draft.get("cleaned_html") or context.get("cleaned_html")
        if not isinstance(body, str) or not body.strip():
            continue
        seo = editorial.get("seo") or draft.get("seo") or {}
        title = str(seo.get("title") or editorial.get("title") or context.get("title") or "")
        focus_keyword = str(seo.get("focus_keyword") or "")
        issue = v1_editorial_prose_issue(body, title=title, focus_keyword=focus_keyword)
        if not issue:
            continue
        code, reason = issue
        if code == "focus_keyword_mismatch":
            title_field = "seo.title" if seo.get("title") else "title"
            item["editorial_text_diagnostic"] = {
                "focus_keyword_missing_in": [
                    title_field if field == "title" else field
                    for field in keyword_missing_fields(focus_keyword, title, body)
                ],
            }
        item.pop("editorial", None)
        item.update(
            status="needs_retry", retry_kind="text", failure_class="editorial_text_preflight",
            retryable=True, error_code=V1_TEXT_PREFLIGHT_PREFIX + code,
            reason=f"editorial_text_preflight:{code}: {reason}",
        )


def normalize_batch_featured_repeat(batch: dict[str, Any], root: Path) -> None:
    """Repair a proven original cover copy before planning the inline deficit.

    Existing resume bodies and active media/checkpoint bindings are immutable.
    A late or ambiguous visual match still goes through the normal checklist.
    """
    batch_id = batch["batch_id"]
    directory = batch_directory(root, batch_id)
    for item in batch["results"]:
        editorial = item.get("editorial")
        if (
            item["status"] != "ok" or not isinstance(editorial, dict)
            or (editorial.get("site_relevance") or {}).get("decision") != "process"
            or editorial.get("media_plan")
            or "verified_media_resume_preserved" in (item.get("normalizations") or ())
        ):
            continue
        try:
            context = json.loads((directory / f'post-{item["post_id"]}.json').read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            not isinstance(context, dict) or context.get("batch_id") != batch_id
            or context.get("post_id") != item["post_id"]
            or "partial_resume" in context or "v1_media_progress" in context
        ):
            continue
        cover = context.get("featured")
        signature = context.get("queue_source_signature")
        body = editorial.get("cleaned_html") or context.get("cleaned_html")
        if (
            not isinstance(cover, dict) or cover.get("action") != "preserve"
            or not isinstance(cover.get("source_url"), str)
            or not cover["source_url"]
            or not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature)
            or not isinstance(body, str)
        ):
            continue
        categories = editorial.get("categories") or context.get("categories") or ()
        title = str(context.get("title") or "")
        seo_title = (editorial.get("seo") or {}).get("title")
        if (
            len(split_game_names(editorial.get("game_name"))) > 1
            or any(detect_list_format(str(t), body, categories) is not None
                   for t in (title, editorial.get("title") or title, seo_title or title))
        ):
            continue
        # Exact URLs only, including renditions attested by this attachment.
        confirmed_urls = {cover["source_url"], *(cover.get("variant_urls") or ())}
        repaired, removed = remove_confirmed_cover_blocks(body, confirmed_urls.__contains__)
        if removed:
            editorial["cleaned_html"] = repaired
            item["cover_repair_source_signature"] = signature
            item.setdefault("normalizations", []).append("featured_inline_repeat_removed")


def build_media_resolve_batch_input(
    editorial_batch: dict[str, Any], root: Path | str, *, media_source_policy: str = "strict",
) -> dict[str, Any]:
    """Build the V1 media request from final editorial content and prepared facts.

    ``needed`` is the total number of new candidates the bridge needs: the
    remaining inline deficit plus one new featured candidate only when the
    prepared featured diagnosis says ``provide`` or ``replace``. This keeps the
    featured asset outside the inline-image quota without asking Hermes to do
    arithmetic or infer the role from a prose instruction.
    """
    batch_id = validate_batch_id(str(editorial_batch.get("batch_id") or ""))
    results = editorial_batch.get("results")
    if not isinstance(results, list):
        raise BatchError("editorial batch precisa conter results[]")
    directory = batch_directory(root, batch_id)
    requests: list[dict[str, Any]] = []
    partial_blocked: list[dict[str, Any]] = []
    blocked_posts: list[dict[str, Any]] = []
    seen: set[int] = set()
    for result in results:
        if not isinstance(result, dict) or result.get("status") != "ok":
            continue
        post_id = result.get("post_id")
        if isinstance(post_id, bool) or not isinstance(post_id, int) or post_id <= 0:
            raise BatchError("post_id inválido ao montar media-resolve-batch")
        if post_id in seen:
            raise BatchError(f"post_id duplicado ao montar batch de mídia: {post_id}")
        seen.add(post_id)
        context_path = directory / f"post-{post_id}.json"
        try:
            context = json.loads(context_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BatchError(f"contexto preparado ausente/inválido para post {post_id}") from exc
        if not isinstance(context, dict) or int(context.get("post_id") or 0) != post_id:
            raise BatchError(f"contexto preparado não corresponde ao post {post_id}")
        editorial = result.get("editorial")
        editorial = dict(editorial) if isinstance(editorial, dict) else {}
        relevance = editorial.get("site_relevance")
        if isinstance(relevance, dict) and relevance.get("decision") != "process":
            continue
        resume = context.get("partial_resume")
        retained = []
        if isinstance(resume, dict):
            try:
                _bind_partial_editorial(editorial, resume, post_id)
            except V1PartialResumeError as exc:
                partial_blocked.append({"post_id": post_id, "error_code": exc.error_code, "reason": str(exc)})
                continue
            retained = resume["accepted"]
        progress = context.get("v1_media_progress")
        if isinstance(progress, dict):
            if progress.get("finalization_pending"):
                continue
            editorial = bind_v1_media_progress_editorial(progress, editorial)
        title = sanitize_title(editorial.get("title") or context.get("title") or "")
        game_names = split_game_names(editorial.get("game_name"))
        game_name = game_names[0] if game_names else ""
        cleaned_html = editorial.get("cleaned_html")
        if not isinstance(cleaned_html, str) or not cleaned_html.strip():
            cleaned_html = str(context.get("cleaned_html") or "")
        retained_cover = None
        if isinstance(progress, dict):
            try:
                media_editorial = {**editorial, "cleaned_html": cleaned_html}
                guard_v1_partial_subject(progress, media_editorial)
                retained, retained_cover = place_v1_retained_media(
                    progress, media_editorial, title=str(context.get("title") or title),
                    categories=editorial.get("categories") or context.get("categories") or (),
                )
            except V1PartialResumeError as exc:
                partial_blocked.append({"post_id": post_id, "error_code": exc.error_code, "reason": str(exc)})
                continue
        entities = {
            str(value).strip()
            for value in (context.get("entities") or [])
            if str(value).strip()
        }
        images = (
            _reconcile_partial_media(cleaned_html, title, entities, retained)[0]
            if retained else _images_summary(cleaned_html, title, entities)
        )
        inline_deficit = max(0, int(images["required"]) - int(images["valid"]))
        required_inline_images = images["required"]
        featured = context.get("featured")
        featured_action = str(
            featured.get("action") if isinstance(featured, dict) else "provide"
        ).strip().casefold()
        featured_required = not retained_cover and featured_action not in {"ok", "normalize", "recheck", "preserve", "manual"}
        categories = editorial.get("categories") or context.get("categories") or ()
        promised_items = detect_list_format(title, cleaned_html, categories)
        list_items = extract_list_items(title, cleaned_html, categories)
        targets: list[dict[str, Any]] | None = None
        if promised_items is not None:
            try:
                missing_items, inline_target_count = _list_media_requirements(
                    title, cleaned_html, categories, list_items, promised_items,
                    retained, inline_deficit, multi_game=len(game_names) > 1,
                )
            except MediaInsertionError as exc:
                blocked_posts.append({"post_id": post_id, "error_code": exc.code, "reason": str(exc)})
                continue
            targets = []
            for item in missing_items:
                targets.append({
                    "target_id": item.identity,
                    "role": "inline",
                    "subject": item.heading,
                    "query": f"{item.heading} {title}".strip(),
                    "paragraph_index": item.paragraph_index,
                    "item_identity": item.identity,
                    "item_title": item.item_title,
                    "item_group": item.group_heading,
                    "item_number": item.number,
                    "section_heading": item.heading,
                    "section_slot": item.paragraph_index,
                    "html_position": item.html_position,
                    "replacement_reserve": 1,
                })
            extra_count = inline_target_count - len(missing_items)
            for extra_index in range(extra_count):
                item = list_items[extra_index % len(list_items)]
                targets.append({
                    "target_id": f"extra-{extra_index + 1}-{item.identity}",
                    "role": "inline",
                    "subject": item.heading,
                    "query": f"{item.heading} {title}".strip(),
                    "paragraph_index": item.paragraph_index,
                    "placement": "after_list_item_description",
                    "item_identity": item.identity,
                    "item_title": item.item_title,
                    "item_group": item.group_heading,
                    "item_number": item.number,
                    "section_heading": item.heading,
                    "section_slot": item.paragraph_index,
                    "html_position": item.html_position,
                    "replacement_reserve": 1,
                })
            if featured_required:
                feature_subject = title if len(game_names) > 1 else game_name or title
                targets.append({
                    "target_id": "featured",
                    "role": "featured",
                    "subject": feature_subject,
                    "query": feature_subject,
                    "replacement_reserve": 1,
                })
        needed = len(targets) if targets is not None else inline_deficit + int(featured_required)
        # No resolver query is emitted for this post when no candidate slots
        # remain; the multi-game/H2 identity guard below applies only to posts
        # that will actually generate media queries.
        if needed <= 0:
            continue
        if len(game_names) > 1:
            try:
                ordinary_targets = _multi_game_media_targets(
                    game_names, html=cleaned_html, title=title,
                    source_text=f"{context.get('title') or ''} {context.get('source_content') or ''}",
                    list_items=list_items, promised_items=promised_items, inline_deficit=inline_deficit,
                    featured_required=featured_required, categories=categories, retained=retained,
                    media_source_policy=media_source_policy,
                )
            except MediaInsertionError as exc:
                blocked_posts.append({"post_id": post_id, "error_code": exc.code, "reason": str(exc)})
                continue
            if ordinary_targets is not None:
                targets = ordinary_targets
                needed = len(targets)
        if targets is None and needed > 7:
            raise BatchError(
                f"post {post_id} precisa de {needed} imagens candidatas; "
                "o limite atual de media-resolve-batch é 7"
            )
        if targets is None and inline_deficit and _is_v1_ordinary_layout(
            cleaned_html, categories, title, str(context.get("title") or ""),
        ):
            source_signature = context.get("queue_source_signature")
            blocked = _probe_v1_ordinary_layout(
                cleaned_html, inline_deficit,
                allow_restructure=(
                    context.get("fresh_media_layout_source") is True
                    and isinstance(source_signature, str) and bool(re.fullmatch(r"[0-9a-f]{64}", source_signature))
                    and not retained and not resume and not progress
                ),
                retained_slots=tuple(row["paragraph_index"] for row in retained),
            )
            if blocked:
                blocked_posts.append({"post_id": post_id, **blocked})
                continue
        subject = title if len(game_names) > 1 else game_name or title
        if not subject:
            raise BatchError(f"subject vazio ao montar mídia para post {post_id}")
        retained_assets = retained + ([retained_cover] if retained_cover else [])
        repair_signature = result.get("cover_repair_source_signature")
        repaired_cover_urls = (
            [featured.get("source_url"), *(featured.get("variant_urls") or ())]
            if repair_signature and repair_signature == context.get("queue_source_signature")
            and isinstance(featured, dict) else []
        )
        resumed_cover_urls = (
            progress.get("original_cover_urls") or ()
            if isinstance(progress, dict) and promised_items is None and len(game_names) <= 1 else ()
        )
        excluded_urls = list(dict.fromkeys(
            [row["direct_image_url"] for row in retained_assets if row.get("direct_image_url")]
            + [url for url in (*repaired_cover_urls, *resumed_cover_urls) if isinstance(url, str) and url]
        ))
        requests.append({
            "post_id": post_id,
            "subject": subject,
            "query": subject,
            "article_title": title,
            "needed": needed,
            "required_inline_images": int(required_inline_images),
            "inline_deficit": inline_deficit,
            "featured_required": featured_required,
            "replacement_reserve": 0 if targets is not None else MEDIA_BATCH_REPLACEMENT_RESERVE,
            **({
                "existing_media_ids": [row["media_id"] for row in retained_assets],
                "existing_media_urls": [row["media_url"] for row in retained_assets],
                "existing_media_phashes": {row["media_url"]: row["phash"] for row in retained_assets},
            } if retained_assets else {}),
            **({"excluded_direct_image_urls": excluded_urls} if excluded_urls or retained_assets else {}),
            **({"targets": targets} if targets is not None else {}),
        })
    if len(requests) > 2:
        raise BatchError("batch de mídia aceita no máximo 2 posts")
    if not requests:
        stale_input = directory / "media.input.json"
        stale_input.unlink(missing_ok=True)
        return {"status": "blocked" if blocked_posts or partial_blocked else "not_required",
                "path": None, "count": 0, "posts": [],
                **({"partial_blocked": partial_blocked} if partial_blocked else {}),
                **({"blocked_posts": blocked_posts} if blocked_posts else {})}
    path = directory / "media.input.json"
    _write_json(path, {
        "schema_version": BATCH_SCHEMA_VERSION,
        "batch_id": batch_id,
        "posts": requests,
    })
    return {"status": "required", "path": str(path), "count": len(requests), "posts": requests,
            **({"partial_blocked": partial_blocked} if partial_blocked else {}),
            **({"blocked_posts": blocked_posts} if blocked_posts else {})}


def _media_manifest_candidate(candidate: dict[str, Any], *, subject: str, query: str,
                              post_id: int, index: int, featured: bool,
                              media_source_policy: str = "strict") -> dict[str, Any] | None:
    """Project one verified manifest candidate into the editorial schema.

    ``media-resolve-batch`` deliberately emits a compact candidate projection;
    this bridge keeps only the provenance needed by ``apply-batch`` and never
    invents a usable URL when the resolver did not prove one.
    """
    direct_url = str(
        candidate.get("direct_image_url") or candidate.get("url") or ""
    ).strip()
    source_url = str(
        candidate.get("source_page_url") or candidate.get("source") or ""
    ).strip()
    verdict = str(
        candidate.get("evidence_verdict")
        or candidate.get("verdict")
        or ((candidate.get("evidence") or {}).get("verdict") if isinstance(candidate.get("evidence"), dict) else "")
        or ""
    ).strip()
    credit_text = str(candidate.get("credit_text") or "").strip()
    if not direct_url.startswith(("http://", "https://")):
        return None
    if source_url and not source_url.startswith(("http://", "https://")):
        source_url = ""
    if not source_url and media_source_policy != "credit_only":
        return None
    if not credit_text:
        from .media.text import credit_text_with_hosting_domain, credit_text_with_source_site
        credit_text = (
            credit_text_with_hosting_domain("", direct_url)
            if media_source_policy == "credit_only"
            else credit_text_with_source_site("", source_url)
        )
    if not credit_text:
        return None
    allowed_verdicts = {"deterministic_match"}
    if not source_url and media_source_policy == "credit_only":
        allowed_verdicts.update({"credit_only_accepted", "vision_pending"})
    # Only explicit V1 vision_pending may be assembled before approval;
    # APPLY must evaluate the actual pixels, regardless of manifest claims.
    if verdict and verdict not in allowed_verdicts:
        return None
    alt_suffix = "imagem principal" if featured else "imagem de apoio"
    item: dict[str, Any] = {
        "paragraph_index": 0,
        "direct_image_url": direct_url,
        "alt_text": f"{subject} - {alt_suffix}"[:240],
        "credit_text": credit_text,
        "is_featured": featured,
        "subject": subject,
        "search_query": query,
        "candidate_id": str(candidate.get("candidate_id") or f"media-{post_id}-{index + 1}"),
        "provenance_mode": (
            "credit_only" if media_source_policy == "credit_only"
            else ("source_page" if source_url else "credit_only")
        ),
    }
    if source_url and media_source_policy != "credit_only":
        item["source_page_url"] = source_url
    origin_evidence = candidate.get("origin_evidence")
    if isinstance(origin_evidence, dict):
        raw_fields = origin_evidence.get("fields")
        allowed_fields = {
            "filename", "og_title", "page_title", "alt_original",
            "figcaption", "heading", "page_url",
        }
        fields = {
            key: str(raw_fields[key])[:500]
            for key in allowed_fields
            if isinstance(raw_fields, dict)
            and isinstance(raw_fields.get(key), str)
            and raw_fields[key].strip()
        }
        if fields:
            item["origin_evidence"] = {
                "verdict": str(origin_evidence.get("verdict") or "")[:48],
                "score": origin_evidence.get("score"),
                "local_score": origin_evidence.get("local_score"),
                "subject": str(origin_evidence.get("subject") or subject)[:200],
                "matched": [
                    str(value)[:48]
                    for value in (origin_evidence.get("matched") or [])
                    if str(value) in allowed_fields
                ],
                "fields": fields,
            }
    item["source_page_verified"] = bool(
        media_source_policy != "credit_only" and source_url and verdict == "deterministic_match"
    )
    item["rights_verified"] = False
    for key in ("media_library_id", "evidence_score", "phash"):
        if candidate.get(key) is not None:
            item[key] = candidate[key]
    if verdict:
        item["evidence_verdict"] = verdict
    return item


def _is_v1_ordinary_layout(html: str, categories: Any, *titles: str) -> bool:
    return all(detect_list_format(title, html, categories) is None for title in titles)


def _v1_layout_block(
    exc: MediaInsertionError, html: str, count: int, retained_slots: tuple[int, ...],
) -> dict[str, str]:
    # Bind deferral to the actual generated structure, not just the source post.
    structure = json.dumps([html, count, sorted(retained_slots)], ensure_ascii=False, separators=(",", ":"))
    return {
        "error_code": exc.code,
        "reason": str(exc),
        "layout_signature": hashlib.sha256(structure.encode("utf-8")).hexdigest(),
    }


def _probe_v1_ordinary_layout(
    html: str, count: int, *, allow_restructure: bool, retained_slots: tuple[int, ...] = (),
) -> dict[str, str] | None:
    """Prove placement capacity without candidates or authorizing a body write."""
    if count <= 0:
        return None
    try:
        _plan_v1_normal_inline(
            html, [{} for _ in range(count)],
            allow_restructure=allow_restructure, retained_slots=retained_slots,
        )
    except MediaInsertionError as exc:
        if exc.code not in V1_LAYOUT_BLOCK_CODES:
            raise
        return _v1_layout_block(exc, html, count, retained_slots)
    return None


def _plan_v1_normal_inline(
    html: str, inline: list[dict[str, Any]], *, allow_restructure: bool,
    retained_slots: tuple[int, ...] = (),
) -> tuple[str, list[dict[str, Any]], dict[str, Any] | None]:
    # Blank spacers must not earn slots that final HTML cleanup will remove.
    if retained_slots or re.search(r"<img\b", html, re.IGNORECASE):
        allow_restructure = False
    if allow_restructure:
        html = remove_empty_paragraphs(html)
    try:
        return html, plan_normal_media_insertions(html, inline, retained_slots=retained_slots), None
    except MediaInsertionError as original:
        if not allow_restructure or original.code != "insufficient_paragraph_slots":
            raise
        layout = normal_media_slot_capacity(html)
        if not layout["verified"]:
            raise
        # WordPress shortcodes can wrap otherwise top-level HTML while
        # still treating that block as opaque. Leave those articles alone.
        if re.search(r"\[/?[a-z][\w-]*(?=[\s/\]])", html, re.IGNORECASE):
            raise
        normalized = normalize_normal_article_paragraphs(
            html,
            required_paragraphs=minimum_normal_article_paragraphs(
                len(inline), allow_after_body=bool(layout["body_end_available"]),
            ),
            v1_safe_blocks_only=True,
        )
        audit = normalized["audit"]
        if not audit["changed"]:
            raise
        repaired = normalized["html"]
        # One split per original paragraph may leave a long paragraph with
        # another safe sentence boundary. Allow one bounded additional pass.
        if audit["final_paragraphs"] < audit["required_paragraphs"]:
            second = normalize_normal_article_paragraphs(
                repaired, required_paragraphs=audit["required_paragraphs"],
                v1_safe_blocks_only=True,
            )
            if second["audit"]["changed"]:
                repaired = second["html"]
                for field in ("final_paragraphs", "final_words", "reason"):
                    audit[field] = second["audit"][field]
                audit["splits"] = [
                    {**row, "pass": pass_number}
                    for pass_number, rows in ((1, audit["splits"]), (2, second["audit"]["splits"]))
                    for row in rows
                ]
        try:
            replanned = plan_normal_media_insertions(repaired, inline)
        except MediaInsertionError as retry:
            if retry.code == original.code:
                # Discard an incomplete rewrite and report the original layout.
                raise original from retry
            raise
        return repaired, replanned, audit


def merge_media_manifest_into_editorial(
    batch: dict[str, Any],
    manifest_path: Path | str,
    *,
    media_source_policy: str = "strict",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Attach verified media candidates to an editorial batch deterministically.

    The model output intentionally contains ``media_plan: []``.  This bridge
    joins by ``post_id`` with the sibling ``media.manifest.json`` produced by
    ``media-resolve-batch``.  It writes no WordPress state and does not replace
    an explicitly supplied plan; an empty/invalid manifest stays empty and is
    reported for the normal media gate to classify. Insufficient safe slots
    for a single post are a per-item preflight block, not an invalid envelope.
    """
    source = Path(manifest_path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BatchError(f"manifest de midia invalido: {source}: {exc}") from exc
    if not isinstance(payload, dict):
        raise BatchError("manifest de midia precisa ser um objeto JSON")
    if str(payload.get("batch_id") or "") != str(batch.get("batch_id") or ""):
        raise BatchError("media.manifest.json pertence a outro batch")
    posts = payload.get("posts")
    if not isinstance(posts, list):
        raise BatchError("media.manifest.json precisa conter posts[]")
    by_post = {}
    for row in posts:
        post_id = row.get("post_id") if isinstance(row, dict) else None
        if type(post_id) is not int or post_id < 1 or post_id in by_post:
            raise BatchError("manifest de mídia contém post_id inválido ou duplicado")
        by_post[post_id] = row
    rejected_by_post = {}
    rejections = payload.get("rejected_posts", [])
    if not isinstance(rejections, list):
        raise BatchError("rejeições do manifest de mídia inválidas")
    for row in rejections:
        post_id = row.get("post_id") if isinstance(row, dict) else None
        if (
            type(post_id) is not int or post_id < 1 or post_id in by_post or post_id in rejected_by_post
            or row.get("error_code") != "retained_media_input_invalid"
            or row.get("field") not in _RETAINED_MEDIA_FIELDS
        ):
            raise BatchError("manifest de mídia contém rejeição inválida ou conflitante")
        rejected_by_post[post_id] = {
            "error_code": row["error_code"],
            "reason": f"referências de mídia retida inválidas: {row['field']}",
        }
    merged_items: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "manifest": str(source),
        "posts": 0,
        "assembled": 0,
        "unchanged": 0,
        "fallback_candidates": 0,
        "missing_candidates": [],
        "rejected_candidates": 0,
        "layout_blocked": [],
        "normalization": [],
        "rejected_posts": sorted(rejected_by_post),
    }
    for raw_item in batch.get("items") or []:
        item = dict(raw_item)
        item.pop("post_validation_media_query", None)
        post_id = int(item["post_id"])
        if post_id in rejected_by_post:
            item["media_assembly_error"] = rejected_by_post[post_id]
        if item.get("defaults_error") or item.get("media_assembly_error"):
            merged_items.append(item)
            continue
        editorial = dict(item.get("editorial") or {})
        retained = item.get("partial_resume") or []
        existing_plan = editorial.get("media_plan")
        if existing_plan:
            report["unchanged"] += 1
            merged_items.append(item)
            continue
        media_row = by_post.get(post_id) or {}
        subject = str(media_row.get("subject") or "").strip()
        query = str(media_row.get("query") or subject).strip()
        featured_required = media_row.get(
            "featured_required", str(media_row.get("role") or "").strip().lower() != "inline"
        )
        if item.get("retained_cover"):
            featured_required = False
        if not isinstance(featured_required, bool):
            raise BatchError(f"featured_required inválido em post {post_id}")
        target_rows = media_row.get("targets")
        if retained and target_rows is not None and not item.get("reflowed_progress"):
            item["media_assembly_error"] = {
                "error_code": "partial_resume_target_layout_changed",
                "reason": "targets de lista não podem substituir a colocação retida deste artigo",
            }
            merged_items.append(item)
            continue
        if isinstance(target_rows, list):
            featured_plan: list[dict[str, Any]] = []
            inline_plan: list[dict[str, Any]] = []
            fallbacks: list[dict[str, Any]] = []
            seen_target_urls: set[str] = set()
            missing_target = False
            for target in target_rows:
                if not isinstance(target, dict):
                    continue
                target_id = str(target.get("target_id") or "").strip()
                target_role = str(target.get("role") or "").strip().lower()
                target_subject = str(target.get("subject") or "").strip()
                target_query = str(target.get("query") or target_subject).strip()
                if not target_id or not target_subject or target_role not in {"inline", "featured"}:
                    raise BatchError(f"target inválido no manifest do post {post_id}")
                reserve = target.get("replacement_reserve", 0)
                if (
                    isinstance(reserve, bool)
                    or not isinstance(reserve, int)
                    or not 0 <= reserve <= MEDIA_BATCH_REPLACEMENT_RESERVE
                ):
                    raise BatchError(f"replacement_reserve inválido no target {target_id}")
                raw_candidates = [
                    *(target.get("reuse") or []),
                    *(target.get("candidates") or []),
                ]
                projected_target: list[dict[str, Any]] = []
                for candidate_index, candidate in enumerate(raw_candidates):
                    if not isinstance(candidate, dict):
                        continue
                    direct_url = str(
                        candidate.get("direct_image_url") or candidate.get("url") or ""
                    ).strip()
                    if not direct_url or direct_url in seen_target_urls:
                        continue
                    seen_target_urls.add(direct_url)
                    planned = _media_manifest_candidate(
                        candidate,
                        subject=target_subject,
                        query=target_query,
                        post_id=post_id,
                        index=candidate_index,
                        featured=target_role == "featured",
                        media_source_policy=media_source_policy,
                    )
                    if planned is None:
                        report["rejected_candidates"] += 1
                        continue
                    planned["target_id"] = target_id
                    for key in (
                        "paragraph_index", "placement", "item_identity", "item_title",
                        "item_group", "item_number", "section_heading", "section_slot",
                        "html_position",
                    ):
                        if key in target:
                            planned[key] = target[key]
                    projected_target.append(planned)
                if not projected_target:
                    missing_target = True
                    continue
                primary = projected_target[0]
                if target_role == "featured":
                    featured_plan.append(primary)
                else:
                    inline_plan.append(primary)
                fallbacks.extend(projected_target[1:1 + reserve])
            html = str(editorial.get("cleaned_html") or "")
            if inline_plan and not html:
                raise BatchError(f"post {post_id} precisa de cleaned_html para montar mídia de lista")
            editorial["media_plan"] = [*featured_plan, *inline_plan]
            item["editorial"] = editorial
            if fallbacks:
                item["media_fallback_candidates"] = fallbacks
                report["fallback_candidates"] += len(fallbacks)
            if missing_target:
                report["missing_candidates"].append(post_id)
            report["assembled"] += int(bool(featured_plan or inline_plan))
            merged_items.append(item)
            continue
        candidates = []
        # Reuse is already enriched and is preferred over new discovery.
        candidates.extend(media_row.get("reuse") or [])
        candidates.extend(media_row.get("candidates") or [])
        projected: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if retained and _retained_partial_candidate(candidate, retained):
                report["rejected_candidates"] += 1
                continue
            direct_url = str(candidate.get("direct_image_url") or candidate.get("url") or "").strip()
            if not direct_url or direct_url in seen_urls:
                continue
            seen_urls.add(direct_url)
            planned = _media_manifest_candidate(
                candidate,
                subject=subject,
                query=query,
                post_id=post_id,
                index=len(projected),
                featured=featured_required and not any(row.get("is_featured") for row in projected),
                media_source_policy=media_source_policy,
            )
            if planned is None:
                report["rejected_candidates"] += 1
                continue
            projected.append(planned)
        if projected:
            needed = max(0, int(media_row.get("needed") or 0))
            if retained:
                seo = editorial.get("seo") or {}
                title = str(item.get("source_post_title") or seo.get("title") or "")
                body = editorial["cleaned_html"]
                entities = extract_entities(
                    title=title, content_html=body, focus_keyword=str(seo.get("focus_keyword") or ""),
                    game_name=editorial.get("game_name"),
                )
                coverage, _ = _reconcile_partial_media(body, title, entities, retained)
                needed = min(needed, coverage["missing"] + int(featured_required))
            reserve = media_row.get("replacement_reserve", 0)
            if (
                isinstance(reserve, bool)
                or not isinstance(reserve, int)
                or not 0 <= reserve <= MEDIA_BATCH_REPLACEMENT_RESERVE
            ):
                raise BatchError(f"replacement_reserve invalido no manifest do post {post_id}")
            primary = projected[:needed]
            fallbacks = projected[needed:needed + reserve]
            featured_rows = [row for row in primary if row.get("is_featured")]
            inline = [dict(row, is_featured=False) for row in primary if not row.get("is_featured")]
            if inline:
                html = str(editorial.get("cleaned_html") or "")
                if not html:
                    raise BatchError(f"post {post_id} precisa de cleaned_html para montar o media_plan")
                seo = editorial.get("seo") if isinstance(editorial.get("seo"), dict) else {}
                titles = (
                    str(item.get("source_post_title") or ""),
                    str(seo.get("title") or editorial.get("title") or ""),
                )
                fresh_source = item.get("fresh_layout_source_signature")
                ordinary = bool(fresh_source) and _is_v1_ordinary_layout(
                    html, editorial.get("categories") or item.get("source_post_categories") or (), *titles,
                )
                retained_slots = tuple(row["paragraph_index"] for row in retained)
                try:
                    planned_html, inline, normalization = _plan_v1_normal_inline(
                        html, inline, allow_restructure=ordinary and not retained,
                        retained_slots=retained_slots,
                    )
                    if planned_html != html:
                        item["media_layout_source_signature"] = fresh_source
                    editorial["cleaned_html"] = planned_html
                    if normalization is not None:
                        report["normalization"].append({"post_id": post_id, **normalization})
                except Exception as exc:
                    if (
                        isinstance(exc, MediaInsertionError)
                        and exc.code in V1_LAYOUT_BLOCK_CODES
                        and str(item.get("status") or "ok") == "ok"
                    ):
                        blocked = _v1_layout_block(exc, html, len(inline), retained_slots)
                        item["media_assembly_error"] = blocked
                        report["layout_blocked"].append({"post_id": post_id, **blocked})
                        merged_items.append(item)
                        continue
                    raise BatchError(f"post {post_id} sem slots seguros para media_plan: {exc}") from exc
            editorial["media_plan"] = [*featured_rows, *inline]
            item["editorial"] = editorial
            search = media_row.get("search")
            # Fresh ordinary posts and verified retries may spend the unused
            # complementary query; neither starts a new Vision budget.
            if (
                (retained or item.get("fresh_layout_source_signature"))
                and inline and subject and not featured_required
                and media_source_policy == "credit_only"
                and isinstance(search, dict) and search.get("queries_attempted") == 1
                and not search.get("recovery")
                and len(split_game_names(editorial.get("game_name"))) <= 1
                and _is_v1_ordinary_layout(
                    editorial["cleaned_html"], editorial.get("categories") or item.get("source_post_categories") or (),
                    str(item.get("source_post_title") or ""),
                    str((editorial.get("seo") or {}).get("title") or editorial.get("title") or ""),
                )
            ):
                recovery_query = f"{subject[:180]} imagens oficiais"
                if recovery_query.casefold() != query.casefold():
                    item["post_validation_media_query"] = recovery_query
                    if not retained:
                        item["media_layout_source_signature"] = item["fresh_layout_source_signature"]
            if fallbacks:
                item["media_fallback_candidates"] = fallbacks
                report["fallback_candidates"] += len(fallbacks)
            report["assembled"] += 1
        else:
            report["missing_candidates"].append(post_id)
        merged_items.append(item)
    report["posts"] = len(merged_items)
    return {**batch, "items": merged_items}, report


def wordpress_text(value: Any, *, field: str) -> str:
    """Normalize a WordPress text field without assuming its wire shape."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        raw = value.get("raw")
        rendered = value.get("rendered")
        if raw is not None and not isinstance(raw, str):
            raise BatchError(f"{field}.raw precisa ser string")
        if rendered is not None and not isinstance(rendered, str):
            raise BatchError(f"{field}.rendered precisa ser string")
        return str(raw or rendered or "").strip()
    if value is None:
        return ""
    raise BatchError(f"{field} precisa ser string ou objeto WordPress")


def load_editorial_batch(path: Path | str) -> dict[str, Any]:
    """Load and validate the stateless editorial response envelope.

    Validation happens for the whole file before any post is applied. The
    preferred response uses ``results`` keyed by ``post_id``; legacy ``items``
    remains accepted. A result may be ``needs_retry`` without an editorial
    object, isolating that retry from successful siblings.
    This
    prevents a malformed item late in a batch from producing a partial,
    surprising run caused by an input typo.
    """
    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BatchError(f"batch editorial invalido: {source}: {exc}") from exc
    if not isinstance(payload, dict):
        raise BatchError("batch editorial precisa ser um objeto JSON")
    version = payload.get("schema_version", BATCH_SCHEMA_VERSION)
    if version != BATCH_SCHEMA_VERSION:
        raise BatchError(
            f"schema_version de batch nao suportado: {version!r} "
            f"(esperado {BATCH_SCHEMA_VERSION})"
        )
    batch_id = validate_batch_id(str(payload.get("batch_id") or "batch-input"))
    # The preferred model response is ``results``; accept the earlier
    # ``items`` spelling for compatibility with already-generated envelopes.
    items = payload.get("results")
    if items is None:
        items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise BatchError("batch editorial precisa de uma lista nao vazia em 'items'")
    if len(items) > 10:
        raise BatchError("batch editorial excede o limite seguro de 10 posts")

    normalized: list[dict[str, Any]] = []
    seen: set[int] = set()
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            raise BatchError(f"items[{position}] precisa ser um objeto")
        post_id = item.get("post_id")
        if isinstance(post_id, bool) or not isinstance(post_id, int) or post_id <= 0:
            raise BatchError(f"items[{position}].post_id invalido")
        if post_id in seen:
            raise BatchError(f"post_id duplicado no batch: {post_id}")
        status = str(item.get("status") or "ok").strip().lower()
        if status not in {"ok", "needs_retry"}:
            raise BatchError(f"items[{position}].status invalido: {status!r}")
        editorial = item.get("editorial")
        if status == "ok" and not isinstance(editorial, dict):
            raise BatchError(f"items[{position}].editorial precisa ser um objeto")
        if status == "needs_retry" and editorial is not None and not isinstance(editorial, dict):
            raise BatchError(f"items[{position}].editorial precisa ser objeto ou ausente")
        seen.add(post_id)
        failure_class = str(item.get("failure_class") or "")
        retryable = item.get("retryable", True)
        error_code = str(item.get("error_code") or "")
        normalized.append({
            "post_id": post_id,
            "status": status,
            "reason": str(item.get("reason") or "").strip(),
            "retry_mode": str(item.get("retry_mode") or "").strip(),
            "retry_kind": str(item.get("retry_kind") or "none").strip(),
            "failure_class": failure_class if failure_class in _EDITORIAL_FAILURE_CLASSES else "",
            **({"error_code": error_code} if failure_class == "editorial_text_preflight"
               and error_code.startswith(V1_TEXT_PREFLIGHT_PREFIX)
               and error_code.removeprefix(V1_TEXT_PREFLIGHT_PREFIX) in V1_TEXT_PREFLIGHT_MESSAGES else {}),
            "retryable": retryable if isinstance(retryable, bool) else True,
            "http_status": (
                int(item["http_status"])
                if isinstance(item.get("http_status"), int)
                and not isinstance(item.get("http_status"), bool)
                and 100 <= item["http_status"] <= 599
                else None
            ),
            "editorial": editorial if isinstance(editorial, dict) else {},
            **({"media_layout_source_signature": item["media_layout_source_signature"]}
               if isinstance(item.get("media_layout_source_signature"), str)
               and re.fullmatch(r"[0-9a-f]{64}", item["media_layout_source_signature"]) else {}),
            **({"cover_repair_source_signature": item["cover_repair_source_signature"]}
               if isinstance(item.get("cover_repair_source_signature"), str)
               and re.fullmatch(r"[0-9a-f]{64}", item["cover_repair_source_signature"]) else {}),
        })
    return {
        "schema_version": BATCH_SCHEMA_VERSION,
        "batch_id": batch_id,
        "items": normalized,
    }


def load_vision_batch(path: Path | str) -> dict[str, Any]:
    """Load the independent-candidate envelope used by ``vision-batch``."""
    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BatchError(f"batch de visao invalido: {source}: {exc}") from exc
    if not isinstance(payload, dict):
        raise BatchError("batch de visao precisa ser um objeto JSON")
    version = payload.get("schema_version", BATCH_SCHEMA_VERSION)
    if version != BATCH_SCHEMA_VERSION:
        raise BatchError(f"schema_version de visao nao suportado: {version!r}")
    batch_id = validate_batch_id(str(payload.get("batch_id") or "vision-input"))
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise BatchError("batch de visao precisa de items[] nao vazio")
    if len(items) > 20:
        raise BatchError("batch de visao excede o limite seguro de 20 imagens")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            raise BatchError(f"items[{position}] precisa ser um objeto")
        candidate_id = str(item.get("candidate_id") or "").strip()
        image_url = str(item.get("image_url") or "").strip()
        subject = str(item.get("subject") or "").strip()
        if not candidate_id or candidate_id in seen:
            raise BatchError(f"candidate_id ausente ou duplicado: {candidate_id!r}")
        if not image_url.startswith(("http://", "https://")):
            raise BatchError(f"image_url invalida em {candidate_id}")
        if not subject:
            raise BatchError(f"subject vazio em {candidate_id}")
        seen.add(candidate_id)
        normalized.append(
            {
                "candidate_id": candidate_id,
                "image_url": image_url,
                "subject": subject,
                "post_id": item.get("post_id"),
                "require_key_art": bool(item.get("require_key_art")),
            }
        )
    return {
        "schema_version": BATCH_SCHEMA_VERSION,
        "batch_id": batch_id,
        "items": normalized,
    }


_RETAINED_MEDIA_FIELDS = (
    "existing_media_ids", "existing_media_urls", "excluded_direct_image_urls", "existing_media_phashes",
)


def _invalid_retained_media_field(item: dict[str, Any]) -> str | None:
    ids = item.get("existing_media_ids", [])
    if (
        not isinstance(ids, list) or len(ids) > MEDIA_BATCH_MAX_INLINE_TARGETS
        or any(type(media_id) is not int or media_id <= 0 for media_id in ids)
    ):
        return "existing_media_ids"
    for field, limit in (
        ("existing_media_urls", MEDIA_BATCH_MAX_INLINE_TARGETS),
        ("excluded_direct_image_urls", MEDIA_BATCH_MAX_EXCLUDED_URLS),
    ):
        urls = item.get(field, [])
        if (
            not isinstance(urls, list) or len(urls) > limit
            or any(not isinstance(url, str) or not url.startswith(("https://", "http://")) or len(url) > 2048
                   for url in urls)
        ):
            return field
    phashes = item.get("existing_media_phashes", {})
    if (
        not isinstance(phashes, dict) or set(phashes) != set(item.get("existing_media_urls", []))
        or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{16}", value, re.IGNORECASE)
               for value in phashes.values())
    ):
        return "existing_media_phashes"
    return None


def load_media_resolve_batch(path: Path | str) -> dict[str, Any]:
    """Load the deterministic media-resolution envelope.

    This is intentionally separate from the editorial response: the model
    proposes subjects and deficits once, then Python performs discovery,
    provenance checks, scoring and deduplication for all posts.
    """
    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BatchError(f"batch de midia invalido: {source}: {exc}") from exc
    if not isinstance(payload, dict):
        raise BatchError("batch de midia precisa ser um objeto JSON")
    batch_id = validate_batch_id(str(payload.get("batch_id") or "media-input"))
    items = payload.get("posts")
    if not isinstance(items, list) or not items:
        raise BatchError("batch de midia precisa de posts[] nao vazio")
    if len(items) > 2:
        raise BatchError("batch de midia aceita no maximo 2 posts")
    normalized: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen: set[int] = set()
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            raise BatchError(f"posts[{position}] precisa ser um objeto")
        post_id = item.get("post_id")
        if isinstance(post_id, bool) or not isinstance(post_id, int) or post_id <= 0:
            raise BatchError(f"posts[{position}].post_id invalido")
        if post_id in seen:
            raise BatchError(f"post_id duplicado no batch de midia: {post_id}")
        subject = str(item.get("subject") or "").strip()
        needed = item.get("needed", 1)
        raw_targets = item.get("targets")
        has_targets = raw_targets is not None
        maximum_needed = MEDIA_BATCH_MAX_INLINE_TARGETS + 1 if has_targets else 7
        if not subject:
            raise BatchError(f"subject vazio em post {post_id}")
        if isinstance(needed, bool) or not isinstance(needed, int) or not 1 <= needed <= maximum_needed:
            raise BatchError(f"needed invalido em post {post_id} (use 1..{maximum_needed})")
        seen.add(post_id)
        role = str(item.get("role") or "").strip().lower()
        role = role if role in {"inline", "featured"} else ""
        featured_required = item.get("featured_required", role != "inline")
        if not isinstance(featured_required, bool):
            raise BatchError(f"featured_required invalido em post {post_id}")
        reserve = item.get("replacement_reserve", 0)
        if (
            isinstance(reserve, bool)
            or not isinstance(reserve, int)
            or not 0 <= reserve <= MEDIA_BATCH_REPLACEMENT_RESERVE
        ):
            raise BatchError(
                f"replacement_reserve invalido em post {post_id} "
                f"(use 0..{MEDIA_BATCH_REPLACEMENT_RESERVE})"
            )
        existing_ids = item.get("existing_media_ids", [])
        existing_urls = item.get("existing_media_urls", [])
        existing_phashes = item.get("existing_media_phashes", {})
        excluded_direct_urls = item.get("excluded_direct_image_urls", [])
        if field := _invalid_retained_media_field(item):
            rejected.append({
                "post_id": post_id, "error_code": "retained_media_input_invalid", "field": field,
            })
            continue
        image_counts: dict[str, int | None] = {}
        for field in ("required_inline_images", "inline_deficit"):
            value = item.get(field)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise BatchError(f"{field} invalido em post {post_id}")
            image_counts[field] = value
        normalized_targets: list[dict[str, Any]] | None = None
        if has_targets:
            if not isinstance(raw_targets, list) or not raw_targets or len(raw_targets) > maximum_needed:
                raise BatchError(f"targets invalidos em post {post_id}")
            normalized_targets = []
            seen_targets: set[str] = set()
            featured_targets = 0
            for target_position, raw_target in enumerate(raw_targets):
                if not isinstance(raw_target, dict):
                    raise BatchError(f"targets[{target_position}] invalido em post {post_id}")
                target_id = str(raw_target.get("target_id") or "").strip()
                target_role = str(raw_target.get("role") or "").strip().lower()
                target_subject = str(raw_target.get("subject") or "").strip()
                target_query = str(raw_target.get("query") or target_subject).strip()
                if not target_id or target_id in seen_targets or len(target_id) > 200:
                    raise BatchError(f"target_id ausente/duplicado em post {post_id}")
                if target_role not in {"inline", "featured"} or not target_subject or not target_query:
                    raise BatchError(f"target[{target_position}] sem role/subject/query em post {post_id}")
                target_reserve = raw_target.get("replacement_reserve", 0)
                if (
                    isinstance(target_reserve, bool)
                    or not isinstance(target_reserve, int)
                    or not 0 <= target_reserve <= MEDIA_BATCH_REPLACEMENT_RESERVE
                ):
                    raise BatchError(f"replacement_reserve invalido em target {target_id}")
                target_row: dict[str, Any] = {
                    "target_id": target_id,
                    "role": target_role,
                    "subject": target_subject,
                    "query": target_query,
                    "replacement_reserve": target_reserve,
                }
                if target_role == "featured":
                    featured_targets += 1
                else:
                    paragraph_index = raw_target.get("paragraph_index")
                    if isinstance(paragraph_index, bool) or not isinstance(paragraph_index, int) or paragraph_index < 0:
                        raise BatchError(f"paragraph_index invalido em target {target_id}")
                    item_identity = str(raw_target.get("item_identity") or "").strip()
                    item_title = str(raw_target.get("item_title") or "").strip()
                    section_heading = str(raw_target.get("section_heading") or "").strip()
                    if not item_identity or not item_title or not section_heading:
                        raise BatchError(f"target inline {target_id} precisa identificar o item/H2")
                    placement = raw_target.get("placement")
                    if placement not in {None, "after_list_item_description"} and not (
                        target_id.startswith("game-section-") and placement == "after_editorial_body"
                    ):
                        raise BatchError(f"placement invalido em target {target_id}")
                    item_number = raw_target.get("item_number")
                    if item_number is not None and (
                        isinstance(item_number, bool) or not isinstance(item_number, int) or item_number < 1
                    ):
                        raise BatchError(f"item_number invalido em target {target_id}")
                    target_row.update({
                        "paragraph_index": paragraph_index,
                        "item_identity": item_identity,
                        "item_title": item_title,
                        "item_group": str(raw_target.get("item_group") or ""),
                        "item_number": item_number,
                        "section_heading": section_heading,
                        "section_slot": raw_target.get("section_slot", paragraph_index),
                        "html_position": raw_target.get("html_position"),
                        **({"placement": placement} if placement else {}),
                    })
                seen_targets.add(target_id)
                normalized_targets.append(target_row)
            if len(normalized_targets) != needed:
                raise BatchError(f"needed deve igualar a quantidade de targets em post {post_id}")
            if featured_targets != int(featured_required):
                raise BatchError(f"featured_required diverge dos targets em post {post_id}")
        normalized.append({
            "post_id": post_id,
            "subject": subject,
            "needed": needed,
            "query": str(item.get("query") or subject).strip(),
            "article_title": str(item.get("article_title") or "").strip(),
            "size": str(item.get("size") or "xga").strip(),
            "ratio": str(item.get("ratio") or "w").strip(),
            "limit": min(10, max(1, int(item.get("limit") or max(needed, 3)))),
            "engine": str(item.get("engine") or "auto").strip(),
            "role": role,
            "featured_required": featured_required,
            "replacement_reserve": reserve,
            **({"existing_media_ids": existing_ids} if existing_ids else {}),
            **({"existing_media_urls": existing_urls} if existing_urls else {}),
            **({"existing_media_phashes": existing_phashes} if existing_phashes else {}),
            **({"excluded_direct_image_urls": excluded_direct_urls} if excluded_direct_urls else {}),
            **image_counts,
            **({"targets": normalized_targets} if normalized_targets is not None else {}),
        })
    return {"schema_version": BATCH_SCHEMA_VERSION, "batch_id": batch_id, "posts": normalized,
            **({"rejected_posts": rejected} if rejected else {})}


def new_batch_id() -> str:
    """Return a filesystem-safe, human-auditable batch identifier."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"batch-{stamp}-{uuid.uuid4().hex[:8]}"


def validate_batch_id(value: str) -> str:
    value = str(value or "").strip()
    if not _BATCH_ID_RE.fullmatch(value):
        raise BatchError(
            "batch_id invalido: use apenas letras, numeros, '.', '_' ou '-' "
            "(ate 96 caracteres)"
        )
    return value


def batch_directory(root: Path | str, batch_id: str) -> Path:
    """Return the runtime directory for one batch."""
    return Path(root) / "work" / "batches" / validate_batch_id(batch_id)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def _post_title(post: dict[str, Any]) -> str:
    return wordpress_text(post.get("title"), field="title")


def _post_content(post: dict[str, Any]) -> str:
    return wordpress_text(post.get("content"), field="content")


def _seo_snapshot(post: dict[str, Any]) -> dict[str, str]:
    meta = post.get("meta")
    if not isinstance(meta, dict):
        return {}
    fields = {
        "title": "rank_math_title",
        "meta_description": "rank_math_description",
        "focus_keyword": "rank_math_focus_keyword",
    }
    return {
        name: str(meta[key]).strip()
        for name, key in fields.items()
        if isinstance(meta.get(key), str) and meta[key].strip()
    }


def _context_for_post(
    *,
    post: dict[str, Any],
    prepared: dict[str, Any],
    batch_id: str,
    config: Any,
    client: Any,
    root: Path,
) -> dict[str, Any]:
    """Build one complete but bounded input envelope for a model batch."""
    title = _post_title(post)
    source_content = _post_content(post)
    cleaned_html = str(prepared.get("cleaned_html") or "")
    state = read_state(post)
    progress = verified_v1_media_progress(client, config, root, post)
    resume = verified_v1_partial_resume(client, root, post) if progress is None else None
    progress_draft = progress.get("resume_draft") if progress is not None else None
    if resume is not None:
        cleaned_html = resume["body"]
    elif progress_draft is not None:
        cleaned_html = progress_draft["cleaned_html"]
    entities = extract_entities(title=title, content_html=cleaned_html)
    words, _ = v1_image_quota(cleaned_html, title=title)
    images = (
        _reconcile_partial_media(cleaned_html, title, entities, resume["accepted"])[0]
        if resume is not None else _images_summary(cleaned_html, title, entities)
    )
    if progress_draft is not None:
        retained, _ = place_v1_retained_media(progress, progress_draft, title=title, categories=post.get("categories") or ())
        images = _reconcile_partial_media(cleaned_html, title, entities, retained)[0]
    media_policy = str(getattr(config, "media_source_policy", "strict"))
    retained_featured = (
        _load_partial_manifest(root, post["id"]).get("featured")
        if progress is None and media_policy == "credit_only" and state.get("state") == STATE_PARTIAL else None
    )
    if getattr(config, "v1_original_cover_only", False):
        original_id = post.get("featured_media")
        exists = type(original_id) is int and original_id > 0
        featured = {"exists": exists, "valid": False, "action": "preserve" if exists else "manual",
                    "media_id": original_id if exists else None, "source": "wordpress_attachment"}
        if (
            exists and "<img" in cleaned_html.casefold() and progress is None and resume is None
            and state.get("state") != STATE_PARTIAL and not _load_partial_manifest(root, post["id"])
        ):
            cover_urls = _v1_original_cover_urls(client, original_id)
            if cover_urls:
                featured["source_url"] = cover_urls[0]
                if cover_urls[1:]:
                    featured["variant_urls"] = list(cover_urls[1:])
    elif (
        isinstance(retained_featured, dict) and retained_featured.get("status") in {"valid", "verification_pending"}
        and type(retained_featured.get("media_id")) is int and retained_featured["media_id"] > 0
        and not (retained_featured["status"] == "valid" and _effective_partial_kind(state) == "featured_vision")
    ):
        featured = {
            "exists": True, "valid": False, "action": "recheck",
            "media_id": retained_featured["media_id"], "source": "partial_manifest",
        }
    elif isinstance(retained_featured, dict) and (
        retained_featured.get("status") == "vision_rejected"
        or (retained_featured.get("status") == "valid" and _effective_partial_kind(state) == "featured_vision")
    ):
        featured = {"exists": True, "valid": False, "action": "replace", "source": "partial_manifest"}
    elif media_policy == "credit_only" and type(post.get("featured_media")) is int and post["featured_media"] > 0:
        featured = {
            "exists": True, "valid": False, "action": "recheck",
            "media_id": post["featured_media"], "source": "wordpress_attachment",
        }
    else:
        featured = _featured_diagnosis(client, post, entities)
    source_language = detect_language(f"{title}\n{source_content}")
    needs_localization = localization_required(source_language)
    localization = {
        "required": needs_localization,
        "reason": "original_content_english" if needs_localization else "not_unequivocally_english",
    }
    meta = post.get("meta") if isinstance(post.get("meta"), dict) else {}
    retry_mode = "uncertain_second_pass" if uncertain_second_pass_eligible(post) else None
    relevance_policy = {
        "allowed_topics": [str(topic) for topic in (config.site_topics or ())],
    }
    previous_relevance_reason = (
        state.get("last_error") or "" if retry_mode else ""
    )
    requirements = {
        "internal_links_enabled": bool(config.internal_links_enabled),
        # A imagem direta e o crédito são o contrato persistido. A página-fonte
        # é obrigatória apenas no modo estrito; credit_only nunca a representa
        # como evidência de origem ou licença.
        "media_stage": {
            "stage": "media-resolve-batch",
            "runs_after": "editorial-generate-batch",
            "media_source_policy": media_policy,
            "required_inline_images": images["required"],
            "featured_required": featured["action"] not in {"recheck", "preserve", "manual"},
            "source_page_required_for_new_media": media_policy != "credit_only",
            "credit_required": True,
            "credit_generation": (
                "hosting_domain_not_author" if media_policy == "credit_only"
                else "source_page_site_label"
            ),
            "editorial_media_plan": [],
            "not_a_reason_for_needs_retry": [
                "imagens",
                "featured",
                "origem",
            ],
        },
    }
    original_layout = None
    if resume is None and progress is None and _is_v1_ordinary_layout(
        cleaned_html, post.get("categories") or (), title,
    ):
        probe = normal_media_slot_capacity(cleaned_html)
        if images["missing"] > probe["capacity"]:
            original_layout = {
                "advisory": True,
                "substantive_paragraphs": probe["substantive_paragraphs"],
                "paragraph_count": probe["paragraph_count"],
                "minimum_substantive_lead_paragraphs": 2,
                "minimum_paragraphs_for_layout": minimum_normal_article_paragraphs(
                    images["missing"], allow_after_body=bool(probe["body_end_available"]),
                ),
            }
    return {
        "schema_version": BATCH_SCHEMA_VERSION,
        "batch_id": batch_id,
        "post_id": post.get("id"),
        "status": post.get("status"),
        **({"layout_diagnostic": original_layout} if original_layout is not None else {}),
        "state": state,
        "retry_mode": retry_mode,
        "previous_relevance_reason": previous_relevance_reason,
        "relevance_policy": relevance_policy,
        "title": title,
        "date": post.get("date"),
        "link": post.get("link"),
        "original_link": prepared.get("original_link") or meta.get("original_link"),
        "source_content": source_content,
        "source_language": source_language,
        "localization": localization,
        "cleaned_html": cleaned_html,
        **({"partial_resume": {key: resume[key] for key in ("body", "binding", "accepted")}}
           if resume is not None else {}),
        **({"v1_media_progress": progress} if progress is not None else {}),
        "seo_existing": _seo_snapshot(post),
        "featured_media": post.get("featured_media"),
        "categories": post.get("categories") or (),
        "entities": sorted(entities),
        "word_count": words,
        "images": images,
        "featured": featured,
        "requirements": requirements,
        "artifacts": {
            "backup": prepared.get("backup"),
            "prepared": str(root / "backups" / str(post.get("id")) / "prepared.json"),
        },
    }


_MODEL_FACING_KEYS = (
    "post_id",
    "status",
    "state",
    "retry_mode",
    "previous_relevance_reason",
    "relevance_policy",
    "title",
    "date",
    "link",
    "original_link",
    "source_content",
    "source_language",
    "localization",
    "cleaned_html",
    "seo_existing",
    "entities",
    "word_count",
    "requirements",
)


# Stopwords only select search terms; token overlap is never a reason to defer.
_COVERAGE_STOPWORDS = frozenset("""
    the and for from with this that already now about gets arrives after first
    uma para com por dos das nos nas que seu sua como sobre ganha chega novo nova
    remake roda rodando diz após hoje jogo jogos recebe anuncia disponível
""".split())


def _coverage_text(value: Any, limit: int) -> str:
    if isinstance(value, dict):
        value = value.get("rendered")
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value)).split())[:limit]


def _published_coverage(client: Any, title: str, post_id: int) -> tuple[str, list[dict[str, Any]]]:
    lookup = getattr(client, "search_published_coverage", None)
    if not callable(lookup):
        return "not_available", []
    terms = dict.fromkeys(
        token.casefold() for token in re.findall(r"[^\W\d_]{3,}", _coverage_text(title, 180))
        if token.casefold() not in _COVERAGE_STOPWORDS
    )
    query = " ".join(list(terms)[:3])[:120]
    if not query:
        return "no_query", []
    try:
        posts = lookup(query)
    except (WordPressError, TimeoutError, OSError):
        # Advisory reads never veto an eligible post or its batch siblings.
        return "unavailable", []
    if not isinstance(posts, list):
        return "unavailable", []
    candidates: list[dict[str, Any]] = []
    seen = {post_id}
    for row in posts[:4]:
        if not isinstance(row, dict):
            continue
        candidate_id = row.get("id")
        if type(candidate_id) is not int or candidate_id <= 0 or candidate_id in seen:
            continue
        if row.get("status") != "publish":
            continue
        title_text = _coverage_text(row.get("title"), 180)
        summary = _coverage_text(row.get("excerpt"), 480)
        if not title_text or not summary:
            continue
        link, date = row.get("link"), row.get("date_gmt")
        candidates.append({
            "post_id": candidate_id, "title": title_text, "summary": summary,
            "link": link[:300] if isinstance(link, str) else "",
            "published_at": date[:32] if isinstance(date, str) else "",
        })
        seen.add(candidate_id)
    return "checked", candidates


def duplicate_coverage_id(reason: str, context: dict[str, Any], post_id: int) -> int | None:
    """Resolve a claimed repeat only against the prepared comparison evidence."""
    match = re.fullmatch(r"same_event:([1-9][0-9]{0,11})", reason)
    if not match or any(context.get(key) for key in ("media_only_resume", "partial_resume", "v1_media_progress")):
        return None
    duplicate_id = int(match[1])
    rows = context.get("published_coverage")
    if duplicate_id != post_id and isinstance(rows, list) and any(
        isinstance(row, dict) and type(row.get("post_id")) is int and row["post_id"] == duplicate_id
        and row.get("title") and row.get("summary")
        for row in rows
    ):
        return duplicate_id
    return None


def _model_facing_context(envelope: dict[str, Any]) -> dict[str, Any]:
    """Project the audit envelope into the subset sent to the editorial model.

    The image facts (``images``, ``featured``) and the image counts inside
    ``requirements.media_stage`` are the business of the deterministic media
    stage, not of a tool-less editorial call. Sending them made the model answer
    ``needs_retry`` ("faltam imagens") for every post, so the batch never
    produced an editorial — observed in the production canary. The full envelope
    (with the image facts) remains in ``post-<id>.json`` for audit and for the
    media stage.
    """
    context = {key: envelope[key] for key in _MODEL_FACING_KEYS if key in envelope}
    # The prepared body is already projected above. Expose only its locked
    # game identity, not the checkpoint, hashes or retained attachment rows.
    issue = None
    resume = envelope.get("partial_resume")
    if resume is not None:
        context["media_only_resume"] = {"game_name": resume["binding"]["game_name"] or None}
    else:
        progress_draft = (envelope.get("v1_media_progress") or {}).get("resume_draft")
        if progress_draft is not None:
            seo = progress_draft.get("seo") or {}
            issue = v1_editorial_prose_issue(
                progress_draft["cleaned_html"],
                title=str(seo.get("title") or envelope.get("title") or ""),
                focus_keyword=str(seo.get("focus_keyword") or ""),
            )
            if not issue:
                context["media_only_resume"] = {"game_name": progress_draft.get("game_name") or None}
    if "media_only_resume" not in context and envelope.get("published_coverage"):
        context["published_coverage"] = envelope["published_coverage"]
    requirements = envelope.get("requirements") or {}
    media_stage = requirements.get("media_stage") or {}
    context["requirements"] = {
        "internal_links_enabled": bool(requirements.get("internal_links_enabled")),
        # Deliberadamente SEM required_inline_images/featured_required: a
        # contagem de imagem e da etapa de midia e era o gatilho do needs_retry.
        "media_stage": {
            "runs_after": "editorial-generate-batch",
            "editorial_media_plan": [],
            "not_a_reason_for_needs_retry": list(
                media_stage.get("not_a_reason_for_needs_retry") or []
            ),
        },
    }
    prior_issue = envelope.get("previous_text_preflight")
    if issue or prior_issue in V1_TEXT_PREFLIGHT_MESSAGES:
        code, reason = issue or (prior_issue, V1_TEXT_PREFLIGHT_MESSAGES[prior_issue])
        context["requirements"]["editorial_text_preflight"] = {
            "code": code, "reason": reason,
            **({"keep_game_name": progress_draft.get("game_name")} if issue else {}),
        }
    # Facts about prose structure, not an image quota or a request to find
    # media. Do not suggest rewriting an already verified media-only resume.
    if "media_only_resume" not in context:
        title = str(envelope.get("title") or "")
        html = str(envelope.get("cleaned_html") or "")
        categories = envelope.get("categories") or ()
        promised = detect_list_format(title, html, categories)
        if promised is not None:
            actual = len(extract_list_items(title, html, categories))
            if actual != promised:
                context["requirements"]["editorial_structure"] = {
                    "list_items_promised": promised, "list_items_in_prepared_body": actual,
                }
        elif isinstance(envelope.get("layout_diagnostic"), dict):
            context["requirements"]["editorial_structure"] = {
                **envelope["layout_diagnostic"],
                "guidance": "Use dois parágrafos substantivos na abertura e, se a fonte sustentar, "
                            "separe o restante em parágrafos de sentido completo. Use a meta estrutural "
                            "como referência: não invente fatos, nem adicione texto de enchimento ou "
                            "parágrafos vazios. Este diagnóstico não é motivo de retry.",
            }
    return context


def _is_post_local_resume_refusal(exc: V1PartialResumeError) -> bool:
    if exc.error_code not in {
        "partial_resume_manifest_invalid",
        "partial_resume_unbound",
        "partial_resume_source_changed",
        "partial_resume_listicle_requires_review",
        "partial_resume_text_review_required",
        "partial_attachment_record_invalid",
        "partial_attachment_changed",
        "retained_media_manifest_invalid",
    }:
        return False
    cause = exc.__cause__
    while cause is not None:
        # A local absent receipt is an invariant failure. A failed read
        # (permissions, I/O, upstream/auth) is not evidence of an invalid one.
        if isinstance(cause, WordPressError) or (
            isinstance(cause, OSError) and not isinstance(cause, FileNotFoundError)
        ):
            return False
        cause = cause.__cause__
    return True


def prepare_batch(
    client: Any,
    config: Any,
    root: Path,
    post_ids: Iterable[int],
    *,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """Snapshot and prepare multiple pending posts independently.

    The full context is written to one file per post.  The returned projection
    is intentionally compact so it can be consumed by a stateless model run.
    """
    batch_id = validate_batch_id(batch_id or new_batch_id())
    requested = [int(post_id) for post_id in post_ids]
    if not requested or len(requested) > 2:
        raise BatchError("prepare-batch aceita de 1 a 2 posts")
    directory = batch_directory(root, batch_id)
    try:
        # mkdir reserves the name across processes. Never roll it back: an
        # interrupted preparation can have already produced per-post effects.
        directory.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise BatchAlreadyInitializedError(batch_id) from exc
    items: list[dict[str, Any]] = []
    contexts: list[dict[str, Any]] = []
    seen: set[int] = set()
    lock_skips = session_budget.skipped_locked_posts(root, config)
    epoch = load_epoch_protection(root)
    # Limit new model-facing work, not the writer's reserve/commit ledger.
    # Only successful preparation occupies a local microbatch slot; a refusal
    # leaves it available for the sibling. Existing touched/reserved IDs keep
    # their established apply-time semantics and are not claimed here.
    prepared_new = 0

    for post_id in requested:
        if post_id in seen:
            items.append({"post_id": post_id, "status": "error", "error": "post_id duplicado"})
            continue
        seen.add(post_id)
        if epoch.is_protected(post_id):
            items.append({
                "post_id": post_id, "status": "quarantined", "error_code": "epoch_protected_transaction",
                "wordpress_changed": False,
            })
            continue
        if post_id in lock_skips:
            items.append({
                "post_id": post_id, "status": "lock_blocked", "error_code": "post_lock_blocked",
                "wordpress_changed": False, "session_skipped": True,
            })
            continue
        projection = session_budget.status(root, config)
        remaining = projection["remaining_posts"]
        uses_new_capacity = (
            post_id not in projection["posts_touched"] and post_id not in projection["posts_reserved"]
        )
        if projection["context_budget_exceeded"] or (
            uses_new_capacity and remaining is not None and prepared_new >= remaining
        ):
            items.append({
                "post_id": post_id, "status": "deferred",
                "error_code": "prepare_session_capacity_deferred", "wordpress_changed": False,
            })
            continue
        try:
            from .pipeline_v2.quarantine import (
                PostQuarantinedError,
                QuarantinePolicyError,
                assert_post_not_quarantined,
            )

            assert_post_not_quarantined(root, post_id, operation="prepare_batch")
            with _acquire_post_lock(root, config, post_id) as lock_handle:
                post = client.get_post(post_id)
                if post.get("id") != post_id:
                    raise WordPressError(
                        f"WordPress returned invalid details for post {post_id}", error_code="wordpress_integrity"
                    )
                eligibility = resolve_post_eligibility(post, root)
                deferred = (
                    v1_deferral(root, post, digest=_post_write_guard_signature)
                    if post.get("status") == "pending" and eligibility.eligible_for_v1 else {}
                )
                if deferred:
                    items.append({
                        "post_id": post_id, "status": "deferred", "not_before": deferred["not_before"],
                        "error_code": deferred["reason_code"], "wordpress_changed": False,
                    })
                    continue
                prepared = prepare_post(
                    client, root, post_id, config=config, lock_handle=lock_handle
                )
                lane = v1_lane(eligibility.state)
                try:
                    envelope = _context_for_post(
                        post=post,
                        prepared=prepared,
                        batch_id=batch_id,
                        config=config,
                        client=client,
                        root=root,
                    )
                except V1PartialResumeError as exc:
                    # A deterministically refused, old PARTIAL may otherwise
                    # keep the sole rework slot forever. Advance only rotation,
                    # never eligibility, the cooldown, or the work budget.
                    if (
                        not config.dry_run and lane in {"partial", "recovery"}
                        and _is_post_local_resume_refusal(exc)
                    ):
                        lock_handle.assert_owned()
                        record_v1_prepare_turn(root, lane, post_id, batch_id, advisory=True)
                    raise
                if (
                    lane == "new" and eligibility.attempts == 0
                    and not envelope.get("partial_resume") and not envelope.get("v1_media_progress")
                ):
                    lookup_status, coverage = _published_coverage(client, envelope["title"], post_id)
                    envelope["coverage_lookup"] = lookup_status
                    if coverage:
                        envelope["published_coverage"] = coverage
                # Carry forward only a stable local diagnosis for the same
                # source; an old retry cannot alter eligibility or an edited post.
                source_signature = _post_write_guard_signature(post)
                previous_reason = previous_v1_deferral_reason(root, post, signature=source_signature)
                if previous_reason.startswith(V1_TEXT_PREFLIGHT_PREFIX):
                    code = previous_reason.removeprefix(V1_TEXT_PREFLIGHT_PREFIX)
                    if code in V1_TEXT_PREFLIGHT_MESSAGES:
                        envelope["previous_text_preflight"] = code
                context_file = directory / f"post-{post_id}.json"
                _write_json(context_file, {
                    **envelope, "queue_source_signature": source_signature,
                    "fresh_media_layout_source": _is_v1_fresh_media_layout_source(post, root, post_id),
                })
                # Keep the legacy single-post artifact useful when a batch item is
                # later processed by the existing apply/rework flow.
                _write_json(root / "backups" / str(post_id) / "prepared.json", {
                    **prepared, "queue_batch_id": batch_id,
                })
                if not config.dry_run:
                    record_v1_prepared(root, lane, post_id, batch_id)
                context = _model_facing_context(envelope)
                contexts.append(context)
                if uses_new_capacity:
                    prepared_new += 1
                items.append(
                    {
                        "post_id": post_id,
                        "status": "prepared",
                        "editorial_mode": (
                            "verified_media_resume" if "media_only_resume" in context else "standard"
                        ),
                        "title": envelope["title"],
                        **({"coverage_lookup": envelope["coverage_lookup"],
                            "coverage_candidate_ids": [
                                row["post_id"] for row in envelope.get("published_coverage", ())
                            ]} if "coverage_lookup" in envelope else {}),
                        "word_count": envelope["word_count"],
                        "required_inline_images": envelope["requirements"]["media_stage"][
                            "required_inline_images"
                        ],
                        "images": {
                            key: envelope["images"].get(key)
                            for key in ("valid", "missing", "irrelevant", "non_webp")
                            if key in envelope["images"]
                        },
                        "context_file": str(context_file),
                        "backup": prepared.get("backup"),
                    }
                )
        except (PostQuarantinedError, QuarantinePolicyError) as exc:
            items.append({
                "post_id": post_id,
                "status": "quarantined",
                "error": str(exc)[:240],
                "error_class": "quarantine",
            })
        except V1DeferralCorruptError as exc:
            items.append({
                "post_id": post_id, "status": "preflight_blocked",
                "error_code": exc.error_code, "error": str(exc),
                "wordpress_changed": False,
            })
        except V1DeferralStorageError:
            raise
        except V1PartialResumeError as exc:
            if exc.error_code == "partial_resume_text_review_required":
                items.append({
                    "post_id": post_id, "status": "preflight_blocked",
                    "error_code": exc.error_code, "reason": str(exc),
                    "action_code": "manual_review_required", "retryable": False,
                    "action": "revise o texto e o vínculo do checkpoint sem recriar ou apagar os anexos",
                    "wordpress_changed": False,
                })
                continue
            items.append({
                "post_id": post_id, "status": "error", "error": str(exc),
                "error_code": exc.error_code, "error_class": "partial_resume",
                "action": "verifique o rascunho e os anexos retidos; não recrie nem apague automaticamente",
            })
        except WordPressError as exc:
            if wordpress_read_stops_batch(client, exc):
                raise
            items.append({
                "post_id": post_id, "status": "error", "error": str(exc)[:240],
                "error_code": exc.error_code, "error_class": "wordpress",
            })
        except BatchError as exc:
            items.append({"post_id": post_id, "status": "error", "error": str(exc)[:240], "error_class": "contract"})
        except Exception as exc:  # noqa: BLE001 - isolate one post in a batch
            if is_post_lock_blocked(exc):
                if isinstance(exc, PostLockContention) and not config.dry_run:
                    session_budget.skip_locked_post(root, config, post_id)
                    lock_skips.add(post_id)
                items.append({
                    "post_id": post_id,
                    "status": "lock_blocked",
                    "error_code": "post_lock_blocked",
                    "error": str(exc)[:240],
                    "wordpress_changed": False,
                })
                continue
            from .observability import record_unexpected_error
            record_unexpected_error(root, exc, post_id=post_id, run_id=batch_id, file="batch.py", field="prepare_batch")
            items.append(
                {
                    "post_id": post_id,
                    "status": "error",
                    "error": str(exc)[:240],
                    "error_class": "internal",
                }
            )

    manifest = {
        "schema_version": BATCH_SCHEMA_VERSION,
        "batch_id": batch_id,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="seconds"
        ),
        "requested_ids": requested,
        "count": len(items),
        "prepared": sum(1 for item in items if item.get("status") == "prepared"),
        "lock_blocked": sum(1 for item in items if item.get("status") == "lock_blocked"),
        "failed": sum(1 for item in items if item.get("status") == "error"),
        "items": items,
    }
    editorial_input = directory / "editorial.input.json"
    _write_json(
        editorial_input,
        {
            "schema_version": BATCH_SCHEMA_VERSION,
            "batch_id": batch_id,
            "posts": contexts,
        },
    )
    manifest["editorial_input"] = str(editorial_input)
    # The presence of an optional media checkpoint is not an execution decision.
    # Only contexts that passed preparation enter the next stage.
    manifest["next_step"] = {
        "command": "editorial-generate-batch",
        "input_file": str(editorial_input),
        "post_ids": [context["post_id"] for context in contexts],
    } if contexts else None
    _write_json(directory / "manifest.json", manifest)
    return {
        "schema_version": BATCH_SCHEMA_VERSION,
        "batch_id": batch_id,
        "manifest": str(directory / "manifest.json"),
        "count": len(items),
        "prepared": manifest["prepared"],
        "lock_blocked": manifest["lock_blocked"],
        "failed": manifest["failed"],
        "items": items,
        "editorial_input": str(editorial_input),
        "next_step": manifest["next_step"],
    }


__all__ = [
    "BATCH_SCHEMA_VERSION",
    "BatchAlreadyInitializedError",
    "BatchError",
    "wordpress_text",
    "batch_directory",
    "new_batch_id",
    "load_editorial_batch",
    "load_vision_batch",
    "load_media_resolve_batch",
    "prepare_batch",
    "validate_batch_id",
]
