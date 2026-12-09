"""Small, dependency-free WordPress REST client."""

from __future__ import annotations

import base64
import json
import mimetypes
import socket
import threading
import uuid
from contextlib import contextmanager
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.error import HTTPError as UrlHTTPError
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .config import Config


class WordPressError(RuntimeError):
    """Base error for WordPress API failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        api_code: str = "",
        error_code: str = "wordpress_error",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.api_code = api_code
        self.error_code = error_code


class SafetyError(WordPressError):
    """Raised when a request would violate an editorial safety invariant."""


class WordPressClient:
    def __init__(self, config: Config):
        self.config = config
        self.base_url = f"{config.wordpress_url}{config.wordpress_api_base}"
        self._write_guard_context = threading.local()

    @contextmanager
    def post_write_guard(self, guard):
        """Attach a per-thread lock assertion to the next REST write."""
        previous = getattr(self._write_guard_context, "callback", None)
        self._write_guard_context.callback = guard
        try:
            yield
        finally:
            if previous is None:
                try:
                    del self._write_guard_context.callback
                except AttributeError:
                    pass
            else:
                self._write_guard_context.callback = previous

    def _assert_write_guard(self) -> None:
        guard = getattr(self._write_guard_context, "callback", None)
        if guard is not None:
            guard()

    def list_pending(
        self, *, page: int = 1, per_page: int = 10, include: list[int] | None = None,
        status: str = "pending", fields: tuple[str, ...] | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        if not 1 <= page <= 10000 or not 1 <= per_page <= 100:
            raise ValueError("page and per_page are outside safe limits")
        # Query `status=<status>` server-side: some installations (including
        # production) hide non-published statuses from the unfiltered listing,
        # so a local filter can never discover pending posts. The local filter
        # below remains as defense in depth.
        query: dict[str, Any] = {
            "context": "edit",
            "status": status,
            "page": page,
            "per_page": per_page,
        }
        if fields:
            query["_fields"] = ",".join(fields)
        if include:
            query["include"] = ",".join(str(int(pid)) for pid in include)
        try:
            data = self._request("GET", "/posts", query, timeout=timeout)
        except WordPressError as exc:
            # WordPress REST uses this exact 400 when a read-only collection
            # scan requests a page beyond its current max_pages. Treat only a
            # later, non-include page as the natural end of pagination; never
            # hide an invalid first page or a direct-ID lookup failure.
            page_out_of_range = (
                exc.status_code == 400
                and exc.api_code == "rest_post_invalid_page_number"
                and page > 1
                and not include
            )
            if page_out_of_range:
                return []
            # Compatibility fallback is safe only for an explicit WordPress
            # REST complaint about the `status` query parameter. Auth, rate
            # limit, server and unrelated client errors remain visible.
            message = str(exc).lower()
            status_unsupported = (
                exc.status_code == 400
                and exc.api_code == "rest_invalid_param"
                and "status" in message
            )
            if not status_unsupported:
                raise
            fallback_query: dict[str, Any] = {
                "context": "edit", "page": page, "per_page": per_page,
            }
            if fields:
                fallback_query["_fields"] = ",".join(fields)
            if include:
                fallback_query["include"] = ",".join(str(int(pid)) for pid in include)
            data = self._request("GET", "/posts", fallback_query, timeout=timeout)
        if not isinstance(data, list):
            raise WordPressError("WordPress returned an invalid posts collection")
        return [
            post for post in data
            if isinstance(post, dict) and post.get("status") == status
        ]

    def search_published_coverage(self, query: str) -> list[dict[str, Any]]:
        """Bounded, read-only shortlist for V1 pre-media editorial comparison."""
        data = self._request("GET", "/posts", {
            "context": "view", "status": "publish", "search": query,
            "search_columns[0]": "post_title", "per_page": 4,
            "orderby": "relevance", "_fields": "id,status,title,excerpt,date_gmt,link",
        }, timeout=2.0)
        if not isinstance(data, list):
            raise WordPressError("WordPress returned an invalid coverage collection")
        return [row for row in data[:4] if isinstance(row, dict) and row.get("status") == "publish"]

    def list_pending_card_candidates(
        self,
        *,
        page: int = 1,
        per_page: int = 100,
        include: list[int] | None = None,
        status: str = "pending",
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch only the fields needed to choose cards; hydrate selected IDs later."""
        return self.list_pending(
            page=page,
            per_page=per_page,
            include=include,
            status=status,
            fields=("id", "status", "date", "modified_gmt", "meta"),
            timeout=timeout,
        )

    def get_post(self, post_id: int, *, timeout: float | None = None) -> dict[str, Any]:
        # context=edit e obrigatorio: sem ele a REST nao expoe content.raw,
        # title.raw nem os custom fields (meta) que o pipeline consome.
        return self._expect_object(
            self._request(
                "GET", f"/posts/{self._id(post_id)}", {"context": "edit"}, timeout=timeout
            )
        )

    def get_media(self, media_id: int, *, timeout: float | None = None) -> dict[str, Any]:
        return self._expect_object(
            self._request("GET", f"/media/{self._id(media_id)}", timeout=timeout)
        )

    def search_media(self, query: str, *, per_page: int = 10) -> list[dict[str, Any]]:
        """Search the local Media Library by title/alt/caption/description.

        Reuse candidates for the editorial pipeline. Attachment title/caption
        are optional editorial metadata, not permission evidence or a reuse
        gate. The caller must NEVER edit the original attachment — a reused
        image is downloaded and re-uploaded as a NEW attachment.
        """
        query = str(query or "").strip()
        if not query:
            raise ValueError("search query must not be empty")
        if not 1 <= per_page <= 100:
            raise ValueError("per_page must be in [1, 100]")
        data = self._request(
            "GET",
            "/media",
            {"search": query, "per_page": per_page, "orderby": "date", "order": "desc"},
        )
        if not isinstance(data, list):
            raise WordPressError("WordPress returned an invalid media collection")
        return [item for item in data if isinstance(item, dict)]

    def publish(
        self, post_id: int, meta: dict[str, Any] | None = None,
        date_gmt: str | None = None,
    ) -> dict[str, Any]:
        """Deliberately publish a post (status=publish).

        This is an explicit, separate operation on purpose: ``update_post``
        refuses to touch ``status`` for pipeline safety. Callers MUST gate
        this behind the pre-publish checklist — the method itself performs
        no safety checks by design. ``date_gmt`` (ISO UTC) opcional: define a
        data de publicacao (politica de posts antigos = data corrente).
        """
        if self.config.dry_run:
            raise SafetyError("dry-run blocks WordPress writes")
        payload: dict[str, Any] = {"status": "publish"}
        if date_gmt:
            payload["date_gmt"] = date_gmt
        if meta:
            payload["meta"] = meta
        return self._expect_object(self._request("POST", f"/posts/{self._id(post_id)}", body=payload))

    def update_post(self, post_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self.config.dry_run:
            raise SafetyError("dry-run blocks WordPress writes")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        if "status" in payload:
            raise SafetyError("status must never be included in an update payload")
        return self._expect_object(
            self._request("POST", f"/posts/{self._id(post_id)}", body=dict(payload))
        )

    def move_to_status(self, post_id: int, status: str) -> dict[str, Any]:
        """Move o STATUS de um post (pending <-> awaiting_human) sem tocar no
        conteudo nem na meta.

        Operacao explicita de fluxo: o apply move para ``awaiting_human`` ao
        esgotar as tentativas (o post sai da fila de trilhagem e aparece no
        filtro do WP); o retry/volta manual move para ``pending`` (voltando ao
        fluxo). Whitelist fechada — nunca publica.
        """
        if status not in ("pending", "awaiting_human"):
            raise SafetyError(f"status {status!r} nao permitido pelo pipeline")
        if self.config.dry_run:
            raise SafetyError("dry-run blocks WordPress writes")
        return self._expect_object(
            self._request("POST", f"/posts/{self._id(post_id)}", body={"status": status})
        )

    def upload_media(
        self,
        path: str,
        *,
        filename: str,
        alt_text: str,
        title: str,
        caption: str | None = None,
    ) -> dict[str, Any]:
        if self.config.dry_run:
            raise SafetyError("dry-run blocks WordPress media uploads")
        media_path = Path(path)
        if not media_path.is_file() or media_path.suffix.lower() != ".webp":
            raise SafetyError("media upload requires an existing WebP file")
        content = media_path.read_bytes()
        if len(content) > 8 * 1024 * 1024:
            raise SafetyError("media upload exceeds the 8 MiB limit")
        boundary = uuid.uuid4().hex.encode("ascii")
        chunks: list[bytes] = []

        def field(name: str, value: str) -> None:
            chunks.extend(
                [
                    b"--" + boundary + b"\r\n",
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                    value.encode("utf-8"),
                    b"\r\n",
                ]
            )

        field("alt_text", alt_text)
        field("title", title)
        if caption:
            field("caption", caption)
        mime = mimetypes.guess_type(filename)[0] or "image/webp"
        chunks.extend(
            [
                b"--" + boundary + b"\r\n",
                f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
                f"Content-Type: {mime}\r\n\r\n".encode(),
                content,
                b"\r\n--" + boundary + b"--\r\n",
            ]
        )
        request = Request(
            f"{self.base_url}/media",
            data=b"".join(chunks),
            headers={
                "Accept": "application/json",
                "Content-Type": f"multipart/form-data; boundary={boundary.decode()}",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
                **self._auth_header(),
            },
            method="POST",
        )
        try:
            self._assert_write_guard()
            with urlopen(request, timeout=self.config.http_timeout) as response:
                value = json.loads(response.read())
        except UrlHTTPError as exc:
            try:
                error = json.loads(exc.read(512))
                code = str(error.get("code") or "") if isinstance(error, dict) else ""
            except (ValueError, OSError):
                code = ""
            raise WordPressError(
                "WordPress media upload failed", status_code=int(exc.code), api_code=code,
            ) from exc
        except (URLError, json.JSONDecodeError) as exc:
            raise WordPressError("WordPress media upload failed") from exc
        return self._expect_object(value)

    def _auth_header(self) -> dict[str, str]:
        if not self.config.app_user or not self.config.app_password:
            return {}
        token = f"{self.config.app_user}:{self.config.app_password}".encode()
        return {"Authorization": f"Basic {base64.b64encode(token).decode()}"}

    def _request(
        self,
        method: str,
        path: str,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        headers = {
            "Accept": "application/json",
            # UA de navegador: o WAF do Cloudflare em prod desafia/bloqueia
            # o default do urllib (Python-urllib/3.11) com HTTP 522/timeout.
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
        }
        if self.config.app_user and self.config.app_password:
            token = f"{self.config.app_user}:{self.config.app_password}".encode()
            headers["Authorization"] = f"Basic {base64.b64encode(token).decode()}"
        encoded_body = None
        if body is not None:
            encoded_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=encoded_body, headers=headers, method=method)
        try:
            if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
                self._assert_write_guard()
            with urlopen(
                request,
                timeout=self.config.http_timeout if timeout is None else timeout,
            ) as response:
                raw = response.read()
        except UrlHTTPError as exc:
            detail = exc.read(512).decode("utf-8", errors="replace")
            api_code = ""
            try:
                error_payload = json.loads(detail)
                if isinstance(error_payload, dict):
                    api_code = str(error_payload.get("code") or "")
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            raise WordPressError(
                f"WordPress HTTP {exc.code}: {detail}",
                status_code=int(exc.code),
                api_code=api_code,
            ) from exc
        except URLError as exc:
            reason = exc.reason
            is_timeout = isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()
            if is_timeout:
                raise WordPressError(
                    "WordPress request timed out", error_code="wordpress_timeout"
                ) from exc
            raise WordPressError(
                f"WordPress connection failed: {reason}", error_code="wordpress_error"
            ) from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise WordPressError("WordPress returned invalid JSON") from exc

    @staticmethod
    def _id(value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("WordPress id must be a positive integer")
        return value

    @staticmethod
    def _expect_object(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise WordPressError("WordPress returned an invalid object")
        return value
