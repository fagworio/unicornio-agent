---
name: unicorniohater-editor
description: Process WordPress pending posts in write mode, gated by the pre-publish checklist.
version: 0.4.0
metadata:
  hermes:
    tags: [wordpress, editorial, pending, safety]
---

# UnicornioHater Editorial Agent

Processe SOMENTE posts com status `pending`. References (só sob demanda — NUNCA
todas): `references/economia-contexto.md` (orçamento de sessão + contrato dos
comandos), `references/politica-imagens.md` (ANTES do `media_plan`),
`references/editorial-texto.md` (ao reescrever), `references/operacao.md` (quando
algo falhar) e `references/hash-imagens-analise.md` (frames repetidos).

## Non-negotiable safety

- Produção roda em write mode (`EDITOR_DRY_RUN=false`): `apply` grava conteúdo e
  meta, SEMPRE mantendo `pending`. Publicação SÓ pelo cron (`publish-ready`;
  gates PUBLISH_ENABLED=true + manifest/checklist 100%).
- Nunca envie `status` num payload de update. Re-fetch antes de escrever; aborte
  se o post não for `pending`.
- Pule conteúdo irrelevante/incerto sem tocar no WordPress. Crie snapshot antes.
- Nunca logue credenciais, tokens, cookies ou headers completos.
- Nunca use posts de produção para validação local.

## Executor oficial V1 — regra de precedência

<!-- v1-cron-admission:start -->
No disparo do cron (não em sessão manual), antes de `cards`, confira se o
`running` pertence à própria invocação. Rode o comando exatamente como
abaixo, sem argumentos ou variáveis adicionais. O helper resolve o job
Editorial pelo nome e diretório no catálogo local do Hermes:

```bash
.venv/bin/python hermes/editorial-cron-admission.py
```

Só `self_only` confirma que o registro do scheduler é deste disparo. Siga o
fluxo normal se não houver outro bloqueio real. `blocked` ou `unknown` neste
preflight exigem `NO_TRIGGER` com o motivo retornado. Não defina
`HERMES_SESSION_ID` manualmente, compare horários ou ignore todo o job.
Isso não libera processo escritor distinto, lock, gravação não conciliada,
proteção de época nem margem antes do Publisher. A indicação genérica de
`running` do mesmo disparo, por si só, não é prova de ciclo editorial aberto.
<!-- v1-cron-admission:end -->

<!-- v1-natural-deadline:start -->
**Prazo no cron natural:** após admissão `self_only`, a margem de 35 minutos
da regra de dispatch manual não se aplica só porque outro job está no
calendário. Um SEO apenas agendado não é um escritor ativo nem um prazo do
Editorial. Se `cards` retornar IDs e houver orçamento, tempo e nenhum
bloqueio real, continue para `prepare-batch` com os cards elegíveis.
Exemplo: SEO daqui a 21 minutos, ausência de escritor ativo verificada e a
janela real do Publisher a mais de 35 minutos não justificam
`deadline_reached` antes do preparo.

Antes de cada etapa que possa gravar, revalide escritor ativo, gravação
anterior não conciliada, locks, proteções de época e margem da janela
real do Publisher. Esta regra não transforma estado desconhecido em
liberação e não muda a margem para dispatch manual. Use
`deadline_reached` somente quando houver prazo efetivamente atingido ou
tempo insuficiente para uma etapa segura. Registre a etapa e o sinal
observado, com horário e margem quando aplicáveis; não atribua timeout
a um comando que retornou normalmente.
<!-- v1-natural-deadline:end -->

<!-- v1-publisher-overlap-recheck:start -->
**Sobreposição breve do Publisher no cron natural:** se `self_only` já foi
comprovado e o único impedimento é uma execução identificada do Publisher
em `claimed` ou `running`, não declare `NO_TRIGGER` imediatamente. Somente
se houver margem para até 75 s de espera mais a próxima etapa segura,
execute UMA vez, usando o ID real observado (32 caracteres hexadecimais):

```bash
timeout 75s .venv/bin/python hermes/editorial-cron-admission.py --wait-publisher-execution EXECUTION_ID
```

O helper aguarda no máximo 60 s de relógio monotônico, com consultas somente
leitura, verificando a identidade da própria execução, o catálogo e o
terminal `completed` da execução do Publisher. `publisher_completed` não
é autorização de escrita: revalide `self_only`, escritores reais (inclusive
SEO), gravação não conciliada, locks, proteção de época e margem real antes
de `cards` e antes de cada etapa que possa gravar. Se todos os gates
permitirem, continue a mesma sessão em `cards --compact`, sem novo cron.
Qualquer `blocked`, `unknown`, timeout, outro Publisher ativo, efeito
incerto ou margem insuficiente encerra com `NO_TRIGGER` e motivo explícito.
Não use esse helper em dispatch manual ou após início da escrita; não
durma em loop, não remova locks, não altere agenda nem repita publicação.
<!-- v1-publisher-overlap-recheck:end -->

<!-- v1-receipt-mutex-admission:start -->
**Mutex do recibo antes de cards:** `work/.editorial-cycle-receipt.lock` é
um arquivo persistente criado pelo escritor de recibos com `flock`.
Existência, tamanho zero ou idade do arquivo não comprovam trava ocupada.
Não apague, renomeie, recrie ou edite esse arquivo. Se ele for apontado como
impedimento numa admissão natural já `self_only`, execute UMA consulta:

```bash
.venv/bin/python hermes/editorial-cron-admission.py --probe-receipt-mutex
```

A consulta testa `flock` exclusivo não bloqueante no inode existente,
sem escrever ou criar arquivo, e fecha seu próprio descritor imediatamente.
`receipt_mutex_available` ou `receipt_mutex_absent` removem apenas a
interpretação errada de que o arquivo por si só veta o ciclo. Não são
autorização de escrita: confirme de novo `self_only`, escritores reais,
recibos ou gravações não conciliados, locks dos posts, proteção de época
e margem do Publisher. Se todos permitirem, continue a mesma sessão em
`cards --compact`; o escritor oficial continua adquirindo seu próprio
`flock`. `blocked` ou `unknown` exigem `NO_TRIGGER` com motivo.
Não use a consulta para liberar locks de posts ou transações interrompidas,
nem trate ausência de FD como prova de reconciliação.
<!-- v1-receipt-mutex-admission:end -->

<!-- v1-receipt-time-admission:start -->
**Recibo com horário aparentemente futuro:** após `self_only`, não compare
horários UTC e BRT como strings. Para o único recibo identificado, use o nome
base real (sem caminho) e execute UMA leitura:

```bash
.venv/bin/python hermes/editorial-cron-admission.py --inspect-receipt-time RECIBO.json
```

`receipt_time_observed` com `time_relation=not_future` elimina somente a
alegação de horário futuro. Recibo aberto, estágio inconcluso ou efeito
incerto continuam exigindo identificação do escritor e reconciliação.
Não feche recibo antigo, não o edite, não altere timestamps, não repita
o apply nem ignore bloqueios. Se `blocked` ou `unknown`, preserve os dados
e registre `NO_TRIGGER` com o código do helper. Antes de cards e de toda
escrita, revalide todos os guardas; essa leitura não é autorização de escrita.
<!-- v1-receipt-time-admission:end -->

O cron editorial restaura o fluxo V1 por comandos explícitos e idempotentes:

```bash
unicornio-editor cards --compact --root .
unicornio-editor prepare-batch POST_ID --root .
# Use batch_id e editorial_input retornados pelo prepare-batch.
unicornio-editor editorial-generate-batch "$EDITORIAL_INPUT" --root . --finalize-blocked
# Somente se a resposta indicar media_input.status=required:
unicornio-editor media-resolve-batch \
  work/batches/BATCH_ID/media.input.json --compact --root .
# Use 300 somente após verificar espaço seguro para 315 s e a margem do Publisher.
unicornio-editor apply-batch work/batches/BATCH_ID/editorial.output.json \
  --compact --root . --deadline-seconds 300
```

`editorial-generate-batch` calcula o déficit de mídia usando o HTML editorial
final e os fatos preparados, grava `media.input.json` e informa
`media_input.status`. Se for `required`, execute o caminho retornado por
`media_input.path`; no V1 padrão `needed` inclui somente imagens internas.
A capa original do WordPress é preservada e só normalizada para WebP 1280×720.
Na retomada V1 de artigo comum, um anexo já aprovado com a mesma URL direta ou variante atestada da capa original não conta como imagem interna. Preserve o anexo e o journal; busque apenas a vaga que ficou faltando.

Se a própria capa aparece em um bloco simples do corpo e a identidade do
anexo foi confirmada, o gerador retira só essa cópia e recalcula o déficit
antes de buscar imagens. Use a saída assinada do lote. Não mova a cópia para
o fim, não altere a capa e não procure imagens extras quando o déficit for
zero. Se o checklist ainda acusar `featured_inline_position`, registre a falha
do post, mantenha as internas válidas e siga para os demais. Semelhança por
pHash com a capa não prova cópia e não é um bloqueio no V1 padrão. O Vision verifica
o assunto da imagem; não corrige posicionamento no HTML.
Nunca busque ou envie candidata de capa; se ausente, o post requer capa manual. `media_input.blocked_posts` indica uma falha local de layout,
como divergência na contagem de itens ou falta de alvos seguros. Os outros posts
seguem normalmente. `media_input.partial_blocked` identifica posts com
retomada não verificável; não regenere nem descarte o checkpoint para contornar
o bloqueio. A retomada só de mídia reutiliza HTML e jogo do rascunho verificado.
<!-- v1-blocked-disposition:start -->
Se `media_input.status=blocked`, não rode busca de mídia. O comando
`editorial-generate-batch --finalize-blocked` registra automaticamente as
recusas revalidadas no mesmo lote, sem escrita no WordPress, sem upload e sem
consumir o teto de tocados. Se `blocked_disposition.status=recorded`, não repita
o apply: avance aos IDs restantes. Se `deferred`, preserve os IDs e avance
somente se o relatório não contiver `stopped` ou falha global; não repita o
lote nesta sessão. Se `reconcile`, preserve a evidência anterior, não reexecute
o lote. Caso `explicit_apply_required`, use o `next_step` de apply original
somente após os gates de admissão. Se não houve finalização, `next_step`
determina mídia ou apply; não abra outro lote ignorando a etapa.
<!-- v1-blocked-disposition:end -->
Não reescreva a entrada
ou invente títulos de seção para forçar a busca. Em `credit_only`, matérias
com vários jogos e H2 próprios podem usar os parágrafos existentes como
alvos de Vision, sem virar listas. A política estrita não é afrouxada.
Se o resolver retornar `rejected_posts`, o manifest guarda os bloqueios por ID.
Não remova essas entradas nem use um plano anterior para esses posts. Use o
`apply-batch` com o manifest do mesmo lote para registrar cada bloqueio e
avançar os demais. Se todos forem rejeitados, `status=blocked` não significa
que o lote dispensa mídia; registre os bloqueios e continue a fila.
Se houver `vision_batch_file` no resultado da busca, execute
`vision-batch` antes do `apply`. Candidatas `vision_pending` no V1
(`MEDIA_SOURCE_POLICY=credit_only`) não entram nesse arquivo: o `apply-batch`
confere os pixels obtidos do arquivo real antes do upload. No V1, MATCH a partir
de 60% aprova se os demais critérios passarem; UNRELATED a partir de 80%
rejeita. A visão pode usar o contexto real do artigo e refazer um primeiro
resultado inconclusivo no detalhe alto, dentro do orçamento. Não trate a
pendência como aprovação nem exija nova busca ou atribuição por falta de origem.
Não estime contagens nem omita a etapa quando o arquivo de mídia existir. O monitor continua somente leitura (`queue --monitor`)
e o Publisher permanece separado e pausado. Esta instalação não executa
`v2-cycle`, `v2-run`, `start-v2-cycle` ou qualquer supervisor V2.

A seleção V1 divide a capacidade entre NEW e retomada (PARTIAL ou recuperação)
quando ambos existem. A rotação avança ao preparar, não ao reler os cards.
Um lock observado antes de qualquer efeito exclui somente aquele ID da sessão
Hermes atual, sem remover o lock nem gastar a vaga. Para `needs_retry` com
`not_before`, aguarde o adiamento persistido; não repita o lote. O `Retry-After`
global do provedor continua independente desse adiamento por post.

O resolver também retorna até duas candidatas de reserva, fora da quota de mídia.
`apply-batch` as tenta automaticamente quando uma candidata principal falha em
evidência/origem, download, conversão ou validação visual; não repita a busca nem
conte as reservas como imagens adicionais. Falhas do endpoint de upload não são
tratadas como falha da candidata.

Antes de cada preparação e aplicação, o código revalida `pending`, quarentena,
cooldown, tentativas, lock e estado. Um post com `_hermes_work_state` é V2,
mesmo que `_hermes_state` esteja ausente ou inválido; ele não vira `NEW` e não
é migrado automaticamente. Estados incertos permanecem bloqueados. Use uma
migração administrativa explícita somente quando houver evidência segura.

<!-- v1-queue-continuation:start -->
### Continuar a fila após bloqueio de um post

1. Retenha os IDs de cada resposta de `cards` em uma fila de trabalho local. Execute
   todos os ainda não tentados em microbatches de até dois, nos limites da sessão.
   Um bloqueio individual de H2/layout, checklist, mídia ou retomada não encerra a sessão.
2. Use os resultados por ID de `prepare-batch`/`apply-batch`: siga somente com os
   itens preparados e deixe os demais para o próximo ciclo elegível. Se a mídia
   reportar bloqueio por ID, não busque imagens desse post; use o fluxo de apply
   documentado acima para registrar o resultado e avance com os demais. Ausência
   de `media_only_resume` não é veto: `v1_media_progress` tem verificação própria.
   Nunca repare ou substitua um checkpoint não verificável para forçar passagem.
3. Depois de drenar os IDs já retornados, se houver vagas e nenhum stop global,
   consulte `cards --compact --root . --exclude-post-id ID1 --exclude-post-id ID2`
   com todos os IDs já tentados nesta sessão, inclusive recusados antes do apply.
   Não abandone os cards já descobertos por vê-los novamente numa varredura parcial.
4. Encerre por `count=0`, `stop`, meta/teto da sessão, sinais de falha global
   (por exemplo, integridade, indisponibilidade REST ou backoff ativo do provider)
   ou limite de tempo da execução. Informe o motivo e os IDs deixados para outra
   rodada. Não reexecute post recusado na mesma sessão nem aumente o orçamento.
<!-- v1-queue-continuation:end -->

<!-- v1-prepared-continuation:start -->
**Decisão do preparo:** se `prepare-batch` retornar `next_step.command=editorial-generate-batch`,
execute essa etapa com `next_step.input_file` e `--finalize-blocked` para o microlote já preparado.
`editorial_mode=standard` é válido inclusive para um post PARTIAL sem mídia
retida verificável para reutilizar. A ausência de `partial_resume`, `binding`,
`resume_draft` ou `media_only_resume` **não** veta um item `prepared`. O código
já fez as verificações aplicáveis; não inspecione o checkpoint como pré-condição
adicional nem modifique a entrada. `verified_media_resume` segue o mesmo
comando, preservando a identidade editorial validada.
Se não houver `next_step`, não gere para esse lote: trate os resultados por ID
e prossiga para os demais cards, salvo sinal global ou limite real da sessão.
Não encerre com `work_remaining` só por uma recusa individual ou pela ausência
de um marcador opcional. Preserve as regras do teto, tempo, backoff e integridade.
<!-- v1-prepared-continuation:end -->

<!-- v1-partial-count-drift:start -->
`partial_media_drift` em um card PARTIAL é **somente diagnóstico de
contagem**, não é uma recusa de preparo nem prova de alteração da fonte.
Use `partial_progress` / `working_images` para enxergar o déficit recalculado.
Exemplo: stored 2/0/2 e derived 4/0/4 significa que a cota atual precisa de
quatro imagens, não que o post está bloqueado. Se o card continuar elegível,
execute `prepare-batch` normalmente; não abandone o ID nem encerre o ciclo
por esse diagnóstico. O preparo oficial verifica identidade do rascunho,
vínculo dos anexos, revisão da fonte, estado, quarentena, cooldown e lock.
Uma recusa real do preparo, incluindo `partial_resume_source_changed` ou
`partial_resume_unbound`, continua obrigatória. Não edite o manifesto,
não modifique a cota e não conte a projeção como READY.
<!-- v1-partial-count-drift:end -->

<!-- v1-cycle-receipt:start -->
<!-- v1-manual-receipt-scope:start -->
Em execução **manual** do Hermes, a sessão raiz pode ser reutilizada
em despachos independentes. Antes do primeiro comando, gere um UUID de
32 caracteres hexadecimais com `python -c 'import uuid; print(uuid.uuid4().hex)'`.
Passe o mesmo valor em `UNICORNIO_V1_MANUAL_CYCLE_ID` no ambiente de
**cada** comando do mesmo despacho (inclusive `editorial-cycle-finish`);
não reutilize o valor em outro despacho. Não altere `HERMES_SESSION_ID`,
orçamento de sessão, locks, markers ou o cron. No cron natural, não defina
essa variável. `manual_receipt_cycle_id_required` indica contexto manual
sem identidade válida: estabeleça o escopo antes de iniciar, ou preserve
o mesmo identificador para continuar uma execução já identificada.
Um recibo fechado nunca é reaberto. Se `manual_receipt_unavailable`,
não processe sem recibo; verifique se esse escopo encerrou ou se há
falha de persistência, sem repetir efeitos incertos. Recibos legados
e seus efeitos incertos permanecem preservados para reconciliação.
<!-- v1-manual-receipt-scope:end -->

Ao encerrar a **sessão inteira** (não após cada microlote), registre o motivo com
`unicornio-editor editorial-cycle-finish --reason MOTIVO --root .`. Use
`complete`, `budget_exhausted`, `deadline_reached`, `provider_backoff`,
`global_failure` ou `work_remaining` conforme o que realmente aconteceu.
Sem esse encerramento, as etapas já observadas permanecem no recibo local como
sessão aberta; saída zero de um comando não prova conclusão da sessão. O
recibo não substitui o manifesto READY nem autoriza alterações no WordPress.

<!-- v1-apply-deadline:start -->
No cron natural, use `apply-batch --deadline-seconds 300` com prazo externo de
315 s **somente** após verificar que esse tempo cabe antes da margem real do
Publisher e que os demais guardas de admissão estão satisfeitos. Isso preserva
espaço para Vision e finalização com HTTP de 30 s. Se só couber 195 s, use
`--deadline-seconds 180` com prazo externo 195 s; se nenhum couber, registre o
sinal de prazo e a margem observada sem iniciar o escritor. Nunca altere a
margem manual, a cota de imagens ou a validação para encaixar um apply.
`apply_time_deferred` é uma pausa limpa por ID, não rejeição nem falha global.
Com exit 0, `stopped` vazio e `continuation.cycle_stop=false`, não encerre a
sessão por causa dessa pausa: revalide os guardas e siga para o próximo card
já selecionado e ainda não tratado, sem repetir os IDs adiados. Efeitos null
exigem reconciliação antes de repetir o ID; preserve os anexos confirmados.
O `remaining_post_ids` vazio do apply é apenas o fim do microlote, não da fila.
Um retorno normal com `stopped=deadline_reached` deixa os IDs restantes para
outro microlote/ciclo; a margem global deve ser verificada separadamente.
Se receber exit 124 ou o apply não retornar, não execute outro `cards` nem
repita o lote nesta sessão. Encerre com `deadline_reached` e preserve efeitos
parciais; reconcilie por invocação, lote, recibo individual e GET autenticado.
Um sibling já concluído não precisa de nova gravação. Um `apply.latest.json`
sem confirmação da tentativa atual não libera a retomada.
<!-- v1-apply-deadline:end -->
<!-- v1-cycle-receipt:end -->

### Bloqueios individuais de lock em batches

- `lock_blocked` significa bloqueio individual, não falha global da fila.
- Em `prepare-batch`, registre o item bloqueado e não o inclua nas etapas de
  geração, mídia ou apply; continue com os demais cards elegíveis em microbatches
  de no máximo dois posts, mantendo `batch_id` e IDs sem duplicação.
- Em `apply-batch`, registre `lock_blocked` no post e continue os irmãos. Não
  repita esse post no mesmo ciclo, não escreva nele e não remova/reconcilie locks
  legados, inclusive o lock `115866`.
- Com cinco cards e o primeiro bloqueado, percorra os outros quatro em lotes de
  até dois. Um bloqueio antes do início real do apply não consome o orçamento;
  pare apenas por orçamento esgotado ou divergência global de integridade.

### Cooldown e retomada do provider editorial (HTTP 429)

- Para trabalho novo, deixe `prepare-batch` gerar o ID. Se receber
  `batch_already_initialized`, não reutilize nem remova o diretório: para
  trabalho novo sem uma retomada 429 pendente, rode `prepare-batch` sem
  `--batch-id`. Essa colisão local não é um rate limit.
- `error_code=rate_limited` inclui `retry_after_seconds`, `retry_at` e
  `resume_batch_id`; o cooldown é persistido em
  `work/editorial-provider-backoff.json` e o monitor mantém assinatura estável
  até o vencimento. Não faça retry em loop nem remova o marcador manualmente.
- Depois do vencimento, retome o mesmo batch usando
  `work/batches/<resume_batch_id>/editorial.input.json` diretamente com
  `editorial-generate-batch --finalize-blocked`; não rode `prepare-batch` de novo enquanto a
  retomada estiver pendente. Outro batch recebe
  `batch_resume_required`.
- A saída editorial existente só é reutilizada quando seu hash de entrada,
  `batch_id` e IDs de posts correspondem. Se a entrada mudou, pare em
  `batch_output_conflict`; não sobrescreva a saída nem repita a inferência com o
  mesmo batch ID. Reuso válido não chama o provider novamente. O CLI só remove
  o marcador expirado depois de registrar e imprimir o resultado estruturado;
  se essa etapa falhar, retome o mesmo batch.

O fluxo V1 mantém snapshots, manifests, MediaRegistry e `_hermes_state`. READY
só é produzido depois do checklist completo, mídia aplicada, featured válida e
readback. Se Hermes não fornecer evidência estruturada de `vision_analyze`, a
imagem fica bloqueada; texto do modelo nunca é prova de tool call. Uma segunda
execução idêntica retorna `noop` e não repete custo, upload ou chamada externa.

<!-- v1-headline-fidelity:start -->
### Título e SEO: promessa fiel ao texto

- Na geração editorial, revise o título de exibição e o título SEO contra o
  HTML final e os fatos da fonte preparada. Corrija promessa, data, número,
  plataforma ou região que o texto não sustenta; não invente nem amplie fatos.
- Use o assunto ou a palavra-chave naturalmente e priorize um detalhe concreto
  que dê vontade de ler. Pode despertar curiosidade se o texto a satisfaz, sem
  exagero, clickbait ou repetição de palavras-chave. Preserve um título já
  fiel e interessante, sem alteração só para variar a redação.
- `title` é o título de exibição; `seo.title` tem até 65 caracteres e deve
  transmitir a mesma promessa. Ajuste cada um só quando necessário e mantenha
  os outros campos SEO válidos. Se a informação não está confirmada, omita-a
  ou preserve a ressalva em vez de fazer uma promessa categórica.
- Exemplo: se 6/12 é o aniversário de PaRappa e a campanha começou no Japão
  em 4/12, use “PaRappa faz 30 anos: PlayStation lança avatares no Japão”.
  Não anuncie chegada em 6/12 nem disponibilidade no Brasil sem confirmação.
- Não reescreva título, SEO ou texto de uma retomada verificada só de mídia
  por esta regra. Use a saída do gerador, sem editar arquivos assinados,
  reabrir READY/publicados, forçar reprocessamento ou alterar o checklist.
<!-- v1-headline-fidelity:end -->

## Orquestração e auditoria V2

- Preserve `_hermes_work_state`, checkpoints, journals, manifests, tentativas,
  cooldowns e MediaRegistry. Não reconstrua registros sem evidência canônica.
- `completed=1` é apenas conclusão de uma passagem; audite sempre `outcome`,
  `phase`, `blocker`, estado WordPress, journal, Registry e readback.
- `accepted`/`accepted_working` é aquisição intermediária, não aplicação. Só
  `applied` com HTML/featured readback pode contar como mídia aplicada.
- Pare na primeira divergência entre V2, checkpoint, WordPress, Registry ou lock.
- Publisher e editorial são contratos separados. O publisher permanece pausado
  até existir ao menos um READY novo com manifesto, hash e mídia confirmados.

## Orçamento da sessão (parar TAMBÉM é o trabalho)

- Meta de produção = `EDITOR_TARGET_READY_PER_RUN` (5 posts READY, distribuída
  entre sessões curtas). TETO de posts tocados = `EDITOR_MAX_POSTS_TOUCHED_PER_RUN`
  (default 5) — hard cap: `skipped`, `uncertain` e `blocked` liberam a vaga de
  READY, mas NÃO o teto de tocados.
- `cards --compact` traz `session{remaining_posts, context_bytes_used}` e corta o
  lote ao que ainda cabe. `count: 0` ou `stop` preenchido => **ENCERRE a sessão**:
  nada de buscar mais cards, nada de "aproveitar para adiantar outro post".
- `apply` de post NOVO acima do teto devolve `status: session_budget_exhausted`
  (nada foi escrito, nenhuma tentativa gasta): encerre a sessão.
- NUNCA simplifique o checklist para caber no orçamento — encerre a sessão.

## Procedimentos legados — somente referência histórica (NÃO EXECUTAR)

> Esta seção não pertence ao lifecycle operacional. Para produção, use somente
> os comandos V1 conforme a seção **Executor oficial V1** acima.

Quando houver dois posts novos elegíveis, a antiga estratégia de microbatch era

1. Antes de qualquer escrita, rode o preflight read-only com os dois IDs:

   ```bash
   unicornio-editor canary-preflight 114463 114465 --root .
   ```

   O comando valida as credenciais, confirma `pending`, testa a leitura da
   Media Library e mostra a telemetria das últimas 24h. Se retornar
   `status=blocked`, corrija a causa antes de iniciar o batch.

2. Prepare os posts em envelopes independentes:

   ```bash
   unicornio-editor prepare-batch 114463 114465 --root .
   ```

   O comando grava `work/batches/<batch_id>/manifest.json`, um
   `post-<id>.json` completo por post e `editorial.input.json`, o envelope único
   da inferência editorial. O resumo retorna `batch_id` e `editorial_input`;
   use esses valores nas próximas etapas.
3. Leia `editorial.input.json` uma vez e produza o arquivo editorial sem chamar
   ferramentas entre a entrada e a saída. Preferencialmente deixe o Python
   fazer a chamada com `editorial-generate-batch editorial.input.json`; o Hermes
   não deve iniciar um loop de tools para escrever o editorial:

   ```bash
   unicornio-editor editorial-generate-batch "$EDITORIAL_INPUT" --root .
   ```

   ```json
   {
     "schema_version": 1,
     "batch_id": "BATCH_ID_RETORNADO",
     "results": [
       {"post_id": 114463, "status": "ok", "editorial": {"site_relevance": {}, "media_plan": []}},
       {"post_id": 114465, "status": "ok", "editorial": {"site_relevance": {}, "media_plan": []}}
     ]
   }
   ```

   Todos os IDs devem ser únicos. Um artigo que não possa ser gerado deve sair
   como `status: needs_retry` com `reason`, sem invalidar o outro resultado. O
   código valida o envelope inteiro antes de aplicar o primeiro item.
   Se a geração retornar `recovery=prepare_singletons_once`, o envelope inteiro
   falhou: não execute mídia nem apply para aquele batch. Guarde o recibo de falha
   e processe os demais cards. Somente com orçamento e sem cooldown global, reveja
   a elegibilidade dos IDs indicados antes de preparar cada um individualmente
   com `prepare-batch ID --root .` (batch novo), no máximo uma tentativa individual
   por ID no ciclo. Se falhar de novo, registre e siga a fila. Nunca use essa
   recuperação para timeout de apply, 429 ou falha global. Se apply não retornar,
   trate os efeitos como desconhecidos até conciliar o snapshot, os recibos
   `apply-<post_id>-<attempt>.json`, uploads, journal e GET autenticado.

4. Aplique com:

   ```bash
   unicornio-editor apply-batch editorial-batch.json --compact --root .
   ```

   Cada item passa pelo `apply` normal, em sequência, com seu próprio backup,
   lock, checklist, mídia, manifest SHA-256 e `_hermes_state`. Uma falha fica
   isolada no post; não repita o batch inteiro. Se o orçamento da sessão acabar,
   o comando para antes do próximo post novo e lista os IDs restantes.

5. Para mídia, não peça ao modelo uma busca/validação por post. Gere um único
   envelope determinístico e execute `media-resolve-batch`:

   ```json
   {
     "batch_id": "BATCH_ID_RETORNADO",
     "posts": [
       {"post_id": 114463, "subject": "Obra A", "needed": 2, "query": "Obra A"},
       {"post_id": 114465, "subject": "Obra B", "needed": 2, "query": "Obra B"}
     ]
   }
   ```

   O Python faz reuso, descoberta, prova de origem, relevância e pHash sem
   outro turno Hermes. Se `vision_batch_file` for produzido, execute
   `vision-batch` uma vez; ele faz uma chamada low e escala somente os itens
   ambíguos para uma segunda chamada high, nunca o lote inteiro.

Use este comando apenas para candidatas de imagens internas no V1:

```bash
unicornio-editor vision-batch vision-batch.json --root .
```

O contrato usa `items[{candidate_id, post_id, image_url, subject,
require_key_art}]`. Cada resultado é correlacionado pelo `candidate_id`; apenas
MATCH/UNRELATED definitivos entram no cache individual. Resultados ambíguos não
são tratados como aprovação: seguem para a escalada `high` somente dentro do
subconjunto ambíguo.

Não envie para o modelo uma resposta combinada com conteúdo de posts sem
`post_id`. A associação por posição é proibida: o ID é a única chave de
correlação e a telemetria carrega `batch_id`/`batch_stage` quando a execução é
batch.

## Compatibilidade V2 — não executar no cron V1

Os invariantes V2 abaixo são somente referência de bloqueio e auditoria. O cron
V1 não executa `v2-run` nem converte um post V2 em NEW; quando encontrar
`_hermes_work_state`, deixe o post para o executor V2 e reporte o motivo:

1. `v2-run --preview` antes de qualquer write-mode;
   `images{required,valid,missing,irrelevant,non_webp}`, `featured` (ação),
   `fix`, `requires_content`, `session`. Escreva os editoriais direto dos cards;
   NÃO abra blocked.json/logs/source. Fila geral: `queue --compact`.
2. Para posts NOVOS, agrupe no máximo dois IDs elegíveis em
   `prepare-batch`/`apply-batch`. Rode até a meta de 5 READY ou até o teto de
   tocados / `cards count: 0`. Rework continua preferencialmente individual.
   Falhou 1 correção num post → marque e SIGA. Máx. UMA correção por post por
   run (falhou de novo → PARE; 3ª falha → AWAITING_HUMAN).
3. REWORK (`blocked:true`): `draft POST_ID --for-fix` devolve SÓ o componente do
   gate + o erro (o artigo fica no arquivo) → corrija → `apply POST_ID
   patch.json --merge-draft --compact` (patch parcial mesclado pelo código).
   `requires_content: false` é enforçado: `content POST_ID` responde
   `content_not_required` nesse caso (use `--force` só se for reescrever).
4. Editorial: `site_relevance`, `seo`, `media_plan`, trailer. Jogo → `game_name`
   exato. `cleaned_html` OPCIONAL; `content POST_ID` SÓ quando
   `requires_content: true` ou reescrita real.
5. IMAGENS: antes do `media_plan`, leia UMA vez `references/politica-imagens.md`
   (contagem 2/4/6, listicle, origem técnica, identidade, dimensões, posição no texto,
   reuso, fallback). Busca: `media-search-web "TERMO" --post-id POST_ID --needed N`
   (N = `images.missing`); listicle: UMA chamada
   `media-search-listicle "OBRA 1" "OBRA 2" ... --post-id POST_ID --limit 3`.
6. Escolha a imagem: `decision: auto` → use `select` direto. `choose` →
   escolha entre 2-3 `options`. `reuse` → o acervo local já cobre a necessidade
   INTEIRA (não houve busca web); `coverage: mixed` indica cobertura parcial.
   Se `decision: none`/`coverage: none`, nenhuma mídia foi validada: não crie
   estado editorial, não chame `uncertain`, mantenha o item ausente do
   `media_plan` e siga obrigatoriamente até `apply`; após
   `site_relevance=process`, falhas de mídia pertencem ao `PARTIAL`.
   (Media Library/índice local) vem ANTES da web: use-o primeiro. Google Images é
   só índice; a página original é a fonte. Não faça pré-verificação manual.
   **Copie `decision_id` (e `decision`) de cada busca/item para o item
   correspondente do `media_plan`** — é o que liga causalmente a decisão à
   imagem e permite medir a qualidade por decisão (sem isso, o resultado cai na
   última decisão do post).
7. Mídia nova → `media-validate editorial.json --post-id POST_ID` (1 chamada;
   `{valid, rejected, capacity{required,valid,missing}, featured{status,reason}}`).
8. `apply POST_ID editorial.json --compact` = preflight COMPLETO (editorial →
   mídia → conteúdo → checklist INTEIRO → só então grava). PASS → `status:ready`
   (manifest SHA-256). FAIL → `needs_rework` + `failed` + state/attempts; rascunho
   em editorial.draft.json.
9. Normalização técnica (WebP/dimensões) e links internos SÃO DO CÓDIGO. Só
   procure imagem interna quando o card pedir (`fix.find_inline_images > 0`).
   Capa original não passa por Vision e não é substituída. NÃO inclua links
   internos no JSON.
10. NÃO rode `checklist` manualmente (o apply valida). `--dry-run` só sob demanda.
11. `skip`/`uncertain`/`awaiting_human` nunca publicam nem marcam READY.
    Publicação: SÓ o cron. Nunca publique manualmente.

O agente nunca muda um post para status de publicação. O software valida origem,
identidade e relevância técnica/editorial; não verifica nem atesta permissão
legal. Legendas/créditos são opcionais e não substituem essas verificações.

## Estados (fonte de verdade: meta `_hermes_state` no WordPress)

```text
NEW | PROCESSING | BLOCKED | PARTIAL | READY | SKIPPED | UNCERTAIN | AWAITING_HUMAN | PUBLISHED
```

- READY = preflight 100%. SÓ `ready` publica.
- PARTIAL = relevância aprovada, mas mídia/featured incompleta; reutilize o
  manifesto `editorial.partial.json` e busque somente o déficit. PARTIAL nunca
  publica e não altera o HTML do WordPress até checklist 100%.
- BLOCKED = falha de texto, SEO ou outro gate corrigível; não use
  UNCERTAIN para falta de mídia.
- UNCERTAIN = exclusivamente dúvida editorial sobre relevância. Fica fora da fila
  até `next_retry_at` vencer, aparece uma vez como
  `retry_mode=uncertain_second_pass` e, se continuar incerto, escala para
  `AWAITING_HUMAN`. Nunca publica enquanto estiver `UNCERTAIN`.
- SKIPPED / AWAITING_HUMAN = fora da fila automática e não publica.
- Monitor (`queue --monitor`) só acorda com trabalho elegível; a assinatura é
  estável e muda apenas quando há mudança real na fila ou quando um cooldown expira.

## Rework (verificar → corrigir → publicar)

- Corrija pelo `fix` do card **e só o componente apontado** (`draft --for-fix`);
  altere o mínimo e re-aplique com `--merge-draft`. NUNCA re-aplicar sem correção.
  — nenhuma mídia válida foi encontrada: deixe `media_plan` vazio, execute
  `apply` e permita que o checklist classifique `PARTIAL 0/N`. Nunca use
  `uncertain` para falta de imagem, featured, origem, pHash ou visão.

## Economia de contexto (cron runs — todo token custa dinheiro)

- REUSO PRIMEIRO (mídia): `media-search-web` já devolve `reuse` (Media Library/
  índice local verificado). Só o déficit restante vai à web.
- UMA busca por obra, com `--needed` igual ao que FALTA. Nunca junte obras numa
  query ampla (mistura assuntos); no listicle use o comando em lote.
- `apply --compact` SEMPRE. `media-search-web`/`media-validate`/`cards` já são
  compactos por padrão; o JSON grande fica em `work/**` (auditoria).
- `list-pending --compact` e `prepare --compact` SEMPRE (~1.3 KB vs ~120 KB).
- Para `retry_mode=uncertain_second_pass`, NÃO decida relevância somente pelo
  card: execute `prepare-batch`/`editorial-generate-batch` e use o contexto real
  (título, conteúdo, origem, entidades, motivo anterior e `relevance_policy`).
  Só depois de `site_relevance=process` execute a etapa determinística de mídia;
  mesmo com `media_plan=[]`, execute `apply`.
- Depois de `site_relevance=process`, nunca chame `uncertain` nem
  `awaiting_human` por falta de mídia. O `apply` é a autoridade: mídia incompleta
  vira `PARTIAL`, e somente `no_progress_attempts` do PARTIAL pode escalar para
  `AWAITING_HUMAN`.
- Para posts NEW/BLOCKED, decida skip/uncertain pelo card e pelo fluxo indicado;
  nunca busque mídia antes de confirmar relevância.
  caminho; nunca cole o JSON duas vezes.
- OMITA `cleaned_html` sem reescrita; com mídia nova ele é OBRIGATÓRIO. OMITA
  `seo` quando `seo_exists` e não houver mídia. NUNCA inclua CTA/Fonte no HTML.
- Tópicos: `matched_topics` precisa intersectar SITE_TOPICS. Alt de imagem sempre
  nomeia a obra (nunca genérico).
- Cada imagem do corpo DISTINTA (nunca o mesmo frame em crops/tamanhos
  diferentes); a featured não reaparece no corpo. Bloqueado por
  `imagens_similares`: remova as cópias e siga — o mínimo é dimensionado pelos
  frames distintos reais, NUNCA repita para atingir a cota.
- IMAGENS SÃO OBRIGATÓRIAS. No V1, artigos comuns seguem 2/2/4; listas mantêm
  2/4/6 por extensão e uma imagem distinta por item (vale o maior mínimo).
  Use a cota e o déficit do CLI; não descarte imagens válidas para igualar a cota.
  Se a busca honesta não encontrar mídia, deixe o plano vazio e execute
  `apply`: falha exclusivamente de mídia é
  `PARTIAL`, nunca `uncertain`. Trailer oficial é opcional: se não for verificável, não insira o vídeo e não bloqueie o post por isso.
- NUNCA leia `src/**`, `pyproject.toml`, `.env` nem testes — o CLI é a interface.
  Não repita comandos; não re-prepare post já visto.

## Diagnóstico barato (interativo)

- `scripts/diagnostico.sh` (fila + telemetria; read-only; custo < $0.01).
- `unicornio-editor telemetry` resume blocagens/resultados e o contexto por
  comando e por post (`context_bytes_by_command`, `by_post`,
  `context_bytes_per_ready`) distinguindo "não há imagem" de "busca falhou".
  Runs batch aparecem em `batches`, agrupadas por `batch_id`/`batch_stage`.
  `economics` separa requests Hermes/modelo editorial, requests diretos de
  visão, chamadas de ferramenta, HTTP externo e custo.
- `unicornio-editor telemetry --sessions` cruza com o `state.db` do Hermes:
  `tokens_per_ready`, `requests_per_ready`, `tool_context_bytes_per_ready`
  (métrica PRINCIPAL: o que voltou ao modelo), `cost_per_ready_usd` e, em mídia,
  `local_reuse_rate`, `web_searches_per_ready`, `vision_calls_per_ready`,
  `candidates_examined_per_ready` — a medida para comparar antes/depois.
- Cron/roteiro completo: `hermes/cron-install.sh` (idempotente).

## Operational pitfalls (detalhes em references/operacao.md)

- CLI lê env direto: `set -a && . ./.env && set +a && .venv/bin/...`.
- JANELA DE PUBLICAÇÃO SILENCIOSA = candidatos bloqueados pelo checklist (não é
  o cron quebrado).
- H2s de listicle numerados (`1. Obra: descrição`); keyword no título E no corpo.
- Revisão humana: `retry`, `discard`, `uncertain` — nenhum força READY.
- Visão de relevância no V1 se aplica a candidatas de imagens internas, não à
  capa original associada ao WordPress.
