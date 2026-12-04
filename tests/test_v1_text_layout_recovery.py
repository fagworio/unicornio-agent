"""Replay V1 editorial formatting failures without production or providers."""

import io
import json
from pathlib import Path

import pytest

from unicornio_editor import editorial_provider
from unicornio_editor.batch import batch_directory, normalize_batch_editorial_copy, prepare_batch
from unicornio_editor.config import Config
from unicornio_editor.content_quality import (
    ContentQualityError,
    normalize_editorial_dashes,
    validate_content_quality,
)
from test_v1_multi_game_media import Client, PARAGRAPH, post, result


def test_normalization_replaces_only_editorial_prose_and_is_idempotent():
    body = (
        '<!-- WP marker — intact -->'
        '<p title="5 > 4 — preserve">Revisão &mdash; final &#8211; do projeto &#x2014; hoje.</p>'
        '<a href="https://source.example/a–b?q=1&amp;r=2">Veja — também.</a>'
        '<p>Link https://source.example/a–b preservado.</p>'
        '<code>x — y</code><pre>2024–2026</pre>'
    )
    expected = (
        '<!-- WP marker — intact -->'
        '<p title="5 > 4 — preserve">Revisão  -  final  -  do projeto  -  hoje.</p>'
        '<a href="https://source.example/a–b?q=1&amp;r=2">Veja  -  também.</a>'
        '<p>Link https://source.example/a–b preservado.</p>'
        '<code>x — y</code><pre>2024–2026</pre>'
    )
    repaired = normalize_editorial_dashes(body, prose_only=True)
    assert repaired == expected
    assert normalize_editorial_dashes(repaired, prose_only=True) == repaired


@pytest.mark.parametrize("protected_key", ["partial_resume", "v1_media_progress"])
def test_verified_retry_copy_is_not_rewritten(tmp_path, protected_key):
    directory = batch_directory(tmp_path, "retry-case")
    directory.mkdir(parents=True)
    body = "<p>Solar Quest — detalhes confirmados no anúncio original.</p>"
    context = {"batch_id": "retry-case", "post_id": 2, protected_key: {"body": body}}
    (directory / "post-2.json").write_text(json.dumps(context), encoding="utf-8")
    item = result(2, body, "Solar Quest")
    batch = {"batch_id": "retry-case", "results": [item]}
    normalize_batch_editorial_copy(batch, tmp_path)
    assert item["editorial"]["cleaned_html"] == body
    assert not item.get("normalizations")


def test_batch_generation_preflights_bad_layout_and_sanitizes_healthy_sibling(tmp_path, monkeypatch):
    # Neither post is safe to plan from the original one-paragraph body.
    # The draft of the second supplies the needed lead and slots.
    client = Client([post(1, PARAGRAPH), post(2, PARAGRAPH)])
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2", v1_original_cover_only=True)
    preparation = prepare_batch(client, config, tmp_path, [1, 2])
    envelope = json.loads(Path(preparation["editorial_input"]).read_text(encoding="utf-8"))
    assert preparation["prepared"] == 2
    for row in envelope["posts"]:
        diagnostic = row["requirements"]["editorial_structure"]
        assert diagnostic["minimum_substantive_lead_paragraphs"] == 2
        assert diagnostic["minimum_paragraphs_for_layout"] == 5
        assert diagnostic["paragraph_count"] == 1
        assert "required_inline_images" not in row["requirements"]["media_stage"]

    healthy = (
        PARAGRAPH.replace("importante", "importante — Solar Quest —") + PARAGRAPH * 4
    )
    replies = [result(1, PARAGRAPH, None), result(2, healthy, None)]
    for row in replies:
        row["editorial"]["seo"] = None
    fake_response = {
        "choices": [{"message": {"content": json.dumps({
            "batch_id": preparation["batch_id"],
            "results": replies,
        })}}],
    }
    calls = []

    def mock_response(request, **_kwargs):
        calls.append(request)
        return io.BytesIO(json.dumps(fake_response).encode())

    monkeypatch.setattr(editorial_provider, "urlopen", mock_response)
    completed = editorial_provider.generate_editorial_batch(
        preparation["editorial_input"], root=tmp_path, api_key="test",
        base_url="http://model.test", model="test", emit_media_input=True,
    )
    persisted = json.loads(Path(completed["output"]).read_text(encoding="utf-8"))
    assert completed["media_input"]["blocked_posts"][0]["post_id"] == 1
    assert completed["media_input"]["blocked_posts"][0]["error_code"] == "insufficient_substantive_paragraphs"
    assert [row["post_id"] for row in completed["media_input"]["posts"]] == [2]
    second = persisted["results"][1]
    assert second["normalizations"] == ["editorial_dashes_normalized"]
    options = {"title": "Solar Quest", "focus_keyword": "Solar Quest", "matched_topics": ["games"]}
    with pytest.raises(ContentQualityError, match="em/en dashes"):
        validate_content_quality(healthy, **options)
    assert validate_content_quality(second["editorial"]["cleaned_html"], **options)["passed"]

    replay = editorial_provider.generate_editorial_batch(
        preparation["editorial_input"], root=tmp_path, api_key="test",
        base_url="http://model.test", model="test", emit_media_input=True,
    )
    assert replay["cached_output"] is True
    assert len(calls) == 1
    assert replay["media_input"]["blocked_posts"] == completed["media_input"]["blocked_posts"]
    assert all(not fake.updated for fake in client.posts.values())
