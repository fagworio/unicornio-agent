"""Media search and validation CLI command handlers."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


def handle_media_search_command(args: Any, client: Any, config: Any) -> Any:
    """Handle media-search-web and media-search-listicle."""
    from . import cli

    Any = cli.Any
    _audit_key = cli._audit_key
    _compact_media_search = cli._compact_media_search
    _compact_media_validate = cli._compact_media_validate
    _emit_engine_health = cli._emit_engine_health
    _enriquecer_candidatos = cli._enriquecer_candidatos
    _final_decision = cli._final_decision
    _rejected_summary = cli._rejected_summary
    _reuse_from_library = cli._reuse_from_library
    _write_audit = cli._write_audit
    json = cli.json
    urlparse = cli.urlparse
    validate_media_plan = cli.validate_media_plan
    result: Any = None
    if args.command == "media-search-web":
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
    return result


def handle_media_validate_command(args: Any, client: Any, config: Any) -> Any:
    """Handle media-validate."""
    from . import cli

    Any = cli.Any
    _audit_key = cli._audit_key
    _compact_media_search = cli._compact_media_search
    _compact_media_validate = cli._compact_media_validate
    _emit_engine_health = cli._emit_engine_health
    _enriquecer_candidatos = cli._enriquecer_candidatos
    _final_decision = cli._final_decision
    _rejected_summary = cli._rejected_summary
    _reuse_from_library = cli._reuse_from_library
    _write_audit = cli._write_audit
    json = cli.json
    urlparse = cli.urlparse
    validate_media_plan = cli.validate_media_plan
    result: Any = None
    if args.command == "media-validate":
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
    return result
