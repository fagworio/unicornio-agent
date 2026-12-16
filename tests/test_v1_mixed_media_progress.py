from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from unicornio_editor import workflow as wf
from unicornio_editor.batch import build_media_resolve_batch_input
from unicornio_editor.wordpress import WordPressError
import test_workflow as fixture


def article():
    return "".join(
        f"<p>{i} O videogame mantém a exploração de cenários verticais e o combate "
        "cuidadoso em áreas distintas, com caminhos, ferramentas, inimigos e armadilhas "
        "que transformam a maneira de avançar por regiões conectadas do mapa.</p>"
        for i in range(36)
    )


class Client(fixture.FakeClient):
    def __init__(self, post):
        super().__init__(post)
        self.assets = {}
        self.results = []

    def get_media(self, media_id):
        if media_id not in self.assets:
            raise WordPressError("deleted", status_code=404, api_code="rest_post_invalid_id")
        return self.assets[media_id]

    def search_media(self, token):
        return [row for row in self.assets.values() if token in row["title"]["rendered"]]


@pytest.fixture
def case(tmp_path, monkeypatch):
    post = fixture.WorkflowTests().post()
    post["featured_media"] = 0
    post["meta"]["_hermes_state"] = "blocked"
    client = Client(post)
    config = fixture.WorkflowTests().config(False)
    editorial = {**fixture.editorial_payload(), "cleaned_html": article(), "game_name": "Hollow Knight Silksong"}
    binaries = {}

    def download(url, path, **_kwargs):
        Path(path).write_bytes(binaries[url])
        return path

    def staged(media_id, progress, *, leave_uncertain=False):
        url = f"https://wp.test/{media_id}.webp"
        binaries[url] = f"test WebP attachment {media_id}".encode()
        row = {
            "status": "accepted", "media_id": media_id, "media_url": url,
            "width": 800, "height": 450, "paragraph_index": 0,
            "alt_text": "Hollow Knight Silksong", "credit_text": "Crédito: exemplo.",
            "sha256": hashlib.sha256(binaries[url]).hexdigest(), "phash": f"{media_id:016x}",
            "visual_verification": {"decision": "INITIAL", "comparisons": []},
        }
        token = progress.begin({k: v for k, v in row.items() if k not in {"media_id", "media_url"}})
        client.assets[media_id] = {
            "id": media_id, "source_url": url, "mime_type": "image/webp",
            "title": {"rendered": f"Imagem [{token}]"},
            "media_details": {"width": 800, "height": 450},
        }
        if not leave_uncertain:
            progress.accepted({**row, "upload_token": token})
        return row

    monkeypatch.setattr(wf, "download_image", download)
    return client, config, tmp_path, post, editorial, staged, binaries


def test_mixed_retains_good_siblings_and_uses_revised_layout_for_deficit(case):
    client, config, root, post, editorial, staged, binaries = case
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    for media_id in (101, 102, 103):
        staged(media_id, progress)
    revised = {**editorial, "cleaned_html": "<p>Uma abertura revista sobre o videogame.</p>" + article()}
    snapshot = wf.verified_v1_media_progress(client, config, root, post)
    rows, cover = wf.place_v1_retained_media(snapshot, revised, title=wf._post_title(post), categories=())
    assert {r["media_id"] for r in rows} == {101, 102, 103}
    assert len({r["paragraph_index"] for r in rows}) == 3
    assert cover is None
    batch_id = "mixed-retry"
    directory = root / "work" / "batches" / batch_id
    directory.mkdir(parents=True)
    def prepare_media():
        context = {
            "post_id": 42, "title": wf._post_title(post), "cleaned_html": article(),
            "featured": {"action": "ok"}, "v1_media_progress": wf.verified_v1_media_progress(client, config, root, post),
        }
        (directory / "post-42.json").write_text(json.dumps(context))
        return build_media_resolve_batch_input({
            "batch_id": batch_id, "results": [{"post_id": 42, "status": "ok", "editorial": revised}],
        }, root)["posts"][0]
    assert prepare_media()["inline_deficit"] == 1
    del client.assets[101]
    assert prepare_media()["inline_deficit"] == 2
    binaries["https://wp.test/102.webp"] = b"bytes changed after approval"
    assert prepare_media()["existing_media_ids"] == [103]
    changed_subject = {**revised, "game_name": "Another Game"}
    assert wf.place_v1_retained_media(
        snapshot, changed_subject, title=wf._post_title(post), categories=(),
    ) == ([], None)
    post["content"]["raw"] += "<p>Human edit to the source article.</p>"
    assert wf.verified_v1_media_progress(client, config, root, post) is None


def test_upload_interruption_is_resolved_by_exact_token_and_bytes(case):
    client, config, root, post, editorial, staged, _ = case
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    staged(101, progress, leave_uncertain=True)
    journal = root / "backups/42/editorial.partial.json"
    original = journal.read_bytes()
    assert wf.verified_v1_media_progress(client, config, root, post)["rows"][0]["media_id"] == 101
    assert journal.read_bytes() == original  # prepare/planning is read-only
    saved = wf.verified_v1_media_progress(client, config, root, post, reconcile_uploads=True)
    assert not saved["intents"]
    assert json.loads(journal.read_text())["v1_media_progress"]["intents"] == {}


def test_unconfirmed_upload_stays_fenced_no_unsafe_adoption(case):
    client, config, root, post, editorial, staged, binaries = case
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    staged(101, progress, leave_uncertain=True)
    binaries["https://wp.test/101.webp"] = b"wrong bytes"
    with pytest.raises(wf.V1PartialResumeError, match="retained_media_upload_uncertain"):
        wf.verified_v1_media_progress(client, config, root, post, reconcile_uploads=True)
    journal = json.loads((root / "backups/42/editorial.partial.json").read_text())
    assert not journal["v1_media_progress"]["rows"]
    assert len(journal["v1_media_progress"]["intents"]) == 1


def test_transient_attachment_read_is_not_counted_as_missing(case, monkeypatch):
    client, config, root, post, editorial, staged, _ = case
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    staged(101, progress)
    def unavailable(_media_id):
        raise WordPressError("upstream unavailable", status_code=503)
    monkeypatch.setattr(client, "get_media", unavailable)
    with pytest.raises(wf.V1PartialResumeError, match="retained_media_read_unavailable"):
        wf.verified_v1_media_progress(client, config, root, post)
    assert len(json.loads((root / "backups/42/editorial.partial.json").read_text())["v1_media_progress"]["rows"]) == 1


@pytest.fixture
def partial_cover_case(case):
    client, config, root, post, editorial, staged, _ = case
    config = replace(config, v1_original_cover_only=True, media_source_policy="credit_only")
    post["meta"]["_hermes_state"] = "partial"
    post["featured_media"] = 7
    editorial["cleaned_html"] = "".join(f"<p>{'videogame ' * 30}</p>" for _ in range(36))
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    rows = [
        {**staged(media_id, progress), "paragraph_index": slot}
        for media_id, slot in zip((101, 102, 103), (1, 7, 13), strict=True)
    ]
    context = {**editorial, "title": wf._post_title(post)}
    for row in rows:
        row["vision_evidence"] = {
            "image_role": "inline", "policy_version": wf.VISION_POLICY_VERSION,
            "status": "MATCH", "verdict": "accept", "confidence": 0.9,
            "image_sha256": row["sha256"], "subject": wf.featured_vision_subject(context),
            "context_key": wf.v1_vision_context_key(context, 42),
            "model_identity": wf.vision_model_identity(config.vision_base_url, config.vision_model),
        }
    cover = {**staged(104, progress), "featured": True, "original_featured_id": 7, "width": 1280, "height": 720}
    client.assets[104]["media_details"] = {"width": 1280, "height": 720}
    progress.record["rows"] = [cover]
    wf._save_draft(root, 42, editorial)
    manifest = {
        "state": "partial", "kind": "media", "required": 4, "completed": 3, "missing": 1,
        "accepted_media": rows, "baseline_inline_urls": [],
        "resume_binding": wf._v1_partial_binding(post, editorial),
        "v1_media_progress": progress.record,
    }
    wf._save_partial_manifest(root, 42, manifest)
    return client, config, root, post, editorial, manifest, case[-1]


@pytest.mark.parametrize("reflow", [False, True])
def test_partial_original_cover_journal_does_not_shadow_verified_inline_checkpoint(partial_cover_case, reflow):
    client, config, root, post, editorial, _, _ = partial_cover_case
    path = root / "backups/42/editorial.partial.json"
    before = path.read_bytes()
    snapshot = wf.verified_v1_media_progress(client, config, root, post)
    batch_id = "partial-cover-shadow"
    directory = root / "work/batches" / batch_id
    directory.mkdir(parents=True)
    (directory / "post-42.json").write_text(json.dumps({
        "post_id": 42, "title": wf._post_title(post), "cleaned_html": editorial["cleaned_html"],
        "featured": {"action": "preserve"}, "v1_media_progress": snapshot,
    }))
    if reflow:
        editorial = {**editorial, "cleaned_html": "<p>O jogo ganhou uma breve abertura.</p>" + editorial["cleaned_html"]}
    request = build_media_resolve_batch_input({
        "batch_id": batch_id,
        "results": [{"post_id": 42, "status": "ok", "editorial": editorial}],
    }, root)["posts"][0]
    assert request["inline_deficit"] == 1
    assert set(request["existing_media_ids"]) == {101, 102, 103, 104}
    assert not request["featured_required"] and path.read_bytes() == before


@pytest.mark.parametrize("reason", ["missing", "changed_bytes", "stale_vision", "wrong_digest"])
def test_cover_bridge_only_drops_the_invalid_asset(partial_cover_case, reason):
    client, config, root, post, _, manifest, binaries = partial_cover_case
    if reason == "missing":
        del client.assets[102]
    elif reason == "changed_bytes":
        binaries["https://wp.test/102.webp"] = b"attachment replaced under the same URL"
    else:
        row = manifest["accepted_media"][1]
        if reason == "stale_vision":
            row["vision_evidence"]["policy_version"] = "stale"
        else:
            row["sha256"] = "0" * 64
        wf._save_partial_manifest(root, 42, manifest)
    snapshot = wf.verified_v1_media_progress(client, config, root, post)
    assert {row["media_id"] for row in snapshot["rows"]} == {101, 103, 104}


def test_cover_bridge_defers_on_transient_attachment_failure(partial_cover_case, monkeypatch):
    client, config, root, post, *_ = partial_cover_case
    read_media = client.get_media
    path = root / "backups/42/editorial.partial.json"
    before = path.read_bytes()

    def unavailable(media_id):
        if media_id == 102:
            raise WordPressError("transient error", status_code=503)
        return read_media(media_id)

    monkeypatch.setattr(client, "get_media", unavailable)
    with pytest.raises(wf.V1PartialResumeError, match="retained_media_read_unavailable"):
        wf.verified_v1_media_progress(client, config, root, post, reconcile_uploads=True)
    assert path.read_bytes() == before


def test_cover_bridge_does_not_reuse_across_source_or_subject_change(partial_cover_case):
    client, config, root, post, editorial, *_ = partial_cover_case
    snapshot = wf.verified_v1_media_progress(client, config, root, post)
    revised = {**editorial, "game_name": "Different game"}
    rows, _ = wf.place_v1_retained_media(snapshot, revised, title=wf._post_title(post), categories=())
    assert not rows
    post["content"]["raw"] += "<p>Alteração real na fonte.</p>"
    assert wf.verified_v1_media_progress(client, config, root, post) is None


def test_cleaner_preserves_named_media_receipt(case):
    import os
    import subprocess

    client, config, root, post, editorial, staged, _ = case
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    staged(101, progress)
    receipt = root / "backups/42/editorial.partial.json"
    expected = receipt.read_bytes()
    os.utime(receipt, (1, 1))
    disposable_snapshot = receipt.with_name("1.json")
    disposable_snapshot.write_text("{}")
    os.utime(disposable_snapshot, (1, 1))
    script = Path(__file__).resolve().parents[1] / "hermes/cleanup-cron.sh"
    subprocess.run(["bash", str(script)], env={**os.environ, "UNICORNIO_AGENT_ROOT": str(root)}, check=True)
    assert not disposable_snapshot.exists()
    assert receipt.read_bytes() == expected


def test_ready_intent_requires_exact_readback_before_cleanup(case):
    client, config, root, post, editorial, staged, _ = case
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    staged(101, progress)
    final_html = "<p>Conteúdo editorial confirmado.</p>"
    manifest = wf.build_ready_manifest(
        post_id=42, content=final_html, featured_media=7, seo=editorial["seo"],
        original_link=wf._original_link(post), editorial=editorial, policy_version=config.policy_version,
    )
    progress.record["ready_manifest"] = manifest
    progress.save()
    post["meta"].update(wf.build_meta(editorial["seo"]))
    post["meta"].update({
        wf.META_STATE: "ready", wf.META_READY_HASH: wf.manifest_hash(manifest),
        wf.META_READY_MANIFEST: wf.serialize_manifest(manifest),
    })
    path = root / "backups/42/editorial.partial.json"
    old = path.read_bytes()
    with pytest.raises(wf.V1PartialResumeError, match="ready_readback_mismatch"):
        wf.apply_editorial(client, config, root, 42, editorial)
    assert path.read_bytes() == old and not client.updated
    post["content"]["raw"] = final_html
    post["featured_media"] = 7
    assert wf.apply_editorial(client, config, root, 42, editorial)["status"] == "noop"
    assert not path.exists() and not client.updated


def test_confirmed_staging_finishes_ready_without_reacquisition(case):
    client, config, root, post, editorial, staged, _ = case
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    staged(101, progress)
    final = "<p>Conteúdo editorial confirmado em duas etapas.</p>"
    manifest = wf.build_ready_manifest(
        post_id=42, content=final, featured_media=7, seo=editorial["seo"],
        original_link=wf._original_link(post), editorial=editorial, policy_version=config.policy_version,
    )
    progress.record.update(ready_manifest=manifest, ready_staged=True)
    progress.save()
    post["content"]["raw"] = final
    post["featured_media"] = 7
    post["meta"].update(wf.build_meta(editorial["seo"]))
    assert wf.verified_v1_media_progress(client, config, root, post)["finalization_pending"]
    result = wf.apply_editorial(client, config, root, 42, editorial)
    assert result["status"] == "ready" and result["final_write_reconciled"]
    assert len(client.updated) == 1 and set(client.updated[0][1]) == {"meta"}
    assert not (root / "backups/42/editorial.partial.json").exists()


def test_headline_staging_keeps_human_title_and_confirms_exact_recovery(case):
    client, config, root, post, editorial, staged, _ = case
    post["title"] = {"raw": "Hollow Knight Silksong em Pharloom"}
    original_signature = wf._post_write_guard_signature(post)
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    staged(101, progress)
    revised_title = "Hollow Knight Silksong: caminhos e combates de Pharloom"
    final = "<p>Conteúdo editorial confirmado em duas etapas.</p>"
    manifest = wf.build_ready_manifest(
        post_id=42, content=final, featured_media=7, seo=editorial["seo"],
        original_link=wf._original_link(post), editorial=editorial, policy_version=config.policy_version,
        display_title=revised_title,
    )
    progress.record.update(ready_manifest=manifest, ready_staged=True)
    progress.save()
    sidecar = root / "backups/42/editorial.partial.json"
    previous = sidecar.read_bytes()
    post["content"]["raw"] = final
    post["featured_media"] = 7
    post["meta"].update(wf.build_meta(editorial["seo"]))

    post["title"]["raw"] = "Título revisto pelo editor"
    with pytest.raises(wf.V1PartialResumeError, match="ready_readback_mismatch"):
        wf.apply_editorial(client, config, root, 42, editorial, headline_source_signature=original_signature)
    assert not client.updated and sidecar.read_bytes() == previous

    post["title"]["raw"] = revised_title
    assert wf.verified_v1_media_progress(client, config, root, post)["finalization_pending"]
    result = wf.apply_editorial(client, config, root, 42, editorial, headline_source_signature=original_signature)
    assert result["status"] == "ready" and result["final_write_reconciled"]
    assert len(client.updated) == 1 and set(client.updated[0][1]) == {"meta"}
    assert wf.apply_editorial(client, config, root, 42, editorial, headline_source_signature=original_signature)["status"] == "noop"
    assert len(client.updated) == 1


def test_headline_proposal_does_not_overwrite_title_edited_after_prepare(case):
    client, config, root, post, editorial, _, _ = case
    post["title"] = {"raw": "Hollow Knight Silksong em Pharloom"}
    signature = wf._post_write_guard_signature(post)
    post["title"]["raw"] = "Título revisto pelo editor"
    result = wf.apply_editorial(
        client, config, root, 42, {**editorial, "title": "Proposta antiga"}, headline_source_signature=signature,
    )
    assert result["status"] == "retry" and result["error_code"] == "headline_source_changed"
    assert result["wordpress_changed"] is False and not client.updated
    assert post["title"]["raw"] == "Título revisto pelo editor"


@pytest.fixture
def partial_with_non_game_subject(case):
    client, config, root, post, editorial, staged, _ = case
    post["meta"].update(_hermes_state="partial", _hermes_media_required=6,
                        _hermes_media_completed=4, _hermes_media_missing=2)
    body = (
        "<p>Arcadia Prime apresenta o Festival Nebulosa neste fim de semana.</p>"
        "<h2>Programação do Festival Nebulosa</h2>" + article()
    )
    post["content"]["raw"] = body
    post["title"] = {"raw": "Arcadia Prime apresenta o Festival Nebulosa"}
    editorial = {
        **editorial, "cleaned_html": body, "game_name": None,
        "seo": {**editorial["seo"], "title": post["title"]["raw"], "focus_keyword": "Arcadia Prime"},
    }
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    assert progress.record["subject"][0] == "arcadia prime"
    for media_id in (101, 102, 103, 104):
        staged(media_id, progress)
    manifest = {
        "state": "partial", "kind": "media", "required": 6, "completed": 4, "missing": 2,
        "accepted_media": progress.record["rows"], "v1_media_progress": progress.record,
        "resume_binding": wf._v1_partial_binding(post, editorial),
    }
    wf._save_draft(root, 42, editorial)
    wf._save_partial_manifest(root, 42, manifest)
    return client, config, root, post, editorial


def test_partial_media_only_inherits_verified_identity_when_model_omits_seo(partial_with_non_game_subject):
    from unicornio_editor.batch import _context_for_post, _model_facing_context, resolve_batch_editorial_defaults

    client, config, root, post, editorial = partial_with_non_game_subject
    context = _context_for_post(
        post=post, prepared={"cleaned_html": editorial["cleaned_html"]}, batch_id="media-identity",
        config=config, client=client, root=root,
    )
    assert context["images"]["valid"] == 4
    assert _model_facing_context(context)["media_only_resume"] == {"game_name": None}
    assert "v1_media_progress" not in _model_facing_context(context)
    path = root / "work/batches/media-identity/post-42.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(context))
    omitted = {**editorial, "cleaned_html": None, "seo": None}
    item = {"post_id": 42, "status": "ok", "editorial": omitted}
    request = build_media_resolve_batch_input(
        {"batch_id": "media-identity", "results": [item]}, root,
    )["posts"][0]
    assert request["inline_deficit"] == 0
    assert set(request["existing_media_ids"]) == {101, 102, 103, 104}
    resolved = resolve_batch_editorial_defaults(client, {"items": [item]}, root=root, config=config)["items"][0]
    assert set(row["media_id"] for row in resolved["partial_resume"]) == {101, 102, 103, 104}
    assert resolved["editorial"]["seo"] == editorial["seo"]


def test_partial_subject_change_does_not_restart_search_or_overwrite_progress(partial_with_non_game_subject):
    client, config, root, post, editorial = partial_with_non_game_subject
    checkpoint = root / "backups/42/editorial.partial.json"
    draft = checkpoint.with_name("editorial.draft.json")
    before = checkpoint.read_bytes(), draft.read_bytes()
    changed = {**editorial, "seo": {**editorial["seo"], "focus_keyword": "Festival Nebulosa"}}
    assert wf._v1_media_subject(changed)[0] == "festival nebulosa"
    path = root / "work/batches/media-mismatch/post-42.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "post_id": 42, "title": wf._post_title(post), "cleaned_html": editorial["cleaned_html"],
        "featured": {"action": "ok"}, "v1_media_progress": wf.verified_v1_media_progress(client, config, root, post),
    }))
    planned = build_media_resolve_batch_input({
        "batch_id": "media-mismatch",
        "results": [{"post_id": 42, "status": "ok", "editorial": changed}],
    }, root)
    assert planned["posts"] == []
    assert planned["partial_blocked"][0]["error_code"] == "partial_resume_subject_changed"
    with pytest.raises(wf.V1PartialResumeError, match="partial_resume_subject_changed"):
        wf.apply_editorial(client, config, root, 42, changed)
    assert client.updated == []
    assert (checkpoint.read_bytes(), draft.read_bytes()) == before
    assert post["meta"]["_hermes_media_completed"] == 4


@pytest.mark.parametrize(("fault", "code"), [
    ("wordpress", "retained_media_read_unavailable"),
    ("asset", "partial_attachment_unverified"),
])
def test_partial_prepare_recovers_after_transient_retained_read_without_replacing_assets(
    partial_with_non_game_subject, monkeypatch, fault, code,
):
    from unicornio_editor.batch import prepare_batch, resolve_batch_editorial_defaults

    client, config, root, post, editorial = partial_with_non_game_subject
    checkpoint = root / "backups/42/editorial.partial.json"
    draft = checkpoint.with_name("editorial.draft.json")
    saved = checkpoint.read_bytes(), draft.read_bytes()
    original_read = client.get_media
    original_download = wf.download_image

    def read_media(media_id):
        if fault == "wordpress" and media_id == 102:
            raise WordPressError("temporary read failure", status_code=503)
        return original_read(media_id)

    def read_asset(url, path, **kwargs):
        if fault == "asset" and url.endswith("/102.webp"):
            raise wf.MediaDownloadError("temporary asset failure")
        return original_download(url, path, **kwargs)

    with monkeypatch.context() as temporary:
        temporary.setattr(client, "get_media", read_media)
        temporary.setattr(wf, "download_image", read_asset)
        blocked = prepare_batch(client, config, root, [42], batch_id="resume-read-unavailable")
        [item] = blocked["items"]
        assert blocked["prepared"] == 0
        assert item["error_code"] == code
        assert json.loads(Path(blocked["editorial_input"]).read_text())["posts"] == []
        with pytest.raises(wf.V1PartialResumeError, match=code):
            wf.apply_editorial(client, config, root, 42, editorial)

    assert not client.updated
    assert json.loads((root / "work/locks/42.lock").read_text())["released"] is True
    assert (checkpoint.read_bytes(), draft.read_bytes()) == saved

    # The same canonical subject, with a harmless spelling representation,
    # must still resume from the four previously accepted attachments.
    recovered = prepare_batch(client, config, root, [42], batch_id="resume-read-restored")
    [item] = recovered["items"]
    assert item["editorial_mode"] == "verified_media_resume"
    equivalent = {**editorial, "seo": {**editorial["seo"], "focus_keyword": "ARCADIA  PRIME"}}
    outcome = {"post_id": 42, "status": "ok", "editorial": equivalent}
    [request] = build_media_resolve_batch_input({
        "batch_id": "resume-read-restored", "results": [outcome],
    }, root)["posts"]
    assert request["inline_deficit"] == 0
    assert request["needed"] == int(request["featured_required"])
    assert set(request["existing_media_ids"]) == {101, 102, 103, 104}
    [assembled] = resolve_batch_editorial_defaults(
        client, {"items": [outcome]}, root=root, config=config,
    )["items"]
    retained = assembled["partial_resume"]
    assert {row["media_id"] for row in retained} == {101, 102, 103, 104}
    assert {row["sha256"] for row in retained} == {
        row["sha256"] for row in json.loads(saved[0])["v1_media_progress"]["rows"]
    }
    assert (checkpoint.read_bytes(), draft.read_bytes()) == saved
    assert not client.updated


def test_ordinary_retry_does_not_spend_a_slot_on_a_proven_cover_derivative(case):
    client, config, root, post, editorial, staged, _ = case
    config = replace(config, v1_original_cover_only=True)
    post["featured_media"] = 7
    original = "https://wp.test/original.jpg"
    client.assets[7] = {"id": 7, "source_url": original}
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    staged(101, progress)
    staged(102, progress)
    progress.record["rows"][0]["direct_image_url"] = original
    progress.record["rows"][1]["direct_image_url"] = original + "?asset=different"
    progress.save()
    checkpoint = wf._partial_manifest_path(root, 42)
    before = checkpoint.read_bytes()

    def placed():
        snapshot = wf.verified_v1_media_progress(client, config, root, post)
        assert {row["media_id"] for row in snapshot["rows"]} == {101, 102}
        rows, _ = wf.place_v1_retained_media(snapshot, editorial, title=wf._post_title(post), categories=())
        assert checkpoint.read_bytes() == before
        return [row["media_id"] for row in rows]

    assert placed() == [102]
    del client.assets[7]
    assert placed() == [101, 102]


@pytest.mark.parametrize("reason", ["generic_editorial_phrase", "descriptive_headings_missing"])
def test_classic_partial_with_bad_bound_text_requests_review_and_keeps_checkpoint(
    partial_with_non_game_subject, reason,
):
    from unicornio_editor.batch import prepare_batch, resolve_batch_editorial_defaults

    client, config, root, post, editorial = partial_with_non_game_subject
    checkpoint = root / "backups/42/editorial.partial.json"
    draft = checkpoint.with_name("editorial.draft.json")
    body = editorial["cleaned_html"]
    if reason == "generic_editorial_phrase":
        body = "<p>Vale ressaltar que Arcadia Prime voltou.</p>" + body
    else:
        body = body.replace("<h2>Programação do Festival Nebulosa</h2>", "", 1)
    invalid = {**editorial, "cleaned_html": body}
    saved = json.loads(checkpoint.read_bytes())
    saved.pop("v1_media_progress")
    saved["resume_binding"] = wf._v1_partial_binding(post, invalid)
    wf._save_draft(root, 42, invalid)
    wf._save_partial_manifest(root, 42, saved)
    contents = checkpoint.read_bytes(), draft.read_bytes()
    prepared = prepare_batch(client, config, root, [42], batch_id="classic-text-review")
    [failure] = prepared["items"]
    assert failure["error_code"] == "partial_resume_text_review_required"
    assert failure["action_code"] == "manual_review_required" and failure["retryable"] is False
    assert json.loads(Path(prepared["editorial_input"]).read_bytes())["posts"] == []
    blocked = resolve_batch_editorial_defaults(client, {"items": [{"post_id": 42, "editorial": invalid}]},
                                              root=root, config=config)
    assert blocked["items"][0]["media_assembly_error"]["error_code"] == failure["error_code"]
    with pytest.raises(wf.V1PartialResumeError, match=f"partial_resume_text_review_required.*{reason}"):
        wf.apply_editorial(client, config, root, 42, invalid)
    assert (checkpoint.read_bytes(), draft.read_bytes()) == contents
    assert not client.updated


@pytest.mark.parametrize(("paragraphs", "accepted", "minimum"), [
    (24, (101, 102, 103), 2),
    (36, (101, 102, 103, 104, 105), 4),
])
def test_lower_quota_does_not_truncate_verified_media_that_fits(case, paragraphs, accepted, minimum):
    client, config, root, post, editorial, staged, _ = case
    body = article().split("</p>")[:paragraphs]
    editorial = {**editorial, "cleaned_html": "</p>".join(body) + "</p>"}
    progress = wf._V1MediaProgress(client, config, root, post, editorial, None)
    for media_id in accepted:
        staged(media_id, progress)
    snapshot = wf.verified_v1_media_progress(client, config, root, post)
    retained, _ = wf.place_v1_retained_media(
        snapshot, editorial, title=wf._post_title(post), categories=(),
    )
    assert [row["media_id"] for row in retained] == list(accepted)
    assert len({row["paragraph_index"] for row in retained}) == len(accepted)
    projection, _ = wf._reconcile_partial_media(editorial["cleaned_html"], wf._post_title(post), set(), retained)
    assert (projection["required"], projection["missing"]) == (minimum, 0)
