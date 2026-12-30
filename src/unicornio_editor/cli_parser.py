"""Argument parser definitions for the unicornio-editor CLI."""

from __future__ import annotations

import argparse
from pathlib import Path

from .pipeline_v2.model import MEDIA_CANDIDATE_REPLACEMENT_RESERVE
from .v1_cycle_receipt import V1_CYCLE_FINISH_REASONS


def _package_version() -> str:
    try:
        from importlib.metadata import PackageNotFoundError, version
        return version("unicornio-editor")
    except PackageNotFoundError:
        return "0.2.0"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unicornio-editor",
        description="Processa posts WordPress pending com segurança.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_package_version()}")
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
        "--deadline-seconds", type=int, choices=range(1, 300 + 1), metavar="1..300",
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
    editorial_generate_parser.add_argument(
        "--finalize-blocked", action="store_true",
        help="registra recusas locais de um lote sem mídia elegível, sem escrever no WordPress",
    )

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
