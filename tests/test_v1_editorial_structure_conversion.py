"""Regression coverage for V1 structural preparation, without providers."""
import json
import re
from pathlib import Path

import pytest

from unicornio_editor.batch import _model_facing_context, _plan_v1_normal_inline, prepare_batch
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
