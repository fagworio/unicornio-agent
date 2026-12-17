"""Queue reporting and compact V1 card selection."""

from __future__ import annotations

import datetime
import json
import os
import re
from collections.abc import Callable, Iterable
from itertools import chain, islice
from pathlib import Path
from typing import Any, cast

from . import workflow as _wf
from .config import Config
from .html_cleaner import clean_html
from .media.relevance import extract_entities, image_is_relevant
from .observability import append_telemetry
from .state import (
    STATE_AWAITING_HUMAN,
    STATE_BLOCKED,
    STATE_PARTIAL,
    STATE_READY,
    STATE_SKIPPED,
    STATE_UNCERTAIN,
    cooldown_expired,
    read_state,
    retry_eligible,
    uncertain_second_pass_eligible,
)
from .wordpress import WordPressClient, WordPressError



def load_draft(root: Path, post_id: int) -> dict[str, Any] | None:
    return _wf.load_draft(root, post_id)


def build_queue_report(
    client: WordPressClient,
    root: Path,
    *,
    per_page: int = 50,
    recent_days: int = 7,
) -> dict[str, Any]:
    """Estado determinístico da fila, orientado pela meta ``_hermes_state``.

    Read-only. A meta do WordPress é a fonte de verdade; marcadores de
    filesystem (editorial.latest.json / editorial.blocked.json / uncertain.json)
    são o fallback para posts legado (sem estado). ``edited`` significa
    estado READY (apto à publicação — o publish-ready confirma o hash).
    ``blocked`` = rework (apply recusou ou publish reabriu); o monitor só
    considera elegíveis os BLOCKED cujo ``next_retry_at`` venceu (cooldown
    respeitado — um post não reaparece na agenda enquanto estiver em
    cooldown). ``awaiting_human``/``uncertain``/``skipped`` saem da fila.
    ``unprocessed_ids`` + ``eligible_rework_ids`` formam a linha
    estável que o monitor hasheia (token economy: sem LLM no idle).
    """
    from .content_quality import word_count
    from .retry_policy import V1DeferralCorruptError, v1_deferral

    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=recent_days)
    # A fila editorial não pode parar na primeira página: um backlog com mais
    # de ``per_page`` pending deixava posts invisíveis ao monitor para sempre.
    # O teto protege contra paginação defeituosa no WordPress.
    def _all_with_status(status: str) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        for page in range(1, 101):
            try:
                chunk = client.list_pending(page=page, per_page=per_page, status=status)
            except TypeError:
                # Clientes legados/test doubles não aceitavam ``status``;
                # para pending, preservamos a API antiga. Outros status não
                # podem ser consultados com segurança nesse cliente.
                if status != "pending":
                    return collected
                chunk = client.list_pending(page=page, per_page=per_page)
            collected.extend(chunk)
            if len(chunk) < per_page:
                break
        return collected

    posts = _all_with_status("pending")
    # Posts movidos para o status WP "awaiting_human" (decisão humana): saem
    # de pending e deixariam de aparecer no relatório. O relatório continua
    # listando-os como awaiting_human (o monitor/publish nunca os tocam — só
    # o retry humano os devolve ao fluxo). Client sem o param (testes antigos)
    # apenas não busca o status extra.
    try:
        awaiting_wp = _all_with_status("awaiting_human")
    except TypeError:
        awaiting_wp = []
    _pending_ids = {p.get("id") for p in posts if isinstance(p.get("id"), int)}
    wordpress_pending_count = len(_pending_ids)
    for p in awaiting_wp:
        if isinstance(p.get("id"), int) and p["id"] not in _pending_ids:
            p["_wp_awaiting_human"] = True
            posts.append(p)
    posts = _wf.filter_quarantined_posts(root, posts)
    rows: list[dict[str, Any]] = []
    unprocessed: list[int] = []
    recent_unprocessed: list[int] = []
    blocked_ids: list[int] = []
    partial_ids: list[int] = []
    recent_blocked: list[int] = []
    eligible_rework: list[int] = []
    v2_eligible: list[int] = []
    ready_ids: list[int] = []
    awaiting_human_ids: list[int] = []
    uncertain_ids: list[int] = []
    uncertain_second_pass_ids: list[int] = []
    skipped_ids: list[int] = []
    invalid_deferral_ids: set[int] = set()
    epoch = _wf.load_epoch_protection(root)
    for post in posts:
        post_id = post.get("id")
        if not isinstance(post_id, int):
            continue
        backups_dir = root / "backups" / str(post_id)
        eligibility = _wf.resolve_post_eligibility(post, root)
        state_info = read_state(post)
        state = eligibility.state
        v2_state = eligibility.v2_state
        if v2_state is not None:
            # V2 is authoritative whenever present. The legacy _hermes_state
            # marker is only a compatibility projection.
            state_info = {
                **state_info,
                "attempts": v2_state.retry.attempts,
                "next_retry_at": v2_state.retry.next_at or "",
                "no_progress_attempts": v2_state.retry.no_progress,
            }
        # Elegibilidade usa o estado RESOLVIDO (legado incluido): blocked sem
        # next_retry_at (ou com ele vencido) volta a agenda do monitor.
        effective_state = {**state_info, "state": state}
        deferred: dict[str, Any] = {}
        deferral_error = None
        if not eligibility.is_v2 and eligibility.eligible_for_v1:
            try:
                deferred = v1_deferral(root, post, digest=_wf._post_write_guard_signature)
            except V1DeferralCorruptError as exc:
                deferral_error = exc.error_code
                invalid_deferral_ids.add(post_id)
        epoch_blocked = not eligibility.is_v2 and epoch.is_protected(post_id)
        v1_wait = bool(deferred or deferral_error or epoch_blocked)
        if state == STATE_UNCERTAIN:
            uncertain_ids.append(post_id)
            if not v1_wait and uncertain_second_pass_eligible(post):
                uncertain_second_pass_ids.append(post_id)
        elif state in {STATE_AWAITING_HUMAN, "human_required"} or post.get("_wp_awaiting_human"):
            awaiting_human_ids.append(post_id)
        elif state == STATE_SKIPPED:
            skipped_ids.append(post_id)
        elif state == STATE_READY:
            ready_ids.append(post_id)
        elif state == STATE_BLOCKED:
            blocked_ids.append(post_id)
            if not v1_wait and retry_eligible(effective_state):
                eligible_rework.append(post_id)
            if _is_recent(post, cutoff):
                recent_blocked.append(post_id)
        elif state == STATE_PARTIAL:
            partial_ids.append(post_id)
            if not v1_wait and retry_eligible(effective_state):
                eligible_rework.append(post_id)
        else:  # NEW / PROCESSING / V2 pending / desconhecido
            if not eligibility.is_v2 and not v1_wait:
                unprocessed.append(post_id)
            if eligibility.is_v2 and state == "pending" and eligibility.cooldown_expired:
                v2_eligible.append(post_id)
            if not eligibility.is_v2 and not v1_wait and _is_recent(post, cutoff):
                recent_unprocessed.append(post_id)
        title = (post.get("title") or {}).get("raw") or (post.get("title") or {}).get("rendered")
        rows.append(
            {
                "id": post_id,
                "date": post.get("date"),
                "date_gmt": post.get("date_gmt"),
                "word_count": word_count((post.get("content") or {}).get("rendered") or ""),
                "state": state,
                "state_source": eligibility.source,
                "eligibility_reason": deferral_error or eligibility.reason,
                "attempts": state_info["attempts"],
                "next_retry_at": deferred.get("not_before") or state_info["next_retry_at"],
                "last_error": state_info["last_error"][:160],
                "prepared": (backups_dir / "prepared.json").is_file(),
                "edited": state == STATE_READY,
                "blocked": state == STATE_BLOCKED,
                "partial": state == STATE_PARTIAL,
                "uncertain": state == STATE_UNCERTAIN,
                "uncertain_second_pass_eligible": uncertain_second_pass_eligible(post),
                "awaiting_human": state in {STATE_AWAITING_HUMAN, "human_required"} or post.get("_wp_awaiting_human"),
                "skipped": state == STATE_SKIPPED,
                "title": title,
                "v2": eligibility.is_v2,
                "phase": v2_state.phase.value if v2_state is not None else None,
                "blocker": v2_state.blocker.value if v2_state is not None and v2_state.blocker else None,
                "no_progress": v2_state.retry.no_progress if v2_state is not None else state_info.get("no_progress_attempts", 0),
                "eligible": (
                    eligibility.cooldown_expired and state == "pending"
                    if eligibility.is_v2 else eligibility.eligible_for_v1 and not v1_wait
                ),
                "media": (
                    {
                        "required": v2_state.media.required,
                        "accepted": v2_state.media.accepted,
                        "missing": v2_state.media.missing,
                        "featured": v2_state.media.featured.status.value,
                    }
                    if v2_state is not None else None
                ),
            }
        )
    rows.sort(key=lambda row: int(row["id"] or 0))
    unprocessed.sort()
    recent_unprocessed.sort()
    v2_eligible.sort()
    blocked_ids.sort()
    partial_ids.sort()
    recent_blocked.sort()
    eligible_rework.sort()
    # Loop sequencial: quando nao ha NEW nem BLOCKED elegivel, acorda o
    # proximo UNCERTAIN com cooldown vencido para uma segunda tentativa. O
    # segundo UNCERTAIN promove a AWAITING_HUMAN no apply, evitando ciclo infinito
    if not unprocessed and not eligible_rework:
        uncertain_retry_ids = [
            row["id"] for row in rows
            if row.get("state") == STATE_UNCERTAIN
            and row["id"] not in invalid_deferral_ids
            and int(row.get("attempts") or 0) <= 1
            and cooldown_expired(row.get("next_retry_at") or "")
        ]
        eligible_rework.extend(sorted(uncertain_retry_ids))
    ready_ids.sort()
    awaiting_human_ids.sort()
    uncertain_ids.sort()
    uncertain_second_pass_ids.sort()
    skipped_ids.sort()
    return {
        # Keep ``pending`` aligned with the native WordPress status. The
        # combined queue still includes awaiting_human for diagnostics, but
        # it must not inflate the pending counter shown to operators.
        "pending": wordpress_pending_count,
        "wordpress_pending": wordpress_pending_count,
        "total_queue": len(rows),
        "edited": len(ready_ids),
        "blocked": len(blocked_ids),
        "partial": len(partial_ids),
        "uncertain": len(uncertain_ids),
        "awaiting_human": len(awaiting_human_ids),
        "skipped": len(skipped_ids),
        "unprocessed_ids": unprocessed,
        "recent_unprocessed_ids": recent_unprocessed,
        "blocked_ids": blocked_ids,
        "partial_ids": partial_ids,
        "recent_blocked_ids": recent_blocked,
        "v1_deferral_blocked_ids": sorted(invalid_deferral_ids),
        "eligible_rework_ids": eligible_rework,
        "v2_eligible_ids": v2_eligible,
        "ready_ids": ready_ids,
        "awaiting_human_ids": awaiting_human_ids,
        "uncertain_ids": uncertain_ids,
        "uncertain_second_pass_ids": uncertain_second_pass_ids,
        "uncertain_second_pass_eligible": len(uncertain_second_pass_ids),
        "skipped_ids": skipped_ids,
        "recent_days": recent_days,
        "posts": rows,
    }


_wf._GAME_HINT_WORDS = frozenset(
    {
        "jogo", "jogos", "game", "games", "gameplay", "demo", "remake",
        "remaster", "dlc", "expansao", "expansão", "expansion", "console",
        "playstation", "ps5", "ps4", "ps3", "xbox", "switch", "nintendo",
        "steam", "gaming", "gameboy", "game boy", "emulador", "emuladores",
        "plataforma", "plataformas", "videogame", "gamepass", "game pass",
    }
)


def _game_hint(title: str) -> bool:
    """Cheap deterministic hint that the post is about a game (LLM confirms)."""
    from .media.relevance import normalize

    tokens = set(re.findall(r"[a-z0-9]+", normalize(title or "")))
    return bool(tokens & _wf._GAME_HINT_WORDS)


def _rework_ids(root: Path) -> list[int]:
    """IDs com ``editorial.blocked.json`` (rework), sem os uncertain.

    Leitura direta do filesystem (token economy + CPU): nao busca 100 posts
    no WordPress so para descobrir quais estao bloqueados. ``uncertain.json``
    vence (o agente ja decidiu que nao ha como processar).
    """
    backups = root / "backups"
    if not backups.is_dir():
        return []
    ids: list[int] = []
    for entry in backups.iterdir():
        if not entry.is_dir():
            continue
        if (entry / "editorial.blocked.json").is_file() or (entry / "editorial.partial.json").is_file():
            if not (entry / "uncertain.json").is_file():
                try:
                    ids.append(int(entry.name))
                except ValueError:
                    continue
    return sorted(ids)


def build_cards(
    client: WordPressClient,
    config: Config,
    root: Path,
    *,
    per_page: int | None = None,
    exclude_post_ids: Iterable[int] = (),
) -> dict[str, Any]:
    """Cartões compactos por post para o agente (economia de tokens: UMA chamada).

    Cada card carrega o DELTA exato (Fase 4): quantas imagens são exigidas,
    quantas válidas existem, quantas faltam, quantas são irrelevantes/não-WebP,
    diagnóstico da featured (existe? relevante? WebP? dimensões? ação) e, para
    posts bloqueados, o plano ``fix`` — o agente sabe o que corrigir SÓ pelo
    card, sem abrir blocked.json/checklist/logs/source. NEW e rework
    dividem a fila; preparo concluído ou recusa local comprovada avança a rotação.
    READY, adiamentos ativos e locks já observados nesta sessão não geram card.
    """
    from . import session_budget
    from .retry_policy import (
        V1_CARDS_MAX_REST_PAGE, V1DeferralCorruptError, checkpoint_v1_cards_scan,
        potential_v1_deferral, v1_cards_scan_cursor, v1_deferral, v1_lane, v1_rotation,
    )
    from .content_quality import word_count
    from .html_cleaner import clean_html
    from .media.relevance import extract_entities

    selection_started_at = _wf.time.monotonic()
    selection_timeout = float(getattr(config, "cards_selection_timeout_seconds", 150.0))
    selection_deadline = selection_started_at + selection_timeout
    pages_scanned = 0
    details_fetched = 0
    featured_lookups = 0
    pending_scan_complete: bool | None = None

    def _remaining_timeout(stage: str) -> float:
        now = _wf.time.monotonic()
        remaining = selection_deadline - now
        if remaining <= 0:
            raise _wf.CardsSelectionTimeout(stage, pages_scanned, now - selection_started_at)
        return remaining

    per_page = per_page or config.max_posts_per_run
    candidate_reader: Callable[..., list[dict[str, Any]]] | None = None
    reader = getattr(client, "list_pending_card_candidates", None)
    if callable(reader):
        candidate_reader = cast(Callable[..., list[dict[str, Any]]], reader)
    lightweight_candidates = candidate_reader is not None

    def _list_candidates(
        *,
        page: int = 1,
        per_page: int,
        include: list[int] | None = None,
        timeout: float | None = None,
    ):
        if candidate_reader is not None:
            if isinstance(client, WordPressClient):
                return candidate_reader(
                    page=page, per_page=per_page, include=include, timeout=timeout
                )
            return candidate_reader(page=page, per_page=per_page, include=include)
        return client.list_pending(page=page, per_page=per_page, include=include)

    skipped = session_budget.skipped_locked_posts(root, config)
    # Explicit per-call exclusions do not persist or change post eligibility.
    skipped.update(exclude_post_ids)
    if os.environ.get("HERMES_SESSION_ID"):
        skipped.update(session_budget.load_session(root, config)["posts_touched"])
    rotation = v1_rotation(root)
    epoch = _wf.load_epoch_protection(root)
    quarantined = _wf.quarantine_for_root(root)
    skipped.update(quarantined)
    rework_ids = [
        post_id for post_id in _rework_ids(root)
        if post_id not in skipped and not epoch.is_protected(post_id)
    ]
    # At most one include request, but give both artifact lanes representation
    # instead of filtering the first 100 IDs from one potentially large lane.
    included_lanes: dict[str, list[int]] = {"partial": [], "recovery": []}
    for post_id in rework_ids:
        lane = ("partial" if (root / "backups" / str(post_id) / "editorial.partial.json").is_file()
                else "recovery")
        included_lanes[lane].append(post_id)
    for lane, lane_ids in included_lanes.items():
        cursor = rotation.get(lane, {}).get("post_id", 0)
        lane_ids.sort(key=lambda post_id: (post_id <= cursor, post_id))
    partial_ids, recovery_ids = included_lanes["partial"], included_lanes["recovery"]
    rework_ids = (partial_ids[:50] + recovery_ids[:50] + partial_ids[50:] + recovery_ids[50:])[:100]
    posts: list[dict[str, Any]] = []
    if rework_ids:
        # Nem todo id com editorial.blocked.json é rework elegível: posts que
        # o humano devolveu ao status pending (ex.: awaiting_human) mantêm o
        # arquivo no filesystem, mas a meta _hermes_state manda. Resolve o
        # estado real de cada candidato e só conta os BLOCKED com cooldown
        # vencido — espelha o eligible_rework_ids do queue. (Sem isso, o
        # slice cego rework_ids[:per_page] saturava o lote com awaiting_human
        # e o trabalho real — rework elegível + posts novos — ficava invisível.)
        rework_started_at = _wf.time.monotonic()
        rework_timeout = _remaining_timeout("rework_candidates")
        try:
            candidates = _list_candidates(
                include=rework_ids[:100],
                per_page=min(len(rework_ids[:100]), 100),
                timeout=rework_timeout,
            )
        except WordPressError as exc:
            try:
                append_telemetry(
                    root,
                    "cards_selection_rest_failed",
                    stage="rework_candidates",
                    error_code=exc.error_code,
                    status_code=exc.status_code,
                )
            except Exception:  # noqa: BLE001 - metrics cannot mask provider error
                pass
            raise
        pages_scanned += 1
        try:
            append_telemetry(
                root,
                "cards_selection_rest",
                stage="rework_candidates",
                page=0,
                result_count=len(candidates),
                duration_ms=round((_wf.time.monotonic() - rework_started_at) * 1000, 1),
            )
        except Exception:  # noqa: BLE001 - metrics cannot block card selection
            pass
        for cand in candidates:
            post_id = cand.get("id")
            if not isinstance(post_id, int) or post_id in skipped:
                continue
            state_info = read_state(cand)
            eligibility = _wf.resolve_post_eligibility(cand, root)
            state = eligibility.state
            if eligibility.is_v2:
                continue
            if state in (STATE_BLOCKED, STATE_PARTIAL) and retry_eligible({**state_info, "state": state}):
                posts.append(cand)
    provisional = {lane: set() for lane in ("new", "partial", "recovery")}
    provisional_uncertain: set[int] = set()
    uncertain_quota = max(0, int(getattr(config, "uncertain_second_pass_limit", 5)))
    invalid_deferral_ids: set[int] = set()

    def _deferred_or_corrupt(post: dict[str, Any], *, hydrated: bool) -> bool:
        post_id = int(post["id"])
        if post_id in invalid_deferral_ids:
            return True
        try:
            if hydrated:
                return bool(v1_deferral(root, post, digest=_wf._post_write_guard_signature))
            return bool(potential_v1_deferral(root, post))
        except V1DeferralCorruptError as exc:
            invalid_deferral_ids.add(post_id)
            for lane_ids in provisional.values():
                lane_ids.discard(post_id)
            provisional_uncertain.discard(post_id)
            try:
                append_telemetry(root, "cards_v1_deferral_blocked", post_id=post_id, error_code=exc.error_code)
            except Exception:  # noqa: BLE001 - metrics cannot block healthy candidates
                pass
            return True

    def available_rework() -> int:
        return (len(provisional["partial"]) + len(provisional["recovery"] - provisional_uncertain)
                + min(len(provisional_uncertain), uncertain_quota))

    def sample(rows):
        for post in rows:
            post_id = post.get("id")
            if type(post_id) is not int or post_id in skipped or epoch.is_protected(post_id):
                continue
            eligibility = _wf.resolve_post_eligibility(post, root)
            lane = v1_lane(eligibility.state)
            if (
                eligibility.eligible_for_v1 and not eligibility.is_v2 and lane
                and (eligibility.state != STATE_UNCERTAIN or uncertain_second_pass_eligible(post))
                # A valid lightweight retry hint affects depth only. A
                # malformed receipt is fail-closed for this ID regardless.
                and not _deferred_or_corrupt(post, hydrated=not lightweight_candidates)
            ):
                provisional[lane].add(post_id)
                if eligibility.state == STATE_UNCERTAIN:
                    provisional_uncertain.add(post_id)

    sample(posts)
    remaining = max(1, per_page - len(posts))
    if per_page > 0:
        # Percorre a fila até encontrar candidatos elegíveis. Consultar só a
        # página 1 fazia o monitor acordar o agente para trabalho que cards
        # não conseguia enxergar quando os primeiros pending já eram READY.
        page_size = 100 if lightweight_candidates else max(remaining * 5, 20)
        pending_scan_complete = False
        # Keep the fast first pass and its 100-request ceiling. On later calls,
        # visit the saved page before the head so a slow head cannot consume
        # the entire discovery reserve every time. Still check page 1 for
        # newly arrived posts and fallback slots. The cursor is only a hint:
        # offset pagination can move, so wrap when the tail is reached.
        fresh_goal = max(1, per_page - 2)
        rework_goal = min(2, max(1, per_page - 1))
        previous_cursor = v1_cards_scan_cursor(root) if lightweight_candidates else (1, False)
        start_page, missing_rework_only = previous_cursor
        if missing_rework_only and available_rework() >= rework_goal:
            # The include query already found the missing lane; use the
            # ordinary head fast path to combine it with NEW cards.
            start_page = 1
        cursor = previous_cursor
        pages = range(start_page, V1_CARDS_MAX_REST_PAGE + 1)
        if start_page > 1:
            pages = chain((start_page, 1), range(start_page + 1, V1_CARDS_MAX_REST_PAGE + 1))
        tail_complete = False
        try:
            for reads, page in enumerate(islice(pages, 100), 1):
                if (
                    reads > 1 and len(provisional["new"]) + available_rework() >= per_page
                    and _wf.time.monotonic() >= selection_started_at + selection_timeout * 0.6
                ):
                    break  # keep the remaining budget for selected detail + featured reads
                page_timeout = _remaining_timeout("pending_candidates")
                page_started_at = _wf.time.monotonic()
                try:
                    chunk = _list_candidates(
                        page=page, per_page=page_size, timeout=page_timeout
                    )
                except WordPressError as exc:
                    try:
                        append_telemetry(
                            root,
                            "cards_selection_rest_failed",
                            stage="pending_candidates",
                            page=page,
                            error_code=exc.error_code,
                            status_code=exc.status_code,
                        )
                    except Exception:  # noqa: BLE001 - metrics cannot mask provider error
                        pass
                    raise
                pages_scanned += 1
                page_elapsed = _wf.time.monotonic() - page_started_at
                try:
                    append_telemetry(
                        root,
                        "cards_selection_rest",
                        stage="pending_candidates",
                        page=page,
                        result_count=len(chunk),
                        duration_ms=round(page_elapsed * 1000, 1),
                        elapsed_ms=round((_wf.time.monotonic() - selection_started_at) * 1000, 1),
                    )
                except Exception:  # noqa: BLE001 - metrics cannot block card selection
                    pass
                _remaining_timeout("pending_candidates")
                posts.extend(chunk)
                sample(chunk)
                if len(chunk) < page_size:
                    cursor = (1, False)
                    if start_page == 1:
                        pending_scan_complete = True
                        break
                    if reads > 1:
                        break
                    # A short resumed page is not whole-queue exhaustion.
                    # Still visit the head before deciding there is no work.
                    tail_complete = True
                    continue
                if tail_complete:
                    break
                new_available = len(provisional["new"])
                rework_available = available_rework()
                available = new_available + rework_available
                balanced = new_available >= fresh_goal and rework_available >= rework_goal
                if page >= start_page:
                    cursor = (
                        (page + 1, new_available >= fresh_goal and rework_available < rework_goal)
                        if page < V1_CARDS_MAX_REST_PAGE else (1, False)
                    )
                if (
                    (start_page == 1 and balanced and available >= per_page + 2)
                    or (reads >= 2 and available >= per_page)
                ):
                    # No unbounded sweep for a better mix: the next cards
                    # invocation continues from the first unchecked page.
                    break
        finally:
            if lightweight_candidates:
                checkpoint_v1_cards_scan(root, previous=previous_cursor, cursor=cursor)
    candidate_filter_started_at = _wf.time.monotonic()
    posts = _wf.filter_quarantined_posts(root, posts)
    seen: set[int] = set()
    ordered: list[dict[str, Any]] = []
    for post in posts:
        post_id = post.get("id")
        if (
            not isinstance(post_id, int) or post_id in seen or post_id in skipped
            or post_id in invalid_deferral_ids or epoch.is_protected(post_id)
        ):
            continue
        seen.add(post_id)
        eligibility = _wf.resolve_post_eligibility(post, root)
        if eligibility.is_v2 or not eligibility.eligible_for_v1:
            continue
        if not lightweight_candidates and _deferred_or_corrupt(post, hydrated=True):
            continue
        ordered.append(post)
    cards: list[dict[str, Any]] = []
    # Reserve deterministic capacity for UNCERTAIN second passes so NEW cannot
    # starve them, while keeping the independent quota bounded.
    def _state_for_card(post: dict[str, Any]) -> str | None:
        return _wf.resolve_post_eligibility(post, root).state

    eligible_uncertain = [
        post for post in ordered
        if _state_for_card(post) == STATE_UNCERTAIN
        and uncertain_second_pass_eligible(post)
    ]
    reserved_uncertain_ids = {
        int(post["id"])
        for post in sorted(eligible_uncertain, key=lambda p: int(p["id"]))[:uncertain_quota]
    }
    _remaining_timeout("uncertain_candidate_selection")
    lanes = {lane: [] for lane in ("new", "partial", "recovery")}
    for post in ordered:
        state = _state_for_card(post)
        lane = v1_lane(state)
        if lane and (state != STATE_UNCERTAIN or post["id"] in reserved_uncertain_ids):
            lanes[lane].append(post)
    for lane, rows in lanes.items():
        cursor = rotation.get(lane, {}).get("post_id", 0)
        def within(row):
            value = int(row["id"])
            info = read_state(row)
            featured_only = (
                lane == "partial" and _wf._effective_partial_kind(info) in {"featured_missing", "featured_vision"}
                and info.get("partial_missing", 0) == 0 and not cursor
            )
            return (not featured_only, value <= cursor, value)
        rows.sort(key=within)
    rework = sorted(("partial", "recovery"), key=lambda lane: rotation.get(lane, {}).get("turn", 0))
    if per_page == 1:
        priority = sorted((*rework, "new"), key=lambda lane: rotation.get(lane, {}).get("turn", 0))
    else:
        first_rework = next((lane for lane in rework if lanes[lane]), rework[0])
        other = next(lane for lane in rework if lane != first_rework)
        priority = [first_rework, "new", other]
    candidate_lanes = {lane: iter(rows) for lane, rows in lanes.items()}
    exhausted: set[str] = set()

    def candidates_by_slot():
        # Fill a reserved slot from its own lane first, including after a
        # hydration miss. Transfer only when its sampled candidates run out.
        requested = priority[:per_page] + ["new"] * max(0, per_page - len(priority))
        while len(exhausted) < len(priority):
            for lane in requested:
                if lane in exhausted:
                    continue
                count_before = len(cards)
                while len(cards) == count_before:
                    row = next(candidate_lanes[lane], None)
                    if row is None:
                        exhausted.add(lane)
                        break
                    yield lane, row
            requested = priority
    _remaining_timeout("candidate_ordering")
    candidate_filter_elapsed_ms = round(
        (_wf.time.monotonic() - candidate_filter_started_at) * 1000, 1
    )
    uncertain_retry_mode = bool(reserved_uncertain_ids)

    def _card_gate(candidate: dict[str, Any], *, hydrated: bool):
        state_info = read_state(candidate)
        eligibility = _wf.resolve_post_eligibility(candidate, root)
        state = eligibility.state
        if eligibility.is_v2 or not eligibility.eligible_for_v1:
            return None
        if hydrated and _deferred_or_corrupt(candidate, hydrated=True):
            return None
        candidate_id = candidate.get("id")
        uncertain_retry_eligible = (
            state == STATE_UNCERTAIN
            and uncertain_retry_mode
            and candidate_id in reserved_uncertain_ids
            and uncertain_second_pass_eligible(candidate)
        )
        if state in (STATE_UNCERTAIN, STATE_AWAITING_HUMAN, STATE_SKIPPED, STATE_READY):
            if not uncertain_retry_eligible:
                return None
        blocked = state == STATE_BLOCKED
        if state in (STATE_BLOCKED, STATE_PARTIAL) and not retry_eligible(
            {**state_info, "state": state}
        ):
            return None
        return state_info, eligibility, state, uncertain_retry_eligible, blocked

    for lane, post in candidates_by_slot():
        _remaining_timeout("candidate_filter")
        post_id = post.get("id")
        if not isinstance(post_id, int):
            continue
        gate = _card_gate(post, hydrated=not lightweight_candidates)
        if gate is None:
            continue
        if lightweight_candidates:
            hydrator = getattr(client, "get_post", None)
            if not callable(hydrator):
                raise _wf.WorkflowError("WordPress client cannot hydrate selected card candidates")
            detail_timeout = _remaining_timeout("selected_post_details")
            detail_started_at = _wf.time.monotonic()
            try:
                post = (
                    hydrator(post_id, timeout=detail_timeout)
                    if isinstance(client, WordPressClient)
                    else hydrator(post_id)
                )
            except WordPressError as exc:
                try:
                    append_telemetry(
                        root,
                        "cards_selection_rest_failed",
                        stage="selected_post_details",
                        post_id=post_id,
                        error_code=exc.error_code,
                        status_code=exc.status_code,
                    )
                except Exception:  # noqa: BLE001 - metrics cannot mask provider error
                    pass
                if _wf.known_wordpress_entity_missing(exc):
                    continue
                raise
            details_fetched += 1
            try:
                append_telemetry(
                    root,
                    "cards_selection_detail",
                    post_id=post_id,
                    duration_ms=round((_wf.time.monotonic() - detail_started_at) * 1000, 1),
                    outcome="fetched",
                )
            except Exception:  # noqa: BLE001 - metrics cannot block card selection
                pass
            _remaining_timeout("selected_post_details")
            if not isinstance(post, dict) or post.get("id") != post_id:
                raise _wf.WorkflowError(f"WordPress returned invalid details for selected post {post_id}")
            if post.get("status") != "pending":
                continue
            gate = _card_gate(post, hydrated=True)
            if gate is None:
                continue
        state_info, eligibility, state, uncertain_retry_eligible, blocked = gate
        if v1_lane(state) != lane:
            continue  # A changed item must not consume the wrong slot.
        backups_dir = root / "backups" / str(post_id)
        title = (post.get("title") or {}).get("raw") or (post.get("title") or {}).get("rendered") or ""
        raw = (post.get("content") or {}).get("raw") or ""
        rendered = (post.get("content") or {}).get("rendered") or ""
        meta = post.get("meta") or {}
        if not isinstance(meta, dict):
            meta = {}
        wordpress_cleaned = clean_html(raw, post_title=str(title or ""))
        working_cleaned = wordpress_cleaned
        if state == STATE_PARTIAL:
            try:
                draft = load_draft(root, post_id)
                draft_html = str(draft.get("cleaned_html") or "")
                if draft_html:
                    working_cleaned = clean_html(draft_html, post_title=str(title or ""))
            except _wf.WorkflowError:
                pass
        entities = extract_entities(title=title, content_html=working_cleaned)
        # O conteúdo publicado e o working draft são visões diferentes:
        # PARTIAL ainda não grava HTML no WordPress, então a decisão de mídia
        # deve continuar do draft persistido, não do conteúdo antigo.
        wordpress_images = _wf._images_summary(wordpress_cleaned, title, extract_entities(title=title, content_html=wordpress_cleaned))
        images = _wf._images_summary(working_cleaned, title, entities)
        featured_timeout = _remaining_timeout("featured_media") if isinstance(client, WordPressClient) else None
        featured_id = post.get("featured_media")
        if isinstance(featured_id, int) and featured_id > 0:
            featured_lookups += 1
        featured_started_at = _wf.time.monotonic()
        try:
            wordpress_featured = _featured_diagnosis(
                client, post, entities, timeout=featured_timeout, strict_lookup=True,
                technical_only=config.v1_original_cover_only,
            )
        except WordPressError as exc:
            try:
                append_telemetry(
                    root,
                    "cards_selection_rest_failed",
                    stage="featured_media",
                    post_id=post_id,
                    error_code=exc.error_code,
                    status_code=exc.status_code,
                )
            except Exception:  # noqa: BLE001 - metrics cannot mask provider error
                pass
            raise
        try:
            append_telemetry(
                root,
                "cards_selection_featured",
                post_id=post_id,
                duration_ms=round((_wf.time.monotonic() - featured_started_at) * 1000, 1),
                lookup=bool(isinstance(featured_id, int) and featured_id > 0),
                outcome=wordpress_featured.get("diagnostic_error_code") or "ok",
            )
        except Exception:  # noqa: BLE001 - metrics cannot block card selection
            pass
        _remaining_timeout("featured_media")
        partial_media_drift = None
        partial_manifest = _wf._load_partial_manifest(root, post_id) if state == STATE_PARTIAL else {}
        featured = (
            _working_featured_diagnosis(
                client,
                post,
                entities,
                partial_manifest,
                timeout=featured_timeout,
                wordpress_fallback=wordpress_featured,
            )
            if state == STATE_PARTIAL and not config.v1_original_cover_only
            else wordpress_featured
        )
        if state == STATE_PARTIAL:
            images, partial_media_drift = _wf._reconcile_partial_media(
                working_cleaned,
                title,
                entities,
                _wf._partial_media_records(partial_manifest),
                stored={
                    "required": state_info.get("partial_required", images.get("required", 0)),
                    "completed": state_info.get("partial_completed", images.get("valid", 0)),
                    "missing": state_info.get("partial_missing", images.get("missing", 0)),
                },
            )
            if partial_media_drift:
                append_telemetry(root, "partial_media_drift", post_id=post_id, **partial_media_drift)
        fix = _fix_plan(backups_dir, images, featured, blocked) if blocked else None
        if state == STATE_PARTIAL:
            fix = {
                "find_inline_images": images.get("missing", 0),
                "featured": "provide" if featured.get("action") in {"provide", "replace"} else featured.get("action"),
                "requires_content": False,
            }
        partial_kind = _wf._effective_partial_kind(state_info) if state == STATE_PARTIAL else None
        featured_only = partial_kind in {"featured_missing", "featured_vision"} and not images.get("missing")
        cards.append(
            {
                "id": post_id,
                "date": post.get("date"),
                "title": title,
                "word_count": word_count(rendered or raw),
                "entities": sorted(entities),
                "original_link": meta.get("original_link"),
                "seo_exists": _seo_is_valid(meta),
                "wordpress_images": wordpress_images,
                "working_images": images,
                "images": images,
                "featured": featured,
                "wordpress_featured": wordpress_featured,
                "working_featured": featured if state == STATE_PARTIAL else wordpress_featured,
                "game_hint": _game_hint(title),
                "state": state,
                "attempts": state_info["attempts"],
                "retry_mode": (
                    "featured_only" if featured_only else
                    "uncertain_second_pass"
                    if uncertain_retry_eligible
                    else None
                ),
                "next_retry_at": state_info["next_retry_at"],
                "uncertain_second_pass_eligible": uncertain_retry_eligible,
                "previous_relevance_reason": (
                    state_info["last_error"][:160] if uncertain_retry_eligible else ""
                ),
                "last_error": state_info["last_error"][:160],
                "blocked": blocked,
                "partial": state == STATE_PARTIAL,
                "partial_progress": {
                    "required": images.get("required", state_info.get("partial_required", 0)),
                    "completed": images.get("valid", state_info.get("partial_completed", 0)),
                    "missing": images.get("missing", state_info.get("partial_missing", 0)),
                    "processing_passes": state_info.get("processing_passes", 0),
                    "no_progress_attempts": state_info.get("no_progress_attempts", 0),
                } if state == STATE_PARTIAL else None,
                "partial_media_drift": partial_media_drift,
                "partial_kind": partial_kind,
                "blocked_reason": _blocked_reason(backups_dir) if blocked else None,
                "fix": fix,
                # P2 da auditoria de contexto: o card ja diz se o rework precisa
                # do artigo inteiro. Post NOVO fica `false` (o texto existente
                # normalmente basta; reescrever e uma decisao do agente, e para
                # isso existe `content POST_ID`).
                "requires_content": bool(fix.get("requires_content")) if fix else False,
                "draft": (
                    str(backups_dir / "editorial.draft.json")
                    if (backups_dir / "editorial.draft.json").is_file()
                    else None
                ),
                "prepared": (backups_dir / "prepared.json").is_file(),
            }
        )
        if len(cards) >= per_page:
            break
    selected = cards[:per_page]
    _remaining_timeout("result_assembly")
    elapsed_ms = round((_wf.time.monotonic() - selection_started_at) * 1000, 1)
    try:
        append_telemetry(
            root,
            "cards_selection_complete",
            elapsed_ms=elapsed_ms,
            candidate_filter_elapsed_ms=candidate_filter_elapsed_ms,
            pages_scanned=pages_scanned,
            candidates=len(ordered),
            selected=len(selected),
            details_fetched=details_fetched,
            featured_lookups=featured_lookups,
            pending_scan_complete=pending_scan_complete,
        )
    except Exception:  # noqa: BLE001 - metrics cannot block card output
        pass
    try:
        append_telemetry(
            root,
            "uncertain_second_pass_funnel",
            eligible=len(eligible_uncertain),
            quota=uncertain_quota,
            reserved=sum(1 for card in selected if card.get("uncertain_second_pass_eligible")),
            selected=len(selected),
        )
    except Exception:  # noqa: BLE001 - telemetry never blocks cards
        pass
    return {
        "count": len(selected),
        "cards": selected,
        "uncertain_second_pass_eligible": len(eligible_uncertain),
        "uncertain_second_pass_reserved": sum(
            1 for card in selected if card.get("uncertain_second_pass_eligible")
        ),
        "cards_selection_elapsed_ms": elapsed_ms,
        "cards_selection_filter_elapsed_ms": candidate_filter_elapsed_ms,
        "cards_selection_pages_scanned": pages_scanned,
        "cards_selection_candidates": len(ordered),
        "cards_selection_details_fetched": details_fetched,
        "cards_selection_featured_lookups": featured_lookups,
        "v1_deferral_blocked_ids": sorted(invalid_deferral_ids),
        "pending_scan_complete": pending_scan_complete,
        "has_more_pending": False if pending_scan_complete is True else (
            True if pending_scan_complete is False else None
        ),
    }


def _featured_diagnosis(
    client: WordPressClient,
    post: dict[str, Any],
    entities: set[str],
    *,
    timeout: float | None = None,
    strict_lookup: bool = False,
    technical_only: bool = False,
) -> dict[str, Any]:
    """Diagnóstico determinístico da featured atual (Fase 4.2).

    ``exists``/``relevant``/``webp``/``dimensions``/``valid`` + ``action``:
    - ``normalize`` — semanticamente correta mas formato/dimensão errados:
      o apply normaliza automaticamente (o agente não busca nada).
    - ``replace``   — irrelevante (não retrata o assunto): o agente deve
      buscar key art nova.
    - ``provide``   — não existe: o agente deve incluir ``is_featured`` no
      media_plan.
    - ``ok``        — já válida; nada a fazer.
    """
    featured_raw = post.get("featured_media")
    if not isinstance(featured_raw, int) or featured_raw <= 0:
        return {
            "exists": False,
            "relevant": None,
            "webp": None,
            "dimensions": None,
            "valid": False,
            "action": "manual" if technical_only else "provide",
        }
    featured_id = featured_raw
    webp: bool | None = None
    dimensions: str | None = None
    relevant: bool | None = None
    diagnostic_error_code = ""
    try:
        media = (
            client.get_media(featured_id, timeout=timeout)
            if isinstance(client, WordPressClient) and timeout is not None
            else client.get_media(featured_id)
        )
        if strict_lookup and (not isinstance(media, dict) or ("id" in media and media.get("id") != featured_id)):
            raise _wf.WorkflowError(f"WordPress returned invalid attachment details for {featured_id}")
        details = media.get("media_details") or {}
        width, height = details.get("width"), details.get("height")
        dimensions = f"{width or '?'}x{height or '?'}"
        source_url = (media.get("source_url") or "").strip()
        webp = source_url.lower().split("?", 1)[0].endswith(".webp")
        if technical_only:
            webp = webp and media.get("id") == featured_id and media.get("mime_type") == "image/webp"
        elif entities:
            evidence = " ".join(
                part
                for part in (
                    source_url,
                    str((media.get("title") or {}).get("rendered") or ""),
                    str(media.get("alt_text") or ""),
                )
                if part
            )
            relevant = image_is_relevant(
                alt_text="", credit_text="", source_url=evidence, entities=entities, source_only=True
            )
    except WordPressError as exc:
        if strict_lookup:
            if not _wf.known_wordpress_entity_missing(exc):
                raise
            return {
                "exists": False, "relevant": None, "webp": None, "dimensions": None,
                "valid": False, "action": "manual" if technical_only else "provide", "diagnostic_error_code": "media_not_found",
            }
        if exc.error_code == "wordpress_timeout":
            raise
        diagnostic_error_code = exc.error_code
    except Exception:  # noqa: BLE001 - conservador, sem esconder motivo do diagnóstico
        if strict_lookup:
            raise
        diagnostic_error_code = "media_lookup_failed"
    valid = bool((technical_only or relevant) and webp and dimensions == "1280x720")
    if valid:
        action = "ok"
    elif relevant is False:
        action = "replace"
    else:
        action = "normalize"
    result = {
        "exists": True,
        "relevant": relevant,
        "webp": webp,
        "dimensions": dimensions,
        "valid": valid,
        "action": action,
    }
    if diagnostic_error_code:
        result["diagnostic_error_code"] = diagnostic_error_code
    return result


def _working_featured_diagnosis(
    client: WordPressClient,
    post: dict[str, Any],
    entities: set[str],
    manifest: dict[str, Any],
    *,
    timeout: float | None = None,
    wordpress_fallback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Use the PARTIAL featured ledger before falling back to WordPress."""
    featured = manifest.get("featured") if isinstance(manifest, dict) else None
    featured = featured if isinstance(featured, dict) else {}
    status = str(featured.get("status") or "missing").casefold()
    if status == "valid":
        return {
            "exists": True,
            "relevant": True,
            "webp": True,
            "dimensions": None,
            "valid": True,
            "action": "ok",
            "media_id": featured.get("media_id"),
            "source": "partial_manifest",
        }
    if status == "verification_pending":
        return {
            "exists": True, "relevant": None, "webp": None, "dimensions": None,
            "valid": False, "action": "recheck", "media_id": featured.get("media_id"),
            "reason": featured.get("reason"), "source": "partial_manifest",
        }
    if status in {"vision_rejected", "rejected", "vision"}:
        return {
            "exists": bool(featured.get("media_id") or featured.get("media_url")),
            "relevant": False,
            "webp": None,
            "dimensions": None,
            "valid": False,
            "action": "replace",
            "media_id": featured.get("media_id"),
            "reason": featured.get("reason"),
            "source": "partial_manifest",
        }
    wordpress = wordpress_fallback or _featured_diagnosis(
        client, post, entities, timeout=timeout
    )
    return {**wordpress, "source": "wordpress"}


def _fix_plan(
    backups_dir: Path,
    images: dict[str, int],
    featured: dict[str, Any],
    blocked: bool,
) -> dict[str, Any] | None:
    """Plano de correção derivado do checklist bloqueado (Fase 4.3).

    O agente lê APENAS o card e sabe: quantas imagens buscar, se a featured
    será normalizada pelo código (nada a fazer), se precisa substituí-la,
    se a lista/estrutura/texto precisam de ajuste.
    """
    if not blocked:
        return None
    names: set[str] = set()
    try:
        data = json.loads((backups_dir / "editorial.blocked.json").read_text(encoding="utf-8"))
        checklist = data.get("blocked_checklist")
        if isinstance(checklist, dict):
            names = {
                str(item.get("name"))
                for item in (checklist.get("items") or [])
                if item.get("status") in ("fail", "error") and item.get("name")
            }
    except (OSError, ValueError):
        pass
    # find_inline_images = o delta real (missing) — vale para blocked legado
    # (sem blocked_checklist) e para qualquer gate que deixe imagens faltando.
    rewrite_text = "qualidade_texto" in names or "estrutura_lista" in names
    return {
        "find_inline_images": images["missing"],
        "normalize_featured": featured.get("action") == "normalize",
        "replace_featured": featured.get("action") == "replace",
        "provide_featured": featured.get("action") == "provide",
        "normalize_inline": "imagens_webp" in names,
        "remove_irrelevant_images": "relevancia_imagens" in names,
        "fix_list_structure": "estrutura_lista" in names,
        "rewrite_text": "qualidade_texto" in names,
        "provide_trailer": "trailer_youtube" in names,
        "fix_dimensions": "dimensoes_imagens" in names,
        "remove_duplicate_images": "imagens_duplicadas" in names,
        # P2 da auditoria de contexto: o agente SO pede `content POST_ID` quando
        # o rework realmente reescreve o texto. Um rework de midia/SEO/trailer
        # nunca precisa do artigo inteiro na conversa.
        "requires_content": bool(rewrite_text),
    }


def _blocked_reason(backups_dir: Path) -> str | None:
    """Compact failure summary from ``editorial.blocked.json``.

    Token economy: the card tells the agent WHAT the publish gate rejected
    (failing checklist item names, or the reopen reason) so it can fix the
    post without extra file reads. Tolerant: any read/parse error -> None.
    """
    try:
        data = json.loads((backups_dir / "editorial.blocked.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    checklist = data.get("blocked_checklist")
    if isinstance(checklist, dict):
        failed = [
            item.get("name")
            for item in (checklist.get("items") or [])
            if item.get("status") in ("fail", "error") and isinstance(item.get("name"), str)
        ]
        if failed:
            return "checklist: " + ", ".join(failed)
    reason = data.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return "blocked"


def _seo_is_valid(meta: dict[str, Any]) -> bool:
    title = meta.get("rank_math_title")
    description = meta.get("rank_math_description")
    keyword = meta.get("rank_math_focus_keyword")
    return bool(
        isinstance(title, str)
        and title.strip()
        and len(title.strip()) <= 65
        and isinstance(description, str)
        and 120 <= len(description.strip()) <= 160
        and isinstance(keyword, str)
        and keyword.strip()
    )


def _is_recent(post: dict[str, Any], cutoff: datetime.datetime) -> bool:
    value = post.get("date_gmt") or post.get("date")
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed >= cutoff


def _original_link(post: dict[str, Any]) -> str | None:
    meta = post.get("meta")
    if not isinstance(meta, dict):
        return None
    value = meta.get("original_link")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _decision_fields(
    root: Path, post_id: int | None, plan: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Decisão de mídia do post para os eventos de resultado (auto/choose/reuse).

    É o que permite CRUZAR economia com qualidade: `apply_ready`/`apply_blocked`
    carregam a decisão que escolheu as imagens, então a telemetria mostra se os
    casos `auto` (sem julgamento do agente) bloqueiam mais ou menos que `choose`.

    ``plan`` (o `media_plan`) manda quando traz `decision_id`: o resultado passa a
    ser atribuído à decisão de CADA imagem (`decision_ids`) em vez da última
    decisão do post. Se o plano misturar decisões diferentes, o rótulo único
    `decision` é OMITIDO — atribuir o bloqueio do post a uma delas seria chute.
    """
    if not post_id:
        return {}
    campos: dict[str, Any] = {}
    itens = [item for item in (plan or []) if isinstance(item, dict)]
    itens_com_id = [item for item in itens if str(item.get("decision_id") or "")]
    # REGRA RÍGIDA: só se TODOS os itens do plano têm `decision_id`, TODOS resolvem
    # no ledger e TODAS as decisões resolvidas são IGUAIS é que o resultado pode
    # ser rotulado (auto/choose/reuse). Antes, um plano com 1 imagem rastreada e
    # outra SEM rastro saía como `resolved`/`auto` — e contaminava as estatísticas
    # de `auto` no apply_ready/apply_blocked.
    if itens and len(itens_com_id) != len(itens):
        campos["decision_attribution"] = "missing"
        campos["decision_ids"] = sorted(
            {str(item["decision_id"]) for item in itens_com_id}
        )
        return campos
    ids = [str(item.get("decision_id") or "") for item in itens_com_id]
    try:
        from .observability import read_media_decision, read_media_decision_by_id
    except Exception:  # noqa: BLE001 - telemetria nunca quebra o apply
        return campos
    if ids:
        campos["decision_ids"] = sorted(set(ids))
        # `decision` vem do LEDGER (pelo id), nunca do texto que o agente copiou
        # para o plano: um erro de cópia não pode virar medição.
        do_ledger: list[str] = []
        resolvidos = 0
        for identificador in ids:
            registro = read_media_decision_by_id(root, post_id, identificador)
            if registro:
                resolvidos += 1
                if str(registro.get("decision") or ""):
                    do_ledger.append(str(registro["decision"]))
        distintas = {d for d in do_ledger if d}
        if resolvidos != len(ids):
            # Algum id não existe no ledger: erro de cópia/invenção do agente —
            # sem rótulo (não se atribui um plano mal rastreado a uma decisão).
            campos["decision_attribution"] = "invalid"
            return campos
        campos["decision_attribution"] = "resolved"
        if len(distintas) == 1:
            campos["decision"] = next(iter(distintas))
            campos["decision_scope"] = "uniform"
        elif len(distintas) > 1:
            # Plano MISTO: atribuição resolvida, mas sem rótulo único — atribuir o
            # bloqueio do post a uma das decisões seria chute.
            campos["decision_scope"] = "mixed"
        return campos
    try:
        decisao = read_media_decision(root, post_id)
    except Exception:  # noqa: BLE001
        return campos
    if not plan and not decisao:
        # Nem plano nem histórico: o post não teve decisão de mídia — nada a
        # atribuir (não é "missing", é ausência legítima).
        return {}
    # Plano vazio (ou sem `decision_id`): a atribuição FALTA. E `decision` NÃO é
    # emitido: uma decisão de uma busca anterior não pode entrar em
    # `decision_quality` como se tivesse escolhido a imagem final — era assim que
    # um `media_plan: []` com histórico "auto" inflava `decision_quality.auto`.
    # O rótulo antigo fica só como contexto de diagnóstico (nada agrega nele).
    campos["decision_attribution"] = "missing"
    if decisao.get("decision"):
        campos["decision_unattributed"] = str(decisao["decision"])
    if decisao.get("score_gap") is not None:
        campos["score_gap_unattributed"] = decisao["score_gap"]
    return campos
