#!/usr/bin/env python3
"""Provision, exercise, report, and destroy an isolated real WordPress E2E."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
COMPOSE_FILE = ROOT / "tests/wordpress/e2e/compose.yaml"
PYTHON_RUNNER = Path(os.environ.get("WP_E2E_PYTHON", str(ROOT / ".venv" / "bin" / "python")))
if not PYTHON_RUNNER.is_file():
    PYTHON_RUNNER = Path(sys.executable)
FAULT_PLUGIN = ROOT / "tests/wordpress/e2e/mu-plugins/unicornio-e2e-faults.php"
MU_PLUGINS = (
    ROOT / "wp/mu-plugins/unicornio-rest-meta.php",
    ROOT / "wp/mu-plugins/unicornio-status-awaiting-human.php",
    FAULT_PLUGIN,
)
SCENARIOS = (
    "test_v1_apply_time_deferral_keeps_uploaded_asset_and_advances_sibling",
    "test_v1_media_budget_cutoff_keeps_partial_and_advances_sibling",
    "test_v1_published_coverage_defers_only_same_event",
    "test_pending_transitions_to_awaiting_human_with_rest_readback",
    "test_existing_awaiting_human_without_changes_avoids_post",
    "test_awaiting_human_metadata_divergence_is_written_and_confirmed",
    "test_writer_is_idempotent_across_repeated_real_rest_calls",
    "test_controlled_status_post_failure_is_recorded_without_false_status_change",
    "test_interruption_after_status_post_before_readback_is_uncertain",
    "test_divergent_status_readback_does_not_confirm_writer",
    "test_historical_journal_without_writer_started_remains_compatible",
    "test_media_registry_v5_matches_confirmed_writer_transaction",
    "test_legacy_prewriter_isolation_uses_real_wordpress_readbacks_without_writes",
    "test_controlled_source_acquisition_composes_checklists_and_commits_ready_media",
    "test_automatic_media_pipeline_reaches_ready",
    "test_v2_media_invariant_keeps_attachment_and_healthy_post_reaches_ready",
    "test_credit_only_media_manifest_to_ready_and_idempotent",
    "test_v1_listicle_targets_manifest_apply_and_checklist_reach_ready",
    "test_v1_layout_preflight_blocks_bad_lead_and_sibling_reaches_ready",
    "test_v1_blocked_generation_records_local_disposition_and_continues",
    "test_automatic_media_pipeline_retries_without_partial_apply",
    "test_v1_safe_migration_reaches_ready_and_repeated_apply_is_noop",
    "test_rejected_media_candidate_is_replaced_before_ready_readback",
    "test_visual_identity_retry_persists_and_resumes_after_cooldown",
    "test_started_media_registry_checkpoint_recovers_with_real_wordpress_readbacks",
    "test_v1_five_card_batch_lock_isolation_uses_real_wordpress_readbacks",
    "test_v1_mixed_rework_retains_three_attachments_and_sibling_reaches_ready",
    "test_v1_mixed_rework_retains_two_attachments_and_sibling_reaches_ready",
    "test_v1_text_rework_with_complete_media_keeps_all_attachments",
    "test_v1_three_to_four_ready_then_reconciles_divergent_publish_readback",
    "test_v1_cover_duplicate_repair_fills_one_slot_and_preserves_sibling",
    "test_v1_normalizes_only_original_cover_and_reaches_ready",
    "test_v1_partial_cover_receipt_keeps_verified_legacy_inline",
    "test_v1_partial_subject_default_reuses_three_and_reaches_ready",
    "test_v1_stale_partial_quota_recomputes_two_of_four_and_reaches_ready",
    "test_v1_media_retry_fills_one_of_four_without_reuploading_approved_media",
    "test_v1_media_retry_recovers_after_final_candidate_failure",
    "test_v1_fresh_media_recovers_after_visual_rejection",
    "test_v1_relaxed_quota_keeps_legacy_three_of_four",
    "test_v1_relaxed_quota_keeps_legacy_five_of_six",
)
SCENARIO_OPERATIONS = {
    "v1_relaxed_quota_keeps_legacy_three_of_four": ["v1_relaxed_quota_3_of_4"],
    "v1_relaxed_quota_keeps_legacy_five_of_six": ["v1_relaxed_quota_5_of_6"],
    "v1_apply_time_deferral_keeps_uploaded_asset_and_advances_sibling": ["v1_apply_time_deferral"],
    "v1_media_budget_cutoff_keeps_partial_and_advances_sibling": ["v1_media_budget_cutoff"],
    "v1_published_coverage_defers_only_same_event": ["v1_published_coverage"],
    "v1_fresh_media_recovers_after_visual_rejection": ["v1_fresh_media_recovery"],
    "v1_cover_duplicate_repair_fills_one_slot_and_preserves_sibling": ["v1_cover_repeat_repair"],
    "v1_media_retry_fills_one_of_four_without_reuploading_approved_media": ["v1_media_retry_three_to_four"],
    "v1_media_retry_recovers_after_final_candidate_failure": ["v1_media_retry_after_validation"],
    "v1_partial_subject_default_reuses_three_and_reaches_ready": ["v1_partial_subject_default"],
    "v1_partial_cover_receipt_keeps_verified_legacy_inline": ["v1_partial_cover_receipt_keeps_verified_legacy_inline"],
    "v1_stale_partial_quota_recomputes_two_of_four_and_reaches_ready": ["v1_stale_partial_quota"],
    "v1_normalizes_only_original_cover_and_reaches_ready": ["v1_original_cover_ready"],
    "v1_three_to_four_ready_then_reconciles_divergent_publish_readback": [
        "v1_three_to_four_publisher_reconciliation",
    ],
    "pending_transitions_to_awaiting_human_with_rest_readback": ["pending_transition"],
    "existing_awaiting_human_without_changes_avoids_post": ["noop"],
    "awaiting_human_metadata_divergence_is_written_and_confirmed": ["metadata_divergence"],
    "writer_is_idempotent_across_repeated_real_rest_calls": ["idempotency"],
    "controlled_status_post_failure_is_recorded_without_false_status_change": ["post_failure"],
    "interruption_after_status_post_before_readback_is_uncertain": ["interrupt"],
    "divergent_status_readback_does_not_confirm_writer": ["divergent"],
    "historical_journal_without_writer_started_remains_compatible": ["historical_journal_compatibility"],
    "media_registry_v5_matches_confirmed_writer_transaction": ["registry"],
    "legacy_prewriter_isolation_uses_real_wordpress_readbacks_without_writes": ["prewriter_isolation"],
    "controlled_source_acquisition_composes_checklists_and_commits_ready_media": ["media_to_ready"],
    "automatic_media_pipeline_reaches_ready": ["media_pipeline_ready"],
    "v2_media_invariant_keeps_attachment_and_healthy_post_reaches_ready": ["v2_media_invariant_isolated"],
    "credit_only_media_manifest_to_ready_and_idempotent": ["credit_only_media_ready"],
    "v1_listicle_targets_manifest_apply_and_checklist_reach_ready": ["v1_listicle_targets_ready"],
    "v1_layout_preflight_blocks_bad_lead_and_sibling_reaches_ready": ["v1_layout_precheck"],
    "v1_blocked_generation_records_local_disposition_and_continues": ["v1_blocked_generation_continues"],
    "automatic_media_pipeline_retries_without_partial_apply": ["media_pipeline_retry"],
    "v1_safe_migration_reaches_ready_and_repeated_apply_is_noop": ["v1_restoration"],
    "rejected_media_candidate_is_replaced_before_ready_readback": ["media_candidate_replacement"],
    "visual_identity_retry_persists_and_resumes_after_cooldown": [
        "visual_retry_waiting", "visual_retry_still_waiting", "visual_retry_resumed",
    ],
    "started_media_registry_checkpoint_recovers_with_real_wordpress_readbacks": [
        "started_media_registry_checkpoint_recovery",
    ],
    "v1_mixed_rework_retains_three_attachments_and_sibling_reaches_ready": ["v1_mixed_media_progress"],
    "v1_text_rework_with_complete_media_keeps_all_attachments": ["v1_text_rework_complete_media"],
    "v1_mixed_rework_retains_two_attachments_and_sibling_reaches_ready": ["v1_mixed_media_progress_four"],
    "v1_five_card_batch_lock_isolation_uses_real_wordpress_readbacks": [
        "v1_five_card_queue",
    ],
}
POST_FIXTURES = {
    "v1_time_deferred_first": ("pending", False),
    "v1_time_deferred_sibling": ("pending", False),
    "v1_media_budget_cutoff_first": ("pending", False),
    "v1_media_budget_cutoff_sibling": ("pending", False),
    "v1_published_coverage_existing": ("publish", False),
    "v1_published_coverage_repeat": ("pending", False),
    "v1_published_coverage_new": ("pending", False),
    "v1_cover_repeat_repair": ("pending", False),
    "v1_cover_repeat_stale": ("pending", False),
    "v1_media_retry_three_to_four_first": ("pending", False),
    "v1_media_retry_three_to_four_sibling": ("pending", False),
    "v1_media_retry_after_validation_first": ("pending", False),
    "v1_media_retry_after_validation_sibling": ("pending", False),
    "v1_partial_subject_default_first": ("pending", False),
    "v1_partial_subject_default_sibling": ("pending", False),
    "v1_partial_cover_receipt_keeps_verified_legacy_inline_first": ("pending", False),
    "v1_partial_cover_receipt_keeps_verified_legacy_inline_sibling": ("pending", False),
    "v1_relaxed_quota_3_of_4_first": ("pending", False),
    "v1_relaxed_quota_3_of_4_sibling": ("pending", False),
    "v1_relaxed_quota_5_of_6_first": ("pending", False),
    "v1_relaxed_quota_5_of_6_sibling": ("pending", False),
    "v1_stale_partial_quota_first": ("pending", False),
    "v1_stale_partial_quota_sibling": ("pending", False),
    "v1_original_cover_ready": ("pending", False),
    "v1_three_to_four_publisher_reconciliation_first": ("pending", False),
    "v1_three_to_four_publisher_reconciliation_sibling": ("pending", False),
    "v1_mixed_progress_first": ("pending", False),
    "v1_mixed_progress_sibling": ("pending", False),
    "v1_mixed_progress_four_first": ("pending", False),
    "v1_mixed_progress_four_sibling": ("pending", False),
    "v1_text_rework_complete_media_first": ("pending", False),
    "v1_text_rework_complete_media_sibling": ("pending", False),
    "pending_transition": ("pending", False),
    "noop": ("awaiting_human", True),
    "metadata_divergence": ("awaiting_human", False),
    "idempotency": ("pending", False),
    "post_failure": ("pending", False),
    "interrupt": ("pending", False),
    "divergent": ("pending", False),
    "historical": ("awaiting_human", False),
    "registry": ("pending", False),
    "media_ready": ("pending", False),
    "media_pipeline_ready": ("pending", False),
    "v2_diagnostic_failed": ("pending", False),
    "v2_diagnostic_healthy": ("pending", False),
    "credit_only_media_ready": ("pending", False),
    "v1_fresh_media_recovery": ("pending", False),
    "v1_publisher_corrupt_work_state": ("pending", False),
    "v1_publisher_no_ready_state": ("pending", False),
    "v1_batch_deferred_sibling": ("pending", False),
    "v1_listicle_targets_ready": ("pending", False),
    "v1_retained_media_rejected": ("pending", False),
    "v1_layout_blocked": ("pending", False),
    "v1_blocked_chain_first": ("pending", False),
    "v1_blocked_chain_retry": ("pending", False),
    "v1_blocked_chain_next": ("pending", False),
    "v1_layout_ready": ("pending", False),
    "media_pipeline_retry": ("pending", False),
    "v1_restoration": ("pending", False),
    "media_replacement": ("pending", False),
    "visual_retry": ("pending", False),
    "visual_retry_new": ("pending", False),
    "prewriter_media_resume": ("pending", False),
    "isolation_target": ("pending", True),
    "isolation_committed_a": ("pending", True),
    "isolation_committed_b": ("pending", True),
    "isolation_not_executed_a": ("pending", True),
    "isolation_not_executed_b": ("pending", True),
    "five_cards_1": ("pending", False),
    "five_cards_2": ("pending", False),
    "five_cards_3": ("pending", False),
    "five_cards_4": ("pending", False),
    "five_cards_5": ("pending", False),
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def command(args: list[str], *, env=None, input_text=None, timeout=180, check=True):
    result = subprocess.run(
        args,
        cwd=ROOT,
        env=env,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
    )
    if check and result.returncode:
        safe = result.stdout
        for key in ("WP_E2E_DB_PASSWORD", "WP_E2E_DB_ROOT_PASSWORD", "WP_E2E_APP_PASSWORD"):
            value = (env or os.environ).get(key, "")
            if value:
                safe = safe.replace(value, "[REDACTED]")
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(args[:4])}\n{safe[-6000:]}")
    return result


def sanitized_output(result, env) -> str:
    safe = result.stdout or ""
    for key in ("WP_E2E_DB_PASSWORD", "WP_E2E_DB_ROOT_PASSWORD", "WP_E2E_APP_PASSWORD"):
        value = (env or os.environ).get(key, "")
        if value:
            safe = safe.replace(value, "[REDACTED]")
    return safe[-6000:]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def compose_env(project: str, port: int) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "WP_E2E_DB_NAME": "wordpress_e2e",
        "WP_E2E_DB_USER": "wp_e2e",
        "WP_E2E_DB_PASSWORD": secrets.token_urlsafe(28),
        "WP_E2E_DB_ROOT_PASSWORD": secrets.token_urlsafe(28),
        "WP_E2E_PORT": str(port),
    })
    env["COMPOSE_PROJECT_NAME"] = project
    return env


def compose_args(project: str, *args: str) -> list[str]:
    return ["docker", "compose", "--project-name", project, "--file", str(COMPOSE_FILE), *args]


def wp_cli(project: str, env: dict[str, str], *args: str, input_text=None) -> str:
    result = command(
        compose_args(project, "--profile", "tools", "exec", "-T", "wpcli", "wp", "--path=/var/www/html", *args),
        env=env,
        input_text=input_text,
        timeout=120,
    )
    return result.stdout.strip()


def copy_mu_plugins(project: str, env: dict[str, str]) -> None:
    command(compose_args(project, "exec", "-T", "wordpress", "mkdir", "-p", "/var/www/html/wp-content/mu-plugins"), env=env)
    for source in MU_PLUGINS:
        command(compose_args(project, "cp", str(source), f"wordpress:/var/www/html/wp-content/mu-plugins/{source.name}"), env=env)
        command(compose_args(project, "exec", "-T", "wordpress", "chmod", "0644", f"/var/www/html/wp-content/mu-plugins/{source.name}"), env=env)
        command(compose_args(project, "exec", "-T", "wordpress", "php", "-l", f"/var/www/html/wp-content/mu-plugins/{source.name}"), env=env)


def image_digests(project: str, env: dict[str, str]) -> dict[str, list[str]]:
    result = {}
    for image in ("wordpress:7.1.3-php8.3-apache", "wordpress:cli-2.12.0-php8.3", "mysql:8.4"):
        inspect = command(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image], env=env, check=False)
        result[image] = json.loads(inspect.stdout.strip()) if inspect.returncode == 0 and inspect.stdout.strip() else []
    return result


def parse_junit(path: Path) -> dict:
    if not path.is_file():
        return {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "cases": []}
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
    totals = {key: 0 for key in ("tests", "failures", "errors", "skipped")}
    cases = []
    for suite in suites:
        for key in totals:
            totals[key] += int(suite.attrib.get(key, "0"))
        for case in suite.findall("testcase"):
            status = "passed"
            diagnostic = ""
            failure = case.find("failure")
            error = case.find("error")
            if failure is not None:
                status = "failed"
                diagnostic = str(failure.attrib.get("message") or "").splitlines()[0][:240]
            elif error is not None:
                status = "error"
                diagnostic = str(error.attrib.get("message") or "").splitlines()[0][:240]
            elif case.find("skipped") is not None:
                status = "skipped"
            cases.append({
                "name": case.attrib.get("name", ""),
                "classname": case.attrib.get("classname", ""),
                "status": status,
                "diagnostic": diagnostic,
            })
    return totals | {"cases": cases}


def scenario_results(e2e_junit: dict, observations: dict) -> list[dict]:
    cases_by_name = {item["name"]: item["status"] for item in e2e_junit["cases"]}
    observations_list = observations.get("observations", [])
    by_scenario: dict[str, list[dict]] = {}
    for item in observations_list:
        by_scenario.setdefault(str(item.get("scenario") or ""), []).append(item)
    results = []
    for nodeid in SCENARIOS:
        name = nodeid.removeprefix("test_")
        matching = next((status for case, status in cases_by_name.items() if case == nodeid or case.startswith(nodeid + "[")), "missing")
        results.append({
            "scenario": name,
            "result": matching,
            "observations": [
                item
                for operation in SCENARIO_OPERATIONS[name]
                for item in by_scenario.get(operation, [])
            ],
        })
    return results


def main() -> int:
    report_path = Path(os.environ.get("WP_E2E_REPORT_PATH", "artifacts/wordpress-e2e-report.json"))
    report_path = report_path if report_path.is_absolute() else ROOT / report_path
    report_path.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="unicornio-wp-e2e-"))
    e2e_junit_path = scratch / "wordpress-e2e-junit.xml"
    suite_junit_path = scratch / "full-suite-junit.xml"
    observations_path = scratch / "wordpress-e2e-observations.json"
    project = f"unicornio-wp-e2e-{os.environ.get('GITHUB_RUN_ID', 'local')}-{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}-{uuid.uuid4().hex[:8]}".lower()
    port = free_port()
    env = compose_env(project, port)
    full_sha = command(["git", "rev-parse", "HEAD"]).stdout.strip()
    tree_sha = command(["git", "rev-parse", "HEAD^{tree}"]).stdout.strip()
    working_tree_changes = command(["git", "status", "--porcelain", "--untracked-files=all"]).stdout.strip()
    expected_sha = os.environ.get("WP_E2E_EXPECTED_SHA") or os.environ.get("GITHUB_SHA") or full_sha
    report = {
        "classification": "E2E_NAO_HOMOLOGADO",
        "generated_at": utc_now(),
        "repository": os.environ.get("GITHUB_REPOSITORY", "local"),
        "workflow": os.environ.get("GITHUB_WORKFLOW", "local"),
        "workflow_ref": os.environ.get("GITHUB_WORKFLOW_REF", ""),
        "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        "tested_sha": full_sha,
        "expected_sha": expected_sha,
        "tree_sha": tree_sha,
        "working_tree_clean": not bool(working_tree_changes),
        "working_tree_change_count": len([line for line in working_tree_changes.splitlines() if line.strip()]),
        "wordpress": {},
        "php": {},
        "wp_cli": {},
        "images": {},
        "scenarios": [],
        "media_acquisition": {
            "source": "controlled local HTTP with technical source-asset matching",
            "visual_provider": "controlled local OpenAI-compatible endpoint",
            "v1_migration": "explicit safe V2->V1 bridge; no content or attachment migration",
            "trailer_waiver": "synthetic audited official_not_found fixture; no live trailer search",
            "wordpress": "real ephemeral REST API and database",
        },
        "e2e_suite": {},
        "full_suite": {},
        "environment": {"ephemeral": True, "ephemeral_environment_destroyed": False},
        "errors": [],
        "subprocess_failures": [],
    }
    setup_ok = False
    e2e_status = 1
    suite_status = 1
    try:
        command(compose_args(project, "--profile", "tools", "pull"), env=env, timeout=600)
        command(compose_args(project, "up", "-d", "--wait", "--wait-timeout", "180"), env=env, timeout=240)
        command(compose_args(project, "--profile", "tools", "up", "-d", "wpcli"), env=env, timeout=120)
        copy_mu_plugins(project, env)
        db_admin_password = secrets.token_urlsafe(30)
        admin_input = db_admin_password + "\n"
        wp_cli(
            project, env, "core", "install",
            f"--url=http://127.0.0.1:{port}",
            "--title=Unicornio Agent E2E",
            "--admin_user=e2e-admin",
            "--admin_email=e2e-admin@example.invalid",
            "--skip-email",
            "--prompt=admin_password",
            input_text=admin_input,
        )
        # The REST client deliberately uses the canonical /wp-json/ route.
        # A fresh WordPress install may default to plain permalinks, so set
        # a real rewrite structure before exercising the production client.
        wp_cli(project, env, "rewrite", "structure", "/%postname%/", "--hard")
        with urlopen(f"http://127.0.0.1:{port}/wp-json/", timeout=20) as response:
            rest_root = json.loads(response.read().decode("utf-8"))
            if response.status != 200 or not isinstance(rest_root, dict):
                raise RuntimeError("ephemeral WordPress REST root did not return JSON")
        app_password = wp_cli(
            project, env, "user", "application-password", "create",
            "e2e-admin", "GitHub Actions E2E", "--porcelain",
        ).splitlines()[-1].strip()
        if not app_password:
            raise RuntimeError("WP-CLI did not return an ephemeral Application Password")

        ids = {}
        from unicornio_editor.pipeline_v2.model import (
            BlockerCode, LifecycleState, MediaProgress, Phase, WorkState,
        )
        state = WorkState(
            state=LifecycleState.HUMAN_REQUIRED,
            phase=Phase.MEDIA,
            blocker=BlockerCode.FEATURED_MISSING,
            relevance_approved=True,
            media=MediaProgress(required=0),
        )
        state_json = json.dumps(state.to_dict(), ensure_ascii=False, separators=(",", ":"))
        for key, (status, exact_state) in POST_FIXTURES.items():
            post_id = wp_cli(
                project, env, "post", "create",
                "--post_type=post", f"--post_status={status}",
                f"--post_title=E2E {key}", "--post_content=Ephemeral integration fixture.",
                "--porcelain",
            ).splitlines()[-1].strip()
            ids[key] = int(post_id)
            if exact_state:
                wp_cli(project, env, "post", "meta", "update", post_id, "_hermes_work_state", state_json)
            if key.startswith("isolation_"):
                wp_cli(
                    project, env, "post", "meta", "update", post_id,
                    "_hermes_human_reopened_at", "2026-10-25T00:00:00Z",
                )
                wp_cli(
                    project, env, "post", "meta", "update", post_id,
                    "_hermes_human_reopened_from", "awaiting_human",
                )
        app_env = env.copy()
        app_env.update({
            "PYTHONPATH": str(ROOT / "src"),
            "WP_E2E_ENABLED": "1",
            "WP_E2E_URL": f"http://127.0.0.1:{port}",
            "WP_E2E_USER": "e2e-admin",
            "WP_E2E_APP_PASSWORD": app_password,
            "WP_E2E_POST_IDS": json.dumps(ids, sort_keys=True),
            "WP_E2E_OBSERVATIONS_PATH": str(observations_path),
        })
        e2e_run = command(
            [str(PYTHON_RUNNER), "-m", "pytest", "-q", "tests/wordpress/e2e", f"--junitxml={e2e_junit_path}"],
            env=app_env,
            timeout=600,
            check=False,
        )
        e2e_status = e2e_run.returncode
        if e2e_status:
            report["subprocess_failures"].append({
                "stage": "wordpress_e2e_pytest",
                "exit_code": e2e_status,
                "output": sanitized_output(e2e_run, app_env),
            })
        report["e2e_suite"] = parse_junit(e2e_junit_path)
        report["e2e_suite"]["exit_code"] = e2e_status
        observations = {}
        if observations_path.is_file():
            observations = json.loads(observations_path.read_text(encoding="utf-8"))
        report["scenarios"] = scenario_results(report["e2e_suite"], observations)
        report["wordpress"] = {
            "version": wp_cli(project, env, "core", "version"),
            "url_scope": "127.0.0.1 ephemeral container only",
        }
        report["php"] = {
            "version": command(compose_args(project, "exec", "-T", "wordpress", "php", "-r", "echo PHP_VERSION;"), env=env).stdout.strip(),
        }
        report["wp_cli"] = {"version": wp_cli(project, env, "--version")}
        report["images"] = image_digests(project, env)
        report["environment"]["posts_created"] = len(ids)
        report["environment"]["wordpress_state_snapshots"] = sum(
            int(bool(snapshot.get("before"))) + int(bool(snapshot.get("after")))
            for snapshot in observations.get("observations", [])
        )
        report["environment"]["ephemeral_environment_destroyed"] = True
        setup_ok = True
    except Exception as exc:
        report["errors"].append({"stage": "e2e_setup_or_execution", "type": type(exc).__name__, "detail": str(exc)[-6000:]})
    finally:
        down = command(compose_args(project, "--profile", "tools", "down", "--volumes", "--remove-orphans"), env=env, timeout=180, check=False)
        containers = command(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"], env=env, check=False)
        if containers.stdout.strip():
            command(["docker", "rm", "-f", *containers.stdout.split()], env=env, check=False)
        volumes = command(["docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"], env=env, check=False)
        if volumes.stdout.strip():
            command(["docker", "volume", "rm", *volumes.stdout.split()], env=env, check=False)
        networks = command(["docker", "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"], env=env, check=False)
        if networks.stdout.strip():
            command(["docker", "network", "rm", *networks.stdout.split()], env=env, check=False)
        containers = command(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"], env=env, check=False)
        volumes = command(["docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"], env=env, check=False)
        networks = command(["docker", "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"], env=env, check=False)
        cleanup_ok = (
            down.returncode == 0
            and not containers.stdout.strip()
            and not volumes.stdout.strip()
            and not networks.stdout.strip()
        )
        report["environment"]["ephemeral_environment_destroyed"] = cleanup_ok
        report["environment"]["remaining_containers"] = [line for line in containers.stdout.splitlines() if line.strip()]
        report["environment"]["remaining_volumes"] = [line for line in volumes.stdout.splitlines() if line.strip()]
        report["environment"]["remaining_networks"] = [line for line in networks.stdout.splitlines() if line.strip()]
        if not cleanup_ok:
            report["errors"].append({"stage": "ephemeral_cleanup", "type": "CleanupError", "detail": down.stdout[-3000:]})
        suite_env = os.environ.copy()
        suite_env["PYTHONPATH"] = str(ROOT / "src")
        suite_env["WP_E2E_ENABLED"] = "0"
        suite_env.pop("WP_E2E_URL", None)
        suite_env.pop("WP_E2E_USER", None)
        suite_env.pop("WP_E2E_APP_PASSWORD", None)
        suite_run = command(
            [str(PYTHON_RUNNER), "-m", "pytest", "-q", f"--junitxml={suite_junit_path}"],
            env=suite_env,
            timeout=1200,
            check=False,
        )
        suite_status = suite_run.returncode
        if suite_status:
            report["subprocess_failures"].append({
                "stage": "full_pytest",
                "exit_code": suite_status,
                "output": sanitized_output(suite_run, suite_env),
            })
        report["full_suite"] = parse_junit(suite_junit_path)
        report["full_suite"]["exit_code"] = suite_status
        report["environment"]["local_checkout"] = True
        report["environment"]["tested_expected_sha_match"] = full_sha == expected_sha
        report["e2e_observations"] = {}
        if observations_path.is_file():
            try:
                report["e2e_observations"] = json.loads(observations_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                report["errors"].append({"stage": "observation_parse", "type": "InvalidObservations"})
        try:
            report["build"] = {
                "python_compileall_exit_code": command([str(PYTHON_RUNNER), "-m", "compileall", "-q", "src", "tests", "scripts"], env=suite_env, check=False).returncode,
            }
        except Exception:
            report["build"] = {"python_compileall_exit_code": 1}
        all_scenarios = (
            len(report.get("e2e_suite", {}).get("cases", [])) == len(SCENARIOS)
            and report.get("e2e_suite", {}).get("failures") == 0
            and report.get("e2e_suite", {}).get("errors") == 0
            and report.get("e2e_suite", {}).get("skipped") == 0
            and len(report.get("scenarios", [])) == len(SCENARIOS)
            and all(item.get("result") == "passed" for item in report.get("scenarios", []))
        )
        suite_ok = (
            suite_status == 0
            and report.get("full_suite", {}).get("failures") == 0
            and report.get("full_suite", {}).get("errors") == 0
        )
        if (
            setup_ok and e2e_status == 0 and all_scenarios and suite_ok
            and cleanup_ok and full_sha == expected_sha
            and not bool(working_tree_changes)
            and report.get("build", {}).get("python_compileall_exit_code") == 0
        ):
            report["classification"] = "E2E_HOMOLOGADO"
        report["completed_at"] = utc_now()
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        shutil.rmtree(scratch)

    print(json.dumps({
        "classification": report["classification"],
        "report_path": str(report_path),
        "tested_sha": full_sha,
        "tree_sha": tree_sha,
        "e2e_exit_code": e2e_status,
        "full_suite_exit_code": suite_status,
        "cleanup": report["environment"]["ephemeral_environment_destroyed"],
        # Emit only test identities, never assertion bodies or secrets. The
        # full sanitized diagnostics remain in the downloadable report.
        "failed_tests": {
            suite: [
                case["classname"] + "::" + case["name"]
                for case in report.get(suite, {}).get("cases", [])
                if case["status"] in {"failed", "error"}
            ]
            for suite in ("e2e_suite", "full_suite")
        },
    }, ensure_ascii=False))
    return 0 if report["classification"] == "E2E_HOMOLOGADO" else 1


if __name__ == "__main__":
    raise SystemExit(main())
