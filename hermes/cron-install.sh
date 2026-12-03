#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
# Cinco posts por sessão amortizam o prompt/skill do agente; duas horas ainda
# preservam boa cadência editorial sem manter uma sessão LLM a cada meia hora.
SCHEDULE="${1:-every 2h}"
SKILL_NAME="unicorniohater-editor"
JOB_NAME="UnicornioHater editorial pending"
SKILL_DIR="$HERMES_HOME/skills/$SKILL_NAME"
SCRIPTS_DIR="$HERMES_HOME/scripts"
MONITOR_SCRIPT="$SCRIPTS_DIR/unicornio-editor-monitor.sh"
JOBS_FILE="$HERMES_HOME/cron/jobs.json"

mkdir -p "$SKILL_DIR" "$SCRIPTS_DIR"
cp "$ROOT/hermes/SKILL.md" "$SKILL_DIR/SKILL.md"
# Referencias do skill (politica de imagens + pitfalls de operacao) — o
# SKILL.md aponta para elas; sem copiar o agente tentaria ler arquivos que
# nao existem (chamadas desperdicadas).
if [ -d "$ROOT/hermes/references" ]; then
  cp -r "$ROOT/hermes/references" "$SKILL_DIR/"
fi
# Monitor: script barato e ESTAVEL consumido pelo --monitor-script do Hermes.
# Enquanto a saida (hash) nao muda, o agente LLM nao e acordado — idle custa
# zero tokens. Ele precisa residir sob $HERMES_HOME/scripts/ (exigencia do
# hermes cron) e rodar do workdir do projeto para achar .env e o CLI.
# Substitui o placeholder pelo caminho real do projeto (o script vive sob
# $HERMES_HOME/scripts/, fora do workdir, entao nao pode inferir ROOT sozinho).
# Renderiza em arquivo temporario e valida antes de substituir o monitor ativo:
# uma falha de interpolacao nunca pode deixar o cron com um monitor quebrado.
RENDERED_MONITOR="$MONITOR_SCRIPT.tmp.$$"
trap 'rm -f "$RENDERED_MONITOR"' EXIT
sed "s|@PROJECT_ROOT@|$ROOT|g" "$ROOT/hermes/monitor.sh" > "$RENDERED_MONITOR"
"$ROOT/hermes/validate-monitor.sh" "$RENDERED_MONITOR" "$ROOT"
chmod +x "$RENDERED_MONITOR"
mv -f "$RENDERED_MONITOR" "$MONITOR_SCRIPT"
trap - EXIT

# O job editorial usa o executor V1. O instalador deve ser a fonte persistente
# dessa decisão: uma reinstalação não pode reintroduzir v2-cycle nem criar outro
# job editorial. O V2 continua isolado e não é tocado por esta sessão.
PROMPT='Execute o lifecycle editorial V1 do Unicornio-Agent neste workdir. Use somente o CLI V1 e a ordem cards --compact, prepare-batch, editorial-generate-batch, media-resolve-batch quando houver déficit, e apply-batch/apply --compact. Antes de cada comando, confirme que o post está pending, elegível, fora de quarentena, sem cooldown ativo e sem _hermes_work_state V2; um V2 válido ou inválido deve ser deixado para o executor V2 e nunca convertido em NEW. Preserve snapshots, _hermes_state, tentativas, cooldowns, manifests, MediaRegistry e locks. Não use v2-cycle, v2-run, start-v2-cycle, --fresh ou qualquer supervisor V2. Não publique nem altere status WordPress. Em batches, lock_blocked significa bloqueio individual: registre o item, não tente remover/reconciliar o lock (inclusive o lock 115866), e continue com os demais cards elegíveis em microbatches de no máximo dois; para cinco cards com o primeiro bloqueado, processe os outros quatro sem duplicar IDs. Não pare o ciclo por bloqueio individual (lock, retomada, H2/layout, mídia ou checklist). Drene os cards restantes em microbatches e, ao buscar mais, exclua todos os IDs já tentados com --exclude-post-id repetido. Pare por falha global, limite de tempo ou orçamento. Um lock_blocked anterior ao início real do apply não consome orçamento. Pare quando cards retornar count=0/stop ou o orçamento da sessão terminar. Se editorial-generate-batch retornar error_code=rate_limited, não repita a inferência nem gere batch novo: respeite retry_after_seconds/retry_at, aguarde o monitor estável liberar o cooldown e retome exatamente resume_batch_id usando work/batches/<batch_id>/editorial.input.json. Reutilize editorial.output.json já validado; nunca sobrescreva um output incompatível nem apague o marcador de cooldown manualmente. No apply, READY só é aceito após checklist, uploads, HTML, featured e readback; falhas de visão sem evidência verificável de vision_analyze permanecem bloqueadas. Uma segunda execução idêntica deve retornar noop e não repetir custo, upload ou chamada externa. Relate os resultados estruturados e qualquer bloqueio sem tentar contorná-lo.'

# O Hermes exige monitor_script como NOME relativo a $HERMES_HOME/scripts/
# (caminho absoluto e rejeitado no create). O script ja foi copiado para la.
MONITOR_BASENAME="$(basename "$MONITOR_SCRIPT")"

# ── Idempotencia: NAO duplicar jobs ────────────────────────────────────────
# O `hermes cron create` SEMPRE cria um job novo; rodar o install de novo
# duplicava os crons. Aqui lemos `~$HERMES_HOME/cron/jobs.json` e:
#   * nenhum job com JOB_NAME  -> cria;
#   * um job com JOB_NAME      -> EDITA (atualiza schedule/prompt/skill/monitor);
#   * varios com JOB_NAME      -> remove os excedentes e edita o primeiro
#                                 (limpa duplicatas deixadas por installs antigos).
JOBS_JSON=$(cat "$JOBS_FILE" 2>/dev/null || echo '{"jobs":[]}')

# Extrai os ids (em ordem) dos jobs cujo name == JOB_NAME.
mapfile -t MATCH_IDS < <(OPENAI_JOBS_JSON="$JOBS_JSON" OPENAI_JOB_NAME="$JOB_NAME" python3 - <<'PYEOF'
import json, os
try:
    data = json.loads(os.environ.get("OPENAI_JOBS_JSON", "{}"))
except ValueError:
    data = {}
name = os.environ.get("OPENAI_JOB_NAME", "")
ids = [j.get("id", "") for j in (data.get("jobs") or []) if (j.get("name") or "") == name]
for i in ids:
    print(i)
PYEOF
)

if [ "${#MATCH_IDS[@]}" -eq 0 ]; then
  echo "cron: nenhum job \"$JOB_NAME\" — criando..."
  hermes cron create "$SCHEDULE" "$PROMPT" \
    --name "$JOB_NAME" \
    --skill "$SKILL_NAME" \
    --workdir "$ROOT" \
    --monitor-script "$MONITOR_BASENAME"
else
  PRIMARY="${MATCH_IDS[0]}"
  if [ "${#MATCH_IDS[@]}" -gt 1 ]; then
    echo "cron: ${#MATCH_IDS[@]} jobs duplicados \"$JOB_NAME\" — removendo excedentes e mantendo $PRIMARY..."
    for dup in "${MATCH_IDS[@]:1}"; do
      echo "cron: removendo duplicado $dup"
      hermes cron remove "$dup" || echo "cron: falha ao remover $dup (ignore)"
    done
  else
    echo "cron: job \"$JOB_NAME\" ja existe ($PRIMARY) — atualizando..."
  fi
  hermes cron edit "$PRIMARY" \
    --schedule "$SCHEDULE" \
    --prompt "$PROMPT" \
    --skill "$SKILL_NAME" \
    --workdir "$ROOT" \
    --monitor-script "$MONITOR_BASENAME"
  echo "cron: job \"$JOB_NAME\" atualizado ($PRIMARY)"
fi

# O state.db atual persiste o ID do cron. Mantê-lo no .env torna o teto diário
# e o relatório exatos; o fallback por cwd só é seguro em instalações Hermes
# legadas. Resolve novamente após create porque o ID não existia no JSON inicial.
EDITORIAL_JOB_ID="$(OPENAI_JOBS_FILE="$JOBS_FILE" OPENAI_JOB_NAME="$JOB_NAME" python3 - <<'PYEOF'
import json
import os
from pathlib import Path

try:
    data = json.loads(Path(os.environ["OPENAI_JOBS_FILE"]).read_text())
except (OSError, ValueError):
    data = {}
name = os.environ["OPENAI_JOB_NAME"]
ids = [str(job.get("id", "")) for job in (data.get("jobs") or []) if job.get("name") == name]
print(ids[0] if ids else "")
PYEOF
)"

if [[ "$EDITORIAL_JOB_ID" =~ ^[A-Za-z0-9_-]+$ ]]; then
  ENV_FILE="$ROOT/.env"
  if [ -f "$ENV_FILE" ]; then
    if grep -q '^HERMES_EDITORIAL_CRON_JOB_ID=' "$ENV_FILE"; then
      sed -i "s|^HERMES_EDITORIAL_CRON_JOB_ID=.*|HERMES_EDITORIAL_CRON_JOB_ID=$EDITORIAL_JOB_ID|" "$ENV_FILE"
    else
      printf '\nHERMES_EDITORIAL_CRON_JOB_ID=%s\n' "$EDITORIAL_JOB_ID" >> "$ENV_FILE"
    fi
    echo "cron: ID editorial registrado para medição e teto de custo ($EDITORIAL_JOB_ID)"
  else
    echo "cron: .env ausente; não foi possível registrar o ID editorial" >&2
  fi
else
  echo "cron: não foi possível resolver o ID editorial; custo continuará sem atribuição exata" >&2
fi
