from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .generation_runtime import GenerationConfig

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def normalize_database_url(url: str) -> str:
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    return url


def _extraction_bool(name: str) -> bool:
    value = os.getenv(name, "false").strip().lower()
    if value not in {"1", "true", "yes", "0", "false", "no"}:
        raise ValueError(f"{name} must be true or false.")
    return value in {"1", "true", "yes"}


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    seed_snapshot_path: Path
    admin_token: str | None
    cors_origins: tuple[str, ...]
    quality_evaluation_path: Path = BACKEND_ROOT / "data" / "quality_evaluation.json"
    automation_token: str | None = None
    automation_cycle_lease_seconds: int = 900
    environment: str = "development"
    data_mode: Literal["demo", "live"] = "demo"
    jwt_secret: str | None = None
    access_token_minutes: int = 480
    fetch_allowed_hosts: tuple[str, ...] = ()
    fetch_dns_mode: Literal["system", "https-google"] = "system"
    fetch_max_bytes: int = 2_000_000
    fetch_retry_base_minutes: int = 15
    fetch_retry_max_minutes: int = 360
    fetch_lease_minutes: int = 5
    extraction_api_url: str | None = None
    extraction_api_key: str | None = None
    extraction_model: str | None = None
    extraction_response_timeout_seconds: int = 180
    extraction_document_timeout_seconds: int = 600
    extraction_reasoning_effort: str | None = None
    extraction_max_completion_tokens: int | None = None
    extraction_require_json_schema: bool = False
    extraction_require_usage: bool = False
    extraction_contract_state_path: Path | None = None
    extraction_generation: GenerationConfig | None = field(default=None, repr=False)
    extraction_source_ids: tuple[str, ...] = ()
    decision_interpretation_enabled: bool = False
    decision_interpretation_api_url: str | None = None
    decision_interpretation_api_key: str | None = field(default=None, repr=False)
    decision_interpretation_model: str | None = None
    decision_interpretation_budget_id: str | None = None
    decision_interpretation_max_calls: int = 0
    decision_interpretation_user_ids: tuple[str, ...] = ()
    auto_extraction_max_snapshots_per_cycle: int = 0
    auto_extraction_max_snapshots_per_day: int = 10
    auto_extraction_review_backlog_limit: int = 100
    auto_extraction_max_candidates_per_snapshot: int = 5
    auto_extraction_retry_minutes: int = 360
    auto_approve_grounded_relations: bool = False
    # Approve an official, verbatim-grounded release of an unknown model and add it to the catalog.
    auto_create_new_models: bool = True
    relation_backfill_batch_id: str | None = None
    relation_backfill_max_snapshots: int = 0
    retrieval_mode: Literal["lexical", "hybrid"] = "lexical"
    rag_hybrid_enabled: bool = False
    rag_generation_enabled: bool = False
    decision_model_led: bool = False
    answer_generation: GenerationConfig | None = field(default=None, repr=False)
    interpretation_generation: GenerationConfig | None = field(default=None, repr=False)
    embedding_provider: Literal["none", "cloudflare"] = "none"
    embedding_model: str = "@cf/baai/bge-m3"
    embedding_version: str = "cloudflare-managed:@cf/baai/bge-m3:2026-08-31-baseline"
    embedding_dimension: int = 1024
    embedding_daily_neuron_budget: float = 1000
    embedding_neurons_per_million_tokens: float = 1075
    embedding_daily_api_call_budget: int = 1000
    cloudflare_account_id: str | None = None
    cloudflare_api_token: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_starttls: bool = True
    email_provider: Literal["smtp", "resend"] = "smtp"
    email_api_key: str | None = None
    email_api_url: str = "https://api.resend.com/emails"
    email_max_attempts: int = 5
    email_retry_base_seconds: int = 300
    email_lease_seconds: int = 120
    digest_timezone: str = "Asia/Shanghai"
    worker_id: str = "scheduler"
    worker_heartbeat_seconds: int = 30
    worker_stale_seconds: int = 180
    build_commit: str = "local"
    built_at: str | None = None

    @property
    def extraction_all_automatic_sources(self) -> bool:
        """AI_RADAR_EXTRACTION_SOURCE_IDS=* covers every automatically collected source."""
        return self.extraction_source_ids == ("*",)

    def __post_init__(self) -> None:
        if "*" in self.extraction_source_ids and self.extraction_source_ids != ("*",):
            raise ValueError(
                "AI_RADAR_EXTRACTION_SOURCE_IDS must be either * or a list of source ids."
            )
        if self.extraction_generation and (
            not self.extraction_source_ids
            or self.extraction_generation.user_ids != ("automation",)
            or self.extraction_generation.billable_input_tokens is None
            or self.extraction_generation.billable_output_tokens is None
        ):
            raise ValueError(
                "Budgeted extraction requires named sources and both billable token limits."
            )
        if self.rag_generation_enabled and self.answer_generation is None:
            raise ValueError(
                "Answer generation requires explicit provider, tariffs and bounded budget configuration."
            )
        if self.decision_model_led and not self.rag_generation_enabled:
            raise ValueError(
                "AI_RADAR_DECISION_MODEL_LED requires AI_RADAR_RAG_GENERATION_ENABLED and its budget."
            )
        if self.decision_interpretation_enabled and self.interpretation_generation is None:
            if not all(
                (
                    self.decision_interpretation_api_url,
                    self.decision_interpretation_api_key,
                    self.decision_interpretation_model,
                    self.decision_interpretation_budget_id,
                    self.decision_interpretation_user_ids,
                )
            ):
                raise ValueError(
                    "Task interpretation requires an explicit connection, budget and authorized accounts."
                )
            if not 1 <= self.decision_interpretation_max_calls <= 100:
                raise ValueError("Task interpretation requires a non-renewing 1..100 call budget.")
            if not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", self.decision_interpretation_budget_id or ""
            ):
                raise ValueError("Invalid task interpretation budget identifier.")
        if self.fetch_dns_mode not in {"system", "https-google"}:
            raise ValueError("AI_RADAR_FETCH_DNS_MODE must be system or https-google.")
        if self.automation_token is not None and len(self.automation_token) < 32:
            raise ValueError("AI_RADAR_AUTOMATION_TOKEN must contain at least 32 characters.")
        if not 60 <= self.automation_cycle_lease_seconds <= 3600:
            raise ValueError("AI_RADAR_AUTOMATION_CYCLE_LEASE_SECONDS must be between 60 and 3600.")
        if self.fetch_retry_base_minutes < 1:
            raise ValueError("AI_RADAR_FETCH_RETRY_BASE_MINUTES must be at least 1.")
        if self.fetch_retry_max_minutes < self.fetch_retry_base_minutes:
            raise ValueError("AI_RADAR_FETCH_RETRY_MAX_MINUTES must be at least the retry base.")
        if not 1 <= self.fetch_lease_minutes <= 60:
            raise ValueError("AI_RADAR_FETCH_LEASE_MINUTES must be between 1 and 60.")
        if not 0 <= self.auto_extraction_max_snapshots_per_cycle <= 10:
            raise ValueError(
                "AI_RADAR_AUTO_EXTRACTION_MAX_SNAPSHOTS_PER_CYCLE must be between 0 and 10."
            )
        if not 1 <= self.auto_extraction_max_snapshots_per_day <= 100:
            raise ValueError("Daily automatic extraction must allow between 1 and 100 snapshots.")
        if not 1 <= self.auto_extraction_review_backlog_limit <= 5000:
            raise ValueError(
                "Automatic extraction review backlog limit must be between 1 and 5000."
            )
        if not 1 <= self.auto_extraction_max_candidates_per_snapshot <= 20:
            raise ValueError(
                "AI_RADAR_AUTO_EXTRACTION_MAX_CANDIDATES_PER_SNAPSHOT must be between 1 and 20."
            )
        if not 1 <= self.auto_extraction_retry_minutes <= 1440:
            raise ValueError("AI_RADAR_AUTO_EXTRACTION_RETRY_MINUTES must be between 1 and 1440.")
        if not 30 <= self.extraction_response_timeout_seconds <= 300:
            raise ValueError(
                "AI_RADAR_EXTRACTION_RESPONSE_TIMEOUT_SECONDS must be between 30 and 300."
            )
        # A whole document must finish inside one automation-cycle lease, with
        # headroom for collection, digests and the audit write that follow it.
        if not (
            self.extraction_response_timeout_seconds
            <= self.extraction_document_timeout_seconds
            <= self.automation_cycle_lease_seconds - 120
        ):
            raise ValueError(
                "AI_RADAR_EXTRACTION_DOCUMENT_TIMEOUT_SECONDS must cover one response and "
                "stay at least 120 seconds below AI_RADAR_AUTOMATION_CYCLE_LEASE_SECONDS."
            )
        if self.extraction_reasoning_effort not in {None, "low", "medium", "high", "xhigh", "max"}:
            raise ValueError(
                "AI_RADAR_EXTRACTION_REASONING_EFFORT must be low/medium/high/xhigh/max."
            )
        if self.extraction_max_completion_tokens is not None and not (
            256 <= self.extraction_max_completion_tokens <= 32768
        ):
            raise ValueError(
                "AI_RADAR_EXTRACTION_MAX_COMPLETION_TOKENS must be between 256 and 32768."
            )
        if not 0 <= self.relation_backfill_max_snapshots <= 10:
            raise ValueError("AI_RADAR_RELATION_BACKFILL_MAX_SNAPSHOTS must be between 0 and 10.")
        if self.relation_backfill_max_snapshots > 0 and not self.relation_backfill_batch_id:
            raise ValueError(
                "AI_RADAR_RELATION_BACKFILL_BATCH_ID is required when relation backfill is enabled."
            )
        if self.retrieval_mode not in {"lexical", "hybrid"}:
            raise ValueError("AI_RADAR_RETRIEVAL_MODE must be 'lexical' or 'hybrid'.")
        if self.embedding_provider not in {"none", "cloudflare"}:
            raise ValueError("AI_RADAR_EMBEDDING_PROVIDER must be 'none' or 'cloudflare'.")
        if self.embedding_dimension <= 0:
            raise ValueError("AI_RADAR_EMBEDDING_DIMENSION must be positive.")
        if self.embedding_daily_neuron_budget <= 0:
            raise ValueError("AI_RADAR_EMBEDDING_DAILY_NEURON_BUDGET must be positive.")
        if self.embedding_neurons_per_million_tokens <= 0:
            raise ValueError("AI_RADAR_EMBEDDING_NEURONS_PER_MILLION_TOKENS must be positive.")
        if self.embedding_daily_api_call_budget <= 0:
            raise ValueError("AI_RADAR_EMBEDDING_DAILY_API_CALL_BUDGET must be positive.")
        if not 1 <= self.email_max_attempts <= 20:
            raise ValueError("AI_RADAR_EMAIL_MAX_ATTEMPTS must be between 1 and 20.")
        if self.email_retry_base_seconds < 1:
            raise ValueError("AI_RADAR_EMAIL_RETRY_BASE_SECONDS must be at least 1.")
        if not 30 <= self.email_lease_seconds <= 900:
            raise ValueError("AI_RADAR_EMAIL_LEASE_SECONDS must be between 30 and 900.")
        if self.email_provider not in {"smtp", "resend"}:
            raise ValueError("AI_RADAR_EMAIL_PROVIDER must be 'smtp' or 'resend'.")
        if self.email_provider == "resend" and not self.email_api_url.startswith("https://"):
            raise ValueError("AI_RADAR_EMAIL_API_URL must use HTTPS for the resend provider.")
        if self.worker_heartbeat_seconds < 5:
            raise ValueError("AI_RADAR_WORKER_HEARTBEAT_SECONDS must be at least 5.")
        if self.worker_stale_seconds < self.worker_heartbeat_seconds * 2:
            raise ValueError(
                "AI_RADAR_WORKER_STALE_SECONDS must be at least twice the heartbeat interval."
            )

    @classmethod
    def from_env(cls) -> Settings:
        database_path = BACKEND_ROOT / "data" / "ai_radar.db"
        cors_origins = tuple(
            origin.strip()
            for origin in os.getenv(
                "AI_RADAR_CORS_ORIGINS",
                (
                    "http://localhost:3000,http://localhost:5173,"
                    "http://localhost:4181,http://localhost:4182,"
                    "http://127.0.0.1:8080,http://127.0.0.1:4181,"
                    "http://127.0.0.1:4182"
                ),
            ).split(",")
            if origin.strip()
        )
        data_mode = os.getenv("AI_RADAR_DATA_MODE", "demo")
        if data_mode not in {"demo", "live"}:
            raise ValueError("AI_RADAR_DATA_MODE must be either 'demo' or 'live'.")
        legacy_hybrid_enabled = os.getenv("AI_RADAR_RAG_HYBRID_ENABLED", "false").lower() in {
            "1",
            "true",
            "yes",
        }
        retrieval_mode = os.getenv(
            "AI_RADAR_RETRIEVAL_MODE",
            "hybrid" if legacy_hybrid_enabled else "lexical",
        ).lower()
        if retrieval_mode not in {"lexical", "hybrid"}:
            raise ValueError("AI_RADAR_RETRIEVAL_MODE must be 'lexical' or 'hybrid'.")
        embedding_provider = os.getenv("AI_RADAR_EMBEDDING_PROVIDER", "none").lower()
        if embedding_provider not in {"none", "cloudflare"}:
            raise ValueError("AI_RADAR_EMBEDDING_PROVIDER must be 'none' or 'cloudflare'.")
        return cls(
            database_url=normalize_database_url(
                os.getenv(
                    "AI_RADAR_DATABASE_URL",
                    f"sqlite:///{database_path.as_posix()}",
                )
            ),
            seed_snapshot_path=Path(
                os.getenv(
                    "AI_RADAR_SEED_SNAPSHOT",
                    str(BACKEND_ROOT / "data" / "demo_snapshot.json"),
                )
            ),
            quality_evaluation_path=Path(
                os.getenv(
                    "AI_RADAR_QUALITY_EVALUATION_PATH",
                    str(BACKEND_ROOT / "data" / "quality_evaluation.json"),
                )
            ),
            admin_token=os.getenv("AI_RADAR_ADMIN_TOKEN") or None,
            cors_origins=cors_origins,
            automation_token=os.getenv("AI_RADAR_AUTOMATION_TOKEN") or None,
            automation_cycle_lease_seconds=int(
                os.getenv("AI_RADAR_AUTOMATION_CYCLE_LEASE_SECONDS", "900")
            ),
            environment=os.getenv("AI_RADAR_ENVIRONMENT", "development"),
            data_mode=data_mode,
            jwt_secret=os.getenv("AI_RADAR_JWT_SECRET") or None,
            access_token_minutes=int(os.getenv("AI_RADAR_ACCESS_TOKEN_MINUTES", "480")),
            fetch_allowed_hosts=tuple(
                host.strip().lower()
                for host in os.getenv("AI_RADAR_FETCH_ALLOWED_HOSTS", "").split(",")
                if host.strip()
            ),
            fetch_max_bytes=int(os.getenv("AI_RADAR_FETCH_MAX_BYTES", "2000000")),
            fetch_dns_mode=os.getenv("AI_RADAR_FETCH_DNS_MODE", "system"),
            fetch_retry_base_minutes=int(os.getenv("AI_RADAR_FETCH_RETRY_BASE_MINUTES", "15")),
            fetch_retry_max_minutes=int(os.getenv("AI_RADAR_FETCH_RETRY_MAX_MINUTES", "360")),
            fetch_lease_minutes=int(os.getenv("AI_RADAR_FETCH_LEASE_MINUTES", "5")),
            extraction_api_url=os.getenv("AI_RADAR_EXTRACTION_API_URL") or None,
            decision_interpretation_enabled=_extraction_bool(
                "AI_RADAR_DECISION_INTERPRETATION_ENABLED"
            ),
            decision_interpretation_api_url=os.getenv("AI_RADAR_DECISION_INTERPRETATION_API_URL")
            or None,
            decision_interpretation_api_key=os.getenv("AI_RADAR_DECISION_INTERPRETATION_API_KEY")
            or None,
            decision_interpretation_model=os.getenv("AI_RADAR_DECISION_INTERPRETATION_MODEL")
            or None,
            decision_interpretation_budget_id=os.getenv(
                "AI_RADAR_DECISION_INTERPRETATION_BUDGET_ID"
            )
            or None,
            decision_interpretation_max_calls=int(
                os.getenv("AI_RADAR_DECISION_INTERPRETATION_MAX_CALLS", "0")
            ),
            decision_interpretation_user_ids=tuple(
                value.strip()
                for value in os.getenv("AI_RADAR_DECISION_INTERPRETATION_USER_IDS", "").split(",")
                if value.strip()
            ),
            extraction_api_key=os.getenv("AI_RADAR_EXTRACTION_API_KEY") or None,
            extraction_model=os.getenv("AI_RADAR_EXTRACTION_MODEL") or None,
            extraction_response_timeout_seconds=int(
                os.getenv("AI_RADAR_EXTRACTION_RESPONSE_TIMEOUT_SECONDS", "180")
            ),
            extraction_document_timeout_seconds=int(
                os.getenv("AI_RADAR_EXTRACTION_DOCUMENT_TIMEOUT_SECONDS", "600")
            ),
            extraction_reasoning_effort=os.getenv("AI_RADAR_EXTRACTION_REASONING_EFFORT") or None,
            extraction_max_completion_tokens=(
                int(os.environ["AI_RADAR_EXTRACTION_MAX_COMPLETION_TOKENS"])
                if os.getenv("AI_RADAR_EXTRACTION_MAX_COMPLETION_TOKENS")
                else None
            ),
            extraction_require_json_schema=_extraction_bool(
                "AI_RADAR_EXTRACTION_REQUIRE_JSON_SCHEMA"
            ),
            extraction_require_usage=_extraction_bool("AI_RADAR_EXTRACTION_REQUIRE_USAGE"),
            extraction_contract_state_path=Path(
                os.getenv(
                    "AI_RADAR_EXTRACTION_CONTRACT_STATE_PATH",
                    str(BACKEND_ROOT / "data/extraction_contract_state.json"),
                )
            ),
            extraction_generation=(
                GenerationConfig.from_env(
                    "AI_RADAR_EXTRACTION_BUDGET_", service_subject="automation"
                )
                if _extraction_bool("AI_RADAR_EXTRACTION_BUDGET_ENABLED")
                else None
            ),
            extraction_source_ids=tuple(
                item.strip()
                for item in os.getenv("AI_RADAR_EXTRACTION_SOURCE_IDS", "").split(",")
                if item.strip()
            ),
            auto_extraction_max_snapshots_per_cycle=int(
                os.getenv("AI_RADAR_AUTO_EXTRACTION_MAX_SNAPSHOTS_PER_CYCLE", "0")
            ),
            auto_extraction_max_snapshots_per_day=int(
                os.getenv("AI_RADAR_AUTO_EXTRACTION_MAX_SNAPSHOTS_PER_DAY", "10")
            ),
            auto_extraction_review_backlog_limit=int(
                os.getenv("AI_RADAR_AUTO_EXTRACTION_REVIEW_BACKLOG_LIMIT", "100")
            ),
            auto_extraction_max_candidates_per_snapshot=int(
                os.getenv("AI_RADAR_AUTO_EXTRACTION_MAX_CANDIDATES_PER_SNAPSHOT", "5")
            ),
            auto_extraction_retry_minutes=int(
                os.getenv("AI_RADAR_AUTO_EXTRACTION_RETRY_MINUTES", "360")
            ),
            auto_approve_grounded_relations=os.getenv(
                "AI_RADAR_AUTO_APPROVE_GROUNDED_RELATIONS", "false"
            ).lower()
            in {"1", "true", "yes"},
            auto_create_new_models=os.getenv("AI_RADAR_AUTO_CREATE_NEW_MODELS", "true").lower()
            in {"1", "true", "yes"},
            relation_backfill_batch_id=(os.getenv("AI_RADAR_RELATION_BACKFILL_BATCH_ID") or None),
            relation_backfill_max_snapshots=int(
                os.getenv("AI_RADAR_RELATION_BACKFILL_MAX_SNAPSHOTS", "0")
            ),
            retrieval_mode=retrieval_mode,
            rag_hybrid_enabled=legacy_hybrid_enabled,
            rag_generation_enabled=os.getenv("AI_RADAR_RAG_GENERATION_ENABLED", "false").lower()
            in {"1", "true", "yes"},
            decision_model_led=_extraction_bool("AI_RADAR_DECISION_MODEL_LED"),
            answer_generation=(
                GenerationConfig.from_env()
                if _extraction_bool("AI_RADAR_RAG_GENERATION_ENABLED")
                else None
            ),
            interpretation_generation=(
                GenerationConfig.from_env()
                if _extraction_bool("AI_RADAR_DECISION_INTERPRETATION_ENABLED")
                and _extraction_bool("AI_RADAR_INTERPRETATION_SHARED_ANSWER_BUDGET")
                else None
            ),
            embedding_provider=embedding_provider,
            embedding_model=os.getenv("AI_RADAR_EMBEDDING_MODEL", "@cf/baai/bge-m3"),
            embedding_version=os.getenv(
                "AI_RADAR_EMBEDDING_VERSION",
                "cloudflare-managed:@cf/baai/bge-m3:2026-08-31-baseline",
            ),
            embedding_dimension=int(os.getenv("AI_RADAR_EMBEDDING_DIMENSION", "1024")),
            embedding_daily_neuron_budget=float(
                os.getenv("AI_RADAR_EMBEDDING_DAILY_NEURON_BUDGET", "1000")
            ),
            embedding_neurons_per_million_tokens=float(
                os.getenv("AI_RADAR_EMBEDDING_NEURONS_PER_MILLION_TOKENS", "1075")
            ),
            embedding_daily_api_call_budget=int(
                os.getenv("AI_RADAR_EMBEDDING_DAILY_API_CALL_BUDGET", "1000")
            ),
            cloudflare_account_id=os.getenv("CLOUDFLARE_ACCOUNT_ID") or None,
            cloudflare_api_token=os.getenv("CLOUDFLARE_API_TOKEN") or None,
            smtp_host=os.getenv("AI_RADAR_SMTP_HOST") or None,
            smtp_port=int(os.getenv("AI_RADAR_SMTP_PORT", "587")),
            smtp_username=os.getenv("AI_RADAR_SMTP_USERNAME") or None,
            smtp_password=os.getenv("AI_RADAR_SMTP_PASSWORD") or None,
            smtp_from=os.getenv("AI_RADAR_SMTP_FROM") or None,
            smtp_starttls=os.getenv("AI_RADAR_SMTP_STARTTLS", "true").lower()
            in {"1", "true", "yes"},
            email_provider=os.getenv("AI_RADAR_EMAIL_PROVIDER", "smtp").lower(),
            email_api_key=os.getenv("AI_RADAR_EMAIL_API_KEY") or None,
            email_api_url=os.getenv("AI_RADAR_EMAIL_API_URL", "https://api.resend.com/emails"),
            email_max_attempts=int(os.getenv("AI_RADAR_EMAIL_MAX_ATTEMPTS", "5")),
            email_retry_base_seconds=int(os.getenv("AI_RADAR_EMAIL_RETRY_BASE_SECONDS", "300")),
            email_lease_seconds=int(os.getenv("AI_RADAR_EMAIL_LEASE_SECONDS", "120")),
            digest_timezone=os.getenv("AI_RADAR_DIGEST_TIMEZONE", "Asia/Shanghai"),
            worker_id=os.getenv("AI_RADAR_WORKER_ID", "scheduler").strip() or "scheduler",
            worker_heartbeat_seconds=int(os.getenv("AI_RADAR_WORKER_HEARTBEAT_SECONDS", "30")),
            worker_stale_seconds=int(os.getenv("AI_RADAR_WORKER_STALE_SECONDS", "180")),
            build_commit=(
                (
                    os.getenv("AI_RADAR_BUILD_COMMIT") or os.getenv("RENDER_GIT_COMMIT") or "local"
                ).strip()
                or "local"
            ),
            built_at=os.getenv("AI_RADAR_BUILT_AT") or None,
        )
