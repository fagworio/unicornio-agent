from __future__ import annotations

import base64
import hashlib
import io
import datetime
import json
import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from PIL import Image, ImageDraw

from unicornio_editor.checklist import run_pre_publish_checklist
from unicornio_editor.batch import (
    build_media_resolve_batch_input,
    load_media_resolve_batch,
    load_editorial_batch,
    merge_media_manifest_into_editorial,
    normalize_batch_featured_repeat,
    prepare_batch,
    resolve_batch_editorial_defaults,
)
from unicornio_editor.cli import (
    _apply_editorial_batch,
    _resolve_media_batch,
    _resolve_media_batch_dispatch,
    _resolve_media_targets_batch,
)
from unicornio_editor.config import Config
from unicornio_editor.media.inserter import insert_media
from unicornio_editor.media.source_verify import discover_article_source_candidates
from unicornio_editor.pipeline_v2.model import (
    FeaturedProgress,
    FeaturedStatus,
    InlineMedia,
    LifecycleState,
    MediaProgress,
    Outcome,
    Phase,
    WorkState,
)
from unicornio_editor.pipeline_v2.runtime import WordPressWriterV2, run_v2
from unicornio_editor.pipeline_v2.production import editorial_fingerprint
from unicornio_editor.workflow import (
    _execute_media_plan,
    apply_editorial,
    compose_final_content,
    validate_media_plan,
)
from unicornio_editor.pipeline_v2.v1_migration import migrate_safe_v2_to_v1


pytestmark = pytest.mark.integration


def _artwork(index: int) -> bytes:
    import io

    image = Image.new("RGB", (1600, 900), ((24 + index * 61) % 220, 34, 92 + index * 37))
    draw = ImageDraw.Draw(image)
    # A high-contrast, deterministic mosaic makes the synthetic key art
    # exercise the same anti-flat-image gate as a real detailed asset.
    rng = random.Random(index)
    cell = 32
    for y in range(0, image.height, cell):
        for x in range(0, image.width, cell):
            light = 210 if (x // cell + y // cell + index) % 2 else 35
            tint = rng.randrange(-18, 19)
            color = tuple(max(0, min(255, light + tint + channel)) for channel in (0, 8, -8))
            draw.rectangle((x, y, x + cell - 1, y + cell - 1), fill=color)
    for shape in range(1, 9):
        x = (shape * 173 + index * 211) % 1300
        y = (shape * 91 + index * 137) % 650
        color = (
            (31 * shape + index * 43) % 256,
            (71 * shape + index * 29) % 256,
            (113 * shape + index * 17) % 256,
        )
        draw.rectangle((x, y, x + 120 + shape * 7, y + 70 + shape * 5), fill=color)
        draw.ellipse((x // 2, y // 2, x // 2 + 130, y // 2 + 130), outline=(240, 210, 70), width=9)
    draw.polygon([(100, 760), (470, 230 + index * 31), (820, 760)], fill=(218, 184, 104))
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def _webp_artwork(index: int) -> bytes:
    import io

    image = Image.open(io.BytesIO(_artwork(index)))
    stream = io.BytesIO()
    image.save(stream, format="WEBP")
    return stream.getvalue()


class ControlledSource:
    """Local source and OpenAI-compatible vision endpoint; no external network."""

    def __init__(self, *, subject_confidence: float = 0.99) -> None:
        self.images = {
            "hollow-knight-silksong-key-art.png": _artwork(1),
            "hollow-knight-silksong-screenshot-one.png": _artwork(2),
            "hollow-knight-silksong-screenshot-two.png": _artwork(3),
        }
        self.imported_webp = _webp_artwork(4)
        self.extra_jpegs: dict[str, bytes] = {}
        self.vision_pixel_hashes: list[str] = []
        self.unavailable_images: set[str] = set()
        self.operations: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format: str, *args: Any) -> None:
                return

            def _send(self, status: int, content_type: str, payload: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/article":
                    base = f"http://127.0.0.1:{self.server.server_port}"
                    figures = []
                    for name in owner.images:
                        image_url = f"{base}/images/{name}"
                        subject = "Hollow Knight Silksong"
                        if "key-art" in name:
                            alt = "Hollow Knight Silksong key art"
                            caption = "Arte de Hollow Knight Silksong, por E2E Artist."
                        elif "one" in name:
                            alt = "Hollow Knight Silksong gameplay screenshot one: exploração em Pharloom"
                            caption = "Hollow Knight Silksong gameplay screenshot one: exploração em Pharloom, por E2E Artist."
                        else:
                            alt = "Hollow Knight Silksong gameplay screenshot two: combate em Pharloom"
                            caption = "Hollow Knight Silksong gameplay screenshot two: combate em Pharloom, por E2E Artist."
                        figures.append(
                            f'<figure><img src="{image_url}" alt="{alt}" width="1600" height="900">'
                            f"<figcaption>{caption}</figcaption></figure>"
                        )
                    document = (
                        "<!doctype html><html><head><title>Hollow Knight Silksong imagens</title></head>"
                        "<body><article><h1>Hollow Knight Silksong e o mundo de Pharloom</h1>"
                        + "".join(figures)
                        + "</article></body></html>"
                    ).encode()
                    return self._send(200, "text/html; charset=utf-8", document)
                if path == "/images/imported-hotlink.webp":
                    return self._send(200, "image/webp", owner.imported_webp)
                prefix = "/images/"
                if path.startswith(prefix):
                    name = path[len(prefix):]
                    if name in owner.unavailable_images:
                        return self._send(503, "text/plain", b"controlled transient source failure")
                    if name in owner.images:
                        return self._send(200, "image/png", owner.images[name])
                    if name in owner.extra_jpegs:
                        return self._send(200, "image/jpeg", owner.extra_jpegs[name])
                self._send(404, "text/plain", b"not found")

            def do_POST(self) -> None:  # noqa: N802
                if urlparse(self.path).path != "/v1/chat/completions":
                    return self._send(404, "text/plain", b"not found")
                size = min(int(self.headers.get("Content-Length") or 0), 20_000_000)
                request = json.loads(self.rfile.read(size).decode("utf-8"))
                messages = request.get("messages") or []
                system = str(messages[0].get("content") or "") if messages else ""
                if "You compare TWO images" in system:
                    owner.operations.append("visual_comparison")
                    answer = {"decision": "DIFFERENT", "confidence": 0.99, "reason": "controlled pixel-distinct E2E artwork"}
                else:
                    owner.operations.append("featured_subject_validation")
                    for message in messages:
                        content = message.get("content")
                        if not isinstance(content, list):
                            continue
                        for part in content:
                            asset = (part.get("image_url") or {}).get("url", "")
                            if asset.startswith("data:image/webp;base64,"):
                                data = base64.b64decode(asset.split(",", 1)[1], validate=True)
                                owner.vision_pixel_hashes.append(hashlib.sha256(data).hexdigest())
                    answer = {
                        "status": "UNRELATED" if getattr(owner, "vision_unrelated", False) else "MATCH",
                        "confidence": subject_confidence, "visual_type": "key_art",
                        "relation": "direct", "editorial_fit": "suitable", "role_fit": "suitable",
                        "reason": "controlled E2E image represents the stated subject",
                    }
                payload = json.dumps({
                    "choices": [{"message": {"content": json.dumps(answer)}}],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0},
                }).encode()
                self._send(200, "application/json", payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self) -> "ControlledSource":
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _snapshot(post: dict[str, Any]) -> dict[str, Any]:
    content = post.get("content") if isinstance(post.get("content"), dict) else {}
    meta = post.get("meta") if isinstance(post.get("meta"), dict) else {}
    raw = str(content.get("raw") or content.get("rendered") or "")
    return {
        "post_id": int(post.get("id") or 0),
        "status": str(post.get("status") or ""),
        "featured_media": int(post.get("featured_media") or 0),
        "content_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "ready_state": str(meta.get("_hermes_state") or ""),
        "work_state_sha256": hashlib.sha256(str(meta.get("_hermes_work_state") or "").encode()).hexdigest(),
    }


def _automatic_pipeline_editorial() -> dict[str, Any]:
    title = "Hollow Knight Silksong: o mundo de Pharloom em imagens"
    paragraphs = [
        "Hollow Knight Silksong leva a exploração para Pharloom, um reino de criaturas, caminhos verticais e combates mais ágeis.",
        "A continuação mantém a leitura cuidadosa dos cenários e apresenta ferramentas que mudam a forma de enfrentar cada área.",
        "As imagens da fonte mostram ambientes distintos e registram momentos diferentes da exploração.",
        "Esse contraste ajuda a entender a variedade visual sem confundir arte promocional com captura de gameplay.",
        "A página de origem identifica tecnicamente cada arquivo e permite comparar os bytes baixados com os recursos listados.",
        "Com a evidência técnica preservada, o artigo mantém a ligação direta para a fonte consultada.",
    ]
    return {
        "site_relevance": {
            "decision": "process", "confidence": 0.99,
            "reason": "controlled E2E source identifies the cited game",
            "matched_topics": ["games"],
        },
        "cleaned_html": "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs),
        "seo": {
            "title": title,
            "meta_description": "Imagens de Hollow Knight Silksong apresentam Pharloom, seus caminhos verticais e diferentes momentos de exploração durante a aventura.",
            "focus_keyword": "Hollow Knight Silksong",
        },
        "media_plan": [],
        "needs_trailer": False,
        "trailer_url": None,
        "game_name": "Hollow Knight Silksong",
        "trailer_unavailable": True,
        "trailer_search_evidence": {
            "query": "Hollow Knight Silksong trailer",
            "provider": "youtube",
            "searched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "result": "official_not_found",
        },
    }


def _persist_audited_trailer_absence(root: Path, editorial: dict[str, Any]) -> None:
    from unicornio_editor.trailer import (
        cached_game_trailer_checked_at,
        find_cached_game_trailer_with_status,
        trailer_search_query,
    )

    game_name = str(editorial.get("game_name") or "")
    trailer, status = find_cached_game_trailer_with_status(
        game_name,
        root=root,
        discover=lambda *_args, **_kwargs: (None, "official_not_found"),
    )
    checked_at = cached_game_trailer_checked_at(root, game_name)
    assert trailer is None and status == "official_not_found" and checked_at
    editorial["trailer_unavailable"] = True
    editorial["trailer_search_evidence"] = {
        "query": trailer_search_query(game_name),
        "provider": "youtube",
        "searched_at": checked_at,
        "result": "official_not_found",
    }


def _prepare_automatic_pipeline_case(
    case, scenario: str, source_url: str, editorial: dict[str, Any]
) -> int:
    from unicornio_editor.pipeline_v2.model import BlockerCode, LifecycleState, MediaProgress, Phase, WorkState

    post_id = case.post_id(scenario)
    state = WorkState(
        state=LifecycleState.PENDING,
        phase=Phase.MEDIA,
        blocker=BlockerCode.INLINE_MISSING,
        relevance_approved=True,
        media=MediaProgress(required=0),
    )
    case.client.update_post(
        post_id,
        {
            "title": editorial["seo"]["title"],
            "meta": {
                "original_link": source_url,
                "_hermes_work_state": json.dumps(state.to_dict(), separators=(",", ":")),
            },
        },
    )
    draft_dir = case.root / "backups" / str(post_id)
    draft_dir.mkdir(parents=True, exist_ok=True)
    (draft_dir / "editorial.draft.json").write_text(
        json.dumps(editorial, ensure_ascii=False), encoding="utf-8"
    )
    return post_id


def _automatic_pipeline_config(
    case, source: ControlledSource, post_id: int, *, media_source_policy: str = "strict"
) -> Config:
    return Config(
        content_source="wordpress",
        wordpress_url=case.url,
        wordpress_api_base="/wp-json/wp/v2",
        app_user=case.user,
        app_password=case.password,
        dry_run=False,
        http_timeout=10,
        remote_url_policy="off",
        internal_links_enabled=False,
        vision_enabled=True,
        vision_api_key="e2e-local-only",
        vision_base_url=f"{source.base_url}/v1",
        vision_model="controlled-e2e-pixel-provider",
        vision_mode="all",
        visual_comparison_max_calls=12,
        visual_comparison_min_confidence=0.85,
        max_source_retries=0,
        v2_admission_allowlist=(post_id,),
        media_source_policy=media_source_policy,
    )


def test_automatic_media_pipeline_reaches_ready(wordpress_e2e_case, monkeypatch):
    monkeypatch.setattr(
        "unicornio_editor.workflow.find_game_trailer_with_status",
        lambda *args, **kwargs: (None, "search_failed"),
    )
    case = wordpress_e2e_case
    with ControlledSource() as source:
        source_url = f"{source.base_url}/article"
        editorial = _automatic_pipeline_editorial()
        editorial.pop("trailer_unavailable")
        editorial.pop("trailer_search_evidence")
        post_id = _prepare_automatic_pipeline_case(case, "media_pipeline_ready", source_url, editorial)
        before = _snapshot(case.client.get_post(post_id))
        result = run_v2(
            case.client,
            _automatic_pipeline_config(case, source, post_id),
            case.root,
            post_id=post_id,
            limit=1,
        )

        assert result["details"], result
        assert result["details"][0]["outcome"] == "ready", result
        after_post = case.client.get_post(post_id)
        after = _snapshot(after_post)
        assert after["ready_state"] == "ready"
        assert after["status"] == "pending"
        assert after["featured_media"] > 0
        assert after["content_sha256"] != before["content_sha256"]
        raw = str((after_post.get("content") or {}).get("raw") or "")
        assert "wp-content/uploads" in raw and "<iframe" not in raw


def test_v2_media_invariant_keeps_attachment_and_healthy_post_reaches_ready(wordpress_e2e_case, monkeypatch):
    from dataclasses import replace

    from unicornio_editor.manifest import manifest_matches, parse_manifest
    from unicornio_editor.pipeline_v2 import runtime
    from unicornio_editor.workflow import MediaFunnelInvariantError

    monkeypatch.setattr(
        "unicornio_editor.workflow.find_game_trailer_with_status",
        lambda *a, **k: (None, "search_failed"),
    )
    case = wordpress_e2e_case
    with ControlledSource() as source:
        source_url = f"{source.base_url}/article"
        failed_id = _prepare_automatic_pipeline_case(
            case, "v2_diagnostic_failed", source_url, _automatic_pipeline_editorial(),
        )
        healthy_id = _prepare_automatic_pipeline_case(
            case, "v2_diagnostic_healthy", source_url, _automatic_pipeline_editorial(),
        )
        before = _snapshot(case.client.get_post(failed_id))
        confirmed_ids = set()
        original = runtime._execute_media_plan

        def interrupt_after_checkpoint(*args, **kwargs):
            if kwargs.get("post_id") != failed_id:
                return original(*args, **kwargs)
            accepted = kwargs["on_accepted"]

            def interrupt(asset):
                accepted(asset)
                if asset.get("uploaded") is True:
                    confirmed_ids.add(int(asset["media_id"]))
                    raise MediaFunnelInvariantError("fixture invariant after confirmed upload")

            return original(*args, **{**kwargs, "on_accepted": interrupt})

        monkeypatch.setattr(runtime, "_execute_media_plan", interrupt_after_checkpoint)
        config = replace(_automatic_pipeline_config(case, source, failed_id), v2_admission_allowlist=(failed_id, healthy_id))
        result = run_v2(
            case.client, config, case.root, limit=2, retry_post_ids=(failed_id,), max_new_posts=1,
        )
        assert [row["post_id"] for row in result["details"]] == [failed_id, healthy_id], result
        blocked, healthy = result["details"]
        assert blocked["outcome"] == "retry" and blocked["blocker"] == "internal_error"
        diagnostic = blocked["failure_diagnostic"]
        assert diagnostic["failure_code"] == "media_invariant"
        assert diagnostic["exception_type"] == "MediaFunnelInvariantError"
        assert diagnostic["media_upload_started"] is True and diagnostic["media_upload_confirmed"] is True
        assert diagnostic["media_readback_confirmed"] is False
        journal = json.loads((case.root / "work/v2-journal" / f"{failed_id}.json").read_text())
        assert journal["failure_diagnostic"] == diagnostic and journal["status"] == "committed"
        assert diagnostic["run_id"] == journal["run_id"] == blocked["run_id"]
        assert confirmed_ids and confirmed_ids.issubset(blocked["media_ids"])
        failed_after = _snapshot(case.client.get_post(failed_id))
        assert failed_after["status"] == "pending" and failed_after["ready_state"] != "ready"
        assert failed_after["content_sha256"] == before["content_sha256"]
        cooldown = run_v2(case.client, config, case.root, post_id=failed_id)
        assert cooldown["selected"] == 0 and len(confirmed_ids) == 1

        assert healthy["outcome"] == "ready" and healthy["readback"] is True
        post = case.client.get_post(healthy_id)
        meta = post["meta"]
        assert post["status"] == "pending"
        assert manifest_matches(
            post, parse_manifest(meta["_hermes_ready_manifest"]), meta["_hermes_ready_hash"],
            policy_version=config.policy_version,
        )
        case.observations.append({
            "scenario": "v2_media_invariant_isolated", "post_id": failed_id,
            "healthy_post_id": healthy_id, "failure_code": diagnostic["failure_code"],
            "retained_media_ids": sorted(confirmed_ids), "sibling_ready": True,
        })


def test_v1_listicle_targets_manifest_apply_and_checklist_reach_ready(wordpress_e2e_case, monkeypatch):
    import unicornio_editor.media.search as search

    from unicornio_editor import trailer

    video_id = "abcDEF12345"
    title = "Hollow Knight Silksong - Official Trailer"

    def listing(query, **_kwargs):
        assert query == video_id, "verified proposal should not run game-name search"
        return [{"video_id": video_id, "title": title, "channel": "Team Cherry"}]

    monkeypatch.setattr(trailer, "_search_youtube", listing)
    monkeypatch.setattr(trailer, "_fetch_oembed", lambda identifier, **_kwargs: {
        "title": title,
        "author_name": "Team Cherry",
        "author_url": "https://www.youtube.com/@TeamCherry",
        "thumbnail_url": "https://i.ytimg.com/forbidden-thumbnail.jpg",
    } if identifier == video_id else None)
    case = wordpress_e2e_case
    rejected_id = case.post_id("v1_retained_media_rejected")
    rejected_before = case.client.get_post(rejected_id)
    with ControlledSource() as source:
        source_url = f"{source.base_url}/article"
        post_id = case.post_id("v1_listicle_targets_ready")
        editorial = _automatic_pipeline_editorial()
        editorial.pop("trailer_unavailable")
        editorial.pop("trailer_search_evidence")
        editorial.update(needs_trailer=True, trailer_url=f"https://youtu.be/{video_id}")
        editorial["seo"]["title"] = "2 jogos de Hollow Knight Silksong"
        editorial["seo"]["meta_description"] = (
            "Veja dois momentos de Hollow Knight Silksong em Pharloom, com exploração vertical, "
            "cenários detalhados e combates que destacam o ritmo da aventura."
        )
        editorial["cleaned_html"] = (
            "<p>Hollow Knight Silksong apresenta momentos distintos em Pharloom.</p>"
            "<h2>1. Hollow Knight Silksong gameplay screenshot one: exploração em Pharloom</h2>"
            "<p>A primeira imagem destaca a exploração e os caminhos verticais de Pharloom.</p>"
            "<h2>2. Hollow Knight Silksong gameplay screenshot two: combate em Pharloom</h2>"
            "<p>A segunda imagem mostra outro momento de combate durante a aventura.</p>"
        )
        case.client.update_post(post_id, {
            "title": editorial["seo"]["title"],
            "featured_media": 0,
            "content": {"raw": "<p>Conteúdo original aguardando revisão.</p>"},
            "meta": {"original_link": source_url, "_hermes_state": "new"},
        })
        config = _automatic_pipeline_config(case, source, post_id)
        prepared = prepare_batch(
            case.client,
            config,
            case.root,
            [post_id],
            batch_id="batch-v1-list-targets-e2e",
        )
        assert prepared["prepared"] == 1, prepared
        source_candidates = discover_article_source_candidates(
            source_url,
            subject="Hollow Knight Silksong",
            limit=8,
            stats={},
            url_policy="off",
            root=case.root,
        )
        assert len(source_candidates) == 3
        assert all(candidate.get("source_verified") is True for candidate in source_candidates)
        candidates_by_name = {
            str(candidate.get("direct_image_url") or "").rsplit("/", 1)[-1]: candidate
            for candidate in source_candidates
        }
        editorial_request = {
            "schema_version": 1,
            "batch_id": prepared["batch_id"],
            "results": [{"post_id": post_id, "status": "ok", "editorial": editorial}],
        }
        media_input = build_media_resolve_batch_input(editorial_request, case.root)
        media_path = Path(media_input["path"])
        raw_media = json.loads(media_path.read_text())
        raw_media["posts"].insert(0, {
            "post_id": rejected_id, "subject": "blocked must never reach discovery",
            "existing_media_urls": ["https://wp.test/retained.webp"],
        })
        media_path.write_text(json.dumps(raw_media))
        media_batch = load_media_resolve_batch(media_path)
        assert media_batch["rejected_posts"][0]["field"] == "existing_media_phashes"
        rejected_ledger = case.root / "backups" / str(rejected_id) / "editorial.partial.json"
        rejected_ledger.parent.mkdir(parents=True, exist_ok=True)
        rejected_ledger.write_text(json.dumps({"accepted_media": [{"media_id": 123}]}))
        ledger_bytes = rejected_ledger.read_bytes()
        assert len(media_batch["posts"][0]["targets"]) == 3

        def controlled_list_search(queries, *, accept=None, **_kwargs):
            rows = []
            for query in queries:
                lowered = query.casefold()
                if "screenshot one" in lowered:
                    name = "hollow-knight-silksong-screenshot-one.png"
                elif "screenshot two" in lowered:
                    name = "hollow-knight-silksong-screenshot-two.png"
                else:
                    name = "hollow-knight-silksong-key-art.png"
                candidate = dict(candidates_by_name[name])
                candidate.update({
                    "candidate_id": f"controlled-{name}",
                    "engine": "controlled",
                    "query": query,
                })
                candidates = [candidate]
                if accept is not None:
                    accept(candidates, query)
                rows.append({
                    "query": query,
                    "candidates": candidates,
                    "completion_reason": "TARGET_REACHED",
                    "engine_reports": {"controlled": {"failure_kind": "ok"}},
                })
            return rows

        monkeypatch.setattr(search, "search_web_images_batch", controlled_list_search)
        resolved = _resolve_media_targets_batch(
            case.client, config, case.root, media_batch, full=True, allow_reuse=False
        )
        manifest_path = case.root / "work" / "batches" / prepared["batch_id"] / "media.manifest.json"
        assert len(resolved["posts"][0]["targets"]) == 3
        assert manifest_path.is_file()
        assert json.loads(manifest_path.read_text())["rejected_posts"] == media_batch["rejected_posts"]

        editorial_output = manifest_path.with_name("editorial.output.json")
        editorial_output.write_text(json.dumps(editorial_request, ensure_ascii=False), encoding="utf-8")
        batch = load_editorial_batch(editorial_output)
        batch = resolve_batch_editorial_defaults(case.client, batch)
        batch["items"].insert(0, {
            "post_id": rejected_id, "status": "ok",
            "editorial": {**batch["items"][0]["editorial"], "media_plan": [{"previous_plan": True}]},
        })
        batch, assembly = merge_media_manifest_into_editorial(
            batch, manifest_path, media_source_policy=config.media_source_policy
        )
        assert assembly["assembled"] == 1, assembly
        assert assembly["rejected_posts"] == [rejected_id]
        planned = batch["items"][1]["editorial"]["media_plan"]
        assert len(planned) == 3
        assert len([item for item in planned if not item["is_featured"]]) == 2
        assert {item["item_identity"] for item in planned if not item["is_featured"]} == {
            "root:number-1", "root:number-2",
        }

        applied = _apply_editorial_batch(
            case.client, config, case.root, batch, dry_run=False, compact=False
        )
        rejected, result = applied["posts"]
        assert rejected["status"] == "preflight_blocked", rejected
        assert rejected["error_code"] == "retained_media_input_invalid"
        assert rejected["wordpress_changed"] is False
        assert applied["session"]["posts_touched"] == [post_id]
        rejected_after = case.client.get_post(rejected_id)
        assert _snapshot(rejected_after) == _snapshot(rejected_before)
        assert rejected_after["meta"] == rejected_before["meta"]
        assert rejected_ledger.read_bytes() == ledger_bytes
        post = case.client.get_post(post_id)
        snapshot = _snapshot(post)
        raw = str(((post.get("content") or {}).get("raw") or ""))
        assert result["status"] == "ready", result
        assert snapshot["ready_state"] == "ready"
        assert snapshot["status"] == "pending"
        assert snapshot["featured_media"] > 0
        assert raw.count("<img") == 2 and "forbidden-thumbnail" not in raw
        assert raw.count("<iframe") == 1
        assert f"https://www.youtube-nocookie.com/embed/{video_id}" in raw
        assert title in raw and "Team Cherry" in raw
        assert f"https://www.youtube.com/watch?v={video_id}" in raw
        from unicornio_editor.manifest import manifest_matches, parse_manifest
        ready = parse_manifest(post["meta"]["_hermes_ready_manifest"])
        assert ready and manifest_matches(
            post, ready, post["meta"]["_hermes_ready_hash"],
            policy_version=config.policy_version,
        )
        assert raw.index("screenshot-one") < raw.index("<h2>2.")
        assert raw.index("screenshot-two") > raw.index("<h2>2.")
        assert len([row for row in result["media_plan_results"] if row.get("status") == "accepted"]) == 3
        case.observations.append({
            "scenario": "v1_listicle_targets_ready",
            "post_id": post_id,
            "retained_blocked_post_id": rejected_id,
            "retained_blocker": rejected["error_code"],
            "targets": len(media_batch["posts"][0]["targets"]),
            "inline_readback": raw.count("<img"),
            "ready_state": snapshot["ready_state"],
            "featured_media": snapshot["featured_media"],
            "media_ids": sorted({
                int(row["media_id"])
                for row in result["media_plan_results"]
                if row.get("status") == "accepted" and row.get("media_id")
            }),
        })


def test_v1_layout_preflight_blocks_bad_lead_and_sibling_reaches_ready(wordpress_e2e_case, monkeypatch):
    from unicornio_editor.manifest import manifest_matches, parse_manifest

    case = wordpress_e2e_case
    bad_id = case.post_id("v1_layout_blocked")
    sibling_id = case.post_id("v1_layout_ready")
    with ControlledSource() as source:
        source_url = f"{source.base_url}/article"
        ready = _automatic_pipeline_editorial()
        short = "<p>O estúdio apresentou detalhes confirmados sobre as plataformas e a nova aventura.</p>"
        blocked = {**ready, "cleaned_html": short}
        for post_id, title in [(bad_id, "Notícia de teste com abertura curta"), (sibling_id, ready["seo"]["title"])]:
            case.client.update_post(post_id, {
                "title": title, "content": {"raw": short}, "featured_media": 0,
                "meta": {"original_link": source_url, "_hermes_state": "new"},
            })
        case.client.update_post(sibling_id, {"meta": {"_hermes_state": "partial"}})
        partial_receipt = case.root / "backups" / str(sibling_id) / "editorial.partial.json"
        partial_receipt.parent.mkdir(parents=True, exist_ok=True)
        partial_receipt.write_text(json.dumps({
            "state": "partial", "kind": "media", "accepted_media": [],
            "required": 2, "completed": 0, "missing": 2,
        }))
        blocked_before = case.client.get_post(bad_id)
        config = _automatic_pipeline_config(case, source, sibling_id)
        batch_id = "v1-layout-precheck-real-rest"
        monkeypatch.setenv("HERMES_SESSION_ID", batch_id)
        prepared = prepare_batch(case.client, config, case.root, [bad_id, sibling_id], batch_id=batch_id)
        assert prepared["prepared"] == 2, prepared
        assert prepared["next_step"] == {
            "command": "editorial-generate-batch",
            "input_file": prepared["editorial_input"],
            "post_ids": [bad_id, sibling_id],
        }
        assert [item["editorial_mode"] for item in prepared["items"]] == ["standard", "standard"]
        assert case.client.get_post(sibling_id)["meta"]["_hermes_state"] == "partial"

        _persist_audited_trailer_absence(case.root, ready)
        blocked.update(
            trailer_unavailable=ready["trailer_unavailable"],
            trailer_search_evidence=ready["trailer_search_evidence"],
        )
        generated = {"batch_id": batch_id, "results": [
            {"post_id": bad_id, "status": "ok", "editorial": blocked},
            {"post_id": sibling_id, "status": "ok", "editorial": ready},
        ]}
        media = build_media_resolve_batch_input(generated, case.root)
        assert [row["post_id"] for row in media["blocked_posts"]] == [bad_id]
        assert media["blocked_posts"][0]["error_code"] == "insufficient_substantive_paragraphs"
        requests = load_media_resolve_batch(media["path"])["posts"]
        assert [row["post_id"] for row in requests] == [sibling_id]
        assert requests[0]["needed"] == 3

        discovered = discover_article_source_candidates(
            source_url, subject="Hollow Knight Silksong", limit=8, stats={},
            url_policy="off", root=case.root,
        )
        assert len(discovered) == 3, discovered
        assert all(row.get("source_verified") is True for row in discovered)
        candidates = sorted(discovered, key=lambda row: "key-art" not in row["direct_image_url"])
        manifest = Path(media["path"]).with_name("media.manifest.json")
        manifest.write_text(json.dumps({
            "batch_id": batch_id, "posts": [{
                **requests[0], "candidates": [{**row, "verdict": "deterministic_match"} for row in candidates],
            }],
        }))
        output = manifest.with_name("editorial.output.json")
        output.write_text(json.dumps(generated))
        batch = resolve_batch_editorial_defaults(case.client, load_editorial_batch(output), root=case.root, config=config)
        assert batch["items"][0]["media_assembly_error"]["layout_signature"] == media["blocked_posts"][0]["layout_signature"]
        batch, assembly = merge_media_manifest_into_editorial(batch, manifest)
        assert assembly["assembled"] == 1, assembly
        applied = _apply_editorial_batch(case.client, config, case.root, batch, dry_run=False, compact=False)
        bad_result, good_result = applied["posts"]
        assert bad_result["status"] == "preflight_blocked", bad_result
        assert bad_result["error_code"] == "insufficient_substantive_paragraphs"
        assert good_result["status"] == "ready", good_result
        assert applied["session"]["posts_touched"] == [sibling_id]

        unchanged = case.client.get_post(bad_id)
        assert _snapshot(unchanged) == _snapshot(blocked_before)
        assert unchanged["meta"] == blocked_before["meta"]
        post = case.client.get_post(sibling_id)
        ready_manifest = parse_manifest(post["meta"]["_hermes_ready_manifest"])
        assert ready_manifest and manifest_matches(
            post, ready_manifest, post["meta"]["_hermes_ready_hash"], policy_version=config.policy_version,
        )
        assert post["status"] == "pending" and post["meta"]["_hermes_state"] == "ready"
        assert post["content"]["raw"].count("<img") == 2
        case.observations.append({
            "scenario": "v1_layout_precheck",
            "blocked_post_id": bad_id, "blocked_error": bad_result["error_code"],
            "blocked_wp_unchanged": True, "resolver_post_ids": [sibling_id],
            "ready_post_id": sibling_id, "ready_readback": True,
        })


def test_credit_only_media_manifest_to_ready_and_idempotent(wordpress_e2e_case, monkeypatch, capsys):
    from dataclasses import replace

    import unicornio_editor.media.search as search
    from unicornio_editor.manifest import manifest_hash, manifest_matches, parse_manifest, serialize_manifest
    from unicornio_editor.media import downloader
    from unicornio_editor.cli import main as run_cli

    monkeypatch.setattr(
        "unicornio_editor.workflow.find_game_trailer_with_status",
        lambda *args, **kwargs: (None, "official_not_found"),
    )
    case = wordpress_e2e_case
    post_id = case.post_id("credit_only_media_ready")
    retry_id = case.post_id("v1_batch_deferred_sibling")
    retry_before = case.client.get_post(retry_id)

    def post_mutations(target):
        audit = case._control(f"/wp-json/unicornio-e2e/v1/audit?post_id={target}")
        return [event for event in audit.get("events", [])
                if event.get("phase") == "response"
                and event.get("method") in {"POST", "PUT", "PATCH", "DELETE"}]

    assert post_mutations(retry_id) == []
    with ControlledSource(subject_confidence=0.60) as source:
        source_url = f"{source.base_url}/article"
        editorial = _automatic_pipeline_editorial()
        case.client.update_post(post_id, {
            "title": editorial["seo"]["title"],
            "meta": {"original_link": source_url, "_hermes_state": "new"},
        })
        config = _automatic_pipeline_config(
            case, source, post_id, media_source_policy="credit_only"
        )
        prepared = prepare_batch(
            case.client, config, case.root, [retry_id, post_id], batch_id="batch-credit-only-e2e"
        )
        assert prepared["prepared"] == 2, prepared

        for index in (1, 2, 3):
            output = io.BytesIO()
            with Image.open(io.BytesIO(_artwork(index))) as image:
                image.save(output, format="JPEG", quality=94)
            source.extra_jpegs[f"asset-{index:02}.jpg"] = output.getvalue()
        from unicornio_editor.media.library_index import register

        # Real generic Library attachment: the index only discovers the ID,
        # and neither WP metadata nor the index supplies original-page proof.
        seed_path = case.root / "asset-01.webp"
        with Image.open(io.BytesIO(source.extra_jpegs.pop("asset-01.jpg"))) as image:
            image.save(seed_path, format="WEBP")
        seed = case.client.upload_media(
            str(seed_path), filename=seed_path.name, title="Image", alt_text="",
        )
        seed_id, seed_url = seed["id"], seed["source_url"]
        seed_before = case.client.get_media(seed_id)
        assert seed_before["title"]["rendered"] == "Image" and seed_before["alt_text"] == ""
        register(case.root, source_url=seed_url, media_id=seed_id, subject="Hollow Knight Silksong")
        names = list(source.extra_jpegs)
        fixture_urls = {seed_url, *(f"{source.base_url}/images/{name}" for name in names)}
        enforced_requests: list[str] = []
        attachment_requests: list[str] = []
        fixture_attachments: set[str] = set()
        original_urlopen = downloader.urlopen_remote

        def guarded_fixture_transport(request, *, mode, **kwargs):
            # Require enforce for unknown-origin input and approved featured
            # readback. Allow only these exact test-source and WP upload URLs.
            # All other requests retain the unmodified transport/policy.
            if request.full_url in fixture_urls:
                assert mode == "enforce"
                enforced_requests.append(request.full_url)
                return original_urlopen(request, mode="off", **kwargs)
            if request.full_url in fixture_attachments and mode == "enforce":
                attachment_requests.append(request.full_url)
                return original_urlopen(request, mode="off", **kwargs)
            return original_urlopen(request, mode=mode, **kwargs)

        monkeypatch.setattr(downloader, "urlopen_remote", guarded_fixture_transport)

        def controlled_direct_search(queries, *, accept=None, **_kwargs):
            rows = []
            for query in queries:
                candidates = [
                    {
                        "candidate_id": f"credit-only-{index + 1}",
                        "direct_image_url": f"{source.base_url}/images/{name}",
                        "discovery_image_url": f"{source.base_url}/images/{name}",
                        "engine": "controlled",
                        "query": query,
                    }
                    for index, name in enumerate(names)
                ]
                if accept is not None:
                    accept(candidates, query)
                rows.append({
                    "query": query,
                    "candidates": candidates,
                    "completion_reason": "TARGET_REACHED",
                    "engine_reports": {"controlled": {"failure_kind": "ok"}},
                })
            return rows

        monkeypatch.setattr(search, "search_web_images_batch", controlled_direct_search)
        media_input = {
            "schema_version": 1,
            "batch_id": prepared["batch_id"],
            "posts": [{
                "post_id": post_id,
                "subject": "Hollow Knight Silksong",
                "query": "Hollow Knight Silksong gameplay",
                "needed": 3,
                "limit": 3,
                "engine": "controlled",
                "size": "xga",
                "ratio": "w",
            }],
        }
        resolved = _resolve_media_batch_dispatch(
            case.client, config, case.root, media_input, full=True
        )
        assert enforced_requests == []
        assert source.vision_pixel_hashes == []
        manifest_path = case.root / "work" / "batches" / prepared["batch_id"] / "media.manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_row = next(row for row in manifest["posts"] if int(row["post_id"]) == post_id)
        assert len(manifest_row["candidates"]) == 3, resolved
        assert manifest_row["candidates"][0]["media_library_id"] == seed_id
        for candidate in manifest_row["candidates"]:
            assert "source_page_url" not in candidate
            assert candidate["provenance_mode"] == "credit_only"
            assert candidate["verdict"] == "vision_pending"
            assert candidate["needs_vision"] is True
            assert candidate["source_page_verified"] is False
            assert candidate["rights_verified"] is False
            assert "domínio de hospedagem: 127.0.0.1" in candidate["credit_text"]

        editorial_output = manifest_path.with_name("editorial.output.json")
        editorial_output.write_text(json.dumps({
            "schema_version": 1,
            "batch_id": prepared["batch_id"],
            "results": [{
                "post_id": post_id,
                "status": "ok",
                "editorial": {**editorial, "media_plan": []},
            }],
        }, ensure_ascii=False), encoding="utf-8")
        batch = load_editorial_batch(editorial_output)
        batch = resolve_batch_editorial_defaults(case.client, batch)
        batch, assembly = merge_media_manifest_into_editorial(
            batch, manifest_path, media_source_policy=config.media_source_policy
        )
        assert assembly["assembled"] == 1, assembly
        plan = batch["items"][0]["editorial"]["media_plan"]
        assert len(plan) == 3
        assert all(item.get("provenance_mode") == "credit_only" for item in plan)
        assert all(item.get("source_page_verified") is False for item in plan)
        assert all(item.get("rights_verified") is False for item in plan)
        assert all("source_page_url" not in item for item in plan)

        upload_count = 0
        original_upload = case.client.upload_media

        def counted_upload(path, *args, **kwargs):
            nonlocal upload_count
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            assert digest in source.vision_pixel_hashes, "upload did not pass the Vision HTTP boundary"
            upload_count += 1
            uploaded = original_upload(path, *args, **kwargs)
            asset_url = uploaded["source_url"]
            assert asset_url.startswith(f"{case.url}/wp-content/uploads/")
            fixture_attachments.add(asset_url)
            return uploaded

        monkeypatch.setattr(case.client, "upload_media", counted_upload)
        target = batch["items"][0]
        cover_plan = [item for item in plan if item.get("is_featured")]
        inline_plan = [item for item in plan if not item.get("is_featured")]
        assert len(cover_plan) == 1 and len(inline_plan) == 2
        assert cover_plan[0]["media_library_id"] == seed_id
        post_before = case.client.get_post(post_id)
        monkeypatch.setenv("HERMES_SESSION_ID", "wp-e2e-credit-cover-pass")
        cover_batch = {
            **batch,
            "batch_id": "batch-credit-cover-only-e2e",
            "items": [{
                **target,
                "editorial": {**target["editorial"], "media_plan": cover_plan},
            }],
        }
        cover_pass = _apply_editorial_batch(
            case.client, config, case.root, cover_batch, dry_run=False, compact=False,
        )["posts"][0]
        assert cover_pass["status"] == "partial", cover_pass
        assert cover_pass["partial"]["completed"] == 0
        assert cover_pass["partial"]["missing"] == 2
        cover_results = cover_pass["media_plan_results"]
        assert len(cover_results) == 1 and cover_results[0]["status"] == "accepted"
        retained = cover_pass["partial"]["featured"]
        assert retained["status"] == "valid"
        assert retained["media_id"] == cover_results[0]["media_id"]
        assert retained["sha256"] == cover_results[0]["vision_evidence"]["image_sha256"]
        retained_url = case.client.get_media(retained["media_id"])["source_url"]
        with original_urlopen(retained_url, mode="off") as response:
            assert hashlib.sha256(response.read()).hexdigest() == retained["sha256"]
        first_cover_readbacks = attachment_requests.count(retained_url)
        assert first_cover_readbacks
        cover_source = cover_plan[0]["direct_image_url"]
        assert cover_source == seed_url and enforced_requests == [seed_url]
        assert upload_count == 1
        assert case.client.get_media(seed_id) == seed_before
        partial_readback = case.client.get_post(post_id)
        assert partial_readback["status"] == "pending"
        assert partial_readback["meta"]["_hermes_state"] == "partial"
        assert not partial_readback["meta"]["_hermes_ready_hash"]
        assert partial_readback["content"] == post_before["content"]
        assert partial_readback["featured_media"] == post_before["featured_media"]

        # Expire only this synthetic post's cooldown in local WordPress.
        case.client.update_post(post_id, {"meta": {"_hermes_next_retry_at": "2000-01-01T00:00:00+00:00"}})
        monkeypatch.setenv("HERMES_SESSION_ID", "wp-e2e-credit-inline-resume")
        resume_id = "batch-credit-inline-resume-e2e"
        resume_prepared = prepare_batch(
            case.client, config, case.root, [retry_id, post_id], batch_id=resume_id,
        )
        assert resume_prepared["prepared"] == 2, resume_prepared
        resume_editorial = {
            **target["editorial"], "title": target["editorial"]["seo"]["title"],
            "media_plan": inline_plan,
        }
        resume_request = build_media_resolve_batch_input({
            "batch_id": resume_id,
            "results": [{"post_id": post_id, "status": "ok", "editorial": resume_editorial}],
        }, case.root)["posts"][0]
        assert resume_request["featured_required"] is False
        assert resume_request["needed"] == 2
        batch["batch_id"] = resume_id
        target["editorial"] = resume_editorial
        batch["items"].insert(0, {
            "post_id": retry_id,
            "status": "needs_retry",
            "reason": "controlled incomplete editorial reply",
        })
        first_batch = _apply_editorial_batch(
            case.client, config, case.root, batch, dry_run=False, compact=False
        )
        assert [row["post_id"] for row in first_batch["posts"]] == [retry_id, post_id]
        deferred, first = first_batch["posts"]
        assert deferred["status"] == "needs_retry", deferred
        assert deferred["not_before"]
        assert deferred["wordpress_changed"] is False
        assert post_mutations(retry_id) == []
        deferred_receipt = case.root / "backups" / str(retry_id) / "editorial.defer.json"
        deferred_receipt_bytes = deferred_receipt.read_bytes()
        assert first["status"] == "ready", first
        inline_results = first["media_plan_results"]
        assert len(inline_results) == 2
        assert not any(item.get("featured") for item in inline_results)
        assert enforced_requests.count(cover_source) == 1
        assert attachment_requests.count(retained_url) > first_cover_readbacks
        assert source.vision_pixel_hashes.count(retained["sha256"]) == 1
        media_results = [*cover_results, *inline_results]
        assert len([item for item in media_results if item.get("status") == "accepted"]) == 3
        assert all(item.get("provenance_mode") == "credit_only" for item in media_results)
        assert all(item.get("source_page_verified") is False for item in media_results)
        assert all(item.get("rights_verified") is False for item in media_results)
        assert upload_count == 3
        assert set(enforced_requests) == fixture_urls
        assert len(set(source.vision_pixel_hashes)) == 3

        post = case.client.get_post(post_id)
        raw = str(((post.get("content") or {}).get("raw") or ""))
        assert _snapshot(post)["ready_state"] == "ready"
        assert post["status"] == "pending"
        assert (post.get("meta") or {}).get("_hermes_ready_hash")
        featured = [item for item in media_results if item.get("featured")]
        assert len(featured) == 1
        assert int(post.get("featured_media") or 0) == int(featured[0]["media_id"])
        assert raw.count("<img") == 2
        assert raw.count("Crédito: Imagem ilustrativa.") >= 2
        assert "domínio de hospedagem: 127.0.0.1" not in raw
        for result in media_results:
            attachment = case.client.get_media(int(result["media_id"]))
            assert attachment.get("mime_type") == "image/webp"
            caption = str(((attachment.get("caption") or {}).get("rendered") or ""))
            assert "Crédito: Imagem ilustrativa." in caption
            assert "Hollow Knight Silksong" in attachment["alt_text"]
            evidence = result["vision_evidence"]
            assert evidence["status"] == "MATCH"
            assert evidence["confidence"] == 0.60
            assert evidence["image_sha256"] in source.vision_pixel_hashes
            asset_url = attachment["source_url"]
            assert asset_url.startswith(f"{case.url}/wp-content/uploads/")
            with original_urlopen(asset_url, mode="off") as response:
                assert hashlib.sha256(response.read()).hexdigest() == evidence["image_sha256"]
            if result.get("featured"):
                assert asset_url in attachment_requests
            else:
                assert asset_url in raw

        ready_writes = post_mutations(post_id)
        assert ready_writes
        second_batch = _apply_editorial_batch(
            case.client, config, case.root, batch, dry_run=False, compact=False
        )
        assert [row["status"] for row in second_batch["posts"]] == ["needs_retry", "noop"], second_batch
        assert deferred_receipt.read_bytes() == deferred_receipt_bytes
        assert post_mutations(retry_id) == []
        assert post_mutations(post_id) == ready_writes
        retry_after = case.client.get_post(retry_id)
        ready_after = case.client.get_post(post_id)
        for key in ("meta", "content", "featured_media", "status"):
            assert retry_after[key] == retry_before[key], key
            assert ready_after[key] == post[key], key
        assert upload_count == 3

        # On real WordPress this registered meta is exposed as "", even though
        # the V1 writer never sets it. Do not manufacture that value in Python.
        assert post["meta"]["_hermes_work_state"] == ""
        ready_manifest = parse_manifest(post["meta"]["_hermes_ready_manifest"])
        assert ready_manifest is not None
        assert manifest_matches(
            post, ready_manifest, post["meta"]["_hermes_ready_hash"],
            policy_version=config.policy_version,
        )

        # Both negative fixtures have a valid per-ID manifest. The malformed
        # state fixture is explicitly READY; the other is a legacy row whose
        # two registered REST state fields are empty without ever setting them.
        malformed_id = case.post_id("v1_publisher_corrupt_work_state")
        legacy_id = case.post_id("v1_publisher_no_ready_state")
        malformed_work_state = "not valid work-state JSON"
        state_meta = {
            malformed_id: {"_hermes_state": "ready", "_hermes_work_state": malformed_work_state},
            legacy_id: {},
        }
        negative_before = {}
        for negative_id, state in state_meta.items():
            negative_manifest = {**ready_manifest, "post_id": negative_id}
            negative_meta = {
                key: post["meta"][key] for key in (
                    "original_link", "rank_math_title", "rank_math_description", "rank_math_focus_keyword"
                )
            }
            case.client.update_post(negative_id, {
                "title": post["title"]["raw"],
                "content": {"raw": raw},
                "featured_media": int(post["featured_media"]),
                "meta": {
                    **negative_meta,
                    **state,
                    "_hermes_ready_manifest": serialize_manifest(negative_manifest),
                    "_hermes_ready_hash": manifest_hash(negative_manifest),
                },
            })
            readback = case.client.get_post(negative_id)
            assert readback["status"] == "pending"
            assert readback["meta"]["_hermes_state"] == state.get("_hermes_state", "")
            assert readback["meta"]["_hermes_work_state"] == state.get("_hermes_work_state", "")
            assert manifest_matches(
                readback, negative_manifest, readback["meta"]["_hermes_ready_hash"],
                policy_version=config.policy_version,
            )
            negative_before[negative_id] = readback

        # Invoke the actual CLI entrypoint with a loopback WordPress config.
        # Its authenticated list queries remain real REST, narrowed to fixtures.
        assert urlparse(case.url).hostname == "127.0.0.1"
        allowed_ids = {post_id, malformed_id, legacy_id}
        client_type = type(case.client)
        original_list = client_type.list_pending

        def scoped_list_pending(real_client, **kwargs):
            assert real_client.config.wordpress_url.rstrip("/") == case.url
            rows = original_list(real_client, **{**kwargs, "include": sorted(allowed_ids)})
            assert {row["id"] for row in rows} <= allowed_ids
            return rows

        def writes_for(test_post_id):
            audit = case._control(f"/wp-json/unicornio-e2e/v1/audit?post_id={test_post_id}")
            return [
                row for row in audit["events"]
                if row.get("phase") == "request" and row.get("method") in {"POST", "PUT", "PATCH", "DELETE"}
            ]

        assert {row["id"] for row in scoped_list_pending(case.client, page=1, per_page=100)} == allowed_ids
        monkeypatch.setattr(client_type, "list_pending", scoped_list_pending)
        prior_writes = {fixture_id: writes_for(fixture_id) for fixture_id in allowed_ids}
        assert all(prior_writes.values())
        publish_config = replace(config, publish_enabled=True, publish_limit=3)
        monkeypatch.setattr("unicornio_editor.cli.load_config", lambda: publish_config)
        cli_args = ["publish-ready", "--root", str(case.root)]
        # All GETs and the single publication POST use real authenticated REST.
        # Project only the first published response as temporarily missing the
        # metadata, keeping WordPress state and the write itself intact.
        original_get_post = client_type.get_post
        published_readbacks = 0

        def first_publish_readback_without_operation(real_client, fixture_post_id, **kwargs):
            nonlocal published_readbacks
            snapshot = original_get_post(real_client, fixture_post_id, **kwargs)
            if fixture_post_id == post_id and snapshot["status"] == "publish":
                published_readbacks += 1
                if published_readbacks == 1:
                    meta = dict(snapshot["meta"])
                    assert meta.pop("_ai_editor_publish_operation_id")
                    return {**snapshot, "meta": meta}
            return snapshot

        capsys.readouterr()
        with monkeypatch.context() as readback_fault:
            readback_fault.setattr(client_type, "get_post", first_publish_readback_without_operation)
            assert run_cli(cli_args) == 0
        assert published_readbacks == 3  # incomplete initial GET, limited recheck, final verification
        readback_events = [
            row for line in (case.root / "work" / "telemetry.jsonl").read_text().splitlines()
            if (row := json.loads(line)).get("event") == "publish_readback" and row.get("post_id") == post_id
        ]
        assert [(row["attempt"], row["outcome"]) for row in readback_events] == [
            (1, "operation_id_missing"), (2, "matched"),
        ]
        first_window = json.loads(capsys.readouterr().out)
        assert first_window["published_new"] == 1
        assert first_window["published_reconciled"] == 0
        assert [row["post_id"] for row in first_window["posts"]] == [post_id]
        assert post_id in first_window["ready_post_ids"]
        positive_after = case.client.get_post(post_id)
        assert positive_after["status"] == "publish"
        assert positive_after["meta"]["_hermes_state"] == "published"
        assert positive_after["meta"]["_hermes_work_state"] == ""
        assert not (case.root / "work" / "v2-publication-uncertain" / f"{post_id}.json").exists()
        assert positive_after["meta"]["_hermes_ready_hash"] == post["meta"]["_hermes_ready_hash"]
        assert positive_after["meta"]["_hermes_ready_manifest"] == post["meta"]["_hermes_ready_manifest"]
        assert positive_after["meta"]["_ai_editor_published_at"]
        operation_id = positive_after["meta"]["_ai_editor_publish_operation_id"]
        assert isinstance(operation_id, str) and len(operation_id) == 32
        assert positive_after["content"]["raw"] == raw
        assert positive_after["featured_media"] == post["featured_media"]
        positive_writes = writes_for(post_id)
        assert len(positive_writes) == len(prior_writes[post_id]) + 1
        assert positive_writes[:-1] == prior_writes[post_id]
        assert positive_writes[-1]["requested_status"] == "publish"
        assert all(writes_for(fixture_id) == prior_writes[fixture_id] for fixture_id in negative_before)

        assert run_cli(cli_args) == 0
        second_window = json.loads(capsys.readouterr().out)
        assert second_window["published"] == 0
        assert writes_for(post_id) == positive_writes
        assert all(writes_for(fixture_id) == prior_writes[fixture_id] for fixture_id in negative_before)
        for fixture_id, fixture_before in negative_before.items():
            readback = case.client.get_post(fixture_id)
            for key in ("status", "content", "featured_media", "meta"):
                assert readback[key] == fixture_before[key], (fixture_id, key)
        replay_readback = case.client.get_post(post_id)
        assert replay_readback["status"] == "publish"
        assert replay_readback["meta"]["_ai_editor_publish_operation_id"] == operation_id
        case.observations.append({
            "scenario": "credit_only_media_ready",
            "post_id": post_id,
            "manifest_candidates": len(manifest_row["candidates"]),
            "assembled_plan": len(plan),
            "accepted": len([item for item in media_results if item.get("status") == "accepted"]),
            "uploads": upload_count,
            "inline_readback": raw.count("<img"),
            "generic_jpeg_fixture_count": len(fixture_urls),
            "vision_normalized_webp_hashes": sorted(set(source.vision_pixel_hashes)),
            "vision_fixture_confidence": 0.60,
            "featured_enforced_readback": bool(attachment_requests),
            "featured_media_id": int(post["featured_media"]),
            "media_ids": sorted(int(item["media_id"]) for item in media_results),
            "ready_state": _snapshot(post)["ready_state"],
            "source_page_verified": False,
            "rights_verified": False,
            "second_apply": second_batch["posts"][1]["status"],
            "deferred_sibling_id": retry_id,
            "deferred_sibling_not_before": deferred["not_before"],
            "deferred_sibling_post_mutations": len(post_mutations(retry_id)),
            "same_batch_ready_reads_back_unchanged": True,
            "first_cycle_state": partial_readback["meta"]["_hermes_state"],
            "first_cycle_inline_missing": cover_pass["partial"]["missing"],
            "first_cycle_cover_id": retained["media_id"],
            "retained_cover_sha256": retained["sha256"],
            "retained_cover_source_fetches": enforced_requests.count(cover_source),
            "retained_cover_rechecked": attachment_requests.count(retained_url) > first_cover_readbacks,
            "resume_requested_replacement_cover": resume_request["featured_required"],
            "publisher_empty_work_state": post["meta"]["_hermes_work_state"],
            "publisher_readback": positive_after["status"],
            "publisher_cli_first_window_new": first_window["published_new"],
            "publisher_cli_second_window_published": second_window["published"],
            "publisher_operation_readback_confirmed": True,
            "publisher_missing_operation_readback_recovered": True,
            "publisher_first_window_writes": len(positive_writes) - len(prior_writes[post_id]),
            "publisher_second_window_writes": 0,
            "publisher_negative_fixture_ids": sorted(negative_before),
            "publisher_negative_fixtures_stayed_pending": True,
            "publisher_negative_fixture_writes": 0,
        })


def test_automatic_media_pipeline_retries_without_partial_apply(wordpress_e2e_case, monkeypatch):
    import unicornio_editor.media.search as search

    case = wordpress_e2e_case
    with ControlledSource() as source:
        source.unavailable_images.update(source.images)
        source_url = f"{source.base_url}/article"
        editorial = _automatic_pipeline_editorial()
        post_id = _prepare_automatic_pipeline_case(case, "media_pipeline_retry", source_url, editorial)
        before = _snapshot(case.client.get_post(post_id))

        def controlled_empty_search(queries, **_kwargs):
            return [
                {
                    "query": query,
                    "completion_reason": "SEARCH_INCOMPLETE",
                    "candidates": [],
                    "engine_reports": {"controlled": {"failure_kind": "no_results_legitimate"}},
                }
                for query in queries
            ]

        monkeypatch.setattr(search, "search_web_images_batch", controlled_empty_search)
        result = run_v2(
            case.client,
            _automatic_pipeline_config(case, source, post_id),
            case.root,
            post_id=post_id,
            limit=1,
        )

        assert result["details"], result
        assert result["details"][0]["outcome"] == "retry", result
        after_post = case.client.get_post(post_id)
        after = _snapshot(after_post)
        assert after["ready_state"] != "ready"
        assert after["status"] == "pending"
        assert after["featured_media"] == before["featured_media"] == 0
        assert after["content_sha256"] == before["content_sha256"]


def test_v1_safe_migration_reaches_ready_and_repeated_apply_is_noop(wordpress_e2e_case, monkeypatch):
    """V2 untouched -> V1 bridge -> full batch media chain -> READY/idempotent."""

    monkeypatch.setattr(
        "unicornio_editor.workflow.find_game_trailer_with_status",
        lambda *args, **kwargs: (None, "official_not_found"),
    )
    case = wordpress_e2e_case
    post_id = case.post_id("v1_restoration")
    with ControlledSource() as source:
        source_url = f"{source.base_url}/article"
        editorial = _automatic_pipeline_editorial()
        case.client.update_post(
            post_id,
            {
                "title": editorial["seo"]["title"],
                "content": {"raw": editorial["cleaned_html"]},
                "meta": {"_hermes_work_state": json.dumps(WorkState().to_dict(), separators=(",", ":"))},
            },
        )
        migration = migrate_safe_v2_to_v1(case.client, case.root, post_ids=[post_id], apply=True)
        assert migration["migrated"] == 1, migration

        config = _automatic_pipeline_config(case, source, post_id)
        prepared = prepare_batch(
            case.client, config, case.root, [post_id], batch_id="batch-v1-restoration-e2e"
        )
        assert prepared["prepared"] == 1, prepared

        # The discovery provider is controlled, but the real V1 resolver,
        # provenance gates and manifest writer are exercised below.
        discovered = discover_article_source_candidates(
            source_url,
            subject="Hollow Knight Silksong",
            limit=8,
            stats={},
            url_policy="off",
            root=case.root,
        )

        def controlled_search(queries, **kwargs):
            accept = kwargs.get("accept")
            rows = []
            for query in queries:
                candidates = [dict(candidate) for candidate in discovered]
                if accept is not None:
                    accept(candidates, query)
                rows.append({
                    "query": query,
                    "candidates": candidates,
                    "completion_reason": "EXHAUSTED_VERIFIED",
                    "engine_reports": {},
                })
            return rows

        monkeypatch.setattr(
            "unicornio_editor.media.search.search_web_images_batch", controlled_search
        )
        media_input = {
            "schema_version": 1,
            "batch_id": prepared["batch_id"],
            "posts": [{
                "post_id": post_id,
                "subject": "Hollow Knight Silksong",
                "needed": 3,
                "query": "Hollow Knight Silksong gameplay",
                "article_title": editorial["seo"]["title"],
                "limit": 8,
                "engine": "duckduckgo",
                "size": "xga",
                "ratio": "w",
            }],
        }
        resolved = _resolve_media_batch(case.client, config, case.root, media_input)
        assert resolved["posts"][0]["candidates"], resolved

        editorial_output = case.root / "work" / "batches" / prepared["batch_id"] / "editorial.output.json"
        model_editorial = {**editorial, "cleaned_html": None}
        editorial_output.write_text(json.dumps({
            "schema_version": 1,
            "batch_id": prepared["batch_id"],
            "results": [{"post_id": post_id, "status": "ok", "editorial": model_editorial}],
        }), encoding="utf-8")
        batch = load_editorial_batch(editorial_output)
        batch = resolve_batch_editorial_defaults(case.client, batch)
        assert batch["items"][0]["editorial"]["cleaned_html"]
        batch, assembly = merge_media_manifest_into_editorial(
            batch,
            case.root / "work" / "batches" / prepared["batch_id"] / "media.manifest.json",
        )
        assert assembly["assembled"] == 1, assembly
        assert len(batch["items"][0]["editorial"]["media_plan"]) == 3

        upload_count = 0
        original_upload = case.client.upload_media

        def counted_upload(*args, **kwargs):
            nonlocal upload_count
            upload_count += 1
            return original_upload(*args, **kwargs)

        monkeypatch.setattr(case.client, "upload_media", counted_upload)
        first_batch = _apply_editorial_batch(
            case.client, config, case.root, batch, dry_run=False, compact=False
        )
        first = first_batch["posts"][0]
        first_calls = len(source.operations)
        first_uploads = upload_count
        after_first = case.client.get_post(post_id)
        assert first["status"] == "ready", first
        assert (after_first.get("meta") or {}).get("_hermes_state") == "ready"
        assert int(after_first.get("featured_media") or 0) > 0
        assert "wp-content/uploads" in str((after_first.get("content") or {}).get("raw") or "")

        second_batch = _apply_editorial_batch(
            case.client, config, case.root, batch, dry_run=False, compact=False
        )
        second = second_batch["posts"][0]
        assert second["status"] == "noop", second
        assert len(source.operations) == first_calls
        assert upload_count == first_uploads
        case.observations.append({
            "scenario": "v1_restoration",
            "post_id": post_id,
            "migration": migration,
            "first": {"status": first.get("status"), "uploads": first_uploads, "vision_calls": first_calls},
            "second": {"status": second.get("status"), "uploads": upload_count, "vision_calls": len(source.operations)},
            "ready": True,
            "featured_media": int(after_first.get("featured_media") or 0),
            "html_has_uploaded_media": True,
        })


def test_controlled_source_acquisition_composes_checklists_and_commits_ready_media(wordpress_e2e_case):
    from unicornio_editor.media.registry import record_v2_observation

    case = wordpress_e2e_case
    post_id = case.post_id("media_ready")
    with ControlledSource() as source:
        source_url = f"{source.base_url}/article"
        before_setup = _snapshot(case.client.get_post(post_id))
        case.client.update_post(post_id, {"meta": {"original_link": source_url}})
        post = case.client.get_post(post_id)
        assert post["meta"]["original_link"] == source_url
        before_acquisition = _snapshot(post)

        config = Config(
            content_source="wordpress",
            wordpress_url=case.url,
            wordpress_api_base="/wp-json/wp/v2",
            app_user=case.user,
            app_password=case.password,
            dry_run=False,
            http_timeout=10,
            remote_url_policy="off",
            internal_links_enabled=False,
            vision_enabled=True,
            vision_api_key="e2e-local-only",
            vision_base_url=f"{source.base_url}/v1",
            vision_model="controlled-e2e-pixel-provider",
            vision_mode="all",
            visual_comparison_max_calls=12,
            visual_comparison_min_confidence=0.85,
            max_source_retries=0,
        )
        root = case.root
        source_stats: dict[str, Any] = {}
        candidates = discover_article_source_candidates(
            source_url,
            subject="Hollow Knight Silksong",
            limit=8,
            stats=source_stats,
            url_policy="off",
            root=root,
        )
        assert len(candidates) == 3, source_stats
        assert all(item.get("source_verified") is True for item in candidates)
        by_name = {str(item["direct_image_url"]).rsplit("/", 1)[-1]: item for item in candidates}
        assert set(by_name) == set(source.images)

        title = "Hollow Knight Silksong: imagens mostram o mundo de Pharloom"
        paragraphs = [
            "Hollow Knight Silksong leva a exploração para Pharloom, um reino construído em torno de novas criaturas, caminhos verticais e combates mais ágeis.",
            "A continuação mantém a leitura cuidadosa dos cenários, mas troca o ritmo da jornada e apresenta ferramentas que mudam a forma de enfrentar cada área.",
            "As imagens da fonte mostram ambientes distintos. A primeira destaca a direção de arte, enquanto as capturas seguintes registram momentos diferentes da exploração.",
            "Esse contraste ajuda a entender a variedade visual sem confundir ilustração promocional com captura de gameplay ou repetir o mesmo quadro em tamanhos diferentes.",
            "A página de origem identifica tecnicamente cada arquivo e permite comparar os bytes baixados com os recursos nela listados.",
            "Com a evidência técnica preservada, o artigo pode apresentar a arte principal e duas capturas próprias, mantendo a ligação direta para a fonte consultada.",
        ]
        body = "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
        featured = {
            **by_name["hollow-knight-silksong-key-art.png"],
            "paragraph_index": 0,
            "is_featured": True,
            "role": "featured",
            "search_query": "Hollow Knight Silksong key art",
        }
        inline_one = {
            **by_name["hollow-knight-silksong-screenshot-one.png"],
            "paragraph_index": 0,
            "is_featured": False,
            "role": "inline",
            "search_query": "Hollow Knight Silksong gameplay screenshot",
        }
        inline_two = {
            **by_name["hollow-knight-silksong-screenshot-two.png"],
            "paragraph_index": 3,
            "is_featured": False,
            "role": "inline",
            "search_query": "Hollow Knight Silksong gameplay screenshot",
        }
        editorial: dict[str, Any] = {
            "site_relevance": {
                "decision": "process", "confidence": 0.99,
                "reason": "controlled E2E source identifies the cited game",
                "matched_topics": ["games"],
            },
            "cleaned_html": body,
            "seo": {
                "title": title,
                "meta_description": "Imagens de Hollow Knight Silksong apresentam Pharloom, a direção de arte e diferentes momentos de exploração com crédito e fonte verificados.",
                "focus_keyword": "Hollow Knight Silksong",
            },
            "media_plan": [featured, inline_one, inline_two],
            "needs_trailer": False,
            "trailer_url": None,
            "game_name": "Hollow Knight Silksong",
            "trailer_unavailable": True,
            "trailer_search_evidence": {
                "query": "Hollow Knight Silksong trailer",
                "provider": "youtube",
                "searched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "result": "official_not_found",
            },
        }
        preflight = validate_media_plan(
            case.client, editorial, config=config, root=root,
            post_title=title, post_id=post_id,
        )
        assert preflight["valid"] == 3, preflight
        assert preflight["rejected"] == [], preflight
        media_results, featured_id, featured_credit = _execute_media_plan(
            editorial, config, case.client, root,
            preflight=preflight, post_id=post_id, post_title=title,
        )
        accepted = [item for item in media_results if item.get("status") == "accepted"]
        assert len(accepted) == 3, media_results
        assert featured_id is not None
        featured_result = next(item for item in accepted if item.get("featured"))
        inline_results = [item for item in accepted if not item.get("featured")]
        assert len(inline_results) == 2
        expected_source_credit = "Crédito da imagem: 127.0.0.1."
        assert featured_credit == expected_source_credit
        assert all(item["credit_text"] == expected_source_credit for item in accepted)
        for result in accepted:
            attachment = case.client.get_media(int(result["media_id"]))
            details = attachment.get("media_details") or {}
            assert str(attachment.get("source_url") or "").endswith(".webp")
            assert expected_source_credit in str(
                ((attachment.get("caption") or {}).get("rendered") or "")
            )
            assert details.get("width", 0) >= 1 and details.get("height", 0) >= 1
            result["media_url"] = str(attachment["source_url"])
            result["width"] = int(details["width"])
            result["height"] = int(details["height"])
        assert (featured_result["width"], featured_result["height"]) == (1280, 720)
        assert all(
            item.get("visual_verification", {}).get("decision") in {"INITIAL", "DIFFERENT"}
            for item in accepted
        )

        inline_plan = [
            {
                "paragraph_index": item["paragraph_index"],
                "media_url": item["media_url"],
                "alt_text": item["alt_text"],
                "credit_text": item["credit_text"],
                "width": item["width"],
                "height": item["height"],
            }
            for item in inline_results
        ]
        body_with_images = insert_media(body, inline_plan)
        assert body_with_images.count(expected_source_credit) == 2
        schema_media_fields = {
            "paragraph_index", "source_page_url", "direct_image_url", "credit_text", "alt_text",
            "is_featured", "media_library_id", "subject", "search_query",
            "phash", "evidence_score", "evidence_verdict", "candidate_id",
            "decision_id", "decision",
        }
        editorial_with_media = {
            **editorial,
            "cleaned_html": body_with_images,
            "media_plan": [
                {key: value for key, value in item.items() if key in schema_media_fields}
                for item in editorial["media_plan"]
            ],
        }
        _persist_audited_trailer_absence(root, editorial_with_media)
        content, _trailer, _trailer_status = compose_final_content(
            editorial_with_media, config, source_url, root=root,
        )
        if featured_credit:
            from unicornio_editor.workflow import append_featured_credit

            content = append_featured_credit(content, featured_credit)

        featured_state = FeaturedProgress(
            status=FeaturedStatus.VALID,
            media_id=int(featured_result["media_id"]),
            media_url=str(featured_result["media_url"]),
            sha256=str(featured_result["sha256"]),
            phash=str(featured_result["phash"]),
            visual_group_id=str(featured_result["visual_group_id"]),
            visual_verification=dict(featured_result["visual_verification"]),
            alt_text=str(featured_result["alt_text"]),
            credit_text=str(featured_result["credit_text"]),
            width=int(featured_result["width"]),
            height=int(featured_result["height"]),
        )
        inline_state = tuple(
            InlineMedia(
                media_id=int(item["media_id"]),
                media_url=str(item["media_url"]),
                slot=int(item["paragraph_index"]),
                alt_text=str(item["alt_text"]),
                credit_text=str(item["credit_text"]),
                subject=str(item.get("subject") or "Hollow Knight Silksong"),
                width=int(item["width"]),
                height=int(item["height"]),
                phash=str(item["phash"]),
                sha256=str(item["sha256"]),
                visual_group_id=str(item["visual_group_id"]),
                visual_verification=dict(item["visual_verification"]),
            )
            for item in inline_results
        )
        media_progress = MediaProgress(required=2, inline=inline_state, featured=featured_state)
        media_accounting = media_progress.visual_accounting
        assert media_accounting.valid_distinct_inline_count == 2, media_accounting
        assert media_accounting.unverified_count == 0, media_accounting

        backup = root / "backups" / str(post_id) / "e2e-snapshot.json"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text(json.dumps(before_acquisition), encoding="utf-8")
        current = case.client.get_post(post_id)
        checklist = run_pre_publish_checklist(
            post={**current, "featured_media": int(featured_id)},
            editorial=editorial_with_media,
            content=content,
            backup_path=backup,
            config=config,
            client=case.client,
            media_context=media_progress.to_dict(),
        )
        failed_checklist_items = [
            item for item in checklist["items"] if item.get("status") != "pass"
        ]
        assert checklist["all_passed"], json.dumps(failed_checklist_items, ensure_ascii=False)
        assert checklist["media_decision"]["accepted"] == 2

        # Imported figures remain sanitized/preserved by the HTML cleaner, but
        # a relevant external WebP is not an accepted WordPress attachment and
        # therefore cannot count as verified V2 media or pass the write gate.
        from unicornio_editor.html_cleaner import clean_html

        imported_figure = clean_html(
            f'<figure><img src="{source.base_url}/images/imported-hotlink.webp" '
            'width="1600" height="900" alt="Hollow Knight Silksong gameplay scene" />'
            "<figcaption>Legenda editorial opcional.</figcaption></figure>"
        )
        assert "imported-hotlink.webp" in imported_figure
        hotlink_content = content + imported_figure
        hotlink_editorial = {
            **editorial_with_media,
            "cleaned_html": str(editorial_with_media["cleaned_html"]) + imported_figure,
        }
        hotlink_checklist = run_pre_publish_checklist(
            post={**current, "featured_media": int(featured_id)},
            editorial=hotlink_editorial,
            content=hotlink_content,
            backup_path=backup,
            config=config,
            client=case.client,
            media_context=media_progress.to_dict(),
        )
        hotlink_gate = next(
            item for item in hotlink_checklist["items"]
            if item["name"] == "imagens_attachment_verificado"
        )
        assert hotlink_gate["status"] == "fail", hotlink_gate
        assert hotlink_gate["blocker"] == "media_origin"
        assert hotlink_checklist["all_passed"] is False

        run_id = f"wp-e2e-media-ready-{post_id}"
        work_state = WorkState(
            state=LifecycleState.READY,
            phase=Phase.VALIDATE,
            relevance_approved=True,
            media=media_progress,
        )
        candidate = {
            "_v2_run_id": run_id,
            "title": title,
            "content": content,
            "featured_media": int(featured_id),
            "seo": dict(editorial["seo"]),
            "editorial": editorial_with_media,
            "media": media_progress.to_dict(),
        }
        candidate["editorial_hash"] = editorial_fingerprint(candidate["editorial"])
        candidate_path = root / "backups" / str(post_id) / "editorial.candidate.json"
        candidate_path.parent.mkdir(parents=True, exist_ok=True)
        candidate_path.write_text(json.dumps(candidate, ensure_ascii=False), encoding="utf-8")
        candidate_hash = hashlib.sha256(content.encode()).hexdigest()
        (candidate_path.with_name("editorial.validation.json")).write_text(
            json.dumps({
                "_v2_run_id": run_id,
                "candidate_run_id": run_id,
                "candidate_hash": candidate_hash,
                "editorial_hash": candidate["editorial_hash"]
                if candidate.get("editorial_hash")
                else editorial_fingerprint(candidate["editorial"]),
                "passed": True,
                "failures": [],
                "checklist": checklist,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        writer_result = WordPressWriterV2(case.client, root).commit(
            post_id,
            {
                "post": current,
                "v2_run_id": run_id,
                "v2_cycle_id": "e2e-media-ready-cycle",
                "v2_cycle_round": 1,
                "v2_authorization_id": "e2e-media-ready-authorization",
                "original_link": source_url,
            },
            work_state,
            Outcome.ready(),
        )
        assert writer_result["readback"] is True, writer_result
        assert writer_result["media_readback"] is True, writer_result
        assert writer_result["media_application_status"] == "confirmed", writer_result
        after_post = case.client.get_post(post_id)
        after = _snapshot(after_post)
        assert after["status"] == "pending"
        assert after["ready_state"] == "ready"
        assert after["featured_media"] == int(featured_id)
        for item in inline_state:
            assert item.media_url in str((after_post.get("content") or {}).get("raw") or "")

        record_v2_observation(
            root,
            post_id=post_id,
            run_id=run_id,
            state=work_state,
            phase="validate",
            outcome="ready",
            operation_status="completed",
            write_started=True,
            readback_confirmed=True,
        )
        audit = case._control(f"/wp-json/unicornio-e2e/v1/audit?post_id={post_id}")
        case.observations.append({
            "scenario": "media_to_ready",
            "post_id": post_id,
            "run_id": run_id,
            "before": before_setup,
            "before_acquisition": before_acquisition,
            "after": after,
            "source": {
                "status": source_stats.get("source_status"),
                "candidate_count": len(candidates),
                "source_verified_count": sum(bool(item.get("source_verified")) for item in candidates),
                "evidence_scores": [int(item.get("evidence_score") or 0) for item in candidates],
            },
            "acquisition": {
                "accepted": len(accepted),
                "featured_media_id": int(featured_id),
                "inline_media_ids": [int(item.media_id) for item in inline_state],
                "webp_dimensions": [[int(item["width"]), int(item["height"])] for item in accepted],
                "visual_decisions": [item.get("visual_verification", {}).get("decision") for item in accepted],
                "controlled_vision_operations": list(source.operations),
            },
            "checklist": {
                "all_passed": bool(checklist["all_passed"]),
                "passed": checklist["passed"],
                "failed": checklist["failed"],
                "media_decision": checklist["media_decision"],
                "imported_external_webp": {
                    "cleaner_preserved_figure": "imported-hotlink.webp" in imported_figure,
                    "attachment_gate_status": hotlink_gate["status"],
                    "blocker": hotlink_gate.get("blocker"),
                },
            },
            "writer_result": writer_result,
            "journal": case._journal_summary(post_id),
            "registry_v5": case._registry_summary(run_id),
            "rest_events": audit.get("events", []),
        })


def test_rejected_media_candidate_is_replaced_before_ready_readback(wordpress_e2e_case, monkeypatch):
    import unicornio_editor.cli as cli
    import unicornio_editor.pipeline_v2.runtime as runtime
    from unicornio_editor.media.evidence_attestation import attest_deterministic_media
    from unicornio_editor.pipeline_v2.runtime import ProductionMediaResolver

    case = wordpress_e2e_case
    post_id = case.post_id("media_replacement")
    title = "Hollow Knight Silksong: o mundo de Pharloom em novas imagens"
    subject = "Hollow Knight Silksong"
    run_id = f"wp-e2e-media-replacement-{post_id}"
    with ControlledSource() as source:
        third_name = "hollow-knight-silksong-screenshot-three.png"
        source.images[third_name] = _artwork(5)
        source_url = f"{source.base_url}/article"
        before = _snapshot(case.client.get_post(post_id))
        case.client.update_post(post_id, {"title": title})
        post = case.client.get_post(post_id)

        config = Config(
            content_source="wordpress",
            wordpress_url=case.url,
            wordpress_api_base="/wp-json/wp/v2",
            app_user=case.user,
            app_password=case.password,
            dry_run=False,
            http_timeout=10,
            remote_url_policy="off",
            internal_links_enabled=False,
            vision_enabled=True,
            vision_api_key="e2e-local-only",
            vision_base_url=f"{source.base_url}/v1",
            vision_model="controlled-e2e-pixel-provider",
            vision_mode="all",
            visual_comparison_max_calls=12,
            visual_comparison_min_confidence=0.85,
            max_source_retries=0,
        )
        source_stats: dict[str, Any] = {}
        discovered = discover_article_source_candidates(
            source_url,
            subject=subject,
            limit=8,
            stats=source_stats,
            url_policy="off",
            root=case.root,
        )
        by_name = {
            str(item["direct_image_url"]).rsplit("/", 1)[-1]: item
            for item in discovered
        }
        assert third_name in by_name, source_stats

        body = "".join(
            f"<p>{paragraph}</p>"
            for paragraph in (
                "Hollow Knight Silksong leva a exploração para Pharloom, um reino de caminhos verticais, criaturas novas e combates mais ágeis.",
                "A jornada mantém a leitura cuidadosa dos cenários, mas muda o ritmo e apresenta ferramentas que alteram a forma de enfrentar cada área.",
                "As capturas mostram momentos diferentes da exploração e ajudam a distinguir a direção de arte de uma cena real de gameplay.",
                "A página de origem identifica os arquivos consultados e permite confirmar que cada imagem pertence ao assunto do artigo.",
                "Com duas capturas distintas, o leitor compara ambientes e entende como a aventura apresenta Pharloom sem repetir o mesmo quadro.",
                "A composição preserva a origem técnica, o crédito do site e a identidade visual de cada arquivo aceito.",
            )
        )
        editorial = {
            "site_relevance": {
                "decision": "process",
                "confidence": 0.99,
                "reason": "controlled source describes the game",
                "matched_topics": ["games"],
            },
            "cleaned_html": body,
            "seo": {
                "title": title,
                "meta_description": "Imagens de Hollow Knight Silksong apresentam Pharloom, a direção de arte e diferentes momentos de exploração com crédito e fonte verificados.",
                "focus_keyword": subject,
            },
            "game_name": subject,
            "needs_trailer": False,
            "trailer_url": None,
            "trailer_unavailable": True,
            "trailer_search_evidence": {
                "query": "Hollow Knight Silksong trailer",
                "provider": "youtube",
                "searched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "result": "official_not_found",
            },
        }
        _persist_audited_trailer_absence(case.root, editorial)

        featured_item = {
            **by_name["hollow-knight-silksong-key-art.png"],
            "paragraph_index": 0,
            "is_featured": True,
            "role": "featured",
            "search_query": f"{subject} key art",
        }
        featured_plan = {**editorial, "media_plan": [featured_item]}
        featured_preflight = validate_media_plan(
            case.client,
            featured_plan,
            config=config,
            root=case.root,
            post_title=title,
            post_id=post_id,
        )
        assert featured_preflight["valid"] == 1, featured_preflight
        featured_results, featured_id, featured_credit = _execute_media_plan(
            featured_plan,
            config,
            case.client,
            case.root,
            preflight=featured_preflight,
            post_id=post_id,
            post_title=title,
        )
        featured_result = next(
            item for item in featured_results if item.get("status") == "accepted"
        )
        assert featured_id == featured_result["media_id"]
        featured_attachment = case.client.get_media(int(featured_id))
        featured_progress = FeaturedProgress(
            status=FeaturedStatus.VALID,
            media_id=int(featured_id),
            media_url=str(featured_attachment["source_url"]),
            sha256=str(featured_result["sha256"]),
            phash=str(featured_result["phash"]),
            visual_group_id=str(featured_result["visual_group_id"]),
            visual_verification=dict(featured_result["visual_verification"]),
            alt_text=str(featured_result["alt_text"]),
            credit_text=str(featured_result["credit_text"]),
            width=int(featured_result["width"]),
            height=int(featured_result["height"]),
        )

        # Discovery evidence is positive, but the first CDN fetch fails at
        # application time. The resolver must preserve that transient result
        # and continue through the bounded replacement candidates.
        failed_name = "hollow-knight-silksong-screenshot-two.png"
        source.unavailable_images.add(failed_name)
        candidate_rows = []
        for candidate_id, name in (
            ("first-transient-failure", failed_name),
            ("replacement-one", "hollow-knight-silksong-screenshot-one.png"),
            ("replacement-two", third_name),
        ):
            row = dict(by_name[name])
            row.update({
                "candidate_id": candidate_id,
                "engine": "bing",
                "query": f"{subject} gameplay screenshot",
                "subject": subject,
                "usable": True,
                "valid": True,
                "source_verified": True,
                "source_comparison_proved": True,
                "alt_text": f"Hollow Knight Silksong gameplay screenshot {candidate_id}",
                "evidence": {
                    "verdict": "deterministic_match",
                    "score": 9,
                    "local_score": 6,
                    "subject": subject,
                    "matched": ["filename", "page_title", "alt_original"],
                    "evidence": {
                        "filename": name,
                        "page_title": "Hollow Knight Silksong screenshots",
                        "alt_original": "Hollow Knight Silksong gameplay screenshot",
                        "page_url": source_url,
                    },
                },
            })
            row["source_evidence_attestation"] = attest_deterministic_media({
                **row,
                "role": "inline",
                "is_featured": False,
            })
            candidate_rows.append(row)

        resolution_requests: list[dict[str, Any]] = []

        def controlled_resolution(_client, _config, _root, batch, **_kwargs):
            request = dict(batch["posts"][0])
            resolution_requests.append(request)
            assert request["replacement_reserve"] == 2
            assert request["limit"] >= request["needed"] + 2
            return {"posts": [{
                "reuse": [],
                "audit_candidates": [dict(row) for row in candidate_rows],
                "search": {
                    "completed": False,
                    "completion_reason": "SEARCH_INCOMPLETE",
                    "queries_attempted": 1,
                    "queries_planned": 1,
                    "queries_completed": 0,
                    "engines_attempted": ["bing"],
                    "candidates_seen": len(candidate_rows),
                },
            }]}

        monkeypatch.setattr(cli, "_resolve_media_batch", controlled_resolution)
        monkeypatch.setattr(runtime, "post_subjects", lambda **_kwargs: [{"subject": subject}])
        monkeypatch.setattr(runtime, "editorial_subjects", lambda **_kwargs: [])
        monkeypatch.setattr(runtime, "required_image_count", lambda *_args, **_kwargs: 2)
        real_execute = runtime._execute_media_plan
        execution_results: list[dict[str, Any]] = []

        def observe_execution(editorial_value, *args, **kwargs):
            results = real_execute(editorial_value, *args, **kwargs)
            execution_results.append({
                "candidate_id": (editorial_value.get("media_plan") or [{}])[0].get("candidate_id"),
                "statuses": [str(item.get("status") or "") for item in results[0]],
                "media_ids": [int(item["media_id"]) for item in results[0] if item.get("media_id")],
            })
            return results

        monkeypatch.setattr(runtime, "_execute_media_plan", observe_execution)
        previous = MediaProgress(required=2, featured=featured_progress)
        state = WorkState(
            state=LifecycleState.PENDING,
            phase=Phase.MEDIA,
            relevance_approved=True,
            media=previous,
        )
        media = ProductionMediaResolver(case.client, config, case.root)(
            {
                "post_id": post_id,
                "title": title,
                "post": post,
                "original_link": "",
                "v2_run_id": run_id,
            },
            state,
            editorial,
            previous,
        )

        assert [row["candidate_id"] for row in execution_results] == [
            "first-transient-failure", "replacement-one", "replacement-two",
        ]
        assert [row["statuses"] for row in execution_results] == [
            ["error"], ["accepted"], ["accepted"],
        ]
        assert len(resolution_requests) == 1, (
            f"search_calls={len(resolution_requests)}; executions={execution_results}; "
            f"inline_count={len(media.inline)}; search={media.search.to_dict()}"
        )
        assert len(media.inline) == 2, media.to_dict()
        accepted_media_ids = [
            media_id for row in execution_results[1:] for media_id in row["media_ids"]
        ]
        assert {item.media_id for item in media.inline} == set(accepted_media_ids)
        assert media.valid_distinct_inline_count == 2, media.to_dict()
        assert media.search.completed is False
        assert media.search.completion_reason == "SEARCH_INCOMPLETE"

        from unicornio_editor.media.registry import connect as connect_registry

        with connect_registry(case.root) as db:
            decisions = db.execute(
                "SELECT candidate_id, disposition, reason_code FROM media_decisions "
                "WHERE post_id=? AND run_id=? AND candidate_id != '' ORDER BY decision_id",
                (post_id, run_id),
            ).fetchall()
        decision_map = {str(row[0]): (str(row[1]), str(row[2])) for row in decisions}
        assert decision_map["first-transient-failure"] == (
            "defer_retry", "candidate_asset_unavailable",
        )
        assert decision_map["replacement-one"] == ("accepted", "candidate_accepted")
        assert decision_map["replacement-two"] == ("accepted", "candidate_accepted")

        inline_plan = [{
            "paragraph_index": item.slot,
            "media_url": item.media_url,
            "alt_text": item.alt_text,
            "credit_text": item.credit_text,
            "width": item.width,
            "height": item.height,
        } for item in media.inline]
        body_with_images = insert_media(body, inline_plan)
        schema_media_fields = {
            "paragraph_index", "source_page_url", "direct_image_url", "credit_text", "alt_text",
            "is_featured", "media_library_id", "subject", "search_query",
            "phash", "evidence_score", "evidence_verdict", "candidate_id",
            "decision_id", "decision",
        }
        editorial_with_media = {
            **editorial,
            "cleaned_html": body_with_images,
            "media_plan": [
                {key: value for key, value in {
                    **candidate,
                    "paragraph_index": inline_plan[index]["paragraph_index"],
                    "is_featured": False,
                    "role": "inline",
                }.items() if key in schema_media_fields}
                for index, candidate in enumerate(candidate_rows[1:])
            ],
        }
        _persist_audited_trailer_absence(case.root, editorial_with_media)
        content, _trailer, _trailer_status = compose_final_content(
            editorial_with_media, config, None, root=case.root,
        )
        if featured_credit:
            from unicornio_editor.workflow import append_featured_credit

            content = append_featured_credit(content, featured_credit)
        backup_path = case.root / "backups" / str(post_id) / "e2e-snapshot.json"
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_text(json.dumps(before), encoding="utf-8")
        checklist = run_pre_publish_checklist(
            post={**post, "featured_media": int(featured_id)},
            editorial=editorial_with_media,
            content=content,
            backup_path=backup_path,
            config=config,
            client=case.client,
            media_context=media.to_dict(),
        )
        failed_checklist_items = [
            item for item in checklist["items"] if item.get("status") != "pass"
        ]
        assert checklist["all_passed"], json.dumps(failed_checklist_items, ensure_ascii=False)
        assert checklist["media_decision"]["accepted"] == 2

        ready_state = WorkState(
            state=LifecycleState.READY,
            phase=Phase.VALIDATE,
            relevance_approved=True,
            media=media,
        )
        candidate = {
            "_v2_run_id": run_id,
            "title": title,
            "content": content,
            "featured_media": int(featured_id),
            "seo": dict(editorial["seo"]),
            "editorial": editorial_with_media,
            "media": media.to_dict(),
        }
        candidate["editorial_hash"] = editorial_fingerprint(candidate["editorial"])
        candidate_path = case.root / "backups" / str(post_id) / "editorial.candidate.json"
        candidate_path.parent.mkdir(parents=True, exist_ok=True)
        candidate_path.write_text(json.dumps(candidate, ensure_ascii=False), encoding="utf-8")
        candidate_hash = hashlib.sha256(content.encode()).hexdigest()
        candidate_path.with_name("editorial.validation.json").write_text(
            json.dumps({
                "_v2_run_id": run_id,
                "candidate_run_id": run_id,
                "candidate_hash": candidate_hash,
                "editorial_hash": candidate["editorial_hash"]
                if candidate.get("editorial_hash")
                else editorial_fingerprint(candidate["editorial"]),
                "passed": True,
                "failures": [],
                "checklist": checklist,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        writer_result = WordPressWriterV2(case.client, case.root).commit(
            post_id,
            {
                "post": post,
                "v2_run_id": run_id,
                "v2_cycle_id": "e2e-media-replacement-cycle",
                "v2_cycle_round": 1,
                "v2_authorization_id": "e2e-media-replacement-authorization",
                "original_link": "",
            },
            ready_state,
            Outcome.ready(),
        )
        assert writer_result["readback"] is True, writer_result
        assert writer_result["media_readback"] is True, writer_result
        assert writer_result["media_application_status"] == "confirmed", writer_result
        after_post = case.client.get_post(post_id)
        after = _snapshot(after_post)
        assert after["status"] == "pending"
        assert after["ready_state"] == "ready"
        assert after["featured_media"] == int(featured_id)
        final_html = str((after_post.get("content") or {}).get("raw") or "")
        for item in media.inline:
            assert item.media_url in final_html

        case.observations.append({
            "scenario": "media_candidate_replacement",
            "post_id": post_id,
            "run_id": run_id,
            "before": before,
            "after": after,
            "media_search": media.search.to_dict(),
            "candidate_execution": execution_results,
            "candidate_registry_decisions": [
                {"candidate_id": row[0], "disposition": row[1], "reason_code": row[2]}
                for row in decisions
            ],
            "accepted_inline_media_ids": [item.media_id for item in media.inline],
            "checklist": {
                "all_passed": bool(checklist["all_passed"]),
                "accepted_inline": checklist["media_decision"]["accepted"],
                "failed": checklist["failed"],
            },
            "writer_result": writer_result,
            "journal": case._journal_summary(post_id),
        })


def test_v1_mixed_rework_retains_three_attachments_and_sibling_reaches_ready(wordpress_e2e_case, monkeypatch):
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix="v1_mixed_progress",
        required=4, retained_inline=3, paragraphs=36, observation="v1_mixed_media_progress",
    )


def test_v1_mixed_rework_retains_two_attachments_and_sibling_reaches_ready(wordpress_e2e_case, monkeypatch):
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix="v1_mixed_progress_four",
        required=4, retained_inline=2, paragraphs=36, observation="v1_mixed_media_progress_four",
    )


def test_v1_partial_cover_receipt_keeps_verified_legacy_inline(wordpress_e2e_case, monkeypatch):
    scenario = "v1_partial_cover_receipt_keeps_verified_legacy_inline"
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix=scenario,
        required=4, retained_inline=3, paragraphs=36, observation=scenario, cover_shadow=True,
    )


def test_v1_partial_subject_default_reuses_three_and_reaches_ready(wordpress_e2e_case, monkeypatch):
    scenario = "v1_partial_subject_default"
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix=scenario,
        required=4, retained_inline=3, paragraphs=36, observation=scenario,
        cover_shadow=True, resume_identity=True,
    )


def test_v1_media_retry_fills_one_of_four_without_reuploading_approved_media(
    wordpress_e2e_case, monkeypatch,
):
    """116451-shaped retry: the only missing slot is filled on an isolated WordPress."""
    scenario = "v1_media_retry_three_to_four"
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix=scenario,
        required=4, retained_inline=3, paragraphs=36, observation=scenario,
        supplemental_search=True,
    )


def test_v1_media_retry_recovers_after_final_candidate_failure(wordpress_e2e_case, monkeypatch):
    scenario = "v1_media_retry_after_validation"
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix=scenario,
        required=4, retained_inline=3, paragraphs=36, observation=scenario,
        supplemental_search=True, post_validation_search=True,
    )


def test_v1_stale_partial_quota_recomputes_two_of_four_and_reaches_ready(wordpress_e2e_case, monkeypatch):
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix="v1_stale_partial_quota",
        required=4, retained_inline=2, paragraphs=36, observation="v1_stale_partial_quota",
        stale_partial_quota=True,
    )


def test_v1_text_rework_with_complete_media_keeps_all_attachments(wordpress_e2e_case, monkeypatch):
    scenario = "v1_text_rework_complete_media"
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix=scenario,
        required=4, retained_inline=4, paragraphs=36, observation=scenario,
        complete_text_rework=True,
    )


def test_v1_relaxed_quota_keeps_legacy_three_of_four(wordpress_e2e_case, monkeypatch):
    scenario = "v1_relaxed_quota_3_of_4"
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix=scenario, required=2,
        retained_inline=3, paragraphs=24, observation=scenario, legacy_required=4,
    )


def test_v1_relaxed_quota_keeps_legacy_five_of_six(wordpress_e2e_case, monkeypatch):
    scenario = "v1_relaxed_quota_5_of_6"
    _v1_mixed_rework_resume(
        wordpress_e2e_case, monkeypatch, fixture_prefix=scenario, required=4,
        retained_inline=5, paragraphs=36, observation=scenario, legacy_required=6,
    )


def _v1_mixed_rework_resume(
    case, monkeypatch, *, fixture_prefix, required, retained_inline, paragraphs, observation,
    cover_shadow=False, stale_partial_quota=False, padded_revised_seo=False, resume_identity=False,
    supplemental_search=False, post_validation_search=False, complete_text_rework=False,
    legacy_required=None,
):
    """Real WP writes and readback; local deterministic image and video evidence."""
    from dataclasses import replace

    import unicornio_editor.workflow as workflow
    from unicornio_editor.media import downloader
    from unicornio_editor.media.inserter import plan_normal_media_insertions
    from unicornio_editor.media.relevance import iter_content_images

    first_id = case.post_id(f"{fixture_prefix}_first")
    sibling_id = case.post_id(f"{fixture_prefix}_sibling")
    with ControlledSource(subject_confidence=0.92) as source:
        config = replace(
            _automatic_pipeline_config(case, source, first_id, media_source_policy="credit_only"),
            visual_comparison_max_calls=32,  # sufficient for six inline assets plus the retained cover
        )
        original_transport = downloader.urlopen_remote
        source_downloads = []

        def locally_controlled_transport(request, *, mode, **kwargs):
            url = request.full_url if hasattr(request, "full_url") else str(request)
            if url.startswith(source.base_url + "/images/"):
                source_downloads.append(url)
            if url.startswith((source.base_url + "/", case.url + "/wp-content/uploads/")):
                mode = "off"  # isolated integration fixtures only
            return original_transport(request, mode=mode, **kwargs)

        monkeypatch.setattr(downloader, "urlopen_remote", locally_controlled_transport)
        monkeypatch.setattr(workflow, "find_game_trailer_with_status",
                            lambda *_args, **_kwargs: (None, "official_not_found"))
        first = _automatic_pipeline_editorial()
        sibling = _automatic_pipeline_editorial()
        _persist_audited_trailer_absence(case.root, first)
        _persist_audited_trailer_absence(case.root, sibling)
        if resume_identity:
            first["game_name"] = None
            first.pop("trailer_unavailable")
            first.pop("trailer_search_evidence")
        first["cleaned_html"] = "".join(
            f"<p>Em Pharloom, Hollow Knight Silksong apresenta a região {number}, "
            "onde a exploração de corredores verticais exige ferramentas diferentes para atravessar "
            "armadilhas, abrir caminhos alternativos e entender como os inimigos protegem cada passagem.</p>"
            for number in range(1, paragraphs + 1)
        )
        if supplemental_search or stale_partial_quota or legacy_required is not None:
            # A media-only retry cannot repair the bound prose. Start these
            # fixtures with a real heading and keep the missing media unchanged.
            lead_end = first["cleaned_html"].index("</p>") + len("</p>")
            body = first["cleaned_html"]
            first["cleaned_html"] = body[:lead_end] + "<h2>Travessia pelos corredores de Pharloom</h2>" + body[lead_end:]
        if complete_text_rework:
            first["cleaned_html"] = (
                "<p>Vale ressaltar que Hollow Knight Silksong expande a exploração de Pharloom.</p>"
                "<h2>Corredores de Pharloom</h2>" + first["cleaned_html"]
            )
        from unicornio_editor.checklist import v1_image_quota

        assert v1_image_quota(first["cleaned_html"])[1] == required
        deficit = max(0, required - retained_inline)
        genuine_media_partial = supplemental_search or stale_partial_quota or legacy_required is not None
        # Keep the imported cover and retry candidates distinct from the seeded inline assets.
        cover_index = 16 if resume_identity or retained_inline >= 4 else 13
        retry_index = max(14, 10 + retained_inline)
        for post_id, editorial in [(first_id, first), (sibling_id, sibling)]:
            case.client.update_post(post_id, {
                "title": editorial["seo"]["title"],
                "content": {"raw": editorial["cleaned_html"]},
                "meta": {"original_link": f"{source.base_url}/article", "_hermes_state": "new"},
            })

        for index in range(10, 20):
            source.images[f"controlled-{index}.png"] = _artwork(index)

        def plan(index, featured=False):
            return {
                "paragraph_index": 0, "is_featured": featured,
                "direct_image_url": f"{source.base_url}/images/controlled-{index}.png",
                "alt_text": "Hollow Knight Silksong e o mundo de Pharloom",
                "subject": "Hollow Knight Silksong",
                "credit_text": "Crédito: E2E Artist.",
            }

        def batch(batch_id, *items, assembled_items=None):
            monkeypatch.setenv("HERMES_SESSION_ID", batch_id)
            return _apply_editorial_batch(case.client, config, case.root, {
                "batch_id": batch_id, "schema_version": 1,
                "items": assembled_items if assembled_items is not None else [
                    {"post_id": i, "editorial": editorial} for i, editorial in items
                ],
            }, dry_run=False, compact=False)["posts"]

        uploads = []
        original_upload = case.client.upload_media

        def count_upload(*args, **kwargs):
            uploaded = original_upload(*args, **kwargs)
            uploads.append(uploaded["id"])
            return uploaded

        monkeypatch.setattr(case.client, "upload_media", count_upload)
        original_check = workflow.run_pre_publish_checklist

        def first_pass_with_trailer_hold(**kwargs):
            checklist = original_check(**kwargs)
            if kwargs["post"]["id"] == first_id:
                items = [row for row in checklist["items"] if row["name"] != "trailer_youtube"]
                items.append({"name": "trailer_youtube", "status": "fail", "detail": "trailer not proven yet"})
                return {**checklist, "items": items}
            return checklist

        if not genuine_media_partial and not complete_text_rework:
            monkeypatch.setattr(workflow, "run_pre_publish_checklist", first_pass_with_trailer_hold)
        # Only the seed uses the previous policy, with the real WordPress write,
        # media pipeline and checklist. Resume below uses the deployed 2/2/4 path.
        if legacy_required is not None:
            from unicornio_editor import checklist as quota_module
            original_quota = quota_module._required_image_count

            def before_upgrade(words, *, title, content, **kwargs):
                return original_quota(words, title=title, content=content)

            monkeypatch.setattr(quota_module, "_required_image_count", before_upgrade)
        first_result, sibling_result = batch(
            "mixed-first",
            (first_id, {**first, "media_plan": plan_normal_media_insertions(
                first["cleaned_html"], [plan(i) for i in range(10, 10 + retained_inline)]
            ) + [plan(cover_index, True)]}),
            (sibling_id, {**sibling, "media_plan": plan_normal_media_insertions(
                sibling["cleaned_html"], [plan(17), plan(18)]
            ) + [plan(19, True)]}),
        )
        if legacy_required is not None:
            monkeypatch.setattr(quota_module, "_required_image_count", original_quota)
        assert first_result["status"] == ("partial" if genuine_media_partial else "needs_rework"), first_result
        assert sibling_result["status"] == "ready", sibling_result
        if complete_text_rework:
            assert any(
                row["name"] == "qualidade_texto" and row["status"] == "fail"
                for row in first_result["checklist"]["items"]
            ), first_result
        wp_first = case.client.get_post(first_id)
        assert wp_first["meta"]["_hermes_state"] == ("partial" if genuine_media_partial else "blocked")
        assert not list(iter_content_images(wp_first["content"]["raw"]))
        receipt_path = case.root / "backups" / str(first_id) / "editorial.partial.json"
        saved_manifest = json.loads(receipt_path.read_text())
        if genuine_media_partial:
            assert (saved_manifest["required"], saved_manifest["completed"], saved_manifest["missing"]) == (
                legacy_required or required, retained_inline, (legacy_required or required) - retained_inline,
            )
            assert len(saved_manifest["accepted_media"]) == retained_inline
            assert saved_manifest["featured"]["status"] == "valid"
        if stale_partial_quota:
            # Simulate a historical incomplete attempt incorrectly recorded as
            # 2/2; references and exact source/draft binding remain untouched.
            saved_manifest.update(required=2, completed=2, missing=0)
            receipt_path.write_text(json.dumps(saved_manifest))
            case.client.update_post(first_id, {"meta": {
                "_hermes_media_required": "2", "_hermes_media_completed": "2", "_hermes_media_missing": "0",
            }})
        if genuine_media_partial:
            saved_rows = saved_manifest["accepted_media"]
        else:
            saved_rows = saved_manifest["v1_media_progress"]["rows"]
            assert len([row for row in saved_rows if not row["featured"]]) == retained_inline
            assert len([row for row in saved_rows if row["featured"]]) == 1
        retained = {row["media_id"]: row["sha256"] for row in saved_rows}
        prior_calls = {digest: source.vision_pixel_hashes.count(digest) for digest in retained.values()}
        uploads_before = len(uploads)
        old_downloads = {url: source_downloads.count(url) for url in {
            row["direct_image_url"] for row in saved_rows
        }}

        monkeypatch.setattr(workflow, "run_pre_publish_checklist", original_check)
        due = {"_hermes_next_retry_at": "2000-01-01T00:00:00+00:00"}
        if cover_shadow:
            original_path = case.root / "legacy-retry-original.webp"
            with Image.open(io.BytesIO(_artwork(cover_index))) as image:
                image.resize((800, 450)).save(original_path, "WEBP")
            original = original_upload(
                str(original_path), filename=original_path.name, title="Original import", alt_text="Capa original",
            )
            partial_meta = {**due, "_hermes_state": "partial"}
            if resume_identity:
                partial_meta.update(_hermes_media_required=str(required), _hermes_media_completed=str(retained_inline),
                                    _hermes_media_missing=str(deficit))
            case.client.update_post(first_id, {
                "featured_media": original["id"], "meta": partial_meta,
            })
            wp_first = case.client.get_post(first_id)
            draft = workflow.load_draft(case.root, first_id)
            # Reproduce the two independently persisted records without editing
            # the approved attachments or stubbing WordPress readback.
            legacy = [row for row in saved_rows if not row["featured"]]
            cover = next(row for row in saved_rows if row["featured"])
            workflow._save_partial_manifest(case.root, first_id, {
                "state": "partial", "kind": "media", "required": required,
                "completed": retained_inline, "missing": deficit, "accepted_media": legacy,
                "baseline_inline_urls": [], "resume_binding": workflow._v1_partial_binding(wp_first, draft),
                "v1_media_progress": {**saved_manifest["v1_media_progress"], "rows": [
                    {**cover, "original_featured_id": original["id"]},
                ]},
            })
            config = replace(config, v1_original_cover_only=True)
        else:
            case.client.update_post(first_id, {"meta": due})
        revised = dict(first) if genuine_media_partial else {
            **first, "cleaned_html": "<p>Uma rota revisada pelo reino de Pharloom.</p>" + first["cleaned_html"],
        }
        prepared = prepare_batch(case.client, config, case.root, [first_id], batch_id="mixed-resume")
        assert prepared["prepared"] == 1, prepared["items"]
        if resume_identity:
            changed = {**first, "seo": {**first["seo"], "focus_keyword": "Pharloom"}}
            checkpoint_before = receipt_path.read_bytes()
            media_before = case.client.get_post(first_id)["meta"]["_hermes_media_completed"]
            blocked = batch("mixed-subject-changed", (first_id, changed))[0]
            assert blocked["error_code"] == "partial_resume_subject_changed", blocked
            assert receipt_path.read_bytes() == checkpoint_before
            assert case.client.get_post(first_id)["meta"]["_hermes_media_completed"] == media_before
            assert len(uploads) == uploads_before
            revised = {**first, "cleaned_html": None, "seo": None}
        if legacy_required is not None:
            from unicornio_editor.manifest import manifest_matches, parse_manifest

            generation = {"batch_id": "mixed-resume", "results": [{
                "post_id": first_id, "status": "ok", "editorial": revised,
            }]}
            assert build_media_resolve_batch_input(generation, case.root)["status"] == "not_required"
            assembled = resolve_batch_editorial_defaults(case.client, {
                "batch_id": "mixed-resume", "schema_version": 1,
                "items": [{"post_id": first_id, "editorial": revised}],
            }, root=case.root, config=config)["items"]
            result = batch("mixed-resume", assembled_items=assembled)[0]
            assert result["status"] == "ready", result
            final = case.client.get_post(first_id)
            urls = [row["src"] for row in iter_content_images(final["content"]["raw"])]
            assert len(urls) == len(set(urls)) == retained_inline
            assert set(urls) == {row["media_url"] for row in saved_rows}
            assert final["featured_media"] == saved_manifest["featured"]["media_id"]
            meta = final["meta"]
            assert final["status"] == "pending" and meta["_hermes_state"] == "ready"
            assert manifest_matches(final, parse_manifest(meta["_hermes_ready_manifest"]),
                                    meta["_hermes_ready_hash"], policy_version=config.policy_version)
            assert batch("mixed-resume", assembled_items=assembled)[0]["status"] == "noop"
            assert len(uploads) == uploads_before
            assert {url: source_downloads.count(url) for url in old_downloads} == old_downloads
            assert {digest: source.vision_pixel_hashes.count(digest) for digest in retained.values()} == prior_calls
            case.observations.append({
                "scenario": observation, "post_id": first_id, "sibling_id": sibling_id,
                "legacy_required": legacy_required, "derived_quota": required,
                "inline_final": len(urls), "uploads_in_retry": 0, "ready": True,
            })
            return
        if complete_text_rework:
            from unicornio_editor.batch import prevalidate_batch_editorial_prose
            from unicornio_editor.manifest import manifest_matches, parse_manifest

            manifest_before = receipt_path.read_bytes()
            blocked_generation = {"batch_id": "mixed-resume", "results": [{
                "post_id": first_id, "status": "ok", "editorial": first,
            }]}
            prevalidate_batch_editorial_prose(blocked_generation, case.root)
            assert blocked_generation["results"][0]["reason"].startswith(
                "editorial_text_preflight:generic_editorial_phrase:"
            )
            assert receipt_path.read_bytes() == manifest_before
            revised = {**first, "cleaned_html": first["cleaned_html"].replace(
                "Vale ressaltar que Hollow Knight", "Hollow Knight", 1,
            )}
            generation = {"batch_id": "mixed-resume", "results": [{
                "post_id": first_id, "status": "ok", "editorial": revised,
            }]}
            prevalidate_batch_editorial_prose(generation, case.root)
            assert generation["results"][0]["status"] == "ok"
            assert build_media_resolve_batch_input(generation, case.root)["status"] == "not_required"
            second = batch("mixed-resume", (first_id, revised))[0]
            assert second["status"] == "ready", second
            final = case.client.get_post(first_id)
            urls = [row["src"] for row in iter_content_images(final["content"]["raw"])]
            assert len(urls) == len(set(urls)) == 4
            assert all(row["media_url"] in urls for row in saved_rows if not row.get("featured"))
            assert len(uploads) == uploads_before
            assert {url: source_downloads.count(url) for url in old_downloads} == old_downloads
            meta = final["meta"]
            assert manifest_matches(final, parse_manifest(meta["_hermes_ready_manifest"]),
                                    meta["_hermes_ready_hash"], policy_version=config.policy_version)
            assert batch("mixed-resume", (first_id, revised))[0]["status"] == "noop"
            case.observations.append({
                "scenario": observation, "post_id": first_id, "retained": retained,
                "first": first_result["status"], "inline_final": 4, "ready": True, "uploads_in_retry": 0,
            })
            return
        request = build_media_resolve_batch_input({
            "batch_id": "mixed-resume",
            "results": [{"post_id": first_id, "status": "ok", "editorial": revised}],
        }, case.root)["posts"][0]
        assert request["inline_deficit"] == request["needed"] == deficit, request
        assert not request["featured_required"]
        assert set(request["existing_media_ids"]) == set(retained)

        assert request["required_inline_images"] == required
        if genuine_media_partial:
            cover = saved_manifest["featured"]
            stored_quota = 2 if stale_partial_quota else required
            assert json.loads(receipt_path.read_text())["required"] == stored_quota  # prepare does not rewrite the checkpoint
        else:
            progress = workflow.verified_v1_media_progress(case.client, config, case.root, case.client.get_post(first_id))
            bound = workflow.bind_v1_media_progress_editorial(progress, revised)
            _, cover = workflow.place_v1_retained_media(progress, bound, title=first["seo"]["title"], categories=())
            assert cover["media_id"] in retained
        manifests = case.root / "work" / "batches" / "mixed-resume"
        manifest_path = manifests / "media.manifest.json"
        search_calls: list[tuple[str, int]] = []
        if supplemental_search:
            # The primary query rediscovers an approved attachment's source.
            # Only alternate discovery can return the one missing image.
            from unicornio_editor import cli
            from unicornio_editor.media import search

            main_query = request["query"]
            second_query = f"{request['subject']} imagens oficiais"
            assert main_query != second_query
            retained_source = saved_rows[0]["direct_image_url"]
            assert retained_source in request["excluded_direct_image_urls"]
            new_source = plan(retry_index)["direct_image_url"]
            # The alternate case presents a different URL with identical
            # artwork; discovery is provisional and APPLY rejects the pixels.
            if post_validation_search:
                source.images["mirrored-retained.png"] = source.images["controlled-10.png"]
            primary_source = (
                f"{source.base_url}/images/mirrored-retained.png" if post_validation_search else retained_source
            )

            def controlled_search(queries, *, limit, accept=None, **_kwargs):
                rows = []
                for query in queries:
                    assert query in (main_query, second_query), query
                    search_calls.append((query, limit))
                    image_url = primary_source if query == main_query else new_source
                    candidate = {
                        **plan(retry_index),
                        "candidate_id": "retained-source" if query == main_query else "new-source",
                        "direct_image_url": image_url,
                        "source_page_url": f"{source.base_url}/article",
                        "engine": "controlled",
                        "query": query,
                        "usable": True,
                        "width": 1600,
                        "height": 900,
                    }
                    candidates = [candidate]
                    if accept is not None:
                        accept(candidates, query)
                    rows.append({
                        "query": query, "candidates": candidates,
                        "completion_reason": "EXHAUSTED_VERIFIED", "engine_reports": {},
                    })
                return rows

            monkeypatch.setattr(cli, "_reuse_from_library", lambda *_args, **_kwargs: [])
            monkeypatch.setattr(search, "search_web_images_batch", controlled_search)
            before_discovery = _snapshot(case.client.get_post(first_id))
            discovery = _resolve_media_batch_dispatch(
                case.client, config, case.root,
                load_media_resolve_batch(manifests / "media.input.json"), full=True,
            )
            assert [query for query, _limit in search_calls] == (
                [main_query] if post_validation_search else [main_query, second_query]
            )
            if not post_validation_search:
                assert search_calls[1][1] == deficit == 1
            assert manifest_path.is_file()
            assert [item["url"] for item in discovery["posts"][0]["candidates"]] == [
                primary_source if post_validation_search else new_source
            ]
            assert before_discovery == _snapshot(case.client.get_post(first_id))
            assert len(uploads) == uploads_before
        else:
            manifest_path.write_text(json.dumps({
                "schema_version": 1, "batch_id": "mixed-resume",
                "posts": [{
                    **request, "candidates": [
                        {**plan(i), "verdict": "vision_pending"} for i in range(retry_index, retry_index + deficit)
                    ],
                }],
            }))
        rebound = resolve_batch_editorial_defaults(case.client, {
            "batch_id": "mixed-resume", "schema_version": 1,
            "items": [{"post_id": first_id, "editorial": revised}],
        }, root=case.root, config=config)
        resolved, assembly = merge_media_manifest_into_editorial(
            rebound, manifest_path, media_source_policy="credit_only",
        )
        assert assembly["assembled"] == 1, assembly
        assert len(resolved["items"][0]["editorial"]["media_plan"]) == deficit
        revised = resolved["items"][0]["editorial"]
        if padded_revised_seo:
            revised = {**revised, "seo": {key: f"  {value}  " for key, value in revised["seo"].items()}}
        if post_validation_search:
            assert resolved["items"][0]["post_validation_media_query"] == second_query
            second = batch("mixed-resume", assembled_items=resolved["items"])[0]
            assert [query for query, _limit in search_calls] == [main_query, second_query]
            assert search_calls[1][1] == deficit == 1
            assert sum(url == primary_source for url in source_downloads) >= 1
        else:
            assert "post_validation_media_query" not in resolved["items"][0]
            second = batch("mixed-resume", (first_id, revised))[0]
        assert second["status"] == "ready", second
        assert len(uploads) - uploads_before == deficit
        assert {url: source_downloads.count(url) for url in old_downloads} == old_downloads
        assert {digest: source.vision_pixel_hashes.count(digest) for digest in retained.values()} == prior_calls
        final = case.client.get_post(first_id)
        urls = [row["src"] for row in iter_content_images(final["content"]["raw"])]
        assert len(urls) == len(set(urls)) == required
        assert final["featured_media"] == cover["media_id"]
        if cover_shadow:
            assert case.client.get_media(original["id"])["media_details"]["width"] == 800
        assert final["status"] == "pending" and final["meta"]["_hermes_state"] == "ready"
        if cover_shadow or genuine_media_partial or padded_revised_seo:
            from unicornio_editor.manifest import manifest_matches, parse_manifest

            meta = final["meta"]
            assert manifest_matches(final, parse_manifest(meta["_hermes_ready_manifest"]),
                                    meta["_hermes_ready_hash"], policy_version=config.policy_version)
            if padded_revised_seo:
                assert meta["rank_math_title"] == revised["seo"]["title"].strip()
                assert meta["rank_math_description"] == revised["seo"]["meta_description"].strip()
                assert meta["rank_math_focus_keyword"] == revised["seo"]["focus_keyword"].strip()
            assert all(row["media_url"] in urls for row in saved_rows if not row.get("featured")), urls
        assert not receipt_path.exists()
        calls_before = len(source.operations)
        replay = batch("mixed-resume", (first_id, revised))[0]
        assert replay["status"] == "noop"
        assert len(source.operations) == calls_before and len(uploads) - uploads_before == deficit
        case.observations.append({
            "scenario": observation, "post_id": first_id, "sibling_id": sibling_id,
            "retained": retained, "first": first_result["status"], "sibling": sibling_result["status"],
            **({"saved_legacy_quota": 2, "derived_quota": request["required_inline_images"]} if stale_partial_quota else {}),
            **({"discovery_queries": search_calls, "recovery_candidate_count": 1} if supplemental_search else {}),
            "needed": request["needed"], "uploads_in_retry": deficit, "inline_final": required, "ready": True, "replay": replay["status"],
        })


def test_v1_three_to_four_ready_then_reconciles_divergent_publish_readback(
    wordpress_e2e_case, monkeypatch,
):
    """Reuse three verified assets, then recover a real REST publish exactly once."""
    from dataclasses import replace

    from unicornio_editor import workflow

    case = wordpress_e2e_case
    scenario = "v1_three_to_four_publisher_reconciliation"
    _v1_mixed_rework_resume(
        case, monkeypatch, fixture_prefix=scenario, required=4, retained_inline=3,
        paragraphs=36, observation=scenario, padded_revised_seo=True,
    )
    post_id = case.post_id(f"{scenario}_first")
    get_post = case.client.get_post
    before = get_post(post_id)
    assert before["status"] == "pending" and before["meta"]["_hermes_state"] == "ready"

    first_publish_reads = []

    def get_with_divergent_first_read(test_post_id, **kwargs):
        observed = get_post(test_post_id, **kwargs)
        if test_post_id == post_id and observed["status"] == "publish" and not first_publish_reads:
            true_id = observed["meta"]["_ai_editor_publish_operation_id"]
            assert true_id and true_id != "f" * 32
            first_publish_reads.append(true_id)
            return {**observed, "meta": {**observed["meta"], "_ai_editor_publish_operation_id": "f" * 32}}
        return observed

    def publish_requests():
        audit = case._control(f"/wp-json/unicornio-e2e/v1/audit?post_id={post_id}")
        return [
            event for event in audit["events"]
            if event.get("phase") == "request" and event.get("method") == "POST"
            and event.get("requested_status") == "publish"
        ]

    prior_requests = publish_requests()
    config = replace(case.client.config, publish_enabled=True, media_source_policy="credit_only")
    monkeypatch.setattr(case.client, "get_post", get_with_divergent_first_read)
    with pytest.raises(workflow.WorkflowError, match="publication operation identity"):
        workflow.publish_post(case.client, config, case.root, post_id)

    marker = case.root / "work" / "v2-publication-uncertain" / f"{post_id}.json"
    assert len(first_publish_reads) == 1
    assert json.loads(marker.read_text())["publication_operation_id"] == first_publish_reads[0]
    assert len(publish_requests()) == len(prior_requests) + 1
    assert get_post(post_id)["status"] == "publish"

    recovered = workflow._reconcile_persisted_uncertain_publications(case.client, config, case.root)
    assert len(recovered) == 1 and recovered[0]["post_id"] == post_id
    assert recovered[0]["publication_kind"] == "reconciled"
    assert not marker.exists()
    assert workflow._reconcile_persisted_uncertain_publications(case.client, config, case.root) == []
    assert len(publish_requests()) == len(prior_requests) + 1

    after = get_post(post_id)
    assert after["status"] == "publish" and after["meta"]["_hermes_state"] == "published"
    for key in ("_hermes_ready_hash", "_hermes_ready_manifest"):
        assert after["meta"][key] == before["meta"][key]
    assert after["meta"]["_ai_editor_publish_operation_id"] == first_publish_reads[0]
    assert after["content"]["raw"] == before["content"]["raw"]
    assert after["featured_media"] == before["featured_media"]
    case.observations[-1].update({
        "publisher_first_read_divergent": True, "publisher_wordpress_status": after["status"],
        "publisher_proof": "reconciled", "publisher_post_requests": 1,
        "publisher_preserved_ready_manifest": True,
    })


def test_v1_normalizes_only_original_cover_and_reaches_ready(wordpress_e2e_case, monkeypatch):
    from dataclasses import replace
    from urllib.request import Request, urlopen

    from unicornio_editor import workflow
    from unicornio_editor.manifest import manifest_matches, parse_manifest
    from unicornio_editor.media import downloader, visual_hash

    case = wordpress_e2e_case
    post_id = case.post_id("v1_original_cover_ready")
    with ControlledSource() as source:
        config = replace(
            _automatic_pipeline_config(case, source, post_id, media_source_policy="credit_only"),
            v1_original_cover_only=True,
        )
        editorial = _automatic_pipeline_editorial()
        monkeypatch.setattr(workflow, "find_game_trailer_with_status", lambda *args, **kwargs: (None, "search_failed"))
        monkeypatch.setattr(
            workflow, "_validate_featured_candidate_vision",
            lambda *args, **kwargs: pytest.fail("an original cover must never reach semantic Vision"),
        )
        case.client.update_post(post_id, {
            "title": editorial["seo"]["title"],
            # Pending fixtures without an explicit GMT date get a moving
            # default date from WordPress when edited. Pin an imported date.
            "date_gmt": "2026-01-02T14:00:00",
            "slug": "original-imported-cover-ready",
            "meta": {"original_link": f"{source.base_url}/article", "_hermes_state": "new"},
        })
        cover_file = case.root / "generic-imported-cover.jpg"
        Image.open(io.BytesIO(_artwork(1))).save(cover_file, "JPEG")
        # Seed an imported JPEG in the disposable instance, outside the
        # application's intentional WebP-only uploader.
        assert case.url.startswith("http://127.0.0.1:")
        request = Request(
            f"{case.url}/wp-json/wp/v2/media",
            data=cover_file.read_bytes(),
            headers={
                **case._auth_headers(),
                "Content-Type": "image/jpeg",
                "Content-Disposition": f'attachment; filename="{cover_file.name}"',
            },
            method="POST",
        )
        with urlopen(request, timeout=20) as response:
            cover = json.load(response)
        case.client.update_post(post_id, {"featured_media": cover["id"]})

        inline = []
        for index in (2, 3):
            path = case.root / f"original-cover-test-inline-{index}.webp"
            with Image.open(io.BytesIO(_artwork(index))) as image:
                image.resize((800, 450)).save(path, "WEBP")
            media = case.client.upload_media(str(path), filename=path.name, title="Hollow Knight Silksong",
                                            alt_text="Hollow Knight Silksong")
            inline.append(media["source_url"])
        editorial["cleaned_html"] += "".join(
            f'<figure><img src="{url}" width="800" height="450" alt="Hollow Knight Silksong" />'
            '<figcaption>Crédito: Imagem ilustrativa.</figcaption></figure>' for url in inline
        )
        comparisons = []
        real_pairs = visual_hash.similar_image_pairs

        def compare(urls, **kwargs):
            comparisons.append(tuple(urls))
            cover_urls = [url for url in urls if url not in inline]
            if cover_urls and inline[0] in urls:
                return [(cover_urls[0], inline[0], 4)]
            return real_pairs(urls, **kwargs)

        monkeypatch.setattr(visual_hash, "similar_image_pairs", compare)
        observed = []
        allowed = {cover["source_url"]}
        original_transport = downloader.urlopen_remote
        original_upload = case.client.upload_media

        def transport(request, *, mode, **kwargs):
            if request.full_url in allowed:
                return original_transport(request, mode="off", **kwargs)
            return original_transport(request, mode=mode, **kwargs)

        def upload(path, **kwargs):
            media = original_upload(path, **kwargs)
            allowed.add(media["source_url"])
            observed.append(media["id"])
            return media

        monkeypatch.setattr(downloader, "urlopen_remote", transport)
        monkeypatch.setattr(case.client, "upload_media", upload)
        editorial["title"] = "Hollow Knight Silksong: veja os cenários de Pharloom"
        prepared = prepare_batch(
            case.client, config, case.root, [post_id], batch_id="v1-headline-readback",
        )
        assert prepared["prepared"] == 1, prepared
        before = case.client.get_post(post_id)
        batch = {
            "schema_version": prepared["schema_version"],
            "batch_id": prepared["batch_id"],
            "items": [{"post_id": post_id, "status": "ok", "editorial": editorial}],
        }
        original_update = case.client.update_post
        original_get = case.client.get_post
        lose_next_title_read = False
        title_writes = 0

        def update(target, payload):
            nonlocal lose_next_title_read, title_writes
            result = original_update(target, payload)
            if target == post_id:
                assert set(payload).isdisjoint({"slug", "date", "date_gmt", "status"})
            if target == post_id and "title" in payload:
                title_writes += 1
                assert "_hermes_ready_hash" not in payload["meta"]
                lose_next_title_read = True
            return result

        def get(target, **kwargs):
            nonlocal lose_next_title_read
            result = original_get(target, **kwargs)
            if target == post_id and lose_next_title_read:
                lose_next_title_read = False
                return {**result, "title": before["title"]}
            return result

        monkeypatch.setattr(case.client, "update_post", update)
        monkeypatch.setattr(case.client, "get_post", get)
        first = _apply_editorial_batch(case.client, config, case.root, batch)["posts"][0]
        assert first["error_code"] == "ready_readback_mismatch", first
        staged = original_get(post_id)
        assert staged["title"]["raw"] == editorial["title"]
        assert staged["status"] == "pending" and staged["meta"]["_hermes_state"] != "ready"

        # Preserve a human edit between staging and recovery; an exact staged
        # read after restoration finishes without a second title/media write.
        original_update(post_id, {"title": "Título alterado por um editor"})
        human = _apply_editorial_batch(case.client, config, case.root, batch)["posts"][0]
        assert human["error_code"] == "ready_readback_mismatch", human
        assert original_get(post_id)["title"]["raw"] == "Título alterado por um editor"
        original_update(post_id, {"title": editorial["title"]})
        result = _apply_editorial_batch(case.client, config, case.root, batch, compact=False)["posts"][0]
        assert result["status"] == "ready" and result["final_write_reconciled"], result
        after = original_get(post_id)
        assert after["title"]["raw"] == editorial["title"] and title_writes == 1
        assert before["slug"] == after["slug"] == "original-imported-cover-ready"
        assert before["date_gmt"] == after["date_gmt"] == "2026-01-02T14:00:00"
        assert after["date"] == before["date"]
        assert after["meta"]["rank_math_title"] == editorial["seo"]["title"]
        normalized = case.client.get_media(after["featured_media"])
        assert observed == [normalized["id"]] and normalized["id"] != cover["id"]
        assert normalized["mime_type"] == "image/webp"
        assert (normalized["media_details"]["width"], normalized["media_details"]["height"]) == (1280, 720)
        assert case.client.get_media(cover["id"])["mime_type"] == "image/jpeg"
        assert after["status"] == "pending" and after["meta"]["_hermes_state"] == "ready"
        assert manifest_matches(after, parse_manifest(after["meta"]["_hermes_ready_manifest"]),
                                after["meta"]["_hermes_ready_hash"], policy_version=config.policy_version)
        assert all(url in after["content"]["raw"] for url in inline)
        assert comparisons and all(set(group) <= set(inline) for group in comparisons)
        assert source.vision_pixel_hashes == []
        assert workflow.apply_editorial(case.client, config, case.root, post_id, editorial)["status"] == "noop"
        assert observed == [normalized["id"]]
        case.observations.append({
            "operation": "v1_original_cover_ready", "source_cover_id": cover["id"],
            "normalized_cover_id": normalized["id"], "inline_count": len(inline),
            "semantic_vision_calls": len(source.vision_pixel_hashes),
            "cover_excluded_from_perceptual_gate": True, "after": _snapshot(after),
        })

def test_v1_cover_duplicate_repair_fills_one_slot_and_preserves_sibling(wordpress_e2e_case, monkeypatch):
    from dataclasses import replace

    from unicornio_editor import workflow
    from unicornio_editor.manifest import manifest_matches, parse_manifest
    from unicornio_editor.media import downloader
    from unicornio_editor.media.relevance import iter_content_images
    from unicornio_editor.media.visual_hash import phash_from_path

    case = wordpress_e2e_case
    post_id = case.post_id("v1_cover_repeat_repair")
    stale_id = case.post_id("v1_cover_repeat_stale")
    with ControlledSource() as source:
        config = replace(
            _automatic_pipeline_config(case, source, post_id, media_source_policy="credit_only"),
            v1_original_cover_only=True,
        )
        expected = _automatic_pipeline_editorial()
        monkeypatch.setattr(workflow, "find_game_trailer_with_status", lambda *a, **k: (None, "search_failed"))
        monkeypatch.setattr(
            workflow, "_validate_featured_candidate_vision",
            lambda *a, **k: pytest.fail("original cover must not use subject Vision"),
        )

        original_transport = downloader.urlopen_remote

        def local_transport(request, *, mode, **kwargs):
            if request.full_url.startswith((source.base_url + "/", case.url + "/wp-content/uploads/")):
                mode = "off"
            return original_transport(request, mode=mode, **kwargs)

        monkeypatch.setattr(downloader, "urlopen_remote", local_transport)

        def image_asset(name, seed, size):
            path = case.root / f"{name}.webp"
            with Image.open(io.BytesIO(_artwork(seed))) as image:
                image.resize(size).save(path, "WEBP")
            return path, case.client.upload_media(
                str(path), filename=path.name, title="Hollow Knight Silksong",
                alt_text="Hollow Knight Silksong",
            )

        _, cover = image_asset("Hollow-Knight-Silksong-cover-repeat", 1, (1280, 720))
        inline_path, inline = image_asset("Hollow-Knight-Silksong-retained", 2, (800, 450))
        repeat_path, repeat = image_asset("Hollow-Knight-Silksong-derived-cover", 1, (800, 450))
        variant = cover["media_details"]["sizes"]["medium"]["source_url"]
        assert variant != cover["source_url"]
        # Model registered sizes from a theme/plugin without changing WP.
        # They are exclusion identities only; no rendition is fetched.
        extra_sizes = {
            f"theme-{i}": {"source_url": cover["source_url"].removesuffix(".webp") + f"-theme-{i}.webp"}
            for i in range(16)
        }
        original_get_media = case.client.get_media

        def get_media_with_theme_sizes(media_id, **kwargs):
            result = original_get_media(media_id, **kwargs)
            if media_id != cover["id"]:
                return result
            details = result["media_details"]
            return {**result, "media_details": {
                **details, "sizes": {**details["sizes"], **extra_sizes},
            }}

        monkeypatch.setattr(case.client, "get_media", get_media_with_theme_sizes)
        duplicate_html = (
            f'<figure><img src="{variant}" alt="Hollow Knight Silksong" />'
            '<figcaption>Crédito: Team Cherry.</figcaption></figure>'
        )
        inline_html = (
            f'<figure><img src="{inline["source_url"]}" width="800" height="450" alt="Hollow Knight Silksong" />'
            '<figcaption>Crédito: Team Cherry.</figcaption></figure>'
        )
        body = expected["cleaned_html"].replace("</p>", "</p>" + duplicate_html, 1) + inline_html
        article = expected["cleaned_html"]
        for target in (post_id, stale_id):
            case.client.update_post(target, {
                "title": expected["seo"]["title"],
                "content": article if target == post_id else body,
                "featured_media": cover["id"],
                "meta": {
                    "original_link": f"{source.base_url}/article",
                    "_hermes_state": "blocked" if target == post_id else "new",
                    "_hermes_next_retry_at": "2000-01-01T00:00:00+00:00",
                },
            })
        # A prior run already validated both images. Neither was committed to
        # the body; the first derives from the original WordPress cover.
        progress = workflow._V1MediaProgress(
            case.client, config, case.root, case.client.get_post(post_id), expected, None,
        )
        distinct_url = f"{source.base_url}/images/hollow-knight-silksong-screenshot-one.png"
        for pos, path, media, origin in (
            (1, repeat_path, repeat, cover["source_url"]), (6, inline_path, inline, distinct_url),
        ):
            progress.remember({
                "status": "accepted", "media_id": media["id"], "media_url": media["source_url"],
                "width": 800, "height": 450, "paragraph_index": pos, "featured": False,
                "direct_image_url": origin, "alt_text": "Hollow Knight Silksong",
                "credit_text": "Crédito: Team Cherry.",
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "phash": phash_from_path(str(path)),
                "visual_verification": {"decision": "INITIAL", "comparisons": []},
            })
        journal = workflow._partial_manifest_path(case.root, post_id)
        checkpoint_before = journal.read_bytes()
        assert not list(iter_content_images(case.client.get_post(post_id)["content"]["raw"]))
        batch_id = "v1-cover-duplicate-repair"
        prepared = prepare_batch(case.client, config, case.root, [stale_id, post_id], batch_id=batch_id)
        assert prepared["prepared"] == 2, prepared
        payload = {"schema_version": 1, "batch_id": batch_id, "results": [
            {"post_id": target, "status": "ok", "editorial": {**expected, "cleaned_html": body if target == stale_id else article}}
            for target in (stale_id, post_id)
        ]}
        normalize_batch_featured_repeat(payload, case.root)
        stale, resume = payload["results"]
        assert stale["normalizations"] == ["featured_inline_repeat_removed"]
        assert stale["editorial"]["cleaned_html"] == body.replace(duplicate_html, "")
        assert resume["editorial"]["cleaned_html"] == article
        requested = build_media_resolve_batch_input(payload, case.root, media_source_policy="credit_only")
        requests = {row["post_id"]: row for row in requested["posts"]}
        assert set(requests) == {stale_id, post_id}
        assert all(row["needed"] == 1 and not row["featured_required"] for row in requests.values()), requests
        assert {cover["source_url"], variant} <= set(requests[stale_id]["excluded_direct_image_urls"])
        assert requests[post_id]["existing_media_ids"] == [inline["id"]]
        from unicornio_editor.batch import load_media_resolve_batch

        parsed = load_media_resolve_batch(Path(requested["path"]))
        assert {row["post_id"] for row in parsed["posts"]} == {stale_id, post_id}
        assert not parsed.get("rejected_posts")
        for row in parsed["posts"]:
            assert {size["source_url"] for size in extra_sizes.values()} <= set(row["excluded_direct_image_urls"])
        assert {distinct_url, cover["source_url"], variant} <= set(requests[post_id]["excluded_direct_image_urls"])
        assert journal.read_bytes() == checkpoint_before
        directory = case.root / "work" / "batches" / batch_id
        manifest_path = directory / "media.manifest.json"
        manifest_path.write_text(json.dumps({
            "schema_version": 1, "batch_id": batch_id, "posts": [{
                **row, "candidates": [{
                    "direct_image_url": f"{source.base_url}/images/hollow-knight-silksong-screenshot-two.png",
                    "source_label": "Team Cherry",
                    "alt_text": "Hollow Knight Silksong",
                    "credit_text": "Crédito: Team Cherry",
                    "verdict": "vision_pending", "width": 1600, "height": 900,
                }],
            } for row in requested["posts"]],
        }))
        output = directory / "editorial.output.json"
        output.write_text(json.dumps(payload))
        # Source changes between the signed preparation and apply for one ID.
        case.client.update_post(stale_id, {"content": body + "<p>Uma edição humana.</p>"})
        changed = _snapshot(case.client.get_post(stale_id))
        batch = resolve_batch_editorial_defaults(
            case.client, load_editorial_batch(output), root=case.root, config=config,
        )
        merged, assembly = merge_media_manifest_into_editorial(batch, manifest_path, media_source_policy="credit_only")
        assert assembly["assembled"] == 2, assembly
        applied = _apply_editorial_batch(case.client, config, case.root, merged, compact=False)["posts"]
        assert applied[0]["error_code"] == "featured_inline_repair_source_changed", applied
        assert _snapshot(case.client.get_post(stale_id)) == changed
        assert applied[1]["status"] == "ready", applied
        after = case.client.get_post(post_id)
        urls = [row["src"] for row in iter_content_images(after["content"]["raw"])]
        assert len(urls) == len(set(urls)) == 2 and inline["source_url"] in urls
        assert cover["source_url"] not in urls and repeat["source_url"] not in urls
        assert case.client.get_media(repeat["id"])["source_url"] == repeat["source_url"]
        assert after["featured_media"] == cover["id"]
        assert after["status"] == "pending" and after["meta"]["_hermes_state"] == "ready"
        assert manifest_matches(after, parse_manifest(after["meta"]["_hermes_ready_manifest"]),
                                after["meta"]["_hermes_ready_hash"], policy_version=config.policy_version)
        assert len(source.vision_pixel_hashes) == 1
        again = _apply_editorial_batch(case.client, config, case.root, merged, compact=False)["posts"]
        assert again[1]["status"] == "noop"
        assert len(source.vision_pixel_hashes) == 1
        case.observations.append({
            "operation": "v1_cover_repeat_repair", "before_inline_deficit": 0,
            "verified_inline_deficit": 1, "retained_inline_id": inline["id"],
            "cover_id": cover["id"], "vision_calls": len(source.vision_pixel_hashes),
            "stale_sibling_unchanged": True, "confirmed_wordpress_size_variant": True,
            "replay": "noop", "after": _snapshot(after),
        })


def test_v1_fresh_media_recovers_after_visual_rejection(wordpress_e2e_case, monkeypatch):
    from dataclasses import replace
    from unicornio_editor import workflow
    from unicornio_editor.batch import normalize_batch_editorial_copy
    from unicornio_editor.manifest import manifest_matches, parse_manifest
    from unicornio_editor.media import downloader, search
    from unicornio_editor.media.relevance import iter_content_images

    case = wordpress_e2e_case
    post_id = case.post_id("v1_fresh_media_recovery")
    with ControlledSource() as source:
        original_transport = downloader.urlopen_remote

        def fixture_transport(request, *, mode, **kwargs):
            url = request.full_url if hasattr(request, "full_url") else str(request)
            if url.startswith((source.base_url + "/images/fresh-", case.url + "/wp-content/uploads/")):
                mode = "off"  # only the disposable REST/media fixture
            return original_transport(request, mode=mode, **kwargs)

        monkeypatch.setattr(downloader, "urlopen_remote", fixture_transport)
        config = replace(
            _automatic_pipeline_config(case, source, post_id, media_source_policy="credit_only"),
            v1_original_cover_only=True,
        )
        editorial = _automatic_pipeline_editorial()
        cover = case.root / "fresh-original.webp"
        with Image.open(io.BytesIO(_artwork(19))) as image:
            image.resize((1280, 720)).save(cover, format="WEBP")
        cover_id = case.client.upload_media(str(cover), filename=cover.name, title="Imported cover", alt_text="")["id"]
        case.client.update_post(post_id, {
            "title": editorial["seo"]["title"], "content": {"raw": editorial["cleaned_html"]},
            "featured_media": cover_id,
            "meta": {"_hermes_state": "new", "original_link": f"{source.base_url}/article"},
        })
        _persist_audited_trailer_absence(case.root, editorial)
        monkeypatch.setattr(workflow, "find_game_trailer_with_status",
                            lambda *_a, **_kw: (None, "official_not_found"))
        for i in range(10, 14):
            source.images[f"fresh-{i}.png"] = _artwork(i)

        def asset(i):
            return {
                "candidate_id": f"fresh-{i}", "usable": True, "verdict": "vision_pending",
                "direct_image_url": f"{source.base_url}/images/fresh-{i}.png",
            }

        batch_id = "fresh-recovery"
        assert prepare_batch(case.client, config, case.root, [post_id], batch_id=batch_id)["prepared"] == 1
        spacer = "<p><span><strong>&nbsp;</strong><br /></span></p>"
        editorial["cleaned_html"] = spacer + editorial["cleaned_html"]
        item = {"post_id": post_id, "status": "ok", "editorial": editorial}
        normalize_batch_editorial_copy({"batch_id": batch_id, "results": [item]}, case.root)
        assert "empty_paragraphs_removed" in item["normalizations"]
        assert spacer not in editorial["cleaned_html"]
        request = build_media_resolve_batch_input({
            "batch_id": batch_id, "results": [item],
        }, case.root)["posts"][0]
        assert request["needed"] == request["inline_deficit"] == 2
        assert not request["featured_required"] and not request.get("existing_media_ids")
        directory = case.root / "work" / "batches" / batch_id
        media_manifest = directory / "media.manifest.json"
        media_manifest.write_text(json.dumps({
            "batch_id": batch_id, "schema_version": 1,
            "posts": [{**request, "candidates": [asset(10), asset(11)],
                       "search": {"queries_attempted": 1}}],
        }))
        defaulted = resolve_batch_editorial_defaults(case.client, {
            "batch_id": batch_id, "schema_version": 1, "items": [item],
        }, root=case.root, config=config)
        resolved, report = merge_media_manifest_into_editorial(defaulted, media_manifest, media_source_policy="credit_only")
        assert report["assembled"] == 1, report
        query = f"{request['subject']} imagens oficiais"
        assert resolved["items"][0]["post_validation_media_query"] == query
        calls = []
        uploads = []
        upload = case.client.upload_media

        def count_upload(*args, **kwargs):
            result = upload(*args, **kwargs)
            uploads.append(result["id"])
            return result

        def alternative(queries, *, limit, **_kwargs):
            calls.append((queries, limit))
            source.vision_unrelated = False
            return [{"candidates": [asset(12), asset(13)], "completion_reason": "EXHAUSTED_VERIFIED"}]

        source.vision_unrelated = True
        monkeypatch.setattr(case.client, "upload_media", count_upload)
        monkeypatch.setattr(search, "search_web_images_batch", alternative)
        monkeypatch.setenv("HERMES_SESSION_ID", batch_id)
        result = _apply_editorial_batch(case.client, config, case.root, resolved, dry_run=False, compact=False)["posts"][0]
        assert result["status"] == "ready", result
        assert calls == [([query], 2)] and len(set(uploads)) == 2
        final = case.client.get_post(post_id)
        assert final["status"] == "pending" and final["featured_media"] == cover_id
        assert len(list(iter_content_images(final["content"]["raw"]))) == 2
        meta = final["meta"]
        assert manifest_matches(final, parse_manifest(meta["_hermes_ready_manifest"]),
                                meta["_hermes_ready_hash"], policy_version=config.policy_version)
        replay = _apply_editorial_batch(case.client, config, case.root, resolved, dry_run=False, compact=False)["posts"][0]
        assert replay["status"] == "noop" and len(uploads) == 2 and len(calls) == 1
        case.observations.append({"scenario": "v1_fresh_media_recovery", "post_id": post_id,
                                  "ready_readback": True, "uploads": uploads, "replay": replay["status"]})


def test_v1_published_coverage_defers_only_same_event(wordpress_e2e_case, monkeypatch):
    from unicornio_editor.editorial_provider import _normalize_output

    case = wordpress_e2e_case
    duplicate = case.post_id("v1_published_coverage_repeat")
    sibling = case.post_id("v1_published_coverage_new")
    published = case.post_id("v1_published_coverage_existing")
    case.client.update_post(published, {
        "title": "Zelda: Ocarina of Time roda no PC no dia do lançamento",
        "excerpt": "No dia do lançamento, o emulador Lichii executou o remake no PC.",
    })
    ready = _automatic_pipeline_editorial()
    for pid, title, source in (
        (duplicate, "Zelda: Ocarina of Time roda em emulador no PC", "https://second.example/first-day"),
        (sibling, "Zelda: Ocarina of Time recebe nova expansão", "https://source.example/expansion"),
    ):
        case.client.update_post(pid, {
            "title": title, "content": ready["cleaned_html"],
            "meta": {"original_link": source, "_hermes_state": "new"},
        })
    before = case.client.get_post(duplicate)
    config = case.client.config
    batch_id = "published-coverage-real-rest"
    monkeypatch.setenv("HERMES_SESSION_ID", batch_id)
    prepared = prepare_batch(case.client, config, case.root, [duplicate, sibling], batch_id=batch_id)
    assert prepared["prepared"] == 2, prepared
    context = json.loads(Path(prepared["editorial_input"]).read_text())
    sources = {row["post_id"]: row for row in context["posts"]}
    for row in sources.values():
        assert [item["post_id"] for item in row["published_coverage"]] == [published]
    _persist_audited_trailer_absence(case.root, ready)
    generated = _normalize_output({
        "batch_id": batch_id, "results": [
            {"post_id": duplicate, "status": "needs_retry", "retry_kind": "facts",
             "reason": f"same_event:{published}"},
            {"post_id": sibling, "status": "ok", "editorial": ready},
        ],
    }, batch_id=batch_id, post_ids={duplicate, sibling}, min_confidence=0.8, source_facts=sources)
    media = build_media_resolve_batch_input(generated, case.root)
    assert [row["post_id"] for row in load_media_resolve_batch(media["path"])["posts"]] == [sibling]
    output = Path(prepared["editorial_input"]).with_name("editorial.output.json")
    output.write_text(json.dumps(generated))
    batch = load_editorial_batch(output)
    batch["items"] = [item for item in batch["items"] if item["post_id"] == duplicate]
    applied = _apply_editorial_batch(case.client, config, case.root, batch)
    deferred = applied["posts"][0]
    assert deferred["error_code"] == "duplicate_coverage_review", deferred
    assert deferred["related_published_id"] == published and deferred["wordpress_changed"] is False
    assert applied["session"]["posts_touched"] == []
    after = case.client.get_post(duplicate)
    assert _snapshot(after) == _snapshot(before) and after["meta"] == before["meta"]
    case.observations.append({
        "scenario": "v1_published_coverage", "deferred_post_id": duplicate,
        "related_published_id": published, "media_post_ids": [sibling],
        "deferred_wp_unchanged": True,
    })


def test_v1_apply_time_deferral_keeps_uploaded_asset_and_advances_sibling(wordpress_e2e_case, monkeypatch):
    _v1_apply_budget_handoff(wordpress_e2e_case, monkeypatch)


def test_v1_media_budget_cutoff_keeps_partial_and_advances_sibling(wordpress_e2e_case, monkeypatch):
    _v1_apply_budget_handoff(wordpress_e2e_case, monkeypatch, soft_cutoff=True)


def _v1_apply_budget_handoff(wordpress_e2e_case, monkeypatch, *, soft_cutoff=False):
    import time

    from unicornio_editor.apply_budget import ApplyBudget, ApplyDeferred
    from unicornio_editor.manifest import manifest_matches, parse_manifest

    case = wordpress_e2e_case
    prefix = "v1_media_budget_cutoff" if soft_cutoff else "v1_time_deferred"
    first_id = case.post_id(prefix + "_first")
    sibling_id = case.post_id(prefix + "_sibling")
    with ControlledSource() as source:
        source_url = f"{source.base_url}/article"
        editorial = _automatic_pipeline_editorial()
        _persist_audited_trailer_absence(case.root, editorial)
        for post_id in (first_id, sibling_id):
            case.client.update_post(post_id, {
                "title": editorial["seo"]["title"], "content": {"raw": editorial["cleaned_html"]},
                "featured_media": 0,
                "meta": {"original_link": source_url, "_hermes_state": "new"},
            })
        before = case.client.get_post(first_id)
        config = _automatic_pipeline_config(case, source, first_id)
        batch_id = prefix + "-real-rest"
        monkeypatch.setenv("HERMES_SESSION_ID", batch_id)
        prepared = prepare_batch(case.client, config, case.root, [first_id, sibling_id], batch_id=batch_id)
        assert prepared["prepared"] == 2, prepared
        generated = {"batch_id": batch_id, "results": [
            {"post_id": post_id, "status": "ok", "editorial": editorial}
            for post_id in (first_id, sibling_id)
        ]}
        media = build_media_resolve_batch_input(generated, case.root)
        requests = load_media_resolve_batch(media["path"])["posts"]
        candidates = discover_article_source_candidates(
            source_url, subject="Hollow Knight Silksong", limit=8, stats={},
            url_policy="off", root=case.root,
        )
        assert len(candidates) == 3
        candidates.sort(key=lambda row: "key-art" not in row["direct_image_url"])
        manifest = Path(media["path"]).with_name("media.manifest.json")
        manifest.write_text(json.dumps({
            "batch_id": batch_id, "posts": [
                {**request, "candidates": [{**row, "verdict": "deterministic_match"} for row in candidates]}
                for request in requests
            ],
        }))
        output = manifest.with_name("editorial.output.json")
        output.write_text(json.dumps(generated))

        def load_batch():
            batch = resolve_batch_editorial_defaults(
                case.client, load_editorial_batch(output), root=case.root, config=config,
            )
            return merge_media_manifest_into_editorial(batch, manifest)[0]

        require = ApplyBudget.require
        upload_boundaries = 0
        uploads = []
        upload_media = case.client.upload_media

        def count_upload(*args, **kwargs):
            asset = upload_media(*args, **kwargs)
            uploads.append(asset["id"])
            return asset

        monkeypatch.setattr(case.client, "upload_media", count_upload)

        def defer_second_upload(self, phase, *, requests=1):
            nonlocal upload_boundaries
            if self.has_sibling and phase == "inline_upload":
                upload_boundaries += 1
                if upload_boundaries == 2:
                    raise ApplyDeferred(phase)
            return require(self, phase, requests=requests)

        if soft_cutoff:
            original_deadline = ApplyBudget.media_deadline

            def consume_media_window(self):
                # After the first actual attachment upload, model a fully
                # consumed acquisition window without consuming writer reserve.
                return time.monotonic() if self.has_sibling and uploads else original_deadline(self)

            monkeypatch.setattr(ApplyBudget, "media_deadline", consume_media_window)
        else:
            monkeypatch.setattr(ApplyBudget, "require", defer_second_upload)
        first = _apply_editorial_batch(
            case.client, config, case.root, load_batch(), compact=False,
            apply_deadline=time.monotonic() + (300 if soft_cutoff else 180),
        )
        if soft_cutoff:
            partial, sibling = first["posts"]
            assert (partial["status"], sibling["status"]) == ("partial", "ready"), first
            assert any(row.get("reason_code") == "media_apply_budget_exhausted"
                       for row in partial["media_plan_results"])
            retained_id = uploads[0]
            assert len(uploads) == 4  # One retained asset, three for sibling.
            manifest = partial["partial"]
            retained_ids = {row["media_id"] for row in manifest["accepted_media"]}
            if manifest["featured"].get("media_id"):
                retained_ids.add(manifest["featured"]["media_id"])
            assert retained_id in retained_ids
            assert case.client.get_media(retained_id)["id"] == retained_id
            after = case.client.get_post(first_id)
            assert after["status"] == "pending" and after["meta"]["_hermes_state"] == "partial"
            assert not after["meta"].get("_hermes_ready_hash")
            assert case.client.get_post(sibling_id)["meta"]["_hermes_state"] == "ready"
            assert json.loads((case.root / "work/locks" / f"{first_id}.lock").read_text())["released"] is True
            case.observations.append({
                "scenario": "v1_media_budget_cutoff", "post_id": first_id,
                "retained_media_id": retained_id, "sibling_ready_post_id": sibling_id,
                "no_fake_ready": True, "actual_uploads": len(uploads),
            })
            return
        assert [row["status"] for row in first["posts"]] == ["deferred", "ready"], first
        assert first["continuation"] == {"action": "continue_distinct_if_admitted",
                                          "local_deferred_post_ids": [first_id],
                                          "reconcile_before_retry_post_ids": [first_id], "cycle_stop": False}
        after = case.client.get_post(first_id)
        assert _snapshot(after) == _snapshot(before) and after["meta"] == before["meta"]
        checkpoint = case.root / "backups" / str(first_id) / "editorial.partial.json"
        progress = json.loads(checkpoint.read_text())["v1_media_progress"]
        assert not progress["intents"] and len(progress["rows"]) == 1, progress
        retained = progress["rows"][0]
        assert case.client.get_media(retained["media_id"])["source_url"] == retained["media_url"]
        assert len(uploads) == 4 and uploads[0] == retained["media_id"]
        assert json.loads((case.root / "work/locks" / f"{first_id}.lock").read_text())["released"] is True
        assert case.client.get_post(sibling_id)["meta"]["_hermes_state"] == "ready"

        monkeypatch.setattr(ApplyBudget, "require", require)
        # Loss of a retained-attachment read between sessions is not proof
        # of a new deficit. Keep the exact progress, and allow a later clean
        # preparation to request only what actually remains.
        from unicornio_editor.wordpress import WordPressError

        checkpoint_bytes = checkpoint.read_bytes()
        read_media = case.client.get_media

        def transient_media_read(media_id, **kwargs):
            if media_id == retained["media_id"]:
                raise WordPressError("temporary retained-attachment read failure", status_code=503)
            return read_media(media_id, **kwargs)

        failed_id = batch_id + "-read-unavailable"
        monkeypatch.setenv("HERMES_SESSION_ID", failed_id)
        with monkeypatch.context() as transient:
            transient.setattr(case.client, "get_media", transient_media_read)
            interrupted_prepare = prepare_batch(case.client, config, case.root, [first_id], batch_id=failed_id)
        assert interrupted_prepare["prepared"] == 0, interrupted_prepare
        assert interrupted_prepare["items"][0]["error_code"] == "retained_media_read_unavailable"
        assert json.loads(Path(interrupted_prepare["editorial_input"]).read_text())["posts"] == []
        assert checkpoint.read_bytes() == checkpoint_bytes
        assert len(uploads) == 4
        unchanged = case.client.get_post(first_id)
        assert _snapshot(unchanged) == _snapshot(after) and unchanged["meta"] == after["meta"]
        assert json.loads((case.root / "work/locks" / f"{first_id}.lock").read_text())["released"] is True

        retry_id = batch_id + "-retry"
        monkeypatch.setenv("HERMES_SESSION_ID", retry_id)
        prepared_retry = prepare_batch(case.client, config, case.root, [first_id], batch_id=retry_id)
        assert prepared_retry["prepared"] == 1, prepared_retry
        retry_generated = {"batch_id": retry_id, "results": [
            {"post_id": first_id, "status": "ok", "editorial": editorial},
        ]}
        retry_input = build_media_resolve_batch_input(retry_generated, case.root)
        retry_request, = load_media_resolve_batch(retry_input["path"])["posts"]
        assert retry_request["needed"] == 2, retry_request
        assert retained["media_id"] in retry_request["existing_media_ids"]
        remaining = [row for row in candidates if row["direct_image_url"] != retained["direct_image_url"]]
        retry_manifest = Path(retry_input["path"]).with_name("media.manifest.json")
        retry_manifest.write_text(json.dumps({"batch_id": retry_id, "posts": [{
            **retry_request, "candidates": [{**row, "verdict": "deterministic_match"} for row in remaining],
        }]}))
        retry_output = retry_manifest.with_name("editorial.output.json")
        retry_output.write_text(json.dumps(retry_generated))
        retry_batch = resolve_batch_editorial_defaults(
            case.client, load_editorial_batch(retry_output), root=case.root, config=config,
        )
        retry_batch, assembled = merge_media_manifest_into_editorial(retry_batch, retry_manifest)
        assert assembled["assembled"] == 1, json.dumps(assembled, ensure_ascii=False)
        retry = _apply_editorial_batch(
            case.client, config, case.root, retry_batch, compact=False, apply_deadline=time.monotonic() + 180,
        )
        retry_result, = retry["posts"]
        assert retry_result["status"] == "ready", json.dumps(retry_result, ensure_ascii=False, default=str)[:3000]
        assert len(uploads) == 6  # Only the two assets not already verified.
        replay = _apply_editorial_batch(
            case.client, config, case.root, retry_batch, apply_deadline=time.monotonic() + 180,
        )
        assert replay["posts"][0]["status"] == "noop" and len(uploads) == 6
        assert case.client.get_post(sibling_id)["meta"]["_hermes_state"] == "ready"
        completed = case.client.get_post(first_id)
        ready_manifest = parse_manifest(completed["meta"]["_hermes_ready_manifest"])
        assert manifest_matches(
            completed, ready_manifest, completed["meta"]["_hermes_ready_hash"], policy_version=config.policy_version,
        )
        url = retained["media_url"]
        body = completed["content"]["raw"]
        assert completed["status"] == "pending"
        if retained.get("featured"):
            assert completed["featured_media"] == retained["media_id"]
        else:
            assert body.count(url) == 1
        case.observations.append({
            "scenario": "v1_apply_time_deferral",
            "post_id": first_id, "retained_media_id": retained["media_id"],
            "released_lock": True, "sibling_ready_post_id": sibling_id, "ready_readback": True,
        })


def test_v1_blocked_generation_records_local_disposition_and_continues(wordpress_e2e_case, monkeypatch, capsys):
    from unicornio_editor import cli, editorial_provider, session_budget

    case = wordpress_e2e_case
    blocked_id = case.post_id("v1_blocked_chain_first")
    retry_id = case.post_id("v1_blocked_chain_retry")
    next_id = case.post_id("v1_blocked_chain_next")
    with ControlledSource() as source:
        ready = _automatic_pipeline_editorial()
        short = "<p>O estúdio apresentou detalhes confirmados sobre as plataformas e a nova aventura.</p>"
        for pid in (blocked_id, retry_id, next_id):
            case.client.update_post(pid, {
                "title": f"Notícia de teste editorial {pid}", "content": {"raw": short},
                "featured_media": 0, "meta": {"original_link": f"{source.base_url}/article", "_hermes_state": "new"},
            })
        cfg = _automatic_pipeline_config(case, source, next_id)
        before = {pid: case.client.get_post(pid) for pid in (blocked_id, retry_id)}
        monkeypatch.setenv("HERMES_SESSION_ID", "blocked-chain-rest")
        prepared = prepare_batch(case.client, cfg, case.root, [blocked_id, retry_id],
                                 batch_id="blocked-chain-rest")
        assert prepared["prepared"] == 2
        input_file = Path(prepared["editorial_input"])
        input_sha = hashlib.sha256(input_file.read_bytes()).hexdigest()
        output = input_file.with_name("editorial.output.json")
        output.write_text(json.dumps({
            "schema_version": 1, "batch_id": prepared["batch_id"], "source_input_sha256": input_sha,
            "results": [
                {"post_id": blocked_id, "status": "ok", "editorial": {**ready, "cleaned_html": short}},
                {"post_id": retry_id, "status": "needs_retry", "reason": "Dados verificáveis insuficientes"},
            ],
        }))
        editorial_provider._write_editorial_output_integrity(
            output, batch_id=prepared["batch_id"], input_sha256=input_sha,
        )
        monkeypatch.setattr(cli, "_carregar_env_do_projeto", lambda: None)
        monkeypatch.setattr(cli, "load_config", lambda: cfg)
        monkeypatch.setattr(cli, "WordPressClient", lambda *_: case.client)
        monkeypatch.setattr(editorial_provider, "urlopen", lambda *_a, **_k: pytest.fail("provider replay"))
        monkeypatch.setattr(cli, "apply_editorial", lambda *_a, **_k: pytest.fail("implicit writer"))
        rc = cli.main(["editorial-generate-batch", str(input_file), "--finalize-blocked", "--root", str(case.root)])
        captured = capsys.readouterr()
        assert rc == 0, captured.err
        generated = json.loads(captured.out)
        assert generated["media_input"]["status"] == "blocked"
        assert generated["provider_requests"] == 0 and generated["next_step"] is None
        report = generated["blocked_disposition"]["report"]
        assert generated["blocked_disposition"]["status"] == "recorded", report
        assert [(r["post_id"], r["status"]) for r in report["posts"]] == [
            (blocked_id, "preflight_blocked"), (retry_id, "needs_retry"),
        ]
        assert report["posts"][0]["error_code"] == "insufficient_substantive_paragraphs"
        assert report["session"]["posts_touched_count"] == 0
        for pid in before:
            actual = case.client.get_post(pid)
            assert _snapshot(actual) == _snapshot(before[pid])
            assert actual["meta"] == before[pid]["meta"]
        assert (case.root / "backups" / str(retry_id) / "editorial.defer.json").exists()
        assert not input_file.with_name("media.input.json").exists()
        assert prepare_batch(case.client, cfg, case.root, [next_id])["prepared"] == 1
        assert session_budget.status(case.root, cfg)["posts_touched_count"] == 0
        case.observations.append({
            "scenario": "v1_blocked_generation_continues",
            "blocked_post_id": blocked_id, "retry_post_id": retry_id, "next_post_id": next_id,
            "blocked_wp_unchanged": True, "retry_wp_unchanged": True,
            "next_prepared": True, "posts_touched": 0, "provider_requests": 0,
        })
