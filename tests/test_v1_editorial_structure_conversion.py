"""Regression coverage for V1 structural preparation, without providers."""
import json
import re
from pathlib import Path

import pytest

from unicornio_editor.batch import (
    _model_facing_context, _plan_v1_normal_inline, build_media_resolve_batch_input,
    prepare_batch, resolve_batch_editorial_defaults,
)
from unicornio_editor.config import Config
from test_v1_multi_game_media import Client, post
from unicornio_editor.media.inserter import MediaInsertionError

SENTENCE = (
    "O estúdio apresentou detalhes confirmados sobre a nova temporada, as plataformas "
    "compatíveis e as mudanças que chegam ao videogame no próximo mês."
)
SHORT = f"<p>{SENTENCE}</p>"
LONG = f"<p>{' '.join([SENTENCE] * 3)}</p>"
PLAN = [{"media_url": f"https://img.test/{i}.webp"} for i in range(4)]


def text_content(html):
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def test_fresh_article_can_split_one_long_paragraph_twice_without_lowering_spacing():
    body = SHORT * 8 + LONG
    repaired, plan, audit = _plan_v1_normal_inline(body, PLAN, allow_restructure=True)
    assert text_content(repaired) == text_content(body)
    assert repaired.count("<p>") == 11
    assert [row["paragraph_index"] for row in plan] == [1, 4, 7, 10]
    assert audit["original_paragraphs"] == 9
    assert audit["final_paragraphs"] == 11
    assert audit["original_words"] == audit["final_words"]
    assert len(audit["splits"]) == 2


@pytest.mark.parametrize("body, allow", [
    (SHORT * 8 + LONG, False),
    (SHORT * 8 + LONG.replace("<p>", '<p id="source">'), True),
    (SHORT * 8 + LONG + '<img src="https://img.test/keep.webp">', True),
    (SHORT * 8 + "[" + LONG + "[/opaque]", True),
])
def test_structural_safety_boundaries_remain_closed(body, allow):
    with pytest.raises(MediaInsertionError, match="insufficient") as error:
        _plan_v1_normal_inline(body, PLAN, allow_restructure=allow)
    assert error.value.code == "insufficient_paragraph_slots"


def test_project_list_mismatch_but_not_image_quota_to_editorial_model():
    body = "".join(f"<h2>{i}. Jogo {i}</h2>{SHORT}" for i in range(1, 14))
    context = {
        "title": "7 jogos para jogar no fim de semana",
        "cleaned_html": body,
        "requirements": {"media_stage": {"required_inline_images": 13}},
    }
    projected = _model_facing_context(context)
    assert projected["requirements"]["editorial_structure"] == {
        "list_items_promised": 7, "list_items_in_prepared_body": 13,
    }
    assert "required_inline_images" not in projected["requirements"]["media_stage"]
    assert "editorial_structure" not in _model_facing_context({
        **context, "title": "13 jogos para jogar no fim de semana",
    })["requirements"]
    assert "editorial_structure" not in _model_facing_context({
        **context, "partial_resume": {"binding": {"game_name": "Jogo 1"}},
    })["requirements"]


def test_prepare_batch_projects_mismatch_without_mutating_wordpress(tmp_path):
    body = "".join(f"<h2>{i}. Jogo {i}</h2>{SHORT}" for i in range(1, 14))
    source_post = post(1, body)
    source_post["title"] = {"raw": "7 jogos para jogar no fim de semana"}
    client = Client([source_post])
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2")
    prepared = prepare_batch(client, config, tmp_path, [1])
    assert prepared["prepared"] == 1
    envelope = json.loads(Path(prepared["editorial_input"]).read_text())["posts"][0]
    assert envelope["requirements"]["editorial_structure"] == {
        "list_items_promised": 7, "list_items_in_prepared_body": 13,
    }
    assert not client.posts[1].updated
    assert client.get_post(1)["content"]["raw"] == body


def test_retained_slots_disable_structural_rewrite_even_if_requested():
    with pytest.raises(MediaInsertionError) as error:
        _plan_v1_normal_inline(SHORT * 8 + LONG, PLAN, allow_restructure=True, retained_slots=(1,))
    assert error.value.code == "insufficient_paragraph_slots"


@pytest.mark.parametrize(("bad_html", "code"), [
    (SHORT, "insufficient_substantive_paragraphs"),
    (("<p>" + " ".join([SENTENCE.rstrip(".")] * 4) + ".</p>") * 9, "insufficient_paragraph_slots"),
])
def test_generated_layout_blocks_only_bad_post_before_search(tmp_path, bad_html, code):
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2", v1_original_cover_only=True)
    # The initial body has no usable lead for either ID. The advisory cannot
    # reject either before generation, since the generated sibling fixes it.
    client = Client([post(1, SHORT), post(2, SHORT)])
    prepared = prepare_batch(client, config, tmp_path, [1, 2])
    assert prepared["prepared"] == 2
    editorial_input = Path(prepared["editorial_input"])
    input_rows = json.loads(editorial_input.read_text())["posts"]
    assert all(row["requirements"]["editorial_structure"]["advisory"] for row in input_rows)
    for row in input_rows:
        assert "required_inline_images" not in row["requirements"]["media_stage"]

    results = [
        {"post_id": post_id, "status": "ok", "editorial": {
            "site_relevance": {"decision": "process"}, "cleaned_html": body, "media_plan": [],
            "seo": {
                "title": "Mudanças confirmadas para a nova temporada",
                "focus_keyword": "videogame",
                "meta_description": (
                    "O estúdio apresentou detalhes confirmados sobre a nova temporada, "
                    "as plataformas compatíveis e as mudanças que chegam ao videogame no próximo mês."
                ),
            },
        }}
        for post_id, body in [(1, bad_html), (2, SHORT * 5)]
    ]
    batch_id = prepared["batch_id"]
    media = build_media_resolve_batch_input({"batch_id": batch_id, "results": results}, tmp_path)
    blocked = media["blocked_posts"]
    assert [row["post_id"] for row in blocked] == [1]
    assert blocked[0]["error_code"] == code
    assert len(blocked[0]["layout_signature"]) == 64
    assert [row["post_id"] for row in media["posts"]] == [2]
    assert [row["post_id"] for row in json.loads(Path(media["path"]).read_text())["posts"]] == [2]

    # Apply recomputes the same structural decision from the editorial output
    # and the current WP post, including when there is no media manifest.
    applied = resolve_batch_editorial_defaults(
        client, {"batch_id": batch_id, "items": results}, config=config, root=tmp_path,
    )
    assert applied["items"][0]["media_assembly_error"]["layout_signature"] == blocked[0]["layout_signature"]
    assert "media_assembly_error" not in applied["items"][1]
    assert not any(row.updated for row in client.posts.values())


def test_preflight_allows_the_same_conservative_normalization_as_merge(tmp_path):
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2", v1_original_cover_only=True)
    client = Client([post(1, SHORT * 5)])
    prepared = prepare_batch(client, config, tmp_path, [1])
    batch_id = prepared["batch_id"]
    # Six-image word threshold is not reached; nine substantive blocks fit
    # three requests unconditionally but the trusted normalizer can fit four.
    long_sentences = [
        "A nova aventura do estúdio detalha os desafios da exploração durante a viagem pelos diferentes ambientes da região e mostra de forma clara as novas rotas.",
        "O material também confirma as plataformas compatíveis, o papel dos personagens e as ferramentas que o público terá à disposição ao iniciar a jornada.",
    ]
    ordinary_paragraph = " ".join(long_sentences) + " " + SENTENCE
    # Make the original article's HTML ordinary, with more than 600 words.
    splittable = ("<p>" + ordinary_paragraph + "</p>") * 9
    item = {"post_id": 1, "status": "ok", "editorial": {
        "site_relevance": {"decision": "process"}, "cleaned_html": splittable, "media_plan": [],
    }}
    media = build_media_resolve_batch_input({"batch_id": batch_id, "results": [item]}, tmp_path)
    assert media["status"] == "required"
    assert media["posts"][0]["inline_deficit"] == 4
    assert not media.get("blocked_posts")
    # Preflight predicts the safe change but never overwrites the signed model
    # result; the merge still rechecks and binds the actual change to WP.
    assert item["editorial"]["cleaned_html"] == splittable
