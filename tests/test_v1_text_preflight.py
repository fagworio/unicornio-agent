"""V1 preflight rejects only known prose defects without altering drafts."""
from copy import deepcopy
import json

import pytest

from unicornio_editor.batch import _model_facing_context, prevalidate_batch_editorial_prose
from unicornio_editor.content_quality import v1_editorial_prose_issue


def editorial(body):
    return {
        "cleaned_html": body, "game_name": "Pharloom",
        "site_relevance": {"decision": "process"},
        "seo": {"title": "Pharloom recebe novidades", "focus_keyword": "Pharloom"},
    }


@pytest.mark.parametrize(("body", "code"), [
    ("<p>Vale ressaltar que Pharloom foi revelado.</p>", "generic_editorial_phrase"),
    ("<p>O estúdio apresentou um jogo novo.</p>", "focus_keyword_mismatch"),
    ("<p>Pharloom — uma nova área foi revelada.</p>", "editorial_dash"),
    ("<p>Pharloom tem uma área nova. " * 125 + "</p>", "descriptive_headings_missing"),
])
def test_blocks_bad_text_but_not_healthy_sibling(tmp_path, body, code):
    directory = tmp_path / "work/batches/test-prose"
    directory.mkdir(parents=True)
    bad = editorial(body)
    good = editorial(
        '<p data-note="nota — interna">Pharloom foi revelado pelo estúdio.</p>'
        '<figure><figcaption>Vale ressaltar que este crédito — declarado aqui.</figcaption></figure>'
    )
    for post_id, payload in enumerate((bad, good), 1):
        (directory / f"post-{post_id}.json").write_text(json.dumps({
            "post_id": post_id, "cleaned_html": payload["cleaned_html"],
        }))
    batch = {"batch_id": "test-prose", "results": [
        {"post_id": 1, "status": "ok", "editorial": bad},
        {"post_id": 2, "status": "ok", "editorial": good},
    ]}
    before = deepcopy(good)
    prevalidate_batch_editorial_prose(batch, tmp_path)
    result, sibling = batch["results"]
    assert result["status"] == "needs_retry"
    assert result["retry_kind"] == "text" and result["retryable"]
    assert result["reason"].startswith(f"editorial_text_preflight:{code}:")
    assert "editorial" not in result
    assert sibling["editorial"] == before and sibling["status"] == "ok"
    assert json.loads((directory / "post-1.json").read_bytes())["cleaned_html"] == body


def test_prepared_progress_distinguishes_text_rework_from_media_only():
    acceptable = editorial("<p>O estúdio apresentou Pharloom.</p>")
    progress = {"resume_draft": acceptable, "rows": [{"media_id": 123, "sha256": "proof"}]}
    envelope = {"post_id": 10, "v1_media_progress": progress, "cleaned_html": acceptable["cleaned_html"]}
    assert _model_facing_context(envelope)["media_only_resume"] == {"game_name": "Pharloom"}
    progress["resume_draft"] = editorial("<p>Vale ressaltar que o estúdio apresentou Pharloom.</p>")
    original = deepcopy(envelope)
    projection = _model_facing_context(envelope)
    assert "media_only_resume" not in projection
    assert projection["requirements"]["editorial_text_preflight"]["keep_game_name"] == "Pharloom"
    assert projection["requirements"]["editorial_text_preflight"]["code"] == "generic_editorial_phrase"
    assert "v1_media_progress" not in projection and envelope == original


def test_unresolved_seo_does_not_manufacture_keyword_failure():
    assert v1_editorial_prose_issue("<p>O release chegou hoje.</p>") is None


def test_staged_ready_write_keeps_reconciliation_path(tmp_path):
    directory = tmp_path / "work/batches/final"
    directory.mkdir(parents=True)
    (directory / "post-1.json").write_text(json.dumps({
        "post_id": 1, "v1_media_progress": {"finalization_pending": True},
    }))
    batch = {"batch_id": "final", "results": [{
        "post_id": 1, "status": "ok", "editorial": editorial("<p>Vale ressaltar que Pharloom foi revelado.</p>"),
    }]}
    before = deepcopy(batch)
    prevalidate_batch_editorial_prose(batch, tmp_path)
    assert batch == before


def test_text_feedback_carries_across_expired_cooldown_not_changed_source(tmp_path):
    from datetime import datetime, timedelta, timezone

    from unicornio_editor.retry_policy import previous_v1_deferral_reason, record_v1_deferral, v1_deferral

    post = {"id": 1, "modified_gmt": "2026-12-11T10:00:00"}
    record_v1_deferral(
        tmp_path, post, batch_id="older", signature="source", reason_code="editorial_text_preflight_editorial_dash",
        delay_minutes=1, now=datetime.now(timezone.utc) - timedelta(minutes=2),
    )
    assert not v1_deferral(tmp_path, post, digest=lambda _: "source")
    assert previous_v1_deferral_reason(tmp_path, post, signature="source").endswith("_editorial_dash")
    assert previous_v1_deferral_reason(tmp_path, post, signature="edited") == ""
    assert previous_v1_deferral_reason(tmp_path, {**post, "modified_gmt": "new"}, signature="source") == ""
    projection = _model_facing_context({"previous_text_preflight": "editorial_dash"})
    assert projection["requirements"]["editorial_text_preflight"]["code"] == "editorial_dash"


@pytest.mark.parametrize(("seo_title", "visible_title", "body", "missing"), [
    ("Guia de Hallownest", "Pharloom recebe novidades", "<p>O estúdio anunciou Pharloom.</p>", ["seo.title"]),
    ("Pharloom recebe novidades", "Guia de Hallownest", "<p>O estúdio mostrou um jogo.</p>", ["body"]),
    ("", "Guia de Hallownest", "<p>O estúdio mostrou um jogo.</p>", ["title", "body"]),
    ("Pharloom em destaque", "Guia de Hallownest", "<p>Pharloom tem uma área nova.</p>", []),
])
def test_keyword_diagnostic_uses_effective_title_and_never_keeps_rejected_text(
    tmp_path, seo_title, visible_title, body, missing,
):
    directory = tmp_path / "work/batches/retry-keyword"
    directory.mkdir(parents=True)
    (directory / "post-1.json").write_text(json.dumps({"post_id": 1}))
    payload = editorial(body)
    payload["title"] = visible_title
    payload["seo"]["title"] = seo_title
    item = {"post_id": 1, "status": "ok", "editorial": payload}
    batch = {"batch_id": "retry-keyword", "results": [item]}
    prevalidate_batch_editorial_prose(batch, tmp_path)
    if missing:
        assert item["error_code"] == "editorial_text_preflight_focus_keyword_mismatch"
        assert item["editorial_text_diagnostic"] == {"focus_keyword_missing_in": missing}
        assert "editorial" not in item
        assert "Pharloom" not in json.dumps(item)
    else:
        assert item["status"] == "ok"
        assert "editorial_text_diagnostic" not in item
        assert item["editorial"] is payload
