from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from unicornio_editor.batch import load_editorial_batch, prepare_batch
from unicornio_editor.cli import _apply_editorial_batch
from unicornio_editor.config import Config
from unicornio_editor.editorial_provider import _normalize_output
from unicornio_editor.retry_policy import potential_v1_deferral
from unicornio_editor.wordpress import WordPressClient, WordPressError


def _post(post_id, title):
    return {
        "id": post_id, "status": "pending", "title": {"raw": title},
        "content": {"raw": "<p>Texto de origem, com o fato principal e fonte.</p>"},
        "meta": {"original_link": f"https://source.example/{post_id}"},
        "modified_gmt": "2026-12-09T01:00:00", "featured_media": 0,
    }


def _published(post_id, *, status="publish"):
    return {
        "id": post_id, "status": status,
        "title": {"rendered": "Remake de Zelda: Ocarina of Time roda no PC"},
        "excerpt": {"rendered": "<p>Lichii executa o remake no PC no dia do lançamento.</p>"},
        "link": f"https://wp.test/?p={post_id}", "date_gmt": "2026-11-28T03:00:42",
    }


def test_wordpress_coverage_is_bounded_and_read_only():
    client = WordPressClient(Config("wordpress", "https://wp.test", "/wp-json/wp/v2"))
    with patch.object(client, "_request", return_value=[_published(9), _published(8, status="draft")]) as read:
        assert [post["id"] for post in client.search_published_coverage("zelda ocarina time")] == [9]
    args = read.call_args.args
    assert args[:2] == ("GET", "/posts")
    assert args[2] == {
        "context": "view", "status": "publish", "search": "zelda ocarina time",
        "search_columns[0]": "post_title", "per_page": 4,
        "orderby": "relevance", "_fields": "id,status,title,excerpt,date_gmt,link",
    }
    assert read.call_args.kwargs == {"timeout": 2.0}


def test_duplicate_review_is_bound_before_media_keeps_sibling_and_does_not_write(tmp_path):
    cfg = Config("wordpress", "https://wp.test", "/wp-json/wp/v2", dry_run=False)
    client = Mock()
    posts = {
        1: _post(1, "Zelda: Ocarina of Time Remake roda em emulador"),
        2: _post(2, "Zelda: Ocarina of Time ganha nova atualização"),
    }
    client.get_post.side_effect = posts.__getitem__
    client.search_published_coverage.return_value = [
        _published(9), _published(1), _published(8, status="draft"), _published(9),
    ]
    prepared = prepare_batch(client, cfg, tmp_path, [1, 2], batch_id="coverage-test")
    context = json.loads((tmp_path / "work/batches/coverage-test/editorial.input.json").read_text())
    first, second = context["posts"]
    assert prepared["prepared"] == 2 and [r["post_id"] for r in first["published_coverage"]] == [9]
    assert second["published_coverage"][0]["post_id"] == 9
    assert first["published_coverage"][0]["summary"].startswith("Lichii")
    assert client.search_published_coverage.call_args.args == ("zelda ocarina time",)

    editorial = {
        "title": None, "cleaned_html": None, "seo": None,
        "site_relevance": {"decision": "process", "confidence": 1, "reason": "fonte",
                           "matched_topics": ["games"]},
        "media_plan": [], "needs_trailer": False, "trailer_url": None, "game_name": None,
    }
    raw = {"batch_id": "coverage-test", "results": [
        {"post_id": 1, "status": "needs_retry", "retry_kind": "facts", "reason": "same_event:9"},
        {"post_id": 2, "status": "ok", "editorial": editorial},
    ]}
    normalized = _normalize_output(
        raw, batch_id="coverage-test", post_ids={1, 2}, min_confidence=0.8,
        source_facts={1: first, 2: second},
    )
    path = tmp_path / "result.json"
    path.write_text(json.dumps(normalized))
    batch = load_editorial_batch(path)
    assert batch["items"][0]["failure_class"] == "duplicate_coverage_review"
    assert batch["items"][1]["status"] == "ok"
    with patch("unicornio_editor.cli.apply_editorial", return_value={"status": "ready", "post_id": 2}) as apply:
        applied = _apply_editorial_batch(client, cfg, tmp_path, batch)
    assert applied["posts"][0]["related_published_id"] == 9
    assert applied["posts"][0]["error_code"] == "duplicate_coverage_review"
    assert applied["posts"][0]["wordpress_changed"] is False
    assert apply.call_args.args[3] == 2
    assert potential_v1_deferral(tmp_path, posts[1])["reason_code"] == "duplicate_coverage_review"
    assert not potential_v1_deferral(tmp_path, {**posts[1], "modified_gmt": "2026-12-09T02:00:00"})
    client.update_post.assert_not_called()


def test_coverage_lookup_error_keeps_the_entire_batch_eligible(tmp_path):
    cfg = replace(Config("wordpress", "https://wp.test", "/wp-json/wp/v2"), dry_run=True)
    client = Mock()
    client.get_post.side_effect = lambda pid: _post(pid, "Zelda: Ocarina of Time Remake")
    client.search_published_coverage.side_effect = [WordPressError("timeout"), [_published(9)]]
    prepared = prepare_batch(client, cfg, tmp_path, [1, 2])
    assert prepared["prepared"] == 2
    first, second = prepared["items"]
    assert first["coverage_lookup"] == "unavailable" and first["coverage_candidate_ids"] == []
    assert second["coverage_lookup"] == "checked" and second["coverage_candidate_ids"] == [9]


@pytest.mark.parametrize("reason, override", [
    ("same_event:99", {}), ("same_event:9 outside schema", {}),
    ("same_event:9", {"media_only_resume": {"game_name": "Zelda"}}),
])
def test_unsupplied_or_resumed_claim_is_not_classified_as_duplicate(reason, override):
    source = {"published_coverage": [{"post_id": 9, "title": "Zelda", "summary": "Resumo"}], **override}
    normalized = _normalize_output(
        {"batch_id": "b-test", "results": [
            {"post_id": 1, "status": "needs_retry", "retry_kind": "facts", "reason": reason},
        ]}, batch_id="b-test", post_ids={1}, min_confidence=0.8, source_facts={1: source},
    )
    assert normalized["results"][0]["failure_class"] == "editorial_content_retry"
    assert not normalized["results"][0]["reason"].startswith("same_event:")
