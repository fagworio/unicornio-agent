# UnicornioHater Editorial Agent

Automação editorial para WordPress acionada pelo cron do Hermes Agent.

## Objetivo

Processar apenas posts `pending`, corrigir estrutura HTML, melhorar texto, preparar SEO, descobrir imagens via providers configurados, verificar tecnicamente origem, correspondência e integridade, baixar e hospedar cópia local em WebP, adicionar imagem destacada/trailer quando fizer sentido, reconstruir CTA/fonte e manter o post em `pending`.

O sistema usa duas camadas:

1. **Hermes/LLM:** julgamento editorial, melhoria de texto, SEO, decisao sobre imagens e trailer.
2. **Codigo deterministico:** WordPress REST, backups, sanitizacao, CTA, fonte, WebP, limites, validacao e bloqueio de publicacao.

## Ambiente de desenvolvimento e testes

Valide alterações WordPress contra uma instalação real e isolada. O **Devilbox local** continua suportado; a homologação **WordPress Writer V2 E2E** do GitHub Actions é uma alternativa oficial e reproduzível, com WordPress, banco de dados e credenciais efêmeros. A suíte unitária ou mocks não substituem nenhum desses testes REST reais.

### Devilbox

O ambiente Docker está localizado em:

```text
/home/joaofagner/workfolder/devilbox/
```

Utilize esse ambiente para subir e executar os serviços necessários durante os testes.

### WordPress local

A instalação local do WordPress está em:

```text
/home/joaofagner/workfolder/devilbox/data/www/wordpress/htdocs
```

Para a homologação automatizada, consulte [docs/wordpress-e2e-homologation.md](docs/wordpress-e2e-homologation.md). O workflow separado provisiona os MU-plugins usados pelo projeto, executa o WordPressClient e WordPressWriterV2 reais e destrói o ambiente após a execução. Não requer nem utiliza dados, URLs ou credenciais de produção.

O pipeline não verifica nem atesta licença, autorização, titularidade ou permissão legal de uso de imagens. A decisão de uso é responsabilidade do operador/editor, fora dos gates automatizados. Controles de origem técnica, relevância editorial, integridade e identidade visual permanecem ativos.

### Cenários de teste no Devilbox

Para cada modificação realizada:

1. Identifique quais tipos de posts e quais estados de dados são afetados pela mudança.
2. Crie ou ajuste **posts locais de teste** dentro dessa instalação do WordPress com o status *pending* para reproduzir os cenários necessários.
3. Utilize esses posts locais para testar o comportamento antes e depois da alteração.
4. Inclua cenários positivos, negativos e casos de borda relevantes.
5. Quando a lógica depender de campos, taxonomias, metadados, conteúdo, status ou outras características do post, configure os posts locais com combinações representativas desses dados.
6. Não dependa de posts do ambiente de produção para validar a implementação.
7. Não considere a tarefa concluída apenas porque o código foi alterado: execute os testes no WordPress local ou obtenha homologação E2E aprovada no GitHub Actions para o SHA exato, e confirme que o resultado obtido corresponde ao comportamento esperado.
8. Caso encontre regressões ou resultados inesperados, corrija a implementação e repita os testes.

Ao finalizar, informe quais cenários foram testados e o resultado de cada um.

## Filtro de relevancia do site

Antes de revisar qualquer texto, o Hermes deve decidir se o `content` realmente pertence a linha editorial do UnicornioHater. Games, videogames, plataformas, industria de jogos, tecnologia relacionada e entretenimento/cultura geek pertinente podem ser processados. Conteudo claramente estranho ao portal, spam, texto importado para o post errado ou assunto sem relacao deve ser **ignorado sem qualquer alteracao no WordPress**. Em caso de incerteza, o comportamento padrao tambem e `skip`.

O JSON editorial inclui:

```json
{
  "site_relevance": {
    "decision": "process",
    "confidence": 0.96,
    "reason": "Noticia sobre lancamento de videogame",
    "matched_topics": ["games", "lancamentos"]
  }
}
```

Se `decision=skip` ou a confianca ficar abaixo do limite configurado, o comando `apply` termina com `wordpress_changed=false` e o cron passa ao proximo `pending`.

## Garantias de seguranca

- O cliente WordPress sempre sobrescreve `status` para `pending` ao atualizar.
- `publish` nao faz parte do pipeline.
- Backup JSON antes do processamento.
- Fail-closed: se a validacao falhar, nao atualiza.
- Fail-closed de relevancia: conteudo fora da linha editorial ou incerto nao e editado.
- Limite de lote pequeno por execucao.
- Imagens existentes: preservadas ou reutilizadas somente após os controles técnicos e editoriais de origem, relevância, integridade e identidade visual; legenda é opcional.
- Estados operacionais persistidos no WordPress (`_hermes_state`): somente READY publica.
- CTA e Fonte sao gerados de forma canonica.
- `original_link` e a unica fonte da URL de referencia.

## Pipeline

O fluxo operacional atual do Editorial é o executor V1, instalado pelo cron
Hermes e separado do Publisher. Ele mantém cada post isolado, revalida a
elegibilidade antes de cada escrita e segue até READY ou um bloqueio seguro:

```text
Hermes cron
  -> queue/cards (somente posts elegíveis para V1)
  -> prepare-batch
  -> editorial-generate-batch (Hermes)
  -> media-resolve-batch
  -> montagem determinística do media_plan pelo post_id
  -> apply-batch -> MEDIA -> COMPOSE -> VALIDATE
  -> readback: READY, PARTIAL, BLOCKED ou AWAITING_HUMAN
  -> publisher separado: somente posts READY
```

Posts que possuem `_hermes_work_state` continuam pertencendo ao V2 e não viram
`NEW` automaticamente. A migração V2→V1 é administrativa, explícita e limitada
a estados comprovadamente intocados; ela preserva o histórico e não migra
conteúdo ou anexos. O V2 permanece disponível para auditoria e recuperação,
mas não é executado pelo cron V1.

Para auditar isolamentos sem replay, revisar evidências e gerar métricas
agregadas de conversão de mídia, consulte o [procedimento de investigação do
ciclo V2](docs/v2-cycle-investigation.md). A fila é read-only; qualquer
alteração de estado exige elegibilidade, cooldown, quarentena e readback.

O diagrama abaixo detalha as etapas internas do executor V1.

```text
Hermes cron (monitor: so acorda quando a assinatura da fila muda)
  -> cards (UMA chamada, max 2 posts): delta exato de imagens
     (required/valid/missing/irrelevant/non_webp), diagnostico da featured
     (exists/relevant/webp/dimensions/action) e plano fix para rework
  -> editorial JSON estrito (draft salvo pelo apply ANTES da execucao pesada)
  -> media-validate --post-id (1 chamada) quando ha midia nova:
     capacidade media-first do listicle + visão antecipada da featured
  -> apply = PREFLIGHT COMPLETO:
     resolve editorial -> executa midia (download, WebP, upload, credito)
     -> normaliza tecnicamente (featured 1280x720 WebP; inline nao-WebP
        relevante convertida — sem LLM) -> monta conteudo (trailer + CTA + Fonte)
     -> checklist INTEIRO (backup, pending, relevancia, Fonte, cota de mídia, featured,
        WebP, dimensoes, trailer oficial opcional (sem bloqueio por ausência), CTA, qualidade de texto,
        estrutura, schema)
     -> falha: needs_rework + estado blocked (backoff 30m/2h; 3a falha
        AWAITING_HUMAN) — nada e gravado
     -> sucesso: grava conteudo + meta _hermes_state=ready + Ready Manifest
        (SHA-256) — SOMENTE ready significa apto a publicar
  -> estados no WordPress (_hermes_state/_hermes_attempts/_hermes_next_retry_at/
     _hermes_last_error/_hermes_ready_hash/_hermes_policy_version)
  -> publicacao (cron, janelas 00/08/12/18/21): cada janela publica ate 5
     posts READY disponiveis (`PUBLISH_LIMIT=5`; menos de 5 sao publicados
     imediatamente, sem esperar completar o lote); publish-ready consulta SOMENTE
     READY; hash do manifest intacto
     -> publica sem revalidar; mudou (STALE) -> revalida com o checklist; falhou
     -> blocked (volta para rework do agente)
  -> qualidade garantida por codigo, nao por diligencia do LLM: o apply nunca
     grava post que o publish bloquearia; o publish apenas confirma
```

## Vision gate (custo controlado)

O `media-validate` executa antecipadamente o gate de visão da featured. A decisão
é transferida pelo cache para a URL final do WordPress, e o checklist confirma o
mesmo resultado sem uma segunda chamada tardia. Isso pega o caso que
regex/URL/hash não veem, como um CDN servindo imagem errada sob slug certo. Para
manter o custo baixo:

- **Prompt restrito**: metadados (ALT/URL/fonte) sao contexto, os PIXELS sao a
  evidencia. O modelo nunca tenta nomear a obra (evita o knowledge cutoff para
  noticias de 2026). Retorna Structured Outputs `{status, confidence, visual_type}`.
- **detail: low por padrao** (~2833 tok/img). A **featured** pode escalar para
  `high` quando ambígua; imagens inline permanecem nos gates determinísticos.
- **Cache por hash(imagem)+entidade** (`work/vision_cache.json`) evita re-analisar
  a mesma key art em varios posts.
- **Limites mecanicos** de chamadas por post (`EDITOR_VISION_MAX_LOW`).
- Timeout de visão separado do HTTP REST: `EDITOR_VISION_TIMEOUT` limita cada
  chamada e `EDITOR_VISION_BATCH_TIMEOUT_SECONDS` limita a operação completa.
- Sem `EDITOR_VISION_API_KEY`, usa `hermes -t vision` e o provider/OAuth
  configurado no Hermes; quando a chave existe, usa o backend OpenAI/GPT.
  `HERMES_VISION_BASE_URL`/`HERMES_VISION_API_KEY` também permitem um endpoint
  HTTP Hermes explícito. Falhas continuam fail-closed.
- Custo medido localmente: ~US$ 0.44 por 1000 imagens em `detail: low`.

Quando o backend é o Hermes CLI, candidatos independentes são processados com
fan-out limitado a três processos e um orçamento total; uma falha, timeout ou
correlação incompleta continua bloqueando o lote. Config em `.env`:
`EDITOR_VISION_ENABLED`, `EDITOR_VISION_DETAIL`, `EDITOR_VISION_MAX_LOW`,
`EDITOR_VISION_TIMEOUT` e `EDITOR_VISION_BATCH_TIMEOUT_SECONDS`.

## Instalacao

```bash
cd /opt/unicorniohater-editorial-agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[media-search]'
cp .env.example .env
```

O modo `auto` tenta `duckduckgo,bing,yandex,google` nessa ordem. A biblioteca
`ddgs` é opcional e instalada pelo extra `media-search`; sem ela, o fallback
DuckDuckGo registra `provider_unavailable` e a busca segue para os provedores
seguintes. `EDITOR_MEDIA_SEARCH_REQUIRED_PROVIDERS` define a estratégia mínima
que precisa ser comprovada para autorizar `EXHAUSTED_VERIFIED` (por padrão,
`bing,yandex`). Fallbacks opcionais podem falhar sem invalidar essa prova, mas
suas falhas permanecem na telemetria. Google HTML não contorna `js_required`,
CAPTCHA ou políticas de acesso; tais respostas são registradas como falhas e
nunca como resultados vazios verificados. Google Browser/Playwright não é
suportado. O backend DDG é não oficial e pode mudar/bloquear; o campo `source`
retornado pela biblioteca é preservado para observar sua origem aparente. Não
se presume independência em relação ao Bing: meça ganho marginal por imagens
distintas aprovadas, não pela quantidade bruta de URLs.
O adapter remove apenas o cabeçalho hop-by-hop incompatível com HTTP/2 e mantém
verificação TLS; `EDITOR_DDGS_CA_BUNDLE` pode apontar para um PEM legível, caso
o bundle padrão do OpenSSL não esteja acessível. Respostas HTTP diferentes de
200, inclusive `202`, são falhas técnicas, nunca prova de busca vazia.
O health report diferencia o bootstrap `vqd` do endpoint `i.js` e guarda apenas
estágio/status; o status `202`, sem evidência do corpo, não é classificado como
CAPTCHA nem aciona cooldown automático.

Preencha `.env` com um usuario WordPress de automacao e Application Password.

Producao opera em write mode (o `apply` grava de verdade, sempre mantendo
status `pending`; a publicacao so acontece via `publish-ready` com gate
`PUBLISH_ENABLED`):

```env
EDITOR_DRY_RUN=false
```

Teste:

```bash
unicornio-editor list-pending
unicornio-editor prepare 12345
unicornio-editor prepare-batch 12345 12346 --root .
# Use os valores retornados em batch_id (BATCH_ID) e editorial_input (EDITORIAL_INPUT).
unicornio-editor editorial-generate-batch "$EDITORIAL_INPUT" --root .
unicornio-editor maintenance-report posts.json
# Medir gasto de contexto por run (telemetria):
unicornio-editor telemetry --root .
# Preflight somente leitura do canary: auth, dois pending e Media Library:
unicornio-editor canary-preflight 12345 12346 --root .
# Filtrar a telemetria de um microbatch específico:
unicornio-editor telemetry --batch-id "$BATCH_ID" --root .
# Descoberta de imagens via Google Images com filtro do editor
# (imgsz=xga = 1024x768, imgar=w = proporção larga, udm=2):
unicornio-editor media-search-web "redfall xbox series" --size xga --ratio w --limit 5
# Para listas: uma chamada compacta, com uma busca exata por obra em paralelo.
unicornio-editor media-search-listicle "Blue Box temporada 2" "Psyren anime" --limit 3
# Diagnóstico Hermes Discovery (somente leitura; sem --probe não há chamadas externas)
unicornio-editor v2-hermes-media-capabilities
unicornio-editor v2-hermes-media-capabilities --probe --vision-url https://exemplo.test/imagem.jpg
unicornio-editor v2-hermes-media-capabilities --probe --query "Resident Evil official game images"
# O probe carrega o .env do projeto sem instanciar Config/WordPressClient.
# O JSON separa evidência nominada de cada ferramenta, timing e preflight de origem.
# No Hermes v0.21.5, --usage-file não contém nomes de ferramentas: a prova real
# cruza o session_id com o transcript Hermes em state.db, somente para leitura.

# Microbatch editorial: o apply continua isolado por post
unicornio-editor apply-batch editorial-batch.json --compact
unicornio-editor vision-batch vision-batch.json
unicornio-editor media-resolve-batch media-batch.json --compact
```

`prepare-batch` grava um envelope completo por post em
`work/batches/<batch_id>/`, além de snapshots individuais e
`editorial.input.json`, pronto para uma única inferência. O comando gera um ID
por padrão e recusa qualquer ID já reservado, sem sobrescrever o batch. O arquivo editorial
de microbatch usa `{schema_version: 1, batch_id, results: [{post_id, status, editorial}]}`;
um item pode ser `needs_retry` sem invalidar o outro.
`editorial-generate-batch` faz diretamente uma única chamada estruturada ao
backend selecionado por `EDITORIAL_PROVIDER`. O padrão `auto` usa o provider e
o OAuth já configurados no Hermes por meio de `hermes -z`; `EDITORIAL_PROVIDER=openai`
mantém o endpoint compatível legado e suas chaves. O resultado continua sendo
validado pelo schema estrito antes de ser gravado em
`editorial.output.json`, que pode ser enviado ao `apply-batch`.
O `apply-batch` valida o envelope antes de começar e chama o `apply` normal para
cada item; uma falha, lock, rework ou estado READY nunca é compartilhado com os
outros posts. Um retry do mesmo `batch_id` reconhece itens já READY como
`noop`; itens `needs_retry` são reenviados individualmente, sem reaplicar os
irmãos que já concluíram.

Quando houver vários candidatos de destaque, `vision-batch` aceita
`{schema_version: 1, batch_id, items: [{candidate_id, post_id, image_url,
subject, require_key_art}]}`. Apenas decisões visuais definitivas entram no
cache. O batch faz uma chamada `low`; se houver ambiguidade, faz no máximo uma
segunda chamada `high` somente com o subconjunto ambíguo.

`editorial-generate-batch` gera `media.input.json` a partir do HTML editorial
final. `media-resolve-batch` recebe até dois posts no formato
`{batch_id, posts: [{post_id, subject, needed, query, featured_required,
replacement_reserve}]}`.
`needed` é o déficit inline mais um candidato featured somente quando a featured
precisa ser fornecida/substituída. Portanto, duas inline requeridas mais uma
featured ausente geram `needed: 3`; se a featured existente for válida, todas as
candidatas serão inline. `replacement_reserve: 2` busca até duas alternativas
extras; elas não contam como slots nem como mídia obrigatória. No `apply-batch`,
uma reserva substitui um candidato rejeitado por evidência, download, conversão
ou validação visual; falhas de upload do WordPress não consomem reservas. Hermes
deve executar o arquivo gerado sem recalcular os números. O resolver executa
reuso da Media Library, descoberta em paralelo,
verificação da página de origem, relevância e pHash sem nova inferência do
modelo. Gera um plano compacto e, quando necessário, `vision.input.json` para a
única etapa multimodal seguinte.

No V1, artigos comuns exigem 2 imagens inline até 600 palavras,
2 de 601 a 1.000 e 4 acima de 1.000. Listicles mantêm a regra antiga
2/4/6 por palavras e uma imagem por item, valendo o maior mínimo. CTA/Fonte canônicos, créditos de mídia, legendas e
embeds não mudam essa faixa. Planejamento, retry e checklist usam o mesmo
cálculo; o Publisher revalida o HTML atual do WordPress quando a assinatura
READY diverge, sem substituir pelo rascunho anterior.

A manutenção é somente relatório e nunca atualiza o WordPress. Para testes locais do Devilbox, consulte `tests/wordpress/README.md`.

A telemetria diferencia `hermes_model_requests`, `editorial_model_requests`,
`vision_provider_requests`, `tool_calls`, `external_http_requests` e
`model_cost_usd`; portanto um comando batch não é confundido com uma chamada
ao provider.

## Hermes

Copie ou linke `hermes/SKILL.md` para a pasta de skills do Hermes usando o nome `unicorniohater-editor`.

Depois instale o cron a partir da raiz do projeto:

```bash
./hermes/cron-install.sh
```

O Hermes suporta cron jobs com `--skill` e `--workdir`, e cada execucao ocorre em sessao isolada; por isso todas as regras criticas estao no projeto/skill e nao dependem da memoria de uma execucao anterior.

## Politica editorial

### Texto
- Melhorar abertura, clareza, fluidez, transicoes e escaneabilidade.
- Remover repeticao e linguagem artificial.
- Explicar relevancia sem clickbait.
- Preservar fatos, datas, nomes, numeros, plataformas e incertezas.
- Nunca inventar informacao.

### SEO
- Keyword principal natural.
- SEO title de ate 65 caracteres.
- Meta description entre 120 e 160 caracteres.
- H2 orientado ao leitor e ao assunto, nao a repeticao mecanica de keyword.
- Alt text descritivo nas novas imagens.

### Midia
- Imagens inline importadas: PRESERVADAS quando o figure carrega credito
  completo (validacao deterministica por codigo); sem credito completo sao
  removidas e exigem redescobrimento no media_plan.
- Escolher novas imagens por contexto da secao.
- Artigos comuns V1: mínimo 2/2/4 (2 até 1.000 palavras, 4 acima). Nas listas,
  vale o maior entre o mínimo por extensão 2/4/6 e a contagem de itens. O
  checklist aplica a cota ao corpo, não à capa.
- Listicle é planejado pela mídia: uma imagem inline distinta e validada por
  item; a featured não entra na conta. Quatro imagens inline permitem no máximo
  quatro itens. `media-validate editorial.json --post-id ID` informa capacidade
  e déficit antes do upload.
- Inserir apos um paragrafo que introduza visualmente o assunto, normalmente apos 2-4 paragrafos.
- Minimo de 3 paragrafos entre imagens.
- Converter para WebP antes do upload (normalizacao tecnica e automatica no apply).
- Google Images é somente índice de descoberta; a fonte é a página ORIGINAL da imagem (preview do Google não é fonte).
- Política técnica de imagens: o software não interpreta licenças ou direitos de uso. Antes do upload, valida a URL da página original, a presença e identidade técnica do asset, relevância, segurança de rede, dimensões, integridade e deduplicação. Ver [hermes/references/politica-imagens.md](hermes/references/politica-imagens.md).
- Registrar a URL da página original e a URL direta do arquivo para revalidação técnica; ALT é obrigatório e a legenda/crédito é opcional.
- Baixar e hospedar a cópia na Media Library do WordPress, sem bucket/CDN externo.
- Legendas são opcionais e nunca constituem prova de origem, autorização ou relevância.

### Trailer

- Jogos usam somente trailer oficial validado; conteúdo fan-made nunca satisfaz
  o gate.
- Quando a busca oficial termina sem resultado, o código persiste query,
  provedor, horário e `official_not_found`, concedendo waiver auditável.
- Falha técnica da busca permanece bloqueante e não é tratada como ausência.

### Telemetria de produção

`unicornio-editor telemetry --root .` inclui posts únicos iniciados/bloqueados/
READY, taxa de READY na primeira tentativa, tentativas e duração médias, além do
funil de mídia por etapa e domínio: descoberta, preflight, visão da featured,
download, confirmação na origem, conversão e upload. Falhas do checklist também
são registradas individualmente, sem depender apenas da combinação de motivos.

### Links internos (código determinístico, sem IA)
- O apply adiciona links internos para categorias do portal na PRIMEIRA
  ocorrência de cada termo inequívoco do mapa (Netflix, PlayStation 5,
  Xbox Series X, PC, Marvel, DC Comics, Star Wars, Disney+, HBO Max, etc.),
  no máximo uma vez por URL, com link interno padrão (follow, sem
  target=_blank, sem rel=nofollow).
- Termos que dependem de contexto ("manga", "max" isolado, "teaser",
  "análise"/"crítica"/"review", "DC" isolado, Android/iOS isolados) NÃO
  recebem link automático — uma string replace não julga contexto.
- Nunca linka dentro de um `<a>` existente, nem dentro de headings
  (h1-h6), nem no meio de uma palavra (boundary de palavra completa).
- O enriquecimento roda no `compose_final_content` (mesmo conteúdo que o
  checklist valida e o manifest hasheia) e pode ser desligado com
  `EDITOR_INTERNAL_LINKS_ENABLED=false`. O mapa vive em
  `src/unicornio_editor/internal_links.py`.

### Fonte
Formato final:

```html
<hr />

<h3>Confira mais novidades em nosso Portal de <a href="https://prod.unicorniohater.com.br/noticias/">Notícias!</a></h3>

<hr />

<em>Fonte: <a href="URL_ORIGINAL" target="_blank" rel="nofollow noopener">Nome do Site</a>.</em>
```

## Fases de implantacao

### Fase 1 - Dry-run
Audita e produz relatorio/backup sem alterar WordPress.

### Fase 2 - Pending autonomo
Atualiza o post, mas sempre continua `pending`.

### Fase 3 - Descoberta e validação de mídia
Pesquisa candidatos pelos providers configurados, verifica proveniência e identidade técnica do asset, valida relevância visual, baixa, converte para WebP, envia à Media Library local e insere imagens e featured media. O pipeline não declara autorização legal de uso; origem e identidade técnica não equivalem a uma autorização.

### Fase 4 - Manutencao
Jobs separados e inicialmente somente `report` para:
- imagens quebradas;
- links quebrados;
- posts antigos sem CTA/fonte padrao;
- posts antigos com SEO fraco;
- imagens legadas sem WebP;
- featured image inexistente/quebrada;
- posts sem imagem suficiente;
- midia orfa.

## Estado das capacidades

| Capacidade | Onde vive | Estado |
|---|---|---|
| **Rank Math** (title/description/focus keyword nos metas do plugin) | `seo/rank_math.py` | ✅ |
| **Descoberta de imagens** (Bing/Yandex/Google agregados, com circuit breaker e backoff) | `media/search.py` | ✅ |
| **Validação de origem** (a imagem consta na página? bytes conferem?) | `media/source_verify.py` | ✅ |
| **Resolver de origem** para candidatos sem página (Yandex) | `media/source_resolver.py` | ✅ |
| **Registry de fontes oficiais** (entidade → publishers) | `media/official_sources.py` | ✅ |
| **Subject por item/H2** + score determinístico de evidência (gates A/B/C) | `media/evidence.py` | ✅ |
| **Dedupe visual** (pHash antes da seleção/upload) | `media/visual_hash.py` | ✅ |
| **Índice de mídia** (fingerprint + proveniência; reuso antes de custo novo) | `media/library_index.py` | ✅ |
| **Conversão WebP + upload** após validação técnica | `media/converter.py`, `media/wordpress_media.py` | ✅ |
| **Vision gate** (só em caso ambíguo, depois da origem validada) | `media/vision_gate.py` | ✅ |
| **Trailer auditável** (evidência determinística) | `media/` | ✅ |
| **Estados persistentes** (`_hermes_*`) + `AWAITING_HUMAN` no WordPress | `state.py`, `workflow.py` | ✅ |
| **Reconciliação de estado** (`unicornio-editor reconcile`, somente leitura) | `reconcile.py` | ✅ |
| **Links internos idempotentes** (1 URL por artigo, canônica) | `internal_links.py` | ✅ |

### Decisões de política (fonte da verdade)

- **Publicação**: cada janela publica `min(READY disponíveis, 5)`. Se houver
  menos de 5, publica todos imediatamente; não espera completar o limite.
  Os READY excedentes permanecem para a próxima janela. `PUBLISH_LIMIT=5` é
  contado por publicação efetiva (`wordpress_changed`), não por candidato
  examinado.
- **Mídia**: nenhuma imagem entra porque o agente disse que está correta. A cadeia
  verificável é `query → página de origem → URL → bytes → subject → seção → hash`,
  com proveniência como **hard gate** (sem origem não existe ACCEPT) e visão/LLM
  restrita a casos ambíguos **com origem validada**.
