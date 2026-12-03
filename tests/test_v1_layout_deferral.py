"""Bounded layout refusal deferral; no WordPress writes or apply-slot charge."""
import json
from datetime import datetime, timedelta, timezone

from test_batch import BatchClient, _post
from unicornio_editor.batch import prepare_batch
from unicornio_editor.cli import _apply_editorial_batch
from unicornio_editor.config import Config
from unicornio_editor.retry_policy import v1_deferral
from unicornio_editor.workflow import _post_write_guard_signature


def _fixture(root, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", "layout-deferral-test")
    cfg = Config("wordpress", "https://wp.test", "/wp-json/wp/v2", dry_run=False)
    post = _post(177, "Notícia sobre lançamento de videogame")
    post["modified_gmt"] = "2026-12-01T17:00:00"
    client = BatchClient({177: post})
    prepared = prepare_batch(client, cfg, root, [177], batch_id="layout-test")
    assert prepared["prepared"] == 1
    batch = {"schema_version": 1, "batch_id": "layout-test", "items": [{
        "post_id": 177, "status": "ok", "editorial": {},
        "media_assembly_error": {
            "error_code": "insufficient_substantive_paragraphs",
            "reason": "not enough substantive paragraphs",
            "layout_signature": "b" * 64,
        },
    }]}
    return client, cfg, post, batch


def test_structural_retry_is_bounded_and_revision_scoped(tmp_path, monkeypatch):
    client, cfg, post, batch = _fixture(tmp_path, monkeypatch)
    original = json.dumps(post, sort_keys=True)
    result = _apply_editorial_batch(client, cfg, tmp_path, batch)
    assert result["posts"][0]["status"] == "preflight_blocked"
    assert result["posts"][0]["not_before"]
    assert result["session"]["posts_touched"] == []
    assert json.dumps(post, sort_keys=True) == original
    marker = tmp_path / "backups/177/editorial.defer.json"
    saved = marker.read_bytes()
    receipt = json.loads(saved)
    recorded = datetime.fromisoformat(receipt["recorded_at"])
    expires = datetime.fromisoformat(receipt["not_before"])
    assert 0 < (expires - recorded).total_seconds() <= 1800
    assert receipt["structure_signature"] == "b" * 64
    assert v1_deferral(tmp_path, post, digest=_post_write_guard_signature)
    _apply_editorial_batch(client, cfg, tmp_path, batch)
    assert marker.read_bytes() == saved
    assert not v1_deferral(tmp_path, post, digest=_post_write_guard_signature,
                           now=datetime.now(timezone.utc) + timedelta(minutes=31))
    post["content"]["raw"] += "<p>Conteúdo editorial corrigido na mesma revisão.</p>"
    assert not v1_deferral(tmp_path, post, digest=_post_write_guard_signature)
    post["content"]["raw"] = json.loads(original)["content"]["raw"]
    latest = tmp_path / "backups/177/prepared.json"
    preparation = json.loads(latest.read_text())
    latest.write_text(json.dumps({**preparation, "queue_batch_id": "replacement-batch"}))
    assert not v1_deferral(tmp_path, post, digest=_post_write_guard_signature)


def test_dry_run_and_stale_revision_do_not_defer(tmp_path, monkeypatch):
    client, cfg, post, batch = _fixture(tmp_path, monkeypatch)
    marker = tmp_path / "backups/177/editorial.defer.json"
    result = _apply_editorial_batch(client, cfg, tmp_path, batch, dry_run=True)
    assert result["posts"][0]["status"] == "preflight_blocked"
    assert not marker.exists()
    post["modified_gmt"] = "2026-12-02T18:00:00"
    result = _apply_editorial_batch(client, cfg, tmp_path, batch)
    assert result["posts"][0]["stale"]
    assert not marker.exists()
