"""Regression tests for V1's pre/post-composition image count boundary."""

import json
import re
from dataclasses import replace

import pytest

from unicornio_editor import workflow
from unicornio_editor.batch import build_media_resolve_batch_input
from unicornio_editor.builder import append_canonical_footer
from unicornio_editor.checklist import v1_image_quota
from unicornio_editor.content_quality import word_count
from unicornio_editor.manifest import manifest_matches, parse_manifest
from unicornio_editor.trailer import build_trailer_html
import test_workflow as fixtures


def body(words):
    """Readable PT-BR HTML of an exact size, with layout capacity for six assets."""
    phrase = (
        "A notícia sobre videogame descreve detalhes do lançamento e novidades "
        "nos jogos para os leitores. "
    ).split()
    remaining = words - 3  # H2 below
    q, r = divmod(remaining, 20)
    tokens = (phrase * words)[:remaining]
    paragraphs = []
    for index in range(20):
        length = q + (index < r)
        paragraphs.append("<p>" + " ".join(tokens[:length]) + ".</p>")
        tokens = tokens[length:]
    result = "<h2>Detalhes do lançamento</h2>" + "".join(paragraphs)
    assert word_count(result) == words
    return result


def payload(words=599):
    editorial = fixtures.editorial_payload()
    figures = editorial["cleaned_html"].split("</p>", 1)[1]
    return {**editorial, "cleaned_html": body(words) + figures}


@pytest.mark.parametrize(("words", "required"), [(599, 2), (600, 2), (601, 2), (602, 2),
                                                   (999, 2), (1000, 2), (1001, 4)])
def test_article_bands_are_unchanged_by_generated_media_chrome(words, required):
    original = body(words)
    native_caption = (
        '[caption id="" align="aligncenter" width="800"]'
        '<img src="https://cdn.example/videogame.webp"> Crédito de arquivo e produção[/caption]'
    )
    rendered_caption = (
        '<div id="attachment-42" class="wp-caption aligncenter">'
        '<img src="https://cdn.example/videogame.webp">'
        '<p id="caption-attachment-42" class="wp-caption-text">Crédito renderizado de arquivo</p></div>'
    )
    trailer = build_trailer_html({
        "video_id": "aBcDeFGh012", "title": "Trailer oficial da nova aventura",
        "author_name": "Canal oficial do estúdio",
    })
    decorated = append_canonical_footer(
        '<p class="image-credit">Crédito da imagem destacada</p>'
        + original + native_caption + rendered_caption + trailer,
        "https://source.example/original",
    )
    assert workflow._images_summary(original, "Notícia sobre videogame")["required"] == required
    assert workflow._images_summary(decorated, "Notícia sobre videogame")["required"] == required


def test_listicle_floor_and_editorial_source_mentions_still_count():
    items = "".join(
        f"<h2>{i}. Item {i}</h2><p>Fonte de inspiração para a obra.</p>" for i in range(1, 6)
    )
    rendered = append_canonical_footer(items, "https://source.example/original")
    assert v1_image_quota(rendered, title="Top 5 jogos") == (word_count(items), 5)
    # A normal editorial paragraph is not stripped by a similar CSS class.
    actual = body(599) + '<p class="not-image-credit">Relato de campo.</p>'
    assert v1_image_quota(actual) == (602, 2)


def test_listicle_preserves_original_246_word_floor():
    items = "".join(
        f"<h2>{i}. Jogo {i}</h2><p>Detalhes da obra.</p>" for i in range(1, 6)
    )
    # Listicles remain at max(old word band, item count), not the relaxed V1 quota.
    assert v1_image_quota(items, title="Top 5 jogos")[1] == 5
    assert v1_image_quota(body(1200) + items, title="Top 5 jogos")[1] == 6


def test_exact_602_composed_words_do_not_record_a_false_complete_partial(tmp_path, monkeypatch):
    client = fixtures.FakeClient(fixtures.WorkflowTests().post())
    config = fixtures.WorkflowTests().config(False)
    editorial = payload(592)
    editorial["cleaned_html"] = re.sub(r"<figcaption>.*?</figcaption>", "", editorial["cleaned_html"])
    client.post["title"] = {"raw": editorial["seo"]["title"]}
    composed, _, _ = workflow.compose_final_content(editorial, config, "https://source.example/news")
    assert word_count(editorial["cleaned_html"]) == 592
    assert word_count(composed) == 602
    from unicornio_editor.media import visual_hash

    monkeypatch.setattr(visual_hash, "image_hashes", lambda *_, **__: {})
    result = workflow.apply_editorial(client, config, tmp_path, 42, editorial)
    if result.get("status") == "partial":
        assert (result["partial"]["required"], result["partial"]["completed"], result["partial"]["missing"]) == (2, 2, 0)
        gate = next(item for item in result["checklist"]["items"] if item["name"] == "imagens_no_corpo")
        assert "602 palavras exigem >= 2" in gate["detail"]
    assert result["status"] == "ready", result["checklist"]


def test_compose_and_stale_revalidation_use_same_body_quota(tmp_path, monkeypatch):
    client = fixtures.FakeClient(fixtures.WorkflowTests().post())
    config = fixtures.WorkflowTests().config(False)
    editorial = payload()
    client.post["title"] = {"raw": editorial["seo"]["title"]}
    assert workflow._images_summary(body(599), "Notícia sobre videogame")["required"] == 2
    # Existing captions + canonical source/footer push the display HTML above 600.
    composed, _, _ = workflow.compose_final_content(editorial, config, "https://source.example/news")
    assert word_count(composed) >= 602
    from unicornio_editor.media import visual_hash

    monkeypatch.setattr(visual_hash, "image_hashes", lambda *_, **__: {})
    applied = workflow.apply_editorial(client, config, tmp_path, 42, editorial)
    assert applied["status"] == "ready", applied["checklist"]
    assert applied["images"]["required"] == 2
    post = client.get_post(42)
    assert manifest_matches(post, parse_manifest(post["meta"]["_hermes_ready_manifest"]),
                            post["meta"]["_hermes_ready_hash"], policy_version=config.policy_version)
    # A harmless markup change makes the manifest stale without changing its words.
    post["content"]["raw"] += "\n"
    # A policy-version change guarantees STALE even if a benign newline is normalized.
    outcome = workflow.publish_post(
        client, replace(config, publish_enabled=True, policy_version=config.policy_version + 1),
        tmp_path, 42,
    )
    assert (outcome["status"], outcome["integrity"]) == ("published", "revalidated")
    assert sum(payload.get("status") == "publish" for _, payload in client.updated) == 1


def test_stale_ready_rechecks_live_substantive_words_not_older_editorial(tmp_path, monkeypatch):
    client = fixtures.FakeClient(fixtures.WorkflowTests().post())
    config = fixtures.WorkflowTests().config(False)
    editorial = payload()
    client.post["title"] = {"raw": editorial["seo"]["title"]}
    from unicornio_editor.media import visual_hash

    monkeypatch.setattr(visual_hash, "image_hashes", lambda *_, **__: {})
    applied = workflow.apply_editorial(client, config, tmp_path, 42, editorial)
    assert applied["status"] == "ready", applied["checklist"]
    post = client.get_post(42)
    post["content"]["raw"] = post["content"]["raw"].replace(body(599), body(1002), 1)
    result = workflow.publish_post(client, replace(config, publish_enabled=True), tmp_path, 42)
    assert result["status"] == "blocked"
    gate = next(item for item in result["checklist"]["items"] if item["name"] == "imagens_no_corpo")
    assert gate["status"] == "fail"
    assert "1002 palavras exigem >= 4" in gate["detail"]
    assert not any(payload.get("status") == "publish" for _, payload in client.updated)


def test_stale_partial_quota_does_not_override_retained_coverage(tmp_path):
    editorial = payload(1002)
    html = body(1002)
    editorial["cleaned_html"] = html
    retained = [
        {"media_id": media_id, "media_url": f"https://wp.test/{media_id}.webp",
         "phash": f"{media_id:016x}", "paragraph_index": slot}
        for slot, media_id in ((1, 101), (4, 102))
    ]
    stale = {"required": 2, "completed": 2, "missing": 0}
    coverage, drift = workflow._reconcile_partial_media(html, editorial["seo"]["title"], set(), retained, stored=stale)
    assert (coverage["required"], coverage["valid"], coverage["missing"]) == (4, 2, 2)
    assert drift == {"stored": stale, "derived": {"required": 4, "completed": 2, "missing": 2}}
    batch_id = "quota-retry"
    directory = tmp_path / "work" / "batches" / batch_id
    directory.mkdir(parents=True)
    context = {
        "post_id": 42, "title": editorial["seo"]["title"], "cleaned_html": html,
        "featured": {"action": "ok"},
        "partial_resume": {"body": html, "binding": {"game_name": ""}, "accepted": retained},
        "images": stale,
    }
    (directory / "post-42.json").write_text(json.dumps(context))
    result = build_media_resolve_batch_input({
        "batch_id": batch_id, "results": [{"post_id": 42, "status": "ok", "editorial": editorial}],
    }, tmp_path)
    assert result["status"] == "required", result
    request = result["posts"][0]
    assert (request["required_inline_images"], request["inline_deficit"], request["needed"]) == (4, 2, 2)
    assert request["existing_media_ids"] == [101, 102]
