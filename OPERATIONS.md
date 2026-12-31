# Operacao

## Primeiro deploy

```bash
sudo mkdir -p /opt/unicorniohater-editorial-agent
sudo chown "$USER":"$USER" /opt/unicorniohater-editorial-agent
cp -a . /opt/unicorniohater-editorial-agent/
cd /opt/unicorniohater-editorial-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[media-search]'
cp .env.example .env
```

### Estado de publicação por janela

`work/publish-windows/<window_id>.json` é histórico operacional imutável de
cada janela do Publisher. Backups, snapshots, restaurações e deploys devem
preservar esse diretório junto com `work/publish-window.log`, que permanece
somente como compatibilidade para a última janela. Nunca limpar ou substituir
esses relatórios sem preservar os arquivos históricos.

Edite `.env` e comece com:

```env
EDITOR_DRY_RUN=true
```

## Retomada de mídia em bloqueios mistos do V1

O mesmo `backups/<post_id>/editorial.partial.json` registra evidência de
anexos por post, independentemente de PARTIAL ou BLOCKED. Uma revisão do
rascunho pode reaproveitar anexos do mesmo contexto sem usar as antigas
posições. A identidade do anexo, MIME, dimensões e SHA-256 são verificadas
antes de o retry reduzir o déficit. A capa não ocupa a cota inline.

Resultado incerto de upload conserva a intenção sem repetir o POST. A
reconciliação adota somente uma correspondência única com identificador
da tentativa e bytes idênticos. Sem prova positiva, exige revisão desse
post, sem apagar o anexo nem travar os irmãos do lote. O cron de limpeza
do projeto não apaga o manifesto nem opera sobre a biblioteca WordPress.

READY continua sujeito a todo o checklist. Uma retomada com progresso de
mídia só é encerrada depois de confirmação REST do manifesto, hash, status
e conteúdo. Um upload histórico sem registro transacional não se torna
aprovado por estar na biblioteca.

### Divergência numérica de mídia nos cards

`partial_media_drift` compara a contagem persistida com a derivada do HTML
de trabalho e dos registros de mídia. É telemetria, não um gate de admissão.
Para um card elegível, execute o preparo oficial e consuma seu resultado;
a verificação de identidade da retomada e a cota do HTML atual continuam
obrigatórias. Não edite nem descarte checkpoints para zerar a divergência.

## Preparação de estrutura antes da mídia no V1

O envelope editorial pode sinalizar uma divergência observada entre a
contagem prometida e os itens estruturados do rascunho. O modelo deve
conferir a fonte e corrigir o texto, sem ver a cota de imagens, inventar
itens ou apagar conteúdo válido. Em matérias genuinamente multijogo,
ele recebe a instrução de produzir uma seção escrita por jogo. A validação
dos H2, dos alvos e da lista continua independente e por post.

Em artigos comuns frescos, sem imagens nem progresso retido, a
normalização de parágrafos pode tentar duas passagens no máximo, usando
as mesmas quebras seguras de sentença. O segundo passe só ocorre quando o
primeiro modificou o HTML mas ainda faltam parágrafos. Texto, cota e
espaçamento permanecem inalterados; se o planejador continuar sem slots,
descarta-se a reestruturação e os outros posts do lote seguem.

## Continuidade da sessão V1

Um impedimento local não consome a vaga de um irmão. Drene o retorno de
`cards` em microlotes de até dois; para buscar outros IDs, passe
`--exclude-post-id ID` para cada ID já tentado. Essa exclusão só vale para a
consulta e não muda o estado, retry ou os locks. A cópia instalada da skill
`unicorniohater-editor` deve incluir a seção de continuidade ao implantar a
mudança. Não reinstale o cron apenas para atualizar essa seção; preserve sua
cadência, monitor e configurações. Em paradas, separe motivo por post de
orçamento, tempo, instabilidade e integridade globais.

### Recusa estrutural e recibo do Editorial

O diagnóstico no preparo não veta o HTML original. Depois da geração e antes da
busca, o plano valida a capacidade do HTML definitivo. Falta de abertura
substantiva ou de espaçamento é recusa por ID, sem baixar mídia nem consumir vaga
de apply. A normalização só usa divisões seguras e não relocaliza mídia retida.
O adiamento local da estrutura, quando revisão e preparo conferem sob o lock do
post, dura no máximo 30 minutos e não muda o estado do WordPress. Mudança da fonte,
preparo mais novo comprovado ou expiração liberam nova avaliação. Um recibo de
adiamento malformado bloqueia só o ID e permanece intacto; falha de leitura de
armazenamento não é tratada como dado corrompido.

Com `HERMES_SESSION_ID`, as etapas observadas ficam em
`work/editorial-cycle-*.json`. No fim da sessão, a skill chama
`editorial-cycle-finish --reason … --root .` uma vez. Uma interrupção pode
deixar o recibo aberto e indica motivo terminal não confirmado, mesmo que algum
comando tenha retornado zero. IDs ainda aguardando etapa não são reprovados.
`single_checkout_source_sha` só é preenchido quando todas as etapas puderam
ser ligadas ao mesmo checkout de código limpo; não substitui manifesto e
readback para comprovar READY/publicação.

A seção aditiva de diagnóstico mantém o último resultado observado por ID e
etapa em `post_progress`, referenciando a invocação original em `stages`. Um
`no_post_result` informa ausência de resultado no comando, não reprovação; um
`not_processed` exige ID explicitamente retornado como restante. Cada
`command_duration_ms` é do comando completo; `apply_duration_ms` por ID
aparece apenas quando a chamada individual foi cronometrada. As projeções
`budget_before`/`budget_after` são observações do ledger já feitas pelo
comando, não estimativas quando uma etapa não expõe o saldo. O código de
adiamento, a fase e o modo de retomada são registrados somente quando
observados. Nenhum desses dados muda a fila, o lock ou o critério de READY.

## Seleção de cards e diagnóstico de timeout

`cards` percorre a fila em páginas leves (até 100 itens por consulta) e só
carrega o post completo e diagnostica a imagem featured dos cards selecionados.
O limite `EDITOR_CARDS_SELECTION_TIMEOUT_SECONDS` controla o prazo total da
seleção (default `150`, máximo `175` segundos); cada consulta REST usa o tempo
restante, sem alterar `EDITOR_HTTP_TIMEOUT`. Um timeout retorna erro JSON com
`error_code` (`cards_selection_timeout`, `wordpress_timeout` ou
`ledger_lock_timeout`), nunca uma fila vazia.

Se a descoberta parar cedo (por volume suficiente ou pelo orçamento), o próximo
`cards` retoma da primeira página não lida e também revisita o início quando
houver tempo. O cursor local `work/v1-cards-scan.json` é apenas uma indicação
de paginação, é reiniciado ao chegar ao fim e não altera elegibilidade nem
rotação de preparação. O limite de 100 páginas consultadas por chamada permanece.
Uma recusa de preparo por inconsistência comprovada do progresso parcial
registra a vez na rotação para deixar os demais avançarem; não altera o
estado, o retry ou o orçamento do post recusado. Falhas de autenticação,
transporte ou de leitura não comprovam inconsistência e não avançam a vez.

Em `cards --compact`, `pending_scan_complete=true` exige uma varredura
contínua desde a primeira página que encontrou o fim. `false` com
`has_more_pending=true` indica que ainda pode haver candidatos fora da seleção
amostrada, inclusive após uma retomada. Falhas REST continuam sendo erros
explícitos. Tempos por página, hidratação, featured,
filtragem e lock/leitura do ledger são registrados em `work/telemetry.jsonl`,
sem conteúdo de post ou identificadores de owner.

## Limite de taxa e retomada editorial

Para trabalho novo, rode `prepare-batch` sem `--batch-id` e use o
`editorial_input` retornado. Um ID explícito só é aceito se ainda não
estiver reservado. `batch_already_initialized` é uma colisão local, não
HTTP 429: preserve o diretório, mesmo vazio ou incompleto, e use um ID
gerado para trabalho novo apenas se não houver retomada 429 pendente.

HTTP 429 do provider editorial é devolvido como erro JSON com `error_code`,
`status_code`, `retry_after_seconds`, `retry_at` e `resume_batch_id`. O cabeçalho
`Retry-After` aceita delay-seconds ou HTTP-date, é limitado a sete dias e não
causa `sleep` dentro do processo. Sem valor utilizável, o cooldown local é de
cinco minutos. O estado é persistido atomicamente em
`work/editorial-provider-backoff.json`; estado inválido bloqueia chamadas novas.
Admissão, leitura do cache, chamada ao provider e gravação do output são
serializadas entre processos; uma segunda execução do mesmo batch reutiliza a
saída validada em vez de duplicar a chamada.

Após o vencimento, retome exatamente
`work/batches/<resume_batch_id>/editorial.input.json` com
`editorial-generate-batch`, sem repetir `prepare-batch`. Enquanto esse batch não
for resolvido, outro batch recebe `batch_resume_required`. Uma saída editorial
existente só é reutilizada quando o hash da entrada, o `batch_id` e os IDs
coincidem e o sidecar `editorial.output.json.integrity.json` confirma o hash dos
bytes da saída; saída incompatível resulta em `batch_output_conflict`, sem
sobrescrita ou nova chamada ao provider. O sidecar detecta corrupção/edição
acidental, mas não é uma assinatura contra um processo com permissão de escrita
no mesmo diretório. A telemetria registra `editorial_provider_rate_limited`,
`editorial_provider_retry_completed` e `editorial_output_reused`, sem conteúdo
editorial. O CLI mantém o marcador expirado até registrar e imprimir a resposta
estruturada; se o registro ou a saída falhar, a próxima execução deve retomar o
mesmo batch e reutilizar os artefatos persistidos. Chamadores da API Python
também mantêm o marcador por padrão e devem chamar
`complete_editorial_backoff(root, batch_id)` somente depois de consumir os
artefatos necessários com sucesso. O JSON de backoff é o estado autoritativo;
eventos append-only de telemetria são best-effort e nunca autorizam repetir o
provider ou limpar um marcador inválido.

## Smoke test

### Paridade do ambiente de testes

Os testes de `source_verify` dependem dos codecs e das versões declaradas no
projeto. Execute-os em um ambiente virtual, especialmente em hosts Debian que
bloqueiam instalação global via PEP 668:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest -q tests/test_source_verify.py tests/test_source_verify_fase5.py
```

Não use `pip install --user` no Python do sistema. Se `ImageHash` estiver
ausente, os testes de recompressão visual falham fechados por projeto; isso é
diferença de ambiente, não autorização para relaxar a verificação de origem.

```bash
unicornio-editor list-pending
unicornio-editor prepare ID
```

## Política de aquisição de mídia

A configuração efetiva é `MEDIA_SOURCE_POLICY` (`credit_only` por default no
loader de produção; `strict` preserva a antiga exigência de página-fonte). Em
`credit_only`, URL direta HTTP(S) + crédito visível são obrigatórios; sem crédito
o sistema registra `Crédito da imagem: domínio de hospedagem: <host>.` Essa
etiqueta não identifica autor nem prova origem/licença. Logs, manifesto e
readback devem manter `source_page_verified=false` e `rights_verified=false`.
As demais validações (relevância, integridade, WebP/dimensões, duplicidade,
featured, checklist e readback) permanecem ativas.

## Teste de mídia licenciada
Esta checagem manual é uma validação separada do modo de política `strict`; não
é requisito para aceitar mídia sob `credit_only`. O upload só ocorre quando a
página original declara um Schema.org `ImageObject` com o `contentUrl` exato e a
licença compatível. Páginas sem essa evidência são rejeitadas, mesmo que o plano
do agente declare CC. Baixe somente para área temporária, converta para WebP e
envie pela Media Library local; não use bucket/CDN externo. Confirme no
attachment o crédito e os metadados de licença.

```bash
unicornio-editor upload-image "URL_DA_IMAGEM" \
  --slug teste-offload \
  --alt "Imagem de teste" \
  --title "Teste do agente"
```

Confirme que o attachment apareceu na Media Library local com crédito e licença registrados. Não há dependência de WP Offload Media, bucket ou CDN externo.

## Ativar escrita
Depois de revisar varios dry-runs:

```env
EDITOR_DRY_RUN=false
```

## Admissão do V2 editorial

O cron do V2 só processa posts cuja data original do WordPress seja igual ou
posterior ao marco fixo configurado em `EDITOR_V2_ADMISSION_AFTER`. O filtro é
aplicado antes de cooldown e scheduler; portanto um post admitido continua
normalmente pelos retries de `RELEVANCE`, `EDITORIAL`, `MEDIA` e `VALIDATE`.

Configure o marco com data e fuso explícitos:

```env
EDITOR_V2_ADMISSION_AFTER=2026-10-06T22:30:00-03:00
```

Se a variável estiver ausente ou inválida, a fila fecha com segurança e nenhum
post é selecionado. Posts anteriores permanecem intactos e aparecem no
relatório como `historical_excluded`; não têm cooldown, tentativas ou estado
alterados. O relatório do `v2-run` também expõe `pending_total`,
`admitted_pending`, `eligible_ids`, `cooldown_ids` e
`historical_excluded_ids` para auditoria.

Para a execução contínua, use `v2-cycle`. Ele faz preview e write-mode pinados
por rodada, mantém o lock durante o ciclo e grava `work/v2-cycle/state.json` e
`journal.jsonl`. Uma execução interrompida é retomada automaticamente; não use
`--fresh` para descartar um checkpoint `running`. O relatório final inclui
`ready_count`, `unique_posts`, `attempts_total`, `rounds`, `phase`,
`drain_rounds`, `elapsed_seconds` e `stop_reason`. Após estagnação, a fase
`DRAINING` fecha novas admissões e tenta somente retries elegíveis até
`EDITOR_V2_CYCLE_MAX_DRAIN_ROUNDS`.
Qualquer retry editorial que não pertença a `seen_post_ids` consome uma
admissão nova; portanto não entra durante `DRAINING`. Se uma autorização
pendente antiga contrariar esse contrato e não houver journal nem evidência de
write no readback, o ciclo registra `round_authorization_invalidated`, remove
somente a pendência e preserva o histórico das rodadas anteriores. Com
evidência parcial, a retomada permanece bloqueada para reconciliação por post.
Uma reconciliação só aceita journal com o mesmo `cycle_id` e `cycle_round` da
autorização pendente; registros de outro ciclo nunca são prova suficiente.
Se o journal válido comprovar que uma autorização inválida chegou a executar,
o runtime registra `round_reconciled_out_of_budget`, preserva os detalhes por
post e limpa somente a pendência. Essa anomalia não incrementa `rounds`,
`seen_post_ids` ou `attempts_by_post`, nem autoriza novo write.
Antes de invalidar, o runtime verifica também o status WordPress e o
MediaRegistry em modo somente leitura.
O limite de duração conta apenas o tempo de execução das sessões, não o
intervalo em que o checkpoint ficou pausado entre invocações.

### Quarentena operacional por post

`config/v2-quarantine.json` é uma política obrigatória para o scheduler. Um
arquivo ausente ou inválido bloqueia a seleção de todos os posts (o preview
expõe `quarantine_policy_error`). A entrada atual mantém o post `115152` fora
do cron e também bloqueia `v2-run --post-id 115152`, porque os marcadores de
reentrada disponíveis não comprovam autoria humana. O preview mostra
`request_reason=quarantined` e o motivo registrado sem alterar lifecycle,
tentativas ou cooldown.

Para retirar uma quarentena, use uma alteração revisada da política: remova a
entrada ativa e acrescente em `release_history` o `post_id`, `authorization_id`,
`authorized_by` e o motivo da liberação. A revisão deve conferir a autorização
em fonte independente; os campos do arquivo são trilha declarativa, não prova
criptográfica de identidade. Não edite a política diretamente em produção nem
reative crons antes de verificar o preview individual e a aprovação humana.

## Estratégia de busca de mídia

O modo `auto` tenta `duckduckgo,bing,yandex,google` nessa ordem. O pacote
opcional `ddgs` é instalado por `pip install -e '.[media-search]'`; se estiver
ausente, o relatório registra `provider_unavailable` e continua nos fallbacks.
Por padrão, `EDITOR_MEDIA_SEARCH_REQUIRED_PROVIDERS=bing,yandex`: somente esses
providers obrigatórios, quando executados e verificados, comprovam
`EXHAUSTED_VERIFIED`. Falhas em DuckDuckGo ou Google HTML ficam visíveis, mas
não invalidam o plano obrigatório. Uma falha em Bing/Yandex, inclusive
`js_required`, CAPTCHA, cooldown ou erro técnico, impede essa prova. Não há
tentativa de contornar desafios ou política de acesso. Google Browser/Playwright
não é suportado. DDGS é um adapter não oficial sujeito a mudanças; não se deve
tratar suas respostas como fonte independente do Bing sem medir a sobreposição
e o ganho de imagens distintas aprovadas.
O adapter usa o bundle PEM legível do OpenSSL por padrão; para uma CA específica,
defina `EDITOR_DDGS_CA_BUNDLE` para um arquivo legível. Não altere permissões
globais de certificados nem desative a verificação TLS. Respostas não-200, como
`202`, são falhas técnicas e não justificam `EXHAUSTED_VERIFIED`.
O diagnóstico DDGS distingue `vqd_bootstrap` de `image_search` e registra
somente o rótulo do estágio e o status HTTP (sem URL, token ou corpo). Um `202`
isolado não confirma CAPTCHA/proteção antibot; não há retry imediato nem
cooldown automático baseado apenas nesse status.

## Instalar cron Hermes
Copie/linke `hermes/SKILL.md` para a pasta de skills do Hermes com o nome `unicorniohater-editor` e rode:

```bash
./hermes/cron-install.sh
```

O instalador registra automaticamente no `.env` o ID do job editorial criado
(ou já existente), para que o relatório e o teto diário usem atribuição exata.
Confira o valor após a instalação; só o altere manualmente em uma recuperação:

```env
HERMES_EDITORIAL_CRON_JOB_ID=ID_DO_JOB_EDITORIAL
# Teto inicial por 24h; o monitor não acorda o LLM ao atingi-lo.
HERMES_EDITORIAL_DAILY_COST_LIMIT_USD=1.20
```

O monitor é orientado a eventos: ele acorda o agente quando a assinatura da
fila muda, não a cada polling enquanto houver backlog. O instalador usa
`every 2h` por padrão e processa até cinco posts por sessão; para aplicar essa
alteração ao job instalado, execute novamente `./hermes/cron-install.sh`.
O freio prefere o ID informado no `state.db`; em versões sem essa coluna, usa
o diretório do projeto (`cwd`/`git_repo_root`), sem misturar outros crons.

## Rollback
Cada `prepare` salva um snapshot JSON completo do post em `backups/` antes do trabalho. O rollback pode ser feito manualmente a partir do `content.raw`, metas e featured media do snapshot.

## Recuperação administrativa de ciclo V2 bloqueado

`v2-recover-cycle` é separado de `v2-cycle-abandon`. Ele só aceita um
checkpoint `running` em `ADMISSION`, exige a seleção, autorização e os
`run_id` exatos, reconcilia cada post com journal, MediaRegistry e readback
WordPress, e não faz writes no WordPress. A classificação da rodada auditada
é:

- `COMMITTED_NO_REPLAY`: `115890`, `115892`, `115894` — preservados fora da quarentena;
- `UNCERTAIN_ISOLATED`: `115864` — efeitos de mídia preservados e replay proibido;
- `NOT_EXECUTED`: `115866` — ausência de Writer/uploads/efeitos da autorização comprovada;
- `PRE_WRITER_RECOVERABLE`: somente quando todos os gates do contrato existente forem satisfeitos.

A operação grava a intenção e a transição em `work/v2-cycle/transitions/<isolation_id>.json`.
Cada fase valida hashes do checkpoint, journal, quarentena e snapshots arquivados
antes de escrever. Archives e históricos de outras operações nunca são
sobrescritos. Uma interrupção pode ser retomada apenas se os hashes permitidos
para a fase ainda coincidirem; qualquer divergência bloqueia sem sobrescrever.
Posts com efeitos incertos são arquivados por hash e adicionados à quarentena;
posts comprovadamente não executados permanecem aptos para um ciclo futuro.
Journals, sidecars, manifestos, backups, batches e MediaRegistry são copiados
sem alteração. Não use este comando para fabricar `NOT_EXECUTED` nem para
contornar evidência de mídia.

Sempre execute primeiro o preview. O `--apply` requer a mesma evidência JSON
salva pelo preview, autorização operacional explícita e readback do preview:

```bash
unicornio-editor v2-recover-cycle \
  --root /caminho/do/repo \
  --cycle-id CICLO_ATUAL \
  --authorization-id AUTORIZACAO_DA_RODADA \
  --pending-round 3 \
  --selected-ids 115890,115892,115894,115864,115866 \
  --committed-post-ids 115890,115892,115894 \
  --uncertain-post-ids 115864 \
  --not-executed-post-ids 115866 \
  --run-ids 115890=RUN_A,115892=RUN_B,115894=RUN_C,115864=RUN_D \
  --operator-authorization TICKET_AUDITAVEL \
  --new-cycle-id NOVO_CICLO
```

Para aplicar, reutilize o JSON completo salvo pelo preview com
`--preview-evidence /caminho/preview.json` e acrescente `--apply`. A saída
idempotente da mesma operação é `already_applied`; uma operação com outro
`isolation_id` não reutiliza esse histórico. `wordpress_writes: 0` e
`replay: false` são obrigatórios tanto no preview
quanto no resultado da aplicação. Não execute `--fresh`, Writer, upload ou
retry como parte desta transição.

### Integridade do journal agregado do ciclo

`work/v2-cycle/journal.jsonl` é histórico append-only e pode conter eventos de
vários ciclos. O leitor estrito aceita JSONL e objetos JSON históricos
multilinha, sem reformatar o arquivo. Os novos appends são serializados com
`flock`, validam o fluxo completo antes de salvar o checkpoint e acrescentam
um delimitador quando um objeto legado válido não termina com newline.

UTF-8 inválido, evento truncado, JSON malformado, chave duplicada, evento
duplicado ou identidade conflitante bloqueiam a operação; não acrescente
newline, não descarte linhas e não edite o journal manualmente. Faça primeiro
uma cópia somente leitura e investigue a origem. A validação correlaciona cada
autorização por `cycle_id + round_number + authorization_id`; múltiplos ciclos
históricos no mesmo arquivo são normais, mas não podem autorizar um checkpoint
de outro ciclo.

### Ciclo de vida e reconciliação dos locks por post

`work/locks/<post_id>.lock` combina o lock do kernel com um registro de owner.
TTL é apenas informação de heartbeat; não autoriza substituir um registro
unreleased. Identidades completas podem ser classificadas como ativas ou
encerradas com prova local de processo/PID. Locks legados sem host ou identidade
de processo são `legacy_unverifiable` e permanecem bloqueados, mesmo quando o
lock do kernel está livre. Não remova o arquivo nem tente novamente o Writer
para contornar esse bloqueio.

`v2-lock-reconcile` é para owner local cujo processo encerrado foi comprovado.
O preview deve ser preservado e o apply exige o hash lógico e o snapshot exato
do arquivo:

```bash
PYTHONPATH=src .venv/bin/python -m unicornio_editor.cli \
  v2-lock-reconcile POST_ID --root "$ROOT"

PYTHONPATH=src .venv/bin/python -m unicornio_editor.cli \
  v2-lock-reconcile POST_ID --root "$ROOT" --apply \
  --expected-sha256 OWNER_RECORD_SHA256 \
  --expected-device DEVICE --expected-inode INODE \
  --expected-mtime-ns MTIME_NS --expected-bytes-sha256 RAW_BYTES_SHA256
```

Para registros legados ambíguos, `v2-lock-legacy-reconcile` só propõe uma
recuperação. Apply é uma ação administrativa separada: requer o preview exato,
um arquivo externo de prova que vincule os hashes/inode/mtime observados e
declare que a origem foi verificada e todos os writers estão parados, mais
`--authorized-by` e `--authorization-id`. O programa valida formato e vínculo
ao snapshot, mas não consegue verificar a verdade dessas afirmações externas;
elas precisam ser confirmadas independentemente e referenciadas por hash. A
auditoria local é privada (modo 0600), redigida e idempotente. Divergência,
auditoria interrompida ou readback inconsistente permanece bloqueada.

```bash
PYTHONPATH=src .venv/bin/python -m unicornio_editor.cli \
  v2-lock-legacy-reconcile POST_ID --root "$ROOT" \
  > /caminho-protegido/legacy-lock-preview.json

PYTHONPATH=src .venv/bin/python -m unicornio_editor.cli \
  v2-lock-legacy-reconcile POST_ID --root "$ROOT" --apply \
  --preview-evidence /caminho-protegido/legacy-lock-preview.json \
  --external-proof /caminho-protegido/external-proof.json \
  --authorized-by OPERADOR --authorization-id TICKET_AUDITAVEL
```

Reconciliar um lock só atualiza seu registro administrativo; não confirma o
estado do ciclo, do WordPress ou do MediaRegistry, não remove quarentena e não
autoriza replay. Esta documentação não implica nem executa operação em
produção.

### Capa original no Editorial V1

O CLI adota `EDITOR_V1_ORIGINAL_COVER_ONLY=true` por padrão. O resolver só
busca imagens para o corpo e continua usando a visão nesse fluxo. A capa é
o anexo indicado pelo WordPress: se já estiver em WebP 1280×720, mantém o
ID; se não, converte o mesmo arquivo e reaproveita a conversão verificada
nas próximas tentativas. A capa não é avaliada semanticamente e o resolver
não procura substitutas. Se não houver capa, o post fica fora de READY até
a inclusão manual no WordPress. A política do V2 não muda.

### H2 antes da busca de mídia V1

Em `credit_only`, o resultado editorial recém-gerado de um post V1 novo
pode receber H2 para jogos já identificados no texto e na fonte. O reparo
preserva o texto e nomeia uma seção genérica inequívoca ou insere um H2
antes de um parágrafo de abertura inequívoco. Formatos protegidos, listas,
mídia já presente, retomadas, menções incidentais e casos ambíguos não são
reescritos. A atribuição aos slots, os limites e o checklist continuam os
mesmos. O hash do output reparado é registrado antes da busca e o apply verifica
que a fonte do WordPress ainda corresponde ao preparo.

### Diagnóstico do recibo Editorial V1

O motivo terminal descreve a sessão; não substitui a disposição de cada post.
Nos resultados por ID, `reason_category` agrupa os códigos conhecidos sem
substituir `reason_code`. Um código sem evidência no recibo deve ser buscado
no manifesto do mesmo lote, não interpretado como falha de mídia.

Em `global_failure`, `terminal.diagnostic` aponta para o último comando
somente quando ele próprio reportou falha global. Nesse caso, preserva
a etapa, a invocação e os campos técnicos permitidos, sem copiar mensagens
de erro, HTML ou URLs. `evidence=not_recorded` significa que o orquestrador
declarou a falha, mas o recibo não comprova a causa. Consulte a mesma
sessão do cron; não aumente o orçamento ou reexecute trabalhos já aplicados
com base apenas no motivo terminal.

Os recibos novos distinguem `terminal.reported_reason` (declaração do caller)
de `terminal.observed_reason`, `evidence_status` e `next_action`. O diagnóstico
anterior e a enumeração legada de `terminal_reason` continuam disponíveis
para compatibilidade, mas não comprovam a causa sozinhos. Um teto observado
depois de um comando é uma condição objetiva de parada, não a causa de uma
falha daquele comando. Uma seleção parcial ou desconhecida sem IDs retornados
não comprova fila vazia; uma declaração `complete` sem evidência não fecha como
conclusão normal. `interrupted_undiagnosed` indica ausência de prova. O fechamento
continua permitido; `next_action=reconcile` prevalece quando uma operação ficou
incerta. `resume` não autoriza replay de artefatos antigos: preserve a
revalidação de identidade, elegibilidade, locks e o readback.

### Continuação de microlote com mídia bloqueada

O gerador CLI identifica a próxima etapa por `next_step`. No cron V1,
use `editorial-generate-batch INPUT --root . --finalize-blocked`. Para uma
projeção inteiramente bloqueada, o comando revalida a integridade do envelope
e as recusas no WordPress atual, reaproveitando as disposições locais de
`apply-batch`. Não executa upload, geração adicional, alteração no WordPress
ou reserva de toque. Se uma recusa mudou ou um irmão necessita escrita, o
registro marca o ID pendente para o fluxo normal; uma segunda passagem
UNCERTAIN não pode escalar implicitamente. Evidência de apply anterior exige
reconciliação, sem sobrescrever o recibo. Para projeções de mídia requerida ou
dispensada, o fluxo de mídia/apply regular mantém todos os gates.
O preparo admite até dois contextos e respeita a capacidade observada, sem
reservar nem consumir o teto; só um contexto preparado conta no microlote.


### Prazo do apply V1

Para sessões Hermes de 180 s, use `apply-batch --deadline-seconds 180` e deixe
a ferramenta externa com pequena folga para persistir a evidência. O prazo do
escritor não muda. Exit 124 supervisionado registra a invocação e lote exatos,
sem presumir que todos os IDs foram tocados. Eventos `v1_apply_phase_started` e
`v1_apply_phase_ended` mostram as etapas e duração, sem payloads. Feche a sessão
como `deadline_reached`; não faça replay do lote após um apply interrompido.
Use tentativa, manifesto, snapshot, progresso de mídia e readback autenticado
para conferir os efeitos; não apague anexos nem confirme READY por ausência
de resposta. O CLI recusa reexecutar lotes com tentativas marcadas como interrompidas pelo
supervisor; isso não muda a reconciliação de erros que retornaram normalmente.

### Orçamento cooperativo do apply V1

O cron pode usar até 300 s por comando `apply-batch`, não por post, com
315 s externos, somente após revalidar a margem real do Publisher e admissão;
180 s (195 externos) continua disponível. A invocação supervisionada repassa
seu prazo monotônico para o escritor. Quando a margem não comporta a próxima fase, o post volta como `apply_time_deferred`
com a fase no recibo por tentativa; não é rejeição editorial, não zera as
tentativas e não gera READY. Outros itens ainda podem avançar se houver tempo.
A aquisição reserva quatro chamadas HTTP e dez segundos para a finalização
(supervisão/readback), mais uma chamada para o irmão. No limite de aquisição,
candidatas ainda não iniciadas ficam `media_apply_budget_exhausted` deferred,
sem serem rejeitadas ou consumir tentativas por falta de progresso. O apply
segue para composição/checklist se a margem ainda permitir. O recibo registra
as margens efetivas quando o guard cooperativo adia uma fase; nenhum guard de
escrita é removido. A mídia já confirmada permanece no journal existente e
volta a ser verificada na retomada. O conteúdo e o hash READY continuam sujeitos ao readback WordPress.

O corte duro continua registrando `deadline_interrupted` e exige verificação
do efeito. Este mecanismo não libera locks deixados por cortes anteriores,
não roda reconciliação do Publisher e não muda a janela de publicação.

### PARTIAL clássico com texto preso ao checkpoint

`partial_resume_text_review_required` indica que o HTML vinculado tem uma
reprovação textual que a retomada só de mídia não consegue corrigir. A
tentativa não chama geração, busca ou apply para esse ID e a rotação da
fila continua. A revisão é explícita: não edite hashes, não reutilize um
manifesto em outro HTML e não exclua os anexos para contornar o bloqueio.
O caminho incremental com prova de identidade permanece separado e admite
correção legítima com revalidação. Uma releitura posterior do caso clássico
pode voltar a sinalizar a revisão, mas não consome nova tentativa editorial.


### Sobreposição breve do Publisher antes de cards V1

O ciclo natural das 18h de 30/12/2026 encerrou com NO_TRIGGER ao consultar
uma execução Publisher ainda running; ela terminou aproximadamente 1,5 s
depois. O helper existente admite uma única rechecagem limitada da execução
identificada, somente após self_only, quando o único impedimento observado
é essa execução e há margem para espera e a próxima etapa segura. O comando
`--wait-publisher-execution` usa ledger somente leitura, identidade da
sessão e catálogo, período máximo de 60 s (timeout externo de 75 s).
`publisher_completed` não prova ausência de escritor ou reconciliação
de uma gravação anterior: repetir todos os gates independentes antes
de cards e das escritas. Estado incerto, outro Publisher, falha/timeout
ou falta de margem permanecem bloqueados. O comando padrão e os crons
não mudam; nenhum replay, alteração no Publisher ou flexibilização da
qualidade editorial.


### Mutex persistente do recibo V1

Em 30/12/2026 às 20h01, após self_only, o Editorial apontou a presença do
arquivo vazio `work/.editorial-cycle-receipt.lock` sem descritor observado
e encerrou antes de cards. O escritor `v1_cycle_receipt._update` abre
o mesmo arquivo em a+b, usa flock e fecha o descritor; o arquivo persiste.
O helper opcional `--probe-receipt-mutex` confirma a própria admissão e
testa o inode existente com flock exclusivo não bloqueante, sem criar,
alterar ou remover arquivo. Disponibilidade ou ausência é uma observação
instantânea sobre esse mutex, não liberação de transações, de locks dos
posts, de escritores ativos ou de margem. Estado desconhecido, symlink,
arquivo não regular, conteúdo inesperado ou mutex ocupado falham fechado.
O escritor de recibos continua exatamente com o mesmo mecanismo; todos
os outros gates devem ser revalidados antes de cards e cada escrita.


### Identidade do recibo manual e comparação UTC

A execução natural de 31/12/2026 às 09h26 encerrou antes de cards após
`self_only`, alegando um recibo sem terminal com horários futuros. O
recibo tinha raiz de sessão manual reutilizada, início em 07/12 e
atualização 31/12 08:44 UTC, anterior ao despacho 12:26 UTC. Isso não
prova que os efeitos do recibo antigo estejam conciliados.

Cada despacho manual Hermes moderno usa `UNICORNIO_V1_MANUAL_CYCLE_ID`
(UUID hex de 32 caracteres gerado uma vez) nos comandos V1 e no fechamento.
O escopo muda somente a identidade do recibo, não a sessão Hermes nem o
ledger de orçamento. O cron usa a identidade anterior e não é afetado
por um escopo manual herdado. Recibos fechados não são reabertos nem
reclassificados por novo encerramento. A validação de escopo ocorre antes
do processamento manual; os comandos sem sessão Hermes continuam
compatíveis. Recibos legados não são apagados nem liberados por esta regra.

O helper opcional `--inspect-receipt-time RECIBO.json` somente observa um
recibo identificado após self_only; compara timestamps com offset
normalizados em UTC ao relógio local do servidor. `not_future` não
comprova ausência de escritor ou reconciliação de efeitos. Não modifica
arquivo, agenda nem o Publisher. Estado futuro, inválido ou indeterminado
mantém as proteções. Qualquer retomada depende dos guardas normais e
reconciliação por ID.
