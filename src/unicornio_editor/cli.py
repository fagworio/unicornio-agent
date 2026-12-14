"""Command-line entry point for the editorial agent."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .apply_budget import ApplyBudget, ApplyDeferred, current_apply_budget
from .backup import SnapshotStore
from .ai_provider import hermes_command_available
from .batch import (
    duplicate_coverage_id,
    BatchAlreadyInitializedError,
    BatchError,
    batch_directory,
    load_editorial_batch,
    load_media_resolve_batch,
    load_vision_batch,
    merge_media_manifest_into_editorial,
    prepare_batch,
    resolve_batch_editorial_defaults,
)
from .checklist import run_pre_publish_checklist, v1_image_quota
from .config import ConfigError, _carregar_env_do_projeto, load_config
from .editorial_schema import validate_editorial
from .editorial_provider import EditorialProviderError
from .maintenance import generate_report
from .media.diagnostics import diagnostic_url_domain
from .workflow import (
    CardsSelectionTimeout,
    MediaFunnelInvariantError,
    V1PartialResumeError,
    PostLockContention,
    _post_write_guard_signature,
    load_epoch_protection,
    known_wordpress_entity_missing,
    wordpress_read_stops_batch,
    WorkflowError,
    _acquire_post_lock,
    apply_editorial,
    attach_trailer_audit,
    build_cards,
    build_queue_report,
    compose_final_content,
    discard_post,
    get_cleaned_content,
    is_post_lock_blocked,
    load_draft,
    mark_uncertain,
    original_link_of,
    prepare_post,
    publish_post,
    publish_ready_posts,
    resolve_editorial_defaults,
    retry_post,
    validate_media_plan,
)
from .state import STATE_AWAITING_HUMAN, STATE_BLOCKED, read_state, uncertain_second_pass_eligible
from .media.text import sanitize_title
from .pipeline_v2.model import MEDIA_CANDIDATE_REPLACEMENT_RESERVE
from .session_budget import SessionBudgetError
from .wordpress import WordPressClient, WordPressError
from .v1_cycle_receipt import (
    V1_CYCLE_FINISH_REASONS, finish_v1_cycle, interrupt_v1_apply, record_v1_cycle_stage, start_v1_cycle_stage,
)


def _json_default(value: Any) -> Any:
    """Serialize domain reports without weakening normal JSON validation."""
    serializer = getattr(value, "to_dict", None)
    if callable(serializer):
        return serializer()
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def _v2_cycle_exit_code(result: Any) -> int:
    """Map a structured V2 cycle outcome to Hermes' operational exit codes."""
    if isinstance(result, dict):
        stop_reason = result.get("stop_reason")
        status = result.get("status")
    else:
        stop_reason = getattr(result, "stop_reason", None)
        status = getattr(result, "status", None)
    if stop_reason == "skipped_locked" or status == "skipped":
        return 75
    if stop_reason == "duration_limit" and status == "running":
        return 75
    if stop_reason in {"recovery_uncertain", "executor_error", "selection_mismatch"} or status == "blocked":
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unicornio-editor",
        description="Processa posts WordPress pending com segurança.",
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    subparsers = parser.add_subparsers(dest="command")

    list_parser = subparsers.add_parser("list-pending", help="lista posts pending")
    list_parser.add_argument("--page", type=int, default=1)
    list_parser.add_argument(
        "--compact",
        action="store_true",
        help="imprime apenas id/titulo/contagem de palavras (economia de tokens); "
        "o conteudo completo nao e necessario para escolher o proximo post",
    )

    queue_parser = subparsers.add_parser(
        "queue",
        help="estado deterministico da fila: pending x ja editados (somente leitura)",
    )

    v2_shadow_parser = subparsers.add_parser(
        "v2-shadow", help="captura e compara V2 em modo estritamente read-only"
    )
    v2_shadow_parser.add_argument("post_ids", nargs="+", type=int)
    v2_shadow_parser.add_argument("--root", type=Path, default=Path("."))
    v2_shadow_parser.add_argument("--output-dir", type=Path, default=None)

    hermes_capabilities_parser = subparsers.add_parser(
        "v2-hermes-media-capabilities",
        help="diagnostica Hermes e suas ferramentas de mídia em modo somente leitura",
    )
    hermes_capabilities_parser.add_argument(
        "--probe", action="store_true",
        help="executa consultas web controladas; sem esta opção, capacidades ficam UNVERIFIED",
    )
    hermes_capabilities_parser.add_argument(
        "--vision-url", default="",
        help="URL HTTP(S) de imagem para uma prova explícita do vision_analyze",
    )
    hermes_capabilities_parser.add_argument(
        "--query", default=None,
        help="executa uma única consulta controlada em vez das três consultas padrão",
    )
    hermes_capabilities_parser.add_argument("--command", dest="hermes_command", default=None, help="executável Hermes")
    hermes_capabilities_parser.add_argument("--model", default=None, help="modelo Hermes, sem credenciais")
    hermes_capabilities_parser.add_argument("--timeout", type=float, default=None)

    v2_write_parser = subparsers.add_parser(
        "v2-write", help="aplica um editorial pela fronteira V2, sem publicar"
    )
    v2_write_parser.add_argument("post_id", type=int)
    v2_write_parser.add_argument("editorial_file", type=Path)
    v2_write_parser.add_argument("--root", type=Path, default=Path("."))
    v2_write_parser.add_argument("--write", action="store_true", help="confirma escrita explícita no WordPress")

    v2_run_parser = subparsers.add_parser("v2-run", help="executa uma sessão operacional V2")
    v2_run_parser.add_argument("--root", type=Path, default=Path("."))
    v2_run_parser.add_argument("--limit", type=int, default=1)
    v2_run_parser.add_argument("--post-id", type=int, default=None, help="processa exclusivamente este post")
    v2_run_parser.add_argument(
        "--preview", action="store_true", help="mostra a seleção sem executar stages ou escrever"
    )
    v2_run_parser.add_argument(
        "--expected-selected-ids",
        default=None,
        help="canário supervisionado: IDs esperados pelo preview, separados por vírgula; rejeita divergência sem executar",
    )

    v2_cycle_parser = subparsers.add_parser(
        "v2-cycle",
        help="executa ou retoma um ciclo V2 limitado por READY, tentativas e duração",
    )
    v2_cycle_parser.add_argument("--root", type=Path, default=Path("."))
    v2_cycle_parser.add_argument(
        "--fresh",
        action="store_true",
        help="inicia um ciclo novo; não permite descartar um ciclo interrompido",
    )
    v2_cycle_parser.add_argument("--ready-target", type=int, default=None)
    v2_cycle_parser.add_argument("--new-batch-size", type=int, default=None)
    v2_cycle_parser.add_argument("--max-unique-posts", type=int, default=None)
    v2_cycle_parser.add_argument("--max-lock-reselections", type=int, default=None)
    v2_cycle_parser.add_argument("--max-total-attempts", type=int, default=None)
    v2_cycle_parser.add_argument("--max-attempts-per-post", type=int, default=None)
    v2_cycle_parser.add_argument("--max-stagnant-rounds", type=int, default=None)
    v2_cycle_parser.add_argument("--max-drain-rounds", type=int, default=None)
    v2_cycle_parser.add_argument("--max-duration-seconds", type=float, default=None)

    v2_expire_pre_parser = subparsers.add_parser(
        "v2-cycle-expire-preauthorization",
        help="fecha administrativamente uma pré-autorização V2 expirada, preservando histórico",
    )
    v2_expire_pre_parser.add_argument("--root", type=Path, default=Path("."))
    v2_expire_pre_parser.add_argument("--cycle-id", required=True)
    v2_expire_pre_parser.add_argument("--pending-round", type=int, required=True)
    v2_expire_pre_parser.add_argument("--round-intent-id", required=True)
    v2_expire_pre_parser.add_argument("--apply", action="store_true")

    v2_abandon_parser = subparsers.add_parser(
        "v2-cycle-abandon",
        help="arquiva administrativamente um ciclo V2 interrompido; preview por padrão",
    )
    v2_abandon_parser.add_argument("--root", type=Path, default=Path("."))
    v2_abandon_parser.add_argument("--cycle-id", required=True)
    v2_abandon_parser.add_argument("--authorization-id", required=True)
    v2_abandon_parser.add_argument("--pending-round", type=int, required=True)
    v2_abandon_parser.add_argument("--selected-ids", required=True, help="IDs históricos separados por vírgula")
    v2_abandon_parser.add_argument("--new-cycle-id", default=None)
    v2_abandon_parser.add_argument("--exclude-post-id", type=int, default=None)
    v2_abandon_parser.add_argument("--apply", action="store_true", help="aplica a transição após as validações")

    v2_recover_cycle_parser = subparsers.add_parser(
        "v2-recover-cycle",
        help="arquiva um ciclo bloqueado, preserva efeitos incertos e inicia outro sem writes WordPress",
    )
    v2_recover_cycle_parser.add_argument("--root", type=Path, default=Path("."))
    v2_recover_cycle_parser.add_argument("--cycle-id", required=True)
    v2_recover_cycle_parser.add_argument("--authorization-id", required=True)
    v2_recover_cycle_parser.add_argument("--pending-round", type=int, required=True)
    v2_recover_cycle_parser.add_argument("--selected-ids", required=True)
    v2_recover_cycle_parser.add_argument("--committed-post-ids", required=True)
    v2_recover_cycle_parser.add_argument("--uncertain-post-ids", required=True)
    v2_recover_cycle_parser.add_argument("--not-executed-post-ids", required=True)
    v2_recover_cycle_parser.add_argument("--pre-writer-recoverable-post-ids", default="")
    v2_recover_cycle_parser.add_argument("--run-ids", required=True, help="mapa post_id=run_id separado por vírgula")
    v2_recover_cycle_parser.add_argument("--operator-authorization", required=True)
    v2_recover_cycle_parser.add_argument("--new-cycle-id", default=None)
    v2_recover_cycle_parser.add_argument("--apply", action="store_true")
    v2_recover_cycle_parser.add_argument("--preview-evidence", type=Path, default=None)

    v2_isolate_parser = subparsers.add_parser(
        "v2-isolate-uncertain",
        help="isola uma transação writer incerta sem replay; preview por padrão",
    )
    v2_isolate_parser.add_argument("post_id", type=int)
    v2_isolate_parser.add_argument("--root", type=Path, default=Path("."))
    v2_isolate_parser.add_argument("--cycle-id", required=True)
    v2_isolate_parser.add_argument("--authorization-id", required=True)
    v2_isolate_parser.add_argument("--pending-round", type=int, required=True)
    v2_isolate_parser.add_argument("--selected-ids", required=True)
    v2_isolate_parser.add_argument("--run-id", required=True)
    v2_isolate_parser.add_argument("--isolated-post-ids", default=None, help="IDs incertos adicionais separados por vírgula")
    v2_isolate_parser.add_argument("--run-ids", default=None, help="mapa post_id=run_id separado por vírgula")
    v2_isolate_parser.add_argument("--preview-evidence", type=Path, default=None)
    v2_isolate_parser.add_argument("--operator-authorization", default=None)
    v2_isolate_parser.add_argument("--apply", action="store_true")

    v2_investigation_queue_parser = subparsers.add_parser(
        "v2-investigation-queue",
        help="lista isolamentos V2, evidências atuais, idade, causas recorrentes e próxima ação (read-only)",
    )
    v2_investigation_queue_parser.add_argument("--root", type=Path, default=Path("."))

    v2_operational_report_parser = subparsers.add_parser(
        "v2-operational-report",
        help="gera diagnóstico read-only de locks, operações abertas, quarentena e seleção",
    )
    v2_operational_report_parser.add_argument("--root", type=Path, default=Path("."))

    v2_lock_reconcile_parser = subparsers.add_parser(
        "v2-lock-reconcile",
        help="inspeciona um lock por post e reconcilia registro de owner comprovadamente morto",
    )
    v2_lock_reconcile_parser.add_argument("post_id", type=int)
    v2_lock_reconcile_parser.add_argument("--root", type=Path, default=Path("."))
    v2_lock_reconcile_parser.add_argument("--apply", action="store_true")
    v2_lock_reconcile_parser.add_argument(
        "--expected-sha256",
        default=None,
        help="hash do owner_record_sha256 obtido no preview; obrigatório com --apply",
    )
    v2_lock_reconcile_parser.add_argument("--expected-device", type=int, default=None)
    v2_lock_reconcile_parser.add_argument("--expected-inode", type=int, default=None)
    v2_lock_reconcile_parser.add_argument("--expected-mtime-ns", type=int, default=None)
    v2_lock_reconcile_parser.add_argument("--expected-bytes-sha256", default=None)

    v2_legacy_lock_parser = subparsers.add_parser(
        "v2-lock-legacy-reconcile",
        help="prepara ou aplica recuperação explicitamente autorizada de lock legado sem identidade completa",
    )
    v2_legacy_lock_parser.add_argument("post_id", type=int)
    v2_legacy_lock_parser.add_argument("--root", type=Path, default=Path("."))
    v2_legacy_lock_parser.add_argument("--apply", action="store_true")
    v2_legacy_lock_parser.add_argument("--preview-evidence", type=Path, default=None)
    v2_legacy_lock_parser.add_argument("--external-proof", type=Path, default=None)
    v2_legacy_lock_parser.add_argument("--authorized-by", default=None)
    v2_legacy_lock_parser.add_argument("--authorization-id", default=None)

    v2_audit_pending_round_parser = subparsers.add_parser(
        "v2-audit-pending-round",
        help="classifica duas vezes a rodada V2 pendente com WordPress readback; não escreve nem recupera",
    )
    v2_audit_pending_round_parser.add_argument("--root", type=Path, default=Path("."))

    v2_release_isolated_parser = subparsers.add_parser(
        "v2-release-isolated",
        help="libera um post isolado somente após classificação segura e autorização explícita; preview por padrão",
    )
    v2_release_isolated_parser.add_argument("post_id", type=int)
    v2_release_isolated_parser.add_argument("--root", type=Path, default=Path("."))
    v2_release_isolated_parser.add_argument("--authorization-id", required=True)
    v2_release_isolated_parser.add_argument("--authorized-by", required=True)
    v2_release_isolated_parser.add_argument("--reason", required=True)
    v2_release_isolated_parser.add_argument("--preview-evidence", type=Path, default=None)
    v2_release_isolated_parser.add_argument("--apply", action="store_true")

    v2_recover_interrupted_parser = subparsers.add_parser(
        "v2-recover-interrupted",
        help="recupera um journal protocol-v2 interrompido antes do writer; dry-run por padrão",
    )
    v2_recover_interrupted_parser.add_argument("post_id", type=int)
    v2_recover_interrupted_parser.add_argument("--root", type=Path, default=Path("."))
    v2_recover_interrupted_parser.add_argument("--run-id", required=True)
    v2_recover_interrupted_parser.add_argument("--cycle-id", required=True)
    v2_recover_interrupted_parser.add_argument("--authorization-id", required=True)
    v2_recover_interrupted_parser.add_argument("--apply", action="store_true")
    v2_recover_interrupted_parser.add_argument(
        "--legacy-pre-writer-evidence", action="store_true",
        help="permite migração pontual somente após auditoria explícita de ausência de writer",
    )

    v2_recover_media_parser = subparsers.add_parser(
        "v2-recover-media",
        help="revalida e reconcilia um attachment V2 já existente; somente leitura por padrão",
    )
    v2_recover_media_parser.add_argument("post_id", type=int)
    v2_recover_media_parser.add_argument("media_id", type=int)
    v2_recover_media_parser.add_argument("--evidence", type=Path, required=True)
    v2_recover_media_parser.add_argument("--root", type=Path, default=Path("."))
    v2_recover_media_parser.add_argument(
        "--apply", action="store_true",
        help="persiste somente o estado V2/checkpoint/índices; exige EDITOR_DRY_RUN=false",
    )

    v2_adopt_media_parser = subparsers.add_parser(
        "v2-adopt-media",
        help="adota editorialmente attachment existente com autorização explícita; preview por padrão",
    )
    v2_adopt_media_parser.add_argument("post_id", type=int)
    v2_adopt_media_parser.add_argument("media_id", type=int)
    v2_adopt_media_parser.add_argument("--evidence", type=Path, required=True)
    v2_adopt_media_parser.add_argument("--authorization-id", required=True)
    v2_adopt_media_parser.add_argument("--authorized-by", required=True)
    v2_adopt_media_parser.add_argument("--authorization-reason", required=True)
    v2_adopt_media_parser.add_argument("--confirm-adoption", action="store_true", required=True)
    v2_adopt_media_parser.add_argument("--root", type=Path, default=Path("."))

    queue_parser.add_argument("--root", type=Path, default=Path("."))
    queue_parser.add_argument(
        "--monitor",
        action="store_true",
        help="imprime apenas a linha estavel (ids pending NAO processados, ou '0'); "
        "usada pelo monitor_script do cron para nao acordar o LLM em ticks ociosos",
    )
    queue_parser.add_argument(
        "--compact",
        action="store_true",
        help="projecao enxuta dos posts (id/titulo/estado/tentativas/ultimo erro) — "
        "economia de tokens: corta os campos redundantes do modo cheio",
    )

    reset_epoch_parser = subparsers.add_parser(
        "v2-reset-epoch", help="preview/apply reset administrativo V2 por geração"
    )
    reset_epoch_parser.add_argument("--root", type=Path, default=Path("."))
    reset_epoch_parser.add_argument("--preview", action="store_true")
    reset_epoch_parser.add_argument("--apply", action="store_true")
    reset_epoch_parser.add_argument("--preview-evidence", type=Path, default=None)
    reset_epoch_parser.add_argument("--operator-authorization", default=None)
    reset_epoch_parser.add_argument("--report-dir", type=Path, default=None)

    telemetry_parser = subparsers.add_parser(
        "telemetry",
        help="resumo agregado das blocagens/resultados do pipeline (work/telemetry.jsonl; "
        "somente leitura) — responde 'a fila parou por que?'",
    )
    telemetry_parser.add_argument("--root", type=Path, default=Path("."))
    telemetry_parser.add_argument(
        "--sessions",
        action="store_true",
        help="metricas POR POST e POR SESSAO: cruza work/telemetry.jsonl com o "
        "state.db do Hermes (tokens_per_ready, tokens_per_post_touched, "
        "requests_per_ready, tool_context_bytes_per_ready)",
    )
    telemetry_parser.add_argument("--hours", type=int, default=24, help="janela em horas (default: 24)")
    telemetry_parser.add_argument(
        "--state-db", dest="state_db", type=Path, default=None,
        help="state.db do Hermes (default: ~/.hermes/state.db)",
    )
    telemetry_parser.add_argument(
        "--job-id", dest="job_id", type=str, default="",
        help="id do cron editorial (default: HERMES_EDITORIAL_CRON_JOB_ID)",
    )
    telemetry_parser.add_argument(
        "--batch-id", dest="batch_id", type=str, default="",
        help="filtra a telemetria de um batch específico",
    )
    telemetry_parser.add_argument(
        "--project-root", dest="project_root", type=str, default="",
        help="atribuicao por diretorio quando o banco nao expoe a coluna de job",
    )

    media_funnel_parser = subparsers.add_parser(
        "v2-media-funnel-report",
        help="resume o funil V2 no MediaRegistry local em modo somente leitura",
    )
    media_funnel_parser.add_argument("--root", type=Path, default=Path("."))
    media_funnel_parser.add_argument("--since-days", type=int, default=7)
    media_funnel_parser.add_argument("--top-posts", type=int, default=20)

    canary_parser = subparsers.add_parser(
        "canary-preflight",
        help="preflight somente leitura para dois posts antes do canary real",
    )
    canary_parser.add_argument("post_ids", nargs=2, type=int, help="exatamente dois posts pending")
    canary_parser.add_argument("--root", type=Path, default=Path("."))

    v1_cycle_finish = subparsers.add_parser(
        "editorial-cycle-finish", help="fecha o recibo local da sessão V1, sem alterar WordPress",
    )
    v1_cycle_finish.add_argument("--root", type=Path, default=Path("."))
    v1_cycle_finish.add_argument("--reason", required=True, choices=sorted(V1_CYCLE_FINISH_REASONS))

    cards_parser = subparsers.add_parser(
        "cards",
        help="cartoes compactos dos posts pending (entidades, gaps, SEO, imagens, dica de jogo) — "
        "economia de tokens: UMA chamada substitui list-pending+prepare+leituras",
    )
    cards_parser.add_argument("--root", type=Path, default=Path("."))
    cards_parser.add_argument("--limit", type=int, default=None, help="maximo de cartoes (default: EDITOR_BATCH_LIMIT)")
    cards_parser.add_argument(
        "--exclude-post-id", type=int, action="append", default=[], metavar="POST_ID",
        help="omitir um ID já tentado nesta sessão; pode ser repetido, não altera o post",
    )
    cards_parser.add_argument(
        "--compact", action="store_true",
        help="mantem apenas campos de decisao/acao por post (economia de contexto)",
    )

    prepare_parser = subparsers.add_parser("prepare", help="cria snapshot e relatório")
    prepare_parser.add_argument("post_id", type=int)
    prepare_parser.add_argument("--root", type=Path, default=Path("."))
    prepare_parser.add_argument(
        "--compact",
        action="store_true",
        help="grava o JSON completo em backups/<id>/prepared.json e imprime apenas "
        "o resumo (economia de tokens); leia o arquivo para obter o cleaned_html",
    )

    prepare_batch_parser = subparsers.add_parser(
        "prepare-batch",
        help="prepara varios posts pending em envelopes independentes para uma run stateless",
    )
    prepare_batch_parser.add_argument(
        "post_ids", nargs="+", type=int,
        help="ids dos posts pending; cada post recebe snapshot e arquivo de contexto proprio",
    )
    prepare_batch_parser.add_argument("--root", type=Path, default=Path("."))
    prepare_batch_parser.add_argument(
        "--batch-id",
        default="",
        help="id novo opcional (se omitido, o comando gera e reserva um novo)",
    )

    apply_parser = subparsers.add_parser("apply", help="valida e aplica JSON editorial")
    apply_parser.add_argument("post_id", type=int)
    apply_parser.add_argument("editorial_file", type=Path)
    apply_parser.add_argument("--root", type=Path, default=Path("."))
    apply_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="valida e mostra o resultado (checklist + preview) sem escrever no WordPress",
    )
    apply_parser.add_argument(
        "--compact",
        action="store_true",
        help="grava o relatorio completo em backups/<id>/apply.latest.json e imprime "
        "apenas o resumo (economia de tokens): success = minimo, failure = so o que corrigir",
    )
    apply_parser.add_argument(
        "--merge-draft",
        dest="merge_draft",
        action="store_true",
        help="trata o arquivo como PATCH PARCIAL do rework: mescla deterministicamente "
        "com backups/<id>/editorial.draft.json (listas substituem, dicionarios mesclam "
        "chave a chave) — o agente envia so o componente corrigido, nunca o artigo inteiro",
    )

    apply_batch_parser = subparsers.add_parser(
        "apply-batch",
        help="aplica um envelope editorial em microbatch, mantendo apply/estado isolados por post",
    )
    apply_batch_parser.add_argument("batch_file", type=Path)
    apply_batch_parser.add_argument("--root", type=Path, default=Path("."))
    apply_batch_parser.add_argument(
        "--deadline-seconds", type=int, choices=range(1, 180 + 1), metavar="1..180",
        help="supervisiona o prazo do apply; exit 124 exige conferir os efeitos antes de repetir",
    )
    apply_batch_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="executa o preflight de cada item sem escrever no WordPress",
    )
    apply_batch_parser.add_argument(
        "--compact",
        action="store_true",
        help="grava auditorias individuais e imprime apenas o resumo do batch",
    )
    apply_batch_parser.add_argument(
        "--media-manifest",
        type=Path,
        default=None,
        help="manifest produzido por media-resolve-batch; por padrão usa media.manifest.json ao lado do batch",
    )

    checklist_parser = subparsers.add_parser(
        "checklist", help="roda o checklist pre-publicacao (somente leitura)"
    )
    checklist_parser.add_argument("post_id", type=int)
    checklist_parser.add_argument("editorial_file", type=Path)
    checklist_parser.add_argument("--root", type=Path, default=Path("."))
    checklist_parser.add_argument(
        "--compact",
        action="store_true",
        help="imprime apenas {status, failed} (failure-only; economiza tokens)",
    )

    publish_parser = subparsers.add_parser(
        "publish",
        help="publica um post somente se o checklist pre-publicacao passar (gate PUBLISH_ENABLED)",
    )
    publish_parser.add_argument("post_id", type=int)
    publish_parser.add_argument("--root", type=Path, default=Path("."))
    publish_ready_parser = subparsers.add_parser(
        "publish-ready",
        help="publica os pending prontos ate a cota da janela (PUBLISH_LIMIT); silencioso quando nao ha nada",
    )
    publish_ready_parser.add_argument("--root", type=Path, default=Path("."))

    report_parser = subparsers.add_parser("maintenance-report", help="gera diagnóstico sem escrever")
    report_parser.add_argument("report_file", type=Path)
    report_parser.add_argument("--broken-url", action="append", default=[])
    report_parser.add_argument("--min-inline-images", type=int, default=1)

    media_search_parser = subparsers.add_parser(
        "media-search",
        help="busca imagens na Media Library local para reuso (somente leitura; "
        "nunca edita o attachment original)",
    )
    media_search_parser.add_argument("termo", type=str, help="termo de busca (title/alt/caption)")
    media_search_parser.add_argument(
        "--limit", type=int, default=10, help="maximo de candidatos (default: 10)"
    )

    media_similar_parser = subparsers.add_parser(
        "media-similar",
        help="compara imagens por hash perceptual (pHash): aponta quais sao o MESMO frame mesmo com URL/bytes diferentes (somente leitura)",
    )
    media_similar_parser.add_argument("urls", nargs="+", type=str, help="URLs das imagens a comparar")
    media_similar_parser.add_argument(
        "--threshold", type=int, default=6, help="distancia Hamming p/ considerar a MESMA imagem (default: 6)"
    )

    media_search_web_parser = subparsers.add_parser(
        "media-search-web",
        help="descobre candidatos via providers de imagem configurados "
        "com fallback fail-safe (somente leitura; index de descoberta, a fonte "
        "e a pagina original)",
    )
    media_search_web_parser.add_argument("termo", type=str, help="termo de busca (ex.: redfall xbox series)")
    media_search_web_parser.add_argument("--size", default="xga", help="classe de tamanho (default: xga = 1024x768)")
    media_search_web_parser.add_argument(
        "--ratio", default="w", help="proporcao (default: w = larga)"
    )
    media_search_web_parser.add_argument(
        "--limit", type=int, default=10,
        help="maximo de candidatos por engine (default: 10; a PARADA e por capacidade "
        "aceita, nao por este numero)",
    )
    media_search_web_parser.add_argument(
        "--needed",
        type=int,
        default=0,
        help="deficit REAL do card ('faltam N imagens'): a busca encerra assim que "
        "houver N candidatos FORTES distintos e so expande entre engines enquanto "
        "faltar capacidade (default: 0 = usa --limit)",
    )
    media_search_web_parser.add_argument(
        "--compact",
        dest="compact",
        action="store_true",
        default=True,
        help="(default) stdout com APENAS o que o agente pode usar; o JSON completo "
        "vai para work/search/<chave>.json",
    )
    media_search_web_parser.add_argument(
        "--full",
        dest="compact",
        action="store_false",
        help="devolve o JSON completo (candidatos + rejeitados) no stdout — so para auditoria",
    )
    media_search_web_parser.add_argument(
        "--article-title",
        dest="article_title",
        type=str,
        default="",
        help="titulo do artigo: acrescenta o tipo de conteudo a busca (ex: "
        "'Pluto' num artigo de animes vira 'Pluto anime')",
    )
    media_search_web_parser.add_argument(
        "--post-id",
        dest="post_id",
        type=int,
        default=None,
        help="post de referencia: o subject da busca vem de post_subjects() "
        "(entidade principal do titulo / H2), nao do termo digitado",
    )
    media_search_web_parser.add_argument(
        "--verify",
        dest="verify",
        action="store_true",
        default=True,
        help="valida a origem de cada candidato antes de devolver (default: ligado)",
    )
    media_search_web_parser.add_argument(
        "--no-verify",
        dest="verify",
        action="store_false",
        help="devolve os candidatos brutos, sem validar a pagina de origem",
    )
    media_search_web_parser.add_argument(
        "--engine", default="auto",
        help="buscador: auto (EDITOR_MEDIA_SEARCH_PROVIDERS), duckduckgo, bing, google, yandex "
        "(default: auto)",
    )
    media_search_web_parser.add_argument("--root", type=Path, default=Path("."))

    media_search_listicle_parser = subparsers.add_parser(
        "media-search-listicle",
        help="busca em lote candidatos para obras de uma lista; cada titulo recebe uma busca "
        "independente em paralelo (uma chamada compacta, somente leitura)",
    )
    media_search_listicle_parser.add_argument(
        "--article-title",
        dest="article_title",
        type=str,
        default="",
        help="titulo do artigo: acrescenta o tipo de conteudo a cada item "
        "(ex: item 'Pluto' num artigo de animes vira 'Pluto anime')",
    )
    media_search_listicle_parser.add_argument(
        "titulos", nargs="+", type=str,
        help='titulos/consultas entre aspas, ex.: "Blue Box temporada 2" "Psyren anime"',
    )
    media_search_listicle_parser.add_argument("--size", default="xga")
    media_search_listicle_parser.add_argument("--ratio", default="w")
    media_search_listicle_parser.add_argument(
        "--limit", type=int, default=3,
        help="maximo de candidatos por titulo (default: 3; mantem a resposta compacta)",
    )
    media_search_listicle_parser.add_argument("--engine", default="auto")
    media_search_listicle_parser.add_argument(
        "--post-id",
        dest="post_id",
        type=int,
        default=None,
        help="id do post da lista: permite registrar no ledger a decisão de CADA "
        "item (antes as listas ficavam fora do cruzamento de qualidade)",
    )
    media_search_listicle_parser.add_argument("--root", type=Path, default=Path("."))

    content_parser = subparsers.add_parser(
        "content",
        help="retorna o cleaned_html do post (somente leitura; use SO quando for "
        "reescrever o texto, em vez de abrir o prepared.json inteiro)",
    )
    content_parser.add_argument("post_id", type=int)
    content_parser.add_argument("--root", type=Path, default=Path("."))
    content_parser.add_argument(
        "--force",
        action="store_true",
        help="le o corpo mesmo quando o fix do card nao pede reescrita (use SO "
        "quando voce DECIDIR reescrever o texto)",
    )

    media_validate_parser = subparsers.add_parser(
        "media-validate",
        help="valida relevancia/capacidade do media_plan e a visao da featured, "
        "sem upload (1 chamada compacta; corrija o plano antes do apply)",
    )
    media_validate_parser.add_argument("editorial_file", type=Path)
    media_validate_parser.add_argument(
        "--post-id", type=int,
        help="ID opcional para validar a promessa do título real do WordPress",
    )
    media_validate_parser.add_argument("--root", type=Path, default=Path("."))
    media_validate_parser.add_argument(
        "--compact",
        dest="compact",
        action="store_true",
        default=True,
        help="(default) contrato do agente: {valid, rejected:[{index,reason}], "
        "capacity, featured}; os detalhes completos da vision/evidencia vao para "
        "work/media-validate/<post>.json",
    )
    media_validate_parser.add_argument(
        "--full",
        dest="compact",
        action="store_false",
        help="devolve o relatorio completo (listicle/featured_vision) no stdout",
    )

    vision_batch_parser = subparsers.add_parser(
        "vision-batch",
        help="valida thumbnails independentes em uma chamada multimodal",
    )
    vision_batch_parser.add_argument("batch_file", type=Path)
    vision_batch_parser.add_argument("--root", type=Path, default=Path("."))
    vision_batch_parser.add_argument(
        "--full",
        action="store_true",
        help="inclui detalhes completos no stdout (por padrao grava a auditoria em work/)",
    )

    editorial_generate_parser = subparsers.add_parser(
        "editorial-generate-batch",
        help="gera editorial de 1-2 posts com uma única chamada estruturada ao provider",
    )
    editorial_generate_parser.add_argument("input_file", type=Path)
    editorial_generate_parser.add_argument("--root", type=Path, default=Path("."))
    editorial_generate_parser.add_argument("--output", type=Path, default=None)

    media_resolve_batch_parser = subparsers.add_parser(
        "media-resolve-batch",
        help="resolve candidatos de mídia para até 2 posts em uma etapa determinística",
    )
    media_resolve_batch_parser.add_argument("batch_file", type=Path)
    media_resolve_batch_parser.add_argument("--root", type=Path, default=Path("."))
    media_resolve_batch_parser.add_argument(
        "--compact", action="store_true", help="mantém somente o plano acionável no stdout (padrão)"
    )
    media_resolve_batch_parser.add_argument(
        "--full", action="store_true",
        help="inclui candidatos e rejeições completos no stdout; por padrão retorna plano compacto",
    )

    draft_parser = subparsers.add_parser(
        "draft",
        help="imprime o editorial.draft.json do post (base do rework incremental; "
        "leia SO para corrigir o componente apontado pelo fix do card)",
    )
    draft_parser.add_argument("post_id", type=int)
    draft_parser.add_argument("--root", type=Path, default=Path("."))
    draft_parser.add_argument(
        "--for-fix",
        dest="for_fix",
        action="store_true",
        help="devolve SO o componente que o gate bloqueou (inferido do "
        "editorial.blocked.json) + caminho do draft completo — nao reenvia o artigo "
        "inteiro ao LLM so para corrigir uma imagem",
    )
    draft_parser.add_argument(
        "--component",
        choices=["media", "seo", "text", "trailer"],
        default="",
        help="componente do rework a extrair (default: inferido pelo --for-fix)",
    )

    retry_parser = subparsers.add_parser(
        "retry",
        help="reabre um post AWAITING_HUMAN/BLOCKED (revisao humana): zera tentativas "
        "e cooldown; o post volta a fila de rework — nunca força READY",
    )
    retry_parser.add_argument("post_id", type=int)
    retry_parser.add_argument("--root", type=Path, default=Path("."))

    retry_all_parser = subparsers.add_parser(
        "retry-all",
        help="destrava em lote todos os posts AWAITING_HUMAN/BLOCKED elegiveis "
        "(revisao humana): zera tentativas/cooldown de cada um e volta a fila "
        "de rework — nunca força READY",
    )
    retry_all_parser.add_argument("--root", type=Path, default=Path("."))
    retry_all_parser.add_argument(
        "--states",
        default="awaiting_human,blocked",
        help="estados a destravar (default: awaiting_human,blocked)",
    )

    discard_parser = subparsers.add_parser(
        "discard",
        help="descarta um post da fila editorial (decisao humana): grava uncertain.json "
        "e estado UNCERTAIN — sai da agenda e nunca publica",
    )
    discard_parser.add_argument("post_id", type=int)
    discard_parser.add_argument("--root", type=Path, default=Path("."))
    discard_parser.add_argument("--reason", type=str, default="")

    migrate_parser = subparsers.add_parser(
        "migrate-state",
        help="migration explicita dos posts legados (sem _hermes_state): grave o "
        "estado que falta para o publish-ready exigir SOMENTE ready (dry-run por "
        "padrao)",
    )
    migrate_parser.add_argument("--root", type=Path, default=Path("."))
    migrate_parser.add_argument("--apply", action="store_true",
                                help="sem esta flag o comando apenas relata o que faria")
    migrate_parser.add_argument("--limit", type=int, default=0)

    safe_v1_parser = subparsers.add_parser(
        "v2-migrate-safe-v1",
        help="migração administrativa e fail-closed de V2 intocado para V1 "
        "(dry-run por padrão; nunca altera conteúdo ou anexos)",
    )
    safe_v1_parser.add_argument("--root", type=Path, default=Path("."))
    safe_v1_parser.add_argument("--post-id", action="append", type=int, default=[])
    safe_v1_parser.add_argument("--apply", action="store_true", help="confirma a migração de metadados")
    safe_v1_parser.add_argument("--limit", type=int, default=0)

    rebase_cooldowns_parser = subparsers.add_parser(
        "v2-rebase-cooldowns",
        help="rebaseia cooldowns V2 de MEDIA criados por política antiga "
        "(dry-run por padrão; preserva tentativas e progresso)",
    )
    rebase_cooldowns_parser.add_argument("--root", type=Path, default=Path("."))
    rebase_cooldowns_parser.add_argument(
        "--apply",
        action="store_true",
        help="grava next_at=agora e a versão atual da política no WordPress",
    )
    rebase_cooldowns_parser.add_argument("--limit", type=int, default=0)

    rebase_editorial_parser = subparsers.add_parser(
        "v2-rebase-editorial-retries",
        help="rebaseia cooldowns V2 de EDITORIAL criados pelo budget global "
        "(dry-run por padrão; preserva tentativas e mídia)",
    )
    rebase_editorial_parser.add_argument("--root", type=Path, default=Path("."))
    rebase_editorial_parser.add_argument(
        "--apply",
        action="store_true",
        help="grava phase_attempts=0, next_at=agora e a versão atual no WordPress",
    )
    rebase_editorial_parser.add_argument("--limit", type=int, default=0)

    repair_historical_media_parser = subparsers.add_parser(
        "v2-repair-historical-media",
        help="reabre somente os 9 HUMAN_REQUIRED de MEDIA do bug histórico auditado "
        "(dry-run por padrão; nunca restaura mídia sem evidência)",
    )
    repair_historical_media_parser.add_argument("--root", type=Path, default=Path("."))
    repair_historical_media_parser.add_argument(
        "--apply",
        action="store_true",
        help="grava PENDING/MEDIA com no_progress=1 para os estados que passarem a assinatura",
    )

    repair_known_terminal_parser = subparsers.add_parser(
        "v2-repair-known-terminal-states",
        help="reabre somente os três estados terminalizados pelos bugs conhecidos "
        "de keyword e pHash (dry-run por padrão)",
    )
    repair_known_terminal_parser.add_argument("--root", type=Path, default=Path("."))
    repair_known_terminal_parser.add_argument(
        "--apply",
        action="store_true",
        help="grava as transições allowlistadas para PENDING/MEDIA ou PENDING/EDITORIAL",
    )

    repair_media_provider_parser = subparsers.add_parser(
        "v2-repair-media-provider-states",
        help="reabre somente os estados allowlistados de MEDIA_DUPLICATE e erro técnico de Vision",
    )
    repair_media_provider_parser.add_argument("--root", type=Path, default=Path("."))
    repair_media_provider_parser.add_argument("--apply", action="store_true")

    audit_human_required_parser = subparsers.add_parser(
        "v2-audit-human-required",
        help="classifica um inventario local de HUMAN_REQUIRED sem alterar estados",
    )
    audit_human_required_parser.add_argument(
        "--inventory",
        type=Path,
        required=True,
        help="JSON local: lista de posts ou objeto com a chave posts",
    )

    cohort_report_parser = subparsers.add_parser(
        "v2-cohort-report",
        help="consolida coorte congelada e estados V2 de um inventario local",
    )
    cohort_report_parser.add_argument("--cohort", type=Path, required=True)
    cohort_report_parser.add_argument("--inventory", type=Path, required=True)
    cohort_report_parser.add_argument(
        "--allowlist",
        default="",
        help="IDs explicitamente allowlisted, separados por virgula",
    )

    audit_publication_parser = subparsers.add_parser(
        "v2-audit-publication",
        help="audita divergencia WordPress/V2 por IDs explícitos, somente leitura",
    )
    audit_publication_parser.add_argument("post_ids", nargs="+", type=int)

    audit_published_language_parser = subparsers.add_parser(
        "v2-audit-published-language",
        help="audita idioma de posts publicados por IDs explícitos, somente leitura",
    )
    audit_published_language_parser.add_argument("post_ids", nargs="+", type=int)

    reconcile_publication_parser = subparsers.add_parser(
        "v2-reconcile-publication",
        help="reconcilia somente V2 READY já publicado no WordPress (dry-run por padrão)",
    )
    reconcile_publication_parser.add_argument("post_ids", nargs="+", type=int)
    reconcile_publication_parser.add_argument("--root", type=Path, default=Path("."))
    reconcile_publication_parser.add_argument(
        "--apply",
        action="store_true",
        help="aplica somente a meta V2 PUBLISHED após validar manifest e readback",
    )

    repair_ready_hash_parser = subparsers.add_parser(
        "v2-repair-lost-ready-hash",
        help="recupera hash READY apagado pelo publisher somente com prova do journal",
    )
    repair_ready_hash_parser.add_argument("post_ids", nargs="+", type=int)
    repair_ready_hash_parser.add_argument("--root", type=Path, default=Path("."))
    repair_ready_hash_parser.add_argument(
        "--apply",
        action="store_true",
        help="restaura o hash comprovado e marca V2 como PUBLISHED, com readback",
    )

    repair_media_funnel_parser = subparsers.add_parser(
        "v2-repair-media-funnel-invariant",
        help="reabre somente o estado histórico allowlistado de violação de conservação do funil",
    )
    repair_media_funnel_parser.add_argument("--root", type=Path, default=Path("."))
    repair_media_funnel_parser.add_argument("--apply", action="store_true")

    repair_compose_parser = subparsers.add_parser(
        "v2-repair-compose-114987",
        help="audita/reabre somente a assinatura COMPOSE stale do 114987 (dry-run por padrão)",
    )
    repair_compose_parser.add_argument("--root", type=Path, default=Path("."))
    repair_compose_parser.add_argument(
        "--apply",
        action="store_true",
        help="reabre somente a meta V2 após reconstrução e readback do dry-run",
    )

    repair_schema_parser = subparsers.add_parser(
        "v2-repair-schema",
        help="audita/reabre somente o schema histórico allowlistado do 115142 (dry-run por padrão)",
    )
    repair_schema_parser.add_argument("--post-id", type=int, required=True)
    repair_schema_parser.add_argument("--root", type=Path, default=Path("."))
    repair_schema_parser.add_argument(
        "--apply", action="store_true", help="persiste somente draft sanitizado e meta PENDING/COMPOSE"
    )

    release_vision_retry_parser = subparsers.add_parser(
        "v2-release-vision-provider-retry",
        help="antecipa somente o next_at do retry allowlistado de 115025",
    )
    release_vision_retry_parser.add_argument("--root", type=Path, default=Path("."))
    release_vision_retry_parser.add_argument("--apply", action="store_true")
    visual_audit_parser = subparsers.add_parser(
        "v2-audit-visual-media", help="audita somente leitura a identidade visual V2 de um post"
    )
    visual_audit_parser.add_argument("--post-id", type=int, required=True)
    visual_audit_parser.add_argument("--root", type=Path, default=Path("."))
    visual_reconcile_parser = subparsers.add_parser(
        "v2-reconcile-visual-media", help="materializa fingerprints V2; dry-run por padrão"
    )
    visual_reconcile_parser.add_argument("--post-id", type=int, required=True)
    visual_reconcile_parser.add_argument("--root", type=Path, default=Path("."))
    visual_reconcile_parser.add_argument("--apply", action="store_true")
    reconcile_parser = subparsers.add_parser(
        "reconcile",
        help="compara status WP x _hermes_state x artefatos do filesystem "
        "(somente leitura): reporta divergencias de estado com o reparo sugerido",
    )
    reconcile_parser.add_argument("--root", type=Path, default=Path("."))
    reconcile_parser.add_argument("--limit", type=int, default=100)
    reconcile_parser.add_argument(
        "--statuses",
        type=str,
        default="pending,awaiting_human",
        help="statuses WP a varrer (separados por virgula)",
    )

    uncertain_parser = subparsers.add_parser(
        "uncertain",
        help="registra a decisao do agente de nao processar o post agora (motivo obrigatorio)",
    )
    uncertain_parser.add_argument("post_id", type=int)
    uncertain_parser.add_argument("--root", type=Path, default=Path("."))
    uncertain_parser.add_argument("--reason", type=str, required=True)
    return parser


def _html_word_count(html: str) -> int:
    """Conta palavras do texto de um HTML, ignorando tags."""
    text = re.sub(r"<[^>]+>", " ", html or "")
    return len(text.split())


def _compact_listing(posts: list[dict]) -> list[dict]:
    """Projecao enxuta para list-pending --compact (economia de tokens)."""
    compact: list[dict] = []
    for post in posts:
        title = sanitize_title(
            (post.get("title") or {}).get("raw") or (post.get("title") or {}).get("rendered")
        )
        rendered = (post.get("content") or {}).get("rendered") or ""
        compact.append(
            {
                "id": post.get("id"),
                "status": post.get("status"),
                "date": post.get("date"),
                "title": title,
                "word_count": _html_word_count(rendered),
                "link": post.get("link"),
            }
        )
    return compact


def _compact_queue(report: dict) -> dict:
    """Projecao enxuta do relatorio de fila (economia de tokens).

    O modo cheio despeja ~15 campos por post (date, word_count, booleanos
    redundantes com ``state`` etc.). O agente decide pela fila usando apenas
    id/titulo/estado/tentativas e o ultimo erro; o detalhe por post (imagens,
    featured, fix) vem do ``cards``. Mantem os campos de resumo (contagens +
    listas de ids) intactos.
    """
    compact = dict(report)
    posts = report.get("posts") or []
    compact["posts"] = [
        {
            "id": p.get("id"),
            "title": p.get("title"),
            "state": p.get("state"),
            "attempts": p.get("attempts"),
            "last_error": (p.get("last_error") or "")[:80],
        }
        for p in posts
    ]
    return compact


def _compact_cards(report: dict) -> dict:
    """Action-only cards; ``apply`` re-fetches all authoritative WP fields."""
    cards: list[dict] = []
    for card in report.get("cards") or []:
        row = {
            key: card.get(key)
            for key in (
                "id", "title", "state", "attempts", "retry_mode", "next_retry_at",
                "previous_relevance_reason", "uncertain_second_pass_eligible", "seo_exists", "images",
                "wordpress_images", "working_images", "partial_media_drift", "wordpress_featured", "working_featured",
                "featured", "game_hint", "blocked", "partial", "partial_progress", "requires_content",
            )
        }
        if card.get("blocked"):
            row.update({
                "blocked_reason": card.get("blocked_reason"),
                "fix": card.get("fix"),
                "draft": card.get("draft"),
            })
        if card.get("partial"):
            row["fix"] = card.get("fix")
        cards.append(row)
    return {
        "count": len(cards),
        "cards": cards,
        "uncertain_second_pass_eligible": report.get("uncertain_second_pass_eligible", 0),
        "uncertain_second_pass_reserved": report.get("uncertain_second_pass_reserved", 0),
        "cards_selection_elapsed_ms": report.get("cards_selection_elapsed_ms"),
        "cards_selection_filter_elapsed_ms": report.get("cards_selection_filter_elapsed_ms"),
        "cards_selection_pages_scanned": report.get("cards_selection_pages_scanned"),
        "cards_selection_candidates": report.get("cards_selection_candidates"),
        "cards_selection_details_fetched": report.get("cards_selection_details_fetched"),
        "cards_selection_featured_lookups": report.get("cards_selection_featured_lookups"),
        "pending_scan_complete": report.get("pending_scan_complete"),
        "has_more_pending": report.get("has_more_pending"),
        **({"v1_deferral_blocked_ids": report["v1_deferral_blocked_ids"]}
           if report.get("v1_deferral_blocked_ids") else {}),
    }


def _media_search_item(item: dict) -> dict:
    """Projecao compacta de um candidato da Media Library (economia de tokens).

    A presença de título/legenda não determina se um attachment pode ser
    reutilizado. O reuso nunca edita o attachment original.
    """
    title = str((item.get("title") or {}).get("rendered") or "")
    details = item.get("media_details") or {}
    width, height = details.get("width"), details.get("height")
    return {
        "id": item.get("id"),
        "title": title[:120],
        "alt": str(item.get("alt_text") or "")[:120],
        "dimensoes": f"{width or '?'}x{height or '?'}",
        "url": str(item.get("source_url") or ""),
    }


def _failed_items(checklist: dict | None) -> list[dict]:
    """Apenas os itens que falharam (failure-only; economia de tokens)."""
    if not isinstance(checklist, dict):
        return []
    return [
        {
            "name": item.get("name"),
            "detail": str(item.get("detail") or "")[:200],
            **({"identity_evidence": item["identity_evidence"][:12]}
               if item.get("name") == "featured_inline_position"
               and isinstance(item.get("identity_evidence"), list) else {}),
        }
        for item in (checklist.get("items") or [])
        if item.get("status") in ("fail", "error") and item.get("name")
    ]


def _compact_apply(result: dict) -> dict:
    """Projecao enxuta do apply (Fase 6): success = minimo, failure = so o que corrigir.

    - Sucesso: {post_id, status: ready, wordpress_changed, checklist: pass,
      images: {required, valid}}.
    - needs_rework: {post_id, status, state, attempts, next_retry_at,
      wordpress_changed, failed: [{name, detail, required?, valid?, missing?}]}
      — o delta exato (o que falhou, quanto falta) sem checklist completo.
    O relatorio completo (checklist, midia, trailer, preview) fica em
    ``backups/<id>/apply.latest.json``.
    """
    post_id = result.get("post_id")
    failed = _failed_items(result.get("checklist"))
    media_results = result.get("media_plan_results") or []
    accepted = sum(1 for m in media_results if m.get("media_id"))
    rejected = sum(
        1 for m in media_results if m.get("status") in ("rejected", "blocked")
    )
    images = result.get("images") or {}

    def include_trailer_status(compact: dict) -> dict:
        status = result.get("trailer_search_status")
        if status in {
            "found", "official_not_found", "unverified_candidates",
            "search_failed", "not_applicable",
        }:
            compact["trailer_search_status"] = status
        return compact

    if result.get("status") == "needs_rework":
        reasons: list[dict] = []
        for name in (result.get("blocked_reasons") or []):
            item: dict = {"name": name, "detail": result.get("blocked_detail") or ""}
            if name == "imagens_no_corpo" and images:
                item.update(
                    {
                        "required": images.get("required"),
                        "valid": images.get("valid"),
                        "missing": images.get("missing"),
                    }
                )
            reasons.append(item)
        compact = {
            "post_id": post_id,
            "status": "needs_rework",
            "state": result.get("state"),
            "attempts": result.get("attempts"),
            "next_retry_at": result.get("next_retry_at"),
            "wordpress_changed": bool(result.get("wordpress_changed")),
            "failed": failed or reasons,
        }
        if result.get("baseline_enriched"):
            compact["baseline_enriched"] = True
        if images:
            compact["images"] = images
        return include_trailer_status(compact)
    if result.get("status") == "uncertain":
        compact = {
            "post_id": post_id,
            "status": "uncertain",
            "wordpress_changed": bool(result.get("wordpress_changed")),
            "skip_reason": result.get("skip_reason"),
        }
        if result.get("baseline_enriched"):
            compact["baseline_enriched"] = True
        return include_trailer_status(compact)
    if result.get("status") == "partial":
        progress = result.get("partial") or {}
        partial_compact = {
            "required": progress.get("required", result.get("partial_required")),
            "completed": progress.get("completed", result.get("partial_completed")),
            "missing": progress.get("missing", result.get("partial_missing")),
        }
        if progress.get("partial_kind") is not None or result.get("partial_kind") is not None:
            partial_compact["partial_kind"] = progress.get("partial_kind", result.get("partial_kind"))
        if progress.get("featured") is not None:
            partial_compact["featured"] = progress.get("featured")
        return include_trailer_status({
            "post_id": post_id,
            "status": "partial",
            "state": result.get("state") or "partial",
            "state_changed": bool(result.get("state_changed", True)),
            "content_changed": bool(result.get("content_changed", False)),
            "wordpress_changed": bool(result.get("wordpress_changed")),
            **({"effects": result["effects"]} if "effects" in result else {}),
            "partial": partial_compact,
            "processing_passes": result.get("processing_passes", 0),
            "no_progress_attempts": result.get("no_progress_attempts", 0),
            "checklist": "pass" if not failed else "fail",
            "failed": failed,
        })
    if result.get("status") == "skipped":
        compact = {
            "post_id": post_id,
            "status": "skipped",
            "wordpress_changed": bool(result.get("wordpress_changed")),
            "skip_reason": result.get("skip_reason"),
        }
        if result.get("baseline_enriched"):
            compact["baseline_enriched"] = True
        return include_trailer_status(compact)
    if result.get("dry_run"):
        compact = {
            "post_id": post_id,
            "status": "dry_run",
            "wordpress_changed": False,
            "checklist": "pass" if not failed else "fail",
            "media": {"accepted": accepted, "rejected": rejected},
        }
        if images:
            compact["images"] = {"required": images.get("required"), "valid": images.get("valid")}
        if failed:
            compact["failed"] = failed
        return include_trailer_status(compact)
    compact = {
        "post_id": post_id,
        "status": "ready" if result.get("status") == "ready" else (
            "applied" if result.get("wordpress_changed") else "not_changed"
        ),
        "wordpress_changed": bool(result.get("wordpress_changed")),
        "checklist": "pass" if not failed else "fail",
        "featured_media": result.get("featured_media"),
        "media": {"accepted": accepted, "rejected": rejected},
    }
    if images:
        compact["images"] = {"required": images.get("required"), "valid": images.get("valid")}
    if failed:
        compact["failed"] = failed
    return include_trailer_status(compact)


def preflight_apply_candidate(
    client: WordPressClient,
    config: Any,
    post_id: int,
    editorial: dict[str, Any],
    root: Path | None = None,
) -> tuple[bool, str]:
    """Validate admission before reserving a session-touch slot.

    This is deliberately shared by single-post and batch apply paths: a stale
    post or malformed editorial is not effective work and must not consume the
    session cap.
    """
    current_post = client.get_post(post_id)
    if not isinstance(current_post, dict):
        return True, ""  # lightweight test doubles/legacy clients
    if current_post.get("id") != post_id:
        raise WordPressError(
            f"WordPress returned invalid details for post {post_id}", error_code="wordpress_integrity",
        )
    if current_post.get("status") != "pending":
        return False, f"post status is {current_post.get('status')}, expected pending"
    if root is not None:
        from .eligibility import resolve_post_eligibility

        eligibility = resolve_post_eligibility(current_post, root)
        if eligibility.is_v2:
            return False, f"V2 state requires the V2 executor ({eligibility.reason})"
        if not eligibility.eligible_for_v1:
            return False, f"post is not eligible ({eligibility.reason})"
    try:
        validate_editorial(
            editorial,
            min_confidence=config.min_relevance_confidence,
            media_source_policy=str(getattr(config, "media_source_policy", "strict")),
        )
    except (ValueError, TypeError, KeyError) as exc:
        return False, f"editorial invalido: {exc}"
    relevance = editorial.get("site_relevance") or {}
    allowed_topics = {
        str(topic).strip().casefold()
        for topic in (getattr(config, "site_topics", ()) or ())
        if str(topic).strip()
    }
    matched_topics = {
        str(topic).strip().casefold()
        for topic in (relevance.get("matched_topics") or [])
        if str(topic).strip()
    }
    if (
        relevance.get("decision") == "process"
        and allowed_topics
        and not allowed_topics.intersection(matched_topics)
    ):
        return False, "relevancia invalida: process sem matched_topics permitido pela pauta"
    return True, ""


def _defer_v1_layout_failure(
    client: WordPressClient, config: Any, root: Path, batch_id: str,
    post_id: int, error: dict[str, Any],
) -> dict[str, Any]:
    """Defer an unchanged structural refusal without spending an apply slot."""
    from .batch import V1_LAYOUT_BLOCK_CODES
    from .eligibility import resolve_post_eligibility
    from .retry_policy import V1DeferralCorruptError, record_v1_deferral, v1_deferral

    layout_signature = error.get("layout_signature")
    if (
        error.get("error_code") not in V1_LAYOUT_BLOCK_CODES
        or not isinstance(layout_signature, str)
        or re.fullmatch(r"[a-f0-9]{64}", layout_signature) is None
    ):
        return {}
    context_path = batch_directory(root, batch_id) / f"post-{post_id}.json"
    latest_path = root / "backups" / str(post_id) / "prepared.json"
    try:
        context_path.stat()
    except FileNotFoundError:
        return {}
    try:
        with _acquire_post_lock(root, config, post_id) as lock:
            try:
                context = json.loads(context_path.read_text(encoding="utf-8"))
                latest = json.loads(latest_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return {}
            if not isinstance(context, dict) or not isinstance(latest, dict):
                raise WorkflowError(f"invalid batch context for layout refusal on post {post_id}")
            if (context.get("post_id") != post_id or latest.get("post_id") != post_id
                    or latest.get("queue_batch_id") != batch_id):
                return {"stale": True}
            current = client.get_post(post_id)
            if not isinstance(current, dict) or current.get("id") != post_id:
                raise WordPressError(f"WordPress returned invalid details for post {post_id}",
                                     error_code="wordpress_integrity")
            eligibility = resolve_post_eligibility(current, root)
            signature = _post_write_guard_signature(current)
            if (
                current.get("status") != "pending" or not eligibility.eligible_for_v1
                or eligibility.is_v2 or not current.get("modified_gmt")
                or context.get("queue_source_signature") != signature
            ):
                return {"stale": True}
            load_epoch_protection(root).assert_writable(post_id, effect="v1_queue_deferral")
            lock.assert_owned()
            try:
                row = v1_deferral(root, current, digest=lambda _post: signature) or record_v1_deferral(
                    root, current, batch_id=batch_id, signature=signature,
                    reason_code=error["error_code"], delay_minutes=min(30, config.rework_cooldown_minutes),
                    structure_signature=layout_signature,
                )
            except V1DeferralCorruptError:
                return {"deferral_error_code": "invalid_v1_deferral"}
            return {"not_before": row["not_before"], "deferral_reason": row["reason_code"]}
    except PostLockContention:
        return {"deferral_error_code": "post_lock_blocked"}


def _prepared_headline_signature(root: Path, batch_id: str, post_id: int, editorial: dict[str, Any]) -> str | None:
    """Do not let an unbound title proposal write over a WordPress title."""
    proposed = editorial.get("title")
    if not isinstance(proposed, str) or not sanitize_title(proposed):
        return None
    source = batch_directory(root, batch_id) / f"post-{post_id}.json"
    try:
        context = json.loads(source.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(context, dict) or context.get("post_id") != post_id or context.get("batch_id") != batch_id:
        return None
    if (context.get("state") == "partial" or context.get("partial_resume")
            or (context.get("v1_media_progress") or {}).get("resume_draft")
            or sanitize_title(proposed) == sanitize_title(context.get("title"))):
        return None
    signature = context.get("queue_source_signature")
    return signature if isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{64}", signature) else None


def _apply_editorial_batch(
    client: WordPressClient,
    config: Any,
    root: Path,
    batch: dict[str, Any],
    *,
    dry_run: bool = False,
    compact: bool = True,
    cycle_invocation: str | None = None,
    apply_deadline: float | None = None,
    receipt_apply_timings: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Apply a validated batch one post at a time.

    This is intentionally not a multi-post transaction.  Each item keeps the
    existing snapshot, lock, checklist, state and manifest guarantees.  A
    session budget stops the batch before the next untouched post; an already
    touched post remains eligible for rework, matching the single-post apply.
    """
    from . import session_budget
    from .eligibility import resolve_post_eligibility
    from .retry_policy import (
        V1DeferralStorageError, editorial_backoff_status, record_v1_deferral, v1_deferral,
    )

    apply_dry_run = dry_run or config.dry_run
    batch_id = str(batch["batch_id"])
    if not apply_dry_run:
        unresolved = []
        for item in batch["items"]:
            post_id = int(item["post_id"])
            for attempt in batch_directory(root, batch_id).glob(f"apply-{post_id}-*.json"):
                try:
                    saved = json.loads(attempt.read_text(encoding="utf-8"))
                    interrupted_attempt = (
                        saved.get("post_id") == post_id and saved.get("batch_id") == batch_id
                        and saved.get("status") == "in_progress" and saved.get("deadline_interrupted") is True
                    )
                except (OSError, ValueError, AttributeError):
                    continue  # Not positive evidence of a supervisor-observed deadline.
                if interrupted_attempt:
                    unresolved.append(post_id)
                    break
        if unresolved:
            return {
                "status": "blocked", "batch_id": batch_id, "posts": [],
                "stopped": "apply_batch_requires_reconciliation",
                "remaining_post_ids": [int(item["post_id"]) for item in batch["items"]],
                "unresolved_post_ids": unresolved,
            }
    lock_skips = session_budget.skipped_locked_posts(root, config)
    epoch = load_epoch_protection(root)
    outcomes: list[dict[str, Any]] = []
    stopped = ""
    remaining: list[int] = []
    previous_batch = os.environ.get("UNICORNIO_BATCH_ID")
    previous_stage = os.environ.get("UNICORNIO_BATCH_STAGE")
    os.environ["UNICORNIO_BATCH_ID"] = batch_id
    os.environ["UNICORNIO_BATCH_STAGE"] = "apply"
    try:
        for index, item in enumerate(batch["items"]):
            post_id = int(item["post_id"])
            if apply_deadline is not None:
                budget = ApplyBudget(apply_deadline, config.http_timeout, index + 1 < len(batch["items"]))
                try:
                    budget.require("start_post", requests=2)
                except ApplyDeferred:
                    stopped = "deadline_reached"
                    remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                    break
            else:
                budget = None
            if epoch.is_protected(post_id):
                outcomes.append({
                    "post_id": post_id, "status": "quarantined", "error_code": "epoch_protected_transaction",
                    "wordpress_changed": False,
                })
                continue
            if post_id in lock_skips:
                outcomes.append({
                    "post_id": post_id, "status": "lock_blocked", "error_code": "post_lock_blocked",
                    "wordpress_changed": False, "session_skipped": True,
                })
                continue
            from .pipeline_v2.quarantine import (
                PostQuarantinedError,
                QuarantinePolicyError,
                assert_post_not_quarantined,
            )

            try:
                assert_post_not_quarantined(root, post_id, operation="apply_batch")
            except (PostQuarantinedError, QuarantinePolicyError) as exc:
                outcomes.append({
                    "post_id": post_id,
                    "status": "quarantined",
                    "wordpress_changed": False,
                    "error": str(exc)[:240],
                })
                continue
            if str(item.get("status") or "ok") == "needs_retry":
                retry_mode = str(item.get("retry_mode") or "")
                try:
                    with _acquire_post_lock(root, config, post_id) as retry_lock:
                        current = client.get_post(post_id)
                        if not apply_dry_run and (not isinstance(current, dict) or current.get("id") != post_id):
                            raise WordPressError(
                                f"WordPress returned invalid details for post {post_id}",
                                error_code="wordpress_integrity",
                            )
                        current_state = read_state(current)
                        if retry_mode == "uncertain_second_pass" and not uncertain_second_pass_eligible(current):
                            outcomes.append({
                                "post_id": post_id,
                                "status": "noop",
                                "state": current_state.get("state"),
                                "wordpress_changed": False,
                                "stale": True,
                                "idempotent": True,
                            })
                            continue
                        if (
                            current_state.get("state") == "uncertain"
                            and current_state.get("attempts", 0) >= 1
                            and retry_mode in {"uncertain_second_pass", ""}
                        ):
                            projection = session_budget.status(root, config)
                            owner_id = session_budget.current_owner_id()
                            allowed, projection = session_budget.reserve_touch(
                                root, post_id, config, owner_id=owner_id
                            )
                            if not allowed:
                                stopped = projection.get("error_code") or session_budget.stop_reason(root, config) or (
                                    "teto de posts tocados por sessao atingido "
                                    f"({projection['posts_touched_count']}/{projection['max_posts_touched']})"
                                )
                                remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                                break
                            work_started = False

                            def on_uncertain_work_started() -> None:
                                nonlocal work_started
                                retry_lock.assert_owned()
                                committed, _ = session_budget.commit_touch(
                                    root, post_id, config, owner_id=owner_id
                                )
                                if not committed:
                                    raise session_budget.SessionBudgetError(
                                        "session budget reservation could not be committed by its owner"
                                    )
                                work_started = True

                            try:
                                escalated = mark_uncertain(
                                    client,
                                    config,
                                    root,
                                    post_id,
                                    str(item.get("reason") or "segunda passagem editorial sem resultado")[:240],
                                    on_work_started=on_uncertain_work_started,
                                    lock_handle=retry_lock,
                                )
                                escalated["status"] = "awaiting_human"
                                escalated["action"] = "decisão humana necessária após segunda passagem"
                                if compact:
                                    escalated = {
                                        "post_id": escalated.get("post_id"),
                                        "status": "awaiting_human",
                                        "state": escalated.get("state"),
                                        "attempts": escalated.get("attempts"),
                                        "wordpress_changed": bool(escalated.get("wordpress_changed")),
                                        "action": escalated.get("action"),
                                    }
                                outcomes.append(escalated)
                            except session_budget.SessionBudgetError as exc:
                                outcomes.append({
                                    "post_id": post_id,
                                    "status": "budget_blocked",
                                    "wordpress_changed": False,
                                    "error_code": exc.error_code,
                                    "error": str(exc)[:240],
                                })
                                stopped = exc.error_code
                                remaining = [
                                    int(row["post_id"])
                                    for row in batch["items"][index if not work_started else index + 1:]
                                ]
                                break
                            except Exception as exc:  # noqa: BLE001 - isolate one post
                                if is_post_lock_blocked(exc):
                                    outcomes.append({
                                        "post_id": post_id,
                                        "status": "lock_blocked",
                                        "error_code": "post_lock_blocked",
                                        "wordpress_changed": False,
                                        "error": str(exc)[:240],
                                    })
                                else:
                                    outcomes.append({"post_id": post_id, "status": "error", "wordpress_changed": False, "error": str(exc)[:240]})
                            finally:
                                if not work_started:
                                    session_budget.release_reservation(
                                        root, post_id, config, owner_id=owner_id
                                    )
                            if stopped:
                                break
                        else:
                            outcome = {
                                "post_id": post_id, "status": "needs_retry", "wordpress_changed": False,
                                "reason": str(item.get("reason") or "editorial batch marcou retry")[:240],
                            }
                            if not apply_dry_run:
                                eligibility = resolve_post_eligibility(current, root)
                                if current.get("status") != "pending" or not eligibility.eligible_for_v1:
                                    outcomes.append({
                                        "post_id": post_id,
                                        "status": "noop" if not eligibility.is_v2 and eligibility.state == "ready" else "preflight_blocked",
                                        "state": eligibility.state, "wordpress_changed": False,
                                    })
                                    continue
                                load_epoch_protection(root).assert_writable(post_id, effect="v1_queue_deferral")
                                global_backoff = editorial_backoff_status(root)
                                verified_global_backoff = (
                                    global_backoff.get("active") and global_backoff.get("batch_id") == batch_id
                                )
                                if not verified_global_backoff:
                                    try:
                                        latest_path = root / "backups" / str(post_id) / "prepared.json"
                                        latest = json.loads(latest_path.read_text(encoding="utf-8"))
                                        source_path = batch_directory(root, batch_id) / f"post-{post_id}.json"
                                        source = json.loads(source_path.read_text(encoding="utf-8"))
                                    except FileNotFoundError:
                                        latest, source = {}, {}
                                    signature = _post_write_guard_signature(current)
                                    if (
                                        latest.get("queue_batch_id") == batch_id
                                        and current.get("modified_gmt")
                                        and source.get("queue_source_signature") == signature
                                    ):
                                        retry_lock.assert_owned()
                                        operational = item.get("failure_class") in {"timeout", "transport_error", "api_http_error"}
                                        reason_code = "editorial_provider_retry" if operational else "editorial_needs_retry"
                                        if item.get("failure_class") == "editorial_text_preflight" and item.get("error_code"):
                                            reason_code = item["error_code"]
                                        if (
                                            item.get("failure_class") == "duplicate_coverage_review"
                                            and eligibility.state == "new" and eligibility.attempts == 0
                                        ):
                                            published_id = duplicate_coverage_id(outcome["reason"], source, post_id)
                                            if published_id is not None:
                                                reason_code = "duplicate_coverage_review"
                                                outcome["related_published_id"] = published_id
                                        row = v1_deferral(root, current, digest=lambda _post: signature) or record_v1_deferral(
                                            root, current, batch_id=batch_id, signature=signature,
                                            reason_code=reason_code,
                                            delay_minutes=(120 if operational else config.rework_cooldown_minutes),
                                        )
                                        outcome.update(
                                            not_before=row["not_before"], error_code=row["reason_code"],
                                            action=("revise a pauta comparando com o post publicado"
                                                    if row["reason_code"] == "duplicate_coverage_review"
                                                    else "aguarde o adiamento antes de selecionar novamente"),
                                        )
                                    else:
                                        outcome.update(stale=True, action="prepare o post na revisão atual")
                                else:
                                    outcome["action"] = "respeite o cooldown global do provedor editorial"
                            outcomes.append(outcome)
                except (session_budget.SessionBudgetError, V1DeferralStorageError):
                    raise
                except WordPressError as exc:
                    if wordpress_read_stops_batch(client, exc):
                        stopped = exc.error_code or "wordpress_retry_preflight_failed"
                        remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                        break
                    outcomes.append({
                        "post_id": post_id, "status": "preflight_error", "wordpress_changed": False,
                        "error_code": exc.error_code, "error": str(exc)[:240],
                    })
                except Exception as exc:  # noqa: BLE001 - isolate one post
                    if is_post_lock_blocked(exc):
                        if isinstance(exc, PostLockContention) and not apply_dry_run:
                            session_budget.skip_locked_post(root, config, post_id)
                            lock_skips.add(post_id)
                        outcomes.append({
                            "post_id": post_id,
                            "status": "lock_blocked",
                            "error_code": "post_lock_blocked",
                            "wordpress_changed": False,
                            "error": str(exc)[:240],
                        })
                    else:
                        outcomes.append({
                            "post_id": post_id,
                            "status": "error",
                            "wordpress_changed": False,
                            "error": str(exc)[:240],
                        })
                if stopped:
                    break
                continue
            # Retry do mesmo batch é idempotente: um item que já terminou READY
            # não deve ser reaplicado só porque o parceiro do batch falhou.
            if not dry_run:
                prior_path = root / "backups" / str(post_id) / "apply.latest.json"
                try:
                    prior = json.loads(prior_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    prior = {}
                if (
                    isinstance(prior, dict)
                    and prior.get("batch_id") == batch_id
                    and prior.get("status") == "ready"
                ):
                    outcomes.append({
                        "post_id": post_id,
                        "status": "noop",
                        "state": "ready",
                        "wordpress_changed": False,
                        "idempotent": True,
                    })
                    continue
            if defaults_error := item.get("defaults_error"):
                outcomes.append({
                    "post_id": post_id, "status": "preflight_error",
                    "wordpress_changed": False, **defaults_error,
                })
                continue
            media_assembly_error = item.get("media_assembly_error")
            if media_assembly_error:
                # Only the bounded local deferral may take the established lock.
                deferred = {}
                if not apply_dry_run:
                    try:
                        deferred = _defer_v1_layout_failure(
                            client, config, root, batch_id, post_id, media_assembly_error,
                        )
                    except WordPressError as exc:
                        if wordpress_read_stops_batch(client, exc):
                            stopped = exc.error_code or "wordpress_preflight_failed"
                            remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                            break
                        deferred = {"deferral_error_code": exc.error_code or "wordpress_post_read_failed"}
                outcomes.append({
                    "post_id": post_id,
                    "status": "preflight_blocked",
                    "wordpress_changed": False,
                    "error_code": media_assembly_error["error_code"],
                    "reason": media_assembly_error["reason"],
                    **deferred,
                    **({
                        "action_code": "verify_partial_resume",
                        "action": "verifique o rascunho e os anexos retidos; não recrie nem apague automaticamente",
                        **({"action_code": "manual_review_required", "retryable": False,
                            "action": "revise o texto e o vínculo do checkpoint sem recriar ou apagar os anexos"}
                           if media_assembly_error["error_code"] == "partial_resume_text_review_required" else {}),
                    } if media_assembly_error["error_code"].startswith(("partial_", "retained_media_")) else {
                        "action_code": "editorial_restructure_required",
                        "action": "revise a estrutura editorial deste post sem reduzir a cota ou o espaçamento",
                    }),
                })
                continue
            try:
                admissible, preflight_reason = preflight_apply_candidate(
                    client, config, post_id, item["editorial"], root
                )
            except WordPressError as exc:
                if wordpress_read_stops_batch(client, exc):
                    stopped = exc.error_code or "wordpress_preflight_failed"
                    remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                    break
                outcomes.append({
                    "post_id": post_id, "status": "preflight_error", "wordpress_changed": False,
                    "error_code": "post_unavailable" if known_wordpress_entity_missing(exc) else exc.error_code,
                    "error": str(exc)[:240],
                })
                continue
            if not admissible:
                if preflight_reason == "post is not eligible (v1_ready_not_eligible)":
                    marker = root / "backups" / str(post_id) / "editorial.partial.json"
                    if marker.is_file():
                        try:
                            confirmed = apply_editorial(client, config, root, post_id, item["editorial"])
                        except (V1PartialResumeError, WordPressError, PostLockContention) as exc:
                            outcomes.append({
                                "post_id": post_id, "status": "retry",
                                "error_code": getattr(exc, "error_code", "post_lock_blocked"),
                                "wordpress_changed": False, "reason": str(exc)[:240],
                            })
                            continue
                        outcomes.append(confirmed)
                        continue
                    outcomes.append({
                        "post_id": post_id, "status": "noop", "state": "ready",
                        "wordpress_changed": False, "idempotent": True,
                    })
                    continue
                outcomes.append({
                    "post_id": post_id,
                    "status": "preflight_blocked",
                    "wordpress_changed": False,
                    "reason": preflight_reason,
                    "action": "corrija o payload/status; nenhuma vaga da sessao foi consumida",
                })
                continue
            projection = session_budget.status(root, config)
            already_touched = post_id in projection["posts_touched"]
            reason = session_budget.stop_reason(root, config)
            owner_id = session_budget.current_owner_id()
            if dry_run:
                allowed, projection = session_budget.touch_allowed(root, post_id, config)
                no_slot = not allowed
            elif reason and not already_touched:
                allowed, projection, no_slot = False, projection, True
            else:
                allowed, projection = session_budget.reserve_touch(
                    root, post_id, config, owner_id=owner_id
                )
                no_slot = not allowed
            if not dry_run and no_slot:
                stopped = projection.get("error_code") or reason or (
                    "teto de posts tocados por sessao atingido "
                    f"({projection['posts_touched_count']}/{projection['max_posts_touched']})"
                )
                remaining = [int(row["post_id"]) for row in batch["items"][index:]]
                break

            work_started = False
            attempt_started_at = time.monotonic()
            attempt_path = None

            def on_work_started() -> None:
                nonlocal work_started, attempt_path
                if dry_run:
                    return
                committed, _ = session_budget.commit_touch(
                    root, post_id, config, owner_id=owner_id
                )
                if not committed:
                    raise session_budget.SessionBudgetError(
                        "session budget reservation could not be committed by its owner"
                    )
                work_started = True
                # Keep each attempt separate from apply.latest.json: killing
                # the process must not leave an earlier success as its receipt.
                from uuid import uuid4

                attempt_path = batch_directory(root, batch_id) / f"apply-{post_id}-{uuid4().hex}.json"
                _write_audit(attempt_path, {
                    "batch_id": batch_id, "post_id": post_id, "status": "in_progress",
                    "effects_unknown": True, "started_at_unix": time.time(),
                    **({"cycle_invocation_id": cycle_invocation} if cycle_invocation else {}),
                })

            result = None
            try:
                headline_signature = _prepared_headline_signature(root, batch_id, post_id, item["editorial"])
                budget_token = current_apply_budget.set(budget)
                try:
                    result = apply_editorial(
                        client,
                        config,
                        root,
                        post_id,
                        item["editorial"],
                        media_fallback_candidates=item.get("media_fallback_candidates"),
                        **({"post_validation_media_query": item["post_validation_media_query"]}
                           if item.get("post_validation_media_query") else {}),
                        on_work_started=on_work_started if not dry_run else None,
                        **({"headline_source_signature": headline_signature} if headline_signature else {}),
                        **(
                            {"media_layout_source_signature": item["media_layout_source_signature"]}
                            if item.get("media_layout_source_signature") else {}
                        ),
                        **(
                            {"cover_repair_source_signature": item["cover_repair_source_signature"]}
                            if item.get("cover_repair_source_signature") else {}
                        ),
                    )
                finally:
                    current_apply_budget.reset(budget_token)
                audit = root / "backups" / str(post_id) / "apply.latest.json"
                _write_audit(audit, {
                    **result, "batch_id": batch_id,
                    **({"attempt_receipt": attempt_path.stem} if attempt_path else {}),
                })
                if attempt_path is not None:
                    _write_audit(attempt_path, {
                        "batch_id": batch_id, "post_id": post_id, "status": "returned",
                        **({"cycle_invocation_id": cycle_invocation} if cycle_invocation else {}),
                        "result_status": result.get("status"),
                        "wordpress_changed": result.get("wordpress_changed"),
                        "effects": result.get("effects"),
                        "effects_unknown": (
                            True if result.get("error_code") == "retained_media_upload_uncertain"
                            else (result.get("effects") or {}).get("effects_unknown")
                        ),
                        "duration_ms": round((time.monotonic() - attempt_started_at) * 1000),
                    })
                if not result.get("dry_run") and result.get("status") == "ready":
                    session_budget.record_ready(root, config)
                outcomes.append(_compact_apply(result) if compact else result)
            except session_budget.SessionBudgetError as exc:
                if isinstance(result, dict):
                    outcome = _compact_apply(result) if compact else dict(result)
                    outcome["session_budget_error"] = exc.error_code
                    outcomes.append(outcome)
                else:
                    outcomes.append({
                        "post_id": post_id,
                        "status": "budget_blocked",
                        "wordpress_changed": False,
                        "error_code": exc.error_code,
                        "error": str(exc)[:240],
                    })
                stopped = exc.error_code
                remaining = [int(row["post_id"]) for row in batch["items"][index + 1:]]
                break
            except ApplyDeferred as exc:
                # Only raised before a new phase. Media uploads that already
                # completed keep their existing per-attachment checkpoints.
                outcome = {
                    "post_id": post_id, "status": "deferred",
                    "error_code": "apply_time_deferred", "phase": exc.phase,
                    "retryable": True, "wordpress_changed": None if work_started else False,
                }
                if attempt_path is not None:
                    _write_audit(attempt_path, {
                        **outcome, "batch_id": batch_id, "status": "returned",
                        "result_status": "deferred", "cycle_invocation_id": cycle_invocation,
                        "duration_ms": round((time.monotonic() - attempt_started_at) * 1000),
                    })
                _write_audit(root / "backups" / str(post_id) / "apply.latest.json", {
                    **outcome, "batch_id": batch_id,
                })
                outcomes.append(outcome)
            except V1PartialResumeError as exc:
                outcomes.append({
                    "post_id": post_id, "status": "preflight_blocked",
                    "wordpress_changed": None if exc.error_code in {
                        "ready_readback_mismatch", "retained_media_upload_uncertain",
                    } else False,
                    "error_code": exc.error_code, "reason": str(exc),
                    "action_code": "verify_partial_resume",
                })
            except Exception as exc:  # noqa: BLE001 - isolate one post
                if is_post_lock_blocked(exc):
                    if work_started:
                        stopped = "post_lock_integrity_unverified"
                        outcomes.append({
                            "post_id": post_id, "status": "integrity_blocked",
                            "error_code": stopped, "wordpress_changed": None,
                            "error": str(exc)[:240],
                        })
                        remaining = [int(row["post_id"]) for row in batch["items"][index + 1:]]
                        break
                    if isinstance(exc, PostLockContention) and not apply_dry_run:
                        session_budget.skip_locked_post(root, config, post_id)
                        lock_skips.add(post_id)
                    outcomes.append(
                        {
                            "post_id": post_id,
                            "status": "lock_blocked",
                            "error_code": "post_lock_blocked",
                            "wordpress_changed": False,
                            "error": str(exc)[:240],
                        }
                    )
                else:
                    outcomes.append(
                        {
                            "post_id": post_id,
                            "status": "error",
                            "wordpress_changed": None if work_started else False,
                            **({"effects_unknown": True} if work_started else {}),
                            "error": str(exc)[:240],
                        }
                    )
            finally:
                if receipt_apply_timings is not None:
                    receipt_apply_timings[post_id] = round((time.monotonic() - attempt_started_at) * 1000)
                if not dry_run and not work_started:
                    session_budget.release_reservation(
                        root, post_id, config, owner_id=owner_id
                    )
    finally:
        if previous_batch is None:
            os.environ.pop("UNICORNIO_BATCH_ID", None)
        else:
            os.environ["UNICORNIO_BATCH_ID"] = previous_batch
        if previous_stage is None:
            os.environ.pop("UNICORNIO_BATCH_STAGE", None)
        else:
            os.environ["UNICORNIO_BATCH_STAGE"] = previous_stage

    summary = {
        "schema_version": batch["schema_version"],
        "batch_id": batch_id,
        "count": len(batch["items"]),
        "processed": len(outcomes),
        "ready": sum(1 for item in outcomes if item.get("status") == "ready"),
        "lock_blocked": sum(1 for item in outcomes if item.get("status") == "lock_blocked"),
        "partial": sum(1 for item in outcomes if item.get("status") == "partial"),
        "noop": sum(1 for item in outcomes if item.get("status") == "noop"),
        "preflight_blocked": sum(1 for item in outcomes if item.get("status") == "preflight_blocked"),
        "preflight_errors": sum(1 for item in outcomes if item.get("status") == "preflight_error"),
        "needs_retry": sum(1 for item in outcomes if item.get("status") == "needs_retry"),
        "needs_rework": sum(
            1 for item in outcomes if item.get("status") == "needs_rework"
        ),
        "errors": sum(item.get("status") in {"error", "integrity_blocked"} for item in outcomes),
        "integrity_blocked": sum(item.get("status") == "integrity_blocked" for item in outcomes),
        "quarantined": sum(1 for item in outcomes if item.get("status") == "quarantined"),
        "stopped": stopped,
        "remaining_post_ids": remaining,
        "posts": outcomes,
        "session": session_budget.status(root, config),
    }
    _write_audit(
        root / "work" / "batches" / batch_id / "apply.manifest.json", summary
    )
    return summary


def _safe_provider_stage_details(report: dict[str, Any]) -> dict[str, Any]:
    """Allow-list bounded DDGS stage telemetry; never copy URLs or bodies."""
    empty = {
        "failure_stage": "",
        "outcome": "",
        "results_verified": False,
        "request_observations": [],
    }
    if report.get("backend") != "duckduckgo":
        return empty
    stages = {"vqd_bootstrap", "image_search"}
    outcomes = {
        "not_started", "budget_exhausted", "provider_unavailable",
        "results_found", "verified_no_results",
    }
    failure_stage = str(report.get("failure_stage") or "")
    outcome = str(report.get("outcome") or "")
    observations = []
    raw_observations = report.get("request_observations")
    if isinstance(raw_observations, (list, tuple)):
        for row in raw_observations[:2]:
            if not isinstance(row, dict) or row.get("stage") not in stages:
                continue
            try:
                status = max(0, min(599, int(row.get("http_status") or 0)))
            except (TypeError, ValueError, OverflowError):
                status = 0
            observation = {"stage": row["stage"], "http_status": status}
            content_type = str(row.get("content_type") or "").split(";", 1)[0].lower()
            if re.fullmatch(r"[a-z0-9.+-]{1,40}/[a-z0-9.+-]{1,40}", content_type):
                observation["content_type"] = content_type
            try:
                body_bytes = max(0, min(10_000_000, int(row.get("body_bytes"))))
            except (TypeError, ValueError, OverflowError):
                body_bytes = None
            if body_bytes is not None:
                observation["body_bytes"] = body_bytes
            if isinstance(row.get("challenge_marker_present"), bool):
                observation["challenge_marker_present"] = row["challenge_marker_present"]
            observations.append(observation)
    cooldown_reason = str(report.get("cooldown_reason") or "")
    if cooldown_reason != "bot_challenge_suspected":
        cooldown_reason = ""
    skip_reason = str(report.get("skip_reason") or "")
    if skip_reason not in {"cooldown", "attempt_in_progress", "state_unavailable"}:
        skip_reason = ""

    def _bounded_seconds(key: str) -> int:
        try:
            return max(0, min(86400, int(report.get(key) or 0)))
        except (TypeError, ValueError, OverflowError):
            return 0
    return {
        "failure_stage": failure_stage if failure_stage in stages else "",
        "outcome": outcome if outcome in outcomes else "",
        "results_verified": bool(report.get("results_verified")),
        "request_observations": observations,
        "cooldown_reason": cooldown_reason,
        "cooldown_seconds": _bounded_seconds("cooldown_seconds"),
        "cooldown_remaining_seconds": _bounded_seconds("cooldown_remaining_seconds"),
        "skip_reason": skip_reason,
        "recovery_probe_remaining_seconds": max(
            0, min(900, _bounded_seconds("recovery_probe_remaining_seconds"))
        ),
    }


def _emit_engine_health(
    root: str | Path,
    reports: dict[str, dict[str, Any]] | None,
    *,
    query: str = "",
) -> None:
    """Telemetria POR ENGINE tentada: status, bytes, objetos parseados e motivo.

    Antes só existia evento para a engine que ENTREGAVA candidato: uma engine que
    parou de funcionar (Google devolvendo a página "ative o JavaScript") sumia da
    telemetria sem deixar rastro — foi assim que o Google ficou meses fora do ar
    contado como "rate-limit". O evento é separado do funil
    (``media_engine_yield``) para não inflar ``discovered`` do agregador.
    """
    if not reports:
        return
    from .observability import append_telemetry

    try:
        for engine, relatorio in reports.items():
            if not isinstance(relatorio, dict):
                continue
            stage_details = _safe_provider_stage_details(relatorio)
            append_telemetry(
                root, "media_engine_health",
                engine=str(engine),
                query=str(query or "")[:200],
                http_status=int(relatorio.get("http_status") or 0),
                html_bytes=int(relatorio.get("html_bytes") or 0),
                objects_parsed=int(relatorio.get("objects_parsed") or 0),
                candidates=int(relatorio.get("candidates") or 0),
                pair_unresolved=int(relatorio.get("pair_unresolved") or 0),
                failure_kind=str(relatorio.get("failure_kind") or ""),
                **stage_details,
                final_domain=diagnostic_url_domain(relatorio.get("final_url")),
                consent_detected=bool(relatorio.get("consent_detected")),
                consent_handled=bool(relatorio.get("consent_handled")),
                captcha_detected=bool(relatorio.get("captcha_detected")),
                unusual_traffic_detected=bool(relatorio.get("unusual_traffic_detected")),
                parser_version=int(relatorio.get("parser_version") or 0),
            )
    except Exception:  # noqa: BLE001 - telemetria nunca quebra a busca
        pass


def _v1_previous_rejected_urls(root: Path, item: dict[str, Any], config: Any) -> set[str]:
    """Bounded, advisory exclusions from the last real apply, for the same target."""
    from .media.vision_cache import vision_model_identity

    post_id = int(item["post_id"])
    audit = root / "backups" / str(post_id) / "apply.latest.json"
    try:
        stat = audit.stat()
        if not 0 <= time.time() - stat.st_mtime <= 6 * 3600 or stat.st_size > 2_000_000:
            return set()
        previous = json.loads(audit.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return set()
    if not isinstance(previous, dict) or previous.get("post_id") != post_id or previous.get("dry_run"):
        return set()
    model_identity = vision_model_identity(
        str(getattr(config, "vision_base_url", "")), str(getattr(config, "vision_model", ""))
    )
    subject = str(item["subject"]).strip().casefold()
    target_id = str(item.get("recovery_target_id") or "")
    results = previous.get("media_plan_results")
    if not isinstance(results, list):
        return set()
    hashes: set[str] = set()
    for result in results[:20]:
        if not isinstance(result, dict) or result.get("reason_code") != "subject_mismatch":
            continue
        evidence = result.get("vision_evidence")
        if (
            not isinstance(evidence, dict) or evidence.get("verdict") != "reject"
            or str(evidence.get("subject") or "").strip().casefold() != subject
            or evidence.get("image_role") != "inline"
            or evidence.get("model_identity") != model_identity
            or str(result.get("target_id") or "") != target_id
        ):
            continue
        value = str(result.get("candidate_url_sha256") or "")
        if re.fullmatch(r"[0-9a-f]{64}", value):
            hashes.add(value)
    return hashes


def _resolve_media_batch(
    client: WordPressClient,
    config: Any,
    root: Path,
    batch: dict[str, Any],
    *,
    full: bool = False,
    allow_reuse: bool = True,
    excluded_urls: dict[int, set[str]] | None = None,
    excluded_source_page_urls: dict[int, set[str]] | None = None,
    excluded_fingerprints: dict[int, set[str]] | None = None,
    excluded_url_hashes: dict[int, set[str]] | None = None,
    excluded_source_page_url_hashes: dict[int, set[str]] | None = None,
    attempt_id: str = "",
    v1_visual_fallback: bool = False,
    v1_recovery_deadline: float | None = None,
    persist_artifacts: bool = True,
) -> dict[str, Any]:
    """Resolve media for all posts without another Hermes/LLM turn.

    Search discovery is parallelized by ``search_web_images_batch``. The
    expensive/safety-sensitive enrichment remains deterministic and isolated
    per post: source-page proof, relevance, pHash and local-library reuse.
    The result is a media plan input for the editorial batch; it never uploads
    or mutates WordPress.
    """
    from .media.search import (
        FAILURE_KINDS_TRANSITORIOS,
        http_request_count,
        reset_http_request_count,
        search_web_images_batch,
        search_engine_strategy,
        summarize_engine_reports,
    )
    from .observability import append_telemetry
    from .media.diagnostics import (
        measure_media_capacity,
        sanitize_candidate_diagnostic,
        summarize_candidate_diagnostics,
    )

    posts = batch["posts"]
    from .pipeline_v2.quarantine import assert_post_not_quarantined

    for item in posts:
        assert_post_not_quarantined(
            root, int(item["post_id"]), operation="media_resolve_batch"
        )
    excluded_urls = excluded_urls or {}
    excluded_source_page_urls = excluded_source_page_urls or {}
    excluded_fingerprints = excluded_fingerprints or {}
    excluded_url_hashes = excluded_url_hashes or {}
    excluded_source_page_url_hashes = excluded_source_page_url_hashes or {}
    media_source_policy = str(getattr(config, "media_source_policy", "strict"))
    recovery_enabled = v1_visual_fallback and media_source_policy == "credit_only"
    attempt_id = attempt_id or (str(batch["batch_id"]) if recovery_enabled else "")
    if recovery_enabled:
        excluded_url_hashes = {
            **excluded_url_hashes,
            **{
                int(row["post_id"]): (
                    excluded_url_hashes.get(int(row["post_id"]), set())
                    | _v1_previous_rejected_urls(root, row, config)
                )
                for row in posts
                if row.get("role") != "featured" and row.get("featured_required") is not True
            },
        }
    reuse_by_post: dict[int, list[dict]] = {}
    pending_reuse_by_post: dict[int, list[dict]] = {}
    needed_web_by_post: dict[int, int] = {}
    candidate_capacity_by_post: dict[int, int] = {}
    searchable = []
    for item in posts:
        post_id = int(item["post_id"])
        reuse_options = {"visual_before_relevance": True} if (
            v1_visual_fallback and media_source_policy == "credit_only"
        ) else {}
        reuse = _reuse_from_library(
            client, root, str(item["subject"]), limit=int(item["needed"]), **reuse_options,
        ) if allow_reuse else []
        blocked_urls = excluded_urls.get(post_id, set()) | set(item.get("excluded_direct_image_urls") or [])
        blocked_source_page_urls = excluded_source_page_urls.get(post_id, set())
        blocked_fingerprints = excluded_fingerprints.get(post_id, set())
        blocked_url_hashes = excluded_url_hashes.get(post_id, set())
        blocked_source_page_url_hashes = excluded_source_page_url_hashes.get(post_id, set())
        existing_urls = set(item.get("existing_media_urls") or [])
        existing_fingerprints = set((item.get("existing_media_phashes") or {}).values())
        reuse = [
            asset for asset in reuse
            if asset.get("media_id") not in (item.get("existing_media_ids") or ())
            and str(asset.get("url") or asset.get("media_url") or "") not in blocked_urls
            and str(asset.get("source") or asset.get("source_page_url") or "") not in blocked_source_page_urls
            and hashlib.sha256(str(asset.get("url") or asset.get("media_url") or "").encode("utf-8")).hexdigest() not in blocked_url_hashes
            and hashlib.sha256(str(asset.get("source") or asset.get("source_page_url") or "").encode("utf-8")).hexdigest() not in blocked_source_page_url_hashes
            and str(asset.get("url") or asset.get("media_url") or "") not in existing_urls
            and not blocked_fingerprints.intersection({str(asset.get("phash") or ""), str(asset.get("sha256") or "")})
            and not existing_fingerprints.intersection({str(asset.get("phash") or ""), str(asset.get("sha256") or "")})
        ]
        # A historical library match is not current-use authorization. Re-run
        # source membership, subject relevance and duplicate checks before it
        # can consume capacity or suppress external discovery.
        reuse_candidates = [
            {
                **asset,
                "candidate_id": f"library-{asset.get('media_id') or index}",
                "direct_image_url": str(asset.get("url") or ""),
                "source_page_url": str(asset.get("source") or ""),
                "media_library_id": asset.get("media_id"),
                "usable": True,
                "engine": "library_reuse",
                "query": str(item["query"] or item["subject"]),
            }
            for index, asset in enumerate(reuse)
        ]
        reuse_accepted, _reuse_rejected, _reuse_deferred = _enriquecer_candidatos(
            reuse_candidates,
            subject=str(item["subject"]),
            termo=str(item["query"] or item["subject"]),
            verify=True,
            root=root,
            capacity=int(item["needed"]),
            existing_media_urls=item.get("existing_media_urls") or [],
            existing_media_phashes=item.get("existing_media_phashes") or {},
            excluded_urls=blocked_urls,
            excluded_source_page_urls=blocked_source_page_urls,
            excluded_fingerprints=blocked_fingerprints,
            excluded_url_hashes=blocked_url_hashes,
            excluded_source_page_url_hashes=blocked_source_page_url_hashes,
            emit_terminal=False,
            url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
            attempt_id=attempt_id,
            role=str(item.get("role") or ""),
            media_source_policy=media_source_policy,
            v1_visual_fallback=v1_visual_fallback,
        )
        pending_by_id = {
            candidate["candidate_id"]: candidate for candidate in reuse_accepted
            if (candidate.get("evidence") or {}).get("verdict") == "vision_pending"
        }
        # Keep the original index-first lookup order. Text score is not a
        # suitable priority for provisionals that have not been seen by Vision.
        pending_reuse_by_post[post_id] = [
            pending_by_id[candidate["candidate_id"]] for candidate in reuse_candidates
            if candidate["candidate_id"] in pending_by_id
        ]
        reuse = [
            candidate for candidate in reuse_accepted
            if candidate.get("valid") is True
            and (candidate.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
        ]
        reuse_by_post[post_id] = reuse
        needed_web_by_post[post_id] = max(0, int(item["needed"]) - len(reuse))
        try:
            requested_reserve = max(0, int(item.get("replacement_reserve") or 0))
        except (TypeError, ValueError, OverflowError):
            requested_reserve = 0
        reserve = min(MEDIA_CANDIDATE_REPLACEMENT_RESERVE, requested_reserve)
        candidate_capacity_by_post[post_id] = (
            needed_web_by_post[post_id] + reserve
            if int(item["needed"]) > 0
            else 0
        )
        if candidate_capacity_by_post[post_id] > 0:
            searchable.append(item)
    queries = [str(item["query"] or item["subject"]) for item in searchable]
    limit = max((
        max(int(item["limit"]), candidate_capacity_by_post[int(item["post_id"])])
        for item in searchable
    ), default=1)
    first = searchable[0] if searchable else posts[0]
    spec_by_query = {str(item["query"] or item["subject"]): item for item in searchable}
    memo_by_query = {query: {} for query in queries}
    accepted_candidates_by_query: dict[str, list[dict[str, Any]]] = {query: [] for query in queries}

    def accept(novos: list[dict], query: str) -> int:
        spec = spec_by_query.get(str(query))
        if not spec:
            return 0
        post_id = int(spec["post_id"])
        blocked_urls = excluded_urls.get(post_id, set()) | set(spec.get("excluded_direct_image_urls") or [])
        blocked_source_page_urls = excluded_source_page_urls.get(post_id, set())
        blocked_fingerprints = excluded_fingerprints.get(post_id, set())
        blocked_url_hashes = excluded_url_hashes.get(post_id, set())
        blocked_source_page_url_hashes = excluded_source_page_url_hashes.get(post_id, set())
        novos = [
            candidate for candidate in novos
            if str(candidate.get("direct_image_url") or "") not in blocked_urls
            and str(candidate.get("source_page_url") or candidate.get("source") or "") not in blocked_source_page_urls
            and hashlib.sha256(str(candidate.get("direct_image_url") or "").encode("utf-8")).hexdigest() not in blocked_url_hashes
            and hashlib.sha256(str(candidate.get("source_page_url") or candidate.get("source") or "").encode("utf-8")).hexdigest() not in blocked_source_page_url_hashes
            and not blocked_fingerprints.intersection({
                str(candidate.get("phash") or ""),
                str(candidate.get("sha256") or ""),
                str(candidate.get("visual_group_id") or ""),
            })
        ]
        aprovados, _rejeitados, _deferidos = _enriquecer_candidatos(
            novos,
            subject=str(spec["subject"]),
            termo=str(spec["query"]),
            verify=True,
            root=root,
            capacity=candidate_capacity_by_post[post_id],
            enriched_cache=memo_by_query[str(query)],
            post_id=post_id,
            existing_media_urls=spec.get("existing_media_urls") or [],
            existing_media_phashes=spec.get("existing_media_phashes") or {},
            excluded_urls=blocked_urls,
            excluded_source_page_urls=blocked_source_page_urls,
            excluded_fingerprints=blocked_fingerprints,
            excluded_url_hashes=blocked_url_hashes,
            excluded_source_page_url_hashes=blocked_source_page_url_hashes,
            emit_terminal=False,
            url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
            attempt_id=attempt_id,
            role=str(spec.get("role") or ""),
            media_source_policy=media_source_policy,
            v1_visual_fallback=v1_visual_fallback,
        )
        accepted = [
            candidate for candidate in aprovados
            if (candidate.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
        ]
        accepted_candidates_by_query[str(query)] = [dict(candidate) for candidate in accepted]
        from .media.visual_hash import canonical_visual_representatives
        return len(canonical_visual_representatives(accepted_candidates_by_query[str(query)]))

    reset_http_request_count()
    search_budget = float(getattr(config, "media_operation_timeout_seconds", 180.0) or 0.0)
    search_deadline = time.monotonic() + search_budget if search_budget > 0 else None
    supplemental_queries = 0
    found = search_web_images_batch(
        queries,
        size=str(first.get("size") or "xga"),
        ratio=str(first.get("ratio") or "w"),
        limit=limit,
        timeout=config.http_timeout,
        engine=str(first.get("engine") or "auto"),
        accept=accept if searchable else None,
        budget_seconds=search_budget,
    )
    by_query = {str(row.get("query")): row.get("candidates") or [] for row in found}
    found_row_by_query = {str(row.get("query")): row for row in found}
    for row in found:
        _emit_engine_health(
            root, row.get("engine_reports") or {}, query=str(row.get("query") or "")
        )
    output: list[dict[str, Any]] = []
    vision_items: list[dict[str, Any]] = []
    total_candidates = 0
    total_rejected = 0
    for item in posts:
        post_id = int(item["post_id"])
        subject = str(item["subject"])
        needed = int(item["needed"])
        reuso = reuse_by_post[post_id]
        needed_web = needed_web_by_post[post_id]
        candidates = list(by_query.get(str(item["query"]), []))
        aprovados, rejeitados, deferidos = _enriquecer_candidatos(
            candidates,
            subject=subject,
            termo=str(item["query"]),
            verify=True,
            root=root,
            capacity=candidate_capacity_by_post[post_id],
            enriched_cache=memo_by_query.get(str(item["query"]), {}),
            post_id=post_id,
            existing_media_urls=item.get("existing_media_urls") or [],
            existing_media_phashes=item.get("existing_media_phashes") or {},
            excluded_urls=excluded_urls.get(post_id, set()) | set(item.get("excluded_direct_image_urls") or []),
            excluded_source_page_urls=excluded_source_page_urls.get(post_id, set()),
            excluded_fingerprints=excluded_fingerprints.get(post_id, set()),
            excluded_url_hashes=excluded_url_hashes.get(post_id, set()),
            excluded_source_page_url_hashes=excluded_source_page_url_hashes.get(post_id, set()),
            url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
            attempt_id=attempt_id,
            role=str(item.get("role") or ""),
            media_source_policy=str(getattr(config, "media_source_policy", "strict")),
            v1_visual_fallback=v1_visual_fallback,
        )
        pending_reuse = pending_reuse_by_post[post_id]
        recovery: dict[str, Any] | None = None
        primary_urls = {
            str(candidate.get("direct_image_url") or candidate.get("url") or "")
            for candidate in [*aprovados, *pending_reuse]
        } - {""}
        missing_candidates = max(0, needed_web - len(primary_urls))
        time_left = search_deadline - time.monotonic() if search_deadline is not None else 0
        if v1_recovery_deadline is not None:
            time_left = min(time_left, v1_recovery_deadline - time.monotonic())
        # The alternative can supply only the unfilled candidate slots. A
        # provisional hit still needs pixel approval; do not launch another
        # query merely to replace provisionals or fill optional reserves.
        if (
            recovery_enabled and missing_candidates and time_left >= 1
            and item.get("role") != "featured" and item.get("featured_required") is not True
        ):
            title = str(item.get("article_title") or "").casefold()
            context = next(
                (term for term in ("gameplay", "trailer", "episódio", "personagem", "anime")
                 if re.search(rf"\b{term}\b", title) and term not in subject.casefold()),
                "",
            )
            query = " ".join(filter(None, (subject.strip()[:180], context, "imagens oficiais")))
            if query.casefold() != str(item["query"]).casefold():
                supplemental_queries += 1
                alternate = search_web_images_batch(
                    [query], size=str(item.get("size") or "xga"), ratio=str(item.get("ratio") or "w"),
                    limit=min(3, missing_candidates), timeout=min(config.http_timeout, time_left),
                    engine=str(item.get("engine") or "auto"), budget_seconds=min(30.0, time_left),
                )
                extra_row = alternate[0] if alternate else {}
                already_examined = {
                    str(candidate.get("direct_image_url") or candidate.get("url") or "")
                    for candidate in [*candidates, *pending_reuse, *reuso]
                } - {""}
                extras = list(extra_row.get("candidates") or [])
                extra_accepted, extra_rejected, extra_deferred = _enriquecer_candidatos(
                    extras, subject=subject, termo=query, verify=True, root=root,
                    capacity=min(3, missing_candidates), post_id=post_id,
                    existing_media_urls=item.get("existing_media_urls") or [],
                    existing_media_phashes=item.get("existing_media_phashes") or {},
                    excluded_urls=(excluded_urls.get(post_id, set())
                                   | set(item.get("excluded_direct_image_urls") or []) | already_examined),
                    excluded_source_page_urls=excluded_source_page_urls.get(post_id, set()),
                    excluded_fingerprints=excluded_fingerprints.get(post_id, set()) | {
                        str(candidate["phash"]) for candidate in aprovados if candidate.get("phash")
                    },
                    excluded_url_hashes=excluded_url_hashes.get(post_id, set()),
                    excluded_source_page_url_hashes=excluded_source_page_url_hashes.get(post_id, set()),
                    url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
                    attempt_id=attempt_id, role=str(item.get("role") or ""),
                    media_source_policy=media_source_policy, v1_visual_fallback=True,
                )
                aprovados.extend(extra_accepted)
                rejeitados.extend(extra_rejected)
                deferidos.extend(extra_deferred)
                candidates.extend(extras)
                recovery = {
                    "query": query, "requested": min(3, missing_candidates),
                    "found": len(extras), "eligible_candidates": len(extra_accepted),
                    "completion_reason": str(extra_row.get("completion_reason") or "INCOMPLETE_PROVIDER"),
                }
                append_telemetry(
                    root, "media_recovery_search", post_id=post_id, attempt_id=attempt_id,
                    target_id=str(item.get("recovery_target_id") or ""), **recovery,
                )
        total_candidates += len(candidates)
        total_rejected += len(rejeitados)
        # A library lookup returned real candidates, not verified capacity.
        # Prefer bounded local candidates without suppressing web discovery.
        if pending_reuse:
            projected: dict[str, dict] = {}
            # Give the archive its first opportunity without crowding all
            # the bounded primary/reserve capacity with unassessed WP results.
            for candidate in [*pending_reuse[:1], *aprovados, *pending_reuse[1:]]:
                projected.setdefault(str(candidate.get("direct_image_url") or ""), candidate)
            compact_candidates = [_media_candidate(candidate) for candidate in projected.values()]
        else:
            compact_candidates = [_media_candidate(candidate) for candidate in aprovados]
        for index, candidate in enumerate(aprovados):
            if (
                candidate.get("needs_vision")
                and (candidate.get("evidence") or {}).get("verdict") != "vision_pending"
                and len(vision_items) < 20
            ):
                vision_items.append({
                    "candidate_id": f"{post_id}-{index}",
                    "post_id": post_id,
                    "image_url": str(candidate.get("direct_image_url") or ""),
                    "subject": subject,
                    "require_key_art": False,
                })
        # Relatório por post: a contagem deixa explícito em qual gate o funil
        # perdeu candidatos, sem expor bytes ou o payload completo da imagem.
        all_examined = pending_reuse + aprovados + rejeitados + deferidos
        diagnostic_groups = (
            ("accepted", pending_reuse + aprovados),
            ("rejected", rejeitados),
            ("deferred", deferidos),
        )
        candidate_order = {}
        for index, candidate in enumerate(candidates):
            candidate_id = str(candidate.get("candidate_id") or "")
            if candidate_id:
                candidate_order.setdefault(candidate_id, index)
        decision_by_object = {
            id(candidate): (
                "deferred" if (candidate.get("evidence") or {}).get("verdict") == "vision_pending" else decision
            )
            for decision, group in diagnostic_groups
            for candidate in group
        }
        diagnostic_candidates = sorted(
            all_examined,
            key=lambda candidate: candidate_order.get(
                str(candidate.get("candidate_id") or ""), len(candidate_order)
            ),
        )
        candidate_diagnostics = [
            sanitize_candidate_diagnostic(
                candidate,
                decision=decision_by_object.get(id(candidate), ""),
                attempt_id=attempt_id,
                role=str(item.get("role") or ""),
            )
            for candidate in diagnostic_candidates
        ]
        media_capacity = measure_media_capacity(
            reuso,
            diagnostic_candidates,
            required_total=needed,
            search_requested_web=needed_web,
        )
        candidate_diagnostic_summary = summarize_candidate_diagnostics(
            candidate_diagnostics,
            needed=media_capacity["media_required_web"],
            media_capacity=media_capacity,
        )
        candidate_verification_incomplete = any(
            not candidate.get("capacity_deferred")
            and bool((candidate.get("evidence") or {}).get("recoverable"))
            for candidate in deferidos
        )
        verdicts = [str((candidate.get("evidence") or {}).get("verdict") or "") for candidate in all_examined]
        distinct = {
            str(candidate.get("phash") or candidate.get("direct_image_url") or "")
            for candidate in aprovados
            if (candidate.get("phash") or candidate.get("direct_image_url"))
            and (candidate.get("evidence") or {}).get("verdict") != "vision_pending"
        }
        search_row = found_row_by_query.get(str(item["query"])) or {}
        engine_reports = search_row.get("engine_reports") or {}
        requested_engine = str(item.get("engine") or first.get("engine") or "auto")
        engine_strategy = search_engine_strategy(requested_engine)
        expected_engines = list(engine_strategy["expected_engines"])
        configured_engines = list(engine_strategy["execution_engines"])
        optional_engines = list(engine_strategy["optional_engines"])
        engines_disabled = list(engine_strategy["disabled_engines"])
        provider_config_valid = bool(engine_strategy["valid"])
        if needed_web <= 0:
            expected_engines = []
            configured_engines = []
            optional_engines = []
        if needed_web > 0:
            provider_health = search_row.get("engine_summary") or summarize_engine_reports(
                engine_reports,
                expected_engines=expected_engines,
                configured_engines=configured_engines,
            )
            provider_stop_reason = str(
                search_row.get("completion_reason")
                or provider_health.get("completion_reason")
                or "INCOMPLETE_PROVIDER"
            )
        else:
            # Reuse completou a necessidade sem consultar providers; isso não
            # deve aparecer como provider incompleto na telemetria.
            provider_health = {}
            provider_stop_reason = "NOT_REQUIRED"
        engines_attempted = tuple(
            [name for name in configured_engines if name in engine_reports]
            + sorted(set(engine_reports) - set(configured_engines))
        )
        from .media.visual_hash import canonical_visual_representatives
        accepted_count = len(canonical_visual_representatives(
            accepted_candidates_by_query.get(str(item["query"]), [])
        ))
        all_engines_reported = bool(
            expected_engines
            and all(name in engine_reports for name in expected_engines)
        )
        # Only a clean provider result proves exhaustion. A reported engine
        # with CAPTCHA/JS/parser drift is not a completed search strategy.
        verified_result_kinds = {"ok", "no_results_legitimate"}
        technical_failure_kinds = {
            "captcha", "js_required", "parser_schema_drift", "cooldown_skip",
            "bot_challenge_suspected",
        }
        non_verified_engine_failures = {
            str((engine_reports.get(name) or {}).get("failure_kind") or "")
            for name in expected_engines
            if str((engine_reports.get(name) or {}).get("failure_kind") or "")
            not in verified_result_kinds
        }
        all_engines_verified = bool(
            all_engines_reported and not non_verified_engine_failures
        )
        diagnostic_engines = configured_engines + sorted(
            set(engine_reports) - set(configured_engines)
        )
        provider_strategy_complete = bool(expected_engines and all_engines_verified)
        engine_diagnostics = {
            name: {
                "attempted": name in engine_reports,
                "required": name in expected_engines,
                "failure_kind": str((engine_reports.get(name) or {}).get("failure_kind") or "unknown"),
                "error": str((engine_reports.get(name) or {}).get("error") or "")[:200],
                "http_status": int((engine_reports.get(name) or {}).get("http_status") or 0),
                "objects_parsed": int((engine_reports.get(name) or {}).get("objects_parsed") or 0),
                "candidates": int((engine_reports.get(name) or {}).get("candidates") or 0),
                "usable_candidates": int((engine_reports.get(name) or {}).get("usable_candidates") or 0),
                "discovery_source_counts": dict(
                    (engine_reports.get(name) or {}).get("discovery_source_counts") or {}
                ),
                **_safe_provider_stage_details(
                    engine_reports.get(name) or {}
                ),
            }
            for name in diagnostic_engines
        }
        next_fallback_engines = [
            name for name in configured_engines if name not in engine_reports
        ]
        technical_engine_failure = not provider_config_valid or bool(
            non_verified_engine_failures.intersection(technical_failure_kinds)
        ) or bool(
            non_verified_engine_failures - technical_failure_kinds - FAILURE_KINDS_TRANSITORIOS
        )
        transient_engine_failure = any(
            str((engine_reports.get(name) or {}).get("failure_kind") or "")
            in FAILURE_KINDS_TRANSITORIOS
            for name in expected_engines
        )
        budget_exhausted = any(
            str((engine_reports.get(name) or {}).get("failure_kind") or "")
            == "budget_exhausted"
            for name in expected_engines
        ) or provider_stop_reason == "STOPPED_BY_BUDGET"
        optional_engine_failures = {
            name: str((engine_reports.get(name) or {}).get("failure_kind") or "unknown")
            for name in optional_engines
            if name in engine_reports
            and str((engine_reports.get(name) or {}).get("failure_kind") or "unknown")
            not in verified_result_kinds
        }
        if needed_web <= 0:
            completion_reason = "NOT_REQUIRED"
            search_completed = True
        elif accepted_count >= candidate_capacity_by_post[post_id]:
            # A candidate-level quota can be met after every required provider
            # was already exhausted and verified. Preserve that stronger proof
            # so a later conversion/upload rejection can still use the
            # legitimate article-only exhaustion waiver. V2 may request a
            # small bounded replacement reserve; reaching only the base quota
            # while that reserve was not filled is not a completed strategy.
            completion_reason = (
                "EXHAUSTED_VERIFIED"
                if provider_stop_reason == "EXHAUSTED_VERIFIED" and all_engines_verified
                else "TARGET_REACHED"
            )
            search_completed = True
        elif (
            accepted_count >= needed_web
            and provider_stop_reason == "EXHAUSTED_VERIFIED"
            and all_engines_verified
        ):
            # All required providers were verified, even though they could not
            # fill the optional downstream replacement buffer.
            completion_reason = "EXHAUSTED_VERIFIED"
            search_completed = True
        elif candidate_verification_incomplete:
            completion_reason = "SOURCE_VERIFICATION_INCOMPLETE"
            search_completed = False
        elif budget_exhausted:
            completion_reason = "BUDGET_EXHAUSTED"
            search_completed = False
        elif transient_engine_failure:
            completion_reason = "PROVIDER_ERROR"
            search_completed = False
        elif all_engines_verified:
            completion_reason = "EXHAUSTED_VERIFIED"
            search_completed = True
        elif technical_engine_failure or all_engines_reported:
            completion_reason = "SEARCH_INCOMPLETE"
            search_completed = False
        elif expected_engines:
            completion_reason = "INTERRUPTED"
            search_completed = False
        else:
            completion_reason = "PROVIDER_ERROR"
            search_completed = False
        if recovery and (
            recovery["completion_reason"] != "EXHAUSTED_VERIFIED"
            or candidate_verification_incomplete
        ) and completion_reason == "EXHAUSTED_VERIFIED":
            # No new waiver: incomplete secondary traversal cannot be
            # presented as verified exhaustion of the combined discovery.
            completion_reason = "SEARCH_INCOMPLETE"
            search_completed = False
        candidates_attempted = len(aprovados) + len(rejeitados)
        candidates_remaining = max(0, len(candidates) - candidates_attempted)
        search_progress = {
            "completed": search_completed,
            # This is discovery evidence only.  The runtime replaces
            # ``exhausted`` after the media plan has been converted/uploaded
            # and final pHashes are available.
            "exhausted": False,
            "queries_attempted": int(needed_web > 0) + int(recovery is not None),
            **({"recovery": recovery} if recovery is not None else {}),
            "engines_attempted": list(engines_attempted),
            "engines_disabled": engines_disabled,
            "candidates_seen": len(candidates),
            "candidates_rejected": len(rejeitados),
            "distinct_valid_frames": len(distinct),
            "completion_reason": completion_reason,
            "coverage": {
                "version": 1,
                "query": str(item["query"]),
                "expected_engines": list(expected_engines),
                "required_engines": list(expected_engines),
                "configured_engines": list(configured_engines),
                "optional_engines": list(optional_engines),
                "attempted_engines": list(engines_attempted),
                "reported_engines": sorted(engine_reports),
                "engine_reports": engine_diagnostics,
                "optional_engine_failures": optional_engine_failures,
                "provider_health": provider_health,
                "provider_stop_reason": provider_stop_reason,
                "provider_config_valid": provider_config_valid,
                "invalid_engines": list(engine_strategy["invalid_engines"]),
                "capacity_reached": completion_reason == "TARGET_REACHED",
                # Provider traversal and source verification are independent
                # evidence dimensions. A candidate with an inconclusive source
                # must keep the overall query incomplete, but must not rewrite
                # healthy provider reports as an incomplete provider strategy.
                "provider_strategy_complete": provider_strategy_complete,
                "provider_queries_completed": int(provider_strategy_complete),
                # Compatibilidade com o contrato consumido por pipeline_v2:
                # somente a exaustão verificada pode provar a estratégia
                # completa e autorizar a reconciliação de coverage.
                "strategy_complete": bool(
                    completion_reason == "EXHAUSTED_VERIFIED"
                    and expected_engines
                    and all_engines_verified
                    and search_completed
                ),
                "engine_results": {
                    name: str((engine_reports.get(name) or {}).get("failure_kind") or "unknown")
                    for name in expected_engines
                },
                "provider_results": {
                    name: str((engine_reports.get(name) or {}).get("failure_kind") or "not_attempted")
                    for name in configured_engines
                },
                "next_fallback_engines": next_fallback_engines,
                "fallback_available": bool(next_fallback_engines),
                "technical_failures": sorted(non_verified_engine_failures),
                "planned_queries": int(needed_web > 0) + int(recovery is not None),
                "completed_queries": (
                    int(needed_web > 0 and search_completed)
                    + int(bool(recovery) and recovery["completion_reason"] == "EXHAUSTED_VERIFIED")
                ),
                "verified": completion_reason == "EXHAUSTED_VERIFIED",
                "accepted_visual_representatives": accepted_count,
                "candidate_capacity": candidate_capacity_by_post[post_id],
                "replacement_reserve_requested": max(
                    0, candidate_capacity_by_post[post_id] - needed_web
                ),
                "candidate_verification_incomplete": candidate_verification_incomplete,
            },
        }
        append_telemetry(
            root,
            "media_search_query_summary",
            post_id=post_id,
            role=str(item.get("role") or ""),
            attempt_id=str(attempt_id or "")[:64],
            query_id=hashlib.sha256(str(item["query"]).casefold().encode("utf-8", "ignore")).hexdigest()[:16],
            query=str(item["query"])[:200],
            results_found=len(candidates),
            candidates_attempted=candidates_attempted,
            candidates_remaining=candidates_remaining,
            accepted=accepted_count,
            completion_reason=completion_reason,
            completed=search_completed,
            provider_stop_reason=provider_stop_reason,
            providers_reported=len(provider_health.get("reported_engines") or []),
            providers_completed=len(provider_health.get("completed_engines") or []),
            provider_failures=int(provider_health.get("provider_failures") or 0),
            transient_provider_failures=int(provider_health.get("transient_failures") or 0),
            provider_failure_kinds=provider_health.get("failure_kinds") or {},
            providers_missing=provider_health.get("missing_engines") or [],
        )
        append_telemetry(
            root,
            "media_search_summary",
            post_id=post_id,
            role=str(item.get("role") or ""),
            attempt_id=str(attempt_id or "")[:64],
            query_id=hashlib.sha256(str(item["query"]).casefold().encode("utf-8", "ignore")).hexdigest()[:16],
            required=needed,
            found=len(candidates),
            with_source=sum(bool(str(candidate.get("source_page_url") or "").strip()) for candidate in all_examined),
            source_verified=sum(
                bool(candidate.get("valid")) and candidate.get("provenance_mode") != "credit_only"
                for candidate in all_examined
            ),
            source_mismatch=verdicts.count("source_mismatch"),
            missing_source_page=verdicts.count("unresolved_source") + verdicts.count("missing_source_page"),
            relevance_match=verdicts.count("deterministic_match"),
            credit_only_accepted=verdicts.count("credit_only_accepted"),
            relevance_ambiguous=verdicts.count("ambiguous"),
            relevance_reject=verdicts.count("reject"),
            duplicate_frame=verdicts.count("duplicate_frame") + verdicts.count("duplicate_existing_frame"),
            vision_approved=0,
            vision_rejected=0,
            vision_input_unavailable=0,
            distinct=len(distinct),
            discovery_approved=len(reuso) + sum(
                (candidate.get("evidence") or {}).get("verdict") != "vision_pending"
                for candidate in aprovados
            ),
            deterministic_match=verdicts.count("deterministic_match"),
            ambiguous=verdicts.count("ambiguous"),
            downloaded=0,
            converted=0,
            uploaded=0,
            candidate_diagnostics=candidate_diagnostics[:20],
            candidate_diagnostic_summary=candidate_diagnostic_summary,
        )
        output.append({
            "post_id": post_id,
            "subject": subject,
            "role": str(item.get("role") or ""),
            "featured_required": bool(item.get("featured_required", True)),
            "needed": needed,
            "required_inline_images": item.get("required_inline_images"),
            "inline_deficit": item.get("inline_deficit"),
            "replacement_reserve": max(
                0, candidate_capacity_by_post[post_id] - needed_web
            ),
            "reuse": reuso,
            "needed_web": needed_web,
            "candidates": compact_candidates[:candidate_capacity_by_post[post_id]],
            "deferred": len(deferidos),
            "rejected": len(rejeitados),
            "candidate_diagnostics": candidate_diagnostics[:20],
            "candidate_diagnostic_summary": candidate_diagnostic_summary,
            "audit_candidates": all_examined,
            "search": search_progress,
        })
    result = {
        "schema_version": batch["schema_version"],
        "batch_id": batch["batch_id"],
        "count": len(output),
        "posts": output,
        **({"rejected_posts": batch["rejected_posts"]} if batch.get("rejected_posts") else {}),
        "vision_items": vision_items,
        "economics": {
            "posts": len(output),
            "attempt_id": str(attempt_id or "")[:64],
            "search_queries": len(queries) + supplemental_queries,
            "external_http_requests": http_request_count(),
            "candidates_examined": total_candidates,
            "candidates_rejected": total_rejected,
            "llm_requests": 0,
            "tool_calls": 1,
        },
    }
    append_telemetry(
        root,
        "media_resolve_batch",
        batch_size=len(output),
        posts=len(output),
        attempt_id=str(attempt_id or "")[:64],
        search_queries=len(queries) + supplemental_queries,
        external_http_requests=http_request_count(),
        candidates_examined=total_candidates,
        candidates_rejected=total_rejected,
        llm_requests=0,
        tool_calls=1,
    )
    if persist_artifacts:
        audit_payload = {
            **result,
            "posts": [
                {**post, "audit_candidates": post["audit_candidates"]}
                for post in output
            ],
        }
        audit = _write_audit(
            root / "work" / "batches" / batch["batch_id"] / "media.manifest.json",
            audit_payload,
        )
        if batch.get("rejected_posts") and not audit:
            raise WorkflowError("não foi possível persistir as rejeições de mídia do lote")
        result["audit"] = audit
        if vision_items:
            result["vision_batch_file"] = _write_audit(
                root / "work" / "batches" / batch["batch_id"] / "vision.input.json",
                {
                    "schema_version": batch["schema_version"],
                    "batch_id": batch["batch_id"],
                    "items": vision_items,
                },
            )
    if not full:
        result["posts"] = [
            {key: value for key, value in post.items() if key != "audit_candidates"}
            for post in output
        ]
    return result


def _resolve_media_targets_batch(
    client: WordPressClient,
    config: Any,
    root: Path,
    batch: dict[str, Any],
    *,
    full: bool = False,
    allow_reuse: bool = True,
    excluded_urls: dict[int, set[str]] | None = None,
    excluded_source_page_urls: dict[int, set[str]] | None = None,
    excluded_fingerprints: dict[int, set[str]] | None = None,
    excluded_url_hashes: dict[int, set[str]] | None = None,
    excluded_source_page_url_hashes: dict[int, set[str]] | None = None,
    attempt_id: str = "",
    v1_visual_fallback: bool = False,
) -> dict[str, Any]:
    """Resolve listicle media per item/H2, preserving each target boundary."""
    posts = batch.get("posts") or []
    output_by_id: dict[int, dict[str, Any]] = {}
    all_vision_items: list[dict[str, Any]] = []
    recovery_budget = float(getattr(config, "media_operation_timeout_seconds", 180.0) or 0.0)
    recovery_deadline = time.monotonic() + recovery_budget if recovery_budget > 0 else None
    economics = {
        "posts": len(posts),
        "search_queries": 0,
        "external_http_requests": 0,
        "candidates_examined": 0,
        "candidates_rejected": 0,
        "llm_requests": 0,
        "tool_calls": 1,
    }

    def resolve_flat(rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        resolved = _resolve_media_batch(
            client,
            config,
            root,
            {"schema_version": batch["schema_version"], "batch_id": batch["batch_id"], "posts": rows},
            full=True,
            persist_artifacts=False,
            allow_reuse=allow_reuse,
            excluded_urls=excluded_urls,
            excluded_source_page_urls=excluded_source_page_urls,
            excluded_fingerprints=excluded_fingerprints,
            excluded_url_hashes=excluded_url_hashes,
            excluded_source_page_url_hashes=excluded_source_page_url_hashes,
            attempt_id=attempt_id,
            v1_visual_fallback=v1_visual_fallback,
        )
        for row in resolved.get("posts") or []:
            if isinstance(row, dict) and isinstance(row.get("post_id"), int):
                output_by_id[int(row["post_id"])] = row
        all_vision_items.extend(
            row for row in (resolved.get("vision_items") or []) if isinstance(row, dict)
        )
        for key in ("search_queries", "external_http_requests", "candidates_examined", "candidates_rejected"):
            economics[key] += int((resolved.get("economics") or {}).get(key) or 0)

    resolve_flat([row for row in posts if not row.get("targets")])
    for post in posts:
        targets = post.get("targets")
        if not isinstance(targets, list):
            continue
        target_outputs: list[dict[str, Any]] = []
        target_search: list[dict[str, Any]] = []
        for target in targets:
            target_id = str(target["target_id"])
            target_role = str(target["role"])
            subject = str(target["subject"])
            query = str(target["query"])
            target_reserve = int(target.get("replacement_reserve") or 0)
            request = {
                "post_id": int(post["post_id"]),
                "subject": subject,
                "query": query,
                "article_title": str(post.get("article_title") or ""),
                "needed": 1,
                "limit": min(10, max(3, 1 + target_reserve)),
                "size": str(post.get("size") or "xga"),
                "ratio": str(post.get("ratio") or "w"),
                "engine": str(post.get("engine") or "auto"),
                "role": target_role,
                "recovery_target_id": target_id,
                "featured_required": target_role == "featured",
                "replacement_reserve": target_reserve,
                "existing_media_ids": post.get("existing_media_ids") or [],
                "existing_media_urls": post.get("existing_media_urls") or [],
                "existing_media_phashes": post.get("existing_media_phashes") or {},
                "excluded_direct_image_urls": post.get("excluded_direct_image_urls") or [],
            }
            resolved = _resolve_media_batch(
                client,
                config,
                root,
                {
                    "schema_version": batch["schema_version"],
                    "batch_id": batch["batch_id"],
                    "posts": [request],
                },
                full=True,
                persist_artifacts=False,
                allow_reuse=allow_reuse,
                excluded_urls=excluded_urls,
                excluded_source_page_urls=excluded_source_page_urls,
                excluded_fingerprints=excluded_fingerprints,
                excluded_url_hashes=excluded_url_hashes,
                excluded_source_page_url_hashes=excluded_source_page_url_hashes,
                attempt_id=f"{attempt_id or batch['batch_id']}:{target_id}"[:64],
                v1_visual_fallback=v1_visual_fallback,
                v1_recovery_deadline=recovery_deadline,
            )
            child_economics = resolved.get("economics") or {}
            economics["search_queries"] += int(child_economics.get("search_queries") or 0)
            economics["external_http_requests"] += int(child_economics.get("external_http_requests") or 0)
            economics["candidates_examined"] += int(child_economics.get("candidates_examined") or 0)
            economics["candidates_rejected"] += int(child_economics.get("candidates_rejected") or 0)
            row = next(
                (entry for entry in (resolved.get("posts") or []) if isinstance(entry, dict)),
                {},
            )
            id_map: dict[str, str] = {}

            def project_candidates(name: str) -> list[dict[str, Any]]:
                projected: list[dict[str, Any]] = []
                for index, raw_candidate in enumerate(row.get(name) or []):
                    if not isinstance(raw_candidate, dict):
                        continue
                    candidate = dict(raw_candidate)
                    original_id = str(candidate.get("candidate_id") or f"candidate-{index + 1}")
                    candidate_id = f"{target_id}--{original_id}"
                    id_map[original_id] = candidate_id
                    candidate.update({
                        "candidate_id": candidate_id,
                        "target_id": target_id,
                        "role": target_role,
                        "subject": subject,
                        "search_query": query,
                    })
                    for key in (
                        "paragraph_index", "placement", "item_identity", "item_title",
                        "item_group", "item_number", "section_heading", "section_slot",
                        "html_position",
                    ):
                        if key in target:
                            candidate[key] = target[key]
                    projected.append(candidate)
                return projected

            reused = project_candidates("reuse")
            candidates = project_candidates("candidates")
            audit_candidates = project_candidates("audit_candidates")
            for raw_vision in resolved.get("vision_items") or []:
                if not isinstance(raw_vision, dict):
                    continue
                vision = dict(raw_vision)
                original_id = str(vision.get("candidate_id") or "")
                vision["candidate_id"] = id_map.get(original_id, f"{target_id}--{original_id}")
                vision["post_id"] = int(post["post_id"])
                vision["subject"] = subject
                vision["target_id"] = target_id
                all_vision_items.append(vision)
            target_output = {
                **target,
                "reuse": reused,
                "candidates": candidates,
                "audit_candidates": audit_candidates,
                "search": row.get("search") or {},
                "candidate_diagnostics": row.get("candidate_diagnostics") or [],
                "candidate_diagnostic_summary": row.get("candidate_diagnostic_summary") or {},
            }
            target_outputs.append(target_output)
            target_search.append({
                "target_id": target_id,
                "subject": subject,
                "query": query,
                **(dict(row.get("search") or {})),
            })
        output_by_id[int(post["post_id"])] = {
            key: value for key, value in post.items() if key != "targets"
        } | {
            "targets": target_outputs,
            "target_search": target_search,
            "candidate_diagnostic_summary": {
                "targets": len(target_outputs),
                "accepted": sum(len(row["reuse"]) + len(row["candidates"]) for row in target_outputs),
            },
        }

    output = [output_by_id[int(post["post_id"])] for post in posts]
    result: dict[str, Any] = {
        "schema_version": batch["schema_version"],
        "batch_id": batch["batch_id"],
        "count": len(output),
        "posts": output,
        **({"rejected_posts": batch["rejected_posts"]} if batch.get("rejected_posts") else {}),
        "vision_items": all_vision_items,
        "economics": economics,
    }
    audit = _write_audit(
        root / "work" / "batches" / batch["batch_id"] / "media.manifest.json",
        result,
    )
    if batch.get("rejected_posts") and not audit:
        raise WorkflowError("não foi possível persistir as rejeições de mídia do lote")
    result["audit"] = audit
    if all_vision_items:
        result["vision_batch_file"] = _write_audit(
            root / "work" / "batches" / batch["batch_id"] / "vision.input.json",
            {
                "schema_version": batch["schema_version"],
                "batch_id": batch["batch_id"],
                "items": all_vision_items,
            },
        )
    if not full:
        result["posts"] = [
            {
                **post,
                "targets": [
                    {key: value for key, value in target.items() if key != "audit_candidates"}
                    for target in post.get("targets") or []
                ],
            }
            for post in output
        ]
    return result


def _resolve_media_batch_dispatch(
    client: WordPressClient,
    config: Any,
    root: Path,
    batch: dict[str, Any],
    *,
    full: bool = False,
) -> dict[str, Any]:
    """Route listicle target envelopes through item-scoped discovery."""
    if not batch["posts"] and batch.get("rejected_posts"):
        result = {
            **batch, "status": "blocked", "count": 0, "vision_items": [],
        }
        result["audit"] = _write_audit(
            root / "work" / "batches" / batch["batch_id"] / "media.manifest.json", result,
        )
        if not result["audit"]:
            raise WorkflowError("não foi possível persistir as rejeições de mídia do lote")
        return result
    if getattr(config, "v1_original_cover_only", False):
        outdated = [
            str(post["post_id"]) for post in batch.get("posts") or []
            if post.get("featured_required") or post.get("role") == "featured"
            or any(target.get("role") == "featured" for target in post.get("targets") or [])
        ]
        if outdated:
            raise WorkflowError(
                "stale_media_plan_requests_featured: regenerate media input for " + ", ".join(outdated)
            )
    resolver = (
        _resolve_media_targets_batch
        if any(post.get("targets") for post in batch.get("posts") or [])
        else _resolve_media_batch
    )
    return resolver(client, config, root, batch, full=full, v1_visual_fallback=True)


def _canary_preflight(
    client: WordPressClient,
    config: Any,
    root: Path,
    post_ids: list[int],
) -> dict[str, Any]:
    """Run the authenticated, read-only checks required before a canary.

    No snapshot, provider call, upload or WordPress write happens here. The
    report is deliberately explicit so a failed preflight cannot be mistaken
    for a failed editorial batch.
    """
    posts: list[dict[str, Any]] = []
    for post_id in post_ids:
        row: dict[str, Any] = {"post_id": int(post_id), "status": "error"}
        try:
            post = client.get_post(int(post_id))
            title_value = post.get("title") or {}
            title = str(
                title_value.get("raw") or title_value.get("rendered") or ""
            ) if isinstance(title_value, dict) else str(title_value or "")
            row.update({
                "wordpress_status": post.get("status"),
                "state": read_state(post),
                "title": title[:160],
                "featured_media": int(post.get("featured_media") or 0),
            })
            # GET /media is part of the preflight: it verifies that the
            # authenticated application password can read the local library.
            media = client.search_media(title or f"post-{post_id}", per_page=1)
            row["media_library_read"] = True
            row["media_candidates_seen"] = len(media)
            row["status"] = "ready" if post.get("status") == "pending" else "not_pending"
        except Exception as exc:  # noqa: BLE001 - report each post independently
            row["error"] = str(exc)[:240]
        posts.append(row)
    provider = {
        "wordpress_credentials_present": bool(config.app_user and config.app_password),
        "editorial_provider_configured": (
            hermes_command_available(getattr(config, "hermes_command", "hermes"))
            if getattr(config, "editorial_provider", "openai") in {"auto", "hermes"}
            else bool(config.editorial_api_key)
        ),
        "vision_provider_configured": bool(not config.vision_enabled or config.vision_api_key),
        "editorial_model": (
            getattr(config, "hermes_model", "") or "hermes-configured-model"
            if getattr(config, "editorial_provider", "openai") in {"auto", "hermes"}
            else config.editorial_model
        ),
        "vision_model": config.vision_model if config.vision_enabled else None,
        "dry_run": bool(config.dry_run),
    }
    from .observability import read_telemetry_summary

    posts_ok = all(row.get("status") == "ready" for row in posts)
    checks_ok = (
        posts_ok
        and provider["wordpress_credentials_present"]
        and provider["editorial_provider_configured"]
        and provider["vision_provider_configured"]
    )
    return {
        "status": "ready" if checks_ok else "blocked",
        "read_only": True,
        "post_ids": [int(post_id) for post_id in post_ids],
        "provider": provider,
        "posts": posts,
        "baseline_24h": read_telemetry_summary(root, hours=24),
        "next": (
            "execute prepare-batch e editorial-generate-batch; mantenha EDITOR_DRY_RUN=true no primeiro ensaio"
            if checks_ok else
            "corrija autenticação/status/provider antes de executar o canary"
        ),
    }


def _compact_checklist(checklist: dict) -> dict:
    """Checklist failure-only: {status, failed} (detalhes vao para o relatorio)."""
    failed = _failed_items(checklist)
    compact = {"status": "pass" if not failed else "fail", "failed": failed}
    trailer_status = checklist.get("trailer_search_status")
    if trailer_status in {
        "found", "official_not_found", "unverified_candidates",
        "search_failed", "not_applicable",
    }:
        compact["trailer_search_status"] = trailer_status
    return compact


_V2_RECOVERY_MONITOR_PROTOCOL = "v2"
_V2_CYCLE_PHASES = frozenset({"ADMISSION", "DRAINING", "COMPLETED"})


def _v2_recovery_monitor_marker(root: Path) -> str | None:
    """Return a stable wake marker for a resumable V2 cycle checkpoint.

    The Hermes monitor hashes this line and only wakes the agent when it
    changes.  Recovery therefore needs a marker that changes for meaningful
    checkpoint transitions, but never for timestamps or polling counters.
    Invalid checkpoints stay visible as one stable error marker so recovery
    cannot silently stall or spin.
    """
    state_path = Path(root) / "work" / "v2-cycle" / "state.json"
    if not state_path.is_file():
        return None
    try:
        value = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return f"recovery_error={_V2_RECOVERY_MONITOR_PROTOCOL}:checkpoint_invalid"

    if not isinstance(value, dict) or value.get("schema_version") != 1:
        return f"recovery_error={_V2_RECOVERY_MONITOR_PROTOCOL}:checkpoint_invalid"

    cycle_id = value.get("cycle_id")
    status = value.get("status")
    phase = value.get("phase")
    if (
        not isinstance(cycle_id, str)
        or not cycle_id
        or not re.fullmatch(r"[A-Za-z0-9._-]+", cycle_id)
        or status not in {"running", "completed", "failed"}
        or phase not in _V2_CYCLE_PHASES
    ):
        return f"recovery_error={_V2_RECOVERY_MONITOR_PROTOCOL}:checkpoint_invalid"
    if status != "running":
        return None

    pending = value.get("pending_round")
    if pending is None:
        pending = {}
    if not isinstance(pending, dict):
        return f"recovery_error={_V2_RECOVERY_MONITOR_PROTOCOL}:checkpoint_invalid"

    authorization_id = pending.get("authorization_id")
    if authorization_id in {None, ""}:
        authorization_id = None
    elif (
        not isinstance(authorization_id, str)
        or not re.fullmatch(r"[A-Za-z0-9._-]+", authorization_id)
    ):
        return f"recovery_error={_V2_RECOVERY_MONITOR_PROTOCOL}:checkpoint_invalid"

    round_number = pending.get("round_number", 0)
    selected_ids = pending.get("preview_selected_ids")
    if selected_ids is None:
        selected_ids = []
    if (
        isinstance(round_number, bool)
        or not isinstance(round_number, int)
        or round_number < 0
        or not isinstance(selected_ids, list)
    ):
        return f"recovery_error={_V2_RECOVERY_MONITOR_PROTOCOL}:checkpoint_invalid"
    if any(isinstance(post_id, bool) or not isinstance(post_id, int) for post_id in selected_ids):
        return f"recovery_error={_V2_RECOVERY_MONITOR_PROTOCOL}:checkpoint_invalid"
    authorized_ids = list(selected_ids)
    if (
        any(post_id <= 0 for post_id in authorized_ids)
        or len(authorized_ids) != len(set(authorized_ids))
    ):
        return f"recovery_error={_V2_RECOVERY_MONITOR_PROTOCOL}:checkpoint_invalid"

    authorized_digest = hashlib.sha256(
        json.dumps(authorized_ids, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    authorization_segment = f":{authorization_id or 'legacy'}"
    return (
        f"recovery={_V2_RECOVERY_MONITOR_PROTOCOL}:{cycle_id}:{phase}:{round_number}"
        f"{authorization_segment}:{authorized_digest}"
    )


def _v2_checkpoint_monitor_projection(root: Path) -> dict[str, Any] | None:
    """Project a pending V2 authorization without selecting or locking work.

    A monitor must describe the checkpoint the cycle will actually resume,
    rather than running a new selector while an authorization is pending.
    This helper is intentionally read-only: it only reads the checkpoint and
    post journals and never contacts WordPress or changes recovery state.
    ``None`` means that a fresh, read-only selector preview is appropriate.
    """
    state_path = Path(root) / "work" / "v2-cycle" / "state.json"
    if not state_path.is_file():
        return None

    base = {
        "selected_ids": [],
        "not_admitted": 0,
        "cooldown": 0,
        "quarantined": 0,
        "recovery_blocked": 0,
        "checkpoint_recovery_pending": 0,
        "writer_uncertain": 0,
        "identity_mismatch": 0,
        "lock_busy": 0,
        "selector_error": 0,
    }

    try:
        value = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        base.update({"selector_error": 1, "preview_error": "checkpoint_invalid"})
        return base
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        base.update({"selector_error": 1, "preview_error": "checkpoint_invalid"})
        return base
    if value.get("status") not in {"running", "completed", "failed"}:
        base.update({"selector_error": 1, "preview_error": "checkpoint_invalid"})
        return base
    if value.get("status") != "running":
        return None

    phase = value.get("phase")
    if phase not in _V2_CYCLE_PHASES:
        base.update({"selector_error": 1, "preview_error": "checkpoint_invalid"})
        return base

    pending = value.get("pending_round")
    if pending is None:
        if phase == "DRAINING":
            # DRAINING may only retry work already admitted by the cycle.  A
            # fresh selector preview would incorrectly advertise NEW posts.
            base.update({
                "draining": 1,
                "preview_error": "draining_without_pending_round",
            })
            return base
        return None
    if not isinstance(pending, dict):
        base.update({"selector_error": 1, "preview_error": "checkpoint_invalid"})
        return base

    selected_ids = pending.get("preview_selected_ids")
    if (
        not isinstance(selected_ids, list)
        or any(isinstance(post_id, bool) or not isinstance(post_id, int) or post_id <= 0 for post_id in selected_ids)
        or len(selected_ids) != len(set(selected_ids))
    ):
        base.update({
            "checkpoint_recovery_pending": 1,
            "recovery_blocked": 1,
            "selector_error": 1,
            "preview_error": "checkpoint_selection_missing",
        })
        return base

    base.update({
        "selected_ids": list(selected_ids),
        "checkpoint_recovery_pending": 1,
        "preview_error": "checkpoint_recovery_pending",
    })
    expected_cycle_id = str(value.get("cycle_id") or "").strip()
    expected_round = pending.get("round_number")
    expected_authorization_id = str(pending.get("authorization_id") or "").strip()
    if (
        not expected_cycle_id
        or not expected_authorization_id
        or isinstance(expected_round, bool)
        or not isinstance(expected_round, int)
    ):
        base.update({
            "recovery_blocked": len(selected_ids) or 1,
            "identity_mismatch": len(selected_ids) or 1,
            "selector_error": 1,
            "preview_error": "checkpoint_identity_missing",
        })
        return base

    journal_dir = Path(root) / "work" / "v2-journal"
    for post_id in selected_ids:
        journal_path = journal_dir / f"{post_id}.json"
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            base["recovery_blocked"] += 1
            continue
        if not isinstance(journal, dict):
            base["recovery_blocked"] += 1
            continue

        try:
            journal_post_id = int(journal.get("post_id") or 0)
        except (TypeError, ValueError):
            journal_post_id = 0
        identity_matches = (
            journal_post_id == int(post_id)
            and str(journal.get("run_id") or "").strip() != ""
            and str(journal.get("cycle_id") or "").strip() == expected_cycle_id
            and str(journal.get("authorization_id") or "").strip() == expected_authorization_id
            and str(journal.get("cycle_round") or "") == str(expected_round)
        )
        status = str(journal.get("status") or "")
        readback_confirmed = journal.get("readback") is True
        if not identity_matches:
            base["recovery_blocked"] += 1
            base["identity_mismatch"] += 1
            continue
        if status != "committed" or not readback_confirmed:
            base["recovery_blocked"] += 1
        if (
            status in {"committing", "writer_failed", "media_readback_failed"}
            or journal.get("writer_started") is True and not readback_confirmed
        ):
            base["writer_uncertain"] += 1
    return base


def _monitor_line(
    report: dict,
    root: Path | None = None,
    *,
    include_liveness: bool = False,
    now: float | None = None,
) -> str:
    """Linha ESTAVEL do monitor (hasheada pelo cron).

    So muda quando ha trabalho elegivel real: pending nao processado (id),
    rework BLOCKED fora de cooldown (id) e rework em cooldown codificado
    como id@next_retry_at (minuto). O hash so muda quando um cooldown expira
    (o post troca de grupo cooldown -> elegivel), NUNCA a cada tick por um
    bucket de parede — evita rework eterno queimando tokens.
    """
    parts = [str(pid) for pid in report.get("eligible_rework_ids", [])]
    effective_v2 = report.get("v2_effective")
    if isinstance(effective_v2, dict):
        # The V2 executor is authoritative. Do not wake Hermes merely because
        # the legacy queue projection calls a pending post "eligible" when
        # admission, quarantine, epoch, or recovery filters will reject it.
        parts += [f"v2:{pid}" for pid in effective_v2.get("selected_ids", [])]
        parts.append(
            "v2-blocked:"
            f"admission={int(effective_v2.get('not_admitted', 0) or 0)},"
            f"cooldown={int(effective_v2.get('cooldown', 0) or 0)},"
            f"quarantine={int(effective_v2.get('quarantined', 0) or 0)},"
            f"recovery={int(effective_v2.get('recovery_blocked', 0) or 0)},"
            f"checkpoint={int(effective_v2.get('checkpoint_recovery_pending', 0) or 0)},"
            f"writer={int(effective_v2.get('writer_uncertain', 0) or 0)},"
            f"identity={int(effective_v2.get('identity_mismatch', 0) or 0)},"
            f"draining={int(effective_v2.get('draining', 0) or 0)},"
            f"selector={int(effective_v2.get('selector_error', 0) or 0)},"
            f"lock={int(effective_v2.get('lock_busy', 0) or 0)}"
        )
    else:
        parts += [str(pid) for pid in report.get("v2_eligible_ids", [])]
    v2_ids = {
        int(row["id"]) for row in (report.get("posts") or [])
        if row.get("v2") and isinstance(row.get("id"), int)
    }
    parts += [
        str(pid) for pid in report.get("unprocessed_ids", [])
        if pid not in v2_ids
    ]
    v2_eligible = {
        int(pid) for pid in report.get("v2_eligible_ids", [])
    }
    in_cooldown = sorted(
        f"{row['id']}@{str(row.get('next_retry_at') or '')[:16]}"
        for row in (report.get("posts") or [])
        if (
            row.get("next_retry_at")
            and (
                row.get("state") == "blocked"
                or (
                    row.get("v2")
                    and row.get("state") == "pending"
                    and row.get("id") not in v2_eligible
                )
            )
        )
    )
    parts += in_cooldown
    if root is not None:
        recovery_marker = _v2_recovery_monitor_marker(root)
        if recovery_marker:
            parts.append(recovery_marker)
    if include_liveness and _monitor_has_work(report):
        heartbeat_seconds = _monitor_heartbeat_seconds()
        if heartbeat_seconds > 0:
            parts.append(
                f"liveness={int((time.time() if now is None else now) // heartbeat_seconds)}"
            )
    return " ".join(parts) or "0"


def _monitor_has_work(report: dict) -> bool:
    """Return whether a stalled Editorial invocation should be retried.

    The queue signature is intentionally stable between Hermes polls.  A
    bounded liveness wake is still needed when the previous invocation left
    the same pending selection behind, otherwise a transient lock/provider
    failure can turn into an infinite ``0 READY`` backlog.
    """
    if report.get("eligible_rework_ids") or report.get("unprocessed_ids"):
        return True
    effective = report.get("v2_effective")
    if isinstance(effective, dict):
        if effective.get("selected_ids"):
            return True
        if effective.get("lock_busy") or effective.get("checkpoint_recovery_pending"):
            return True
        if effective.get("selector_error"):
            return True
        return False
    return bool(report.get("v2_eligible_ids"))


def _editorial_rate_limit_monitor_marker(
    root: Path,
    report: dict[str, Any],
    *,
    now: datetime | None = None,
) -> str | None:
    """Hold the V1 cron signature stable until a persisted provider cooldown ends."""
    if not _monitor_has_work(report):
        return None
    from .retry_policy import editorial_backoff_status

    state = editorial_backoff_status(root, now=now)
    if state.get("status") == "invalid":
        return "editorial-backoff-invalid"
    if state.get("active"):
        return (
            f"editorial-backoff:{state.get('batch_id')}@"
            f"{state.get('not_before')}"
        )
    return None


def _monitor_heartbeat_seconds() -> int:
    """Read the bounded liveness interval; zero disables the heartbeat."""
    try:
        return max(0, int(os.environ.get("HERMES_EDITORIAL_HEARTBEAT_SECONDS", "7200")))
    except (TypeError, ValueError):
        return 7200



def _enriquecer_candidatos(
    candidates: list[dict],
    *,
    subject: str,
    termo: str,
    verify: bool = True,
    root=None,
    capacity: int | None = None,
    enriched_cache: dict | None = None,
    post_id: int | None = None,
    existing_media_urls: list[str] | tuple[str, ...] | None = None,
    existing_media_phashes: dict[str, str] | None = None,
    excluded_urls: set[str] | None = None,
    excluded_source_page_urls: set[str] | None = None,
    excluded_fingerprints: set[str] | None = None,
    excluded_url_hashes: set[str] | None = None,
    excluded_source_page_url_hashes: set[str] | None = None,
    emit_terminal: bool = True,
    url_policy: str = "audit",
    attempt_id: str = "",
    role: str = "",
    media_source_policy: str = "strict",
    v1_visual_fallback: bool = False,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Pipeline ÚNICO de mídia: origem -> contexto -> score (Fases 5/10/11).

    Usado pelo ``media-search-web`` (artigo: subject = entidade principal do
    post) e pelo ``media-search-listicle`` (um subject por item/H2). Cada
    candidato é validado contra a SUA página de origem e pontuado contra o SEU
    subject — nenhum herda evidência global do artigo.

    Só ``deterministic_match`` e ``ambiguous`` são aprovados; qualquer veredito
    de gate (``unresolved_source``/``source_mismatch``/``duplicate_frame``) ou
    relevância < 4 vai para rejeitados com o motivo.

    Devolve ``(aprovados, rejeitados, deferidos)``. ``deferidos`` são os
    candidatos que a capacidade já atendida dispensou de investigar: NÃO são
    rejeições (nada foi verificado contra eles) e por isso têm contagem própria —
    misturá-los com os rejeitados faria a busca parecer pior justamente quando
    ficou mais eficiente.

    Dois parâmetros de ECONOMIA (P1 da auditoria de contexto), ambos sem
    afrouxar nenhum gate:

    * ``capacity`` — déficit real do post (quantas imagens faltam). O
      SourceResolver para de investigar candidatos assim que já existem
      ``capacity`` candidatos válidos na página de origem: candidato que já não
      é necessário não é investigado (mantém a ordem da busca e jamais
      transforma candidato sem origem em utilizável).
    * ``enriched_cache`` — memo por ``direct_image_url+source_page_url+subject``.
      O ``media-search-web`` enriquece o lote que encerra a busca E os
      candidatos acumulados no fim; sem cache o mesmo candidato era resolvido,
      pontuado e hasheado DUAS vezes (latência, retries e verificação
      duplicada, sem ganho nenhum).
    """
    from urllib.parse import unquote, urlsplit

    from .media.evidence import evidence_score, source_context
    from .media.official_sources import official_source
    from .media.text import credit_text_with_hosting_domain
    from .media.source_verify import validate_discovered_candidate
    # This function defines nested candidate classifiers whose URL-audit
    # callbacks capture append_telemetry.  Bind it before any classifier can
    # run; a later local import (the engine-yield telemetry block) otherwise
    # leaves the closure cell uninitialized and raises a misleading NameError.
    from .observability import append_telemetry

    cache_memo = enriched_cache if enriched_cache is not None else {}
    for candidate in candidates:
        candidate.setdefault("direct_image_url", candidate.get("url", ""))
        candidate.setdefault("discovery_image_url", candidate.get("direct_image_url", ""))
        if not candidate.get("candidate_id"):
            candidate["candidate_id"] = hashlib.sha256(
                f"{candidate.get('engine','')}|{candidate.get('query', termo)}|{candidate.get('direct_image_url','')}".encode()
            ).hexdigest()[:20]
        candidate["media_library_id"] = candidate.get("media_library_id") or candidate.get("library_media_id")
        if media_source_policy == "credit_only":
            direct_url = str(candidate.get("direct_image_url") or "")
            credit = str(candidate.get("credit_text") or "").strip()
            if not credit:
                credit = credit_text_with_hosting_domain("", direct_url)
            candidate["credit_text"] = credit
            candidate["provenance_mode"] = "credit_only"
            candidate["source_page_verified"] = False
            if v1_visual_fallback:
                candidate["observed_origin_domain"] = diagnostic_url_domain(
                    candidate.get("source_page_url") or candidate.get("source")
                )
            try:
                parsed_direct_url = urlsplit(direct_url)
                parsed_direct_url.port  # reject malformed ports before accepting the candidate
                valid_direct_url = bool(
                    parsed_direct_url.scheme.casefold() in {"http", "https"}
                    and parsed_direct_url.hostname
                    and not parsed_direct_url.username
                    and not parsed_direct_url.password
                )
            except ValueError:
                valid_direct_url = False
            from .media.page_assets import is_noise_image_url

            prohibited = v1_visual_fallback and is_noise_image_url(direct_url)
            candidate["usable"] = valid_direct_url and bool(credit) and not prohibited
            if not candidate["usable"]:
                candidate["rejected_reason"] = "noise_domain" if prohibited else "invalid_direct_image_url_or_credit"
            # The direct asset URL and credit are the persisted attribution
            # contract; a result-page URL is neither required nor asserted.
            candidate.pop("source_page_url", None)
            candidate.pop("source", None)
    aprovados: list[dict] = []
    rejeitados: list[dict] = []
    deferidos: list[dict] = []
    cache_paginas: dict = {}
    cache_html: dict = {}
    prevalidated_sources: dict[int, dict] = {}

    def _memo_key(cand: dict) -> str:
        return "\u0000".join(
            (
                str(cand.get("direct_image_url") or ""),
                str(cand.get("source_page_url") or ""),
                subject,
            )
        )

    # Identidade de descoberta nunca pertence ao memo. O memo representa
    # apenas o resultado reaproveitável do enriquecimento/resolução; copiar
    # candidate_id entre candidatos corrompe a conservação do funil.
    _ENRICHMENT_MEMO_FIELDS = (
        "source_page_url", "usable", "discovery_only", "rejected_reason",
        "matched_image_url",
        "verification_level", "verification_reason", "canonical_source_asset",
        "source_resolution", "source_resolution_query",
        "valid", "valid_reason", "images_in_page", "evidence", "evidence_score",
        "needs_vision", "source_context_used", "official_source",
        "source_verification_reason_code", "source_verification_recoverable",
        "failure_stage", "failure_kind", "http_status", "retry_same_source",
        "verification_stage", "verification_elapsed_ms",
        "verification_stage_durations_ms",
        "source_comparison_proved",
        "verification_status", "comparisons_attempted", "assets_considered",
        "already_in_library", "library_media_id", "media_library_id", "phash", "capacity_deferred",
        "sha256", "mime", "width", "height",
        "credit_text", "alt_text",
    )
    _DISCOVERY_IDENTITY_FIELDS = (
        "candidate_id", "discovery_image_url", "engine", "query",
    )

    def _aplicar_memo(cand: dict, memo: dict) -> None:
        identity = {
            campo: cand[campo]
            for campo in _DISCOVERY_IDENTITY_FIELDS
            if campo in cand
        }
        for campo in _ENRICHMENT_MEMO_FIELDS:
            if campo in memo:
                cand[campo] = memo[campo]
        # Defesa estrutural contra um memo legado ou uma futura ampliação
        # acidental da lista de campos enriquecidos.
        cand.update(identity)

    def _guardar_memo(cand: dict, chave: str | None = None) -> None:
        cache_memo[chave or _memo_key(cand)] = {
            campo: cand[campo] for campo in _ENRICHMENT_MEMO_FIELDS if campo in cand
        }

    pendentes: list[dict] = []
    for cand in candidates:
        memo = cache_memo.get(_memo_key(cand))
        if memo is not None:
            _aplicar_memo(cand, memo)
            continue
        pendentes.append(cand)
    pendentes_ids = {id(cand) for cand in pendentes}

    # CAPACIDADE REAL do resolver (P0 da revisao 4). `capacity` é "quantas
    # imagens FORTES e DISTINTAS o post precisa". Contar apenas
    # `source_resolution == "verified_page"` ainda parava cedo demais: verified_page
    # prova que a imagem ESTA naquela pagina, nao que ela é relevante para o
    # subject (o evidence_score vem depois) nem que o frame é distinto (o pHash
    # vem depois). Com capacity=1, um candidato A que resolvia a origem e DEPOIS
    # era rejeitado por relevância dispensava B e C — que podiam ser a imagem
    # certa. O pipeline agora roda POR CANDIDATO (resolver -> evidencia -> pHash)
    # e a capacidade só conta forte + frame distinto.
    from .media.visual_hash import image_hashes, similar_image_pairs

    hashes_locais: dict[str, str] = {}
    existing_urls = [str(url).strip() for url in (existing_media_urls or ()) if str(url).strip()]
    existing_hashes: dict[str, Any] = {}
    if existing_media_phashes:
        try:
            import imagehash

            existing_hashes.update({
                str(url): imagehash.hex_to_hash(str(value))
                for url, value in existing_media_phashes.items()
                if str(url).strip() and str(value).strip()
            })
        except (ImportError, ValueError):
            existing_hashes = {}
    if existing_urls:
        try:
            missing_urls = [url for url in existing_urls if url not in existing_hashes]
            existing_hashes.update(image_hashes(missing_urls, url_policy=url_policy))
        except Exception:  # noqa: BLE001 - pHash é fail-soft
            existing_hashes = {}

    def _phash_obj_de(url: str) -> Any:
        chave = str(url or "")
        if chave and chave not in hashes_locais:
            try:
                hashes_locais.update(image_hashes([chave], url_policy=url_policy))
            except Exception:  # noqa: BLE001 - pHash é fail-soft
                pass
        return hashes_locais.get(chave)

    def _fortes_distintos() -> int:
        fortes = [
            dict(forte)
            for forte in aprovados
            if (forte.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
        ]
        if not fortes:
            return 0
        from .media.visual_hash import canonical_visual_representatives
        return len(canonical_visual_representatives(fortes, hashes=hashes_locais))

    def _duplicates_existing(url: str, phash: Any) -> bool:
        if not url or phash is None or not existing_hashes:
            return False
        if url in existing_hashes:
            return True
        combined = {**existing_hashes, url: phash}
        return any(
            url_a == url or url_b == url
            for url_a, url_b, _distance in similar_image_pairs(
                list(combined), hashes=combined
            )
        )

    def _blocked_by_history(cand: dict) -> bool:
        direct_image_url = str(cand.get("direct_image_url") or "").strip()
        source_page_url = str(
            cand.get("source_page_url") or cand.get("source") or ""
        ).strip()
        return bool(
            direct_image_url in (excluded_urls or set())
            or source_page_url in (excluded_source_page_urls or set())
            or hashlib.sha256(direct_image_url.encode("utf-8")).hexdigest() in (excluded_url_hashes or set())
            or hashlib.sha256(source_page_url.encode("utf-8")).hexdigest() in (excluded_source_page_url_hashes or set())
        )

    def _classificar(cand: dict) -> None:
        """Evidência + proveniência + pHash de UM candidato (fase por candidato)."""
        cand["subject"] = subject
        blocked_fingerprints = excluded_fingerprints or set()
        candidate_fingerprints = {
            str(cand.get("phash") or ""),
            str(cand.get("sha256") or ""),
            str(cand.get("visual_group_id") or ""),
        }
        if (
            _blocked_by_history(cand)
            or blocked_fingerprints.intersection(candidate_fingerprints)
        ):
            cand["rejected_reason"] = "previously_rejected_candidate"
            cand["evidence"] = {"verdict": "previously_rejected_candidate", "gate": "history", "score": 0}
            cand["evidence_score"] = 0
            rejeitados.append(cand)
            _guardar_memo(cand)
            return
        if cand.get("capacity_deferred"):
            # NÃO é rejeição: nada foi verificado contra este candidato, ele
            # apenas deixou de ser necessário. Contagem própria (deferidos) para
            # a telemetria distinguir "já tínhamos material suficiente" de
            # "investigado e rejeitado".
            cand["evidence"] = {
                "subject": subject, "score": 0, "verdict": "capacity_met",
                "gate": "capacity", "matched": [], "needs_vision": False,
                "reason": "capacidade do post já atendida; candidato não investigado",
            }
            cand["evidence_score"] = 0
            cand["needs_vision"] = False
            deferidos.append(cand)
            _guardar_memo(cand)
            return
        if not cand.get("usable"):
            # A known avatar host is prohibited by role, not by subjective relevance.
            prohibited = cand.get("rejected_reason") == "noise_domain" and v1_visual_fallback and media_source_policy == "credit_only"
            cand["evidence"] = {
                "subject": subject, "score": 0,
                "verdict": "noise_domain" if prohibited else "unresolved_source",
                "gate": "policy" if prohibited else "provenance", "matched": [], "needs_vision": False,
                "reason": cand.get("rejected_reason") or "candidato sem origem",
            }
            cand["evidence_score"] = 0
            cand["needs_vision"] = False
            rejeitados.append(cand)
            _guardar_memo(cand)
            return
        if verify and media_source_policy != "credit_only":
            veredito = prevalidated_sources.pop(id(cand), None)
            if veredito is None:
                veredito = validate_discovered_candidate(
                    cand,
                    cache=cache_paginas,
                    cache_html=cache_html,
                    subject=subject,
                    url_policy=url_policy,
                    audit=(
                        lambda finding: append_telemetry(
                            root, "remote_url_audit", url_domain=diagnostic_url_domain(finding.url), reason=finding.reason
                        )
                    ) if root is not None else None,
                )
            cand["valid"] = bool(veredito["valid"])
            cand["valid_reason"] = str(veredito.get("reason") or "")
            cand["source_verification_reason_code"] = str(
                veredito.get("reason_code") or ""
            )
            cand["source_verification_recoverable"] = bool(
                veredito.get("recoverable")
            )
            cand["failure_stage"] = str(veredito.get("failure_stage") or "")[:48]
            cand["failure_kind"] = str(veredito.get("failure_kind") or "")[:48]
            cand["http_status"] = int(veredito.get("http_status") or 0)
            cand["retry_same_source"] = bool(veredito.get("retry_same_source"))
            cand["verification_stage"] = str(
                veredito.get("verification_stage") or ""
            )
            cand["verification_elapsed_ms"] = max(
                0.0, float(veredito.get("verification_elapsed_ms") or 0.0)
            )
            cand["source_comparison_proved"] = bool(
                veredito.get("source_comparison_proved")
            )
            cand["images_in_page"] = int(veredito.get("images_in_page") or 0)
            cand["verification_level"] = str(veredito.get("verification_level") or "")
            cand["verification_status"] = str(veredito.get("verification_status") or "unverified")
            cand["comparisons_attempted"] = int(veredito.get("comparisons_attempted") or 0)
            cand["assets_considered"] = int(veredito.get("assets_considered") or 0)
            cand["verification_reason"] = str(veredito.get("reason") or "")
            matched = str(veredito.get("matched_image_url") or "").strip()
            if matched:
                cand["discovery_image_url"] = cand.get("discovery_image_url") or cand.get("direct_image_url")
                cand["matched_image_url"] = matched
                cand["direct_image_url"] = matched
                cand["canonical_source_asset"] = True
        pagina = str(cand.get("source_page_url") or "")
        nome = unquote(str(cand.get("direct_image_url") or "").split("?")[0].rsplit("/", 1)[-1])
        ctx = (
            source_context(cache_html.get(pagina, ""), str(cand.get("direct_image_url") or ""),
                           base_url=pagina)
            if pagina
            else {}
        )
        pontos = evidence_score(
            subject,
            filename=nome,
            og_title=ctx.get("og_title", ""),
            page_title=ctx.get("page_title", ""),
            alt_original=ctx.get("alt_original", ""),
            figcaption=ctx.get("figcaption", ""),
            heading=ctx.get("heading", ""),
            page_url=pagina or (str(cand.get("direct_image_url") or "") if media_source_policy == "credit_only" else ""),
            query=termo,
            source_page_present=bool(pagina) and media_source_policy != "credit_only",
            image_in_source=bool(cand.get("valid")),
            source_verification_reason=str(
                cand.get("source_verification_reason_code") or ""
            ),
            source_verification_recoverable=bool(
                cand.get("source_verification_recoverable")
            ),
            source_comparison_proved=bool(cand.get("source_comparison_proved")),
            allow_credit_only=media_source_policy == "credit_only",
            credit_text=str(cand.get("credit_text") or ""),
        )
        if v1_visual_fallback and media_source_policy == "credit_only":
            # URL, credit and source text are not proof of the pixels.
            # Carry both discovered and library assets to actual APPLY vision.
            pontos = {
                **pontos, "verdict": "vision_pending", "gate": "vision",
                "needs_vision": True, "reason_code": "origin_unknown",
                "reason": "sem evidência textual suficiente; avaliar pixels",
            }
        cand["evidence"] = pontos
        cand["evidence_score"] = pontos["score"]
        cand["needs_vision"] = bool(pontos["needs_vision"])
        cand["source_context_used"] = bool(ctx)
        # Estratégia C (registry oficial): imagem servida por domínio do próprio
        # publisher/estúdio é proveniência mais forte — vira desempate na
        # ordenação e evidência auditável no JSON.
        cand["official_source"] = official_source(
            str(cand.get("direct_image_url") or ""), subject
        )
        if pontos["verdict"] in ("deterministic_match", "ambiguous", "credit_only_accepted"):
            # pHash imediato: a capacidade do resolver exige frame DISTINTO e,
            # sem o hash aqui, a contagem cairia para URL — o mesmo frame servido
            # por duas engines (URLs diferentes) contaria como dois fortes.
            candidate_url = str(cand.get("direct_image_url") or "")
            bruto_obj = _phash_obj_de(candidate_url)
            if bruto_obj:
                cand["phash"] = str(bruto_obj)
                if _duplicates_existing(candidate_url, bruto_obj):
                    cand["rejected_reason"] = "duplicate_existing_frame"
                    cand["evidence"] = {
                        **pontos,
                        "score": 0,
                        "local_score": 0,
                        "gate": "diversity",
                        "verdict": "duplicate_existing_frame",
                        "needs_vision": False,
                        "reason": "candidato visualmente semelhante a uma mídia já aceita no post",
                    }
                    cand["evidence_score"] = 0
                    cand["needs_vision"] = False
                    rejeitados.append(cand)
                    _guardar_memo(cand)
                    return
        if pontos.get("recoverable"):
            deferidos.append(cand)
        else:
            (aprovados if pontos["verdict"] in (
                "deterministic_match", "ambiguous", "insufficient_source_context", "credit_only_accepted", "vision_pending"
            ) else rejeitados).append(cand)
        _guardar_memo(cand)

    teto_resolver = int(capacity) if capacity and capacity > 0 else 0
    resolver = None
    if media_source_policy != "credit_only" and any(
        not str(c.get("source_page_url") or "").strip() or verify
        for c in pendentes
    ):
        try:
            from .media.source_resolver import resolve_candidate_source as resolver  # noqa: PLC0415
        except Exception:  # noqa: BLE001 - resolver é best-effort
            resolver = None

    for cand in pendentes:
        chave_original: str | None = None
        if _blocked_by_history(cand):
            _classificar(cand)
            continue
        if media_source_policy == "credit_only":
            cand["valid"] = True
            cand["source_page_verified"] = False
            cand["source_verification_status"] = "credit_only"
            cand["source_verification_category"] = "credit_only_policy"
            cand["source_verification_reason_code"] = "site_assumed_responsibility"
            _classificar(cand)
            continue
        sem_origem = not str(cand.get("source_page_url") or "").strip()
        source_before_resolution = str(cand.get("source_page_url") or "").strip()
        needs_alternative_source = sem_origem
        if source_before_resolution and verify:
            preflight = validate_discovered_candidate(
                cand,
                cache=cache_paginas,
                cache_html=cache_html,
                subject=subject,
                url_policy=url_policy,
                audit=(
                    lambda finding: append_telemetry(
                        root, "remote_url_audit", url_domain=diagnostic_url_domain(finding.url), reason=finding.reason
                    )
                ) if root is not None else None,
            )
            prevalidated_sources[id(cand)] = preflight
            needs_alternative_source = not bool(preflight.get("valid"))
        if needs_alternative_source and resolver is not None:
            if teto_resolver and _fortes_distintos() >= teto_resolver:
                # Capacidade JÁ atendida por fortes distintos: não investiga
                # candidato que não é necessário (economia de rede/latência —
                # o gate não é afrouxado, o candidato só não vira rejeição).
                cand["capacity_deferred"] = True
                cand["rejected_reason"] = "capacity_met"
                _classificar(cand)
                continue
            chave_original = _memo_key(cand)
            # O verifier é a MESMA validação determinística: o resolver testa as
            # páginas em ordem e fica com a primeira que realmente contém a
            # imagem (antes ele devolvia a primeira e o candidato era rejeitado
            # mesmo havendo uma segunda página válida).
            try:
                resolvido = resolver(
                    cand,
                    subject,
                    verifier=lambda c: validate_discovered_candidate(
                        c,
                        cache=cache_paginas,
                        cache_html=cache_html,
                        subject=subject,
                        url_policy=url_policy,
                        audit=(
                            lambda finding: append_telemetry(
                                root, "remote_url_audit", url_domain=diagnostic_url_domain(finding.url), reason=finding.reason
                            )
                        ) if root is not None else None,
                    ),
                )
            except Exception:  # noqa: BLE001 - resolver é best-effort
                resolvido = cand
            if str(resolvido.get("source_page_url") or "").strip():
                resolvido["usable"] = True
                resolvido["discovery_only"] = False
                resolvido.pop("rejected_reason", None)
                cand.clear()
                cand.update(resolvido)
                matched = str(cand.get("matched_image_url") or "").strip()
                if matched:
                    cand["discovery_image_url"] = cand.get("discovery_image_url") or cand.get("direct_image_url")
                    cand["direct_image_url"] = matched
                    cand["canonical_source_asset"] = True
            if str(cand.get("source_page_url") or "").strip() != source_before_resolution:
                prevalidated_sources.pop(id(cand), None)
            # O memo fica sob a chave ORIGINAL (sem origem): é a chave que o
            # próximo enriquecimento do MESMO candidato vai usar.
            _guardar_memo(cand, chave_original)
        _classificar(cand)
        if chave_original:
            # ALIAS da chave original, agora com o resultado COMPLETO
            # (evidence/evidence_score/phash): a gravação acima acontecia ANTES da
            # classificação e guardava uma entrada sem `evidence.verdict` — se o
            # mesmo candidato bruto reaparecesse sem origem, o memo incompleto
            # fazia o pipeline pular o processamento e o candidato terminava
            # rejeitado por "não verificado".
            _guardar_memo(cand, chave_original)

    # Candidatos que vieram do memo (não reprocessados) entram no resultado pela
    # MESMA decisão registrada — o memo é o resultado, não um atalho.
    for cand in candidates:
        if id(cand) in pendentes_ids:
            continue
        verdict = str((cand.get("evidence") or {}).get("verdict") or "")
        if cand.get("capacity_deferred"):
            deferidos.append(cand)
        elif (cand.get("evidence") or {}).get("recoverable"):
            deferidos.append(cand)
        elif verdict in ("deterministic_match", "ambiguous", "insufficient_source_context", "credit_only_accepted", "vision_pending"):
            aprovados.append(cand)
        else:
            rejeitados.append(cand)
    # Fase 13 / ordem da busca: o que JÁ está na biblioteca vem antes de custo
    # novo (imagem validada e hospedada não precisa ser baixada nem enviada de
    # novo). Depois domínio oficial, depois score de evidência.
    if root is not None:
        try:
            from .media.library_index import find_by_source_url, find_similar

            for cand in aprovados:
                if (cand.get("evidence") or {}).get("verdict") == "vision_pending":
                    continue
                url_cand = str(cand.get("direct_image_url") or "")
                ja = find_by_source_url(root, url_cand) or (
                    find_similar(root, str(cand.get("phash") or ""))
                    if cand.get("phash")
                    else None
                )
                cand["already_in_library"] = bool(ja)
                if ja and ja.get("media_id"):
                    cand["media_library_id"] = ja.get("media_id")
                    cand["library_media_id"] = ja.get("media_id")
        except Exception:  # noqa: BLE001 - índice é otimização
            pass

    aprovados.sort(
        key=lambda c: (
            bool(c.get("already_in_library")),
            bool(c.get("official_source")),
            c["evidence_score"],
        ),
        reverse=True,
    )

    # Fase 12: pHash ANTES da seleção/upload. Chamado SEMPRE (inclusive com um
    # único aprovado): a contagem de capacidade usa pHash global entre engines e
    # sem hash ela cai para URL — o mesmo frame servido por 2 engines (URLs
    # diferentes) contaria como 2 frames distintos.
    from .media.evidence import dedupe_by_phash

    vision_pending_ids = {
        id(cand) for cand in aprovados
        if (cand.get("evidence") or {}).get("verdict") == "vision_pending"
    }
    if vision_pending_ids:
        # dedupe_by_phash downloads missing hashes; do not fetch provisionals
        # here. APPLY's bounded downloader and final pHash check own them.
        verified, rejeitados = dedupe_by_phash(
            [cand for cand in aprovados if id(cand) not in vision_pending_ids],
            rejeitados, hashes=hashes_locais,
        )
        retained_ids = vision_pending_ids | {id(cand) for cand in verified}
        aprovados = [cand for cand in aprovados if id(cand) in retained_ids]
    else:
        aprovados, rejeitados = dedupe_by_phash(aprovados, rejeitados, hashes=hashes_locais)

    # Funil de yield POR ENGINE (documento, seção 15): o indicador de sucesso não
    # é "quantas imagens o Bing devolveu", e sim quantas atravessaram
    # descoberta -> origem verificada -> relevância. Com isso o agente passa a
    # escolher provider por yield medido, não por preferência fixa.
    if root is not None:
        try:
            from .observability import append_telemetry

            funil: dict[str, dict[str, int]] = {}
            for cand in aprovados + rejeitados:
                eng = str(cand.get("engine") or "unknown")
                linha = funil.setdefault(
                    eng, {"discovered": 0, "verified": 0, "subject_match": 0,
                          "credit_only_accepted": 0, "approved": 0, "selected": 0, "deferred": 0},
                )
                linha["discovered"] += 1
                if cand.get("valid") and cand.get("provenance_mode") != "credit_only":
                    linha["verified"] += 1
                verdict = str((cand.get("evidence") or {}).get("verdict") or "")
                if verdict == "deterministic_match":
                    linha["subject_match"] += 1
                elif verdict == "credit_only_accepted":
                    linha["credit_only_accepted"] += 1
            for cand in deferidos:
                # Não investigado != reprovado: o funil conta em campo próprio.
                eng = str(cand.get("engine") or "unknown")
                funil.setdefault(
                    eng, {"discovered": 0, "verified": 0, "subject_match": 0,
                          "credit_only_accepted": 0, "approved": 0, "selected": 0, "deferred": 0},
                )["deferred"] += 1
            for cand in aprovados:
                linha = funil[str(cand.get("engine") or "unknown")]
                linha["approved"] += 1
                # `selected` is retained as a telemetry compatibility alias;
                # `approved` is the accurate name (final application is
                # reported by media_funnel/upload with the same candidate ID).
                linha["selected"] += 1
            for eng, linha in funil.items():
                append_telemetry(root, "media_engine_yield", engine=eng, **linha)
        except Exception:  # noqa: BLE001 - telemetria nunca quebra a busca
            pass
    if root is not None and emit_terminal:
        try:
            from .observability import append_telemetry
            from .media.diagnostics import sanitize_candidate_diagnostic
            for status, grupo in (("ACCEPTED", aprovados), ("REJECTED", rejeitados), ("DEFERRED", deferidos)):
                for cand in grupo:
                    diagnostic = sanitize_candidate_diagnostic(
                        cand, role=role, attempt_id=attempt_id
                    )
                    append_telemetry(
                        root, "media_candidate_terminal",
                        post_id=int(post_id) if post_id else None,
                        query=str(cand.get("query") or termo or ""),
                        subject=str(subject or ""),
                        image_domain=diagnostic_url_domain(cand.get("direct_image_url")),
                        source_domain=diagnostic_url_domain(cand.get("source_page_url")),
                        status=status,
                        reason_code=diagnostic["verdict"],
                        verification_level=str(cand.get("verification_level") or ""),
                        **diagnostic,
                    )
            discovered_ids = [str(c["candidate_id"]) for c in candidates]
            terminal_ids = [str(c["candidate_id"]) for group in (aprovados, rejeitados, deferidos) for c in group]
            discovered_counts = {
                candidate_id: discovered_ids.count(candidate_id)
                for candidate_id in set(discovered_ids)
            }
            terminal_counts = {
                candidate_id: terminal_ids.count(candidate_id)
                for candidate_id in set(terminal_ids)
            }
            missing_ids = sorted(set(discovered_ids) - set(terminal_ids))
            duplicate_discovered_ids = sorted(
                candidate_id for candidate_id, count in discovered_counts.items() if count > 1
            )
            duplicate_terminal_ids = sorted(
                candidate_id for candidate_id, count in terminal_counts.items() if count > 1
            )
            if (
                len(discovered_ids) != len(set(discovered_ids))
                or len(terminal_ids) != len(set(terminal_ids))
                or set(discovered_ids) != set(terminal_ids)
            ):
                append_telemetry(
                    root, "media_funnel_invariant_violation",
                    post_id=int(post_id) if post_id else None,
                    discovered=len(discovered_ids), terminal=len(terminal_ids),
                    missing=missing_ids[:20],
                    duplicate_terminals=len(terminal_ids) - len(set(terminal_ids)),
                    duplicate_terminal_ids=duplicate_terminal_ids[:20],
                    duplicate_discovered_ids=duplicate_discovered_ids[:20],
                    discovered_ids=discovered_ids[:20],
                    terminal_ids=terminal_ids[:20],
                )
                raise MediaFunnelInvariantError("media candidate conservation violated")
        except WorkflowError:
            raise
        except Exception:  # noqa: BLE001 - telemetria nunca quebra a busca
            pass
    return aprovados, rejeitados, deferidos



_APPLY_INVOCATION_ENV = "UNICORNIO_V1_APPLY_INVOCATION"
_APPLY_DEADLINE_ENV = "UNICORNIO_V1_APPLY_DEADLINE"


def _mark_apply_attempts_interrupted(root: Path, batch_file: Path, invocation: str) -> list[int]:
    """Flag only open attempts created by the child we just stopped."""
    try:
        batch = load_editorial_batch(batch_file)
    except BatchError:
        return []
    batch_id = batch["batch_id"]
    marked = []
    for item in batch["items"]:
        post_id = item["post_id"]
        for attempt in batch_directory(root, batch_id).glob(f"apply-{post_id}-*.json"):
            try:
                saved = json.loads(attempt.read_text(encoding="utf-8"))
                matches = (
                    saved.get("status") == "in_progress" and saved.get("post_id") == post_id
                    and saved.get("batch_id") == batch_id and saved.get("cycle_invocation_id") == invocation
                )
            except (OSError, ValueError, AttributeError):
                continue
            if matches and _write_audit(attempt, {**saved, "deadline_interrupted": True}):
                marked.append(post_id)
    return sorted(set(marked))


def _supervise_apply_batch(args: argparse.Namespace) -> int:
    """Own the deadline outside the writer so a killed writer cannot lose it."""
    from uuid import uuid4

    invocation = start_v1_cycle_stage(args.root, "apply-batch", input_path=args.batch_file) or uuid4().hex
    command = [sys.executable, "-m", "unicornio_editor.cli", "apply-batch",
               str(args.batch_file), "--root", str(args.root)]
    if args.media_manifest is not None:
        command.extend(("--media-manifest", str(args.media_manifest)))
    if args.compact:
        command.append("--compact")
    if args.dry_run:
        command.append("--dry-run")
    env = {
        **os.environ, _APPLY_INVOCATION_ENV: invocation,
        _APPLY_DEADLINE_ENV: str(time.monotonic() + args.deadline_seconds),
    }
    with subprocess.Popen(command, env=env, start_new_session=True) as child:
        try:
            result = child.wait(timeout=args.deadline_seconds)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            if isinstance(exc, KeyboardInterrupt):
                raise
            recorded = interrupt_v1_apply(args.root, invocation, args.deadline_seconds)
            interrupted_post_ids = _mark_apply_attempts_interrupted(args.root, args.batch_file, invocation)
            print(json.dumps({
                "status": "apply_deadline_reached", "exit_code": 124,
                "invocation_id": invocation, "receipt_recorded": recorded,
                "effects": "require_reconciliation", "interrupted_post_ids": interrupted_post_ids,
            }), flush=True)
            return 124
    return result if result >= 0 else 128 - result


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command is None:
        build_parser().print_help()
        return 0
    if args.command == "editorial-cycle-finish":
        result = finish_v1_cycle(args.root, args.reason)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "apply-batch" and args.deadline_seconds is not None:
        return _supervise_apply_batch(args)
    cycle_root = getattr(args, "root", Path("."))
    cycle_ids = getattr(args, "post_ids", None) or ((args.post_id,) if args.command == "apply" else ())
    cycle_input = (
        getattr(args, "input_file", None) if args.command == "editorial-generate-batch"
        else getattr(args, "batch_file", None) if args.command in {"apply-batch", "media-resolve-batch"}
        else None
    )
    inherited_invocation = os.environ.pop(_APPLY_INVOCATION_ENV, None)
    inherited_deadline = os.environ.pop(_APPLY_DEADLINE_ENV, "")
    apply_deadline = None
    if args.command == "apply-batch" and inherited_invocation and re.fullmatch(r"[0-9a-f]{32}", inherited_invocation):
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", inherited_deadline):
            apply_deadline = float(inherited_deadline)
    if args.command == "apply-batch" and inherited_invocation:
        cycle_attempt = inherited_invocation if re.fullmatch(r"[0-9a-f]{32}", inherited_invocation) else None
    else:
        cycle_attempt = start_v1_cycle_stage(
            cycle_root, args.command, input_post_ids=cycle_ids, input_path=cycle_input,
        )

    cycle_budget_before = None
    cycle_budget_config = None

    def observed_cycle_budget():
        if not cycle_attempt or cycle_budget_config is None:
            return None
        from . import session_budget as read_session_budget

        try:
            return read_session_budget.status(cycle_root, cycle_budget_config)
        except read_session_budget.SessionBudgetError:
            return None  # Diagnostics never change a command's outcome.

    receipt_apply_timings: dict[int, int] = {}

    def cycle_result(
        result: dict | None = None, *, error_kind: str | None = None,
        failure_category: str | None = None, failure_code: str | None = None,
        http_status: int | None = None, timeout_measurements: dict | None = None,
    ) -> None:
        nonlocal cycle_attempt
        if cycle_attempt is None:
            return
        output = (result or {}).get("output") if args.command == "editorial-generate-batch" else None
        record_v1_cycle_stage(
            cycle_root, args.command, cycle_attempt, result or {}, error_kind=error_kind,
            failure_category=failure_category, failure_code=failure_code, http_status=http_status,
            exit_code=2 if error_kind else None, timeout_measurements=timeout_measurements,
            input_post_ids=cycle_ids, input_path=cycle_input,
            budget_before=cycle_budget_before, budget_after=observed_cycle_budget(),
            apply_timings_ms=receipt_apply_timings,
            output_path=Path(output) if isinstance(output, (str, Path)) and output else None,
        )
        cycle_attempt = None

    try:
        # The capability diagnostic is read-only and must see the same project
        # environment as the operational commands, but it deliberately does
        # not instantiate Config or WordPressClient.
        if args.command == "v2-hermes-media-capabilities":
            _carregar_env_do_projeto()
        if args.command == "maintenance-report":
            data = json.loads(args.report_file.read_text(encoding="utf-8"))
            posts = data.get("posts", []) if isinstance(data, dict) else data
            result = generate_report(
                posts,
                broken_urls=args.broken_url,
                min_inline_images=args.min_inline_images,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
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
                print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_default))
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
            print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_default))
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
            print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_default))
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
            print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_default))
            return 0 if result.get("status") in {"SUPPORTED", "DEGRADED", "UNVERIFIED"} else 2
        _carregar_env_do_projeto()
        config = load_config()
        cycle_budget_config = config
        cycle_budget_before = observed_cycle_budget()
        if args.command == "apply" and getattr(args, "dry_run", False):
            config = replace(config, dry_run=True)
        client = WordPressClient(config)
        if args.command == "v2-audit-pending-round":
            from .pipeline_v2.cycle_investigation import audit_pending_round_readonly

            result = audit_pending_round_readonly(args.root, client)
            print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_default))
            return 0 if result.get("status") in {
                "ok", "no_pending_round", "preauthorization_interrupted"
            } else 2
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
        elif args.command == "list-pending":
            result = client.list_pending(page=args.page, per_page=config.batch_limit)
            if args.compact:
                result = _compact_listing(result)
        elif args.command == "telemetry":
            if getattr(args, "sessions", False):
                # Por post e por sessao: o ledger do pipeline x o gasto real da
                # sessao Hermes (state.db, somente leitura).
                from .session_metrics import session_metrics

                result = session_metrics(
                    args.root,
                    state_db=getattr(args, "state_db", None),
                    job_id=(
                        getattr(args, "job_id", "")
                        or os.environ.get("HERMES_EDITORIAL_CRON_JOB_ID", "")
                    ),
                    project_root=getattr(args, "project_root", "") or str(args.root),
                    hours=int(getattr(args, "hours", 24) or 24),
                )
            else:
                from .observability import read_telemetry_summary

                result = read_telemetry_summary(
                    args.root,
                    batch_id=(getattr(args, "batch_id", "") or None),
                )
        elif args.command == "canary-preflight":
            result = _canary_preflight(client, config, args.root, list(args.post_ids))
        elif args.command == "migrate-state":
            from .workflow import migrate_legacy_state

            result = migrate_legacy_state(
                client, config, args.root,
                apply=bool(getattr(args, "apply", False)),
                limit=int(getattr(args, "limit", 0) or 0),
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
        elif args.command == "reconcile":
            from .reconcile import reconcile_state

            statuses = tuple(
                s.strip() for s in str(getattr(args, "statuses", "") or "").split(",") if s.strip()
            )
            result = reconcile_state(
                client,
                config,
                args.root,
                statuses=statuses or ("pending", "awaiting_human"),
                limit=int(getattr(args, "limit", 100) or 100),
            )
        elif args.command == "queue":
            report = build_queue_report(client, args.root)
            if args.monitor:
                # The V1 cron monitor must not inspect or preview V2.  The
                # shared queue report already applies status, cooldown and
                # quarantine rules; retain only rows that the V1 executor can
                # actually mutate.  In particular, do not call run_v2 or read
                # a V2 checkpoint here: those are separate scheduler concerns.
                report = {
                    **report,
                    "posts": [row for row in report.get("posts", []) if not row.get("v2")],
                    "unprocessed_ids": [
                        int(post_id) for post_id in report.get("unprocessed_ids", [])
                        if int(post_id) not in {
                            int(row["id"]) for row in report.get("posts", []) if row.get("v2")
                        }
                    ],
                    "eligible_rework_ids": [
                        int(post_id) for post_id in report.get("eligible_rework_ids", [])
                        if int(post_id) not in {
                            int(row["id"]) for row in report.get("posts", []) if row.get("v2")
                        }
                    ],
                    "v2_eligible_ids": [],
                }
                rate_limit_marker = _editorial_rate_limit_monitor_marker(args.root, report)
                if rate_limit_marker:
                    print(rate_limit_marker)
                    return 0
                # Linha estavel hasheada pelo cron do Hermes (--monitor-script):
                # so muda quando ha trabalho elegivel real, nunca a cada tick.
                print(_monitor_line(report, None, include_liveness=True))
                return 0
            result = _compact_queue(report) if args.compact else report
        elif args.command == "cards":
            from . import session_budget

            # HARD STOP de sessao: orcamento de CONTEXTO estourado (ou teto de
            # posts tocados esgotado) encerra a sessao ANTES de montar qualquer
            # card — a sessao nao pode "gastar so mais um pouquinho". Sem isso era
            # possivel o estado remaining_posts=1 + context_budget_exceeded=true
            # ainda devolver outro card, contrariando a propria documentacao.
            orcamento = session_budget.status(args.root, config)
            cycle_budget_before = orcamento
            motivo = session_budget.stop_reason(args.root, config)
            per_page = config.max_posts_per_run if args.limit is None else int(args.limit)
            if orcamento["remaining_posts"] is not None:
                reserved_remaining = int(
                    orcamento.get(
                        "posts_reserved_capacity_count",
                        orcamento.get("posts_reserved_count", 0),
                    )
                    or 0
                )
                available_posts = int(orcamento["remaining_posts"]) + reserved_remaining
                per_page = min(per_page, available_posts)
            if motivo:
                result = {
                    "count": 0,
                    "cards": [],
                    "stop": motivo,
                    "error_code": "budget_exhausted",
                }
                if args.compact:
                    _write_audit(args.root / "work" / "cards.latest.json", result)
            else:
                result = (
                    build_cards(
                        client, config, args.root, per_page=per_page,
                        **({"exclude_post_ids": args.exclude_post_id} if args.exclude_post_id else {}),
                    )
                    if per_page > 0
                    else {"count": 0, "cards": []}
                )
                # Reserve UNCERTAIN second-pass slots before prepare/provider/media.
                # A card is only offered to the orchestrator after the atomic
                # session ledger claim succeeds.
                reserved = 0
                reserved_cards = []
                for card in result.get("cards", []):
                    if not card.get("uncertain_second_pass_eligible"):
                        reserved_cards.append(card)
                        continue
                    allowed, _projection = session_budget.reserve_touch(
                        args.root,
                        int(card["id"]),
                        config,
                        owner_id=session_budget.current_owner_id(),
                    )
                    if allowed:
                        reserved += 1
                        reserved_cards.append(card)
                result["cards"] = reserved_cards
                result["count"] = len(reserved_cards)
                result["uncertain_second_pass_reserved"] = reserved
                if args.compact:
                    # Auditoria completa em arquivo; terminal so com a acao por post.
                    _write_audit(args.root / "work" / "cards.latest.json", result)
                    result = _compact_cards(result)
            result["session"] = session_budget.status(args.root, config)
            result["session"]["uncertain_second_pass_eligible"] = int(
                result.get("uncertain_second_pass_eligible", 0) or 0
            )
            result["session"]["uncertain_second_pass_reserved"] = int(
                result.get("uncertain_second_pass_reserved", 0) or 0
            )
        elif args.command == "prepare":
            result = prepare_post(client, args.root, args.post_id, config=config)
            if args.compact:
                prepared_file = args.root / "backups" / str(args.post_id) / "prepared.json"
                prepared_file.parent.mkdir(parents=True, exist_ok=True)
                prepared_file.write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                result = {
                    "post_id": result["post_id"],
                    "status": result["status"],
                    "backup": result["backup"],
                    "prepared": str(prepared_file),
                    "word_count": _html_word_count(result.get("cleaned_html", "")),
                    "original_link": result.get("original_link"),
                    "wordpress_changed": False,
                }
        elif args.command == "prepare-batch":
            result = prepare_batch(
                client,
                config,
                args.root,
                args.post_ids,
                batch_id=args.batch_id or None,
            )
        elif args.command == "editorial-generate-batch":
            from .editorial_provider import (
                complete_editorial_backoff,
                generate_editorial_batch,
            )

            batch_id = ""
            try:
                batch_id = str(json.loads(args.input_file.read_text(encoding="utf-8")).get("batch_id") or "")
            except (OSError, ValueError):
                pass
            previous_batch = os.environ.get("UNICORNIO_BATCH_ID")
            previous_stage = os.environ.get("UNICORNIO_BATCH_STAGE")
            if batch_id:
                os.environ["UNICORNIO_BATCH_ID"] = batch_id
            os.environ["UNICORNIO_BATCH_STAGE"] = "editorial"
            try:
                result = generate_editorial_batch(
                    args.input_file,
                    api_key=config.editorial_api_key,
                    base_url=config.editorial_base_url,
                    model=config.editorial_model,
                    timeout=max(config.http_timeout, 30.0),
                    min_confidence=config.min_relevance_confidence,
                    root=args.root,
                    output_path=args.output,
                    provider=getattr(config, "editorial_provider", "auto"),
                    hermes_command=getattr(config, "hermes_command", "hermes"),
                    hermes_model=getattr(config, "hermes_model", ""),
                    hermes_timeout=getattr(config, "hermes_timeout", config.http_timeout),
                    media_source_policy=str(getattr(config, "media_source_policy", "strict")),
                    emit_media_input=True,
                    defer_backoff_clear=True,
                )
            finally:
                if previous_batch is None:
                    os.environ.pop("UNICORNIO_BATCH_ID", None)
                else:
                    os.environ["UNICORNIO_BATCH_ID"] = previous_batch
                if previous_stage is None:
                    os.environ.pop("UNICORNIO_BATCH_STAGE", None)
                else:
                    os.environ["UNICORNIO_BATCH_STAGE"] = previous_stage
        elif args.command == "apply-batch":
            batch = load_editorial_batch(args.batch_file)
            cycle_ids = [row["post_id"] for row in batch["items"]]
            batch = resolve_batch_editorial_defaults(client, batch, root=args.root, config=config)
            media_manifest = getattr(args, "media_manifest", None)
            if media_manifest is None:
                candidate_manifest = args.batch_file.with_name("media.manifest.json")
                media_manifest = candidate_manifest if candidate_manifest.is_file() else None
            media_assembly = None
            if media_manifest is not None:
                batch, media_assembly = merge_media_manifest_into_editorial(
                    batch,
                    media_manifest,
                    media_source_policy=str(getattr(config, "media_source_policy", "strict")),
                )
                _write_audit(
                    args.batch_file.with_name("editorial.resolved.json"), batch
                )
            if args.dry_run:
                config = replace(config, dry_run=True)
            result = _apply_editorial_batch(
                client,
                config,
                args.root,
                batch,
                dry_run=bool(args.dry_run),
                compact=bool(args.compact),
                cycle_invocation=cycle_attempt,
                apply_deadline=apply_deadline,
                receipt_apply_timings=receipt_apply_timings if cycle_attempt else None,
            )
            if media_assembly is not None:
                result["media_plan_assembly"] = media_assembly
        elif args.command == "checklist":
            from .eligibility import resolve_post_eligibility

            payload = json.loads(args.editorial_file.read_text(encoding="utf-8"))
            editorial = validate_editorial(
                payload,
                min_confidence=config.min_relevance_confidence,
                media_source_policy=str(getattr(config, "media_source_policy", "strict")),
            )
            post = client.get_post(args.post_id)
            if editorial["site_relevance"]["decision"] == "process":
                editorial = resolve_editorial_defaults(editorial, post)
            backup = SnapshotStore(args.root).save(args.post_id, post)
            content, trailer, trailer_status = compose_final_content(
                editorial, config, original_link_of(post), root=args.root
            )
            editorial = attach_trailer_audit(
                editorial, trailer, search_status=trailer_status, root=args.root
            )
            is_v2 = resolve_post_eligibility(post, args.root).is_v2
            result = run_pre_publish_checklist(
                post=post,
                editorial=editorial,
                content=content,
                backup_path=backup,
                config=config,
                client=client,
                v1_visual_featured=True,
                technical_cover_only=config.v1_original_cover_only and not is_v2,
                v1_media_quota=not is_v2,
            )
            result["trailer"] = trailer
            result["trailer_search_status"] = trailer_status
            if args.compact:
                result = _compact_checklist(result)
        elif args.command == "publish":
            result = publish_post(client, config, args.root, args.post_id)
        elif args.command == "media-search":
            items = client.search_media(args.termo, per_page=args.limit)
            result = [_media_search_item(item) for item in items]
        elif args.command == "media-similar":
            from .media.visual_hash import similar_image_pairs

            pares = similar_image_pairs(args.urls, threshold=args.threshold)
            result = {
                "threshold": args.threshold,
                "imagens_comparadas": len(args.urls),
                "pares_mesmo_frame": [
                    {"a": a, "b": b, "distancia": d} for a, b, d in pares
                ],
                "veredito": "REPETIDAS" if pares else "todas distintas",
            }
        elif args.command == "media-search-web":
            from .media.search import search_web_images
            from .observability import append_telemetry

            # P0/P1 (auditoria de contexto):
            #  * o subject é resolvido ANTES da busca (o termo digitado é só a query);
            #  * a Media Library/índice local é consultada ANTES da web: imagem já
            #    validada é REUSO (proveniência registrada), e só o déficit
            #    restante vai para os engines;
            #  * a busca é ADAPTATIVA por déficit: ``--needed N`` (o "faltam N
            #    imagens" do card) é a meta de CAPACIDADE — encerra assim que
            #    houver N candidatos FORTES distintos e só expande entre engines
            #    enquanto faltar capacidade (nunca mais 10 fixos);
            #  * o stdout é COMPACTO (só o que o agente pode usar); o JSON
            #    completo vai para work/search/<chave>.json (auditoria).
            subject_alvo = args.termo
            post_id_ref = int(getattr(args, "post_id", 0) or 0)
            if post_id_ref:
                try:
                    from .media.evidence import post_subjects

                    post_ref = client.get_post(post_id_ref)
                    titulo_ref = post_ref.get("title")
                    conteudo_ref = post_ref.get("content") or {}
                    subs = post_subjects(
                        title=(titulo_ref or {}).get("raw", "") if isinstance(titulo_ref, dict) else str(titulo_ref or ""),
                        content_html=(conteudo_ref.get("raw") or "") if isinstance(conteudo_ref, dict) else "",
                    )
                    if subs:
                        subject_alvo = str(subs[0]["subject"])
                except Exception:  # noqa: BLE001 - sem post, segue com o termo
                    pass

            needed = int(getattr(args, "needed", 0) or 0)
            if needed <= 0:
                needed = max(1, int(getattr(args, "limit", 10) or 1))

            # Media Library/índice local PRIMEIRO (P1): só o que falta vai à web.
            reuso = _reuse_from_library(client, args.root, subject_alvo, limit=needed)
            needed_web = max(0, needed - len(reuso))

            memo: dict = {}
            _frames_fortes: set[str] = set()
            _frames_ambiguos: set[str] = set()

            def _avaliar_capacidade(novos: list[dict]) -> int:
                """Frames FORTES distintos já aceitos (o que encerra a busca).

                Ambíguo NÃO encerra a busca: quando os candidatos são fracos ou
                ambíguos o pipeline EXPANDE para as outras engines (a visão
                continua disponível para o caso ambíguo — nunca para cortar
                custo às custas do gate).
                """
                try:
                    aprovados_lote, _rej, _def = _enriquecer_candidatos(
                        novos,
                        subject=subject_alvo,
                        termo=args.termo,
                        verify=bool(getattr(args, "verify", True)),
                        capacity=needed_web,
                        enriched_cache=memo,
                        post_id=post_id_ref,
                        emit_terminal=False,
                        url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
                        media_source_policy=str(getattr(config, "media_source_policy", "strict")),
                        v1_visual_fallback=True,
                    )
                except Exception:  # noqa: BLE001 - aceite nunca derruba a busca
                    return len(_frames_fortes)
                for aprovado in aprovados_lote:
                    chave_frame = str(
                        aprovado.get("phash") or aprovado.get("direct_image_url") or ""
                    )
                    if (aprovado.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}:
                        _frames_fortes.add(chave_frame)
                    else:
                        _frames_ambiguos.add(chave_frame)
                return len(_frames_fortes)

            candidates: list[dict] = []
            relatorios_engine: dict[str, dict[str, Any]] = {}
            if needed_web > 0:
                candidates = search_web_images(
                    args.termo,
                    size=args.size,
                    ratio=args.ratio,
                    # Capacidade + 1 folga por engine: a PARADA é a capacidade
                    # aceita (frames fortes), não uma cota fixa de 10 candidatos.
                    limit=needed_web + 1,
                    engine=getattr(args, "engine", "auto"),
                    accept=_avaliar_capacidade,
                    reports=relatorios_engine,
                )
                _emit_engine_health(args.root, relatorios_engine, query=args.termo)
            engines_queried = sorted(
                {str(c.get("engine") or "") for c in candidates if c.get("engine")}
            )
            if needed_web > 0 and not candidates:
                # Possivel bloqueio/rate-limit do Google em producao: registrar
                # para o operador distinguir "nao ha imagem" de "busca falhou".
                append_telemetry(
                    args.root, "media_search_empty",
                    query=args.termo,
                    size_filter=f"{args.size}|{args.ratio}",
                )
            else:
                for candidate in candidates:
                    direct_url = str(candidate.get("direct_image_url") or "")
                    append_telemetry(
                        args.root,
                        "media_funnel",
                        stage="discovery",
                        status="passed",
                        post_id=post_id_ref,
                        query=args.termo,
                        subject=subject_alvo,
                        role="inline",
                        candidate_id=str(candidate.get("candidate_id") or ""),
                        source_domain=(urlparse(direct_url).hostname or "").lower(),
                        engine=str(candidate.get("engine") or "unknown"),
                    )
            aprovados: list[dict] = []
            rejeitados: list[dict] = []
            deferidos: list[dict] = []
            if candidates:
                # MESMO enriquecimento do callback, agora reaproveitado pelo memo
                # (P1): sem ele cada candidato era resolvido/pontuado/hasheado 2x.
                aprovados, rejeitados, deferidos = _enriquecer_candidatos(
                    candidates,
                    subject=subject_alvo,
                    termo=args.termo,
                    verify=bool(getattr(args, "verify", True)),
                    root=args.root,
                    capacity=needed_web,
                    enriched_cache=memo,
                    post_id=post_id_ref,
                    url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
                    media_source_policy=str(getattr(config, "media_source_policy", "strict")),
                    v1_visual_fallback=True,
                )
            if rejeitados:
                append_telemetry(
                    args.root, "media_source_rejections",
                    query=args.termo, rejected=len(rejeitados),
                    approved=len(aprovados),
                )
            decisao_auditoria = _final_decision(
                aprovados, reuso, needed, margin=int(config.auto_score_margin)
            )
            decision_id = ""
            if post_id_ref:
                # Ledger (append-only) da decisão: os gates seguintes
                # (media-validate, apply) carregam esta decisão nos eventos, o que
                # permite medir se `auto`/`reuse` pioraram a qualidade. O id viaja
                # no stdout/plano para rastrear a decisão de CADA imagem.
                try:
                    from .observability import record_media_decision

                    selecionado = decisao_auditoria.get("select") or {}
                    decision_id = record_media_decision(
                        args.root, post_id_ref,
                        decision=str(decisao_auditoria["decision"]),
                        score_gap=decisao_auditoria.get("score_gap"),
                        query=args.termo,
                        subject=subject_alvo,
                        selected_url=str(selecionado.get("url") or ""),
                        coverage=str(decisao_auditoria.get("coverage") or ""),
                    )
                except Exception:  # noqa: BLE001 - ledger é instrumentação
                    decision_id = ""
            # Economia de mídia medível (P0/P1): quanto veio do acervo local,
            # quantas buscas web de fato aconteceram, quantos candidatos foram
            # examinados e quantos foram apenas DISPENSADOS por capacidade
            # (deferidos != rejeitados).
            append_telemetry(
                args.root, "media_search_result",
                query=args.termo,
                post_id=post_id_ref if post_id_ref else None,
                needed=needed,
                needed_web=needed_web,
                reuse=len(reuso),
                strong=sum(
                    1 for c in aprovados
                    if (c.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
                ),
                ambiguous=len(_frames_ambiguos),
                accepted=len(aprovados),
                rejected=len(rejeitados),
                deferred=len(deferidos),
                examined=len(candidates),
                engines_queried=len(engines_queried),
                decision=decisao_auditoria["decision"],
                decision_reason=str(decisao_auditoria.get("reason") or "")[:200],
                decision_id=decision_id,
                coverage=str(decisao_auditoria.get("coverage") or ""),
            )
            audit = _write_audit(
                args.root / "work" / "search" / f"{_audit_key(args.termo, post_id_ref)}.json",
                {
                    "query": args.termo,
                    "size_filter": f"{args.size}|{args.ratio}",
                    "subject": subject_alvo,
                    "needed": needed,
                    "needed_web": needed_web,
                    "reuse": reuso,
                    "engines_queried": engines_queried,
                    "count": len(aprovados),
                    "candidates": aprovados,
                    "rejected": rejeitados,
                    "rejected_count": len(rejeitados),
                    "deferred": deferidos,
                    "deferred_count": len(deferidos),
                    # Decisão + RAZÃO + scores no artefato: é assim que se
                    # verifica depois se a economia de visão/julgamento reduziu
                    # a qualidade das imagens escolhidas.
                    "decision": {
                        "kind": decisao_auditoria["decision"],
                        "reason": decisao_auditoria.get("reason"),
                        "selected": decisao_auditoria.get("select"),
                        "options": decisao_auditoria.get("options") or [],
                    },
                },
            )
            if getattr(args, "compact", True):
                result = _compact_media_search(
                    query=args.termo,
                    subject=subject_alvo,
                    needed=needed,
                    reuso=reuso,
                    aprovados=aprovados,
                    rejeitados=rejeitados,
                    engines=engines_queried,
                    audit=audit,
                    ambiguous=len(_frames_ambiguos),
                    deferred=len(deferidos),
                    margin=int(config.auto_score_margin),
                )
            else:
                result = {
                    "query": args.termo,
                    "size_filter": f"{args.size}|{args.ratio}",
                    "subject": subject_alvo,
                    "needed": needed,
                    "reuse": reuso,
                    "engines_queried": engines_queried,
                    "count": len(aprovados),
                    "candidates": aprovados,
                    "rejected": rejeitados,
                    "rejected_count": len(rejeitados),
                    "deferred": deferidos,
                    "deferred_count": len(deferidos),
                    "decision": {
                        "kind": decisao_auditoria["decision"],
                        "reason": decisao_auditoria.get("reason"),
                        "selected": decisao_auditoria.get("select"),
                        "options": decisao_auditoria.get("options") or [],
                    },
                    "audit": audit,
                }
        elif args.command == "media-search-listicle":
            from .media.search import search_web_images_batch
            from .observability import append_telemetry

            # Fase 8: a QUERY de cada item ganha o tipo de conteudo do artigo
            # ("Pluto" -> "Pluto anime"), enquanto o SUBJECT continua sendo o
            # item original — a busca fica no dominio certo e o score mede a
            # evidencia contra o que o item realmente nomeia.
            from .media.evidence import item_query

            artigo_titulo = str(getattr(args, "article_title", "") or "")
            queries_listicle = [item_query(t, artigo_titulo) or t for t in args.titulos]
            subject_por_query = {q: t for q, t in zip(queries_listicle, args.titulos)}
            # P1 (auditoria): o listicle TAMBÉM encerra a busca por ACEITOS. Sem o
            # callback o item caía no critério antigo ("usable") e uma engine com
            # candidatos estruturalmente válidos mas ruins encerrava a pesquisa
            # daquele item — Google/Yandex nunca eram consultados.
            _frames_por_item: dict[str, set[str]] = {}
            # Memo por (url+origem+subject) compartilhado entre o callback de
            # aceite e o enriquecimento final (mesmo ganho do media-search-web:
            # nada era processado duas vezes).
            _memo_listicle: dict = {}

            def _aceitar_item(novos: list[dict], query: str = "") -> int:
                item = str(query or "")
                try:
                    aprovados_lote, _rej, _def = _enriquecer_candidatos(
                        novos,
                        subject=str(subject_por_query.get(item) or item),
                        termo=item,
                        root=args.root,
                        enriched_cache=_memo_listicle,
                        url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
                        media_source_policy=str(getattr(config, "media_source_policy", "strict")),
                        v1_visual_fallback=True,
                    )
                except Exception:  # noqa: BLE001 - aceite nunca derruba a busca
                    return 0
                conjunto = _frames_por_item.setdefault(item, set())
                for aprovado in aprovados_lote:
                    if (aprovado.get("evidence") or {}).get("verdict") == "vision_pending":
                        continue
                    conjunto.add(
                        str(aprovado.get("phash") or aprovado.get("direct_image_url") or "")
                    )
                return len(conjunto)

            rows = search_web_images_batch(
                queries_listicle,
                size=args.size,
                ratio=args.ratio,
                limit=args.limit,
                engine=args.engine,
                accept=_aceitar_item,
            )
            items = []
            audit_items: list[dict] = []
            rejeitados_por_query: dict[str, list[dict]] = {}
            deferidos_por_query: dict[str, list[dict]] = {}
            missing: list[str] = []
            for row in rows:
                query = str(row["query"])
                candidates = list(row.get("candidates") or [])
                provider_health = row.get("engine_summary") or {}
                _emit_engine_health(
                    args.root, row.get("engine_reports") or {}, query=query
                )
                append_telemetry(
                    args.root,
                    "media_search_query_summary",
                    query=query[:200],
                    batch=True,
                    results_found=len(candidates),
                    completed=bool(
                        provider_health.get("capacity_reached")
                        or provider_health.get("provider_strategy_complete")
                    ),
                    provider_stop_reason=str(
                        provider_health.get("completion_reason") or "INCOMPLETE_PROVIDER"
                    ),
                    providers_reported=len(provider_health.get("reported_engines") or []),
                    providers_completed=len(provider_health.get("completed_engines") or []),
                    provider_failures=int(provider_health.get("provider_failures") or 0),
                    transient_provider_failures=int(
                        provider_health.get("transient_failures") or 0
                    ),
                    provider_failure_kinds=provider_health.get("failure_kinds") or {},
                    providers_missing=provider_health.get("missing_engines") or [],
                )
                decisao_item: dict = {}
                decision_id_item = ""
                if not candidates:
                    missing.append(query)
                    append_telemetry(
                        args.root, "media_search_empty",
                        query=query, size_filter=f"{args.size}|{args.ratio}", batch=True,
                    )
                else:
                    # Listicle: cada item/H2 roda o MESMO pipeline do artigo —
                    # origem verificada + contexto da página + score DELE.
                    # Uma imagem do item "Pluto" nunca é aceita por evidência do
                    # item "Cyberpunk".
                    subject_item = str(subject_por_query.get(query) or query)
                    candidates, rejeitados_item, deferidos_item = _enriquecer_candidatos(
                        candidates, subject=subject_item, termo=query, root=args.root,
                        enriched_cache=_memo_listicle,
                        # Cada ITEM precisa de UMA imagem: capacidade 1 pelo mesmo
                        # critério do artigo (forte + frame distinto), evitando
                        # investigar candidato que já não é necessário.
                        capacity=1,
                        post_id=(int(getattr(args, "post_id", 0)) if getattr(args, "post_id", None) else None),
                        emit_terminal=False,
                        url_policy=str(getattr(config, "remote_url_policy", "audit") or "audit"),
                        media_source_policy=str(getattr(config, "media_source_policy", "strict")),
                        v1_visual_fallback=True,
                    )
                    rejeitados_por_query[query] = rejeitados_item
                    deferidos_por_query[query] = deferidos_item
                    # Decisão POR ITEM (append-only): a lista passa a ter
                    # decisão_id por item, então o media-validate consegue dizer
                    # qual imagem do item 3 foi rejeitada e qual decisão a
                    # escolheu (`auto` com gap X, `choose`, ...).
                    decisao_item = _final_decision(
                        candidates, [], 1, margin=int(config.auto_score_margin)
                    )
                    decision_id_item = ""
                    try:
                        from .observability import record_media_decision

                        selecionado_item = decisao_item.get("select") or {}
                        decision_id_item = record_media_decision(
                            args.root,
                            int(getattr(args, "post_id", 0) or 0),
                            decision=str(decisao_item["decision"]),
                            score_gap=decisao_item.get("score_gap"),
                            query=query,
                            subject=subject_item,
                            item_index=len(audit_items),
                            selected_url=str(selecionado_item.get("url") or ""),
                            coverage=str(decisao_item.get("coverage") or ""),
                        )
                    except Exception:  # noqa: BLE001 - ledger é instrumentação
                        decision_id_item = ""
                    for candidate in candidates:
                        direct_url = str(candidate.get("direct_image_url") or "")
                        append_telemetry(
                            args.root, "media_funnel", stage="discovery", status="passed",
                            post_id=(int(getattr(args, "post_id", 0)) if getattr(args, "post_id", None) else None),
                            query=query,
                            subject=subject_item,
                            role="inline",
                            candidate_id=str(candidate.get("candidate_id") or ""),
                            source_domain=(urlparse(direct_url).hostname or "").lower(),
                            engine=str(candidate.get("engine") or "unknown"), batch=True,
                        )
                    # Economia de mídia por ITEM do listicle (mesma unidade do
                    # artigo): examinados, fortes, ambíguos e DISPENSADOS por
                    # capacidade (deferido != rejeitado). Em lote o número de
                    # engines é um proxy (1 = o item teve candidato): a contagem
                    # exata por item não existe no batch.
                    append_telemetry(
                        args.root, "media_search_result",
                        query=query, post_id=(int(getattr(args, "post_id", 0)) if getattr(args, "post_id", None) else None),
                        item_index=len(audit_items), batch=True,
                        needed=1, needed_web=1, reuse=0,
                        strong=sum(
                            1 for c in candidates
                            if (c.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
                        ),
                        ambiguous=sum(
                            1 for c in candidates
                            if (c.get("evidence") or {}).get("verdict") == "ambiguous"
                        ),
                        accepted=len(candidates),
                        rejected=len(rejeitados_item),
                        deferred=len(deferidos_item),
                        examined=len(candidates),
                        engines_queried=1 if candidates else 0,
                        decision=str(decisao_item["decision"]),
                        decision_reason=str(decisao_item.get("reason") or "")[:200],
                        decision_id=decision_id_item,
                        coverage=str(decisao_item.get("coverage") or ""),
                    )
                    if not candidates:
                        missing.append(query)
                # O browser visual não precisa de thumbnail/size; o JSON
                # editorial agora leva o veredito de evidência (subject, score,
                # verdict) para o agente escolher sem "adivinhar" relevância.
                audit_items.append(
                    {"query": query, "candidates": candidates,
                     "rejected": rejeitados_por_query.get(query, []),
                     "deferred": deferidos_por_query.get(query, []),
                     "provider_health": provider_health}
                )
                compact = [
                    {
                        "query": candidate.get("query", ""),
                        "engine": candidate.get("engine", ""),
                        "title": candidate.get("title", ""),
                        "direct_image_url": candidate.get("direct_image_url", ""),
                        "source_page_url": candidate.get("source_page_url", ""),
                        "subject": candidate.get("subject", ""),
                        "evidence_score": candidate.get("evidence_score", 0),
                        "verdict": (candidate.get("evidence") or {}).get("verdict", ""),
                        "needs_vision": candidate.get("needs_vision", False),
                    }
                    for candidate in candidates
                ]
                items.append({
                    "query": query,
                    "count": len(compact),
                    # Rastreabilidade POR ITEM: o agente copia `decision_id` para
                    # cada entrada do media_plan, então o media-validate/apply
                    # atribuem o resultado à decisão DAQUELE item (antes tudo caía
                    # na "última decisão do post").
                    "decision_id": decision_id_item,
                    "decision": str(decisao_item.get("decision") or ""),
                    "coverage": str(decisao_item.get("coverage") or ""),
                    "provider_health": provider_health,
                    "provider_stop_reason": str(
                        provider_health.get("completion_reason") or "INCOMPLETE_PROVIDER"
                    ),
                    "select": decisao_item.get("select"),
                    "options": decisao_item.get("options") or [],
                    "candidates": compact,
                })
            audit = _write_audit(
                args.root / "work" / "search" / f"listicle-{_audit_key('-'.join(queries_listicle))}.json",
                {
                    "article_title": artigo_titulo,
                    "size_filter": f"{args.size}|{args.ratio}",
                    "items": audit_items,
                },
            )
            result = {
                "requested": len(rows),
                "found": len(rows) - len(missing),
                "missing_queries": missing,
                "rejected_summary": {
                    query: _rejected_summary(rejeitados)
                    for query, rejeitados in rejeitados_por_query.items()
                    if rejeitados
                },
                "deferred_summary": {
                    query: len(deferidos)
                    for query, deferidos in deferidos_por_query.items()
                    if deferidos
                },
                "audit": audit,
                "items": items,
            }
        elif args.command == "content":
            # P2 da auditoria de contexto: `requires_content=false` precisa
            # valer ate o FIM do fluxo, nao so como conselho no card. Se o gate
            # que bloqueou o post nao pediu reescrita (midia/SEO/trailer), o
            # corpo nao entra na conversa: o comando explica o que fazer em vez
            # de despejar o artigo. `--force` existe para quando o agente DECIDE
            # reescrever o texto; post novo (sem gate de rework) segue liberado.
            componentes = []
            if not getattr(args, "force", False):
                componentes = _blocked_components(args.root, args.post_id)
            if componentes and "text" not in componentes:
                from .state import read_state

                bloqueado = False
                try:
                    bloqueado = read_state(client.get_post(args.post_id))["state"] == STATE_BLOCKED
                except Exception:  # noqa: BLE001 - sem estado confiavel, nao bloqueia
                    bloqueado = False
                if bloqueado:
                    result = {
                        "post_id": args.post_id,
                        "status": "content_not_required",
                        "component": componentes,
                        "reason": (
                            "o fix deste post e "
                            + ", ".join(componentes)
                            + ": o corpo do artigo nao e necessario"
                        ),
                        "action": (
                            "use `draft POST_ID --for-fix` e corrija SO o componente "
                            "(apply ... --merge-draft). Para reescrever o texto de "
                            "verdade, repita com --force"
                        ),
                    }
                else:
                    result = get_cleaned_content(client, args.root, args.post_id)
            else:
                result = get_cleaned_content(client, args.root, args.post_id)
        elif args.command == "media-validate":
            from .eligibility import resolve_post_eligibility

            payload = json.loads(args.editorial_file.read_text(encoding="utf-8"))
            post_title = ""
            existing_featured_id = None
            post_categories = ()
            technical_cover_only = config.v1_original_cover_only
            if args.post_id:
                post = client.get_post(args.post_id)
                title_value = post.get("title") or {}
                post_title = str(
                    title_value.get("raw") or title_value.get("rendered") or ""
                )
                existing_featured_id = int(post.get("featured_media") or 0) or None
                post_categories = post.get("categories") or ()
                technical_cover_only = technical_cover_only and not resolve_post_eligibility(post, args.root).is_v2
            if technical_cover_only:
                existing_featured_id = None
                if isinstance(payload, dict) and isinstance(payload.get("media_plan"), list):
                    payload["media_plan"] = [
                        row for row in payload["media_plan"]
                        if not (isinstance(row, dict) and row.get("is_featured"))
                    ]
            result = validate_media_plan(
                client,
                payload,
                config=config,
                root=args.root,
                post_title=post_title,
                post_id=int(args.post_id) if args.post_id else None,
                existing_featured_id=existing_featured_id,
                v1_visual_fallback=True,
                post_categories=post_categories,
            )
            # Regra do repo: detalhe completo em arquivo, stdout pequeno.
            audit = _write_audit(
                args.root / "work" / "media-validate"
                / f"{args.post_id or _audit_key(args.editorial_file.name)}.json",
                result,
            )
            # Evento de QUALIDADE. O dado AUTORITATIVO é o `decision_id`: o
            # `decision`/`score_gap` do item vêm do LEDGER, nunca do JSON do
            # agente (que pode copiar errado). Sem isso, o item AAA podia sair
            # rotulado com o `score_gap` da ÚLTIMA decisão do post. Cada item do
            # plano emite seu evento com o estado da atribuição
            # (resolved/missing/invalid); o agregado do post sai SEM rótulo de
            # decisão para não duplicar em `decision_quality`.
            try:
                from .observability import append_telemetry, attribution_of, read_media_decision_by_id

                plano = payload.get("media_plan") or []
                rejeitados_idx = {
                    int(row.get("index"))
                    for row in (result.get("rejected") or [])
                    if isinstance(row.get("index"), int)
                }
                ids_plano: list[str] = []
                estados: list[str] = []
                rotulos: list[str] = []
                for indice, item in enumerate(plano):
                    if not isinstance(item, dict):
                        continue
                    identificador = str(item.get("decision_id") or "")
                    estado = attribution_of(args.root, args.post_id or 0, identificador)
                    estados.append(estado)
                    # `decision`/`score_gap` SÓ do ledger; o texto do plano é
                    # ignorado para medição (fica no JSON como documentação).
                    do_ledger = (
                        read_media_decision_by_id(args.root, args.post_id or 0, identificador)
                        if estado == "resolved" else {}
                    )
                    if estado == "resolved" and str(do_ledger.get("decision") or ""):
                        rotulos.append(str(do_ledger["decision"]))
                    if identificador:
                        ids_plano.append(identificador)
                    append_telemetry(
                        args.root, "media_validate_result",
                        post_id=args.post_id or 0,
                        item_index=indice,
                        valid=indice not in rejeitados_idx,
                        rejected_items=1 if indice in rejeitados_idx else 0,
                        attribution=estado,
                        decision=str(do_ledger.get("decision") or ""),
                        decision_id=identificador,
                        score_gap=do_ledger.get("score_gap"),
                    )
                # Agregado do post: atribuição em PIOR CASO entre os itens
                # (invalid > missing > resolved) e `decision_scope` dizendo se o
                # plano é uniforme ou misto. `decision` fica SEMPRE vazio aqui —
                # o rótulo pertence ao item, nunca ao post.
                if not estados:
                    agregado_estado = "missing"
                elif "invalid" in estados:
                    agregado_estado = "invalid"
                elif "missing" in estados:
                    agregado_estado = "missing"
                else:
                    agregado_estado = "resolved"
                # `decision_scope` usa os RÓTULOS RESOLVIDOS no ledger (não os
                # ids): `auto + auto` é plano UNIFORME, mesmo com dois ids
                # diferentes — a versão por ids dizia "mixed" e divergia do apply.
                # Com qualquer item missing/invalid a decisão de todos não é
                # conhecida: sem scope (não se declara uniform nem mixed).
                if agregado_estado != "resolved":
                    escopo = ""
                elif len({r for r in rotulos if r}) > 1:
                    escopo = "mixed"
                else:
                    escopo = "uniform"
                append_telemetry(
                    args.root, "media_validate_result",
                    post_id=args.post_id or 0,
                    valid=result.get("valid"),
                    rejected_items=len(result.get("rejected") or []),
                    featured_status=str(
                        ((result.get("featured_vision") or [{}])[0] or {}).get("status") or ""
                    ),
                    attribution=agregado_estado,
                    decision_scope=escopo,
                    decision="",
                    score_gap=None,
                    decision_id="",
                    decision_ids=ids_plano,
                )
            except Exception:  # noqa: BLE001 - telemetria nunca derruba o CLI
                pass
            if getattr(args, "compact", True):
                result = _compact_media_validate(
                    payload, result, audit=audit, post_title=post_title
                )
        elif args.command == "vision-batch":
            from .media.vision_gate import verify_image_subject_batch

            batch = load_vision_batch(args.batch_file)
            previous_batch = os.environ.get("UNICORNIO_BATCH_ID")
            previous_stage = os.environ.get("UNICORNIO_BATCH_STAGE")
            os.environ["UNICORNIO_BATCH_ID"] = batch["batch_id"]
            os.environ["UNICORNIO_BATCH_STAGE"] = "vision"
            try:
                decisions = verify_image_subject_batch(
                    items=batch["items"],
                    api_key=config.vision_api_key,
                    base_url=config.vision_base_url,
                    model=config.vision_model,
                    timeout=float(getattr(config, "vision_timeout", config.http_timeout)),
                    total_timeout=float(
                        getattr(config, "vision_batch_timeout_seconds", 600.0)
                    ),
                    detail=config.vision_detail,
                    allow_high=True,
                    root=args.root,
                )
            finally:
                if previous_batch is None:
                    os.environ.pop("UNICORNIO_BATCH_ID", None)
                else:
                    os.environ["UNICORNIO_BATCH_ID"] = previous_batch
                if previous_stage is None:
                    os.environ.pop("UNICORNIO_BATCH_STAGE", None)
                else:
                    os.environ["UNICORNIO_BATCH_STAGE"] = previous_stage
            items: list[dict[str, Any]] = []
            for item in batch["items"]:
                candidate_id = item["candidate_id"]
                decision = decisions[candidate_id]
                cached = False
                items.append(
                    {
                        "candidate_id": candidate_id,
                        "post_id": item.get("post_id"),
                        "status": decision.get("status"),
                        "verdict": decision.get("verdict"),
                        "confidence": decision.get("confidence"),
                        "visual_type": decision.get("visual_type"),
                        "relation": decision.get("relation"),
                        "editorial_fit": decision.get("editorial_fit"),
                        "role_fit": decision.get("role_fit"),
                        "dimensions_source": decision.get("dimensions_source"),
                        "reason": decision.get("reason"),
                        "cached": cached,
                    }
                )
            full = {
                "schema_version": batch["schema_version"],
                "batch_id": batch["batch_id"],
                "items": items,
            }
            audit = _write_audit(
                args.root / "work" / "batches" / batch["batch_id"] / "vision.manifest.json",
                full,
            )
            result = {
                "schema_version": batch["schema_version"],
                "batch_id": batch["batch_id"],
                "count": len(items),
                "accepted": sum(1 for item in items if item.get("verdict") == "accept"),
                "rejected": sum(1 for item in items if item.get("verdict") == "reject"),
                "inconclusive": sum(
                    1 for item in items if item.get("verdict") == "inconclusive"
                ),
                "cached": sum(1 for item in items if item.get("cached")),
                "audit": audit,
            }
            if args.full:
                result["items"] = items
        elif args.command == "media-resolve-batch":
            batch = load_media_resolve_batch(args.batch_file)
            cycle_ids = [row["post_id"] for row in (*batch["posts"], *batch.get("rejected_posts", []))]
            previous_batch = os.environ.get("UNICORNIO_BATCH_ID")
            previous_stage = os.environ.get("UNICORNIO_BATCH_STAGE")
            os.environ["UNICORNIO_BATCH_ID"] = batch["batch_id"]
            os.environ["UNICORNIO_BATCH_STAGE"] = "media-resolve"
            try:
                result = _resolve_media_batch_dispatch(
                    client, config, args.root, batch, full=bool(args.full)
                )
            finally:
                if previous_batch is None:
                    os.environ.pop("UNICORNIO_BATCH_ID", None)
                else:
                    os.environ["UNICORNIO_BATCH_ID"] = previous_batch
                if previous_stage is None:
                    os.environ.pop("UNICORNIO_BATCH_STAGE", None)
                else:
                    os.environ["UNICORNIO_BATCH_STAGE"] = previous_stage
        elif args.command == "draft":
            draft = load_draft(args.root, args.post_id)
            componentes = [args.component] if getattr(args, "component", "") else []
            if componentes or getattr(args, "for_fix", False):
                # Rework: o agente recebe SO o componente apontado pelo fix (o
                # draft inteiro fica no arquivo) — nao reenvia o artigo ao LLM
                # para corrigir uma imagem.
                if not componentes:
                    componentes = _blocked_components(args.root, args.post_id)
                result = _draft_for_fix(args.root, args.post_id, draft, componentes)
            else:
                result = draft
        elif args.command == "retry-all":
            states = {st.strip() for st in (args.states or "").split(",") if st.strip()}
            report = build_queue_report(client, args.root)
            target_ids: list[int] = []
            for row in report.get("posts") or []:
                st = row.get("state")
                if st == STATE_AWAITING_HUMAN and "awaiting_human" in states:
                    target_ids.append(int(row["id"]))
                elif st == STATE_BLOCKED and "blocked" in states:
                    target_ids.append(int(row["id"]))
            outcomes = []
            for pid in sorted(target_ids):
                try:
                    outcomes.append(retry_post(client, config, args.root, pid))
                except Exception as exc:  # noqa: BLE001 - report per post
                    outcomes.append({"post_id": pid, "status": "error", "reason": str(exc)})
            result = {
                "retried": sum(1 for o in outcomes if o.get("status") == "retried"),
                "failed": sum(1 for o in outcomes if o.get("status") == "error"),
                "posts": [
                    {"post_id": o.get("post_id"), "status": o.get("status"),
                     "state": o.get("state"), "reason": o.get("reason")}
                    for o in outcomes
                ],
            }
        elif args.command == "retry":
            result = retry_post(client, config, args.root, args.post_id)
        elif args.command == "discard":
            result = discard_post(client, config, args.root, args.post_id, reason=args.reason)
        elif args.command == "uncertain":
            result = mark_uncertain(client, config, args.root, args.post_id, reason=args.reason)
        elif args.command == "publish-ready":
            window_started_at = datetime.now(ZoneInfo("America/Sao_Paulo"))
            queue_snapshot_available = True
            queue_snapshot_error = None
            try:
                queue_before = build_queue_report(client, args.root)
                ready_ids = queue_before["ready_ids"]
                if not isinstance(ready_ids, list) or any(type(post_id) is not int for post_id in ready_ids):
                    raise ValueError("invalid READY snapshot")
                ready_at_window = list(ready_ids)
            except Exception as exc:
                queue_before = {}
                queue_snapshot_available = False
                queue_snapshot_error = type(exc).__name__
                ready_at_window = None
            outcomes = publish_ready_posts(client, config, args.root, limit=config.publish_limit)
            published = [o for o in outcomes if o.get("wordpress_changed")]
            published_reconciled = [
                o for o in published if o.get("publication_kind") == "reconciled"
            ]
            published_new = [
                o for o in published if o.get("publication_kind") != "reconciled"
            ]
            blocked = [o for o in outcomes if o.get("status") == "blocked"]
            errors = [o for o in outcomes if o.get("status") == "error"]
            retryable = [o for o in outcomes if o.get("status") == "retry"]
            skipped = [o for o in outcomes if o.get("status") == "skipped"]
            if published or blocked or errors or retryable:
                result = {
                    "published": len(published),
                    "published_new": len(published_new),
                    "published_reconciled": len(published_reconciled),
                    "posts": [
                        {
                            "post_id": o.get("post_id"),
                            "link": o.get("link"),
                            "published_at": o.get("published_at"),
                            "publication_kind": o.get("publication_kind", "new"),
                        }
                        for o in published
                    ],
                    "not_published": len(outcomes) - len(published),
                    "blocked_or_skipped": len(blocked) + len(skipped),
                    "skipped_count": len(skipped),
                    "quality_blocked": len(blocked),
                    "blocked_posts": [
                        {
                            "post_id": outcome.get("post_id"),
                            "status": outcome.get("status"),
                            "reason": outcome.get("reason"),
                            "failed": [
                                item.get("name")
                                for item in ((outcome.get("checklist") or {}).get("items") or [])
                                if item.get("status") in ("fail", "error")
                            ],
                        }
                        for outcome in blocked
                    ],
                    "error_count": len(errors),
                    "error_posts": [
                        {"post_id": o.get("post_id"), "reason": o.get("reason")}
                        for o in errors
                    ],
                    "retryable_count": len(retryable),
                    "retryable_posts": [
                        {
                            "post_id": o.get("post_id"),
                            "reason": o.get("reason"),
                            "checks": [
                                item.get("name")
                                for item in o.get("retryable_errors", [])
                                if isinstance(item, dict) and item.get("name")
                            ] or [
                                item.get("name")
                                for item in ((o.get("checklist") or {}).get("items") or [])
                                if isinstance(item, dict) and item.get("retryable") and item.get("name")
                            ],
                        }
                        for o in retryable
                    ],
                }
            else:
                result = {
                    "published": 0,
                    "published_new": 0,
                    "published_reconciled": 0,
                    "posts": [],
                    "not_published": 0,
                    "blocked_or_skipped": 0,
                    "skipped_count": 0,
                    "quality_blocked": 0,
                    "blocked_posts": [],
                    "error_count": 0,
                    "error_posts": [],
                    "retryable_count": 0,
                    "retryable_posts": [],
                }
            window_exit_code = 75 if errors or retryable else 0
            zero_reason = None
            if not published:
                if errors or retryable:
                    zero_reason = "PUBLISHER_INTERNAL_ERROR"
                elif ready_at_window is None:
                    zero_reason = "INSUFFICIENT_EVIDENCE"
                elif not ready_at_window:
                    zero_reason = "NO_READY"
                else:
                    observed_ready = set(ready_at_window)
                    # Operator gates, epoch fences and unrelated legacy blocks
                    # stay visible but do not prove a READY validation failure.
                    ready_blocked = config.publish_enabled and any(
                        type(outcome.get("post_id")) is int
                        and outcome["post_id"] in observed_ready
                        and not outcome.get("epoch_protected")
                        for outcome in blocked
                    )
                    zero_reason = "READY_BLOCKED_BY_VALIDATION" if ready_blocked else "INSUFFICIENT_EVIDENCE"
            result.update({
                "window_id": os.environ.get("PUBLISH_WINDOW_ID") or window_started_at.isoformat(),
                "window_started_at": window_started_at.isoformat(),
                "cron_triggered": bool(os.environ.get("PUBLISH_CRON_TRIGGERED_AT")),
                "cron_triggered_at": os.environ.get("PUBLISH_CRON_TRIGGERED_AT"),
                "ready_at_window": len(ready_at_window) if ready_at_window is not None else None,
                "ready_post_ids": ready_at_window,
                "ready_snapshot_available": queue_snapshot_available,
                "ready_snapshot_error": queue_snapshot_error,
                "pending_current": queue_before.get("pending") if queue_snapshot_available else None,
                "blocked_current": (queue_before.get("blocked_ids") or []) if queue_snapshot_available else None,
                "retries_current": (queue_before.get("uncertain_second_pass_ids") or []) if queue_snapshot_available else None,
                "errors_current": [o.get("post_id") for o in errors],
                "zero_publication_reason": zero_reason,
                "cli_exit_code": window_exit_code,
                "exit_code": window_exit_code,
            })
        else:
            from . import session_budget

            payload = json.loads(args.editorial_file.read_text(encoding="utf-8"))
            merged_note = ""
            if getattr(args, "merge_draft", False):
                # Rework MEDIA/SEO/TRAP de um post bloqueado: o patch parcial e
                # mesclado DETERMINISTICAMENTE com o draft original — o agente
                # nunca precisa reenviar um artigo inteiro para corrigir um
                # componente (o merge e do codigo, nao do modelo).
                payload, merged_note = _merge_patch_with_draft(
                    args.root, args.post_id, payload
                )
            admissible, preflight_reason = preflight_apply_candidate(
                client, config, args.post_id, payload, args.root
            )
            if not admissible:
                result = {
                    "post_id": args.post_id,
                    "status": "preflight_blocked",
                    "wordpress_changed": False,
                    "reason": preflight_reason,
                    "action": "corrija o payload/status; nenhuma vaga da sessao foi consumida",
                }
                cycle_result(result)
                _record_cmd_output(args, result)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            # Reserve capacity before entering the workflow; the callback commits
            # it only after the post lock and editorial validation both succeed.
            projection_before = session_budget.status(args.root, config)
            cycle_budget_before = projection_before
            already_touched = int(args.post_id) in projection_before["posts_touched"]
            reason = session_budget.stop_reason(args.root, config)
            dry = bool(getattr(args, "dry_run", False))
            owner_id = session_budget.current_owner_id()
            if dry:
                allowed, budget = session_budget.touch_allowed(
                    args.root, args.post_id, config
                )
                no_slot = not allowed
            elif reason and not already_touched:
                allowed, budget, no_slot = False, projection_before, True
            else:
                allowed, budget = session_budget.reserve_touch(
                    args.root, args.post_id, config, owner_id=owner_id
                )
                no_slot = not allowed
            if not dry and no_slot:
                result = {
                    "post_id": args.post_id,
                    "status": "reservation_blocked" if budget.get("error_code") else "session_budget_exhausted",
                    "error_code": budget.get("error_code"),
                    "wordpress_changed": False,
                    "reason": budget.get("error_code") or reason
                    or (
                        "teto de posts tocados por sessao atingido "
                        f"({budget['posts_touched_count']}/{budget['max_posts_touched']})"
                    ),
                    "action": "nenhum comando novo: encerre a sessao; o post fica para a proxima janela",
                    "session": budget,
                }
            else:
                work_started = False

                def on_work_started() -> None:
                    nonlocal work_started
                    if dry:
                        return
                    committed, _ = session_budget.commit_touch(
                        args.root, args.post_id, config, owner_id=owner_id
                    )
                    if not committed:
                        raise session_budget.SessionBudgetError(
                            "session budget reservation could not be committed by its owner"
                        )
                    work_started = True

                try:
                    result = apply_editorial(
                        client,
                        config,
                        args.root,
                        args.post_id,
                        payload,
                        on_work_started=on_work_started if not dry else None,
                    )
                finally:
                    if not dry and not work_started:
                        session_budget.release_reservation(
                            args.root, args.post_id, config, owner_id=owner_id
                        )
                if merged_note:
                    result["merged_from_draft"] = merged_note
                if not result.get("dry_run") and result.get("status") == "ready":
                    session_budget.record_ready(args.root, config)
                if args.compact:
                    # Auditoria completa em arquivo; terminal so com o resumo
                    # (success = minimo, failure = so o que corrigir).
                    audit = args.root / "backups" / str(args.post_id) / "apply.latest.json"
                    _write_audit(audit, result)
                    result = _compact_apply(result)
                result.setdefault("session", session_budget.status(args.root, config))
        cycle_result(result)
        _record_cmd_output(args, result)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_default))
        if args.command == "editorial-generate-batch" and batch_id:
            complete_editorial_backoff(args.root, batch_id)
        if args.command == "v2-cycle":
            return _v2_cycle_exit_code(result)
        if args.command == "publish-ready" and (errors or retryable):
            # Technical/uncertain per-post failures ask the publisher wrapper
            # for bounded backoff; quality blocks and clean skips are normal.
            return 75
        return 0
    except BatchAlreadyInitializedError as exc:
        cycle_result(error_kind="error", failure_category="batch_conflict", failure_code=exc.error_code)
        print(
            json.dumps({
                "error": str(exc),
                "error_code": exc.error_code,
                "batch_id": exc.batch_id,
                "retryable": False,
                "action": "se houver retomada HTTP 429, use a entrada original; "
                          "para trabalho novo, execute prepare-batch sem --batch-id",
            }, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    except SessionBudgetError as exc:
        cycle_result(error_kind="budget", failure_category="session_budget_ledger", failure_code=exc.error_code)
        payload = {"error": str(exc), "error_code": exc.error_code}
        wait_ms = getattr(exc, "wait_ms", None)
        if wait_ms is not None:
            payload["wait_ms"] = wait_ms
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        return 2
    except CardsSelectionTimeout as exc:
        cycle_result(error_kind="timeout", failure_category="selection_timeout", failure_code=exc.error_code)
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "error_code": exc.error_code,
                    "stage": exc.stage,
                    "pages_scanned": exc.pages_scanned,
                    "elapsed_seconds": round(exc.elapsed_seconds, 3),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    except WordPressError as exc:
        cycle_result(
            error_kind="provider" if exc.status_code == 429 else "global",
            failure_category="wordpress", failure_code=exc.error_code, http_status=exc.status_code,
        )
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "error_code": exc.error_code,
                    "status_code": exc.status_code,
                    "api_code": exc.api_code or None,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    except WorkflowError as exc:
        lock_blocked = is_post_lock_blocked(exc)
        cycle_result(
            error_kind="error" if lock_blocked else "global",
            failure_category="post_lock" if lock_blocked else "workflow",
            failure_code="post_lock_blocked" if lock_blocked else (
                exc.error_code if isinstance(exc, V1PartialResumeError) else None
            ),
        )
        payload = {"error": str(exc)}
        if is_post_lock_blocked(exc):
            payload["error_code"] = "post_lock_blocked"
        elif isinstance(exc, V1PartialResumeError):
            payload["error_code"] = exc.error_code
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        return 2
    except (ConfigError, EditorialProviderError, OSError, ValueError) as exc:
        if isinstance(exc, EditorialProviderError):
            cycle_result(
                error_kind="timeout" if exc.failure_class == "timeout" else "provider",
                failure_category="editorial_provider", failure_code=exc.failure_class,
                http_status=exc.http_status, timeout_measurements=exc.timeout_measurements,
            )
        else:
            cycle_result(
                error_kind="global",
                failure_category="configuration" if isinstance(exc, ConfigError) else (
                    "filesystem" if isinstance(exc, OSError) else "invalid_data"
                ),
            )
        # Erros operacionais devem chegar em JSON curto, sem traceback Python no
        # contexto do agente; o operador precisa do motivo, nao da stack inteira.
        payload = {"error": str(exc)}
        if isinstance(exc, EditorialProviderError):
            payload.update({
                "error_code": exc.failure_class,
                "retryable": exc.retryable,
                **exc.diagnostic,
            })
            if exc.http_status is not None:
                payload["status_code"] = exc.http_status
            if exc.retry_after_seconds is not None:
                payload["retry_after_seconds"] = exc.retry_after_seconds
            if exc.retry_at:
                payload["retry_at"] = exc.retry_at
            if exc.resume_batch_id:
                payload["resume_batch_id"] = exc.resume_batch_id
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        return 2


# --- Regra arquitetural (P1 da auditoria de contexto) ----------------------
# Todo comando PESADO gera DOIS produtos: um arquivo detalhado para
# debug/auditoria e um stdout pequeno orientado a proxima acao. O agente nunca
# carrega o que so serve para auditoria; o operador nunca perde o detalhe.
def _write_audit(path: Path, payload: Any) -> str:
    """Grava audit privado, possivelmente contendo URLs com tokens (fail-soft)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        import tempfile

        fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(payload, ensure_ascii=False, indent=2))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, path)
        finally:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
        return str(path)
    except Exception:  # noqa: BLE001 - auditoria nunca derruba o comando
        return ""


# Campos do candidato que o AGENTE precisa para decidir (o resto — evidence
# completo, pHash, flags internas, rejeitados — fica no arquivo de auditoria).
def _media_candidate(cand: dict) -> dict:
    """Projecao minima de um candidato utilizavel (economia de contexto)."""
    evidence_value = cand.get("evidence")
    evidence = evidence_value if isinstance(evidence_value, dict) else {}
    raw_fields_value = evidence.get("evidence")
    raw_fields = raw_fields_value if isinstance(raw_fields_value, dict) else {}
    origin_fields = {
        key: str(raw_fields[key])[:500]
        for key in ("filename", "og_title", "page_title", "alt_original", "figcaption", "heading", "page_url")
        if isinstance(raw_fields.get(key), str) and raw_fields[key].strip()
    }
    result = {
        "candidate_id": cand.get("candidate_id"),
        "url": cand.get("direct_image_url"),
        "credit_text": cand.get("credit_text"),
        "provenance_mode": cand.get("provenance_mode") or "source_page",
        "score": cand.get("evidence_score"),
        "verdict": (cand.get("evidence") or {}).get("verdict"),
        "official_source": bool(cand.get("official_source")),
        "already_in_library": bool(cand.get("already_in_library")),
        "needs_vision": bool(cand.get("needs_vision")),
    }
    if origin_fields:
        result["origin_evidence"] = {
            "verdict": str(evidence.get("verdict") or "")[:48],
            "score": evidence.get("score"),
            "local_score": evidence.get("local_score"),
            "subject": str(evidence.get("subject") or "")[:200],
            "matched": [
                str(value)[:48]
                for value in (evidence.get("matched") or [])
                if str(value) in {"filename", "og_title", "page_title", "alt_original", "figcaption", "heading", "page_url"}
            ],
            "fields": origin_fields,
        }
    if result["verdict"] == "vision_pending" and cand.get("media_library_id"):
        result["media_library_id"] = cand["media_library_id"]
    if result["provenance_mode"] == "credit_only":
        result["source_page_verified"] = False
        result["rights_verified"] = False
    elif cand.get("source_page_url"):
        result["source_page_url"] = cand.get("source_page_url")
    return result


def _rejected_summary(rejeitados: list[dict]) -> dict[str, int]:
    """Rejeitados viram um RESUMO por motivo (nunca a lista completa)."""
    resumo: dict[str, int] = {}
    for cand in rejeitados:
        verdict = str((cand.get("evidence") or {}).get("verdict") or "")
        motivo = verdict or str(cand.get("rejected_reason") or "unknown")
        resumo[motivo] = resumo.get(motivo, 0) + 1
    return resumo


def _media_decision(aprovados: list[dict], *, options: int = 3, margin: int = 2) -> dict:
    """Selecao DETERMINISTICA: o modelo so decide quando ha ambiguidade real.

    O codigo ja ordenou por ``already_in_library`` -> ``official_source`` ->
    ``evidence_score``. Se existe UM candidato inequivoco que passou todos os
    hard gates (``deterministic_match`` sem empate no topo), ele vai sozinho
    para o ``media-validate``. Em caso de empate/ambiguidade, vao 2-3 opcoes
    para julgamento (a visao continua reservada a esses casos).

    ``margin`` e a margem minima de ``evidence_score`` para considerar o topo
    ISOLADO (``EDITOR_AUTO_SCORE_MARGIN``, default 2). E HIPOTESE DE CALIBRACAO,
    nao fato: a decisao carrega ``score_gap`` e a RAZAO, e a telemetria cruza
    decisao x resultado dos gates (media_validate/apply/first_pass) — se os
    casos ``auto`` comecarem a ser rejeitados depois, o parametro sobe.
    """
    fortes = [c for c in aprovados if (c.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}]
    fracos = [c for c in aprovados if (c.get("evidence") or {}).get("verdict") not in {"deterministic_match", "credit_only_accepted"}]
    if fortes:
        nota_topo = int(fortes[0].get("evidence_score") or 0)
        nota_segundo = int(fortes[1].get("evidence_score") or 0) if len(fortes) > 1 else None
        gap = None if nota_segundo is None else nota_topo - nota_segundo
        unico = len(fortes) == 1 or (gap or 0) >= int(margin)
    else:
        nota_topo = nota_segundo = gap = None
        unico = False
    if unico:
        escolhido = _media_candidate(fortes[0])
        if len(fortes) == 1:
            razao = f"unico candidato forte (score {nota_topo}); hard gates passaram"
        else:
            razao = (
                f"melhor candidato forte isolado (score {nota_topo} vs {nota_segundo}; "
                f"gap {gap} >= margem {margin})"
            )
        return {
            "decision": "auto",
            "reason": razao,
            "score_gap": gap,
            "select": escolhido,
            "options": [escolhido],
        }
    ordenados = (fortes + fracos)[: max(1, options)]
    if not ordenados:
        return {
            "decision": "none",
            "reason": "nenhum candidato aprovado (todos reprovaram em gate de origem/relevancia)",
            "score_gap": None,
            "select": None,
            "options": [],
        }
    if fortes:
        razao = (
            f"empate de candidatos fortes (scores {nota_topo} vs {nota_segundo}; "
            f"gap {gap} < margem {margin}): {len(ordenados)} opcoes para julgamento"
        )
    else:
        razao = (
            f"sem candidato forte; {len(ordenados)} opcao(oes) ambigua(s) "
            "(visao decide)"
        )
    return {
        "decision": "choose",
        "reason": razao,
        "score_gap": gap,
        "select": None,
        "options": [_media_candidate(c) for c in ordenados],
    }


def _final_decision(
    aprovados: list[dict], reuso: list[dict], needed: int, *, margin: int = 2
) -> dict:
    """Decisão FINAL de mídia (auto/choose/reuse/none) + COBERTURA do déficit.

    Duas perguntas diferentes, dois campos diferentes:

    * ``coverage`` — DE ONDE vieram as imagens: ``local`` (o acervo cobre tudo),
      ``mixed`` (parte do acervo + parte da web) ou ``web`` (só web);
    * ``decision`` — se o material da WEB exige julgamento (``auto``/``choose``)
      ou se nada é necessário (``reuse``/``none``).

    ``reuse`` só vale quando o acervo local cobre a necessidade INTEIRA
    (``len(reuso) >= needed``). Antes a conta era
    ``faltam = needed - len(reuso) - fortes`` e o caso misto (1 local + 1 web com
    needed=2) virava ``decision=reuse`` — dizendo ao agente que não havia busca
    a fazer quando metade do material vinha da web, e contradizendo o próprio
    SKILL (`reuse` = acervo cobre o déficit e não houve busca web).
    """
    fortes = sum(
        1 for c in aprovados if (c.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
    )
    cobertura = "local" if len(reuso) >= int(needed) else ("mixed" if reuso else "web")
    decisao = _media_decision(aprovados, margin=int(margin))
    decisao["coverage"] = cobertura
    decisao["local_reuse"] = len(reuso)
    if cobertura == "local":
        decisao = {
            "decision": "reuse",
            "reason": (
                f"acervo local cobre o deficit ({len(reuso)} reuso(s) para "
                f"{int(needed)} necessarias); nenhuma busca web necessaria"
            ),
            "coverage": "local",
            "local_reuse": len(reuso),
            "score_gap": None,
            "select": None,
            "options": decisao.get("options") or [],
        }
    elif cobertura == "mixed" and decisao.get("decision") in ("auto", "choose"):
        # Material local PARCIAL: a decisão continua sendo sobre o candidato da
        # web (é ele que vai para o media-validate), mas a cobertura diz a
        # verdade sobre a origem das imagens.
        decisao["reason"] = (
            f"cobertura mista ({len(reuso)} do acervo local + candidato da web); "
            + str(decisao.get("reason") or "")
        )
    return decisao


def _compact_media_search(
    *,
    query: str,
    subject: str,
    needed: int,
    reuso: list[dict],
    aprovados: list[dict],
    rejeitados: list[dict],
    engines: list[str],
    audit: str,
    ambiguous: int = 0,
    deferred: int = 0,
    margin: int = 2,
    decision_id: str = "",
) -> dict:
    """Contrato compacto do ``media-search-web`` (o que o agente pode USAR).

    Rejeitados nao vem inteiros: viram ``rejected_summary`` (contagem por
    motivo). O JSON completo (candidatos brutos, evidencia, pHash, flags,
    pagina de origem de cada rejeitado) fica em ``work/search/<chave>.json``.

    ``deferred`` sai em campo PRÓPRIO: candidato que deixou de ser investigado
    porque a capacidade já estava atendida não é rejeição.
    """
    fortes = sum(
        1 for c in aprovados if (c.get("evidence") or {}).get("verdict") in {"deterministic_match", "credit_only_accepted"}
    )
    decisao = _final_decision(aprovados, reuso, needed, margin=int(margin))
    faltam = max(0, int(needed) - len(reuso) - fortes)
    resultado = {
        "query": query,
        "subject": subject,
        "needed": int(needed),
        "capacity": {
            "needed": int(needed),
            "reuse": len(reuso),
            "strong": fortes,
            "ambiguous": int(ambiguous),
            "accepted": len(aprovados),
            "deferred": int(deferred),
            "missing": faltam,
        },
        "engines_queried": engines,
        "audit": audit,
        "decision_reason": decisao.get("reason"),
        "decision_score_gap": decisao.get("score_gap"),
        # Cobertura diz DE ONDE vieram as imagens (local/mixed/web); decision diz
        # se o material da web exige julgamento. Também vai o decision_id do
        # ledger: é ele que o media-validate/apply referenciam.
        "coverage": decisao.get("coverage") or ("local" if reuso and not aprovados else "web"),
        "decision_id": decision_id,
    }
    if reuso:
        resultado["reuse"] = reuso
    resultado.update(decisao)
    resultado["rejected_summary"] = _rejected_summary(rejeitados)
    resultado["rejected_total"] = len(rejeitados)
    if faltam and not reuso and not aprovados:
        resultado["action"] = (
            "sem candidato utilizavel: NAO force apply — registre uncertain (ou "
            "tente outro termo do MESMO subject)"
        )
    elif faltam:
        resultado["action"] = (
            f"faltam {faltam} imagem(ns) forte(s): use 'reuse' primeiro e depois "
            "rode media-search-web de novo com outro termo do mesmo subject"
        )
    return resultado


def _compact_media_validate(
    editorial: dict,
    result: dict,
    *,
    audit: str,
    post_title: str = "",
) -> dict:
    """Contrato compacto do ``media-validate`` (o agente só precisa do delta).

    ``valid`` / ``rejected[{index,reason}]`` / ``capacity{required,valid,missing}``
    / ``featured{status,reason}``. O agente não carrega dados de SUCESSO (visão
    detalhada, evidência, lista completa): ele precisa saber o que falhou e
    quanto falta. O relatório completo fica em ``work/media-validate/*.json``
    (e em ``--full``).
    """
    plano = editorial.get("media_plan") or []
    html = str(editorial.get("cleaned_html") or "")
    titulo = post_title or str((editorial.get("seo") or {}).get("title") or "")
    _, required = v1_image_quota(html, title=titulo)
    rejeitados_idx = {
        int(row.get("index"))
        for row in (result.get("rejected") or [])
        if isinstance(row.get("index"), int)
    }
    pending_indices = set(result.get("vision_pending") or [])
    inline_ok = sum(
        1
        for index, item in enumerate(plano)
        if index not in rejeitados_idx and index not in pending_indices and not item.get("is_featured")
    )
    capacity: dict[str, Any] = {
        "required": required,
        "valid": inline_ok,
        "missing": max(0, required - inline_ok),
    }
    if pending_indices:
        capacity["vision_pending"] = sum(not plano[index].get("is_featured") for index in pending_indices)
    visao = result.get("featured_vision") or []
    if visao:
        primeira = visao[0] if isinstance(visao[0], dict) else {}
        featured = {
            "status": primeira.get("status"),
            "reason": str(primeira.get("reason") or "")[:200],
        }
    elif any(plano[index].get("is_featured") for index in result.get("vision_pending") or []):
        featured = {"status": "pending", "reason": "avaliacao visual durante apply"}
    elif any(item.get("is_featured") for item in plano):
        featured = {"status": "passed", "reason": "featured do plano aceita no preflight"}
    else:
        featured = {
            "status": "absent",
            "reason": "plano sem featured: o codigo normaliza a featured existente",
        }
    listicle = result.get("listicle") or {}
    if listicle.get("applicable"):
        capacity["verified_inline_capacity"] = listicle.get("verified_inline_capacity")
        capacity["promised_items"] = listicle.get("promised_items")
    return {
        "valid": result.get("valid"),
        "rejected": [
            {"index": row.get("index"), "reason": str(row.get("reason") or "")[:200]}
            for row in (result.get("rejected") or [])
        ],
        "capacity": capacity,
        "featured": featured,
        **({"vision_pending": result["vision_pending"]} if result.get("vision_pending") else {}),
        "audit": audit,
    }


def _audit_key(query: str, post_id: int = 0) -> str:
    """Nome de arquivo estavel (e seguro) para o produto de auditoria."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(query or "")).strip("-").lower()[:60]
    return f"{slug or 'busca'}-{int(post_id or 0)}"


def _reuse_from_library(
    client, root, subject: str, *, limit: int, visual_before_relevance: bool = False,
) -> list[dict]:
    """Media Library + indice local ANTES da busca web (P1 da auditoria).

    Inverte o fluxo: ``subject -> indice/Media Library -> proveniencia/pHash ->
    deficit restante -> web``. A imagem reutilizada JA passou pelos controles
    (proveniencia registrada: URL original + pagina de origem + pHash +
    media_id), entao reusar nao afrouxa nenhum gate — apenas evita gastar a
    busca para descobrir que a imagem ja existia. So valida que o attachment
    ainda existe no WordPress.

    Dois caminhos deterministicos, unidos por URL de origem:

    * indice por SUBJECT (entradas novas: o media_plan carrega o subject);
    * Media Library por SUBJECT (title/alt/caption) -> indice por media_id
      (entradas antigas ficaram sem subject, mas tem proveniencia).
    """
    if not str(subject or "").strip():
        return []
    reuso: list[dict] = []
    vistos: set[str] = set()

    def _adicionar(entrada: dict, attachment: dict | None = None) -> None:
        if len(reuso) >= max(1, limit):
            return
        if visual_before_relevance and (
            not attachment or type(attachment.get("id")) is not int
            or attachment["id"] <= 0 or attachment["id"] != entrada.get("media_id")
        ):
            return
        url = str(
            (attachment.get("source_url") or "") if visual_before_relevance and attachment
            else entrada.get("source_url") or ""
        )
        pagina = str(entrada.get("source_page") or "")
        entry_subject = " ".join(str(entrada.get("subject") or "").split()).casefold()
        requested_subject = " ".join(str(subject or "").split()).casefold()
        if not visual_before_relevance and (not entry_subject or entry_subject != requested_subject):
            return
        # Strict still requires indexed origin. V1 credit-only only plans a
        # candidate from WordPress; its current bytes must pass Vision in APPLY.
        if not url or (not visual_before_relevance and not pagina) or url in vistos:
            return
        vistos.add(url)
        reuso.append(
            {
                "url": url,
                "source": pagina,
                "media_id": entrada.get("media_id"),
                "phash": str(entrada.get("phash") or ""),
                "subject": entrada.get("subject"),
                "source_page_url": pagina,
                "direct_image_url": url,
                "alt_text": str(entrada.get("alt_text") or entrada.get("subject") or subject),
                "credit_text": str(entrada.get("credit_text") or ""),
            }
        )

    try:
        from .media.library_index import find_by_media_id, find_by_subject

        for entrada in find_by_subject(root, subject):
            media_id = entrada.get("media_id")
            attachment = None
            if media_id:
                try:
                    attachment = client.get_media(int(media_id))
                except Exception:  # noqa: BLE001 - attachment removido
                    continue
            _adicionar(entrada, attachment)
    except Exception:  # noqa: BLE001 - indice e otimizacao
        pass

    if len(reuso) < max(1, limit):
        try:
            # A Media Library guarda o nome da obra no title/alt/caption do
            # attachment: e o caminho que acha o acervo ANTIGO (sem subject no
            # indice) e evita a busca web inteira.
            from .media.library_index import find_by_media_id

            for item in client.search_media(subject, per_page=max(3, limit * 3)):
                if len(reuso) >= max(1, limit):
                    break
                media_id = item.get("id")
                if not isinstance(media_id, int):
                    continue
                entrada = find_by_media_id(root, media_id)
                if entrada:
                    _adicionar(entrada, item)
                elif visual_before_relevance:
                    _adicionar({"media_id": media_id}, item)
        except Exception:  # noqa: BLE001 - Media Library e otimizacao
            pass
    return reuso


# Gate do checklist -> componente do rework (o agente corrige SO o componente).
_GATE_COMPONENT = {
    "imagens_no_corpo": "media",
    "relevancia_imagens": "media",
    "imagens_duplicadas": "media",
    "imagens_similares": "media",
    "imagens_webp": "media",
    "imagens_visao": "media",
    "dimensoes_imagens": "media",
    "destaque_relevancia": "media",
    "qualidade_texto": "text",
    "estrutura_lista": "text",
    "conteudo_nao_vazio": "text",
    "cta_canonico": "text",
    "fonte_original_link": "text",
    "schema_editorial": "seo",
    "trailer_youtube": "trailer",
}

_COMPONENT_KEYS = {
    "media": ("media_plan", "game_name"),
    "seo": ("seo", "game_name"),
    "text": ("cleaned_html", "seo"),
    "trailer": ("needs_trailer", "trailer_url", "game_name"),
}


def _blocked_components(root: Path, post_id: int) -> list[str]:
    """Componentes do rework inferidos do ``editorial.blocked.json``."""
    try:
        data = json.loads(
            (root / "backups" / str(post_id) / "editorial.blocked.json").read_text(
                encoding="utf-8"
            )
        )
    except (OSError, ValueError):
        return []
    checklist = data.get("blocked_checklist")
    if not isinstance(checklist, dict):
        return []
    componentes: list[str] = []
    for item in checklist.get("items") or []:
        if item.get("status") not in ("fail", "error"):
            continue
        componente = _GATE_COMPONENT.get(str(item.get("name") or ""))
        if componente and componente not in componentes:
            componentes.append(componente)
    return componentes


def _draft_for_fix(root: Path, post_id: int, draft: dict, components: list[str]) -> dict:
    """Extrato do draft com APENAS o(s) componente(s) do rework + o erro.

    O agente que vai corrigir uma imagem nao precisa receber SEO, texto e o
    HTML inteiro de volta: ele recebe o ``media_plan``, a featured do plano, o
    subject e o erro do gate. O resto continua no arquivo (``full_draft``).
    """
    if not components:
        components = ["media"]
    extrato: dict[str, Any] = {
        "post_id": post_id,
        "component": components[0] if len(components) == 1 else components,
        "full_draft": str(root / "backups" / str(post_id) / "editorial.draft.json"),
    }
    for componente in components:
        for chave in _COMPONENT_KEYS.get(componente, ()):
            if chave in draft and chave not in extrato:
                extrato[chave] = draft[chave]
    if "media" in components:
        plano = draft.get("media_plan") or []
        extrato["featured"] = next(
            (item for item in plano if isinstance(item, dict) and item.get("is_featured")),
            None,
        )
    extrato["subject"] = str((draft.get("seo") or {}).get("title") or draft.get("game_name") or "")
    extrato["error"] = _blocked_error(root, post_id)
    # P2: rework de midia/SEO/trailer NAO precisa do artigo na conversa.
    extrato["requires_content"] = "text" in components
    extrato["apply_hint"] = (
        f"unicornio-editor apply {post_id} <patch.json> --merge-draft --compact "
        "(o patch traz SO o componente corrigido; o codigo mescla com o draft)"
    )
    return extrato


def _blocked_error(root: Path, post_id: int) -> dict:
    """Erro do gate que bloqueou o post (motivo + itens que falharam)."""
    try:
        data = json.loads(
            (root / "backups" / str(post_id) / "editorial.blocked.json").read_text(
                encoding="utf-8"
            )
        )
    except (OSError, ValueError):
        return {}
    checklist = data.get("blocked_checklist") or {}
    return {
        "reason": data.get("blocked_reason") or data.get("reason") or "",
        "failed": [
            {"name": item.get("name"), "detail": str(item.get("detail") or "")[:200]}
            for item in (checklist.get("items") or [])
            if item.get("status") in ("fail", "error")
        ],
    }


def _merge_patch(draft: dict, patch: dict) -> dict:
    """Merge DETERMINISTICO do patch parcial sobre o draft original.

    - chaves de METADADO do agente (prefixo ``_``, ``patch``) nao vao para o
      editorial;
    - dicionarios (``site_relevance``, ``seo``, trailer) mesclam CHAVE A CHAVE:
      o patch corrige so o que mudou;
    - listas (``media_plan``) e escalares SUBSTITUEM o valor do draft (o
      componente corrigido vai por inteiro).
    """
    mesclado = dict(draft)
    for chave, valor in (patch or {}).items():
        if chave.startswith("_") or chave in {"patch", "merge"}:
            continue
        atual = mesclado.get(chave)
        if isinstance(valor, dict) and isinstance(atual, dict):
            combinado = dict(atual)
            combinado.update(valor)
            mesclado[chave] = combinado
        else:
            mesclado[chave] = valor
    return mesclado


def _merge_patch_with_draft(root: Path, post_id: int, patch: dict) -> tuple[dict, str]:
    """Aplica o patch do agente sobre o draft e grava o resultado (auditoria)."""
    if not isinstance(patch, dict):
        raise ValueError("--merge-draft exige um objeto JSON (patch parcial)")
    uteis = [
        chave for chave in patch
        if not chave.startswith("_") and chave not in {"patch", "merge"}
    ]
    if not uteis:
        raise ValueError(
            "--merge-draft exige ao menos um componente no patch "
            "(ex.: {\"media_plan\": [...]} ou {\"seo\": {...}})"
        )
    draft = load_draft(root, post_id)
    mesclado = _merge_patch(draft, patch)
    destino = root / "backups" / str(post_id) / "editorial.merged.json"
    _write_audit(destino, mesclado)
    return mesclado, f"draft + patch ({', '.join(sorted(uteis))}) -> {destino}"


# Comandos de LEITURA que alimentam o contexto do LLM (o custo de tokens que
# queremos medir). Inclui `media-validate` (comando de leitura pesado: media
# plan + visao da featured) — sem ele o `context_bytes_total` ficava subestimado.
_CONTEXT_CMDS = frozenset(
    {"list-pending", "queue", "cards", "prepare", "draft", "content",
     "prepare-batch", "editorial-generate-batch", "media-search", "media-search-web", "media-search-listicle", "vision-batch", "media-resolve-batch", "checklist",
     "telemetry", "media-validate"}
)

# Comandos de ESCRITA que tambem colocam contexto no LLM (o resultado do apply
# e o que decide o proximo passo). Medidos no MESMO evento, distinguidos por
# `kind`, para o operador conseguir somar o custo real por post.
_WRITE_CONTEXT_CMDS = frozenset(
    {"apply", "apply-batch", "uncertain", "discard", "retry", "publish"}
)

# O ledger da SESSAO editorial so aceita comandos do proprio agente editorial.
# `publish`/`publish-ready` rodam em OUTRO cron (janelas de publicacao) no mesmo
# projeto: contabilizar o contexto deles estenderia a janela do ledger e a
# execucao seguinte de editorial herdaria o teto esgotado da anterior.
_SESSION_LEDGER_CMDS = (
    _CONTEXT_CMDS | frozenset({"apply", "apply-batch", "editorial-generate-batch", "uncertain", "discard", "retry"})
)


def _result_sizes(args: argparse.Namespace, result: Any) -> dict[str, Any]:
    """Tamanhos/campos que explicam QUANTO cada etapa colocou no contexto."""
    detalhe: dict[str, Any] = {}
    post_id = getattr(args, "post_id", None)
    if isinstance(post_id, int) and post_id:
        detalhe["post_id"] = post_id
    if not isinstance(result, dict):
        if isinstance(result, list):
            detalhe["items"] = len(result)
        return detalhe
    batch_id = result.get("batch_id")
    if isinstance(batch_id, str) and batch_id:
        detalhe["batch_id"] = batch_id
        detalhe["batch_size"] = int(result.get("count") or len(result.get("items") or []))
        detalhe["batch_prepared"] = int(result.get("prepared") or 0)
        detalhe["batch_failed"] = int(result.get("failed") or 0)
    payload = result.get("payload")
    if isinstance(payload, dict):
        detalhe["candidates"] = len(payload.get("candidates") or [])
        detalhe["rejected"] = len(payload.get("rejected") or [])
    if isinstance(result.get("candidates"), list):
        detalhe["candidates"] = len(result["candidates"])
    if isinstance(result.get("rejected"), list):
        detalhe["rejected"] = len(result["rejected"])
    for chave, nome in (
        ("valid", "valid"), ("listicle", "listicle"),
    ):
        if chave in result and isinstance(result[chave], (int, bool)):
            detalhe[nome] = result[chave]
    for chave in ("cleaned_html", "draft"):
        valor = result.get(chave)
        if isinstance(valor, str) and valor:
            detalhe[f"{chave}_bytes"] = len(valor.encode("utf-8"))
    editorial_file = getattr(args, "editorial_file", None)
    if editorial_file is not None:
        try:
            detalhe["editorial_bytes"] = Path(editorial_file).stat().st_size
        except OSError:
            pass
    return detalhe


def _record_cmd_output(args: argparse.Namespace, result: Any) -> None:
    """Registra quantos bytes de contexto um comando produziu.

    Cada chamada imprime um JSON que o LLM consome como contexto; esse tamanho e
    o custo de tokens real da run. Grava ``cmd_output`` no telemetry.jsonl
    central (fail-soft) com o ``post_id`` e o tamanho dos componentes
    (``cleaned_html``/draft) quando existem — e alimenta o orcamento de contexto
    da sessao, para a sessao encerrar limpa quando o budget estourar.
    """
    command = getattr(args, "command", None)
    if command not in _CONTEXT_CMDS and command not in _WRITE_CONTEXT_CMDS:
        return
    try:
        payload = json.dumps(result, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return
    tamanho = len(payload.encode("utf-8"))
    root = getattr(args, "root", Path("."))
    try:
        from .observability import append_telemetry

        append_telemetry(
            root,
            "cmd_output",
            command=command,
            kind="read" if command in _CONTEXT_CMDS else "write",
            bytes=tamanho,
            **_result_sizes(args, result),
        )
    except Exception:  # noqa: BLE001 - telemetria nunca derruba o CLI
        pass
    try:
        from .config import load_config
        from . import session_budget

        if command in _SESSION_LEDGER_CMDS:
            session_budget.record_context_bytes(root, tamanho, load_config())
    except Exception:  # noqa: BLE001 - orcamento nunca derruba o CLI
        pass


if __name__ == "__main__":
    raise SystemExit(main())
