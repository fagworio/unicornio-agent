"""Per-post corrupt retry receipts must not stop V1 editorial siblings."""

import errno
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_v1_queue_liveness import Client, make
from unicornio_editor.batch import prepare_batch
from unicornio_editor.config import Config
from unicornio_editor.retry_policy import (
    V1DeferralStorageError,
    record_v1_deferral,
    v1_deferral,
)
from unicornio_editor.workflow import _post_write_guard_signature, build_cards, build_queue_report


class LightweightClient(Client):
    def list_pending_card_candidates(self, **options):
        return self.list_pending(**options)


@pytest.fixture
def settings():
    return Config("wordpress", "https://wp.test", "/wp-json/wp/v2", dry_run=False)


@pytest.fixture
def receipt(tmp_path):
    path = tmp_path / "backups" / "1" / "editorial.defer.json"
    path.parent.mkdir(parents=True)
    return path


@pytest.mark.parametrize("client_type", [Client, LightweightClient], ids=["normal-cards", "compact-cards"])
@pytest.mark.parametrize("corrupt", [b'{"bad":', b'{"post_id":1}', b'\xff'], ids=["json", "schema", "utf8"])
def test_healthy_siblings_continue_with_corrupt_receipt(client_type, corrupt, settings, receipt, tmp_path):
    client = client_type({index: make(index) for index in (1, 2, 3)})
    original_bad_post = json.dumps(client.get_post(1), sort_keys=True)
    receipt.write_bytes(corrupt)

    queue = build_queue_report(client, tmp_path)
    assert queue["pending"] == 3
    assert queue["v1_deferral_blocked_ids"] == [1]
    assert queue["unprocessed_ids"] == [2, 3]
    bad = next(row for row in queue["posts"] if row["id"] == 1)
    assert bad["state"] == "new"  # The local failure does not rewrite the WP lifecycle.
    assert bad["eligibility_reason"] == "invalid_v1_deferral"
    assert not bad["eligible"]

    cards = build_cards(client, settings, tmp_path, per_page=2)
    assert [card["id"] for card in cards["cards"]] == [2, 3]
    assert cards["v1_deferral_blocked_ids"] == [1]

    first = prepare_batch(client, settings, tmp_path, [1, 2], batch_id="corrupt-sibling-1")
    second = prepare_batch(client, settings, tmp_path, [3], batch_id="corrupt-sibling-2")
    assert [(item["post_id"], item["status"]) for item in first["items"]] == [(1, "preflight_blocked"), (2, "prepared")]
    assert first["items"][0]["error_code"] == "invalid_v1_deferral"
    assert first["items"][0]["wordpress_changed"] is False
    assert second["prepared"] == 1
    assert receipt.read_bytes() == corrupt
    assert not (receipt.parent / "prepared.json").exists()
    assert json.dumps(client.get_post(1), sort_keys=True) == original_bad_post


@pytest.mark.parametrize("error", [PermissionError(errno.EACCES, "denied"), OSError(errno.EIO, "filesystem unavailable")])
def test_deferral_storage_failure_is_fatal_not_post_local(error, monkeypatch, receipt, settings, tmp_path):
    client = LightweightClient({1: make(1), 2: make(2)})
    read = Path.read_text

    def read_or_fail(path, *args, **kwargs):
        if path == receipt:
            raise error
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_or_fail)
    for call in (
        lambda: build_queue_report(client, tmp_path),
        lambda: build_cards(client, settings, tmp_path, per_page=2),
        lambda: prepare_batch(client, settings, tmp_path, [1, 2], batch_id="storage-unavailable"),
    ):
        with pytest.raises(V1DeferralStorageError) as fails:
            call()
        assert fails.value.__cause__ is error
    assert not (tmp_path / "backups" / "2" / "prepared.json").exists()


def test_layout_deferral_keeps_deadline_and_accepts_source_or_preparation_change(settings, receipt, tmp_path):
    post = make(1)
    client = Client({1: post, 2: make(2)})
    now = datetime.now(timezone.utc).replace(microsecond=0)
    options = {
        "batch_id": "old-batch",
        "signature": _post_write_guard_signature(post),
        "reason_code": "insufficient_paragraph_slots",
        "delay_minutes": 10,
        "structure_signature": "a" * 64,
    }
    first = record_v1_deferral(tmp_path, post, now=now, **options)
    assert first["structure_signature"] == options["structure_signature"]
    saved = receipt.read_bytes()
    assert record_v1_deferral(tmp_path, post, now=now + timedelta(minutes=1), **options) == first
    assert receipt.read_bytes() == saved
    assert [card["id"] for card in build_cards(client, settings, tmp_path)["cards"]] == [2]

    prepared = receipt.with_name("prepared.json")
    prepared.write_text(json.dumps({"post_id": 99, "queue_batch_id": "new-batch"}))
    assert v1_deferral(tmp_path, post, digest=_post_write_guard_signature, now=now) == first

    changed_source = {**post, "title": {**post["title"], "raw": "Alterado na mesma revisão"}}
    assert not v1_deferral(tmp_path, changed_source, digest=_post_write_guard_signature, now=now)
    assert not v1_deferral(tmp_path, post, digest=_post_write_guard_signature, now=now + timedelta(minutes=10))

    prepared.write_text(json.dumps({"post_id": 1, "queue_batch_id": "new-batch"}))
    assert not v1_deferral(tmp_path, post, digest=_post_write_guard_signature, now=now)
    assert [card["id"] for card in build_cards(client, settings, tmp_path)["cards"]] == [1, 2]
    assert receipt.read_bytes() == saved
