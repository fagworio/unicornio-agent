# Homologação E2E isolada de mídia e WordPress Writer V2

O workflow WordPress Writer V2 E2E é uma alternativa oficialmente suportada ao Devilbox local para homologar integrações WordPress. Ele executa em runner Ubuntu e cria WordPress, MySQL, usuário administrador e Application Password locais à execução. Nenhuma credencial, URL, banco de dados, cron ou serviço de produção é usado.

O job é separado da suíte unitária e roda em pull requests destinados a main, em pushes para main e por workflow_dispatch. Em pull requests, faz checkout do SHA exato do head do PR. Após a integração, o evento push homologa novamente o SHA resultante de main; a evidência do PR não é reutilizada para outro commit/tree.

## Cenários obrigatórios

Os testes usam WordPressClient e WordPressWriterV2 reais sobre REST autenticada. O WP-CLI instala/configura o site e a estrutura de rewrite da REST, semeia os posts e cria a autenticação efêmera. O workflow instala os MU-plugins de estado/status existentes em wp/mu-plugins/ no WordPress descartável e acrescenta um MU-plugin restrito a fault injection e auditoria HTTP dos testes. As imagens são fixadas por digest e os digests usados entram no relatório.

1. pending para awaiting_human, com metadados persistidos e readback.
2. awaiting_human sem divergência, sem POST redundante.
3. Metadados divergentes em awaiting_human, com mudança confirmada e sem repetir o POST de status.
4. Idempotência em chamadas reais repetidas.
5. Falha HTTP controlada no POST de status.
6. Interrupção após POST aceito e antes do GET de readback.
7. Resposta de readback divergente, sem falsa confirmação.
8. Aceitação de journal histórico committed sem o campo legado writer_started, validado junto a post real do ambiente.
9. Coerência do MediaRegistry V5 com o resultado confirmado do Writer.
10. Isolamento de transação pré-writer legado com readbacks WordPress reais e sem writes.
11. Extração de três imagens de uma fonte HTTP controlada, prova Schema.org CC0 ligada a cada URL, download, conversão/upload WebP, comparação visual, composição, checklist integral, escrita READY pelo Writer V2 e readback real do WordPress.
12. Pipeline automático de mídia até READY com Writer V2 e readback REST.
13. Aplicação de mídia só com crédito/metadados, READY e reaplicação idempotente.
14. Fluxo V1 de listicle com consulta de mídia por item/H2, reserva vinculada ao target, inserção e checklist de cobertura antes de READY confirmado por readback.
15. Retry do pipeline automático sem aplicação parcial.
16. Migração V2→V1 segura, READY e segunda aplicação no-op.
17. Substituição de candidata de mídia rejeitada por alternativa válida antes do readback READY.
18. Persistência e retomada de `visual_identity_pending` após cooldown.
19. Recuperação pré-Writer de checkpoint correlacionado ao Registry V5 com `outcome="started"`, readback REST real do post e de dois attachments, sem upload duplicado nem alteração do post.
20. Isolamento V1 de cinco cards com WordPress REST real: primeiro post bloqueado, quatro irmãos avaliados em microbatches de até dois, estados SKIPPED e conteúdo confirmados por readback, orçamento sem duplicidade. Este cenário valida a fila/locks; READY e mídia são cobertos pelos cenários específicos acima.

21. Retomada V1 após falhas combinadas de mídia e trailer: três anexos e capa
    sobrevivem ao BLOCKED, o irmão do lote chega a READY, o texto revisado
    reaproveita os mesmos IDs e busca só três novos, e o reaplicar retorna
    noop sem novo upload ou chamadas visuais.
22. Retomada V1 de 2/4 para 4/4: os dois anexos e a capa permanecem idênticos,
    só duas imagens novas são buscadas e enviadas, e o WordPress confirma
    READY e reaplicação sem efeitos.
23. Retomada V1 de 3/4 para 4/4 e publicação REST real. O primeiro readback
    simula um identificador diferente; a janela seguinte confirma a identidade
    original, preserva o manifesto e reconcilia sem outro POST de publicação.

24. Capa JPEG original e genérica no V1: conversão para WebP 1280×720 sem Vision da capa nem comparação perceptual capa/corpo, duas imagens internas mantidas, manifesto e READY confirmados por REST e reaplicar sem outro upload. O cenário de reparo de capa repetida usa uma variante de tamanho atestada pelo WordPress, preserva o anexo e busca apenas a vaga faltante.
25. PARTIAL V1 com três imagens internas vinculadas no manifesto e um registro independente apenas para a capa original normalizada: mantém os três IDs no novo layout, busca apenas a quarta imagem, confirma READY por REST e reaplica sem novo upload ou Vision das imagens retidas.

26. Checkpoint PARTIAL que registrava 2/2: recalcula o requisito editorial de
    quatro, preserva dois anexos, busca e envia somente dois novos e confirma
    manifesto READY via REST; reaplicar não repete busca, Vision ou upload.

27. Retomada V1 de quatro imagens já verificadas com busca e upload só das duas
    faltantes, READY confirmado por REST; conflito de identidade não altera o checkpoint.
28. Dois artigos V1 são preparados; o HTML gerado sem abertura substantiva é
    bloqueado antes de pedir mídia e não muda no WordPress. O irmão corrigido
    entra no resolver e chega a READY com duas imagens e manifesto lido por REST.

O relatório registra snapshots do WordPress antes/depois, eventos REST sanitizados, resumo dos journals, linhas relevantes do Registry, SHA completo, tree SHA, versão do WordPress, PHP, WP-CLI, imagens e resultado da suíte completa. Não inclui Application Password, senha do administrador ou credenciais do banco.

## Homologação e artefato

O workflow publica wordpress-writer-v2-e2e-<run-id>-<attempt> por 90 dias. `E2E_HOMOLOGADO` exige todos os cenários registrados no orquestrador sem skip, suíte completa aprovada, compilação, SHA exato e remoção confirmada dos containers/volumes efêmeros. Qualquer falha, evidência incompleta ou limpeza não confirmada resulta em `E2E_NAO_HOMOLOGADO` e falha do job.

Para executar manualmente, use a aba Actions e escolha WordPress Writer V2 E2E → Run workflow. O relatório é para o SHA indicado em tested_sha e tree_sha; não deve ser tratado como homologação de uma árvore diferente.

O orquestrador local também pode ser executado com python scripts/wordpress_e2e.py, desde que Docker/Compose estejam disponíveis. Ele usa as mesmas imagens e remove o projeto/volume próprio no finally. O checkout original e seus dados não são usados como destino do WordPress.

## Limites operacionais

O cenário de mídia exercita os componentes reais de extração técnica da origem, relevância, download, conversão, upload REST, composição, checklist, Writer V2, journal e Registry. O cenário de recuperação pré-Writer cria attachments no WordPress efêmero, persiste journal/checkpoint/sidecar e uma operação Registry V5 ainda `started`, confirma o post e ambos attachments via GET, e então aplica a recuperação local do journal duas vezes para comprovar idempotência sem novo upload ou POST no WordPress. A fonte controlada e a evidência auditada de trailer não encontrado são dados sintéticos servidos/definidos apenas no runner; não representam pesquisa externa nem autorização para uso de terceiros. O provedor visual é um endpoint local determinístico que valida o protocolo/fluxo, não a qualidade de um modelo externo. Os demais cenários exercitam falhas e idempotência diretamente contra WordPress real. A homologação não chama providers públicos, não publica posts fora do WordPress descartável, não implanta código e não altera agendamentos. Ela não substitui validação supervisionada de produção, e nenhum gate editorial ou de publicação é relaxado.

### Retry V1 após validação de mídia

Para um artigo comum com imagens internas já verificadas, a rodada de apply pode usar a única busca complementar ainda não gasta se uma vaga planejada continuar vazia depois de validar as candidatas e as reservas. Essa busca tem até 15 segundos dentro do prazo de mídia restante e usa a mesma cota de Vision. Ela não reabre vagas com checagem inconclusiva ou estado de upload incerto, não substitui capas e não altera os critérios de READY. O cenário `v1_media_retry_after_validation` prova a passagem de 5/6 a 6/6 após detectar os mesmos pixels em uma nova URL, com exatamente um novo upload, leitura do manifesto e replay sem operações adicionais. O evento `media_post_validation_recovery` diferencia vagas faltantes de vagas que podem receber substituição.

### Encerramento cooperativo do apply V1

O cenário `v1_apply_time_deferral` injeta a pausa na fronteira de upload,
com WordPress REST real. O primeiro post mantém o anexo já confirmado e o
lock é liberado pela própria tentativa. O segundo chega a READY. O retry
usa o anexo retido, confirma seu manifesto e não reaplica o irmão já pronto.
A injeção é determinística; não é uma medição do desempenho em produção.
O cenário `v1_media_budget_cutoff` esgota apenas o prazo de aquisição após
um upload real e confirma o PARTIAL persistido com o anexo retido, sem READY
indevido. O irmão alcança READY no mesmo lote. A verificação de retry e
idempotência após pausa de escrita permanece no cenário anterior.

### Pré-validação textual e mídia já completa no V1

O cenário `v1_text_rework_complete_media` representa uma tentativa antiga
com quatro anexos confirmados e reprovação real em `qualidade_texto`. A
pré-validação sinaliza a fórmula genérica antes de buscar mídia. Ao corrigir
somente o texto e manter a identidade, um lote novo confirma o manifesto
READY por REST, reutiliza as quatro URLs e não envia anexos outra vez.
Reaplicar o mesmo lote é noop. O cenário não publica nem altera Publisher.

### Continuidade de geração com mídia bloqueada

O cenário `v1_blocked_generation_continues` usa o envelope editorial canônico
com a integridade já verificada, um post bloqueado por layout e um irmão
em retry. O CLI finaliza as recusas sem buscar mídia, sem invocar o provedor
ou escrever no WordPress; confirma ambos por REST e prepara um terceiro post
sem consumir o orçamento de toque. O caso usa o WordPress descartável.
