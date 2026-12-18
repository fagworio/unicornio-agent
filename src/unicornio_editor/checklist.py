"""Pre-publication checklist: deterministic, sequential, fail-closed.

Each rule defined in the editorial policy is evaluated in order and reported
as pass / fail / skip. Publishing a post should only happen when every item
passes (``all_passed == True``).

The checklist never writes to WordPress — it is a read-only gate that runs
against the post snapshot, the validated editorial JSON and the final
content that would be published.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .config import Config
from .content_quality import ContentQualityError, minimum_image_count, validate_content_quality, word_count
from .editorial_schema import EditorialValidationError, validate_editorial
from .html_cleaner import has_empty_paragraphs
from .language import editorial_language_report
from .list_quality import ListContentError, list_item_media_coverage, validate_list_content
from .media.vision_gate import (
    VisionGateError,
    VisionInputUnavailable,
    image_input_sha256,
    prepare_vision_image_input,
    verify_image_subject_decision,
    vision_config_ready,
)
from .media.wordpress_media import attachment_image_urls
from .trailer import has_youtube_embed, trailer_search_evidence_matches_cache
from .wordpress import WordPressClient

_CTA_MARKER = "Confira mais novidades em nosso Portal de"
_IMG_RE = re.compile(r"<img\b[^>]*\bsrc=\"([^\"]+)\"", re.IGNORECASE)
_HEADING_RE = re.compile(r"<h([1-4])\b[^>]*>", re.IGNORECASE)


def _canonical_image_url(value: str) -> str:
    parsed = urlsplit(str(value or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return str(value or "").strip().split("?", 1)[0]
    path = re.sub(r"-\d+x\d+(\.[A-Za-z0-9]+)$", r"\1", parsed.path)
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path.rstrip("/") or "/", "", ""))


def _html_semantics_errors(content: str) -> list[str]:
    """Validate the final WordPress body, not an editorial draft."""
    errors: list[str] = []
    def _without_canonical_cta(match: re.Match[str]) -> str:
        heading = re.sub(r"<[^>]+>", " ", match.group(0))
        return "" if _CTA_MARKER.casefold() in heading.casefold() else match.group(0)

    # The canonical CTA is an H3 in the final template and may contain an
    # anchor around "Notícias". It is navigation, not an editorial heading.
    semantic_content = re.sub(
        r"<h3\b[^>]*>.*?</h3>",
        _without_canonical_cta,
        str(content or ""),
        flags=re.IGNORECASE | re.DOTALL,
    )
    headings = [int(value) for value in _HEADING_RE.findall(semantic_content)]
    if 1 in headings:
        errors.append("H1 interno no corpo")
    previous = 1
    for level in headings:
        if level == 1:
            continue
        if level > previous + 1:
            errors.append(f"salto de H{previous} para H{level}")
        previous = level
    if has_empty_paragraphs(str(content or "")):
        errors.append("parágrafo vazio")
    return errors


def _project_root(backup_path: str | Path | None) -> Path:
    """Raiz do projeto a partir de backups/<id>/snapshot.json (robusto).

    Sobe na arvore ate encontrar um diretorio que contenha ``backups/`` ou
    ``work/`` (o repo do projeto). Fallback: cwd. Nunca usa indices fixos
    (``parents[2]`` quebrava silenciosamente com layouts diferentes e gravava
    o cache de visao em local global — ex.: /work/vision_cache.json —, o que
    contaminava execucoes e projetos).
    """
    if not backup_path:
        return Path(".")
    start = Path(str(backup_path)).resolve()
    for parent in [start, *start.parents]:
        if (parent / "backups").is_dir() or (parent / "work").is_dir():
            return parent
    return Path(".")


def required_image_count(words: int, *, title: str = "", content: str = "") -> int:
    """Política 2/4/6 pública (mesma fonte do gate ``imagens_no_corpo``).

    O ``media-validate`` precisa calcular a capacidade (required/valid/missing)
    exatamente como o checklist faz — duas implementações divergiriam e o agente
    corrigiria o plano para um número que o apply recusa.
    """
    return _required_image_count(words, title=title, content=content)


def required_image_count_for_content(content: str, *, title: str = "") -> int:
    """Canonical image minimum for one editorial body.

    Callers that possess HTML should use this helper instead of independently
    counting words. Auxiliary blocks added later by composition therefore do
    not silently move the article into another 2/4/6 band.
    """
    body = str(content or "")
    return required_image_count(word_count(body), title=title, content=body)


def v1_image_quota(content: str, *, title: str = "") -> tuple[int, int]:
    """Return (editorial words, required inline images) under V1's 2/2/4 rule.

    Count current article copy, not the canonical footer or media presentation
    added by the builder. Use raw WordPress HTML on readback, not a saved draft:
    a real text edit must still move a post across a quota boundary. Do not use
    this projection for relevance, image positions, attachment identity or hashes.
    """
    from .builder import strip_canonical_footer

    structure = strip_canonical_footer(str(content or ""))
    body = re.sub(
        r"<(figcaption|iframe)\b[^>]*>.*?</\1\s*>",
        " ",
        structure,
        flags=re.IGNORECASE | re.DOTALL,
    )
    body = re.sub(
        r"\[caption(?:\s+[^\[\]]*)?\](.*?)\[/caption\s*\]",
        lambda match: " " if re.search(r"<img\b", match[1], re.IGNORECASE) else match[0],
        body,
        flags=re.IGNORECASE | re.DOTALL,
    )

    def without_credit(match: re.Match[str]) -> str:
        attr = re.search(r"""(?:^|\s)class\s*=\s*(['"])(.*?)\1""",
                         match[1], re.IGNORECASE | re.DOTALL)
        if attr and {"image-credit", "wp-caption-text"} & set(attr[2].casefold().split()):
            return " "
        return match[0]

    body = re.sub(r"<p\b([^>]*)>.*?</p\s*>", without_credit, body,
                  flags=re.IGNORECASE | re.DOTALL)
    words = word_count(body)
    return words, _required_image_count(words, title=title, content=structure, v1_article_quota=True)


def _required_image_count(
    words: int, *, title: str, content: str, v1_article_quota: bool = False,
) -> int:
    """Keep legacy/listicle minima; use 2/2/4 only for ordinary V1 posts.

    Other callers retain the original 2/4/6 contract. A detected listicle
    always retains its existing word-count floor and per-item minimum.
    """
    from .list_quality import detect_list_format

    promised = detect_list_format(title or "", content or "")
    if promised is not None:
        return max(minimum_image_count(words), promised)
    if v1_article_quota:
        return 2 if words <= 1000 else 4
    return minimum_image_count(words)


def _check_core_post_gates(
    check,
    *,
    post: Mapping[str, Any],
    editorial: Mapping[str, Any],
    content: str,
    backup_path: str | Path | None,
    config: Config,
) -> tuple[Mapping[str, Any], dict[str, Any], Mapping[str, Any]]:
    """Evaluate core post, relevance, content, language, and source gates (1-5)."""
    # 1. Backup snapshot before any processing.
    backup_ok = bool(backup_path) and Path(str(backup_path)).exists()
    check("backup", backup_ok, f"snapshot: {backup_path}" if backup_ok else "snapshot ausente")

    # 2. Only pending posts enter the editorial pipeline.
    status = str(post.get("status") or "")
    check("status_pending", status == "pending", f"status atual: {status or 'desconhecido'}")

    # 3. Relevance classification with confidence above the threshold.
    relevance = editorial.get("site_relevance") or {}
    decision = relevance.get("decision")
    confidence = relevance.get("confidence")
    try:
        confidence = float(confidence)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        confidence = 0.0
    relevance_ok = decision == "process" and confidence >= config.min_relevance_confidence
    check(
        "relevancia",
        relevance_ok,
        f"decision={decision or 'ausente'}, confidence={confidence:.2f} "
        f"(minimo {config.min_relevance_confidence:.2f})",
    )

    # 4. Content must be non-empty and readable.
    cleaned = editorial.get("cleaned_html")
    content_ok = isinstance(cleaned, str) and bool(cleaned.strip())
    check("conteudo_nao_vazio", content_ok, "cleaned_html preenchido" if content_ok else "cleaned_html vazio")
    language_report = editorial_language_report(
        title=str((post.get("title") or {}).get("raw") or (post.get("title") or {}).get("rendered") or ""),
        content=content,
        seo_title=str((editorial.get("seo") or {}).get("title") or ""),
        meta_description=str((editorial.get("seo") or {}).get("meta_description") or ""),
    )
    if language_report["passed"]:
        language_detail = (
            f"idioma={language_report['language']} confidence={language_report['confidence']:.2f}"
        )
    else:
        language_detail = (
            "campos predominantemente em inglês: "
            + ", ".join(language_report.get("failing_fields") or [])
            + f" (confidence={language_report['confidence']:.2f})"
        )
    check("idioma_pt_br", bool(language_report["passed"]), language_detail)
    # P0 (auditoria): o corpo não pode ser a saída de um comando do CLI. O
    # acidente do post 114180 publicou {"post_id":..., "cleaned_html":...} na
    # cara do leitor. Verifica o editorial E o conteúdo REAL do WordPress: o
    # checklist protege o que será publicado, e pode divergir do editorial
    # (ex.: cleaned_html correto no latest.json, content contaminado no WP).
    from .content_quality import looks_like_operational_envelope

    envelope_editorial = looks_like_operational_envelope(
        str(editorial.get("cleaned_html") or "")
    )
    envelope_wordpress = looks_like_operational_envelope(str(content or ""))
    check(
        "conteudo_sem_metadados_operacionais",
        not envelope_editorial and not envelope_wordpress,
        "corpo é texto editorial"
        if not envelope_editorial and not envelope_wordpress
        else (
            "corpo parece saída de comando do CLI (JSON operacional: post_id/cleaned_html)"
            + (" [wordpress]" if envelope_wordpress else " [editorial]")
        ),
    )

    # 5. Source block: original_link exists -> canonical Fonte must be present.
    meta = post.get("meta") if isinstance(post.get("meta"), Mapping) else {}
    original_link = meta.get("original_link")
    original_link = original_link.strip() if isinstance(original_link, str) else None
    if original_link:
        has_fonte = "Fonte:" in content and original_link in content
        check("fonte_original_link", has_fonte, f"original_link presente; bloco Fonte {'ok' if has_fonte else 'AUSENTE no conteudo'}")
    else:
        check("fonte_original_link", True, "sem original_link; bloco Fonte nao exigido", skipped=True)

    return relevance, language_report, meta


def _check_text_and_schema_gates(
    check,
    *,
    post: Mapping[str, Any],
    editorial: Mapping[str, Any],
    content: str,
    config: Config,
    relevance: Mapping[str, Any],
    categories: Any,
) -> None:
    """Evaluate CTA, HTML semantics, text quality, list structure, and schema (10-14)."""
    # 10. Canonical CTA must be present.
    check("cta_canonico", _CTA_MARKER in content, "CTA canonico presente" if _CTA_MARKER in content else "CTA AUSENTE")

    # 11. Final HTML semantics: the template owns H1, while editorial content
    # must use a continuous H2/H3/H4 hierarchy.
    semantic_errors = _html_semantics_errors(content)
    check(
        "html_semantics",
        not semantic_errors,
        "HTML semântico válido" if not semantic_errors else "; ".join(semantic_errors),
    )

    # 12. Text quality gates (keyword, dashes, AI phrasing, subheadings).
    try:
        seo = editorial.get("seo") if isinstance(editorial.get("seo"), Mapping) else {}
        post_title = post.get("title") if isinstance(post, Mapping) else ""
        if isinstance(post_title, Mapping):
            post_title = post_title.get("raw") or post_title.get("rendered") or ""
        quality = validate_content_quality(
            content,
            title=str(seo.get("title") or editorial.get("title") or post_title or ""),
            focus_keyword=str(seo.get("focus_keyword") or ""),
            matched_topics=relevance.get("matched_topics") or [],
            allowed_topics=config.site_topics,
        )
        check("qualidade_texto", True, f"{quality['words']} palavras, qualidade ok")
    except ContentQualityError as exc:
        check("qualidade_texto", False, str(exc))

    # 13. Numbered-list structural validation when applicable.
    try:
        validate_list_content(
            str((post.get("title") or {}).get("raw") or editorial.get("seo", {}).get("title") or ""),
            content,
            categories,
        )
        check("estrutura_lista", True, "estrutura de lista validada (ou nao aplicavel)")
    except ListContentError as exc:
        check("estrutura_lista", False, str(exc))

    # 14. Strict editorial schema validation.
    try:
        validate_editorial(
            editorial,
            min_confidence=config.min_relevance_confidence,
            media_source_policy=str(getattr(config, "media_source_policy", "strict")),
        )
        check("schema_editorial", True, "JSON editorial valido no schema estrito")
    except EditorialValidationError as exc:
        check("schema_editorial", False, str(exc))


def run_pre_publish_checklist(
    *,
    post: Mapping[str, Any],
    editorial: Mapping[str, Any],
    content: str,
    backup_path: str | Path | None,
    config: Config,
    client: WordPressClient | None = None,
    attempts: int = 0,
    media_context: Mapping[str, Any] | None = None,
    v1_visual_featured: bool = False,
    technical_cover_only: bool = False,
    v1_media_quota: bool = False,
) -> dict[str, Any]:
    """Run every policy rule in sequence and report the result per item."""
    if not isinstance(post, Mapping):
        raise TypeError("post must be a mapping")
    if not isinstance(editorial, Mapping):
        raise TypeError("editorial must be a mapping")
    if not isinstance(content, str):
        raise TypeError("content must be a string")

    items: list[dict[str, Any]] = []

    def check(
        name: str,
        ok: bool,
        detail: str,
        skipped: bool = False,
        invalid_media: list[dict[str, Any]] | None = None,
        blocker: str | None = None,
        phase: str | None = None,
        retryable: bool = False,
        error: bool = False,
    ) -> None:
        item: dict[str, Any] = {
            "name": name,
            "status": "skip" if skipped else ("error" if error else ("pass" if ok else "fail")),
            "detail": detail,
        }
        if invalid_media:
            item["invalid_media"] = invalid_media
        if blocker:
            item["blocker"] = blocker
        if phase:
            item["phase"] = phase
        if retryable:
            item["retryable"] = True
        items.append(item)

    relevance, language_report, meta = _check_core_post_gates(
        check,
        post=post,
        editorial=editorial,
        content=content,
        backup_path=backup_path,
        config=config,
    )

    # 6. Body images per content length (SEO rule: 2/4/6 minimum). The
    #    minimum ALWAYS holds — an image-less post must not be published.
    #    Listicles get their own floor (max(2, item count)) so the 2/4/6 rule
    #    never conflicts with the one-image-per-item structural rule.
    visual_identity_policy = 0
    if isinstance(media_context, Mapping):
        try:
            visual_identity_policy = int(media_context.get("visual_identity_policy") or 0)
        except (TypeError, ValueError):
            visual_identity_policy = 0
    quota_content = content
    if visual_identity_policy >= 4:
        from .builder import strip_canonical_footer

        quota_content = strip_canonical_footer(content)
    elif isinstance(media_context, Mapping):
        supplied_quota = media_context.get("quota_content")
        if isinstance(supplied_quota, str) and supplied_quota.strip():
            quota_content = supplied_quota
    layout_policy = media_context.get("layout_policy") if isinstance(media_context, Mapping) else None
    canonical_editorial_body = str(editorial.get("cleaned_html") or "")
    if layout_policy and canonical_editorial_body.strip():
        # The 2/4/6 band is based on source editorial copy, not media captions
        # or composed template blocks that are absent from that source.
        quota_content = canonical_editorial_body
    raw_title = post.get("title")
    if isinstance(raw_title, Mapping):
        title_str = str(raw_title.get("raw") or raw_title.get("rendered") or "")
    else:
        title_str = str(raw_title or "")
    # V2 publisher supplies the original editorial body (without composed
    # CTA/source boilerplate) so current policy, not stale serialized
    # `required`, determines the quota. Preserve the legacy contract elsewhere.
    if v1_media_quota:
        words, required = v1_image_quota(content, title=title_str)
    else:
        words = word_count(quota_content)
        required = _required_image_count(words, title=title_str, content=quota_content)
    if not v1_media_quota and visual_identity_policy < 4 and isinstance(media_context, Mapping):
        inline_context = media_context.get("inline")
        raw_required = inline_context.get("required") if isinstance(inline_context, Mapping) else None
        if isinstance(raw_required, int) and not isinstance(raw_required, bool) and raw_required >= 0:
            required = raw_required
    required_ideal = required
    from .list_quality import detect_list_format

    categories = editorial.get("categories") or post.get("categories") or ()
    is_list = detect_list_format(title_str, content, categories) is not None
    layout_validation: dict[str, Any] = {"valid": False, "present": False, "reason": "not_provided"}
    if layout_policy:
        from .pipeline_v2.media_layout import validate_normal_article_layout_policy

        layout_body = str(editorial.get("cleaned_html") or "")
        layout_validation = validate_normal_article_layout_policy(
            layout_body,
            layout_policy,
            target_ideal=required_ideal,
            media=media_context,
            listicle=is_list,
        )
        check(
            "media_layout_policy",
            bool(layout_validation.get("valid")),
            (
                "redução de layout estrutural comprovada: "
                f"ideal={required_ideal}, efetivo={layout_validation.get('target_effective')}"
                if layout_validation.get("valid") and layout_validation.get("target_effective") != required_ideal
                else "capacidade de layout verificada"
                if layout_validation.get("valid")
                else "política de layout ausente, divergente ou inválida: "
                + str(layout_validation.get("reason") or "invalid")
            ),
            blocker="structure" if not layout_validation.get("valid") else None,
            phase="editorial" if not layout_validation.get("valid") else None,
        )
        if layout_validation.get("valid"):
            required = int(layout_validation["target_effective"])
    from .media.relevance import iter_content_images

    img_items = iter_content_images(content)
    inline_images = [str(item.get("src") or "").strip() for item in img_items]
    inline_images = [url for url in inline_images if url]
    inline_assets: list[Mapping[str, Any]] = []
    if isinstance(media_context, Mapping):
        inline_payload = media_context.get("inline")
        if isinstance(inline_payload, Mapping):
            inline_assets = [item for item in (inline_payload.get("accepted") or []) if isinstance(item, Mapping)]
    confirmed_duplicate_urls = {
        _canonical_image_url(str(asset.get("media_url") or ""))
        for asset in inline_assets
        if str((asset.get("visual_verification") or {}).get("decision") or "") in {"SAME_IMAGE", "SAME_ART_CROP"}
    }
    v2_valid_inline_urls: set[str] = set()
    # The quota is based on final, canonical frames. WordPress size variants
    # of the same attachment do not inflate the 2/4/6 count.
    if visual_identity_policy >= 4 and isinstance(media_context, Mapping):
        from .pipeline_v2.media_accounting import account_visual_media

        accounting = account_visual_media(media_context, required_inline=required)
        valid_ids = set(accounting.valid_inline_ids)
        proven_urls = {
            _canonical_image_url(str(asset.get("media_url") or ""))
            for asset in inline_assets
            if str(asset.get("media_id") or "").isdigit()
            and int(asset.get("media_id") or 0) in valid_ids
            and str(asset.get("media_url") or "").strip()
        }
        v2_valid_inline_urls = proven_urls
        image_count = len({_canonical_image_url(url) for url in inline_images} & proven_urls)
    else:
        image_count = len({_canonical_image_url(url) for url in inline_images} - confirmed_duplicate_urls)

    # Opcao A: o minimo e dimensionado pela DISPONIBILIDADE REAL de frames
    # visualmente distintos. O gate imagens_similares bloqueia as repetidas; o
    # minimo efetivo cai para o que existe (obras com poucos frames reais nao
    # devem repetir o mesmo frame so para atingir a cota).
    img_urls = [str(item.get("src") or "").strip() for item in img_items]
    img_urls = [u for u in img_urls if u]
    img_hashes = None
    distinct_frames = None
    required_effective = required
    if len(img_urls) >= 2:
        try:
            from .media.visual_hash import distinct_image_count, image_hashes

            img_hashes = image_hashes(img_urls, url_policy=config.remote_url_policy)
            distinct_frames = distinct_image_count(img_urls, hashes=img_hashes)
        except Exception:  # noqa: BLE001 - deps/rede: mantem a politica cheia
            img_hashes = None
            distinct_frames = None
    # Fase 1: o pHash NUNCA reduz o mínimo exigido (2/4/6 por palavras).
    # Antes `required_effective = distinct_frames` transformava "6 URLs com 3
    # frames reais" em "mínimo 3" — o post passava alegando que só existiam 3
    # imagens disponíveis, quando o pHash só provou que 3 daquelas 6 URLs são o
    # mesmo frame. O pHash responde OUTRA pergunta, no gate `imagens_similares`:
    # "as N URLs do corpo representam N imagens distintas?". O único caminho
    # para dispensar o mínimo é o waiver de busca esgotada (abaixo).
    required_effective = required

    search_progress = media_context.get("search") if isinstance(media_context, Mapping) else None
    enrichment_round = 0
    if isinstance(media_context, Mapping):
        try:
            enrichment_round = int(media_context.get("enrichment_round") or 0)
        except (TypeError, ValueError):
            enrichment_round = 0
    _motivo = f"{words} palavras exigem >= {required_effective} imagens distintas"
    if distinct_frames is not None and distinct_frames < required:
        _motivo += f" (politica {required}; {distinct_frames} frames distintos detectados)"
    check(
        "imagens_no_corpo",
        image_count >= required_effective,
        f"{_motivo}; conteudo tem {image_count}",
    )

    if is_list:
        coverage = list_item_media_coverage(
            title_str,
            content,
            media_context or {},
            categories,
        )
        check(
            "list_item_media_coverage",
            bool(coverage.get("passed")),
            "cada item possui imagem inline distinta e correspondente"
            if coverage.get("passed")
            else "itens sem imagem correspondente: " + ", ".join(map(str, coverage.get("missing") or [])),
            blocker="inline_missing" if not coverage.get("passed") else None,
            phase="media" if not coverage.get("passed") else None,
        )

    # 6b. Every inline image must be semantically related to the cited subject
    #     (deterministic entity-overlap gate; generic concept matches fail).
    from .media.relevance import extract_entities, image_is_relevant, iter_content_images

    content_images = iter_content_images(content)
    closing_repeat_valid = False
    post_featured_id = post.get("featured_media")
    if not is_list and isinstance(media_context, Mapping) and layout_validation.get("valid"):
        repeat_claim = media_context.get("closing_featured_repeat")
        featured_payload = media_context.get("featured")
        policy_repeat = layout_policy.get("closing_featured_repeat") if isinstance(layout_policy, Mapping) else None
        placement_plan = layout_policy.get("placement_plan") if isinstance(layout_policy, Mapping) else None
        search_proof = media_context.get("search")
        waiver_proof = media_context.get("waiver")
        if (
            isinstance(repeat_claim, Mapping)
            and isinstance(featured_payload, Mapping)
            and isinstance(policy_repeat, Mapping)
            and isinstance(placement_plan, list)
            and placement_plan
            and featured_payload.get("status") == "valid"
            and isinstance(post_featured_id, int)
            and not isinstance(post_featured_id, bool)
            and post_featured_id > 0
            and featured_payload.get("media_id") == post_featured_id
            and isinstance(search_proof, Mapping)
            and search_proof.get("completed") is True
            and search_proof.get("exhausted") is True
            and search_proof.get("completion_reason") == "EXHAUSTED_VERIFIED"
            and isinstance(waiver_proof, Mapping)
            and waiver_proof.get("applied") is True
            and repeat_claim.get("role") == "closing_featured_repeat"
            and repeat_claim.get("placement") == "after_editorial_body"
            and repeat_claim.get("media_id") == post_featured_id
            and repeat_claim.get("media_url") == policy_repeat.get("media_url")
            and repeat_claim.get("asset_sha256") == policy_repeat.get("asset_sha256") == featured_payload.get("sha256")
            and repeat_claim.get("asset_phash") == policy_repeat.get("asset_phash") == featured_payload.get("phash")
            and repeat_claim.get("visual_group_id") == policy_repeat.get("visual_group_id") == featured_payload.get("visual_group_id")
            and repeat_claim.get("body_sha256") == policy_repeat.get("body_sha256") == layout_policy.get("body_sha256")
            and repeat_claim.get("placement_plan_sha256") == policy_repeat.get("placement_plan_sha256") == layout_policy.get("placement_plan_sha256")
            and repeat_claim.get("paragraph_index") == placement_plan[-1].get("paragraph_index")
            and placement_plan[-1].get("anchor") == "after_editorial_body"
            and len(content_images) >= 1
        ):
            from .media.text import plain_text

            feature_url = _canonical_image_url(str(featured_payload.get("media_url") or ""))
            repeated_positions = [
                index for index, image in enumerate(content_images)
                if _canonical_image_url(str(image.get("src") or "")) == feature_url
            ]
            last_image = content_images[-1]
            expected_alt = plain_text(str(featured_payload.get("alt_text") or ""))
            closing_repeat_valid = bool(
                repeat_claim.get("media_url") == feature_url
                and repeated_positions == [len(content_images) - 1]
                and plain_text(str(last_image.get("alt") or "")) == expected_alt
            )
    # Policy v4: media accepted after visual-identity rollout must carry a
    # durable identity and a positive (INITIAL/DIFFERENT) verification.  The
    # marker keeps historical serialized states backward compatible until the
    # resolver has materialised their attachment fingerprints.
    if isinstance(media_context, Mapping) and visual_identity_policy >= 4:
        identity_assets = [*inline_assets]
        featured_payload = media_context.get("featured")
        if isinstance(featured_payload, Mapping) and featured_payload.get("status") == "valid":
            identity_assets.append(featured_payload)
        confirmed_duplicates = [
            asset for asset in inline_assets
            if str((asset.get("visual_verification") or {}).get("decision") or "") in {"SAME_IMAGE", "SAME_ART_CROP"}
        ]
        # A list may repeat its featured only as its final editorial image; it
        # remains outside the image quota but is not an identity-gate failure.
        permitted_list_repeat = False
        permitted_duplicate_ids: set[int] = set()
        if (
            is_list and len(confirmed_duplicates) == 1 and img_items
            and isinstance(featured_payload, Mapping)
            and featured_payload.get("media_id") is not None
        ):
            duplicate = confirmed_duplicates[0]
            duplicate_url = _canonical_image_url(str(duplicate.get("media_url") or ""))
            duplicate_of = str((duplicate.get("visual_verification") or {}).get("duplicate_of") or "")
            permitted_list_repeat = (
                duplicate_of == str(featured_payload["media_id"])
                and duplicate_url == _canonical_image_url(str(img_items[-1].get("src") or ""))
            )
            if permitted_list_repeat and duplicate.get("media_id") is not None:
                permitted_duplicate_ids.add(int(duplicate["media_id"]))
        missing_identity = [
            str(asset.get("media_id") or "?") for asset in identity_assets
            if not (
                asset.get("sha256") and asset.get("phash") and asset.get("visual_group_id")
                and (
                    str((asset.get("visual_verification") or {}).get("decision") or "") in {"INITIAL", "DIFFERENT"}
                    or asset.get("media_id") in permitted_duplicate_ids
                )
            )
        ]
        check(
            "visual_identity_verified",
            not missing_identity,
            "identidade visual persistida" if not missing_identity else "mídia sem identidade visual verificável: " + ", ".join(missing_identity),
        )

        evidence_matches_current_media = media_context.get("visual_identity_evidence_valid", True) is True
        check(
            "visual_identity_matches_current_media",
            evidence_matches_current_media,
            "evidência visual corresponde às imagens e featured atuais"
            if evidence_matches_current_media
            else "evidência visual ausente, inválida ou divergente do conjunto atual de mídia",
        )
        application_contract = media_context.get("media_application_contract")
        if isinstance(application_contract, Mapping):
            accepted_contract = {
                int(value) for value in (application_contract.get("accepted") or [])
                if str(value).isdigit()
            }
            applied_contract = {
                int(value) for value in (application_contract.get("applied") or [])
                if str(value).isdigit()
            }
            surplus_contract = {
                int(value) for value in (application_contract.get("accepted_working_not_applied") or [])
                if str(value).isdigit()
            }
            body_applied_ids = {
                int(str(asset.get("media_id")))
                for asset in inline_assets
                if str(asset.get("media_id") or "").isdigit()
                and _canonical_image_url(str(asset.get("media_url") or ""))
                in {_canonical_image_url(url) for url in inline_images}
            }
            contract_valid = (
                accepted_contract == applied_contract | surplus_contract
                and applied_contract <= body_applied_ids
                and (
                    not surplus_contract
                    or (
                        application_contract.get("layout_reduction_authorized") is True
                        and application_contract.get("journal_readback_proven") is True
                    )
                )
            )
            check(
                "media_application_contract",
                contract_valid,
                "mídia aceita/aplicada reconciliada com readback e layout"
                if contract_valid
                else "contrato aceito/aplicado ausente, divergente ou sem prova de layout/readback",
                blocker="media_invalid" if not contract_valid else None,
                phase="media" if not contract_valid else None,
            )

        check(
            "media_duplicate_confirmed",
            not confirmed_duplicates or permitted_list_repeat,
            "sem duplicatas visuais confirmadas" if not confirmed_duplicates else
            "repetição de featured permitida apenas ao final da lista" if permitted_list_repeat else
            "duplicatas visuais confirmadas: " + ", ".join(str(item.get("media_id") or "?") for item in confirmed_duplicates),
            invalid_media=[
                {
                    "media_id": item.get("media_id"), "media_url": item.get("media_url"),
                    "duplicate_of": (item.get("visual_verification") or {}).get("duplicate_of"),
                    "method": (item.get("visual_verification") or {}).get("method"),
                    "confidence": (item.get("visual_verification") or {}).get("confidence"),
                }
                for item in confirmed_duplicates
            ],
        )

    def _asset_descriptor(url: str, ordinal: int) -> dict[str, Any]:
        clean_url = str(url or "").strip()
        base_url = clean_url.split("?", 1)[0]
        match = next(
            (
                item for item in inline_assets
                if str(item.get("media_url") or "").strip() in {clean_url, base_url}
                or str(item.get("media_url") or "").strip().split("?", 1)[0] == base_url
            ),
            None,
        )
        result: dict[str, Any] = {"url": clean_url}
        if match:
            if match.get("media_id") is not None:
                result["media_id"] = int(match["media_id"])
            if match.get("slot") is not None:
                result["slot"] = int(match["slot"])
        else:
            result["slot"] = ordinal
        return result

    def _descriptors_for(items: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        descriptors = [
            _asset_descriptor(str(item.get("src") or ""), index)
            for index, item in enumerate(items)
            if str(item.get("src") or "").strip()
        ]
        unique: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for descriptor in descriptors:
            key = (
                descriptor.get("media_id"),
                descriptor.get("url"),
                descriptor.get("slot"),
            )
            if key not in seen:
                seen.add(key)
                unique.append(descriptor)
        return unique
    image_entities = extract_entities(
        title=str(editorial.get("seo", {}).get("title") or ""),
        content_html=str(editorial.get("cleaned_html") or ""),
        focus_keyword=str(editorial.get("seo", {}).get("focus_keyword") or ""),
        game_name=editorial.get("game_name"),
    )
    irrelevant_images = [
        item
        for item in content_images
        if not image_is_relevant(
            alt_text=str(item.get("alt") or ""),
            credit_text=str(item.get("caption") or ""),
            source_url=str(item.get("src") or ""),
            entities=image_entities,
        )
    ]
    if content_images:
        check(
            "relevancia_imagens",
            not irrelevant_images,
            f"{len(content_images) - len(irrelevant_images)} relevante(s) de "
            f"{len(content_images)} imagem(ns); irrelevantes: "
            f"{', '.join(item.get('alt') or item.get('src') or '?' for item in irrelevant_images) or 'nenhuma'}",
            invalid_media=_descriptors_for(irrelevant_images),
        )
    else:
        check("relevancia_imagens", True, "sem imagens para validar", skipped=True)

    # 6c. No repeated image: each inline image must be distinct. Reusing the
    #     same URL several times in a post is low-quality editorial (the exact
    #     "same key art reused throughout" failure observed in production). A
    #     single source appearing more than once blocks READY until the agent
    #     replaces the duplicates with distinct imagery of the same work.
    from collections import Counter as _Counter

    # Comparacao pelo ARQUIVO BASE (sem o sufixo de tamanho do WordPress
    # "-1024x576"): a mesma imagem em tamanhos diferentes e a MESMA imagem
    # para o leitor — o gate precisa pegar esse caso (falso negativo
    # observado em producao: a mesma key art em variantes de tamanho).
    def _img_fingerprint(src: str | None) -> str:
        base = str(src or "").strip().split("?", 1)[0]
        return re.sub(r"-\d+x\d+(\.[A-Za-z0-9]+)$", r"\1", base)

    src_counts = _Counter(_img_fingerprint(item.get("src")) for item in content_images)
    repeated = [f"{src} (x{count})" for src, count in src_counts.items() if count > 1 and src]
    duplicate_images: list[Mapping[str, Any]] = []
    if content_images:
        seen_fingerprints: set[str] = set()
        for item in content_images:
            fingerprint = _img_fingerprint(item.get("src"))
            if fingerprint in seen_fingerprints:
                duplicate_images.append(item)
            else:
                seen_fingerprints.add(fingerprint)
        check(
            "imagens_duplicadas",
            not repeated,
            (
                f"{len(content_images)} imagem(ns); repetidas: {', '.join(repeated[:3])}"
                if repeated
                else f"{len(content_images)} imagem(ns) distintas"
            ),
            invalid_media=_descriptors_for(duplicate_images),
        )
    else:
        check("imagens_duplicadas", True, "sem imagens para validar", skipped=True)

    # 6d. Imagens visualmente repetidas (pHash): o MESMO frame replicado por
    #     fontes diferentes tem URL/bytes diferentes (recompressao) mas e a
    #     MESMA imagem para o leitor — o checklist de URL nao pega (falso
    #     negativo observado: 3 prints identicos de fontes distintas).
    urls = img_urls
    if len(urls) >= 2:
        try:
            from .media.visual_hash import image_hashes, similar_image_pairs

            if img_hashes is None:
                img_hashes = image_hashes(urls, url_policy=config.remote_url_policy)
            similares = similar_image_pairs(urls, hashes=img_hashes)
        except Exception:  # noqa: BLE001 - deps/rede: nao bloqueia o pipeline
            similares = []
        similar_invalid: list[Mapping[str, Any]] = []
        if similares:
            similar_urls = {str(pair[1]) for pair in similares}
            similar_invalid = [item for item in content_images if str(item.get("src") or "") in similar_urls]
        check(
            "imagens_similares",
            not similares,
            (
                "; ".join(f"{a.split('/')[-1]} = {b.split('/')[-1]} (dist {d})"
                          for a, b, d in similares[:2])
                if similares
                else f"{len(urls)} imagem(ns) visualmente distintas"
            ),
            invalid_media=_descriptors_for(similar_invalid),
        )
    else:
        check("imagens_similares", True, "sem imagens para validar", skipped=True)

    # 7. Featured image is mandatory before publishing.
    featured_raw = post.get("featured_media")
    featured = featured_raw if isinstance(featured_raw, int) and featured_raw > 0 else None
    featured_ok = featured is not None
    check(
        "imagem_destaque",
        featured_ok,
        (
            "capa original ausente: definir manualmente no WordPress"
            if technical_cover_only and not featured_ok
            else f"featured_media={featured_raw or 'vazio'} — obrigatoria para publicar"
        ),
    )

    v1_credit_only_featured = bool(
        not technical_cover_only and v1_visual_featured and config.media_source_policy == "credit_only" and featured_ok
    )
    featured_receipt = (media_context or {}).get("featured") if v1_credit_only_featured else None
    retained_featured = bool(
        isinstance(featured_receipt, Mapping) and featured_receipt.get("media_id") == featured
        and featured_receipt.get("retained") is True
    )
    attachment_snapshot = featured_receipt.get("attachment") if retained_featured else None

    def read_featured_attachment():
        if isinstance(attachment_snapshot, Mapping):
            return attachment_snapshot
        return client.get_media(featured)

    # 7b. Featured image must obey the portal ratio: exactly 1280x720.
    featured_details: dict[str, Any] = {}
    if featured_ok and client is not None:
        try:
            media = read_featured_attachment()
            details = media.get("media_details") or {}
            if isinstance(details, dict):
                featured_details = details
        except Exception:
            pass
    if featured_ok:
        width = featured_details.get("width")
        height = featured_details.get("height")
        proportion_ok = width == 1280 and height == 720
        check(
            "destaque_1280x720",
            proportion_ok,
            f"dimensoes atuais: {width or 'desconhecida'}x{height or 'desconhecida'} (exigido 1280x720)",
        )
    else:
        check("destaque_1280x720", True, "sem destaque para verificar", skipped=True)

    # 7c. Featured must depict the cited subject itself (source-only gate):
    #     the agent-written alt/credit can decorate a wrong image (e.g. a
    #     Disney castle captioned as Kingdom Hearts), but the real source
    #     file/page name of a true key art carries the game/work name.
    #     The REAL featured attachment is validated when the post already has
    #     one: url + title + alt of the attachment are evidence from the
    #     actual source (a normalized/reused featured keeps the original
    #     provenance), never agent-written text. The media_plan item is only
    #     consulted as intent before any media was uploaded (standalone
    #     checklist runs, dry-run).
    featured_plan_items = [
        item
        for item in (editorial.get("media_plan") or [])
        if isinstance(item, Mapping) and bool(item.get("is_featured"))
    ]
    featured_source_relevant: bool | None = None
    if not technical_cover_only and featured_ok and client is not None:
        try:
            media = read_featured_attachment()
            mtitle = str((media.get("title") or {}).get("rendered") or "")
            malt = str(media.get("alt_text") or "")
            murl = str(media.get("source_url") or "")
            featured_source_relevant = image_is_relevant(
                alt_text="",
                credit_text="",
                source_url=" ".join(part for part in (murl, mtitle, malt) if part),
                entities=image_entities,
                source_only=True,
            )
        except Exception:
            featured_source_relevant = None
    if not technical_cover_only and featured_source_relevant is None and featured_plan_items:
        featured_item = featured_plan_items[0]
        featured_source_relevant = image_is_relevant(
            alt_text="",
            credit_text="",
            source_url=" ".join(
                str(featured_item.get(key) or "")
                for key in ("direct_image_url", "source_page_url")
            ),
            search_query=str(featured_item.get("search_query") or ""),
            entities=image_entities,
            source_only=True,
        )
    expected_featured_sha = ""
    if (
        isinstance(featured_receipt, Mapping) and featured_receipt.get("media_id") == featured
        and (receipt_evidence := featured_receipt.get("vision_evidence"))
        and isinstance(receipt_evidence, Mapping)
        and receipt_evidence.get("image_role") == "featured"
        and receipt_evidence.get("verdict") == "accept"
        and receipt_evidence.get("image_sha256") == featured_receipt.get("sha256")
    ):
        expected_featured_sha = str(receipt_evidence["image_sha256"] or "")
    verify_featured_pixels_for_relevance = v1_credit_only_featured and (
        bool(expected_featured_sha) or retained_featured or featured_source_relevant is not True
    )
    featured_pixels_confirmed = False
    confirmed_v1_featured = None
    if technical_cover_only:
        check("destaque_relevancia", True, "capa original: apenas validação técnica", skipped=True)
    elif verify_featured_pixels_for_relevance:
        # Do not add an early textual failure: that would skip the actual
        # attachment read and Vision further down the checklist.
        pass
    elif featured_source_relevant is None:
        check("destaque_relevancia", True, "sem destaque para verificar", skipped=True)
    else:
        listed = ", ".join(sorted(image_entities)) or "nenhuma"
        check(
            "destaque_relevancia",
            featured_source_relevant,
            (
                "destaque retrata o assunto citado (origem com entidade: "
                f"{', '.join(sorted(image_entities)) or 'nenhuma'})"
                if featured_source_relevant
                else f"destaque SEM relacao com o assunto (origem sem entidades: {listed}); "
                "troque por key art/imagem do jogo/obra"
            ),
        )

    # The featured is an independent visual role. A normal article must not
    # repeat it in the body; a list/ranking may repeat it once, only as the
    # final editorial image. Compare canonical URLs first, then persisted V2
    # attachment identities when they are available.
    featured_url = ""
    featured_attachment: Mapping[str, Any] = {}
    if featured_ok and client is not None:
        try:
            featured_attachment = read_featured_attachment()
            featured_url = str((featured_attachment.get("source_url") or "")).strip()
        except Exception:
            featured_url = ""
    if visual_identity_policy >= 4 and isinstance(media_context, Mapping):
        featured_payload = media_context.get("featured")
        stored_featured_url = (
            str(featured_payload.get("media_url") or "").strip()
            if isinstance(featured_payload, Mapping)
            else ""
        )
        if featured_url and stored_featured_url:
            same_attachment_url = (
                _canonical_image_url(featured_url)
                == _canonical_image_url(stored_featured_url)
            )
            check(
                "featured_identity_matches_current_attachment",
                same_attachment_url,
                "URL canônica da featured corresponde ao attachment atual"
                if same_attachment_url
                else "URL canônica da featured diverge do attachment atual",
            )
        else:
            check(
                "featured_identity_matches_current_attachment",
                True,
                "URL do attachment indisponível; identidade da featured não pôde ser confirmada",
                error=True,
                retryable=True,
                blocker="provider_error",
                phase="media_validation",
            )
        # An imported <figure><img> can be relevant, WebP and dimensionally
        # plausible while still pointing at an untracked external hotlink.
        # For V2, every image in the final HTML must map to an accepted,
        # visually verified inline attachment (or the actual featured
        # attachment when an existing list/closing-repeat rule allows it).
        verified_attachment_urls = set(v2_valid_inline_urls)
        if featured_ok and featured_url:
            verified_attachment_urls.add(_canonical_image_url(featured_url))
        unverified_html_images = [
            (index, image) for index, image in enumerate(content_images)
            if _canonical_image_url(str(image.get("src") or ""))
            not in verified_attachment_urls
        ]
        # Do not echo full source URLs into persisted checklist diagnostics:
        # imported HTML can contain signed/query-token URLs.
        unverified_descriptors = []
        for index, image in unverified_html_images:
            try:
                source_host = (urlsplit(str(image.get("src") or "")).hostname or "")[:120]
            except ValueError:
                source_host = ""
            unverified_descriptors.append({
                "slot": index,
                "source_host": source_host,
                "reason_code": "attachment_not_reconciled",
            })
        check(
            "imagens_attachment_verificado",
            not unverified_html_images,
            (
                f"{len(content_images) - len(unverified_html_images)} imagem(ns) ligada(s) a attachments V2 verificados"
                if not unverified_html_images
                else f"{len(unverified_html_images)} imagem(ns) do HTML sem attachment V2 tecnicamente verificado"
            ),
            invalid_media=unverified_descriptors,
            blocker="media_origin" if unverified_html_images else None,
            phase="media_validation" if unverified_html_images else None,
        )
    # V1 technical mode keeps the original cover independent from subject
    # Vision and does not infer cover identity from perceptual similarity.
    # A WordPress size is an alias only when the same attachment lists it.
    cover_repeat_proof: list[dict[str, Any]] = []
    inline_url_key = str.strip if technical_cover_only else _canonical_image_url
    inline_ids_by_url: dict[str, int] = {}
    if isinstance(media_context, Mapping):
        inline_context = media_context.get("inline")
        if isinstance(inline_context, Mapping):
            for asset in inline_context.get("accepted") or []:
                if isinstance(asset, Mapping) and asset.get("media_id") is not None:
                    inline_ids_by_url[inline_url_key(str(asset.get("media_url") or ""))] = int(asset["media_id"])
    if technical_cover_only:
        confirmed_cover_urls = set(attachment_image_urls(featured_attachment, featured)) if featured_ok else set()
        for index, item in enumerate(content_images):
            src = str(item.get("src") or "").strip()
            proof = (
                "same_attachment_id" if featured_ok and inline_ids_by_url.get(src) == featured else
                "wordpress_attachment_url" if src in confirmed_cover_urls else None
            )
            if proof:
                cover_repeat_proof.append({"image_index": index, "proof": proof})
        repeated_featured_indexes = [row["image_index"] for row in cover_repeat_proof]
    else:
        repeated_featured_indexes = [
            index for index, item in enumerate(content_images)
            if (
                featured_url and _canonical_image_url(str(item.get("src") or "")) == _canonical_image_url(featured_url)
            ) or (
                featured_ok
                and inline_ids_by_url.get(_canonical_image_url(str(item.get("src") or ""))) == featured
            )
        ]
    # URL identity is not enough for re-compressed copies of the same key art.
    # The visual hash is deliberately fail-soft: an unavailable attachment is
    # not proof of equality, while a confirmed pair is never publishable as a
    # separate inline frame.
    if not technical_cover_only and featured_url and img_urls:
        try:
            from .media.visual_hash import image_hashes, similar_image_pairs

            pairs = similar_image_pairs(
                [featured_url, *img_urls],
                hashes=image_hashes(
                    [featured_url, *img_urls], url_policy=config.remote_url_policy
                ),
            )
            duplicate_inline_urls = {
                right if left == featured_url else left
                for left, right, _distance in pairs
                if featured_url in {left, right}
            }
            repeated_featured_indexes.extend(
                index for index, item in enumerate(content_images)
                if str(item.get("src") or "") in duplicate_inline_urls
            )
        except Exception:  # noqa: BLE001 - visual pHash remains fail-soft
            pass
    repeated_featured_indexes = sorted(set(repeated_featured_indexes))
    featured_inline_ok = not repeated_featured_indexes
    if repeated_featured_indexes and is_list:
        featured_inline_ok = (
            len(repeated_featured_indexes) == 1
            and repeated_featured_indexes[0] == len(content_images) - 1
        )
    elif repeated_featured_indexes and closing_repeat_valid:
        featured_inline_ok = (
            len(repeated_featured_indexes) == 1
            and repeated_featured_indexes[0] == len(content_images) - 1
        )
    check(
        "featured_inline_position",
        featured_inline_ok,
        (
            "featured não se repete no corpo"
            if not repeated_featured_indexes else
            "featured repetida uma vez ao final da lista"
            if is_list and featured_inline_ok else
            "featured repetida uma vez no fechamento normal com identidade e layout comprovados"
            if closing_repeat_valid and featured_inline_ok else
            f"featured repetida no corpo nas posições {repeated_featured_indexes}"
        ),
    )
    if cover_repeat_proof:
        items[-1]["identity_evidence"] = cover_repeat_proof

    # 8. Every published image must be WebP.
    image_urls = list(inline_images)
    if featured_ok and client is not None:
        try:
            media = read_featured_attachment()
            source_url = (media.get("source_url") or "").strip()
            if source_url:
                image_urls.append(source_url)
        except Exception:
            pass  # media lookup failure is reported by the item below
    non_webp = [url for url in image_urls if not url.lower().endswith(".webp")]
    if technical_cover_only and featured_ok:
        try:
            actual_cover = read_featured_attachment() if client is not None else {}
            cover_format_ok = (actual_cover.get("id") == featured
                               and actual_cover.get("mime_type") == "image/webp"
                               and featured_url.lower().endswith(".webp"))
        except Exception:
            cover_format_ok = False
        check("destaque_formato", cover_format_ok, "anexo original deve ter identidade confirmada e formato WebP")
    non_webp_inline = [url for url in img_urls if not url.lower().endswith(".webp")]
    if image_urls:
        check(
            "imagens_webp",
            not non_webp,
            f"{len(image_urls)} imagem(ns); nao-webp: {len(non_webp)}",
            invalid_media=[_asset_descriptor(url, index) for index, url in enumerate(non_webp_inline)],
        )
    else:
        check("imagens_webp", True, "sem imagens para verificar", skipped=True)

    # 8b. Every inline image must declare real dimensions inside the portal
    #     content range (MIN..MAX wide) — the converter enforces it at apply
    #     time; this gate re-checks the final published content so a wrong
    #     source (tiny thumbnail, stretched art) cannot slip through.
    from .media.converter import MAX_INLINE_WIDTH, MIN_INLINE_WIDTH

    bad_dimensions: list[str] = []
    bad_dimension_items: list[Mapping[str, Any]] = []
    for tag in re.findall(r"<img\b[^>]*>", content, flags=re.IGNORECASE):
        src_match = re.search(r'\bsrc="([^"]+)"', tag, flags=re.IGNORECASE)
        src = src_match.group(1) if src_match else ""
        width_match = re.search(r'\bwidth="(\d+)"', tag, flags=re.IGNORECASE)
        height_match = re.search(r'\bheight="(\d+)"', tag, flags=re.IGNORECASE)
        if not width_match or not height_match:
            bad_dimensions.append("sem width/height")
            bad_dimension_items.append({"src": src})
            continue
        width = int(width_match.group(1))
        height = int(height_match.group(1))
        if not MIN_INLINE_WIDTH <= width <= MAX_INLINE_WIDTH or height <= 0:
            bad_dimensions.append(f"{width}x{height}")
            bad_dimension_items.append({"src": src})
    if inline_images:
        check(
            "dimensoes_imagens",
            not bad_dimensions,
            f"{len(inline_images)} imagem(ns); fora do padrao {MIN_INLINE_WIDTH}-{MAX_INLINE_WIDTH}px: "
            f"{', '.join(bad_dimensions) or 'nenhuma'}",
            invalid_media=_descriptors_for(bad_dimension_items),
        )
    else:
        check("dimensoes_imagens", True, "sem imagens para verificar", skipped=True)

    # 9. Trailer is optional enrichment; absence is not a READY blocker.
    game_name = editorial.get("game_name")
    if isinstance(game_name, str) and game_name.strip():
        has_trailer = has_youtube_embed(content)
        unavailable = bool(editorial.get("trailer_unavailable"))
        evidence = editorial.get("trailer_search_evidence")
        audited_waiver = (
            unavailable
            and isinstance(evidence, Mapping)
            and trailer_search_evidence_matches_cache(
                evidence,
                game_name,
                _project_root(backup_path) if backup_path else None,
            )
        )
        if has_trailer:
            check("trailer_youtube", True, f"game_name={game_name!r}; embed presente")
        elif audited_waiver:
            check(
                "trailer_youtube",
                True,
                f"waived: busca oficial auditada sem resultado em {evidence.get('searched_at')}",
                skipped=True,
            )
        else:
            check("trailer_youtube", True, f"game_name={game_name!r}; trailer opcional ausente", skipped=True)
    else:
        check("trailer_youtube", True, "conteudo nao e de jogo; trailer nao exigido", skipped=True)

    _check_text_and_schema_gates(
        check,
        post=post,
        editorial=editorial,
        content=content,
        config=config,
        relevance=relevance,
        categories=categories,
    )

    # 15. Vision gate (optional, fail-closed when enabled): a cheap vision
    #     model confirms the FEATURED image depicts the subject (key art, not
    #     a typographic/news banner). Inline images skip vision: they already
    #     passed the deterministic relevance gate + source byte-verification,
    #     so the pixel check is reserved for the single most visible image.
    vision_ready, vision_msg = vision_config_ready(
        enabled=config.vision_enabled,
        api_key=config.vision_api_key,
        base_url=getattr(config, "vision_base_url", ""),
        command=getattr(config, "hermes_command", "hermes"),
    )
    prior_failures = [item for item in items if item["status"] == "fail"]
    search_exhaustion_candidate = bool(
        not is_list
        and image_count < required
        and isinstance(search_progress, Mapping)
        and search_progress.get("completed") is True
        and search_progress.get("exhausted") is True
        and search_progress.get("completion_reason") == "EXHAUSTED_VERIFIED"
    )
    # The search waiver is evaluated below, after its full coverage evidence is
    # checked. If the inline deficit is the only current failure and the search
    # reports verified exhaustion, still verify the featured image now: the
    # waiver must not turn a vision check skipped because of that deficit into
    # implicit approval. This condition only decides whether to spend the
    # optional vision call; it does not authorize the waiver.
    inline_deficit_is_only_failure = bool(
        (search_exhaustion_candidate or retained_featured)
        and prior_failures
        and all(item.get("name") == "imagens_no_corpo" for item in prior_failures)
    )
    retained_featured_recheck_pending = retained_featured and not vision_ready
    if technical_cover_only:
        check("imagens_visao", True, "capa não usa Vision; imagens novas do corpo verificadas no apply", skipped=True)
    elif config.vision_enabled and not vision_ready:
        check(
            "imagens_visao",
            False,
            vision_msg,
            blocker="provider_error",
            phase="media",
            retryable=True,
            error=True,
        )
    elif not vision_ready:
        check("imagens_visao", True, vision_msg, skipped=True)
    elif prior_failures and not inline_deficit_is_only_failure and not expected_featured_sha:
        retained_featured_recheck_pending = retained_featured
        check(
            "imagens_visao",
            True,
            "post ja bloqueado por outro gate; verificacao de visao nao executada",
            skipped=True,
        )
    else:
        from .media.vision_cache import get_cached_decision, set_cached_decision, vision_model_identity
        from .media.vision_gate import V1_FEATURED_VISION_POLICY, V1_MATCH_THRESHOLD, v1_vision_context_key

        featured_cache_policy = V1_FEATURED_VISION_POLICY if v1_credit_only_featured else "featured-key-art-v1"
        featured_match_threshold = V1_MATCH_THRESHOLD if v1_credit_only_featured else 0.85
        from .media.vision_policy import (
            featured_vision_category, featured_vision_context_key, featured_vision_subject,
            resolve_editorial_identity,
        )

        post_title_value = (post.get("title") or {}).get("raw") if isinstance(post.get("title"), Mapping) else ""
        vision_editorial = {
            **editorial,
            **({"title": str(post_title_value)} if post_title_value else {}),
        }
        vision_context_key = (
            v1_vision_context_key(vision_editorial, post.get("id"))
            if v1_credit_only_featured else featured_vision_context_key(vision_editorial)
        )

        # Root do projeto a partir do snapshot backups/<id>/snapshot.json.
        vision_root = _project_root(backup_path)
        vision_failures: list[str] = []
        vision_provider_errors: list[str] = []
        calls_low = 0
        calls_high = 0
        checked = 0

        def _verify(
            url: str, subject: str, *,
            is_featured: bool, context: str = "", category: str = "", context_key: str = "",
        ) -> None:
            nonlocal calls_low, calls_high, checked, retained_featured_recheck_pending
            if not url or not subject.strip():
                return
            # Limites mecanicos de custo por post.
            if calls_low >= config.vision_max_low:
                retained_featured_recheck_pending = retained_featured and is_featured
                vision_failures.append(f"{url[:60]}: limite de chamadas low atingido")
                return
            calls_low += 1
            try:
                vision_input = prepare_vision_image_input(
                    url,
                    timeout=float(getattr(config, "vision_timeout", config.http_timeout)),
                    url_policy="enforce" if verify_featured_pixels_for_relevance and is_featured else config.remote_url_policy,
                )
                image_sha256 = image_input_sha256(vision_input)
                if is_featured and retained_featured and not expected_featured_sha:
                    # No exact normalized bytes are proved by a legacy receipt.
                    from io import BytesIO
                    from PIL import Image
                    from .media.vision_gate import _data_url_bytes

                    with Image.open(BytesIO(_data_url_bytes(vision_input) or b"")) as actual:
                        if actual.format != "WEBP" or actual.size != (1280, 720):
                            vision_failures.append("destaque: bytes do anexo retido não são WebP 1280x720")
                            return
                if is_featured and expected_featured_sha and image_sha256 != expected_featured_sha:
                    vision_failures.append("destaque: bytes do anexo divergem da imagem aprovada")
                    return
                def record_featured_pixels() -> None:
                    nonlocal featured_pixels_confirmed, confirmed_v1_featured
                    featured_pixels_confirmed = bool(image_sha256)
                    if v1_credit_only_featured and featured_pixels_confirmed and media.get("id") == featured:
                        confirmed_v1_featured = {
                            "media_id": featured, "media_url": url, "sha256": image_sha256,
                            "vision_evidence": {
                                "image_sha256": image_sha256, "image_role": "featured",
                                "verdict": "accept", "subject": subject, "context_key": context_key,
                                "model_identity": vision_model_identity(config.vision_base_url, config.vision_model),
                            },
                        }

                cached = get_cached_decision(
                    vision_root, url, subject, image_sha256=image_sha256,
                    policy=featured_cache_policy if is_featured else "subject-match-v1",
                    model_identity=vision_model_identity(config.vision_base_url, config.vision_model),
                    context_key=context_key,
                )
                if cached is not None and v1_credit_only_featured and is_featured and (
                    not image_sha256 or cached.get("image_sha256") != image_sha256
                    or cached.get("context_key") != context_key
                    or cached.get("subject") != subject or cached.get("image_role") != "featured"
                ):
                    cached = None
                if cached is not None:
                    checked += 1
                    if (
                        cached.get("status") == "MATCH"
                        and float(cached.get("confidence") or 0) >= (featured_match_threshold if is_featured else 0.85)
                        and (not is_featured or cached.get("visual_type") not in {"text_banner", "infographic"})
                    ):
                        if is_featured:
                            record_featured_pixels()
                        return
                    vision_failures.append(f"{url[:60]}: cache nao-confirma ({cached.get('status')})")
                    return
                decision = verify_image_subject_decision(
                    image_url=vision_input,
                    subject=subject,
                    api_key=config.vision_api_key,
                    base_url=config.vision_base_url,
                    model=config.vision_model,
                    timeout=float(getattr(config, "vision_timeout", config.http_timeout)),
                    context=context,
                    category=category,
                    alt=subject,
                    detail=config.vision_detail,
                    allow_high=is_featured,  # featured escala low->high; inline nao
                    require_key_art=is_featured,  # key art nao pode ser banner tipografico/infografico
                    root=vision_root,  # uma requisicao HTTP = um evento (com usage)
                    **({"match_threshold": featured_match_threshold} if v1_credit_only_featured and is_featured else {}),
                )
                checked += 1
                if decision.get("accepted"):
                    if is_featured and decision.get("verdict") == "accept":
                        record_featured_pixels()
                    if image_sha256 and decision.get("status") == "MATCH":
                        cache_decision = {
                            key: decision[key]
                            for key in (
                                "status", "confidence", "visual_type", "relation", "editorial_fit",
                                "role_fit", "dimensions_source", "verdict", "reason",
                                "detail_used", "low_status", "low_confidence", "low_visual_type",
                            )
                            if key in decision
                        }
                        if v1_credit_only_featured and is_featured:
                            cache_decision.update(
                                image_sha256=image_sha256, context_key=context_key,
                                subject=subject, image_role="featured",
                            )
                        set_cached_decision(
                            vision_root, url, subject, cache_decision,
                            image_sha256=image_sha256,
                            policy=featured_cache_policy if is_featured else "subject-match-v1",
                            model_identity=vision_model_identity(config.vision_base_url, config.vision_model),
                            context_key=context_key,
                        )
                    return
                reason = str(decision.get("reason") or "imagem não confirmada")
                # Escalonou para high na featured? Contabiliza para o limite.
                if is_featured and "high" in str(config.vision_detail):
                    calls_high += 1
                vision_failures.append(f"{url[:60]}: {reason}")
            except VisionInputUnavailable as exc:
                retained_featured_recheck_pending = retained_featured and is_featured
                vision_failures.append(f"{url[:60]}: vision_input_unavailable ({exc})")
            except VisionGateError as exc:
                retained_featured_recheck_pending = retained_featured and is_featured
                vision_provider_errors.append(str(exc))
                vision_failures.append(f"{url[:60]}: {exc}")
            except Exception as exc:  # noqa: BLE001 - report, keep gate
                retained_featured_recheck_pending = retained_featured and is_featured
                vision_provider_errors.append(str(exc))
                vision_failures.append(f"{url[:60]}: {exc}")

        # Featured: low -> high obrigatorio (a imagem mais importante). Inline
        # NAO passa por visao: gate deterministico + verificacao de origem ja
        # cobrem (economia de custo — a visao e o maior custo marginal por
        # imagem nova).
        if featured_ok and client is not None:
            try:
                media = read_featured_attachment()
                featured_url = str(media.get("source_url") or "").strip()
                featured_subject = featured_vision_subject(vision_editorial)
                editorial_context = str(
                    resolve_editorial_identity(vision_editorial).get("news_context") or ""
                )
                if retained_featured and media.get("id") != featured:
                    vision_failures.append("destaque: identidade do anexo retido não confirmada")
                elif retained_featured and expected_featured_sha and featured_receipt.get("media_url") != featured_url:
                    vision_failures.append("destaque: URL do anexo retido diverge da registrada")
                elif featured_url and featured_subject:
                    _verify(
                        featured_url, featured_subject,
                        is_featured=True,
                        context=(
                            f"{editorial_context} | imagem destaque do artigo"
                            if editorial_context else "image destaque do artigo"
                        ),
                        category=featured_vision_category(vision_editorial),
                        context_key=vision_context_key,
                    )
            except VisionGateError as exc:
                retained_featured_recheck_pending = retained_featured
                vision_provider_errors.append(str(exc))
                vision_failures.append(f"destaque: {exc}")
            except Exception as exc:  # noqa: BLE001 - report, keep gate
                retained_featured_recheck_pending = retained_featured
                vision_provider_errors.append(str(exc))
                vision_failures.append(f"destaque: {exc}")
        if vision_failures:
            check(
                "imagens_visao",
                False,
                "; ".join(vision_failures[:3]),
                blocker="provider_error" if vision_provider_errors else None,
                phase="media" if vision_provider_errors else None,
            )
        else:
            check(
                "imagens_visao",
                True,
                f"{checked} imagem(ns) confirmadas (low={calls_low}, high={calls_high})",
            )

    if verify_featured_pixels_for_relevance:
        check(
            "destaque_relevancia",
            featured_pixels_confirmed,
            "assunto confirmado nos pixels do anexo de destaque" if featured_pixels_confirmed
            else "revalidação do anexo de destaque retido pendente" if retained_featured_recheck_pending
            else "relevancia visual do anexo de destaque nao confirmada",
            retryable=retained_featured_recheck_pending,
        )

    search_completed = bool(
        isinstance(search_progress, Mapping)
        and search_progress.get("completed") is True
    )
    search_exhausted = bool(
        isinstance(search_progress, Mapping)
        and search_progress.get("exhausted") is True
    )
    search_completion_reason = (
        str(search_progress.get("completion_reason") or "")
        if isinstance(search_progress, Mapping) else ""
    )
    waiver_basis = None
    waiver_applied = False
    coverage = search_progress.get("coverage") if isinstance(search_progress, Mapping) else None
    active_coverage = coverage.get("active_coverage") if isinstance(coverage, Mapping) else None
    active_queries = active_coverage.get("queries") if isinstance(active_coverage, Mapping) else None
    active_results = active_coverage.get("engine_results") if isinstance(active_coverage, Mapping) else None
    expected_engines = active_coverage.get("expected_engines") if isinstance(active_coverage, Mapping) else None
    configured_engines = active_coverage.get("configured_engines", expected_engines) if isinstance(active_coverage, Mapping) else None
    optional_engines = active_coverage.get("optional_engines", []) if isinstance(active_coverage, Mapping) else None
    provider_results = active_coverage.get("provider_results") if isinstance(active_coverage, Mapping) else None
    optional_engine_failures = active_coverage.get("optional_engine_failures") if isinstance(active_coverage, Mapping) else None
    planned_coverage_queries = active_coverage.get("planned_queries") if isinstance(active_coverage, Mapping) else None
    completed_coverage_queries = active_coverage.get("completed_queries") if isinstance(active_coverage, Mapping) else None
    coverage_valid = bool(
        isinstance(coverage, Mapping)
        and type(coverage.get("version")) is int
        and coverage.get("version") == 1
        and isinstance(active_coverage, Mapping)
        and active_coverage.get("verified") is True
        and active_coverage.get("strategy_complete") is True
        and isinstance(expected_engines, list)
        and bool(expected_engines)
        and all(isinstance(engine, str) and engine for engine in expected_engines)
        and len(set(expected_engines)) == len(expected_engines)
        and isinstance(configured_engines, list)
        and all(isinstance(engine, str) and engine for engine in configured_engines)
        and set(expected_engines) <= set(configured_engines)
        and isinstance(optional_engines, list)
        and all(isinstance(engine, str) and engine for engine in optional_engines)
        and set(optional_engines) == set(configured_engines) - set(expected_engines)
        and isinstance(active_queries, list)
        and bool(active_queries)
        and all(isinstance(query, str) and query for query in active_queries)
        and len(set(active_queries)) == len(active_queries)
        and len({" ".join(query.split()).casefold() for query in active_queries}) == len(active_queries)
        and isinstance(active_results, Mapping)
        and set(active_results) == set(active_queries)
        and all(
            isinstance(active_results.get(query), Mapping)
            and set(expected_engines) <= set(active_results.get(query) or ())
            and all(
                active_results[query].get(engine) in {"ok", "no_results_legitimate"}
                for engine in expected_engines
            )
            for query in active_queries
        )
        and isinstance(active_coverage.get("reported_engines"), list)
        and all(isinstance(engine, str) and engine for engine in active_coverage.get("reported_engines"))
        and set(expected_engines) <= set(active_coverage.get("reported_engines"))
        and not (active_coverage.get("technical_failures") or ())
        and (
            provider_results is None
            or (
                isinstance(provider_results, Mapping)
                and set(provider_results) == set(active_queries)
                and all(
                    isinstance(provider_results.get(query), Mapping)
                    and all(
                        provider_results[query].get(engine) == active_results[query].get(engine)
                        for engine in expected_engines
                    )
                    for query in active_queries
                )
            )
        )
        # Optional fallback failures stay visible, but do not invalidate a
        # verified proof for the required provider plan.
        and (
            optional_engine_failures is None
            or (
                isinstance(optional_engine_failures, Mapping)
                and set(optional_engine_failures) <= set(active_queries)
                and all(
                    isinstance(failures, Mapping)
                    and set(failures) <= set(optional_engines)
                    for failures in optional_engine_failures.values()
                )
            )
        )
        and isinstance(planned_coverage_queries, int)
        and not isinstance(planned_coverage_queries, bool)
        and planned_coverage_queries == len(active_queries)
        and isinstance(completed_coverage_queries, int)
        and not isinstance(completed_coverage_queries, bool)
        and completed_coverage_queries == planned_coverage_queries
    )
    # A normal article may publish with fewer inline frames when the executable
    # search really completed as EXHAUSTED and every other checklist gate—
    # including the featured identity/vision gates—passed. The featured image
    # is the minimum visual requirement in this narrow, audited case; zero
    # inline frames is valid only after the search evidence proves exhaustion.
    # Editorial flags and provider errors never qualify; listicles retain their
    # per-item coverage contract.
    other_failures = [
        item for item in items
        if item.get("name") != "imagens_no_corpo"
        and item.get("status") in {"fail", "error"}
    ]
    featured_gate_names = {
        "imagem_destaque",
        "destaque_1280x720",
        "destaque_formato",
        "imagens_visao",
        "visual_identity_verified",
        "visual_identity_matches_current_media",
        "featured_identity_matches_current_attachment",
        "featured_inline_position",
    }
    featured_gates_ok = all(
        item.get("status") in {"pass", "skip"}
        for item in items
        if item.get("name") in featured_gate_names
    )
    if (
        not is_list
        and image_count < required
        and search_completed
        and search_exhausted
        and search_completion_reason == "EXHAUSTED_VERIFIED"
        and isinstance(search_progress, Mapping)
        and search_progress.get("completion_reason") == "EXHAUSTED_VERIFIED"
        and coverage_valid
        and featured_ok
        and featured_gates_ok
        and not other_failures
    ):
        waiver_applied = True
        waiver_basis = {
            "type": "search_exhausted",
            "completion_reason": search_completion_reason,
            "required": required,
            "accepted": image_count,
            "enrichment_round": enrichment_round,
            "featured_media": featured,
        }
        for item in items:
            if item.get("name") == "imagens_no_corpo" and item.get("status") == "fail":
                item["status"] = "pass"
                item["detail"] = (
                    f"waived: busca de mídia esgotada com {image_count}/{required} "
                    "frame(s) inline distintos e featured aprovada"
                )
                break

    passed = sum(1 for item in items if item["status"] == "pass")
    skipped = sum(1 for item in items if item["status"] == "skip")
    failed = sum(1 for item in items if item["status"] in {"fail", "error"})
    return {
        "post_id": post.get("id"),
        "items": items,
        "passed": passed,
        "skipped": skipped,
        "failed": failed,
        "all_passed": failed == 0,
        **({"confirmed_v1_featured": confirmed_v1_featured} if confirmed_v1_featured else {}),
        "language": language_report,
        "media_decision": {
            **({"editorial_words": words} if v1_media_quota else {}),
            "required": required,
            "accepted": image_count,
            "missing": max(0, required - image_count),
            "enrichment_round": enrichment_round,
            "waiver_applied": waiver_applied,
            "waiver_reason": "enrichment_search_exhausted" if waiver_applied else "",
            "waiver_basis": waiver_basis,
            "search_completed": search_completed,
            "search_exhausted": search_exhausted,
            "search_completion_reason": search_completion_reason,
            "is_listicle": is_list,
        },
    }
