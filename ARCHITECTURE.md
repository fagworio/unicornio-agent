# Arquitetura

## Orquestração V1 ativa (produção)

O fluxo operacional ativo do Editorial é o executor **V1**, acionado pelo cron
do Hermes (`hermes/cron-install.sh`) e desacoplado do Publisher:

```text
Hermes cron (monitor: só acorda quando a assinatura da fila muda)
  -> cards --compact (até 2 posts elegíveis para V1; delta de imagens/featured)
  -> prepare-batch (envelopes independentes por post; snapshot + limpeza HTML)
  -> editorial-generate-batch (uma chamada HTTP estruturada, saída keyed por post_id)
       -> texto revisado
       -> SEO Rank Math
       -> media_plan + trailer plan
  -> media-resolve-batch (quando há déficit: reuso + descoberta + origem + relevância + pHash)
  -> vision-batch (opcional; somente candidatos ambíguos já filtrados)
  -> apply-batch -> MEDIA -> COMPOSE -> VALIDATE
       -> download temporário -> validação -> WebP -> POST /wp/v2/media (Media Library local)
       -> builder: imagens por parágrafo, trailer, CTA canônico e Fonte de original_link
       -> checklist completo: HTML, CTA/Fonte, integridade de tamanho, alt/src, visão
       -> re-fetch status: se != pending, ABORTA; se pending, grava content/meta/featured_media
  -> readback e receipt por ciclo (READY, PARTIAL, BLOCKED ou AWAITING_HUMAN)
  -> publisher separado (publish-ready: somente posts READY com manifest íntegro)
```

O batch é apenas uma camada de transporte/orquestração. Backup, lock, checklist,
manifest SHA-256, `_hermes_state`, rework e falhas continuam isolados por post;
não existe transação multi-post no WordPress.

No happy path, o Hermes emite um único editorial batch para os dois posts
e entrega as etapas determinísticas diretamente ao Python. A meta operacional
é uma inferência editorial, zero inferências para mídia/apply e no máximo uma
requisição multimodal `low` (mais uma `high` apenas para ambíguos).

`editorial-generate-batch` torna essa meta uma propriedade do código: recebe
`editorial.input.json`, faz exatamente uma chamada ao provider configurado por
`EDITORIAL_BASE_URL`/`EDITORIAL_MODEL` e grava `editorial.output.json`. O Hermes
coordena as etapas, mas não controla o loop da inferência editorial.

## Pipeline V2 (isolado / auditoria e recuperação)

Posts que possuem `_hermes_work_state` continuam pertencendo ao V2 e não são
convertidos em `NEW` automaticamente. O V2 (`v2-cycle` / `v2-run`) permanece
disponível para auditoria, investigação e recuperação de estados legados, mas
não é executado pelo cron editorial V1:

```text
v2-cycle (lock global)
  -> CycleState + journal append-only
  -> preview pinado por rodada
  -> v2-run write com retry/new, cooldown e orçamento
  -> EDITORIAL -> MEDIA -> COMPOSE -> VALIDATE
  -> readback e checkpoint atômico
```

## Política de imagens e direitos autorais

O Google Images é usado somente para descobrir candidatos. Ele indexa imagens
de terceiros e não concede licença. O pipeline aplica controles técnicos de
origem, relevância editorial, integridade, pHash e identidade visual; a copy é
baixada, convertida para WebP e enviada à Media Library do WordPress, sem bucket
ou CDN externo. O crédito visível segue os termos registrados no `media_plan`.

## Por que não existe plugin auxiliar de mídia/SEO

O projeto usa a REST API existente e não instala plugin auxiliar de mídia/CDN.
Rank Math continua sendo a integração de SEO; a mídia é armazenada localmente
na Media Library, sem dependência do WP Offload Media. Os MU-plugins em `wp/`
restringem-se ao registro de metadados REST e do status `awaiting_human`.

## Concorrência e orçamento de sessão

`prepare` cria lock local por post com TTL. Antes de gravar, `update_post`
consulta novamente o status, evitando editar um post que tenha sido publicado
ou reclassificado por outra pessoa enquanto o agente trabalhava.

O ledger de orçamento é particionado por `HERMES_SESSION_ID` em
`work/sessions/<session_id>.json`. Execuções Hermes distintas não herdam posts
tocados nem bytes de contexto; execuções locais sem esse id mantêm o arquivo
compatível `work/session_state.json`.
