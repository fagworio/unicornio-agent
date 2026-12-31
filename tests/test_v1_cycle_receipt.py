import json
from pathlib import Path

import pytest

from unicornio_editor import v1_cycle_receipt as receipt


@pytest.fixture
def cycle(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_SESSION_ID", "local-fixture-cycle")
    monkeypatch.setenv("UNICORNIO_RUN_SOURCE", "test")
    monkeypatch.setattr(receipt, "_checked_out_revision", lambda root: "a" * 40)

    def event(command, result, *, post_ids=(), input_path=None):
        token = receipt.start_v1_cycle_stage(tmp_path, command, input_post_ids=post_ids, input_path=input_path)
        assert token
        receipt.record_v1_cycle_stage(tmp_path, command, token, result)

    def read():
        files = list((tmp_path / "work").glob("editorial-cycle-*.json"))
        assert len(files) == 1
        return json.loads(files[0].read_text())

    return tmp_path, event, read


def test_receipt_records_cycle_then_closes_on_explicit_budget_reason(cycle):
    root, event, read = cycle
    event("cards", {"cards": [{"id": i, "title": "private-post-title"} for i in range(1, 6)]})
    event("prepare-batch", {"items": [{"post_id": i, "status": "prepared"} for i in (1, 2)]}, post_ids=[1, 2])
    event("prepare-batch", {"items": [{"post_id": i, "status": "prepared"} for i in (3, 4)]}, post_ids=[3, 4])
    output = root / "editorial.output.json"
    output.write_text(json.dumps({"results": [
        {"post_id": i, "status": "ok", "editorial": {"cleaned_html": "private-article"}} for i in (1, 2)
    ]}))
    event("editorial-generate-batch", {
        "output": str(output), "media_input": {"posts": [{"post_id": 2, "source": "https://private.invalid"}]},
    }, post_ids=[1, 2])
    event("media-resolve-batch", {"posts": [{"post_id": 2}]}, post_ids=[2])
    event("apply-batch", {"posts": [
        {"post_id": 1, "status": "ready"},
        {"post_id": 2, "status": "partial", "next_retry_at": "2026-12-03T21:00:00Z", "detail": "private-detail"},
    ]}, post_ids=[1, 2])
    event("cards", {"count": 0, "cards": [], "stop": "private-ledger-description", "error_code": "budget_exhausted"})
    work = read()
    assert work["status"] == "open"
    assert work["terminal_reason"] == "unconfirmed"
    assert work["stages"][-1]["command_stop_kind"] == "budget"
    result = receipt.finish_v1_cycle(root, "budget_exhausted")
    assert result["status"] == "closed"
    report = read()
    assert report["terminal_reason"] == "budget_exhausted"
    assert report["selected_post_ids"] == [1, 2, 3, 4, 5]
    assert report["prepared_post_ids"] == [1, 2, 3, 4]
    assert report["generation_input_post_ids"] == [1, 2]
    assert report["generated_post_ids"] == [1, 2]
    assert report["media_planned_post_ids"] == [2] == report["media_resolve_post_ids"]
    assert report["applied_post_ids"] == [1, 2] == report["apply_reported_post_ids"]
    assert report["ready_post_ids"] == [1]
    assert report["deferred_post_ids"] == [2]
    assert report["remaining_post_ids"] == [3, 4, 5]
    assert report["unreconciled_commands"] == []
    assert report["single_checkout_source_sha"] == "a" * 40
    one, two, three, four, five = report["post_progress"]
    assert [stage["status"] for stage in one["stages"].values()] == ["selected", "prepared", "generated", "ready"]
    assert [stage["status"] for stage in two["stages"].values()] == [
        "selected", "prepared", "generated", "discovery_reported", "partial",
    ]
    assert two["stages"]["apply"]["retry"]["next_retry_at"] == "2026-12-03T21:00:00+00:00"
    assert three["latest_stage"] == four["latest_stage"] == "preparation"
    assert three["stages"]["preparation"]["status"] == "prepared"
    assert five["latest_stage"] == "selection"
    assert report["terminal"]["diagnostic"] == {
        "evidence": "last_command_signal", "command": "cards", "stage": "selection",
        "invocation_id": report["stages"][-1]["invocation_id"], "signal": "budget",
    }
    raw = Path(result["receipt"]).read_text()
    assert "private-" not in raw
    assert output.name not in raw


def test_killed_generation_remains_open_and_is_not_inferred_ready(cycle):
    root, event, read = cycle
    event("cards", {"cards": [{"id": 7}]})
    input_path = root / "editorial.input.json"
    input_path.write_text('{"posts":[{"post_id":7,"content":"secret"}]}')
    assert receipt.start_v1_cycle_stage(root, "editorial-generate-batch", input_path=input_path)
    assert read()["unreconciled_commands"] == ["editorial-generate-batch"]
    assert read()["remaining_post_ids"] == [7]
    assert receipt.finish_v1_cycle(root, "complete")["terminal_reason"] == "work_remaining"
    assert read()["terminal"]["reported_reason"] == "complete"
    assert read()["generated_post_ids"] == [] == read()["ready_post_ids"]


def test_explicit_post_refusal_does_not_count_as_apply_or_leave_sibling(cycle):
    root, event, read = cycle
    event("cards", {"cards": [{"id": 1}, {"id": 2}]})
    event("apply-batch", {"posts": [
        {"post_id": 1, "status": "preflight_blocked", "error_code": "insufficient_substantive_paragraphs"},
        {"post_id": 2, "status": "ready", "dry_run": True},
    ]}, post_ids=[1, 2])
    report = read()
    assert report["apply_reported_post_ids"] == [1, 2]
    assert report["applied_post_ids"] == report["ready_post_ids"] == []
    assert report["remaining_post_ids"] == [2]
    assert report["stages"][-1]["post_results"][0]["reason_code"] == "insufficient_substantive_paragraphs"
    assert receipt.finish_v1_cycle(root, "complete")["terminal_reason"] == "work_remaining"


def test_mixed_or_unknown_revisions_are_not_attributed_to_one_commit(cycle, monkeypatch):
    _, event, read = cycle
    event("cards", {"cards": [{"id": 1}]})
    assert read()["single_checkout_source_sha"] == "a" * 40
    monkeypatch.setattr(receipt, "_checked_out_revision", lambda root: "b" * 40)
    event("prepare-batch", {"items": [{"post_id": 1, "status": "prepared"}]}, post_ids=[1])
    monkeypatch.setattr(receipt, "_checked_out_revision", lambda root: None)
    event("apply", {"post_id": 1, "status": "partial"}, post_ids=[1])
    assert read()["checkout_source_revisions"] == ["a" * 40, "b" * 40]
    assert read()["single_checkout_source_sha"] is None


def test_without_session_or_storage_no_receipt_or_pipeline_error(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    assert receipt.start_v1_cycle_stage(tmp_path, "cards") is None
    assert receipt.finish_v1_cycle(tmp_path, "complete") == {"status": "not_recorded"}
    assert not (tmp_path / "work").exists()
    monkeypatch.setenv("HERMES_SESSION_ID", "local-storage-error")
    monkeypatch.setenv("UNICORNIO_RUN_SOURCE", "test")
    (tmp_path / "work").write_text("not-a-directory")
    assert receipt.start_v1_cycle_stage(tmp_path, "cards") is None
    assert receipt.finish_v1_cycle(tmp_path, "complete") == {"status": "not_recorded"}


def test_cli_cards_and_finish_act_on_same_durable_receipt(cycle, monkeypatch, capsys):
    from unicornio_editor import cli
    from unicornio_editor.config import Config

    root, _, read = cycle
    config = Config("wordpress", "https://wp.test", "/wp-json/wp/v2", dry_run=False)
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: config)
    monkeypatch.setattr(cli, "WordPressClient", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "_carregar_env_do_projeto", lambda: None)
    monkeypatch.setattr(cli, "_record_cmd_output", lambda *_: None)
    monkeypatch.setattr(cli, "build_cards", lambda *args, **kwargs: {
        "cards": [{"id": 8}], "pending_scan_complete": False, "has_more_pending": True,
    })
    assert cli.main(["cards", "--compact", "--root", str(root)]) == 0
    assert json.loads(capsys.readouterr().out)["cards"][0]["id"] == 8
    assert read()["remaining_post_ids"] == [8]
    assert cli.main(["editorial-cycle-finish", "--reason", "deadline_reached", "--root", str(root)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["terminal_reason"] == "deadline_reached"
    assert output["remaining_post_ids"] == [8]
    assert read()["status"] == "closed"
    stage = read()["stages"][0]
    assert stage["budget_before"]["posts_touched_count"] == stage["budget_after"]["posts_touched_count"] == 0
    assert stage["command_duration_ms"] >= 0
    assert read()["terminal"]["diagnostic"] == {"evidence": "not_recorded"}


def test_git_stamp_requires_actual_clean_tracked_source(tmp_path, monkeypatch):
    import subprocess

    module = tmp_path / "src" / "unicornio_editor" / "v1_cycle_receipt.py"
    module.parent.mkdir(parents=True)
    module.write_text("# fixture source\n")
    cli = module.parent / "cli.py"
    cli.write_text("# fixture CLI\n")
    monkeypatch.setattr(receipt, "__file__", str(module))

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("add", "src/unicornio_editor/cli.py")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
    assert receipt._checked_out_revision(tmp_path) is None
    git("add", "src/unicornio_editor/v1_cycle_receipt.py")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "receipt")
    assert receipt._checked_out_revision(tmp_path) == git("rev-parse", "HEAD")
    cli.write_text("# modified fixture CLI\n")
    assert receipt._checked_out_revision(tmp_path) is None
    assert receipt._checked_out_revision(tmp_path.parent) is None


def test_global_failure_keeps_bounded_command_evidence(cycle):
    root, event, read = cycle
    event("cards", {"cards": [{"id": 1}, {"id": 2}]})
    token = receipt.start_v1_cycle_stage(root, "prepare-batch", input_post_ids=[1])
    receipt.record_v1_cycle_stage(
        root, "prepare-batch", token, {"error": "private-request", "batch_id": "batch-a"},
        error_kind="global", failure_category="wordpress", failure_code="wordpress_error",
        http_status=503, exit_code=2,
    )
    assert receipt.finish_v1_cycle(root, "global_failure")["terminal_reason"] == "global_failure"
    report = read()
    assert report["terminal"]["diagnostic"] == {
        "evidence": "last_command_failure", "command": "prepare-batch", "stage": "preparation",
        "invocation_id": token, "category": "wordpress", "code": "wordpress_error",
        "http_status": 503, "exit_code": 2,
    }
    assert report["remaining_post_ids"] == [1, 2]
    assert "private-request" not in json.dumps(report)


def test_reported_global_failure_does_not_blame_a_successful_command(cycle):
    root, event, read = cycle
    event("cards", {"cards": [{"id": 1}]})
    report = receipt.finish_v1_cycle(root, "global_failure")
    assert report["terminal_reason"] == "global_failure"
    assert read()["terminal"]["diagnostic"] == {"evidence": "not_recorded"}


def test_post_reasons_classified_without_inventing_unknown_errors(cycle):
    _, event, read = cycle
    event("apply-batch", {"posts": [
        {"post_id": 1, "status": "preflight_blocked", "error_code": "list_media_items_mismatch"},
        {"post_id": 2, "status": "blocked", "error_code": "private-untrusted-code"},
        {"post_id": 3, "status": "ready"},
    ]})
    report = read()
    assert report["stages"][-1]["post_results"] == [
        {"post_id": 1, "status": "preflight_blocked", "reason_code": "list_media_items_mismatch",
         "reason_category": "editorial_structure"},
        {"post_id": 2, "status": "blocked"},
        {"post_id": 3, "status": "ready"},
    ]
    assert report["ready_post_ids"] == [3]


def test_cli_wordpress_failure_keeps_exit_path_and_sanitizes_receipt(cycle, monkeypatch, capsys):
    from unicornio_editor import cli
    from unicornio_editor.config import Config
    from unicornio_editor.wordpress import WordPressError

    root, _, read = cycle
    config = Config("wordpress", "https://wp.test", "/wp-json/wp/v2", dry_run=False)
    monkeypatch.setattr(cli, "load_config", lambda: config)
    monkeypatch.setattr(cli, "WordPressClient", lambda *_: object())
    monkeypatch.setattr(cli, "_carregar_env_do_projeto", lambda: None)

    def fail(*args, **kwargs):
        raise WordPressError("private-detail", status_code=503, api_code="private-api-code")

    monkeypatch.setattr(cli, "build_cards", fail)
    assert cli.main(["cards", "--root", str(root)]) == 2
    err = json.loads(capsys.readouterr().err)
    assert err["status_code"] == 503 and err["error_code"] == "wordpress_error"
    assert cli.main(["editorial-cycle-finish", "--reason", "global_failure", "--root", str(root)]) == 0
    report = read()
    assert report["terminal"]["diagnostic"]["stage"] == "selection"
    assert report["terminal"]["diagnostic"]["exit_code"] == 2
    assert report["terminal"]["diagnostic"]["http_status"] == 503
    assert "private-" not in json.dumps(report)


def test_supervised_apply_kill_preserves_post_evidence_and_ignores_later_cards(cycle, monkeypatch, capsys):
    import subprocess
    import sys

    from unicornio_editor import cli
    from unicornio_editor.config import Config

    root, event, read = cycle
    batch_dir = root / "work" / "batches" / "b-kill"
    batch_dir.mkdir(parents=True)
    payload = batch_dir / "editorial.output.json"
    envelope = {"batch_id": "b-kill", "results": [
        {"post_id": 1, "editorial": {}}, {"post_id": 2, "editorial": {}},
    ]}
    payload.write_text(json.dumps(envelope))
    original_popen = subprocess.Popen

    def fixture_writer(command, **kwargs):
        if command[1:3] != ["-m", "unicornio_editor.cli"]:
            return original_popen(command, **kwargs)
        return original_popen([sys.executable, "-c", """
import json, os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
batch = root / "work" / "batches" / "b-kill"
for post_id in (1, 2):
    post = root / "backups" / str(post_id)
    post.mkdir(parents=True)
    (post / "apply.latest.json").write_text(json.dumps(
        {"post_id": post_id, "batch_id": "b-kill", "status": "ready"}))
    (batch / f"apply-{post_id}-attempt.json").write_text(json.dumps(
        {"post_id": post_id, "batch_id": "b-kill",
         "status": "returned" if post_id == 1 else "in_progress",
         "effects_unknown": post_id == 2,
         "cycle_invocation_id": os.environ["UNICORNIO_V1_APPLY_INVOCATION"]}))
(batch / "apply-2-stale.json").write_text(json.dumps(
    {"post_id": 2, "batch_id": "b-kill", "status": "in_progress",
     "effects_unknown": True, "cycle_invocation_id": "a" * 32}))
time.sleep(30)
""", str(root)], **kwargs)

    monkeypatch.setattr(cli.subprocess, "Popen", fixture_writer)
    assert cli.main(["apply-batch", str(payload), "--root", str(root), "--deadline-seconds", "1"]) == 124
    output = json.loads(capsys.readouterr().out)
    assert output["receipt_recorded"] is True
    assert output["interrupted_post_ids"] == [2]
    event("cards", {"cards": [{"id": 3}]})
    receipt.finish_v1_cycle(root, "deadline_reached")
    saved = read()
    interrupted, selection = saved["stages"]
    assert interrupted["invocation_id"] == output["invocation_id"]
    assert interrupted["batch_id"] == "b-kill"
    assert interrupted["input_post_ids"] == [1, 2]
    assert interrupted["interruption"] == {"exit_code": 124, "deadline_seconds": 1, "effects_unknown": True}
    assert selection["state"] == "returned"
    assert saved["unreconciled_commands"] == ["apply-batch"]
    assert saved["ready_post_ids"] == []
    assert saved["terminal"]["interrupted_apply"] == [
        {"invocation_id": output["invocation_id"], "batch_id": "b-kill", "input_post_ids": [1, 2]},
    ]

    # The second attempt was killed between writing apply.latest and returning.
    # Neither that same-batch file nor a stale prior batch authorizes replay.
    expected = {"post_id": 1, "batch_id": "b-kill", "status": "returned", "effects_unknown": False,
                "cycle_invocation_id": output["invocation_id"]}
    assert json.loads((batch_dir / "apply-1-attempt.json").read_text()) == expected
    assert json.loads((batch_dir / "apply-2-attempt.json").read_text())["deadline_interrupted"] is True
    assert "deadline_interrupted" not in json.loads((batch_dir / "apply-2-stale.json").read_text())
    for batch_id in ("b-kill", "b-stale"):
        (root / "backups/2/apply.latest.json").write_text(
            json.dumps({"post_id": 2, "batch_id": batch_id, "status": "ready"})
        )
        result = cli._apply_editorial_batch(
            object(), Config("wordpress", "http://wp.test", "/wp-json/wp/v2", dry_run=False),
            root, {"batch_id": "b-kill", "items": [{"post_id": 1}, {"post_id": 2}]},
        )
        assert result["stopped"] == "apply_batch_requires_reconciliation"
        assert result["unresolved_post_ids"] == [2]
        assert not (batch_dir / "apply.manifest.json").exists()


def test_supervisor_cannot_override_completed_or_mismatched_invocation(cycle):
    root, _, read = cycle
    completed = receipt.start_v1_cycle_stage(root, "apply-batch", input_post_ids=[1])
    sibling = receipt.start_v1_cycle_stage(root, "apply-batch", input_post_ids=[2])
    receipt.record_v1_cycle_stage(root, "apply-batch", completed, {"posts": [{"post_id": 1, "status": "ready"}]})
    assert not receipt.interrupt_v1_apply(root, completed, 180)
    assert not receipt.interrupt_v1_apply(root, "f" * 32, 180)
    result = read()
    assert result["ready_post_ids"] == [1]
    assert result["stages"][1]["invocation_id"] == sibling
    assert result["stages"][1]["state"] == "started"


def test_apply_phase_does_not_break_work_when_telemetry_fails(tmp_path, monkeypatch):
    from unicornio_editor import workflow

    monkeypatch.setenv("UNICORNIO_BATCH_STAGE", "apply")

    def unavailable(*_args, **_kwargs):
        raise OSError("telemetry unavailable")

    monkeypatch.setattr(workflow, "append_telemetry", unavailable)
    assert workflow._timed_apply_phase("media_preflight", lambda: 42, tmp_path, 1) == 42
    with pytest.raises(LookupError, match="original failure"):
        def operation():
            raise LookupError("original failure")
        workflow._timed_apply_phase("media_preflight", operation, tmp_path, 1)


def test_supervised_apply_child_records_its_own_result_without_new_stage(cycle, monkeypatch):
    from unicornio_editor import cli

    root, _, read = cycle
    monkeypatch.setenv("WORDPRESS_URL", "https://wp.test")
    payload = root / "invalid.json"
    payload.write_text('{"batch_id":"bad-batch","results":"invalid"}')
    monkeypatch.chdir(root)
    result = cli.main(["apply-batch", str(payload), "--root", str(root), "--deadline-seconds", "15"])
    assert result == 2
    stage, = read()["stages"]
    assert stage["batch_id"] == "bad-batch"
    assert stage["state"] == "failed"
    assert stage["command_failure"]["exit_code"] == 2


def test_cooperative_deferral_is_not_ready_or_a_killed_command(cycle):
    root, event, read = cycle
    event("cards", {"cards": [{"id": 1}, {"id": 2}]})
    event("apply-batch", {"posts": [
        {"post_id": 1, "status": "deferred", "error_code": "apply_time_deferred"},
        {"post_id": 2, "status": "ready"},
    ]})
    saved = read()
    assert saved["ready_post_ids"] == [2]
    assert saved["deferred_post_ids"] == [1]
    assert saved["remaining_post_ids"] == [1]
    assert saved["unreconciled_commands"] == []
    assert saved["stages"][-1]["post_results"][0]["reason_category"] == "time_budget"


def test_receipt_records_observed_budget_retry_and_timings_without_payload(cycle, monkeypatch):
    root, event, read = cycle
    monkeypatch.setattr(receipt, "_now", lambda: "2026-12-11T10:59:59.000+00:00")
    event("cards", {"cards": [{"id": 1, "state": "partial", "retry_mode": "featured_only", "attempts": 2}]})
    event("prepare-batch", {"items": [{"post_id": 1, "status": "prepared", "editorial_mode": "verified_media_resume"}]})
    token = receipt.start_v1_cycle_stage(root, "apply-batch", input_post_ids=[1, 2, 3])
    monkeypatch.setattr(receipt, "_now", lambda: "2026-12-11T11:00:01.875+00:00")
    receipt.record_v1_cycle_stage(
        root, "apply-batch", token, {
            "session": {"context_bytes_used": 150, "context_bytes_budget": 200, "remaining_posts": 0,
                        "posts_touched": [1], "session_id": "private-id"},
            "posts": [
                {"post_id": 1, "status": "deferred", "error_code": "apply_time_deferred",
                 "phase": "ready_commit", "retryable": True, "next_retry_at": "private-unsafe",
                 "budget": {"kind": "writer_phase", "remaining_ms": 64000, "required_ms": 65000,
                            "http_timeout_ms": 30000, "secret": "private-budget"}},
                {"post_id": 2, "status": "needs_rework",
                 "images": {"required": 4, "valid": 4, "url": "https://private.test"},
                 "failed": [{"name": "qualidade_texto", "detail": "private-copy"}, {"name": "private-code"}]},
            ],
            "remaining_post_ids": [3],
        }, apply_timings_ms={1: 710, 2: 503, 3: True},
    )
    saved = read()
    assert saved["stages"][-1]["budget_after"] == {
        "remaining_posts": 0, "context_bytes_used": 150, "context_bytes_budget": 200, "remaining_context_bytes": 50,
    }
    assert "budget_before" not in saved["stages"][-1]
    assert saved["stages"][-1]["command_duration_ms"] == 2875
    one, two, three = saved["post_progress"]
    assert one["apply_time_deferred_count"] == 1
    assert one["stages"]["selection"]["retry"] == {"attempts": 2, "mode": "featured_only"}
    assert one["stages"]["preparation"]["retry"] == {"editorial_mode": "verified_media_resume"}
    assert one["stages"]["apply"] == {
        "invocation_id": token, "status": "deferred", "reason_category": "time_budget",
        "reason_code": "apply_time_deferred", "deferred": True, "retry": {"retryable": True},
        "deferred_phase": "ready_commit", "apply_duration_ms": 710,
        "deferred_budget": {"kind": "writer_phase", "remaining_ms": 64000,
                            "required_ms": 65000, "http_timeout_ms": 30000},
    }
    assert two["stages"]["apply"]["images"] == {"required": 4, "valid": 4}
    assert two["stages"]["apply"]["failed_checks"] == ["qualidade_texto"]
    assert three["stages"]["apply"] == {"invocation_id": token, "status": "not_processed"}
    assert saved["ready_post_ids"] == []
    assert "private-" not in json.dumps(saved)
    assert "private.test" not in json.dumps(saved)


def test_selection_stop_attributes_only_previously_observed_exhaustion(cycle):
    root, _, read = cycle
    token = receipt.start_v1_cycle_stage(root, "cards")
    receipt.record_v1_cycle_stage(
        root, "cards", token, {"error_code": "budget_exhausted", "session": {"remaining_posts": 1}},
        budget_before={"remaining_posts": 0, "posts_reserved_capacity_count": 0, "context_budget_exceeded": False},
    )
    receipt.finish_v1_cycle(root, "budget_exhausted")
    assert read()["terminal"]["diagnostic"]["resource"] == "posts_touched"


def test_cli_receipt_observes_context_after_charging_last_output(cycle, monkeypatch):
    from unicornio_editor import cli, config, session_budget

    root, _, read = cycle
    cfg = config.Config("wordpress", "https://wp.test", "/wp-json/wp/v2",
                        dry_run=False, session_context_bytes_budget=100)
    monkeypatch.setattr(config, "load_config", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(cli, "WordPressClient", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "_carregar_env_do_projeto", lambda: None)
    monkeypatch.setattr(cli, "build_cards", lambda *args, **kwargs: {
        "cards": [{"id": 8}], "pending_scan_complete": False, "has_more_pending": True,
    })
    session_budget.record_context_bytes(root, 90, cfg)
    assert cli.main(["cards", "--compact", "--root", str(root)]) == 0
    stage = read()["stages"][0]
    assert stage["budget_before"]["context_bytes_used"] == 90
    final = session_budget.status(root, cfg)
    assert final["context_budget_exceeded"] and final["remaining_posts"] > 0
    assert stage["budget_after"]["context_bytes_used"] == final["context_bytes_used"]
    assert cli.main(["editorial-cycle-finish", "--reason", "budget_exhausted", "--root", str(root)]) == 0
    terminal = read()["terminal"]
    assert terminal["budget_after_last_command"]["context_bytes_used"] == final["context_bytes_used"]
    assert "resource" not in terminal["diagnostic"]


def test_budget_closure_keeps_post_output_observation_without_claiming_cause(cycle):
    root, _, read = cycle
    token = receipt.start_v1_cycle_stage(root, "apply-batch", input_post_ids=[1])
    receipt.record_v1_cycle_stage(
        root, "apply-batch", token, {"posts": [{"post_id": 1, "status": "partial"}]},
        budget_before={"context_bytes_used": 90, "context_bytes_budget": 100,
                       "context_budget_exceeded": False, "remaining_posts": 5},
        budget_after={"context_bytes_used": 168, "context_bytes_budget": 100,
                      "context_budget_exceeded": True, "remaining_posts": 5,
                      "session_id": "never-store-this"},
    )
    receipt.finish_v1_cycle(root, "budget_exhausted")
    terminal = read()["terminal"]
    assert terminal["diagnostic"]["evidence"] == "not_recorded"
    assert "resource" not in terminal["diagnostic"]
    assert terminal["budget_after_last_command"] == {
        "context_bytes_used": 168, "context_bytes_budget": 100,
        "remaining_posts": 5, "context_budget_exceeded": True, "remaining_context_bytes": 0,
    }
    assert "never-store-this" not in json.dumps(terminal)


def test_discovery_and_retained_media_refusal_are_not_apply_or_ready(cycle):
    _, event, read = cycle
    event("media-resolve-batch", {
        "posts": [{"post_id": 1, "candidates": [{"source_page_url": "https://private.test"}]}],
        "rejected_posts": [{"post_id": 2, "error_code": "retained_media_input_invalid", "field": "existing_media_ids"}],
    }, post_ids=[1, 2])
    saved = read()
    one, two = saved["post_progress"]
    assert one["stages"]["media"]["status"] == "discovery_reported"
    assert two["stages"]["media"]["status"] == "preflight_blocked"
    assert two["stages"]["media"]["reason_code"] == "retained_media_input_invalid"
    assert saved["applied_post_ids"] == saved["ready_post_ids"] == []
    assert "private.test" not in json.dumps(saved)


def test_reconciliation_requires_explicit_per_id_evidence(cycle):
    _, event, read = cycle
    event("apply-batch", {
        "stopped": "apply_batch_requires_reconciliation",
        "unresolved_post_ids": [1],
        "remaining_post_ids": [1, 2],
    }, post_ids=[1, 2])
    one, two = read()["post_progress"]
    assert one["stages"]["apply"]["status"] == "reconciliation_required"
    assert two["stages"]["apply"]["status"] == "not_processed"


def test_budget_caps_media_calls_and_preserves_a_sibling_margin():
    import time
    from unicornio_editor.apply_budget import ApplyBudget, ApplyDeferred

    deadline = time.monotonic() + 85
    budget = ApplyBudget(deadline, http_timeout=10, has_sibling=True)
    assert 0 < budget.media_timeout(90, "featured_vision", calls=2) <= 12.5
    assert budget.media_timeout(1, "featured_vision") == 1
    with pytest.raises(ApplyDeferred, match="featured_vision"):
        ApplyBudget(time.monotonic() + 30, http_timeout=10, has_sibling=True).media_timeout(90, "featured_vision")


def test_receipt_keeps_compact_partial_counts_and_redacts_media_details():
    from unicornio_editor.v1_cycle_receipt import _outcomes

    rows = _outcomes([
        {"post_id": 1, "status": "partial", "partial": {
            "required": 4, "completed": 3, "missing": 1,
            "featured": {"url": "https://private.example/cover"},
        }},
        {"post_id": 2, "status": "partial", "partial": {
            "required": 4, "completed": 4, "missing": 0,
        }},
        {"post_id": 3, "status": "partial", "partial": {
            "required": True, "completed": "2", "missing": -1,
        }},
        {"post_id": 4, "status": "preflight_blocked", "error_code": "partial_resume_text_review_required",
         "retryable": False},
    ])
    assert rows[0]["images"] == {"required": 4, "valid": 3, "missing": 1}
    assert rows[1]["images"] == {"required": 4, "valid": 4, "missing": 0}
    assert "images" not in rows[2] and "private.example" not in str(rows)
    assert rows[3]["reason_code"] == "partial_resume_text_review_required"
    assert rows[3]["retry"] == {"retryable": False}


@pytest.mark.parametrize("failure", ["timeout", "rate_limited"])
def test_generation_provider_error_projects_only_safe_timeout_numbers(cycle, monkeypatch, capsys, failure):
    from unicornio_editor import cli, editorial_provider
    from unicornio_editor.ai_provider import AIProviderError
    from unicornio_editor.config import Config

    root, _, read = cycle
    config = Config("wordpress", "https://wp.test", "/wp-json/wp/v2", editorial_provider="hermes")
    monkeypatch.setattr(cli, "load_config", lambda: config)
    monkeypatch.setattr(cli, "WordPressClient", lambda *_: object())
    monkeypatch.setattr(cli, "_carregar_env_do_projeto", lambda: None)
    monkeypatch.setattr(editorial_provider, "hermes_command_available", lambda _: True)
    source = root / "editorial.input.json"
    source.write_text(json.dumps({
        "batch_id": "test-provider-receipt",
        "posts": [{"post_id": 5, "cleaned_html": "<p>private-prose</p>"}],
    }))

    def fail(*args, **kwargs):
        metadata = {
            "configured_timeout_seconds": 90.0,
            "process_spawn_elapsed_ms": "private-string",
            "provider_call_elapsed_ms": 90012.1,
            "process_returncode": -9,
            "total_elapsed_ms": float("nan"),
            "raw_stderr": "private-stderr",
        }
        if failure == "rate_limited":
            metadata.update(http_status=429, retry_after_seconds=120)
        raise AIProviderError("provider unavailable", failure_class=failure, metadata=metadata)

    monkeypatch.setattr(editorial_provider, "call_hermes_oneshot", fail)
    assert cli.main(["editorial-generate-batch", str(source), "--root", str(root)]) == 2
    err = json.loads(capsys.readouterr().err)
    assert err["error_code"] == failure and err["retryable"] is True
    assert "raw_stderr" not in err and "timeout_measurements" not in err
    before = read()["stages"][-1]
    assert before["input_post_ids"] == [5]
    assert cli.main(["editorial-cycle-finish", "--root", str(root), "--reason", "global_failure"]) == 0
    report = read()
    assert report["terminal"]["reported_reason"] == "global_failure"
    assert report["terminal_reason"] == "global_failure"
    event = report["stages"][-1]
    assert event["invocation_id"] == before["invocation_id"]
    expected = {"category": "editorial_provider", "code": failure, "exit_code": 2}
    if failure == "timeout":
        expected["timeout_measurements"] = {
            "configured_timeout_seconds": 90.0,
            "provider_call_elapsed_ms": 90012.1,
            "process_returncode": -9,
        }
    else:
        expected["http_status"] = 429
        assert err["status_code"] == 429 and err["retry_after_seconds"] == 120
        assert err["resume_batch_id"] == "test-provider-receipt"
        assert (root / "work" / "editorial-provider-backoff.json").is_file()
    assert event["command_failure"] == expected
    assert report["ready_post_ids"] == []
    assert "private-" not in json.dumps(report)


def test_terminal_distinguishes_unsupported_deadline_from_safe_closure(cycle):
    root, event, read = cycle
    event("cards", {"cards": [{"id": 8}], "pending_scan_complete": False})
    result = receipt.finish_v1_cycle(root, "deadline_reached")
    terminal = read()["terminal"]
    assert terminal["reported_reason"] == "deadline_reached"
    assert terminal["observed_reason"] == result["observed_reason"] == "interrupted_undiagnosed"
    assert terminal["evidence_status"] == "insufficient"
    assert terminal["next_action"] == "resume"
    assert result["remaining_post_ids"] == [8]
    assert result["status"] == "closed"


def test_terminal_correctly_recognizes_exhausted_touch_budget_after_apply(cycle):
    root, _, read = cycle
    token = receipt.start_v1_cycle_stage(root, "apply-batch", input_post_ids=[8])
    receipt.record_v1_cycle_stage(
        root, "apply-batch", token, {"posts": [{"post_id": 8, "status": "partial"}]},
        budget_before={"remaining_posts": 1, "posts_touched_count": 9, "max_posts_touched": 10,
                       "posts_reserved_capacity_count": 0, "context_budget_exceeded": False},
        budget_after={"remaining_posts": 0, "posts_touched_count": 10, "max_posts_touched": 10,
                      "posts_reserved_capacity_count": 0, "context_budget_exceeded": False,
                      "context_bytes_used": 403037, "context_bytes_budget": 600000},
    )
    result = receipt.finish_v1_cycle(root, "budget_exhausted")
    assert result["observed_reason"] == "budget_exhausted"
    assert result["evidence_status"] == "proven"
    assert result["next_action"] == "wait"
    terminal = read()["terminal"]
    assert terminal["observation_source"] == "observed_touch_limit"
    assert terminal["diagnostic"] == {"evidence": "not_recorded"}


def test_terminal_rejects_false_complete_for_partial_scan(cycle):
    root, event, read = cycle
    event("cards", {"cards": [], "pending_scan_complete": False})
    result = receipt.finish_v1_cycle(root, "complete")
    assert result["terminal_reason"] == "work_remaining"
    assert result["observed_reason"] == "interrupted_undiagnosed"
    assert result["evidence_status"] == "insufficient"
    assert result["next_action"] == "resume"
    assert read()["terminal"]["reported_reason"] == "complete"


def test_terminal_complete_requires_empty_bounded_scan(cycle):
    root, event, read = cycle
    event("cards", {"cards": [], "pending_scan_complete": True})
    result = receipt.finish_v1_cycle(root, "complete")
    assert result["terminal_reason"] == "complete"
    assert result["observed_reason"] == "complete"
    assert result["evidence_status"] == "proven"
    assert result["next_action"] == "close"


def test_terminal_mismatched_reporter_reason_preserves_command_evidence(cycle):
    root, _, read = cycle
    token = receipt.start_v1_cycle_stage(root, "editorial-generate-batch", input_post_ids=[8])
    receipt.record_v1_cycle_stage(
        root, "editorial-generate-batch", token, {},
        error_kind="provider", failure_code="rate_limited", http_status=429, exit_code=2,
    )
    result = receipt.finish_v1_cycle(root, "deadline_reached")
    assert result["observed_reason"] == "provider_backoff"
    assert result["evidence_status"] == "contradictory"
    assert result["next_action"] == "wait"
    assert read()["terminal"]["reported_reason"] == "deadline_reached"
    assert result["remaining_post_ids"] == [8]


def test_terminal_interrupted_writer_never_implies_resume(cycle):
    root, event, read = cycle
    event("cards", {"cards": [{"id": 8}]})
    token = receipt.start_v1_cycle_stage(root, "apply-batch", input_post_ids=[8])
    assert receipt.interrupt_v1_apply(root, token, 180)
    result = receipt.finish_v1_cycle(root, "deadline_reached")
    assert result["observed_reason"] == "deadline_reached"
    assert result["evidence_status"] == "proven"
    assert result["next_action"] == "reconcile"
    assert result["remaining_post_ids"] == [8]


def test_terminal_missing_budget_fields_do_not_prove_stop(cycle):
    root, _, read = cycle
    token = receipt.start_v1_cycle_stage(root, "apply-batch", input_post_ids=[8])
    receipt.record_v1_cycle_stage(root, "apply-batch", token,
                                  {"posts": [{"post_id": 8, "status": "partial"}]},
                                  budget_after={"remaining_posts": 0})
    result = receipt.finish_v1_cycle(root, "budget_exhausted")
    assert result["observed_reason"] == "interrupted_undiagnosed"
    assert result["evidence_status"] == "insufficient"


@pytest.mark.parametrize("has_sibling,cutoff", [(False, 1170), (True, 1140)])
def test_v1_budget_handoff_leaves_strict_writer_margin(monkeypatch, has_sibling, cutoff):
    from unicornio_editor import apply_budget as module

    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    budget = module.ApplyBudget(1300, http_timeout=30, has_sibling=has_sibling)
    assert budget.media_deadline() == cutoff
    clock[0] = cutoff
    budget.require("featured_and_composition", requests=2)
    budget.require("ready_commit", requests=4)
    with pytest.raises(module.ApplyDeferred) as stopped:
        budget.media_timeout(120, "featured_vision")
    assert stopped.value.observation == {"kind": "media_window", "remaining_ms": 0,
                                         "required_ms": 0, "http_timeout_ms": 30000}
    # Writer protection still rejects insufficient reserve, including the
    # exact boundary that formerly collided with the media cutoff.
    clock[0] = 1235
    with pytest.raises(module.ApplyDeferred, match="featured_and_composition") as writer:
        budget.require("featured_and_composition", requests=2)
    assert writer.value.observation == {"kind": "writer_phase", "remaining_ms": 65000,
                                        "required_ms": 65000, "http_timeout_ms": 30000}


def test_normal_apply_batch_deadline_is_not_evidence_of_global_cycle_timeout(cycle):
    root, event, read = cycle
    event("apply-batch", {"stopped": "deadline_reached", "remaining_post_ids": [1]}, post_ids=[1])
    assert read()["stages"][-1]["command_stop_kind"] == "batch_time"
    saved = receipt.finish_v1_cycle(root, "deadline_reached")
    assert saved["observed_reason"] == "interrupted_undiagnosed"
    assert saved["evidence_status"] == "insufficient"


def test_closed_receipt_is_not_reopened_or_reclosed(cycle):
    root, event, _ = cycle
    event("cards", {"cards": [{"id": 7}]})
    closed = receipt.finish_v1_cycle(root, "work_remaining")
    path = Path(closed["receipt"])
    before = path.read_bytes()
    assert receipt.start_v1_cycle_stage(root, "prepare-batch", input_post_ids=[8]) is None
    assert receipt.finish_v1_cycle(root, "complete") == {"status": "not_recorded"}
    assert path.read_bytes() == before


def test_manual_dispatches_in_same_hermes_root_have_separate_receipts(tmp_path, monkeypatch):
    root_session = "local-" + "a" * 64
    monkeypatch.setenv("HERMES_SESSION_ID", root_session)
    monkeypatch.setenv("UNICORNIO_RUN_SOURCE", "manual")
    monkeypatch.setattr(receipt, "_checked_out_revision", lambda _: None)
    # The historical receipt has no explicit dispatch identity; preserve it,
    # including its unresolved stages and dates.
    old = receipt._path(tmp_path, root_session)
    old.parent.mkdir()
    old.write_text(json.dumps({"schema_version": 1, "run_id": root_session,
                               "started_at": "2026-12-07T22:02:11.080Z",
                               "updated_at": "2026-12-31T08:44:10.726Z",
                               "status": "open", "stages": [{
                                   "invocation_id": "f" * 32, "command": "apply-batch",
                                   "stage": "apply", "state": "started",
                                   "started_at": "2026-12-31T08:43:01Z",
                                   "input_post_ids": [99],
                               }], "unreconciled_commands": ["apply-batch"]}))
    original = old.read_bytes()
    for scope, post_id in (("1" * 32, 7), ("2" * 32, 8)):
        monkeypatch.setenv("UNICORNIO_V1_MANUAL_CYCLE_ID", scope)
        invocation = receipt.start_v1_cycle_stage(tmp_path, "cards")
        assert invocation
        receipt.record_v1_cycle_stage(tmp_path, "cards", invocation, {"cards": [{"id": post_id}]})
        closed = receipt.finish_v1_cycle(tmp_path, "work_remaining")
        assert closed["status"] == "closed"
        assert closed["remaining_post_ids"] == [post_id]
        assert Path(closed["receipt"]) != old
    assert len(list(old.parent.glob("editorial-cycle-*.json"))) == 3
    assert old.read_bytes() == original


def test_current_manual_hermes_session_requires_valid_dispatch_id_before_cli(tmp_path, monkeypatch, capsys):
    from unicornio_editor import cli

    monkeypatch.setenv("HERMES_SESSION_ID", "local-" + "a" * 64)
    monkeypatch.setenv("UNICORNIO_RUN_SOURCE", "manual")
    monkeypatch.delenv("UNICORNIO_V1_MANUAL_CYCLE_ID", raising=False)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: pytest.fail("must reject before config or WP"))
    for scope in ("", "../not-a-cycle"):
        monkeypatch.setenv("UNICORNIO_V1_MANUAL_CYCLE_ID", scope)
        assert cli.main(["cards", "--compact", "--root", str(tmp_path)]) == 2
        assert json.loads(capsys.readouterr().out)["error_code"] == "manual_receipt_cycle_id_required"
        assert receipt.start_v1_cycle_stage(tmp_path, "cards") is None
        assert receipt.finish_v1_cycle(tmp_path, "work_remaining") == {"status": "not_recorded"}
    assert not (tmp_path / "work").exists()


def test_manual_scope_does_not_change_cron_receipt_identity(tmp_path, monkeypatch):
    session = "local-" + "b" * 64
    monkeypatch.setenv("HERMES_SESSION_ID", session)
    monkeypatch.setenv("UNICORNIO_RUN_SOURCE", "cron")
    monkeypatch.setenv("UNICORNIO_V1_MANUAL_CYCLE_ID", "3" * 32)
    assert receipt._run_id() == session


def test_actual_cron_root_from_state_db_remains_unchanged(tmp_path, monkeypatch):
    import sqlite3

    child = "local-" + "c" * 64
    root = "local-" + "d" * 64
    state = tmp_path / "state.db"
    with sqlite3.connect(state) as db:
        db.execute("CREATE TABLE sessions (id, source, parent_session_id)")
        db.executemany("INSERT INTO sessions VALUES (?, ?, ?)", [
            (root, "cron", None), (child, "subagent", root),
        ])
    monkeypatch.setenv("HERMES_SESSION_ID", child)
    monkeypatch.setenv("HERMES_STATE_DB", str(state))
    monkeypatch.delenv("UNICORNIO_RUN_SOURCE", raising=False)
    monkeypatch.delenv("UNICORNIO_V1_MANUAL_CYCLE_ID", raising=False)
    assert not receipt.manual_receipt_scope_missing("cards")
    assert receipt._run_id() == root


def test_closed_manual_scope_rejects_new_cli_work_including_supervised_apply(tmp_path, monkeypatch, capsys):
    from unicornio_editor import cli

    monkeypatch.setenv("HERMES_SESSION_ID", "local-" + "e" * 64)
    monkeypatch.setenv("UNICORNIO_RUN_SOURCE", "manual")
    monkeypatch.setenv("UNICORNIO_V1_MANUAL_CYCLE_ID", "4" * 32)
    monkeypatch.setattr(receipt, "_checked_out_revision", lambda _: None)
    invocation = receipt.start_v1_cycle_stage(tmp_path, "cards")
    receipt.record_v1_cycle_stage(tmp_path, "cards", invocation, {"cards": []})
    closed = Path(receipt.finish_v1_cycle(tmp_path, "work_remaining")["receipt"])
    before = closed.read_bytes()
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: pytest.fail("must not start a new command"))
    monkeypatch.setattr(cli.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn writer"))
    commands = (
        ["cards", "--compact"],
        ["apply-batch", "unused.json", "--deadline-seconds", "180"],
    )
    for command in commands:
        assert cli.main([*command, "--root", str(tmp_path)]) == 2
        assert json.loads(capsys.readouterr().out)["error_code"] == "manual_receipt_unavailable"
    assert closed.read_bytes() == before
