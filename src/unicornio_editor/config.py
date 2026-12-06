"""Validated runtime configuration with fail-closed write safety."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse


class ConfigError(ValueError):
    """Raised when runtime configuration is unsafe or malformed."""


@dataclass(frozen=True, repr=False)
class Config:
    content_source: str
    wordpress_url: str
    wordpress_api_base: str
    app_user: str = ""
    app_password: str = field(default="", repr=False)
    dry_run: bool = True
    batch_limit: int = 5
    http_timeout: float = 15.0
    media_operation_timeout_seconds: float = 180.0
    lock_ttl: int = 900
    min_relevance_confidence: float = 0.80
    min_skip_confidence: float = 0.90
    site_topics: tuple[str, ...] = ()
    publish_enabled: bool = False
    publish_limit: int = 0
    vision_enabled: bool = False
    vision_api_key: str = field(default="", repr=False)
    vision_base_url: str = ""
    vision_model: str = "gpt-4o-mini"
    # Vision has a separate budget from ordinary WordPress/HTTP requests.
    # Hermes vision may start a tool call and wait for model output longer than
    # the short REST timeout used by the rest of the pipeline.
    vision_timeout: float = 120.0
    vision_batch_timeout_seconds: float = 600.0
    vision_detail: str = "low"  # OpenAI image detail: low | high (low = 2833 tok)
    vision_mode: str = "ambiguous"  # ambiguous = pula apenas fontes oficiais fortemente evidenciadas
    vision_max_low: int = 12  # chamadas low por post (2/4/6 imagens + featured)
    visual_comparison_max_calls: int = 42  # two calls for each of 21 pairs (featured + six inline)
    visual_comparison_min_confidence: float = 0.85
    # Modelo editorial direto: uma chamada estruturada por microbatch, fora do
    # loop agentic do Hermes.
    editorial_api_key: str = field(default="", repr=False)
    editorial_base_url: str = "https://api.openai.com/v1"
    editorial_model: str = "gpt-4o-mini"
    # ``auto`` prefere o Hermes local (``hermes -z``), que usa o provider/OAuth
    # já configurado no Hermes. ``openai`` mantém o backend legado explícito.
    # Direct ``Config(...)`` callers stay test-safe; ``load_config`` selects
    # ``auto`` for production from EDITORIAL_PROVIDER's default.
    editorial_provider: str = "openai"
    hermes_command: str = "hermes"
    hermes_model: str = ""
    hermes_timeout: float = 90.0
    # A visão usa o toolset multimodal do Hermes quando não existe uma chave
    # OpenAI explícita. Uma URL Hermes compatível continua disponível para
    # instalações que preferem HTTP, mas não é obrigatória.
    vision_provider: str = "auto"
    hermes_vision_api_key: str = field(default="", repr=False)
    hermes_vision_base_url: str = ""
    hermes_vision_model: str = ""
    # Limites mecanicos de custo (o LLM nao decide; o codigo impoe):
    max_posts_per_run: int = 5  # cards por lote / posts processados por run
    # P0 (auditoria de contexto): a META de producao (READY por run) e o TETO
    # de posts TOCADOS por sessao sao coisas diferentes. Antes so existia a
    # meta: skipped/uncertain/blocked nao consumiam a cota e a sessao podia
    # tocar 8, 10, 15 posts tentando chegar a 5 READY — contexto acumulando o
    # tempo todo. O teto de tocados e um HARD CAP: nao reduz nenhuma qualidade
    # (nenhum gate muda), apenas encerra a sessao e deixa o proximo post para a
    # proxima. 0 desliga o teto (papel do antigo comportamento).
    target_ready_per_run: int = 5  # EDITOR_TARGET_READY_PER_RUN
    max_posts_touched_per_run: int = 5  # EDITOR_MAX_POSTS_TOUCHED_PER_RUN
    # Janela de sessao (minutos de inatividade que separam duas sessoes/duas
    # execucoes do cron). O ledger de sessao (work/session_state.json) expira
    # sozinho: sem isso um teto de tocados bloquearia o cron seguinte. PRECISA
    # ser MENOR que o intervalo do cron editorial (default 90 min < 2h): se
    # fosse maior, a execucao seguinte herdaria o teto esgotado da anterior.
    session_window_minutes: int = 90  # EDITOR_SESSION_WINDOW_MINUTES
    # Margem de score para o `auto` do media-search-web: com UM candidato forte
    # inequívoco o julgamento do agente é dispensado (o codigo ja ranqueou).
    # `2` e HIPOTESE DE CALIBRACAO, nao fato: a telemetria grava score_gap +
    # decision + resultado dos gates por decisao (media_economy/decision_quality)
    # para provar se a economia de julgamento preservou a qualidade. Ajuste para
    # um valor maior (ou comporte-se de forma mais conservadora) se aparecer
    # rejeicao posterior nos casos `auto`.
    auto_score_margin: int = 2  # EDITOR_AUTO_SCORE_MARGIN
    # Budget de CONTEXTO da sessao (bytes de stdout consumidos pelo LLM).
    # Dolar nao basta: deepseek-flash entrega 75M tokens por ~US$ 1. O budget
    # encerra a sessao limpa (nunca simplifica checklist/gate). 0 desliga.
    session_context_bytes_budget: int = 600_000  # EDITOR_SESSION_CONTEXT_BYTES_BUDGET
    max_source_retries: int = 2  # tentativas de download por fonte (alem da 1a)
    remote_url_policy: str = "audit"  # off | audit | enforce
    internal_links_enabled: bool = True  # enriquece o conteudo com links internos determinísticos
    # Loop de rework (verificar -> corrigir -> publicar) com backoff:
    max_rework_attempts: int = 3  # 3a falha do apply -> AWAITING_HUMAN
    # Teto deterministico de buscas de imagem: apos N applies falhando em
    # imagens (cada apply = 1 busca completa: Bing->Google->Yandex + web_search),
    # o codigo decide sozinho (artigo waiva inline; listicle -> awaiting_human).
    max_media_search_attempts: int = 2
    # Separate from the number of search rounds: a deterministic media
    # failure may be retried only this many times without new accepted media.
    max_media_no_progress_attempts: int = 2
    max_partial_no_progress_attempts: int = 2
    rework_cooldown_minutes: int = 30  # 1a falha +30m; 2a +2h (30m * 4)
    # Keep direct ``Config(...)`` callers on the historical test-safe contract;
    # production configuration is bumped to v4 by ``load_config`` below.
    policy_version: int = 3
    uncertain_second_pass_limit: int = 5  # EDITOR_UNCERTAIN_SECOND_PASS_LIMIT
    # Marco fixo de admissão do V2 em produção. Ausente/inválido mantém a fila
    # fechada para evitar que o backlog histórico seja processado por acidente.
    v2_admission_after: datetime | None = None  # EDITOR_V2_ADMISSION_AFTER
    # Explicit historical backfill allowlist. It bypasses only the date cutoff;
    # lifecycle, cooldown, and scheduler gates still apply.
    v2_admission_allowlist: tuple[int, ...] = ()  # EDITOR_V2_ADMISSION_ALLOWLIST
    v2_historical_cohort_file: Path | None = None  # EDITOR_V2_HISTORICAL_COHORT_FILE
    # Bounded V2 cycle limits. The cycle is opt-in through ``v2-cycle`` and
    # persists its own checkpoint under ``work/v2-cycle``.
    v2_cycle_ready_target: int = 5
    v2_cycle_new_batch_size: int = 5
    v2_cycle_max_unique_posts: int = 25
    v2_cycle_max_lock_reselections: int = 100
    v2_cycle_max_total_attempts: int = 50
    v2_cycle_max_attempts_per_post: int = 2
    v2_cycle_max_stagnant_rounds: int = 3
    v2_cycle_max_drain_rounds: int = 3
    v2_cycle_max_duration_seconds: float = 3600.0
    # Direct Config() callers preserve the historical strict contract; the
    # production loader explicitly defaults to the site's credit-only policy.
    media_source_policy: str = "strict"
    cards_selection_timeout_seconds: float = 150.0
    # Explicit for direct API clients; the site CLI enables it by default.
    v1_original_cover_only: bool = False

    def __repr__(self) -> str:
        return (
            "Config("
            f"content_source={self.content_source!r}, "
            f"wordpress_url={self.wordpress_url!r}, "
            f"wordpress_api_base={self.wordpress_api_base!r}, "
            f"app_user={self.app_user!r}, dry_run={self.dry_run!r}, "
            f"batch_limit={self.batch_limit!r}, http_timeout={self.http_timeout!r}, "
            f"cards_selection_timeout_seconds={self.cards_selection_timeout_seconds!r}, "
            f"media_operation_timeout_seconds={self.media_operation_timeout_seconds!r}, "
            f"lock_ttl={self.lock_ttl!r}, "
            f"min_relevance_confidence={self.min_relevance_confidence!r}, "
            f"min_skip_confidence={self.min_skip_confidence!r}, "
            f"site_topics={len(self.site_topics)} tópicos, "
            f"publish_enabled={self.publish_enabled!r}, "
            f"publish_limit={self.publish_limit!r}, "
            f"vision_enabled={self.vision_enabled!r}, vision_detail={self.vision_detail!r}, "
            f"vision_mode={self.vision_mode!r}, vision_model={self.vision_model!r}, "
            f"editorial_provider={self.editorial_provider!r}, "
            f"media_source_policy={self.media_source_policy!r}, "
            f"v2_admission_after={self.v2_admission_after!r})"
        )


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    value = _env(name)
    if not value:
        return default
    if value.lower() in {"1", "true", "yes", "on"}:
        return True
    if value.lower() in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean")


def _int(name: str, default: int, minimum: int, maximum: int) -> int:
    value = _env(name)
    try:
        parsed = int(value) if value else default
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if not minimum <= parsed <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return parsed


def _float(name: str, default: float, minimum: float, maximum: float) -> float:
    value = _env(name)
    try:
        parsed = float(value) if value else default
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not minimum <= parsed <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return parsed


def _validate_url(name: str, value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError(f"{name} must be an absolute HTTP(S) URL")
    return value.rstrip("/")


def _choice(name: str, default: str, choices: set[str]) -> str:
    value = _env(name, default).lower()
    if value not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(sorted(choices))}")
    return value


def _datetime_or_none(name: str) -> datetime | None:
    """Parse a fixed ISO-8601 cutoff; invalid/missing values fail closed."""
    value = _env(name)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _preco(name: str) -> float:
    """Preco em USD por 1M tokens; ``0.0`` quando nao configurado ou invalido.

    Diferente do resto da config, um valor invalido AQUI nao derruba a execucao:
    precificacao e contabilidade, nao pre-requisito do pipeline. O consumidor
    (``cost_guard``) trata ``0.0`` como "sem preco" e marca o total como parcial
    em vez de inventar um numero.
    """
    try:
        return max(0.0, _float(name, 0.0, 0.0, 10_000.0))
    except ConfigError:
        return 0.0


def editorial_price_per_1m() -> tuple[float, float]:
    """``(input, output)`` em USD por 1M tokens do provider EDITORIAL direto.

    Preco por provider/modelo no ``.env`` — nunca escondido no codigo, porque
    trocar de modelo (ou o provedor mudar a tabela) invalidaria a constante.
    """
    return (
        _preco("EDITORIAL_INPUT_COST_PER_1M_USD"),
        _preco("EDITORIAL_OUTPUT_COST_PER_1M_USD"),
    )


def editorial_vision_price_per_1m() -> tuple[float, float]:
    """``(input, output)`` em USD por 1M tokens da VISAO direta."""
    return (
        _preco("EDITOR_VISION_INPUT_COST_PER_1M_USD"),
        _preco("EDITOR_VISION_OUTPUT_COST_PER_1M_USD"),
    )


def _carregar_env_do_projeto() -> None:
    """Carrega o .env do repositório, sem sobrescrever o ambiente existente.

    Sem isso, qualquer execução FORA dos scripts de cron (que fazem
    `set -a; . .env`) caía no default hardcoded do ambiente de
    desenvolvimento (`wordpress.dvl.to:8080`) — e o pipeline estourava com
    timeout enquanto o curl no prod respondia em 0,2s. Variáveis já definidas
    no ambiente têm precedência (o cron manda).
    """
    for base in (Path(__file__).resolve().parents[2], Path.cwd()):
        caminho = base / ".env"
        if not caminho.is_file():
            continue
        # NUNCA carregar em teste: os testes definem o próprio ambiente e o .env
        # de produção tem EDITOR_DRY_RUN=false (write mode) — um teste poderia
        # escrever no site real.
        import sys

        if (
            os.environ.get("UNICORNIO_TESTING")
            or os.environ.get("PYTEST_CURRENT_TEST")
            or "unittest" in " ".join(sys.argv).lower()
        ):
            return
        try:
            for linha in caminho.read_text(encoding="utf-8").splitlines():
                linha = linha.strip()
                if not linha or linha.startswith("#") or "=" not in linha:
                    continue
                chave, _, valor = linha.partition("=")
                chave = chave.strip()
                if chave and chave not in os.environ:
                    os.environ[chave] = valor.strip().strip('"').strip("'")
        except OSError:
            pass
        return


def load_config() -> Config:
    content_source = _env("CONTENT_SOURCE", "mock").lower()
    historical_cohort_file = _env("EDITOR_V2_HISTORICAL_COHORT_FILE")
    if content_source not in {"mock", "wordpress"}:
        raise ConfigError("CONTENT_SOURCE must be mock or wordpress")

    wordpress_url = _validate_url(
        "WORDPRESS_URL", _env("WORDPRESS_URL", "http://wordpress.dvl.to:8080")
    )
    api_base = _env("WORDPRESS_API_BASE", "/wp-json/wp/v2")
    if not api_base.startswith("/") or "?" in api_base or "#" in api_base:
        raise ConfigError("WORDPRESS_API_BASE must be a safe path")
    api_base = "/" + api_base.strip("/")

    dry_run = _bool("EDITOR_DRY_RUN", True)
    app_user = _env("WORDPRESS_APP_USER")
    app_password = _env("WORDPRESS_APP_PASSWORD")
    if not dry_run and (not app_user or not app_password):
        raise ConfigError("write mode requires WORDPRESS_APP_USER and WORDPRESS_APP_PASSWORD")

    vision_provider = _choice("EDITOR_VISION_PROVIDER", "auto", {"auto", "openai", "hermes"})
    editorial_provider = _choice("EDITORIAL_PROVIDER", "auto", {"auto", "openai", "hermes"})
    legacy_vision_key = _env("EDITOR_VISION_API_KEY") or _env("OPENAI_API_KEY")
    legacy_vision_base = _validate_url(
        "EDITOR_VISION_BASE_URL", _env("EDITOR_VISION_BASE_URL", "https://api.openai.com/v1")
    )
    legacy_vision_model = _env("EDITOR_VISION_MODEL", "gpt-4o-mini")
    hermes_vision_key = _env("HERMES_VISION_API_KEY") or _env("HERMES_API_KEY")
    hermes_vision_base = (
        _validate_url("HERMES_VISION_BASE_URL", _env("HERMES_VISION_BASE_URL"))
        if _env("HERMES_VISION_BASE_URL")
        else ""
    )
    hermes_vision_model = _env("HERMES_VISION_MODEL")
    if vision_provider == "hermes" and hermes_vision_base and not hermes_vision_key:
        raise ConfigError(
            "HERMES_VISION_BASE_URL requires HERMES_VISION_API_KEY "
            "(or HERMES_API_KEY)"
        )
    use_openai_vision = vision_provider == "openai" or (
        vision_provider == "auto" and bool(legacy_vision_key)
    )
    use_hermes_vision = not use_openai_vision
    use_hermes_http_vision = bool(use_hermes_vision and hermes_vision_base)
    if use_hermes_http_vision and not hermes_vision_key:
        raise ConfigError(
            "HERMES_VISION_BASE_URL requires HERMES_VISION_API_KEY "
            "(or HERMES_API_KEY)"
    )
    effective_vision_provider = "openai" if use_openai_vision else "hermes"
    effective_vision_key = legacy_vision_key if use_openai_vision else (hermes_vision_key or "hermes")
    effective_vision_base = (
        legacy_vision_base
        if use_openai_vision
        else (hermes_vision_base if use_hermes_http_vision else "hermes://cli")
    )
    effective_vision_model = hermes_vision_model if use_hermes_vision else legacy_vision_model

    return Config(
        content_source=content_source,
        wordpress_url=wordpress_url,
        wordpress_api_base=api_base,
        app_user=app_user,
        app_password=app_password,
        dry_run=dry_run,
        batch_limit=_int("EDITOR_BATCH_LIMIT", 5, 1, 10),
        http_timeout=_float("EDITOR_HTTP_TIMEOUT", 15.0, 1.0, 120.0),
        cards_selection_timeout_seconds=_float(
            "EDITOR_CARDS_SELECTION_TIMEOUT_SECONDS", 150.0, 1.0, 175.0
        ),
        media_operation_timeout_seconds=_float(
            "EDITOR_MEDIA_OPERATION_TIMEOUT_SECONDS", 180.0, 0.0, 3600.0
        ),
        lock_ttl=_int("EDITOR_LOCK_TTL", 900, 30, 86400),
        min_relevance_confidence=_float(
            "EDITOR_MIN_RELEVANCE_CONFIDENCE", 0.80, 0.0, 1.0
        ),
        min_skip_confidence=_float("EDITOR_MIN_SKIP_CONFIDENCE", 0.90, 0.0, 1.0),
        site_topics=_topics("SITE_TOPICS"),
        publish_enabled=_bool("PUBLISH_ENABLED", False),
        publish_limit=_int("PUBLISH_LIMIT", 5, 0, 100),
        vision_enabled=_bool("EDITOR_VISION_ENABLED", True),
        vision_api_key=effective_vision_key,
        vision_base_url=effective_vision_base,
        vision_model=effective_vision_model,
        vision_timeout=_float("EDITOR_VISION_TIMEOUT", 120.0, 1.0, 900.0),
        vision_batch_timeout_seconds=_float(
            "EDITOR_VISION_BATCH_TIMEOUT_SECONDS", 600.0, 1.0, 3600.0
        ),
        vision_provider=effective_vision_provider,
        hermes_vision_api_key=hermes_vision_key,
        hermes_vision_base_url=hermes_vision_base,
        hermes_vision_model=hermes_vision_model,
        vision_detail=_env("EDITOR_VISION_DETAIL", "low"),
        vision_mode=_choice("EDITOR_VISION_MODE", "ambiguous", {"always", "ambiguous"}),
        vision_max_low=_int("EDITOR_VISION_MAX_LOW", 12, 0, 20),
        visual_comparison_max_calls=_int("EDITOR_VISUAL_COMPARISON_MAX_CALLS", 42, 0, 42),
        visual_comparison_min_confidence=_float("EDITOR_VISUAL_COMPARISON_MIN_CONFIDENCE", 0.85, 0.0, 1.0),
        # An ambient OpenAI key is intentionally ignored by an explicit
        # Hermes editorial provider; it must never become a hidden fallback.
        editorial_api_key=_env("EDITORIAL_API_KEY") or (
            _env("OPENAI_API_KEY") if editorial_provider != "hermes" else ""
        ),
        editorial_base_url=_validate_url(
            "EDITORIAL_BASE_URL", _env("EDITORIAL_BASE_URL", "https://api.openai.com/v1")
        ),
        editorial_model=_env("EDITORIAL_MODEL", "gpt-4o-mini"),
        editorial_provider=editorial_provider,
        hermes_command=_env("HERMES_COMMAND", "hermes"),
        hermes_model=_env("HERMES_MODEL"),
        hermes_timeout=_float("HERMES_TIMEOUT", 90.0, 1.0, 600.0),
        max_posts_per_run=_int("EDITOR_MAX_POSTS_PER_RUN", 5, 1, 10),
        target_ready_per_run=_int("EDITOR_TARGET_READY_PER_RUN", 5, 1, 10),
        max_posts_touched_per_run=_int("EDITOR_MAX_POSTS_TOUCHED_PER_RUN", Config.max_posts_touched_per_run, 0, 20),
        session_window_minutes=_int("EDITOR_SESSION_WINDOW_MINUTES", 90, 5, 1440),
        auto_score_margin=_int("EDITOR_AUTO_SCORE_MARGIN", 2, 0, 20),
        session_context_bytes_budget=_int(
            "EDITOR_SESSION_CONTEXT_BYTES_BUDGET", 600_000, 0, 100_000_000
        ),
        max_source_retries=_int("EDITOR_MAX_SOURCE_RETRIES", 2, 0, 5),
        remote_url_policy=_choice("EDITOR_REMOTE_URL_POLICY", "audit", {"off", "audit", "enforce"}),
        internal_links_enabled=_bool("EDITOR_INTERNAL_LINKS_ENABLED", True),
        max_rework_attempts=_int("EDITOR_MAX_REWORK_ATTEMPTS", 3, 1, 10),
        max_media_search_attempts=_int("EDITOR_MAX_MEDIA_SEARCH_ATTEMPTS", 2, 1, 10),
        max_media_no_progress_attempts=_int("EDITOR_MAX_MEDIA_NO_PROGRESS_ATTEMPTS", 2, 1, 10),
        max_partial_no_progress_attempts=_int("EDITOR_MAX_PARTIAL_NO_PROGRESS_ATTEMPTS", 2, 1, 10),
        rework_cooldown_minutes=_int("EDITOR_REWORK_COOLDOWN_MINUTES", 30, 1, 1440),
        policy_version=_int("EDITOR_POLICY_VERSION", 4, 1, 100),
        uncertain_second_pass_limit=_int("EDITOR_UNCERTAIN_SECOND_PASS_LIMIT", 5, 0, 5),
        v2_admission_after=_datetime_or_none("EDITOR_V2_ADMISSION_AFTER"),
        v2_admission_allowlist=_post_id_allowlist("EDITOR_V2_ADMISSION_ALLOWLIST"),
        v2_historical_cohort_file=Path(historical_cohort_file) if historical_cohort_file else None,
        v2_cycle_ready_target=_int("EDITOR_V2_CYCLE_READY_TARGET", 5, 1, 1000),
        v2_cycle_new_batch_size=_int("EDITOR_V2_CYCLE_NEW_BATCH_SIZE", 5, 1, 100),
        v2_cycle_max_unique_posts=_int("EDITOR_V2_CYCLE_MAX_UNIQUE_POSTS", 25, 1, 10000),
        v2_cycle_max_lock_reselections=_int("EDITOR_V2_CYCLE_MAX_LOCK_RESELECTIONS", 100, 1, 100000),
        v2_cycle_max_total_attempts=_int("EDITOR_V2_CYCLE_MAX_TOTAL_ATTEMPTS", 50, 1, 100000),
        v2_cycle_max_attempts_per_post=_int("EDITOR_V2_CYCLE_MAX_ATTEMPTS_PER_POST", 2, 1, 100),
        v2_cycle_max_stagnant_rounds=_int("EDITOR_V2_CYCLE_MAX_STAGNANT_ROUNDS", 3, 1, 100),
        v2_cycle_max_drain_rounds=_int("EDITOR_V2_CYCLE_MAX_DRAIN_ROUNDS", 3, 1, 100),
        v2_cycle_max_duration_seconds=_float("EDITOR_V2_CYCLE_MAX_DURATION_SECONDS", 3600.0, 1.0, 86400.0),
        v1_original_cover_only=_bool("EDITOR_V1_ORIGINAL_COVER_ONLY", True),
        media_source_policy=_choice("MEDIA_SOURCE_POLICY", "credit_only", {"strict", "credit_only"}),
    )


def _topics(name: str) -> tuple[str, ...]:
    """Comma-separated editorial topics; empty when unset (gate off)."""
    return tuple(
        topic.strip()
        for topic in _env(name).split(",")
        if topic.strip()
    )


def _post_id_allowlist(name: str) -> tuple[int, ...]:
    """Parse a comma-separated historical post allowlist."""
    values: list[int] = []
    for raw in _env(name).split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            post_id = int(raw)
        except ValueError as exc:
            raise ConfigError(f"{name} must contain only integer post IDs") from exc
        if post_id < 1:
            raise ConfigError(f"{name} must contain positive post IDs")
        if post_id not in values:
            values.append(post_id)
    return tuple(values)
