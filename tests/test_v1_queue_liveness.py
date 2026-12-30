import pytest

import test_batch as fixtures
from unicornio_editor.batch import prepare_batch
from unicornio_editor.cli import _apply_editorial_batch
from unicornio_editor.config import Config
from unicornio_editor.locking import LockManager
from unicornio_editor.workflow import build_cards


class Client(fixtures.BatchClient):
    def list_pending(self, *, page=1, per_page=20, include=None, status="pending"):
        posts = [p for p in self.posts.values() if p["status"] == status and (include is None or p["id"] in include)]
        start = (page - 1) * per_page
        return posts[start:start + per_page]


@pytest.fixture
def configure():
    return Config("wordpress", "https://wp.test", "/wp-json/wp/v2", dry_run=False)


def make(post_id, state="new"):
    p = fixtures._post(post_id, "Notícia sobre videogame")
    p["meta"]["_hermes_state"] = state
    p["modified_gmt"] = "2026-11-24T17:00:00"
    return p


def mark_rework(root, post_id, state):
    directory = root / "backups" / str(post_id)
    directory.mkdir(parents=True)
    (directory / f"editorial.{state}.json").write_text("{}")


def ids(client, cfg, root, count=2):
    return [card["id"] for card in build_cards(client, cfg, root, per_page=count)["cards"]]


def test_full_rework_cannot_starve_new(tmp_path, configure):
    posts = {i: make(i, "blocked" if i < 6 else "new") for i in range(1, 11)}
    for i in range(1, 6):
        mark_rework(tmp_path, i, "blocked")
    selected = ids(Client(posts), configure, tmp_path)
    assert len(selected) == 2
    assert any(i < 6 for i in selected)
    assert any(i >= 6 for i in selected)


def test_prepare_lock_is_session_local_and_does_not_consume_slot(tmp_path, configure, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", "flow-lock-first")
    client = Client({1: make(1), 2: make(2)})
    with LockManager(tmp_path / "work" / "locks", ttl=900).acquire(1):
        first = prepare_batch(client, configure, tmp_path, [1, 2], batch_id="lock-first")
        assert [row["status"] for row in first["items"]] == ["lock_blocked", "prepared"]
        assert ids(client, configure, tmp_path) == [2]
    monkeypatch.setenv("HERMES_SESSION_ID", "flow-lock-next")
    assert 1 in ids(client, configure, tmp_path)


def test_generic_retry_is_deferred_across_sessions_without_wp_state_change(tmp_path, configure, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", "flow-retry-first")
    client = Client({1: make(1), 2: make(2)})
    prepare_batch(client, configure, tmp_path, [1], batch_id="retry-first")
    original = dict(client.get_post(1)["meta"])
    envelope = {"schema_version": 1, "batch_id": "retry-first", "items": [{
        "post_id": 1, "status": "needs_retry", "reason": "retorno editorial incompleto",
    }]}
    result = _apply_editorial_batch(client, configure, tmp_path, envelope, compact=False)
    assert client.get_post(1)["meta"] == original
    assert result["posts"][0]["status"] == "needs_retry"
    monkeypatch.setenv("HERMES_SESSION_ID", "flow-retry-next")
    assert ids(client, configure, tmp_path) == [2]


def test_two_slot_rotation_across_cycles_and_empty_lane_redistribution(tmp_path, configure, monkeypatch):
    from unicornio_editor.retry_policy import record_v1_prepared

    client = Client({
        1: make(1, "partial"), 2: make(2, "blocked"), 3: make(3), 4: make(4, "partial"),
        5: make(5, "blocked"), 6: make(6), 7: make(7),
    })
    for cycle, expected in enumerate(([1, 3], [2, 6], [4, 7], [5, 3])):
        monkeypatch.setenv("HERMES_SESSION_ID", f"rotation-{cycle}")
        assert ids(client, configure, tmp_path) == expected
        # A repeated cards read is not served work and must not flip the lane.
        assert ids(client, configure, tmp_path) == expected
        chosen, fresh = expected
        # The partial receipt verification belongs to the existing resume
        # workflow; record a valid scheduling receipt after that boundary.
        record_v1_prepared(tmp_path, "partial" if chosen in (1, 4) else "recovery", chosen, f"turn-{cycle}")
        record_v1_prepared(tmp_path, "new", fresh, f"turn-{cycle}")
    client.posts = {3: client.posts[3], 6: client.posts[6]}
    assert set(ids(client, configure, tmp_path)) == {3, 6}


def test_real_preparation_advances_recovery_cursor_without_touching_wordpress(tmp_path, configure, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_ID", "one-card")
    client = Client({1: make(1, "blocked"), 2: make(2)})
    assert ids(client, configure, tmp_path, 1) == [1]
    result = prepare_batch(client, configure, tmp_path, [1], batch_id="rotation-blocked")
    assert result["prepared"] == 1
    assert client.posts[1]["meta"]["_hermes_state"] == "blocked"
    assert ids(client, configure, tmp_path, 1) == [2]


def test_needs_retry_does_not_mutate_ready_or_extend_stale_batch(tmp_path, configure, monkeypatch):
    from unicornio_editor.workflow import apply_editorial, build_queue_report

    monkeypatch.setenv("HERMES_SESSION_ID", "retry-old")
    client = Client({1: make(1), 2: make(2)})
    prepare_batch(client, configure, tmp_path, [1], batch_id="retry-older")
    prepare_batch(client, configure, tmp_path, [1], batch_id="retry-newer")
    row = {"post_id": 1, "status": "needs_retry", "reason": "ctx insuficiente"}
    old = {"schema_version": 1, "batch_id": "retry-older", "items": [row]}
    new = {**old, "batch_id": "retry-newer"}
    deferral = tmp_path / "backups/1/editorial.defer.json"
    result = _apply_editorial_batch(client, configure, tmp_path, old, compact=False)
    assert result["posts"][0]["stale"]
    assert not deferral.exists()
    result = _apply_editorial_batch(client, configure, tmp_path, new, compact=False)
    assert result["posts"][0]["not_before"]
    saved = deferral.read_bytes()
    _apply_editorial_batch(client, configure, tmp_path, new, compact=False)
    assert deferral.read_bytes() == saved
    assert build_queue_report(client, tmp_path)["unprocessed_ids"] == [2]
    client.posts[1]["meta"]["_hermes_state"] = "ready"
    initial = dict(client.posts[1]["meta"])
    result = _apply_editorial_batch(client, configure, tmp_path, old, compact=False)
    assert result["posts"][0]["status"] == "noop"
    unchanged = apply_editorial(client, configure, tmp_path, 1, {})
    assert unchanged["status"] == "noop"
    assert not unchanged["wordpress_changed"]
    assert client.posts[1]["meta"] == initial and deferral.read_bytes() == saved


def test_expired_or_changed_deferral_returns_to_monitor_and_cards(tmp_path, configure, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from unicornio_editor.retry_policy import record_v1_deferral
    from unicornio_editor.workflow import build_queue_report, _post_write_guard_signature

    client = Client({1: make(1), 2: make(2)})
    monkeypatch.setenv("HERMES_SESSION_ID", "new-cycle")
    current = datetime.now(timezone.utc)
    record_v1_deferral(tmp_path, client.posts[1], batch_id="one", signature=_post_write_guard_signature(client.posts[1]), reason_code="editorial_needs_retry",
                       delay_minutes=1, now=current - timedelta(minutes=2))
    record_v1_deferral(tmp_path, client.posts[2], batch_id="one", signature=_post_write_guard_signature(client.posts[2]), reason_code="editorial_needs_retry",
                       delay_minutes=5, now=current)
    assert ids(client, configure, tmp_path) == [1]
    assert build_queue_report(client, tmp_path)["unprocessed_ids"] == [1]
    client.posts[2]["title"]["raw"] = "Edited in the same second"
    assert ids(client, configure, tmp_path) == [1, 2]
    assert build_queue_report(client, tmp_path)["unprocessed_ids"] == [1, 2]


def test_wordpress_known_missing_card_refills_and_auth_errors_propagate(tmp_path, configure):
    from unicornio_editor.wordpress import WordPressError

    class HydrationClient(Client):
        failure = WordPressError("missing", status_code=404, api_code="rest_post_invalid_id")

        def list_pending_card_candidates(self, **options):
            return self.list_pending(**options)

        def get_post(self, post_id):
            if post_id == 1:
                raise self.failure
            return super().get_post(post_id)

    client = HydrationClient({1: make(1), 2: make(2), 3: make(3)})
    assert ids(client, configure, tmp_path) == [2, 3]
    for code in (401, 429, 503):
        client.failure = WordPressError("global", status_code=code)
        with pytest.raises(WordPressError):
            ids(client, configure, tmp_path)


def test_featured_known_local_miss_differs_from_global_failure(tmp_path, configure):
    from unicornio_editor.wordpress import WordPressError

    class FeaturedClient(Client):
        failure = WordPressError("missing", status_code=404, api_code="rest_post_invalid_id")

        def get_media(self, media_id):
            raise self.failure

    first, second = make(1), make(2)
    first["featured_media"] = 10
    client = FeaturedClient({1: first, 2: second})
    cards = build_cards(client, configure, tmp_path, per_page=2)["cards"]
    assert [c["id"] for c in cards] == [1, 2]
    assert cards[0]["featured"]["diagnostic_error_code"] == "media_not_found"
    for code in (401, 429, 503):
        client.failure = WordPressError("global", status_code=code)
        with pytest.raises(WordPressError):
            ids(client, configure, tmp_path)


def test_ownership_loss_after_work_started_is_not_retried_as_contention(tmp_path, configure, monkeypatch):
    from unicornio_editor import session_budget
    from unicornio_editor.locking import LockError

    monkeypatch.setenv("HERMES_SESSION_ID", "effect-uncertain")
    client = Client({1: make(1), 2: make(2)})
    monkeypatch.setattr("unicornio_editor.cli.preflight_apply_candidate", lambda *_: (True, ""))
    called = []

    def uncertain(*args, **kwargs):
        called.append(args[3])
        kwargs["on_work_started"]()
        raise LockError("ownership was lost at release")

    monkeypatch.setattr("unicornio_editor.cli.apply_editorial", uncertain)
    outcome = _apply_editorial_batch(client, configure, tmp_path, {
        "schema_version": 1, "batch_id": "unknown-effect",
        "items": [{"post_id": i, "editorial": {}} for i in (1, 2)],
    })
    assert outcome["posts"][0]["status"] == "integrity_blocked"
    assert called == [1]
    assert session_budget.skipped_locked_posts(tmp_path, configure) == set()
    assert session_budget.status(tmp_path, configure)["posts_touched"] == [1]


def test_mixed_batch_preserves_lock_and_retry_while_real_workflow_reaches_ready(tmp_path, configure, monkeypatch):
    import test_workflow as wf
    from unicornio_editor import session_budget

    class MixedClient(wf.FakeClient):
        def list_pending(self, *, page=1, per_page=20, include=None, status="pending"):
            rows = [p for p in self.posts if p["status"] == status and (include is None or p["id"] in include)]
            return rows[(page - 1) * per_page:page * per_page]

        def get_post(self, post_id):
            return next(p for p in self.posts if p["id"] == post_id)

        def update_post(self, post_id, payload):
            self.post = self.get_post(post_id)
            return super().update_post(post_id, payload)

    third = wf.WorkflowTests().post()
    third["id"] = 3
    client = MixedClient(third)
    client.posts = [make(1), make(2), third]
    monkeypatch.setenv("HERMES_SESSION_ID", "mixed-lock-retry-ready")
    with LockManager(tmp_path / "work" / "locks", ttl=900).acquire(1):
        prepared = prepare_batch(client, configure, tmp_path, [1, 2], batch_id="mixed")
        assert [row["status"] for row in prepared["items"]] == ["lock_blocked", "prepared"]
        batch = {"schema_version": 1, "batch_id": "mixed", "items": [
            {"post_id": 1, "editorial": wf.editorial_payload()},
            {"post_id": 2, "status": "needs_retry"},
            {"post_id": 3, "editorial": wf.editorial_payload()},
        ]}
        first = _apply_editorial_batch(client, configure, tmp_path, batch)
        assert [row["status"] for row in first["posts"]] == ["lock_blocked", "needs_retry", "ready"]
        assert session_budget.status(tmp_path, configure)["posts_touched"] == [3]
        ready_meta = dict(client.posts[2]["meta"])
        assert ready_meta["_hermes_ready_hash"] and ready_meta["_hermes_ready_manifest"]
        editorial_file = tmp_path / "backups/3/editorial.latest.json"
        saved_editorial = editorial_file.read_bytes()
        assert all(post_id == 3 for post_id, _payload in client.updated)
        second = _apply_editorial_batch(client, configure, tmp_path, batch)
        assert second["posts"][-1]["status"] == "noop"
        assert len(client.updated) == 1
        assert client.posts[2]["meta"] == ready_meta
        assert editorial_file.read_bytes() == saved_editorial
    monkeypatch.setenv("HERMES_SESSION_ID", "mixed-next-cycle")
    assert ids(client, configure, tmp_path) == [1]


def test_verified_global_429_does_not_become_per_post_cooldown(tmp_path, configure):
    from unicornio_editor.retry_policy import editorial_backoff_status, record_editorial_backoff

    client = Client({1: make(1)})
    prepare_batch(client, configure, tmp_path, [1], batch_id="global-backoff")
    marker = record_editorial_backoff(
        tmp_path, batch_id="global-backoff", http_status=429,
        retry_after_seconds=600, failure_class="rate_limited",
    )
    result = _apply_editorial_batch(client, configure, tmp_path, {
        "schema_version": 1, "batch_id": "global-backoff", "items": [{
            "post_id": 1, "status": "needs_retry", "failure_class": "rate_limited", "http_status": 429,
        }],
    })
    assert result["posts"][0]["status"] == "needs_retry"
    assert not (tmp_path / "backups/1/editorial.defer.json").exists()
    assert editorial_backoff_status(tmp_path)["not_before"] == marker["not_before"]


def test_vision_provider_outage_uses_operational_cooldown_without_editorial_penalty(tmp_path, configure, monkeypatch):
    from datetime import datetime, timezone

    import test_workflow as wf
    from unicornio_editor.state import read_state
    from unicornio_editor.workflow import apply_editorial

    client = wf.FakeClient(wf.WorkflowTests().post())
    editorial = wf.editorial_payload()
    editorial["cleaned_html"] = "<p>Texto revisado sobre videogame e lançamento.</p>"
    monkeypatch.setattr("unicornio_editor.workflow._execute_media_plan", lambda *_a, **_kw: (
        [{"status": "deferred", "reason_code": "vision_provider_error", "recoverable": True}], None, None,
    ))
    before = datetime.now(timezone.utc)
    result = apply_editorial(client, configure, tmp_path, 42, editorial)
    assert result["status"] == "partial"
    state = read_state(client.get_post(42))
    assert state["no_progress_attempts"] == 0 and state["attempts"] == 0
    assert (datetime.fromisoformat(state["next_retry_at"]) - before).total_seconds() >= 7198


def test_claimed_429_without_provider_marker_does_not_bypass_post_cooldown(tmp_path, configure):
    client = Client({1: make(1)})
    prepare_batch(client, configure, tmp_path, [1], batch_id="unverified-backoff")
    result = _apply_editorial_batch(client, configure, tmp_path, {
        "schema_version": 1, "batch_id": "unverified-backoff", "items": [{
            "post_id": 1, "status": "needs_retry", "failure_class": "rate_limited", "http_status": 429,
        }],
    })
    assert result["posts"][0]["error_code"] == "editorial_needs_retry"
    assert result["posts"][0]["not_before"]


def test_legacy_unverifiable_lock_is_skipped_without_unlock_or_rewrite(tmp_path, configure, monkeypatch):
    import json
    from unicornio_editor.locking import LockManager, classify_lock_owner_record

    monkeypatch.setenv("HERMES_SESSION_ID", "legacy-lock")
    lock_dir = tmp_path / "work/locks"
    lock_dir.mkdir(parents=True)
    path = lock_dir / "115866.lock"
    legacy = b'{"token":"old-owner-with-no-process","released":false}'
    path.write_bytes(legacy)
    assert classify_lock_owner_record(json.loads(legacy))[0] == "legacy_unverifiable"
    inode = path.stat().st_ino
    client = Client({115866: make(115866), 115867: make(115867)})
    # prepare has the real LockManager acquisition path and no synthetic error.
    assert LockManager(lock_dir, ttl=900)
    first = prepare_batch(client, configure, tmp_path, [115866, 115867], batch_id="legacy-lock-first")
    assert [r["status"] for r in first["items"]] == ["lock_blocked", "prepared"]
    assert ids(client, configure, tmp_path) == [115867]
    replay = prepare_batch(client, configure, tmp_path, [115866], batch_id="legacy-lock-replay")
    assert replay["items"][0]["session_skipped"] is True
    assert path.read_bytes() == legacy and path.stat().st_ino == inode
    monkeypatch.setenv("HERMES_SESSION_ID", "legacy-lock-following")
    assert 115866 in ids(client, configure, tmp_path)
    assert path.read_bytes() == legacy


def test_largely_new_backlog_and_saturated_known_rework_stop_with_bounded_reads(tmp_path, configure):
    class CountingClient(Client):
        calls = []

        def list_pending_card_candidates(self, **options):
            self.calls.append(options)
            return self.list_pending(**options)

    client = CountingClient({i: make(i) for i in range(1, 6001)})
    report = build_cards(client, configure, tmp_path, per_page=2)
    assert report["count"] == 2 and report["has_more_pending"]
    assert len(client.calls) == 2 and all(not call.get("include") for call in client.calls)
    for i in range(1, 6):
        client.posts[i]["meta"]["_hermes_state"] = "blocked"
        mark_rework(tmp_path, i, "blocked")
    client.calls.clear()
    report = build_cards(client, configure, tmp_path, per_page=2)
    assert [(c["id"], c["state"]) for c in report["cards"]] == [(1, "blocked"), (6, "new")]
    assert len(client.calls) == 2
    assert client.calls[0]["include"] == [1, 2, 3, 4, 5] and not client.calls[1].get("include")
    assert report["has_more_pending"] and not report["pending_scan_complete"]


@pytest.mark.parametrize("fallback_count", [2, 3])
def test_sparse_adequate_fallback_avoids_terminal_backlog_sweep(tmp_path, configure, fallback_count):
    class CountingClient(Client):
        def __init__(self, posts):
            super().__init__(posts)
            self.pages = []

        def list_pending_card_candidates(self, **options):
            if options.get("include") is None:
                self.pages.append(options["page"])
            return self.list_pending(**options)

    client = CountingClient({i: make(i, "blocked" if i <= fallback_count else "ready")
                             for i in range(1, 10001)})
    for i in range(1, fallback_count + 1):
        mark_rework(tmp_path, i, "blocked")
    report = build_cards(client, configure, tmp_path, per_page=2)
    assert [card["id"] for card in report["cards"]] == [1, 2]
    assert client.pages == [1, 2]
    assert report["has_more_pending"] and not report["pending_scan_complete"]


def test_new_to_ready_during_hydration_refills_reserved_new_slot(tmp_path, configure):
    from copy import deepcopy

    class HydrationClient(Client):
        def __init__(self, posts):
            super().__init__(posts)
            self.hydrated = []

        def list_pending_card_candidates(self, **options):
            return self.list_pending(**options)

        def get_post(self, post_id):
            self.hydrated.append(post_id)
            post = deepcopy(super().get_post(post_id))
            if post_id == 3:
                post["meta"]["_hermes_state"] = "ready"
            return post

    client = HydrationClient({1: make(1, "partial"), 2: make(2, "blocked"), 3: make(3), 4: make(4)})
    mark_rework(tmp_path, 1, "partial")
    mark_rework(tmp_path, 2, "blocked")
    assert ids(client, configure, tmp_path) == [1, 4]
    assert client.hydrated == [1, 3, 4]  # Recovery may not take the reserved NEW slot.


def test_unavailable_rework_does_not_satisfy_fallback_ahead_of_new(tmp_path, configure):
    import json

    class CountingClient(Client):
        def __init__(self, posts):
            super().__init__(posts)
            self.pages = []

        def list_pending_card_candidates(self, **options):
            if options.get("include") is None:
                self.pages.append(options["page"])
            return self.list_pending(**options)

    policy = tmp_path / "config/v2-quarantine.json"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(json.dumps({
        "version": 1, "release_history": [],
        "posts": [{"post_id": 1, "reason_code": "integrity", "reason": "test fixture"}],
    }))
    posts = {i: make(i, "ready") for i in range(1, 306)}
    posts.update({1: make(1, "blocked"), 2: make(2, "partial"), 3: make(3, "blocked"), 301: make(301)})
    posts[2]["meta"]["_hermes_next_retry_at"] = "2099-01-01T00:00:00Z"
    for post_id, state in [(1, "blocked"), (2, "partial"), (3, "blocked"), (4, "blocked")]:
        mark_rework(tmp_path, post_id, state)
    client = CountingClient(posts)
    assert ids(client, configure, tmp_path) == [3, 301]
    assert client.pages == [1, 2, 3, 4]


def test_missing_or_same_second_revision_cannot_veto_even_lightweight_cards(tmp_path, configure):
    from unicornio_editor.retry_policy import record_v1_deferral
    from unicornio_editor.workflow import _post_write_guard_signature, build_queue_report

    class LightweightClient(Client):
        def list_pending_card_candidates(self, **kwargs):
            return [
                {k: row[k] for k in ("id", "status", "modified_gmt", "meta") if k in row}
                for row in self.list_pending(**kwargs)
            ]

    client = LightweightClient({1: make(1), 2: make(2)})
    post = client.posts[1]
    record_v1_deferral(tmp_path, post, batch_id="exact-old", signature=_post_write_guard_signature(post),
                       reason_code="editorial_needs_retry", delay_minutes=10)
    assert ids(client, configure, tmp_path) == [2]
    assert build_queue_report(client, tmp_path)["unprocessed_ids"] == [2]
    post["content"]["raw"] += "<p>Mudança na mesma fração.</p>"
    assert ids(client, configure, tmp_path) == [1, 2]
    assert build_queue_report(client, tmp_path)["unprocessed_ids"] == [1, 2]
    assert prepare_batch(client, configure, tmp_path, [1], batch_id="exact-newer")["prepared"] == 1
    post.pop("modified_gmt")
    assert 1 in ids(client, configure, tmp_path)
    assert 1 in build_queue_report(client, tmp_path)["unprocessed_ids"]


def test_epoch_protected_candidate_never_counts_as_available_or_prepared(tmp_path, configure):
    import json

    from unicornio_editor.retry_policy import v1_rotation
    from unicornio_editor.workflow import build_queue_report

    epoch = tmp_path / "work/v2-epochs/active/epoch.json"
    epoch.parent.mkdir(parents=True)
    epoch.write_text(json.dumps({"schema_version": 1, "epoch_id": "test", "protected_transaction_ids": [1]}))
    client = Client({1: make(1), 2: make(2)})
    assert ids(client, configure, tmp_path) == [2]
    assert build_queue_report(client, tmp_path)["unprocessed_ids"] == [2]
    out = prepare_batch(client, configure, tmp_path, [1], batch_id="protected-post")
    assert out["items"][0]["error_code"] == "epoch_protected_transaction"
    assert not (tmp_path / "backups/1/prepared.json").exists()
    assert v1_rotation(tmp_path) == {}


def test_wrong_wordpress_post_identity_stops_prepare_and_apply(tmp_path, configure, monkeypatch):
    from unicornio_editor import session_budget
    from unicornio_editor.wordpress import WordPressError

    class WrongIdentity(Client):
        def get_post(self, post_id):
            return self.posts[2]

    client = WrongIdentity({1: make(1), 2: make(2)})
    with pytest.raises(WordPressError) as exc:
        prepare_batch(client, configure, tmp_path, [1, 2], batch_id="unsafe-identity")
    assert exc.value.error_code == "wordpress_integrity"
    apply = _apply_editorial_batch(client, configure, tmp_path, {
        "schema_version": 1, "batch_id": "unsafe-identity", "items": [
            {"post_id": 1, "editorial": {}}, {"post_id": 2, "editorial": {}},
        ],
    })
    assert apply["stopped"] == "wordpress_integrity" and apply["remaining_post_ids"] == [1, 2]
    assert session_budget.status(tmp_path, configure)["posts_touched"] == []


class DeepQueueClient(Client):
    def __init__(self, posts):
        super().__init__(posts)
        self.pages = []
        self.hydrated = []

    def list_pending_card_candidates(self, **options):
        assert options["per_page"] == 100
        self.pages.append(options["page"])
        return [
            {k: row[k] for k in ("id", "status", "modified_gmt", "meta") if k in row}
            for row in self.list_pending(**options)
        ]

    def get_post(self, post_id):
        self.hydrated.append(post_id)
        return super().get_post(post_id)


@pytest.mark.parametrize(("head_state", "tail_state", "selected"), [
    ("blocked", "new", [1, 201]),
    ("new", "partial", [201, 1]),
])
def test_next_session_discovers_missing_lane_beyond_two_full_pages(
    tmp_path, configure, monkeypatch, head_state, tail_state, selected,
):
    posts = {i: make(i, head_state if i <= 200 else tail_state) for i in range(1, 202)}
    first = DeepQueueClient(posts)
    monkeypatch.setenv("HERMES_SESSION_ID", "discover-rework-first")
    assert ids(first, configure, tmp_path) == [1, 2]
    assert first.pages == [1, 2]
    assert first.hydrated == [1, 2]

    second = DeepQueueClient(posts)
    monkeypatch.setenv("HERMES_SESSION_ID", "discover-new-next")
    report = build_cards(second, configure, tmp_path, per_page=2)
    assert [card["id"] for card in report["cards"]] == selected
    assert second.pages == [3, 1]
    assert second.hydrated == selected
    assert report["has_more_pending"]
    assert not report["pending_scan_complete"]  # Page 2 was not checked this call.


def test_partial_only_discovery_remains_bounded_and_wraps_on_queue_end(tmp_path, configure):
    client = DeepQueueClient({i: make(i, "partial") for i in range(1, 302)})
    for expected_pages in ([1, 2], [3, 1], [4, 1], [1, 2]):
        client.pages.clear()
        report = build_cards(client, configure, tmp_path, per_page=2)
        assert [card["state"] for card in report["cards"]] == ["partial", "partial"]
        assert client.pages == expected_pages


def test_interrupted_page_keeps_last_completed_discovery_cursor(tmp_path, configure, monkeypatch):
    from dataclasses import replace
    from unicornio_editor.workflow import CardsSelectionTimeout

    client = DeepQueueClient({i: make(i, "blocked" if i <= 300 else "new") for i in range(1, 402)})
    ids(client, configure, tmp_path)  # Eligible fallback; next search starts at page 3.
    original = client.list_pending_card_candidates
    monotonic = [10.0]
    monkeypatch.setattr("unicornio_editor.workflow.time.monotonic", lambda: monotonic[0])

    def timeout_at_head(**kwargs):
        rows = original(**kwargs)
        if kwargs["page"] == 1:
            monotonic[0] = 12.0
        return rows

    client.list_pending_card_candidates = timeout_at_head
    with pytest.raises(CardsSelectionTimeout):
        ids(client, replace(configure, cards_selection_timeout_seconds=1), tmp_path)
    assert client.pages[-2:] == [3, 1]

    client.list_pending_card_candidates = original
    client.pages.clear()
    assert ids(client, configure, tmp_path) == [1, 301]
    assert client.pages == [4, 1]


def test_cards_cli_continues_past_terminal_pages_without_hydrating_them(
    tmp_path, configure, capsys, monkeypatch,
):
    import json
    from unicornio_editor import cli

    posts = {i: make(i, "blocked" if i <= 2 else "ready") for i in range(1, 402)}
    posts[401] = make(401)
    client = DeepQueueClient(posts)
    monkeypatch.setattr(cli, "load_config", lambda **_kwargs: configure)
    monkeypatch.setattr(cli, "WordPressClient", lambda _options: client)
    for index, expected_pages in enumerate(([1, 2], [3, 1], [4, 1], [5, 1])):
        client.pages.clear()
        client.hydrated.clear()
        monkeypatch.setenv("HERMES_SESSION_ID", f"discover-after-terminal-{index}")
        assert cli.main(["cards", "--compact", "--root", str(tmp_path), "--limit", "2"]) == 0
        result = json.loads(capsys.readouterr().out)
        expected = [1, 401] if index == 3 else [1, 2]
        assert [row["id"] for row in result["cards"]] == expected
        assert client.pages == expected_pages
        assert client.hydrated == expected
        assert result["has_more_pending"] and not result["pending_scan_complete"]


def test_partial_prepare_refusal_yields_next_cli_turn_without_changing_post(
    tmp_path, configure, capsys, monkeypatch,
):
    import copy
    import json

    from unicornio_editor import cli
    from unicornio_editor.retry_policy import v1_rotation

    class LightweightClient(Client):
        def list_pending_card_candidates(self, **options):
            return [
                {key: row[key] for key in ("id", "status", "modified_gmt", "meta")}
                for row in self.list_pending(**options)
            ]

    client = LightweightClient({
        1: make(1, "partial"), 2: make(2, "partial"),
        3: make(3), 4: make(4),
    })
    before = copy.deepcopy(client.posts[1])
    # Post 1 is locally inconsistent (missing receipt); post 2 is resumable.
    directory = tmp_path / "backups/2"
    directory.mkdir(parents=True)
    (directory / "editorial.partial.json").write_text(json.dumps({
        "state": "partial", "kind": "media", "accepted_media": [],
        "required": 2, "completed": 0, "missing": 2,
    }))
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: configure)
    monkeypatch.setattr(cli, "WordPressClient", lambda _config: client)

    def cards():
        assert cli.main(["cards", "--compact", "--root", str(tmp_path), "--limit", "2"]) == 0
        return [row["id"] for row in json.loads(capsys.readouterr().out)["cards"]]

    def prepare(post_ids):
        assert cli.main(["prepare-batch", *(str(i) for i in post_ids), "--root", str(tmp_path)]) == 0
        return json.loads(capsys.readouterr().out)["items"]

    monkeypatch.setenv("HERMES_SESSION_ID", "prepare-refusal-first")
    assert cards() == [1, 3]
    refused, prepared = prepare([1, 3])
    assert (refused["status"], refused["error_code"]) == ("error", "partial_resume_manifest_invalid")
    assert prepared["status"] == "prepared"
    # A terminal control fixture removes the first healthy NEW from the next sample.
    client.posts[3]["meta"]["_hermes_state"] = "ready"
    assert v1_rotation(tmp_path)["partial"]["post_id"] == 1

    monkeypatch.setenv("HERMES_SESSION_ID", "prepare-refusal-second")
    assert cards() == [2, 4]
    assert [row["status"] for row in prepare([2, 4])] == ["prepared", "prepared"]
    assert client.posts[1] == before
    assert not (tmp_path / "backups/1/editorial.defer.json").exists()
    assert not (tmp_path / "backups/1/editorial.partial.json").exists()


@pytest.mark.parametrize("failure", ["auth", "transport", "filesystem", "systemic"])
def test_partial_prepare_transient_or_system_failure_does_not_advance_turn(
    tmp_path, configure, monkeypatch, failure,
):
    from unicornio_editor import batch
    from unicornio_editor.retry_policy import v1_rotation
    from unicornio_editor.wordpress import WordPressError
    from unicornio_editor.workflow import V1PartialResumeError, WorkflowError

    def fail_context(**kwargs):
        if failure in {"auth", "transport"}:
            error = WordPressError(failure, status_code=403 if failure == "auth" else 503)
            raise V1PartialResumeError("partial_attachment_unverified", post_id=1) from error
        if failure == "filesystem":
            try:
                raise PermissionError("receipt inaccessible")
            except PermissionError as exc:
                try:
                    raise WorkflowError("partial_manifest_invalid") from exc
                except WorkflowError as wrapped:
                    raise V1PartialResumeError("partial_resume_manifest_invalid", post_id=1) from wrapped
        raise RuntimeError("systemic prepare failure")

    monkeypatch.setattr(batch, "_context_for_post", fail_context)
    result = prepare_batch(Client({1: make(1, "partial")}), configure, tmp_path, [1])
    assert result["items"][0]["status"] == "error"
    assert v1_rotation(tmp_path) == {}


def test_partial_prepare_refusal_survives_unavailable_rotation_write(
    tmp_path, configure, monkeypatch,
):
    from unicornio_editor import retry_policy

    def unavailable(path, value):
        raise PermissionError("rotation write unavailable")

    monkeypatch.setattr(retry_policy, "_atomic_write_json", unavailable)
    result = prepare_batch(Client({1: make(1, "partial")}), configure, tmp_path, [1])
    assert result["items"][0]["error_code"] == "partial_resume_manifest_invalid"
    assert retry_policy.v1_rotation(tmp_path) == {}


def test_cards_cli_excludes_attempted_posts_and_refills_without_mutating_them(
    tmp_path, configure, capsys, monkeypatch,
):
    import copy
    import json

    from unicornio_editor import cli, session_budget

    client = Client({i: make(i) for i in range(1, 7)})
    monkeypatch.setenv("HERMES_SESSION_ID", "continue-after-preflight")
    monkeypatch.setattr(cli, "load_config", lambda **_kwargs: configure)
    monkeypatch.setattr(cli, "WordPressClient", lambda _options: client)
    before = copy.deepcopy(client.posts)

    def select(*extra):
        assert cli.main(["cards", "--compact", "--root", str(tmp_path), "--limit", "2", *extra]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["session"]["posts_touched_count"] == 0
        return [row["id"] for row in data["cards"]]

    assert select() == [1, 2]
    # Neither result should consume a touch or keep the first two IDs in the
    # next offer when the operator resumes the same queue.
    monkeypatch.setattr(cli, "preflight_apply_candidate", lambda *_: (False, "H2 por jogo ausente"))
    batch = {
        "schema_version": 1, "batch_id": "blocked-layout",
        "items": [{"post_id": i, "editorial": {}} for i in (1, 2)],
    }
    result = _apply_editorial_batch(client, configure, tmp_path, batch)
    assert [item["status"] for item in result["posts"]] == ["preflight_blocked", "preflight_blocked"]
    assert session_budget.status(tmp_path, configure)["posts_touched"] == []
    assert select("--exclude-post-id", "1", "--exclude-post-id", "2") == [3, 4]
    assert select() == [1, 2]  # no persisted blacklist or cooldown
    assert client.posts == before


def test_prepared_partial_without_optional_binding_reaches_generator(
    tmp_path, configure, capsys, monkeypatch,
):
    import copy
    import json
    from dataclasses import replace
    from pathlib import Path

    from unicornio_editor import cli, editorial_provider

    client = Client({1: make(1, "partial"), 2: make(2), 3: make(3, "partial")})
    initial = copy.deepcopy(client.posts)
    retained = tmp_path / "backups/1/editorial.partial.json"
    retained.parent.mkdir(parents=True)
    retained.write_text(json.dumps({
        "state": "partial", "kind": "media", "accepted_media": [],
        "required": 2, "completed": 0, "missing": 2,
    }))
    manifest_bytes = retained.read_bytes()
    config = replace(configure, editorial_provider="hermes")
    monkeypatch.setenv("HERMES_SESSION_ID", "prepared-partial-without-binding")
    monkeypatch.setattr(cli, "load_config", lambda **_kwargs: config)
    monkeypatch.setattr(cli, "WordPressClient", lambda _options: client)
    monkeypatch.setattr(editorial_provider, "hermes_command_available", lambda _command: True)
    received = []

    def generate(prompt, **_kwargs):
        envelope = json.loads(prompt.split("\n\nInput envelope:\n", 1)[1])
        received.extend(envelope["posts"])
        return json.dumps({
            "batch_id": envelope["batch_id"],
            "results": [{
                "post_id": context["post_id"], "status": "needs_retry",
                "reason": "fonte nao sustenta os fatos", "editorial": {},
            } for context in envelope["posts"]],
        }), {}

    monkeypatch.setattr(editorial_provider, "call_hermes_oneshot", generate)
    assert cli.main(["prepare-batch", "1", "2", "--root", str(tmp_path)]) == 0
    prepared = json.loads(capsys.readouterr().out)
    assert [row["editorial_mode"] for row in prepared["items"]] == ["standard", "standard"]
    step = prepared["next_step"]
    assert step == {
        "command": "editorial-generate-batch",
        "input_file": prepared["editorial_input"],
        "post_ids": [1, 2],
    }
    manifest = json.loads(Path(prepared["manifest"]).read_text())
    assert manifest["next_step"] == step
    assert cli.main([step["command"], step["input_file"], "--root", str(tmp_path)]) == 0
    assert [context["post_id"] for context in received] == [1, 2]
    assert all("media_only_resume" not in context for context in received)

    # A genuinely invalid retained receipt is still refused, but that is per ID.
    refused = prepare_batch(client, config, tmp_path, [3], batch_id="refused-only")
    assert refused["next_step"] is None
    assert refused["items"][0]["error_code"] == "partial_resume_manifest_invalid"
    mixed = prepare_batch(client, config, tmp_path, [3, 2], batch_id="refused-and-healthy")
    assert mixed["next_step"]["post_ids"] == [2]
    assert Path(mixed["editorial_input"]).is_file()
    assert retained.read_bytes() == manifest_bytes
    assert client.posts == initial


def test_cooperative_apply_deferral_releases_lock_and_advances_sibling(tmp_path, configure, monkeypatch):
    import copy
    import json
    import time
    import test_workflow as wf
    from unicornio_editor.apply_budget import ApplyBudget, ApplyDeferred, current_apply_budget

    class MixedClient(wf.FakeClient):
        def get_post(self, post_id):
            return self.posts[post_id]

        def update_post(self, post_id, payload):
            self.post = self.get_post(post_id)
            return super().update_post(post_id, payload)

    post = wf.WorkflowTests().post()
    client = MixedClient(post)
    client.posts = {i: {**copy.deepcopy(post), "id": i} for i in (1, 2)}
    before = copy.deepcopy(client.posts[1])
    monkeypatch.setenv("HERMES_SESSION_ID", "cooperative-apply")
    require = ApplyBudget.require

    def slow_first(self, phase, *, requests=1):
        if self.has_sibling and phase == "ready_commit":
            raise ApplyDeferred(phase)
        return require(self, phase, requests=requests)

    monkeypatch.setattr(ApplyBudget, "require", slow_first)
    batch = {"schema_version": 1, "batch_id": "cooperative", "items": [
        {"post_id": i, "editorial": wf.editorial_payload()} for i in (1, 2)
    ]}
    result = _apply_editorial_batch(client, configure, tmp_path, batch, apply_deadline=time.monotonic() + 180)
    assert [(row["post_id"], row["status"]) for row in result["posts"]] == [(1, "deferred"), (2, "ready")]
    assert result["posts"][0]["phase"] == "ready_commit"
    assert result["continuation"] == {"action": "continue_distinct_if_admitted",
                                      "local_deferred_post_ids": [1],
                                      "reconcile_before_retry_post_ids": [1], "cycle_stop": False}
    assert client.posts[1] == before
    assert [post_id for post_id, _ in client.updated] == [2]
    assert json.loads((tmp_path / "work/locks/1.lock").read_text())["released"] is True
    attempt, = (tmp_path / "work/batches/cooperative").glob("apply-1-*.json")
    audit = json.loads(attempt.read_text())
    assert audit["status"] == "returned" and audit["result_status"] == "deferred"
    assert not audit.get("deadline_interrupted")
    assert current_apply_budget.get() is None
    monkeypatch.setenv("HERMES_SESSION_ID", "cooperative-apply-next")
    monkeypatch.setattr(ApplyBudget, "require", require)
    retry = _apply_editorial_batch(client, configure, tmp_path, batch, apply_deadline=time.monotonic() + 180)
    assert [(row["post_id"], row["status"]) for row in retry["posts"]] == [(1, "ready"), (2, "noop")]


def test_cooperative_apply_does_not_start_post_without_time(tmp_path, configure):
    import time

    output = _apply_editorial_batch(object(), configure, tmp_path, {
        "schema_version": 1, "batch_id": "no-time",
        "items": [{"post_id": 1}, {"post_id": 2}],
    }, apply_deadline=time.monotonic() + 2)
    assert output["stopped"] == "deadline_reached"
    assert output["stop_budget"]["phase"] == "start_post"
    assert output["stop_budget"]["remaining_ms"] < output["stop_budget"]["required_ms"]
    assert output["remaining_post_ids"] == [1, 2]
    assert not output["posts"]
    assert not (tmp_path / "work/locks").exists()


def test_prepare_does_not_admit_two_new_contexts_with_one_touch_slot(tmp_path, configure, monkeypatch):
    from dataclasses import replace
    from unicornio_editor import session_budget

    monkeypatch.setenv("HERMES_SESSION_ID", "bounded-prepare")
    cfg = replace(configure, max_posts_touched_per_run=10)
    client = Client({1: make(1), 2: make(2)})
    for pid in range(100, 109):
        session_budget.record_touch(tmp_path, pid, cfg)
    result = prepare_batch(client, cfg, tmp_path, [1, 2])
    assert [row["status"] for row in result["items"]] == ["prepared", "deferred"]
    assert result["items"][1]["error_code"] == "prepare_session_capacity_deferred"
    assert result["next_step"]["post_ids"] == [1]
    assert session_budget.status(tmp_path, cfg)["remaining_posts"] == 1


def test_blocked_first_prepare_does_not_consume_sibling_capacity(tmp_path, configure, monkeypatch):
    from dataclasses import replace
    from unicornio_editor import session_budget

    monkeypatch.setenv("HERMES_SESSION_ID", "bounded-prepare-lock")
    cfg = replace(configure, max_posts_touched_per_run=10)
    client = Client({1: make(1), 2: make(2)})
    for pid in range(100, 109):
        session_budget.record_touch(tmp_path, pid, cfg)
    with LockManager(tmp_path / "work" / "locks", ttl=900).acquire(1):
        result = prepare_batch(client, cfg, tmp_path, [1, 2])
    assert [row["status"] for row in result["items"]] == ["lock_blocked", "prepared"]
    assert result["next_step"]["post_ids"] == [2]
    assert session_budget.status(tmp_path, cfg)["remaining_posts"] == 1
