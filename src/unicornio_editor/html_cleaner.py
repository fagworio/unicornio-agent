"""Deterministic HTML cleanup for imported WordPress post content."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from html import escape, unescape
from html.parser import HTMLParser
from typing import Union
from urllib.parse import ParseResult, urlparse


EMPTY_PARAGRAPH_RE = re.compile(
    r"<p\b[^>]*>(?:(?:\s|&nbsp;|&#0*160;|&#x0*a0;)|<br\s*/?>)*</p>",
    re.IGNORECASE,
)


class _EmptyParagraphFinder(HTMLParser):
    """Locate removable spacers without reserializing surrounding HTML."""

    _PRESERVE = {"code", "figcaption", "math", "pre", "script", "style", "svg", "template", "textarea"}
    _FORMATTING = {"b", "em", "i", "span", "strong", "u"}

    def __init__(self, html: str, *, allow_formatting: bool) -> None:
        super().__init__(convert_charrefs=False)
        self.html = html
        self.allow_formatting = allow_formatting
        self.line_starts = [0, *(match.end() for match in re.finditer("\n", html))]
        self.protected: list[str] = []
        self.formatting: list[str] = []
        self.paragraph_start: int | None = None
        self.ranges: list[tuple[int, int]] = []

    def _offset(self) -> int:
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "p":
            self.paragraph_start = None if attrs or self.protected else self._offset()
            self.formatting.clear()
        elif tag == "br" and not attrs:
            return
        elif self.paragraph_start is not None and not attrs and self.allow_formatting and tag in self._FORMATTING:
            self.formatting.append(tag)
        else:
            self.paragraph_start = None
            if tag in self._PRESERVE:
                self.protected.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "br" or attrs:
            self.paragraph_start = None

    def handle_endtag(self, tag: str) -> None:
        if self.protected and self.protected[-1] == tag:
            self.protected.pop()
        elif tag == "p":
            start = self.paragraph_start
            self.paragraph_start = None
            if start is not None and not self.protected and not self.formatting:
                end = self.html.find(">", self._offset()) + 1
                if end > self._offset() and (
                    self.allow_formatting or EMPTY_PARAGRAPH_RE.fullmatch(self.html, start, end)
                ):
                    self.ranges.append((start, end))
        elif self.formatting and self.formatting[-1] == tag:
            self.formatting.pop()
        else:
            self.paragraph_start = None

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.paragraph_start = None

    def handle_entityref(self, name: str) -> None:
        self.handle_data(unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.handle_data(unescape(f"&#{name};"))

    def handle_comment(self, data: str) -> None:
        self.paragraph_start = None
        # Gutenberg blocks are round-tripped by WordPress; retain their HTML
        # rather than removing a paragraph and leaving unmatched block markup.
        if match := re.match(r"\s*(/?)wp:([\w/-]+)", data, re.I):
            marker = f"wp:{match[2]}"
            if match[1]:
                if self.protected and self.protected[-1] == marker:
                    self.protected.pop()
            elif not data.rstrip().endswith("/"):
                self.protected.append(marker)

    def handle_decl(self, decl: str) -> None:
        self.paragraph_start = None

    def unknown_decl(self, data: str) -> None:
        self.paragraph_start = None

    def handle_pi(self, data: str) -> None:
        self.paragraph_start = None


def _empty_paragraph_ranges(html: str, *, allow_formatting: bool) -> list[tuple[int, int]]:
    if not re.search(r"<p\b", html, re.I):
        return []
    finder = _EmptyParagraphFinder(html, allow_formatting=allow_formatting)
    try:
        finder.feed(html)
        finder.close()
    except AssertionError:
        return []
    return finder.ranges


def has_empty_paragraphs(html: str) -> bool:
    """Use the parser for context; do not tighten the gate on saved drafts."""
    if not EMPTY_PARAGRAPH_RE.search(html):
        return False
    return bool(_empty_paragraph_ranges(html, allow_formatting=False))


def remove_empty_paragraphs(html: str) -> str:
    """Remove inert bare spacers, preserving every other byte."""
    parts: list[str] = []
    cursor = 0
    for start, end in _empty_paragraph_ranges(html, allow_formatting=True):
        parts.append(html[cursor:start])
        cursor = end
    parts.append(html[cursor:])
    return "".join(parts)


Text = str


@dataclass
class _Node:
    tag: str | None
    attrs: list[tuple[str, str | None]] = field(default_factory=list)
    children: list[Union["_Node", Text]] = field(default_factory=list)


class HtmlCleanupError(ValueError):
    """An imported body could not be safely parsed or rendered."""


class _TreeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node(None)
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag.lower(), attrs)
        self.stack[-1].children.append(node)
        if tag.lower() not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack[-1].children.append(_Node(tag.lower(), attrs))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)

    def handle_comment(self, data: str) -> None:
        return


# O tema do WordPress ja renderiza o titulo do post como H1. Um H1 importado
# no corpo duplica esse titulo e prejudica a hierarquia semantica da pagina.
_DROP_TAGS = {"img", "script", "style", "iframe", "object", "embed", "form", "input", "button", "select", "textarea"}
_UNWRAP_TAGS = {"article", "div"}
_VOID_TAGS = {"area", "base", "br", "col", "hr", "link", "meta", "param", "source", "track", "wbr"}
_ALLOWED_ATTRS = {"class", "id", "title", "alt", "href", "src", "target", "rel", "width", "height"}


def _repair_orphan_media(html: str) -> str:
    if not isinstance(html, str) or "<img" not in html.lower():
        return html
    figure_then_image = re.compile(
        r"(<figure\b[^>]*>.*?</figure>)\s*(<img\b[^>]*>)", re.IGNORECASE | re.DOTALL
    )
    image_then_figure = re.compile(
        r"(<img\b[^>]*>)\s*(<figure\b[^>]*>.*?</figure>)", re.IGNORECASE | re.DOTALL
    )

    def fold(match: re.Match[str], *, image_first: bool = False) -> str:
        image, figure = (match.group(1), match.group(2)) if image_first else (match.group(2), match.group(1))
        if "<img" in figure.lower():
            return match.group(0)
        caption = re.search(r"<figcaption\b", figure, re.IGNORECASE)
        if caption:
            insert_at = caption.start()
        else:
            closing = re.search(r"</figure\s*>$", figure, re.IGNORECASE)
            if not closing:
                return match.group(0)
            insert_at = closing.start()
        return figure[:insert_at] + image + figure[insert_at:]

    result = html
    for _ in range(10):
        folded = figure_then_image.sub(fold, result)
        folded = image_then_figure.sub(lambda match: fold(match, image_first=True), folded)
        if folded == result:
            break
        result = folded
    return result


# Shortcode nativo do WordPress: [caption ...]<img .../> Crédito...[/caption]
_WP_CAPTION_BLOCK_RE = re.compile(
    r"\[caption\b[^\]]*\].*?\[/caption\]", re.IGNORECASE | re.DOTALL
)
_WP_CAPTION_PLACEHOLDER = "__WP_CAPTION_%d__"


def _extract_wp_captions(html: str) -> tuple[str, list[tuple[str, str]]]:
    """Troca blocos [caption]...[/caption] por placeholders preservando-os intactos.

    O _TreeParser (HTMLParser) nao entende o shortcode: trata [caption ...] como
    texto e o <img> interno como elemento solto, que o _serialize descartaria.
    Para nao perder a imagem, extraimos cada bloco ANTES do parse e o
    re-inserimos DEPOIS.
    """
    if not isinstance(html, str) or "[caption" not in html.lower():
        return html, []
    store: list[tuple[str, str]] = []

    def _store(match: re.Match[str]) -> str:
        key = _WP_CAPTION_PLACEHOLDER % len(store)
        store.append((key, match.group(0)))
        return key

    return _WP_CAPTION_BLOCK_RE.sub(_store, html), store


def _sanitize_wp_caption_block(block: str) -> str:
    """Sanitiza a legenda de um [caption] preservando o <img> (texto puro)."""
    img = re.search(r"<img\b[^>]*>", block, re.IGNORECASE)
    if not img:
        return block
    parser = _TreeParser()
    parser.feed(img.group(0))
    parser.close()
    parsed_img = next(
        (node for node in parser.root.children if isinstance(node, _Node) and node.tag == "img"),
        None,
    )
    if parsed_img is None:
        return ""
    safe_img = _serialize_img(parsed_img)
    if not safe_img:
        return ""
    head = block[: img.start()]
    tail = block[img.end():]
    caption = re.sub(r"<[^>]+>", " ", tail)
    caption = re.sub(r"[\s\u00a0]+", " ", caption).strip()
    return head + safe_img + (" " + caption if caption else "")


def normalize_h1_headings(html: str, *, post_title: str = "") -> str:
    """Remove only duplicate title H1s; demote distinct H1s to H2."""
    if not isinstance(html, str):
        raise TypeError("html must be a string")

    def _h1(match: re.Match[str]) -> str:
        inner = match.group(1)
        plain = re.sub(r"<[^>]+>", " ", inner)
        normalized = _normalize(plain).strip()
        title = _normalize(post_title).strip()
        if title and normalized == title:
            return ""
        return f"<h2>{inner}</h2>"

    return re.sub(r"<h1\b[^>]*>(.*?)</h1>", _h1, html, flags=re.IGNORECASE | re.DOTALL)


def clean_html(html: str, *, post_title: str = "") -> str:
    """Return safe, normalized HTML while preserving editorial text.

    Imported images outside a figure remain dropped. Images inside a figure or
    WordPress caption are preserved after URL and attribute sanitization;
    captions are optional editorial text and are never treated as authorization.
    """
    if not isinstance(html, str):
        raise TypeError("html must be a string")
    normalized_headings = normalize_h1_headings(html, post_title=post_title)
    extracted, captions = _extract_wp_captions(normalized_headings)
    parser = _TreeParser()
    try:
        parser.feed(extracted)
        parser.close()
        cleaned = "".join(_serialize(child) for child in parser.root.children).strip()
    except (AssertionError, RecursionError) as exc:
        raise HtmlCleanupError("HTML de origem não pôde ser limpo com segurança") from exc
    if not captions:
        return cleaned
    for key, block in captions:
        cleaned = cleaned.replace(key, _sanitize_wp_caption_block(block))
    return cleaned


def _serialize(value: _Node | str, keep_figure_image: bool = False) -> str:
    if isinstance(value, str):
        return escape(value, quote=False)
    text = _node_text(value).strip().lower()
    if value.tag == "img":
        return _serialize_img(value) if keep_figure_image else ""
    if value.tag in _DROP_TAGS:
        return ""
    if value.tag == "h3" and "confira mais novidades em nosso portal de notícias" in text:
        return ""
    if value.tag == "em" and text.startswith("fonte:"):
        return ""
    if value.tag == "figure":
        children = "".join(
            _serialize(child, keep_figure_image=True) for child in value.children
        )
    else:
        children = "".join(_serialize(child) for child in value.children)
    if value.tag in _UNWRAP_TAGS:
        return children
    attrs = _safe_attrs(value.attrs)
    attrs_text = "".join(
        f' {name}="{escape(attr_value, quote=True)}"'
        for name, attr_value in attrs
        if attr_value is not None
    )
    if value.tag in _VOID_TAGS:
        return f"<{value.tag}{attrs_text} />"
    return f"<{value.tag}{attrs_text}>{children}</{value.tag}>"


def _serialize_img(node: _Node) -> str:
    attrs = _safe_attrs(node.attrs)
    src = next((value for name, value in attrs if name == "src"), None)
    parsed = _parse_url(src or "")
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    attrs_text = "".join(
        f' {name}="{escape(attr_value, quote=True)}"'
        for name, attr_value in attrs
        if attr_value is not None
    )
    return f"<img{attrs_text} />"


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    return decomposed.encode("ascii", "ignore").decode("ascii")


def _node_text(node: _Node) -> str:
    return "".join(child if isinstance(child, str) else _node_text(child) for child in node.children)


def _parse_url(value: str) -> ParseResult | None:
    try:
        return urlparse(value.strip())
    except ValueError:
        # A malformed imported URL is not a failure of the rest of the article.
        return None


def _safe_attrs(attrs: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    result = []
    for name, value in attrs:
        name = name.lower()
        if name not in _ALLOWED_ATTRS or name.startswith("on"):
            continue
        if name == "href" and value is not None:
            parsed = _parse_url(value)
            if parsed is None or (parsed.scheme and parsed.scheme not in {"http", "https", "mailto"}):
                continue
        result.append((name, value))
    return result
