"""Retained-media validation is post-local, but envelope identity is not."""

import json

import pytest

from unicornio_editor import cli
from unicornio_editor.batch import (
    BatchError, MEDIA_BATCH_MAX_EXCLUDED_URLS, load_media_resolve_batch, merge_media_manifest_into_editorial,
)


def _write(path, rows, **extra):
    path.write_text(json.dumps({"batch_id": "retained-isolation", "posts": rows, **extra}))
    return path


def _input(post_id, **extra):
    return {"post_id": post_id, "subject": f"game-{post_id}", **extra}


@pytest.mark.parametrize(("field", "invalid"), [
    ("existing_media_ids", [True]),
    ("existing_media_urls", ["invalid"]),
    ("excluded_direct_image_urls", ["file:///not-a-web-url"]),
    ("excluded_direct_image_urls", [
        f"https://wp.test/{index}" for index in range(MEDIA_BATCH_MAX_EXCLUDED_URLS + 1)
    ]),
    ("existing_media_phashes", {"https://wp.test/1.webp": "1" * 16}),
])
def test_reports_invalid_field_without_discarding_sibling(tmp_path, field, invalid):
    path = _write(tmp_path / "input.json", [_input(1, **{field: invalid}), _input(2)])
    batch = load_media_resolve_batch(path)
    assert [row["post_id"] for row in batch["posts"]] == [2]
    assert batch["rejected_posts"] == [{
        "post_id": 1, "error_code": "retained_media_input_invalid", "field": field,
    }]


@pytest.mark.parametrize("post_id", [1, True, 0])
def test_invalid_or_duplicate_ids_fail_the_batch_even_after_local_rejection(tmp_path, post_id):
    path = _write(tmp_path / "input.json", [_input(1, existing_media_ids=[0]), _input(post_id)])
    with pytest.raises(BatchError):
        load_media_resolve_batch(path)


def test_all_rejected_replaces_manifest_and_blocks_existing_plan(tmp_path, monkeypatch):
    path = _write(tmp_path / "input.json", [_input(1, existing_media_ids=[0])])
    batch = load_media_resolve_batch(path)
    def unexpected_call(*args, **kwargs):
        pytest.fail("invalid posts must not reach media resolution")
    monkeypatch.setattr(cli, "_resolve_media_batch", unexpected_call)
    manifest = tmp_path / "work/batches/retained-isolation/media.manifest.json"
    manifest.parent.mkdir(parents=True)
    _write(manifest, [{"post_id": 1}])
    resolved = cli._resolve_media_batch_dispatch(None, None, tmp_path, batch)
    assert resolved["status"] == "blocked" and resolved["count"] == 0
    original = {"post_id": 1, "editorial": {"media_plan": [{"already": "planned"}]}}
    merged, report = merge_media_manifest_into_editorial(
        {"batch_id": batch["batch_id"], "items": [original]}, manifest,
    )
    assert merged["items"][0]["media_assembly_error"]["error_code"] == "retained_media_input_invalid"
    assert "media_assembly_error" not in original
    assert report["unchanged"] == 0 and report["rejected_posts"] == [1]


def test_conflicting_rejection_cannot_override_manifest_identity(tmp_path):
    manifest = _write(tmp_path / "manifest.json", [{"post_id": 1}], rejected_posts=[{
        "post_id": 1, "error_code": "retained_media_input_invalid", "field": "existing_media_ids",
    }])
    with pytest.raises(BatchError):
        merge_media_manifest_into_editorial({"batch_id": "retained-isolation"}, manifest)
