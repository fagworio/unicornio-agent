"""V2 pipeline and recovery CLI command handlers."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable


def dispatch_v2_preconfig(args: Any, *, json_default: Callable[[Any], Any]) -> int | None:
    """Handle read-only/admin V2 commands that do not require Config or WordPressClient."""
    if args.command == "v2-audit-human-required":
        from .pipeline_v2.audit import audit_human_required_inventory

        result = audit_human_required_inventory(args.inventory)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "v2-cohort-report":
        from .pipeline_v2.audit import historical_cohort_report

        allowlist = tuple(
            int(value.strip())
            for value in str(args.allowlist or "").split(",")
            if value.strip()
        )
        result = historical_cohort_report(
            args.cohort,
            args.inventory,
            allowlist=allowlist,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "v2-media-funnel-report":
        from .media.funnel_report import media_funnel_report

        result = media_funnel_report(
            args.root,
            since_days=args.since_days,
            top_posts=args.top_posts,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") == "ok" else 2
    if args.command in {"v2-lock-reconcile", "v2-lock-legacy-reconcile"}:
        from .locking import reconcile_legacy_post_lock, reconcile_stale_post_lock

        if args.command == "v2-lock-legacy-reconcile":
            def load_private_object(path: Path | None) -> dict[str, Any] | None:
                if path is None:
                    return None
                if path.is_symlink() or not path.is_file():
                    raise ValueError("evidence file must be a regular non-symlink file")
                value = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError("evidence file must contain a JSON object")
                return value

            try:
                result = reconcile_legacy_post_lock(
                    args.root,
                    args.post_id,
                    apply=bool(args.apply),
                    preview=load_private_object(args.preview_evidence),
                    external_proof=load_private_object(args.external_proof),
                    authorized_by=args.authorized_by,
                    authorization_id=args.authorization_id,
                )
            except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
                result = {
                    "status": "blocked",
                    "reason": "authorization_evidence_invalid",
                    "error_class": type(exc).__name__,
                    "lock_writes": 0,
                }
            print(json.dumps(result, ensure_ascii=False, indent=2, default=json_default))
            return 0 if result.get("status") in {
                "legacy_recovery_proposed", "reconciled", "already_reconciled", "already_released", "no_lock_record"
            } else 2

        result = reconcile_stale_post_lock(
            args.root,
            args.post_id,
            apply=bool(args.apply),
            expected_sha256=args.expected_sha256,
            expected_device=args.expected_device,
            expected_inode=args.expected_inode,
            expected_mtime_ns=args.expected_mtime_ns,
            expected_bytes_sha256=args.expected_bytes_sha256,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2, default=json_default))
        return 0 if result.get("status") in {
            "reconciliation_available", "reconciled", "already_reconciled", "already_released", "no_lock_record"
        } else 2
    if args.command == "v2-cycle-expire-preauthorization":
        from .pipeline_v2.cycle_admin import expire_pre_authorization

        result = expire_pre_authorization(
            args.root,
            cycle_id=args.cycle_id,
            pending_round=int(args.pending_round),
            round_intent_id=args.round_intent_id,
            apply=bool(args.apply),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2, default=json_default))
        return 0 if result.get("status") in {"preview", "applied", "already_applied"} else 2
    if args.command == "v2-hermes-media-capabilities":
        from .media.hermes_discovery import capability_report

        result = capability_report(
            command=args.hermes_command or os.environ.get("HERMES_COMMAND", "hermes"),
            model=args.model if args.model is not None else os.environ.get("HERMES_MODEL", ""),
            timeout=float(args.timeout if args.timeout is not None else os.environ.get("HERMES_TIMEOUT", 90.0)),
            probe=bool(args.probe),
            vision_url=args.vision_url,
            queries=(("custom", args.query),) if args.query else None,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2, default=json_default))
        return 0 if result.get("status") in {"SUPPORTED", "DEGRADED", "UNVERIFIED"} else 2
    return None


def dispatch_v2_command(
    args: Any,
    client: Any,
    config: Any,
    *,
    json_default: Callable[[Any], Any],
    checkpoint_monitor_projection: Callable[[Path], dict[str, Any]],
    recovery_monitor_marker: Callable[[Path, dict[str, Any]], dict[str, Any] | None],
) -> tuple[bool, Any, int | None]:
    """Handle V2 operational, audit, recovery, and migration commands."""
    result: Any = None
    if args.command == "v2-audit-pending-round":
        from .pipeline_v2.cycle_investigation import audit_pending_round_readonly

        result = audit_pending_round_readonly(args.root, client)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=json_default))
        return True, None, (0 if result.get("status") in {
            "ok", "no_pending_round", "preauthorization_interrupted"
        } else 2)
    elif args.command == "v2-investigation-queue":
        from .pipeline_v2.cycle_investigation import build_investigation_queue

        result = build_investigation_queue(args.root, client)
    elif args.command == "v2-operational-report":
        from .pipeline_v2.cycle_investigation import build_operational_admission_report

        result = build_operational_admission_report(args.root, client)
    elif args.command == "v2-release-isolated":
        from .pipeline_v2.cycle_investigation import release_isolated_post

        preview_evidence = (
            json.loads(args.preview_evidence.read_text(encoding="utf-8"))
            if args.preview_evidence
            else None
        )
        result = release_isolated_post(
            args.root,
            client,
            post_id=int(args.post_id),
            authorization_id=args.authorization_id,
            authorized_by=args.authorized_by,
            reason=args.reason,
            preview=preview_evidence,
            apply=bool(args.apply),
        )
    elif args.command == "v2-audit-publication":
        from .pipeline_v2.publication import audit_publication_posts

        result = audit_publication_posts(
            client,
            list(args.post_ids),
            policy_version=config.policy_version,
        )
    elif args.command == "v2-audit-published-language":
        from .language import audit_published_language

        result = audit_published_language(client, list(args.post_ids))
    elif args.command == "v2-reconcile-publication":
        from .pipeline_v2.publication import reconcile_published_v2

        result = reconcile_published_v2(
            client,
            config,
            args.root,
            list(args.post_ids),
            apply=bool(args.apply),
        )
    elif args.command in {"v2-audit-visual-media", "v2-reconcile-visual-media"}:
        from .pipeline_v2.visual_media import audit_visual_media, reconcile_visual_media
        if args.command == "v2-audit-visual-media":
            result = audit_visual_media(client, config, args.root, int(args.post_id))
        else:
            result = reconcile_visual_media(client, config, args.root, int(args.post_id), apply=bool(args.apply))
    elif args.command == "v2-repair-lost-ready-hash":
        from .pipeline_v2.publication import repair_lost_ready_hash

        result = repair_lost_ready_hash(
            client,
            config,
            args.root,
            list(args.post_ids),
            apply=bool(args.apply),
        )
    elif args.command == "v2-shadow":
        from .pipeline_v2.operational import run_shadow

        output_dir = args.output_dir or (args.root / "work" / "v2-shadow" / "snapshots")
        result = run_shadow(client, list(args.post_ids), args.root, output_dir)
    elif args.command == "v2-write":
        from .pipeline_v2.operational import run_write_one

        editorial = json.loads(args.editorial_file.read_text(encoding="utf-8"))
        result = run_write_one(client, config, args.root, args.post_id, editorial, allow_write=bool(args.write))
    elif args.command == "v2-reset-epoch":
        from .pipeline_v2.reset_epoch import reset_epoch

        result = reset_epoch(
            client,
            config,
            args.root,
            preview=bool(args.preview),
            apply=bool(args.apply),
            preview_evidence=args.preview_evidence,
            operator_authorization=args.operator_authorization,
            report_dir=args.report_dir,
        )
    elif args.command == "v2-run":
        from .pipeline_v2.runtime import run_v2

        result = run_v2(
            client,
            config,
            args.root,
            limit=int(args.limit),
            post_id=getattr(args, "post_id", None),
            preview=bool(getattr(args, "preview", False)),
            expected_selected_ids=(
                [int(item.strip()) for item in args.expected_selected_ids.split(",") if item.strip()]
                if getattr(args, "expected_selected_ids", None) is not None
                else None
            ),
        )
    elif args.command == "v2-cycle":
        from .pipeline_v2.cycle import CycleConfig
        from .pipeline_v2.cycle_runtime import run_v2_cycle

        cycle_config = CycleConfig(
            ready_target=int(getattr(config, "v2_cycle_ready_target", 5)),
            new_batch_size=int(getattr(config, "v2_cycle_new_batch_size", 5)),
            max_unique_posts=int(getattr(config, "v2_cycle_max_unique_posts", 25)),
            max_lock_reselections=int(getattr(config, "v2_cycle_max_lock_reselections", 100)),
            max_total_attempts=int(getattr(config, "v2_cycle_max_total_attempts", 50)),
            max_attempts_per_post_per_cycle=int(
                getattr(config, "v2_cycle_max_attempts_per_post", 2)
            ),
            max_stagnant_rounds=int(getattr(config, "v2_cycle_max_stagnant_rounds", 3)),
            max_drain_rounds=int(getattr(config, "v2_cycle_max_drain_rounds", 3)),
            max_duration_seconds=float(
                getattr(config, "v2_cycle_max_duration_seconds", 3600.0)
            ),
        )
        overrides = {
            "ready_target": args.ready_target,
            "new_batch_size": args.new_batch_size,
            "max_unique_posts": args.max_unique_posts,
            "max_lock_reselections": args.max_lock_reselections,
            "max_total_attempts": args.max_total_attempts,
            "max_attempts_per_post_per_cycle": args.max_attempts_per_post,
            "max_stagnant_rounds": args.max_stagnant_rounds,
            "max_drain_rounds": args.max_drain_rounds,
            "max_duration_seconds": args.max_duration_seconds,
        }
        cycle_config = replace(
            cycle_config,
            **{name: value for name, value in overrides.items() if value is not None},
        )
        result = run_v2_cycle(
            client,
            config,
            args.root,
            cycle_config=cycle_config,
            fresh=bool(args.fresh),
        )
    elif args.command == "v2-cycle-abandon":
        from .pipeline_v2.cycle_admin import abandon_cycle

        result = abandon_cycle(
            args.root,
            cycle_id=args.cycle_id,
            authorization_id=args.authorization_id,
            pending_round=int(args.pending_round),
            selected_ids=[int(item.strip()) for item in args.selected_ids.split(",") if item.strip()],
            new_cycle_id=args.new_cycle_id,
            exclude_post_id=args.exclude_post_id,
            apply=bool(args.apply),
        )
    elif args.command == "v2-recover-cycle":
        from .pipeline_v2.cycle_recovery_v2 import recover_blocked_cycle

        parse_ids = lambda value: [int(item.strip()) for item in value.split(",") if item.strip()]
        run_ids = {
            int(item.split("=", 1)[0]): item.split("=", 1)[1]
            for item in args.run_ids.split(",") if "=" in item
        }
        result = recover_blocked_cycle(
            args.root,
            client,
            cycle_id=args.cycle_id,
            authorization_id=args.authorization_id,
            pending_round=int(args.pending_round),
            selected_ids=parse_ids(args.selected_ids),
            committed_post_ids=parse_ids(args.committed_post_ids),
            uncertain_post_ids=parse_ids(args.uncertain_post_ids),
            not_executed_post_ids=parse_ids(args.not_executed_post_ids),
            pre_writer_recoverable_post_ids=parse_ids(args.pre_writer_recoverable_post_ids),
            run_ids=run_ids,
            operator_authorization=args.operator_authorization,
            new_cycle_id=args.new_cycle_id,
            preview=(json.loads(args.preview_evidence.read_text(encoding="utf-8")) if args.preview_evidence else None),
            apply=bool(args.apply),
        )
    elif args.command == "v2-isolate-uncertain":
        from .pipeline_v2.cycle_admin import isolate_uncertain_transaction

        evidence = None
        if args.preview_evidence is not None:
            evidence = json.loads(args.preview_evidence.read_text(encoding="utf-8"))
        result = isolate_uncertain_transaction(
            args.root,
            client,
            cycle_id=args.cycle_id,
            authorization_id=args.authorization_id,
            pending_round=int(args.pending_round),
            selected_ids=[int(item.strip()) for item in args.selected_ids.split(",") if item.strip()],
            post_id=int(args.post_id),
            run_id=args.run_id,
            apply=bool(args.apply),
            preview=evidence,
            operator_authorization=args.operator_authorization,
            isolated_post_ids=(
                [int(item.strip()) for item in args.isolated_post_ids.split(",") if item.strip()]
                if args.isolated_post_ids else None
            ),
            run_ids=(
                {int(item.split("=", 1)[0]): item.split("=", 1)[1] for item in args.run_ids.split(",") if "=" in item}
                if args.run_ids else None
            ),
        )
    elif args.command == "v2-recover-interrupted":
        from .pipeline_v2.runtime import recover_interrupted_journal

        journal_path = Path(args.root) / "work" / "v2-journal" / f"{int(args.post_id)}.json"
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        expected = {
            "run_id": str(args.run_id),
            "cycle_id": str(args.cycle_id),
            "authorization_id": str(args.authorization_id),
        }
        actual = {key: str(journal.get(key) or "") for key in expected}
        if actual != expected:
            raise ValueError(f"journal identity mismatch: expected={expected} actual={actual}")
        legacy_evidence = None
        if args.legacy_pre_writer_evidence:
            telemetry_path = Path(args.root) / "work" / "telemetry.jsonl"
            writer_events = []
            if telemetry_path.is_file():
                for raw in telemetry_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        event = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if event.get("run_id") == args.run_id and event.get("event") in {
                        "v2_writer_failure", "media_apply_readback",
                    }:
                        writer_events.append(event.get("event"))
            db_path = Path(args.root) / "work" / "media_registry.sqlite"
            run_started = False
            applied_usage_count = 1
            if db_path.is_file():
                with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as db:
                    run_started = bool(db.execute(
                        "SELECT 1 FROM media_runs WHERE run_id=? AND post_id=? AND acquisition_outcome='started'",
                        (args.run_id, int(args.post_id)),
                    ).fetchone())
                    applied_usage_count = int(db.execute(
                        "SELECT COUNT(*) FROM media_usage WHERE post_id=? AND applied_at IS NOT NULL",
                        (int(args.post_id),),
                    ).fetchone()[0])
            post = client.get_post(int(args.post_id))
            wordpress_status = str(post.get("status") or "") if isinstance(post, dict) else ""
            legacy_evidence = {
                "writer_not_started": not writer_events and run_started,
                "writer_events": writer_events,
                "media_run_started": run_started,
                "applied_usage_count": applied_usage_count,
                "wordpress_status": wordpress_status,
                "readback_checked": True,
            }
            if not legacy_evidence["writer_not_started"] or wordpress_status != "pending" or applied_usage_count:
                raise ValueError(f"legacy pre-writer evidence failed: {legacy_evidence}")
        result = recover_interrupted_journal(
            args.root, int(args.post_id), apply=bool(args.apply),
            legacy_evidence=legacy_evidence,
            expected_identity=expected,
        )
    elif args.command == "v2-recover-media":
        from .pipeline_v2.media_recovery import recover_historical_attachment

        result = recover_historical_attachment(
            client, config, args.root,
            post_id=args.post_id,
            media_id=args.media_id,
            evidence_path=args.evidence,
            apply=bool(args.apply),
        )
    elif args.command == "v2-adopt-media":
        from .pipeline_v2.media_recovery import adopt_existing_attachment

        result = adopt_existing_attachment(
            client, config, args.root,
            post_id=args.post_id,
            media_id=args.media_id,
            evidence_path=args.evidence,
            authorization_id=args.authorization_id,
            authorized_by=args.authorized_by,
            authorization_reason=args.authorization_reason,
            confirm_adoption=bool(args.confirm_adoption),
        )
    elif args.command == "v2-migrate-safe-v1":
        from .pipeline_v2.v1_migration import migrate_safe_v2_to_v1

        result = migrate_safe_v2_to_v1(
            client,
            args.root,
            post_ids=list(getattr(args, "post_id", []) or []),
            apply=bool(getattr(args, "apply", False)),
            limit=int(getattr(args, "limit", 0) or 0),
        )
    elif args.command == "v2-rebase-cooldowns":
        from .pipeline_v2.migration import rebase_media_cooldowns

        result = rebase_media_cooldowns(
            client,
            root=args.root,
            apply=bool(getattr(args, "apply", False)),
            limit=int(getattr(args, "limit", 0) or 0),
        )
    elif args.command == "v2-rebase-editorial-retries":
        from .pipeline_v2.migration import rebase_editorial_retries

        result = rebase_editorial_retries(
            client,
            root=args.root,
            apply=bool(getattr(args, "apply", False)),
            limit=int(getattr(args, "limit", 0) or 0),
        )
    elif args.command == "v2-repair-historical-media":
        from .pipeline_v2.migration import repair_historical_media_human_required

        result = repair_historical_media_human_required(
            client,
            root=args.root,
            apply=bool(getattr(args, "apply", False)),
        )
    elif args.command == "v2-repair-known-terminal-states":
        from .pipeline_v2.migration import repair_known_terminal_states

        result = repair_known_terminal_states(
            client,
            root=args.root,
            apply=bool(getattr(args, "apply", False)),
        )
    elif args.command == "v2-repair-media-provider-states":
        from .pipeline_v2.migration import repair_media_provider_terminal_states

        result = repair_media_provider_terminal_states(
            client,
            root=args.root,
            apply=bool(getattr(args, "apply", False)),
        )
    elif args.command == "v2-repair-media-funnel-invariant":
        from .pipeline_v2.migration import repair_media_funnel_invariant_state

        result = repair_media_funnel_invariant_state(
            client,
            root=args.root,
            apply=bool(getattr(args, "apply", False)),
        )

    elif args.command == "v2-repair-compose-114987":
        from .pipeline_v2.migration import repair_compose_114987

        result = repair_compose_114987(
            client,
            config,
            args.root,
            apply=bool(getattr(args, "apply", False)),
        )

    elif args.command == "v2-repair-schema":
        from .pipeline_v2.migration import repair_schema_115142

        result = repair_schema_115142(
            client,
            config,
            args.root,
            post_id=int(args.post_id),
            apply=bool(args.apply),
        )

    elif args.command == "v2-release-vision-provider-retry":
        from .pipeline_v2.migration import release_vision_provider_retry

        result = release_vision_provider_retry(
            client,
            root=args.root,
            apply=bool(getattr(args, "apply", False)),
        )
    else:
        return False, None, None
    return True, result, None
