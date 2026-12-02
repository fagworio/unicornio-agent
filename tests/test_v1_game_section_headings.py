import json
from pathlib import Path

import pytest

from unicornio_editor.media.inserter import restore_game_section_headings

from unicornio_editor import editorial_provider
from unicornio_editor.batch import load_editorial_batch, load_media_resolve_batch, prepare_batch
from unicornio_editor.config import Config
from unicornio_editor.workflow import WorkflowError, apply_editorial

from test_v1_multi_game_media import ALPHA, BETA, AMBIGUOUS, ORDINARY, PARAGRAPH, Client, post, result


def paragraph(name):
    return f"<p>{name} recebeu uma atualização importante do estúdio com mudanças confirmadas para a próxima temporada.</p>"


@pytest.mark.parametrize("heading", ["<h2>Detalhes</h2>", ""])
@pytest.mark.parametrize("source_only", [False, True])
def test_provider_repairs_before_media_and_preserves_retry_integrity(tmp_path, monkeypatch, heading, source_only):
    raw = (heading + paragraph(ALPHA) + PARAGRAPH * 3
           + heading + paragraph(BETA) + PARAGRAPH * 3) if heading else (
        paragraph(ALPHA) + PARAGRAPH * 3 + paragraph(BETA) + PARAGRAPH * 3
    )
    client = Client([post(1, raw)])
    config = Config("wordpress", "http://wp.test", "/wp-json/wp/v2", media_source_policy="credit_only")
    prepared = prepare_batch(client, config, tmp_path, [1])
    fn = Path(prepared["editorial_input"])
    answer = result(1, None if source_only else raw, f"{ALPHA}; {BETA}")
    monkeypatch.setattr(editorial_provider, "hermes_command_available", lambda _: True)
    monkeypatch.setattr(editorial_provider, "call_hermes_oneshot", lambda *a, **k: (
        json.dumps({"batch_id": prepared["batch_id"], "results": [answer]}), {},
    ))
    settings = dict(root=tmp_path, provider="hermes", api_key="", model="synthetic",
                    base_url="https://example.invalid", emit_media_input=True, media_source_policy="credit_only")
    run = editorial_provider.generate_editorial_batch(fn, **settings)
    assert run["media_input"]["status"] == "required", run
    targets = load_media_resolve_batch(run["media_input"]["path"])["posts"][0]["targets"]
    assert {row["subject"] for row in targets if row["role"] == "inline"} == {ALPHA, BETA}
    item = load_editorial_batch(run["output"])["items"][0]
    repaired = item["editorial"]["cleaned_html"]
    prefix = "Detalhes: " if heading else ""
    assert f"<h2>{prefix}{ALPHA}</h2>" in repaired
    assert f"<h2>{prefix}{BETA}</h2>" in repaired
    assert repaired.count(PARAGRAPH) == raw.count(PARAGRAPH)
    assert all(paragraph(name) in repaired for name in (ALPHA, BETA))
    assert item["media_layout_source_signature"] == json.loads(fn.with_name("post-1.json").read_text())["queue_source_signature"]
    snapshot = Path(run["output"]).read_bytes()
    monkeypatch.setattr(editorial_provider, "call_hermes_oneshot", lambda *a, **k: pytest.fail("repeated provider"))
    rerun = editorial_provider.generate_editorial_batch(fn, **settings)
    assert rerun["cached_output"] is True
    assert Path(run["output"]).read_bytes() == snapshot
    assert rerun["media_input"]["posts"] == run["media_input"]["posts"]

    modified = post(1, raw + PARAGRAPH)
    changed_client = Client([modified])
    with pytest.raises(WorkflowError, match="layout source changed"):
        apply_editorial(changed_client, config, tmp_path, 1, item["editorial"],
                        media_layout_source_signature=item["media_layout_source_signature"])
    assert not changed_client.posts[1].updated


@pytest.mark.parametrize("case", [
    "ambiguous", "unverified_source", "incidental", "duplicate_lead",
    "shortcode", "gutenberg", "inline_image", "heading_attrs",
    "mixed_section", "already_valid", "wrong_block",
])
def test_no_change_when_headings_are_unsafe_or_already_bound(case):
    simple = "<h2>Detalhes</h2>" + paragraph(ALPHA) + PARAGRAPH * 3
    second = "<h2>Oferta</h2>" + paragraph(BETA) + PARAGRAPH * 3
    source = ALPHA if case == "unverified_source" else f"{ALPHA}; {BETA}"
    html = {
        "ambiguous": AMBIGUOUS,
        "unverified_source": simple + second,
        "incidental": simple + second.replace(f"{BETA} recebeu", f"O artigo menciona {BETA} e recebeu"),
        "duplicate_lead": paragraph(ALPHA) * 2 + PARAGRAPH + paragraph(BETA) + PARAGRAPH * 4,
        "shortcode": simple + second + "[related id=12]",
        "gutenberg": simple + second.replace("<p>", "<p><!-- wp:shortcode -->", 1),
        "inline_image": simple + second.replace("<p>", "<p><img src='local.webp'>", 1),
        "heading_attrs": simple + second.replace("<h2>", "<h2 id='oferta'>"),
        "mixed_section": simple + second + paragraph(ALPHA),
        "already_valid": ORDINARY,
        "wrong_block": simple + second.replace("<h2>", "<h3>").replace("</h2>", "</h3>"),
    }[case]
    assert restore_game_section_headings(html, [ALPHA, BETA], source_html=source) == html


@pytest.mark.parametrize("guard", ["partial_resume", "v1_media_progress", "nonfresh", "strict", "list"])
def test_preflight_preserves_partial_and_list_inputs(tmp_path, guard):
    from unicornio_editor.batch import batch_directory, normalize_batch_game_headings

    html = "<h2>Detalhes</h2>" + paragraph(ALPHA) + PARAGRAPH * 3 + "<h2>Oferta</h2>" + paragraph(BETA)
    if guard == "list":
        html = html.replace("<h2>Detalhes", "<h2>1. Detalhes").replace("<h2>Oferta", "<h2>2. Oferta")
    item = result(1, html, f"{ALPHA}; {BETA}")
    batch = {"batch_id": "guard-test", "results": [item]}
    title = f"{ALPHA} e {BETA}" if guard != "list" else "Top 2 jogos para conhecer"
    context = {"post_id": 1, "title": title, "source_content": html,
               "queue_source_signature": "1" * 64, "fresh_media_layout_source": True}
    if guard in {"partial_resume", "v1_media_progress"}:
        context[guard] = {"validated": True}
    if guard == "nonfresh":
        context["fresh_media_layout_source"] = False
    folder = batch_directory(tmp_path, batch["batch_id"])
    folder.mkdir(parents=True)
    (folder / "post-1.json").write_text(json.dumps(context))
    normalize_batch_game_headings(batch, tmp_path, media_source_policy="strict" if guard == "strict" else "credit_only")
    assert item["editorial"]["cleaned_html"] == html
    assert "media_layout_source_signature" not in item
