#!/usr/bin/env bash
# Cron de publicacao do UnicornioHater.
# Publica posts pending READY (manifest SHA-256) ou legado revalidado pelo
# checklist (gate duplo: PUBLISH_ENABLED=true + EDITOR_DRY_RUN=false, apenas
# neste script; o .env continua dry-run para o pipeline editorial).
# Silencioso quando nao ha nada a publicar (padrao watchdog).
#
# Plano de publicacao (America/Sao_Paulo): janelas efetivas de publicacao.
#   00:00 | 08:00 | 12:00 | 18:00 | 21:00
# A janela publica ate 5 posts READY disponiveis. Se houver menos de 5,
# publica todos imediatamente; nao existe espera para completar o limite.
# Os posts READY restantes permanecem para a proxima janela.
#
# Robustez: cada janela preserva sua saída em arquivo próprio. Sem produtor
# confiável de retry_safe/write_started no CLI, falhas nunca são repetidas.
set -euo pipefail
ROOT="${UNICORNIO_AGENT_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$ROOT"
if [[ ! -f "$ROOT/.env" ]]; then
  echo "Configuracao ausente: $ROOT/.env" >&2
  exit 1
fi
set -a
source .env
set +a

PYTHON_BIN="$ROOT/.venv/bin/python"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="python3"
fi
WINDOW_STARTED_AT="$(date --iso-8601=seconds)"
WINDOW_UUID="$($PYTHON_BIN -c 'import uuid; print(uuid.uuid4().hex)')"
export PUBLISH_WINDOW_ID="publish-${WINDOW_STARTED_AT//[:+]/}-${WINDOW_UUID}"
export PUBLISH_CRON_TRIGGERED_AT="$WINDOW_STARTED_AT"
RUN_LOG="work/publish-windows/.${PUBLISH_WINDOW_ID}.run"
mkdir -p "$ROOT/work/publish-windows"

write_gate_report() {
  local reason="$1"
  local code="$2"
  WINDOW_REASON="$reason" WINDOW_EXIT_CODE="$code" "$PYTHON_BIN" - <<'PY' > "$RUN_LOG"
import json, os
print(json.dumps({
    "window_id": os.environ["PUBLISH_WINDOW_ID"],
    "window_started_at": os.environ["PUBLISH_CRON_TRIGGERED_AT"],
    "cron_triggered": True,
    "cron_triggered_at": os.environ["PUBLISH_CRON_TRIGGERED_AT"],
    "ready_at_window": None,
    "ready_post_ids": [],
    "pending_current": None,
    "published": 0,
    "published_new": 0,
    "published_reconciled": 0,
    "posts": [],
    "blocked_or_skipped": 0,
    "blocked_posts": [],
    "retryable_count": 0,
    "retryable_posts": [],
    "error_count": 0,
    "error_posts": [],
    "zero_publication_reason": os.environ["WINDOW_REASON"],
    "exit_code": int(os.environ["WINDOW_EXIT_CODE"]),
}, ensure_ascii=False))
PY
  "$PYTHON_BIN" "$ROOT/hermes/relatorio_publicacao.py" < "$RUN_LOG" || true
}

finalize_window_report() {
  local wrapper_code="$1"
  local cli_code="$2"
  local fallback_classification="$3"
  "$PYTHON_BIN" - "$ROOT" "$RUN_LOG" "$PUBLISH_WINDOW_ID" "$wrapper_code" "$cli_code" "$fallback_classification" <<'PY'
import json, os, re, sys, tempfile
from pathlib import Path
root, log_path, window_id, wrapper_code, cli_code, fallback = sys.argv[1:]
log = Path(log_path)
raw = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
report = None
report_valid = False
try:
    report = json.loads(raw)
    report_valid = isinstance(report, dict)
except (json.JSONDecodeError, TypeError, ValueError):
    report = None
# Saída malformada semanticamente não é sucesso, mesmo se for JSON válido.
if fallback == "PUBLISHER_INCONSISTENCY":
    report_valid = False
if not report_valid:
    report = {
        "window_id": window_id,
        "window_started_at": os.environ.get("PUBLISH_CRON_TRIGGERED_AT"),
        "cron_triggered": True,
        "ready_at_window": None,
        "ready_post_ids": None,
        "published": 0,
        "published_new": 0,
        "published_reconciled": 0,
        "posts": [],
        "blocked_posts": [],
        "retryable_posts": [],
        "error_posts": [{"reason": "publish-ready output was not valid JSON"}],
        "error_count": 1,
        "retryable_count": 0,
        "raw_output": raw,
        "zero_publication_reason": "PUBLISHER_INCONSISTENCY",
    }
report["window_id"] = window_id
report["wrapper_exit_code"] = int(wrapper_code)
report["cli_exit_code"] = int(report.get("cli_exit_code", cli_code))
report["exit_code"] = int(report["cli_exit_code"])
if report_valid and report.get("zero_publication_reason") in {"MAINTENANCE_LOCK", "PUBLISH_DISABLED"}:
    final = report["zero_publication_reason"]
elif not report_valid:
    final = fallback
elif int(wrapper_code) != 0:
    final = "PUBLISHER_INTERNAL_ERROR"
elif int(cli_code) == 75:
    final = "PARTIAL_SUCCESS" if int(report.get("published", 0) or 0) else "RETRYABLE_FAILURE"
else:
    published_count = int(report.get("published", 0) or 0)
    if published_count:
        final = "PUBLISHED"
    else:
        final = report.get("zero_publication_reason") or "PUBLISHER_INCONSISTENCY"
report["final_classification"] = final
history = Path(root) / "work" / "publish-windows"
history.mkdir(parents=True, exist_ok=True)
def atomic_write(path, value, *, exclusive=False):
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if exclusive:
            # Link atomico: EEXIST em colisao, sem substituir historico existente.
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
atomic_write(history / f"{window_id}.json", report, exclusive=True)
atomic_write(Path(root) / "work" / "publish-window.log", report)
if final in {"PARTIAL_SUCCESS", "RETRYABLE_FAILURE"}:
    # Hermes no-agent delivers stdout, not stderr, when the wrapper exits 0.
    print(f"⚠️ Publisher: {final} (CLI 75, wrapper 0); "
          "janela encerrada sem repetir a publicação. Consulte o recibo.")
PY
}

if [[ -f "$ROOT/work/v2-maintenance.lock" ]]; then
  echo "Publicacao bloqueada: reset administrativo V2 em andamento" >&2
  write_gate_report "MAINTENANCE_LOCK" 75
  finalize_window_report 75 75 "MAINTENANCE_LOCK"
  exit 75
fi

if [[ "${PUBLISH_ENABLED:-false}" != "true" ]]; then
  echo "Publicacao desabilitada: PUBLISH_ENABLED precisa ser true" >&2
  write_gate_report "PUBLISH_DISABLED" 0
  finalize_window_report 0 0 "PUBLISH_DISABLED"
  exit 0
fi

export EDITOR_DRY_RUN=false

# PUBLISH_LIMIT=5 = teto de cinco publicacoes efetivas por janela.
# Menos de cinco READY sao publicados sem aguardar completar o lote; os
# excedentes permanecem READY para a proxima janela.
export PUBLISH_LIMIT=5


# O ID editorial da .env serve para o relatório de custo, não para rotular
# eventos do Publisher. Um ID real da sessão Hermes continua reconhecido; sem
# essa evidência, não inventamos um ID de cron. O vazio explícito também impede
# que o carregador do CLI recoloque o fallback editorial da .env.
if out="$(HERMES_EDITORIAL_CRON_JOB_ID='' "$ROOT/.venv/bin/unicornio-editor" publish-ready 2>&1)"; then
    publish_status=0
  else
    publish_status=$?
  fi

  if [ "$publish_status" -eq 0 ] || [ "$publish_status" -eq 75 ]; then
    if ! printf '%s\n' "$out" | PUBLISH_CLI_EXIT_CODE="$publish_status" "$PYTHON_BIN" -c '
import json, os, sys
try:
    data = json.load(sys.stdin)
    required = {
        "window_id", "published", "posts", "cli_exit_code",
        "ready_snapshot_available", "ready_at_window", "ready_post_ids",
        "error_count", "retryable_count", "zero_publication_reason",
    }
    ok = isinstance(data, dict) and required.issubset(data)
    if ok:
        published = data["published"]
        posts = data["posts"]
        ready = data["ready_at_window"]
        ids = data["ready_post_ids"]
        snapshot = data["ready_snapshot_available"]
        errors = data["error_count"]
        retries = data["retryable_count"]
        cli_code = data["cli_exit_code"]
        reason = data["zero_publication_reason"]
        expected_code = int(os.environ["PUBLISH_CLI_EXIT_CODE"])
        ok = (
            data["window_id"] == os.environ["PUBLISH_WINDOW_ID"]
            and type(published) is int and published >= 0
            and type(posts) is list and len(posts) == published
            and all(isinstance(post, dict) and type(post.get("post_id")) is int for post in posts)
            and type(cli_code) is int and cli_code == expected_code
            and type(errors) is int and errors >= 0
            and type(retries) is int and retries >= 0
            and type(snapshot) is bool
            and (
                (snapshot and type(ready) is int and ready >= 0
                 and type(ids) is list and len(ids) == ready
                 and all(type(post_id) is int for post_id in ids))
                or (not snapshot and ready is None and ids is None)
            )
            and (
                (published > 0 and reason is None)
                or (published == 0 and reason in {
                    "NO_READY", "READY_BLOCKED_BY_VALIDATION",
                    "PUBLISHER_INTERNAL_ERROR", "INSUFFICIENT_EVIDENCE",
                })
            )
            and (expected_code == 75) == (errors + retries > 0)
            and (reason != "NO_READY" or (snapshot and ready == 0))
        )
except (TypeError, ValueError, KeyError, AttributeError):
    ok = False
sys.exit(0 if ok else 1)
' 2>/dev/null; then
      # Exit 0/75 sem saída ou JSON inválido é uma inconsistência, nunca
      # sucesso parcial. A saída original permanece no log próprio da janela.
      printf '%s\n' "$out" > "$RUN_LOG"
      finalize_window_report 1 "$publish_status" "PUBLISHER_INCONSISTENCY"
      "$PYTHON_BIN" "$ROOT/hermes/relatorio_publicacao.py" < "$RUN_LOG" || true
      exit 1
    fi
    printf '%s\n' "$out" > "$RUN_LOG"
    finalize_window_report 0 "$publish_status" "PARTIAL_SUCCESS"
    if ! "$PYTHON_BIN" "$ROOT/hermes/relatorio_publicacao.py" < "$RUN_LOG"; then
      printf '[%s] falha ao gerar relatorio\n' "$(date -Iseconds)" >&2
    fi
    exit 0
  fi

  # Não há produtor confiável de retry_safe/write_started no CLI atual.
  # Qualquer falha sem sucesso comprovado encerra a janela sem replay.
  if printf '%s\n' "$out" | "$PYTHON_BIN" -c 'import json, sys; value = json.load(sys.stdin); sys.exit(0 if isinstance(value, dict) else 1)' 2>/dev/null; then
    printf '%s\n' "$out" > "$RUN_LOG"
    finalize_window_report 1 "$publish_status" "PUBLISHER_INTERNAL_ERROR"
    "$PYTHON_BIN" "$ROOT/hermes/relatorio_publicacao.py" < "$RUN_LOG" || true
    exit 1
  fi

  printf 'publish-ready falhou sem prova de retry seguro; janela encerrada\n' >&2
  printf '%s\n' "${out:-publish-ready sem saída estruturada}" > "$RUN_LOG"
  finalize_window_report 1 "$publish_status" "PUBLISHER_INTERNAL_ERROR"
  "$PYTHON_BIN" "$ROOT/hermes/relatorio_publicacao.py" < "$RUN_LOG" || true
  exit 1
