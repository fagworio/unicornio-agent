"""Deterministic editorial-quality gates for human-readable content."""

from __future__ import annotations

import re
from collections.abc import Iterable
from html import unescape


class ContentQualityError(ValueError):
    """Raised when content fails a publication-quality gate."""


# Portuguese stopwords that carry no keyword signal; a focus keyword may
# contain them (e.g. "remakes de animes clássicos") without them needing to
# appear verbatim in the copy.
_PT_STOPWORDS = frozenset(
    "de e o a os as do da dos das em para com que no na num numa por ao aos à às um uma".split()
)


def _keyword_in_text(keyword: str, text: str) -> bool:
    """Keyword relevance: every significant token of the keyword must occur
    in the text, in order (gaps allowed).

    A strict substring check is too brittle for Portuguese SEO keywords:
    "bass x machina netflix" never matches "Bass x Machina: Netflix ..." due
    to punctuation, while "vazamentos gta 6" never matches "vazamentos de
    GTA 6" due to the stopword. The tokens are the signal, and they must
    still appear in the same relative order in the target text.
    """
    tokens = re.findall(r"[\wÀ-ÿ]+", keyword.casefold())
    significant = [t for t in tokens if t not in _PT_STOPWORDS]
    if not significant:
        return keyword.casefold() in text.casefold()
    haystack = iter(re.findall(r"[\wÀ-ÿ]+", text.casefold()))
    return all(any(token == candidate for candidate in haystack) for token in significant)


def rendered_text(html: str) -> str:
    """Return visible HTML text, excluding tags and attribute values."""
    return unescape(re.sub(r"<[^>]+>", " ", str(html or "")))


def keyword_missing_fields(keyword: str, title: str, html: str) -> tuple[str, ...]:
    """Report only the failing field names, without including candidate text."""
    phrase = str(keyword or "")
    return tuple(
        field for field, text in (("title", str(title or "")), ("body", rendered_text(html)))
        if not _keyword_in_text(phrase, text)
    )


def keyword_occurs_naturally(keyword: str, title: str, html: str) -> bool:
    """Apply the publication keyword rule to title and rendered body text."""
    return not keyword_missing_fields(keyword, title, html)


_AI_PATTERNS = (
    "em conclusão",
    "é importante destacar que",
    "vale ressaltar que",
    "neste artigo",
    "no mundo dos",
)


def word_count(html: str) -> int:
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    return len(re.findall(r"\b[\wÀ-ÿ]+\b", text))


# These spans are not editorial prose. Consume whole tags (including quoted
# > characters), comments, and opaque code/script blocks without rewriting.
_HTML_TAG_REST = r"""(?:[^<>"']|"[^"]*"|'[^']*')*"""
_OPAQUE_DASH_SPANS = re.compile(
    rf"<!--.*?-->|<(?P<raw>script|style|code|pre|textarea)(?=[\s>]){_HTML_TAG_REST}>.*?</(?P=raw)\s*>"
    rf"|<[/!?]?[a-z]{_HTML_TAG_REST}>|https?://[^\s<>]+",
    re.IGNORECASE | re.DOTALL,
)
_DASH_IN_PROSE = re.compile(r"[—–]|&(?:mdash|ndash|#0*821[12]|#x0*201[34]);", re.IGNORECASE)


def normalize_editorial_dashes(html: str, *, prose_only: bool = False) -> str:
    """Normalize typographic dashes; opt in to prose-only V1 formatting.

    Keep the legacy rendering of already established consumers by default.
    Fresh V1 drafts also normalize entities without rewriting opaque blocks,
    comments, quoted tag attributes or bare URLs.
    """
    body = str(html or "")
    if not prose_only:
        return "".join(
            part if part.startswith("<") else part.replace("—", " - ").replace("–", " - ")
            for part in re.split(r"(<[^>]+>)", body)
        )
    parts: list[str] = []
    end = 0
    for match in _OPAQUE_DASH_SPANS.finditer(body):
        parts.append(_DASH_IN_PROSE.sub(" - ", body[end:match.start()]))
        parts.append(match.group())
        end = match.end()
    parts.append(_DASH_IN_PROSE.sub(" - ", body[end:]))
    return "".join(parts)


def minimum_image_count(words: int) -> int:
    if words <= 600:
        return 2
    if words <= 1000:
        return 4
    return 6


def validate_content_quality(
    html: str,
    *,
    title: str,
    focus_keyword: str,
    matched_topics: Iterable[str],
    allowed_topics: Iterable[str] = (),
    related_terms: Iterable[str] = (),
) -> dict[str, int | bool]:
    if not isinstance(html, str) or not html.strip():
        raise ContentQualityError("content must contain readable text")
    if not isinstance(title, str) or not title.strip():
        raise ContentQualityError("title is required")
    if not isinstance(focus_keyword, str) or not focus_keyword.strip():
        raise ContentQualityError("focus keyword is required")
    words = word_count(html)
    # Quantidade de imagens pertence exclusivamente ao gate
    # ``imagens_no_corpo``. Mantê-la aqui também produzia duas falhas para a
    # mesma causa e tornava ``qualidade_texto`` impossível de interpretar na
    # telemetria.
    topics = {item.strip().casefold() for item in matched_topics if isinstance(item, str) and item.strip()}
    allowed = {item.strip().casefold() for item in allowed_topics if isinstance(item, str) and item.strip()}
    if not topics:
        raise ContentQualityError("content must have matched editorial topics")
    if allowed and not topics.intersection(allowed):
        raise ContentQualityError("content has no topic aligned with the site")
    body = re.sub(r"<[^>]+>", " ", html).casefold()
    title_folded = title.casefold()
    keyword = focus_keyword.casefold().strip()
    if not keyword_occurs_naturally(keyword, title_folded, body):
        raise ContentQualityError("focus keyword must occur naturally in title and content")
    for term in related_terms:
        if isinstance(term, str) and term.strip() and term.casefold() not in body:
            raise ContentQualityError(f"semantic related term is absent: {term}")
    if re.search(r"[—–]", html):
        raise ContentQualityError("recurrent em/en dashes are not allowed in editorial copy")
    if any(pattern in body for pattern in _AI_PATTERNS):
        raise ContentQualityError("generic AI-like phrasing detected")
    if words > 600 and not re.search(r"<h[2-4]\b", html, re.IGNORECASE):
        raise ContentQualityError("long content requires descriptive subheadings")
    return {"words": words, "passed": True}



V1_TEXT_PREFLIGHT_MESSAGES = {
    "focus_keyword_mismatch": "A palavra-chave não ocorre naturalmente no título e no texto.",
    "editorial_dash": "Há travessão no texto editorial visível.",
    "generic_editorial_phrase": "Há uma fórmula genérica no texto editorial.",
    "descriptive_headings_missing": "O texto longo precisa de subtítulos descritivos sustentados pela fonte.",
}
V1_TEXT_PREFLIGHT_PREFIX = "editorial_text_preflight_"


def v1_editorial_prose_issue(
    html: str, *, title: str = "", focus_keyword: str = "",
) -> tuple[str, str] | None:
    """Conservative preflight for defects media enrichment cannot fix.

    Ignore media and opaque blocks which may be removed during composition.
    A missing keyword is diagnosed only when SEO was explicitly resolved.
    The checklist remains authoritative for the composed WordPress body.
    """
    prose = re.sub(
        r"<!--.*?-->|<(?P<opaque>figure|script|style|pre|code|textarea|iframe|figcaption)\b[^>]*>"
        r".*?</(?P=opaque)\s*>", " ", html, flags=re.IGNORECASE | re.DOTALL,
    )
    visible = rendered_text(prose).casefold()
    if focus_keyword.strip() and title.strip() and not keyword_occurs_naturally(focus_keyword, title, html):
        return "focus_keyword_mismatch", V1_TEXT_PREFLIGHT_MESSAGES["focus_keyword_mismatch"]
    # Bare URLs and tag attributes are not editorial prose. Only report
    # literal dashes here, as the final validator owns entity handling.
    without_urls = re.sub(r"https?://[^\s<>]+", " ", re.sub(r"<[^>]+>", " ", prose))
    if re.search(r"[—–]", without_urls):
        return "editorial_dash", V1_TEXT_PREFLIGHT_MESSAGES["editorial_dash"]
    if any(phrase in visible for phrase in _AI_PATTERNS):
        return "generic_editorial_phrase", V1_TEXT_PREFLIGHT_MESSAGES["generic_editorial_phrase"]
    if word_count(prose) > 600 and not re.search(r"<h[2-4]\b", prose, re.IGNORECASE):
        return "descriptive_headings_missing", V1_TEXT_PREFLIGHT_MESSAGES["descriptive_headings_missing"]
    return None


def validate_centered_images(html: str) -> None:
    images = re.findall(r"<figure\b[^>]*>.*?</figure>|<img\b[^>]*>", html, re.IGNORECASE | re.DOTALL)
    for image in images:
        if not re.search(r"aligncenter|text-align\s*:\s*center", image, re.IGNORECASE):
            raise ContentQualityError("every content image must be centered")


# ---------------------------------------------------------------------------
# P0 (auditoria): envelope operacional publicado como conteúdo.
#
# O acidente do post 114180 publicou literalmente
# ``{"post_id": ..., "status": ..., "cleaned_html": "...", ...}``: o agente
# tratou a SAÍDA do comando `content` como se fosse o texto do post. O caso é
# detectável de forma determinística e é bloqueado em quatro camadas: leitura
# (get_cleaned_content), validação (validate_editorial), checklist e publish.
# ---------------------------------------------------------------------------

_CHAVES_ENVELOPE = frozenset({
    "post_id", "cleaned_html", "original_link", "word_count",
    "editorial", "media_plan", "seo", "status",
})


def looks_like_operational_envelope(texto: str) -> bool:
    """O texto é um envelope operacional do CLI (JSON), não conteúdo editorial?"""
    amostra = (texto or "").strip()
    if not amostra.startswith("{"):
        return False
    if len(amostra) > 200_000:  # grande demais para ser envelope de comando
        return False
    import json as _json

    try:
        dados = _json.loads(amostra)
    except (ValueError, TypeError):
        return False
    if not isinstance(dados, dict):
        return False
    return len(_CHAVES_ENVELOPE & set(dados.keys())) >= 2


def unwrap_operational_envelope(texto: str) -> str:
    """Devolve o HTML real quando o texto é um envelope conhecido.

    Sem envelope devolve o texto como veio. Envelope sem campo de conteúdo
    aproveitável devolve string vazia (melhor vazio do que publicar JSON).
    """
    if not looks_like_operational_envelope(texto):
        return texto
    import json as _json

    try:
        dados = _json.loads((texto or "").strip())
    except (ValueError, TypeError):
        return ""
    for chave in ("cleaned_html", "html", "content", "conteudo", "raw"):
        valor = dados.get(chave)
        if isinstance(valor, str) and valor.strip():
            return valor
    return ""
