from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)


class Base(DeclarativeBase):
    pass


class EntryRequestRecord(Base):
    __tablename__ = "entry_requests"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewer_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Automatic handling: None until tried, then candidates / no-evidence / failed /
    # skipped. Staff decisions above stay authoritative.
    auto_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    auto_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    auto_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    auto_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    candidate_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Verification requests: the claim split into parts, each judged on its own.
    verification_parts_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str | None] = mapped_column(String(32))
    origin: Mapped[str | None] = mapped_column(String(32))
    original_json: Mapped[str | None] = mapped_column(Text)
    target_id: Mapped[str | None] = mapped_column(String(128))
    conclusion: Mapped[str | None] = mapped_column(String(64))
    context_json: Mapped[str | None] = mapped_column(Text)
    active_key: Mapped[str | None] = mapped_column(String(255), unique=True, index=True)

    def remember(self, kind, origin, **context):
        import json

        self.kind, self.origin = kind, origin
        self.original_json = json.dumps(
            {
                "name": self.name,
                "entityType": self.entity_type,
                "sourceUrl": self.source_url,
                "reason": self.reason,
            }
        )
        self.context_json = json.dumps(context)
        return self


class InventoryRecord(Base):
    __tablename__ = "model_inventory"
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    details: Mapped[str] = mapped_column(Text)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReviewJobRecord(Base):
    __tablename__ = "review_jobs"
    related_claim_id = mapped_column(Text, nullable=True)
    dedup_status = mapped_column(Text, nullable=True)
    __table_args__ = (
        Index(
            "ux_review_jobs_decision_idempotency_key",
            "decision_idempotency_key",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    entity_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    claim_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    claim_json: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_ids_json: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    conflict_ids_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason_category: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    review_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    lifecycle_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="current", index=True
    )
    publication_action: Mapped[str] = mapped_column(
        String(32), nullable=False, default="new", index=True
    )
    target_review_job_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    target_claim_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    superseded_by_claim_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decision_idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # A new model the claim introduces; created as an entity only when approved.
    proposed_entity_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "inferred": a reviewer derived the fact from the source instead of finding it stated.
    approval_basis: Mapped[str] = mapped_column(
        String(16), nullable=False, default="stated", server_default="stated"
    )
    inference_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class PublicationRecordRow(Base):
    __tablename__ = "publication_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_job_id: Mapped[str] = mapped_column(
        ForeignKey("review_jobs.id"),
        nullable=False,
        index=True,
    )
    claim_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    actor: Mapped[str] = mapped_column(String(128), nullable=False)


class KnowledgeEntityRecord(Base):
    __tablename__ = "knowledge_entities"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    slug: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    family_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_entities.id"),
        nullable=True,
        index=True,
    )
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class EntityAliasRecord(Base):
    __tablename__ = "entity_alias"
    __table_args__ = (
        Index("ix_entity_alias_alias_key", "alias_key"),
        Index("ix_entity_alias_alias_type", "alias_type"),
    )

    entity_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_entities.id"),
        primary_key=True,
    )
    alias_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    alias: Mapped[str] = mapped_column(String(255), nullable=False)
    alias_type: Mapped[str] = mapped_column(String(32), nullable=False)


class KnowledgeRelationRecord(Base):
    __tablename__ = "knowledge_relations"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    from_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_entities.id"),
        nullable=False,
        index=True,
    )
    to_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_entities.id"),
        nullable=False,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class KnowledgeTimelineRecord(Base):
    __tablename__ = "knowledge_timeline"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    entity_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_entities.id"),
        nullable=False,
        primary_key=True,
        index=True,
    )
    event_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SourceRecord(Base):
    __tablename__ = "sources"
    purpose = mapped_column(Text, nullable=True)
    disposition = mapped_column(Text, nullable=True)
    disposition_reason = mapped_column(Text, nullable=True)
    disposition_by = mapped_column(Text, nullable=True)
    disposition_at = mapped_column(DateTime(timezone=True), nullable=True)
    replaced_by_source_id = mapped_column(Text, nullable=True)
    revision = mapped_column(Integer, server_default="0", nullable=True)
    __table_args__ = (
        Index("ix_sources_automatic_due", "active", "fetch_enabled", "next_fetch_at"),
        Index("ix_sources_fetch_lease_expires_at", "fetch_lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    url: Mapped[str] = mapped_column(String(2048), nullable=False, unique=True)
    fetch_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    fallback_urls_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    last_successful_fetch_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    publisher: Mapped[str] = mapped_column(String(255), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    fetch_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fetch_interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=240)
    next_fetch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    etag: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(512), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_fetch_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    auto_paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetch_lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    fetch_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_probe_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_probe_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_probe_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_probe_content_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_probe_readable_characters: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DocumentSnapshotRecord(Base):
    __tablename__ = "document_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source_id: Mapped[str] = mapped_column(
        ForeignKey("sources.id"),
        nullable=False,
        index=True,
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    content_text: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    previous_snapshot_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_snapshots.id"),
        nullable=True,
    )


class IngestionRunRecord(Base):
    __tablename__ = "ingestion_runs"
    __table_args__ = (Index("ix_ingestion_runs_started_at", "started_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source_id: Mapped[str] = mapped_column(
        ForeignKey("sources.id"),
        nullable=False,
        index=True,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    change_type: Mapped[str] = mapped_column(String(32), nullable=False)
    snapshot_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_snapshots.id"),
        nullable=True,
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserRecord(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(512), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="viewer")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    session_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    daily_digest_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    digest_hour: Mapped[str] = mapped_column(String(5), nullable=False, default="08:00")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RememberedSessionRecord(Base):
    __tablename__ = "remembered_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RevokedAccessTokenRecord(Base):
    __tablename__ = "revoked_access_tokens"

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class AuditLogRecord(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    target_type: Mapped[str] = mapped_column(String(128), nullable=False)
    target_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    detail_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class FollowRecord(Base):
    __tablename__ = "follows"
    __table_args__ = (UniqueConstraint("user_id", "entity_id", name="uq_follow_user_entity"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    intensity: Mapped[str] = mapped_column(String(32), nullable=False, default="digest")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class NotificationRecord(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    change_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    priority: Mapped[str] = mapped_column(String(32), nullable=False, default="normal")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ResearchActions(Base):
    __tablename__ = "research_actions"
    research_id: Mapped[str] = mapped_column(
        ForeignKey("research_records.id", ondelete="CASCADE"), primary_key=True
    )
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)


class ResearchRecord(Base):
    actions: Mapped[ResearchActions | None] = relationship(
        cascade="all, delete-orphan", lazy="select"
    )
    __tablename__ = "research_records"
    __table_args__ = (
        UniqueConstraint(
            "published_slug",
            name="research_records_published_slug_key",
        ),
        Index(
            "ix_research_records_published_slug",
            "published_slug",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    claim_ids_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    steps_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    citations_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    retrieval_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="lexical")
    answer_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="extractive")
    retrieval_diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    decision_context_json: Mapped[str] = mapped_column(Text, nullable=False, default="null")
    decision_json: Mapped[str] = mapped_column(Text, nullable=False, default="null")
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    published_slug: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ResearchDecisionTraceRecord(Base):
    """Private, optional diagnostics. Never loaded through a research relationship."""

    __tablename__ = "research_decision_traces"

    research_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("research_records.id", ondelete="CASCADE"), primary_key=True
    )
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)


class DecisionValidationRecord(Base):
    __tablename__ = "decision_validations"

    research_id: Mapped[str] = mapped_column(ForeignKey("research_records.id"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    items_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DecisionEvidenceRequestRecord(Base):
    """Private link to a public-object maintenance request; no research text is shared."""

    __tablename__ = "decision_evidence_requests"
    __table_args__ = (
        UniqueConstraint("research_id", "candidate_id", name="uq_decision_evidence_candidate"),
    )
    id: Mapped[str] = mapped_column(ForeignKey("entry_requests.id"), primary_key=True)
    research_id: Mapped[str] = mapped_column(ForeignKey("research_records.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    candidate_id: Mapped[str] = mapped_column(String(128), nullable=False)
    dimensions_json: Mapped[str] = mapped_column(Text, nullable=False)


class RagClaimDocumentRecord(Base):
    __tablename__ = "rag_claim_documents"
    __table_args__ = (
        Index("ix_rag_claim_documents_entity_id", "entity_id"),
        Index("ix_rag_claim_documents_lifecycle_status", "lifecycle_status"),
    )

    claim_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(128), nullable=False)
    claim_json: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False)
    search_text: Mapped[str] = mapped_column(Text, nullable=False)
    lifecycle_status: Mapped[str] = mapped_column(String(32), nullable=False, default="current")
    valid_from: Mapped[str | None] = mapped_column(String(32), nullable=True)
    valid_to: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_published_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RagClaimEmbeddingRecord(Base):
    __tablename__ = "rag_claim_embeddings"
    __table_args__ = (
        UniqueConstraint(
            "claim_id",
            "embedding_provider",
            "embedding_model",
            "embedding_version",
            name="uq_rag_claim_embedding_version",
        ),
        Index(
            "ix_rag_claim_embeddings_model_version",
            "embedding_provider",
            "embedding_model",
            "embedding_version",
        ),
        Index("ix_rag_claim_embeddings_content_hash", "content_hash"),
        CheckConstraint(
            "embedding_dimension > 0",
            name="ck_rag_claim_embeddings_positive_dimension",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    claim_id: Mapped[str] = mapped_column(
        ForeignKey("rag_claim_documents.claim_id", ondelete="CASCADE"),
        nullable=False,
    )
    embedding_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(255), nullable=False)
    embedding_version: Mapped[str] = mapped_column(String(255), nullable=False)
    embedding_dimension: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    vector_json: Mapped[str] = mapped_column(Text, nullable=False)
    embedded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


Index(
    "ix_rag_claim_documents_search_fts",
    text("to_tsvector('simple', search_text)"),
    _table=RagClaimDocumentRecord.__table__,
    postgresql_using="gin",
).ddl_if(dialect="postgresql")


class EmailOutboxRecord(Base):
    __tablename__ = "email_outbox"
    __table_args__ = (
        Index(
            "ix_email_outbox_delivery_due",
            "status",
            "next_attempt_at",
            "created_at",
        ),
        Index("ix_email_outbox_lease_expires_at", "delivery_lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    to_email: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    delivery_key: Mapped[str | None] = mapped_column(
        String(160), nullable=True, unique=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    delivery_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class AutomationRunRecord(Base):
    __tablename__ = "automation_runs"
    __table_args__ = (Index("ix_automation_runs_started_at", "started_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class DecisionInterpretationBudgetRecord(Base):
    __tablename__ = "decision_interpretation_budgets"
    __table_args__ = (
        CheckConstraint(
            "used_calls >= 0 AND used_calls <= limit_calls", name="ck_decision_budget_calls"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    profile_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    limit_calls: Mapped[int] = mapped_column(Integer, nullable=False)
    used_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    known_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unknown_usage_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    active_attempt_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CatalogRevisionRecord(Base):
    __tablename__ = "catalog_revision"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)


class ModelBudgetRecord(Base):
    __tablename__ = "model_budgets"
    __table_args__ = (
        CheckConstraint(
            "charged_units >= 0 AND charged_units <= limit_units", name="ck_model_budget_amount"
        ),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    profile_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    limit_units: Mapped[int] = mapped_column(Integer, nullable=False)
    charged_units: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    used_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    active_attempt_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class ModelCallRecord(Base):
    __tablename__ = "model_calls"
    __table_args__ = (Index("ix_model_calls_account_day", "budget_id", "user_id", "created_at"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    budget_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("model_budgets.id"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    reserved_units: Mapped[int] = mapped_column(Integer, nullable=False)
    charged_units: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    receipt_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkerStatusRecord(Base):
    __tablename__ = "worker_status"

    worker_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    next_cycle_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_cycle_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    last_cycle_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_cycle_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_cycle_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Database:
    def __init__(self, url: str):
        connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
        self.engine = create_engine(
            url,
            connect_args=connect_args,
            future=True,
            pool_pre_ping=not url.startswith("sqlite"),
        )
        self.session_factory = sessionmaker(
            bind=self.engine,
            class_=Session,
            expire_on_commit=False,
        )

    def create_all(self) -> None:
        Base.metadata.create_all(self.engine)
        if self.engine.dialect.name == "sqlite":
            from .catalog_revision import install_revision_triggers

            with self.engine.begin() as connection:
                install_revision_triggers(connection)

    def session(self) -> Session:
        return self.session_factory()

    def dispose(self) -> None:
        self.engine.dispose()


class SourceFetchAttempt(Base):
    __tablename__ = "source_fetch_attempts"
    id = mapped_column(Integer, primary_key=True, nullable=False)
    run_id = mapped_column(Text, ForeignKey("ingestion_runs.id"), nullable=False)
    source_id = mapped_column(Text, nullable=False)
    position = mapped_column(Integer, nullable=False)
    role = mapped_column(Text, nullable=False)
    entry_key = mapped_column(Text, nullable=False)
    sanitized_url = mapped_column(Text, nullable=False)
    http_status = mapped_column(Integer, nullable=True)
    outcome = mapped_column(Text, nullable=False)
    final_host = mapped_column(Text, nullable=True)
    parsed = mapped_column(Boolean, nullable=True)
    adopted = mapped_column(Boolean, nullable=False)
    attempted_at = mapped_column(DateTime(timezone=True), nullable=False)


class SourceDispositionEvent(Base):
    __tablename__ = "source_disposition_events"
    id = mapped_column(Integer, primary_key=True, nullable=False)
    source_id = mapped_column(Text, nullable=False)
    action = mapped_column(Text, nullable=False)
    previous_state_json = mapped_column(Text, nullable=False)
    new_state_json = mapped_column(Text, nullable=False)
    reason = mapped_column(Text, nullable=False)
    replaced_by_source_id = mapped_column(Text, nullable=True)
    actor = mapped_column(Text, nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False)


class ExtractionContinuation(Base):
    __tablename__ = "extraction_continuations"
    id = mapped_column(Integer, primary_key=True, nullable=False)
    snapshot_id = mapped_column(Text, nullable=False)
    snapshot_hash = mapped_column(Text, nullable=False)
    planned_segments = mapped_column(Integer, nullable=False)
    completed_segments = mapped_column(Integer, nullable=False)
    held_candidates_json = mapped_column(Text, nullable=False)
    reason = mapped_column(Text, nullable=False)
    status = mapped_column(Text, nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at = mapped_column(DateTime(timezone=True), nullable=False)


class SpecAdoptionEvent(Base):
    __tablename__ = "spec_adoption_events"
    id = mapped_column(Integer, primary_key=True, nullable=False)
    entity_id = mapped_column(Text, nullable=False)
    field = mapped_column(Text, nullable=False)
    previous_value = mapped_column(Text, nullable=True)
    new_value = mapped_column(Text, nullable=False)
    claim_id = mapped_column(Text, nullable=False)
    actor = mapped_column(Text, nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False)


class ResearchEvidenceNotice(Base):
    __tablename__ = "research_evidence_notices"
    id = mapped_column(Integer, primary_key=True, nullable=False)
    research_id = mapped_column(
        Text, ForeignKey("research_records.id", ondelete="CASCADE"), nullable=False
    )
    condition_key = mapped_column(Text, nullable=False)
    evidence_version = mapped_column(Text, nullable=False)
    seen_at = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (UniqueConstraint("research_id", "condition_key", "evidence_version"),)
