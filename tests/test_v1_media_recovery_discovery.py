import hashlib
import json
from dataclasses import replace

import pytest

from unicornio_editor import cli
from unicornio_editor.config import Config
from unicornio_editor.media import search
from unicornio_editor.media.vision_cache import vision_model_identity


def setup_batch(deficit, *, featured=False):
    return {
        "schema_version": 1, "batch_id": "test-recovery-42",
        "posts": [{
            "post_id": 42, "subject": "Metroid Prime", "query": "Metroid Prime",
            "article_title": "Metroid Prime recebe atualização", "needed": deficit,
            "inline_deficit": deficit, "featured_required": featured, "limit": 4,
            "role": "featured" if featured else "inline",
            "existing_media_ids": [7], "existing_media_urls": ["https://wp.test/retained.webp"],
            "excluded_direct_image_urls": ["https://cdn.example/retained.jpg"],
        }],
    }


def candidate(url):
    return {"direct_image_url": url, "engine": "yandex", "usable": True}


@pytest.mark.parametrize("deficit", [1, 2])
def test_recovery_buys_only_deficit_and_ignores_retained_or_rejected_urls(tmp_path, monkeypatch, deficit):
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2", media_source_policy="credit_only")
    rejected = "https://cdn.example/rejected.jpg?token=not-for-logs"
    incomplete = "https://cdn.example/incomplete.jpg"
    current = tmp_path / "backups" / "42"
    current.mkdir(parents=True)
    good = {
        "reason_code": "subject_mismatch", "target_id": "",
        "vision_evidence": {
            "verdict": "reject", "image_role": "inline", "subject": "Metroid Prime",
            "model_identity": vision_model_identity(config.vision_base_url, config.vision_model),
        },
    }
    (current / "apply.latest.json").write_text(json.dumps({
        "post_id": 42, "dry_run": False, "media_plan_results": [
            good | {"candidate_url_sha256": hashlib.sha256(rejected.encode()).hexdigest()},
            good | {"candidate_url_sha256": hashlib.sha256(incomplete.encode()).hexdigest(),
                    "reason_code": "vision_high_detail_pending"},
        ],
    }), encoding="utf-8")
    monkeypatch.setattr(cli, "_reuse_from_library", lambda *_args, **_kwargs: [])
    calls = []
    expected = [incomplete, "https://cdn.example/alternate.jpg"][:deficit]

    def fake_search(queries, **kwargs):
        [query] = queries
        calls.append((query, kwargs["limit"], kwargs["budget_seconds"]))
        urls = ([rejected, "https://cdn.example/retained.jpg"]
                if query == "Metroid Prime" else [rejected, *expected])
        return [{"query": query, "candidates": [candidate(url) for url in urls],
                 "completion_reason": "INCOMPLETE_PROVIDER"}]

    monkeypatch.setattr(search, "search_web_images_batch", fake_search)
    result = cli._resolve_media_batch_dispatch(object(), config, tmp_path, setup_batch(deficit), full=True)
    [row] = result["posts"]
    assert [entry["url"] for entry in row["candidates"]] == expected
    assert all(entry["verdict"] == "vision_pending" for entry in row["candidates"])
    assert row["search"]["queries_attempted"] == 2
    assert row["search"]["completed"] is False
    assert row["search"]["recovery"]["requested"] == deficit
    assert result["economics"]["search_queries"] == 2
    assert calls[1][:2] == ("Metroid Prime imagens oficiais", deficit)
    assert calls[1][2] <= min(30, calls[0][2])
    assert result["vision_items"] == []


@pytest.mark.parametrize("mode", ["first_covers", "out_of_budget", "strict", "featured"])
def test_no_recovery_for_sufficient_or_ineligible_plan(tmp_path, monkeypatch, mode):
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2", media_source_policy="credit_only")
    if mode == "strict":
        config = replace(config, media_source_policy="strict")
    if mode == "out_of_budget":
        config = replace(config, media_operation_timeout_seconds=0)
    monkeypatch.setattr(cli, "_reuse_from_library", lambda *_args, **_kwargs: [])
    calls = []

    def fake_search(queries, **kwargs):
        [query] = queries
        calls.append(query)
        return [{"query": query, "candidates": [candidate("https://cdn.example/good.jpg")]
                 if mode == "first_covers" else [], "completion_reason": "INCOMPLETE_PROVIDER"}]

    monkeypatch.setattr(search, "search_web_images_batch", fake_search)
    cli._resolve_media_batch_dispatch(object(), config, tmp_path, setup_batch(1, featured=mode == "featured"))
    assert calls == ["Metroid Prime"]


def test_recovery_does_not_promote_partial_provider_coverage(tmp_path, monkeypatch):
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2", media_source_policy="credit_only")
    monkeypatch.setattr(cli, "_reuse_from_library", lambda *_args, **_kwargs: [])

    def fake_search(queries, **kwargs):
        [query] = queries
        return [{
            "query": query, "candidates": [],
            "engine_reports": {"yandex": {"failure_kind": "no_results_legitimate"}},
            "completion_reason": "EXHAUSTED_VERIFIED" if query == "Metroid Prime" else "STOPPED_BY_BUDGET",
        }]

    monkeypatch.setattr(search, "search_web_images_batch", fake_search)
    batch = setup_batch(1)
    batch["posts"][0]["engine"] = "yandex"
    [result] = cli._resolve_media_batch_dispatch(object(), config, tmp_path, batch)["posts"]
    progress = result["search"]
    assert progress["recovery"]["completion_reason"] == "STOPPED_BY_BUDGET"
    assert progress["exhausted"] is False
    assert not progress["coverage"]["verified"]
    assert not progress["coverage"]["strategy_complete"]


def test_previous_reject_does_not_cross_target_or_model(tmp_path):
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2", media_source_policy="credit_only")
    [spec] = setup_batch(1)["posts"]
    target = "game-section-2"
    digest = "1" * 64
    current = tmp_path / "backups" / "42"
    current.mkdir(parents=True)
    (current / "apply.latest.json").write_text(json.dumps({
        "post_id": 42,
        "media_plan_results": [{
            "reason_code": "subject_mismatch",
            "target_id": target, "candidate_url_sha256": digest,
            "vision_evidence": {
                "verdict": "reject", "image_role": "inline", "subject": spec["subject"],
                "model_identity": vision_model_identity(config.vision_base_url, config.vision_model),
            },
        }],
    }), encoding="utf-8")
    assert cli._v1_previous_rejected_urls(tmp_path, spec, config) == set()
    assert cli._v1_previous_rejected_urls(tmp_path, spec | {"recovery_target_id": target}, config) == {digest}
    assert cli._v1_previous_rejected_urls(
        tmp_path, spec | {"recovery_target_id": target}, replace(config, vision_model="different"),
    ) == set()
