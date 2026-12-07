"""Upload verified media through the local WordPress Media Library."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any
import re
import unicodedata

def attachment_image_urls(attachment: Any, media_id: int) -> tuple[str, ...]:
    """Exact original/rendition URLs attested by this WordPress attachment."""
    if not isinstance(attachment, Mapping) or attachment.get("id") != media_id:
        return ()
    original = attachment.get("source_url")
    if not isinstance(original, str) or not original.strip().startswith(("https://", "http://")):
        return ()
    details = attachment.get("media_details")
    sizes = details.get("sizes") if isinstance(details, Mapping) else None
    urls = [original]
    if isinstance(sizes, Mapping):
        urls.extend(row.get("source_url") for row in sizes.values() if isinstance(row, Mapping))
    return tuple(dict.fromkeys(
        url.strip() for url in urls
        if isinstance(url, str) and url.strip().startswith(("https://", "http://"))
    ))


def friendly_media_filename(path: Path, candidate: dict[str, Any]) -> str:
    """Return a human-readable, stable WebP filename for a new attachment.

    Conversion happens in temporary paths such as ``inline_0.webp``. Using
    that temporary name in WordPress leaks an opaque URL into the article and
    Media Library. The editorial alt describes the actual image and is already
    validated, so it is the safest source for a readable filename.
    """
    from .text import plain_text

    label = plain_text(candidate.get("alt_text"))
    normalized = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    if len(slug) < 3:
        source_stem = Path(str(candidate.get("direct_image_url") or "").split("?", 1)[0]).stem
        slug = re.sub(r"[^a-z0-9]+", "-", source_stem.lower()).strip("-")
    if len(slug) < 3:
        slug = "imagem-editorial"
    return f"{slug[:90].rstrip('-')}.webp"


def upload_image(
    client: Any, path: Path, candidate: dict[str, Any],
) -> dict[str, Any]:
    """Upload a technically validated, converted image to WordPress.

    Source-page membership is required only for source_page mode. Under the
    explicitly selected credit_only site policy, the direct URL and visible
    credit are retained and rights are not claimed as verified. The boundary
    still enforces download, WebP format, and identity checks. Legacy rights
    keys on ``candidate`` are deliberately ignored.
    """
    evidence = dict(candidate)
    direct_url = str(evidence.get("direct_image_url") or "").strip()
    credit_only = str(evidence.get("provenance_mode") or "") == "credit_only"
    if not str(evidence.get("source_page_url") or "").strip() and not credit_only:
        raise ValueError("source_page_url is required unless provenance_mode=credit_only")
    if credit_only and not str(evidence.get("credit_text") or "").strip():
        raise ValueError("credit_text is required for credit_only media")
    if not direct_url:
        raise ValueError("direct_image_url is required before upload")
    path = Path(path)
    if path.suffix.lower() != ".webp":
        raise ValueError("only converted WebP files may be uploaded")
    if not path.is_file():
        raise FileNotFoundError(path)
    # Captions/créditos vão ao WordPress como TEXT (HTML cru renderizaria tags
    # quebradas no caption da Media Library / featured). Sanitiza para texto
    # puro; o alt tambem nunca deve carregar markup.
    from .text import plain_text

    credit = plain_text(evidence.get("credit_text") or "")
    alt = plain_text(evidence.get("alt_text") or "")
    token = str(evidence.get("_v1_upload_token") or "")
    title = alt or "Imagem editorial"
    if re.fullmatch(r"unicornio-[0-9a-f]{32}", token):
        title = f"{title} [{token}]"
    return client.upload_media(
        path,
        filename=friendly_media_filename(path, evidence),
        alt_text=alt,
        title=title,
        caption=credit,
    )
