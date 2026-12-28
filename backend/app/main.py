"""Application assembly. Domain endpoints live in app.api."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api import (
    account,
    admin,
    auth,
    automation,
    decision,
    ingestion,
    knowledge,
    research,
    review,
    share,
    system,
)
from .application_rules import (
    DATABASE_SCHEMA_REVISION,
    RELATION_CLAIM_PREDICATES,
    RELATION_PREDICATE_ANCHORS,
)
from .config import Settings
from .entry_request_automation import rewrite_legacy_release_reasons
from .lifecycle_sync import backfill_lifecycle
from .runtime import create_services

__all__ = [
    "DATABASE_SCHEMA_REVISION",
    "RELATION_CLAIM_PREDICATES",
    "RELATION_PREDICATE_ANCHORS",
    "create_app",
]


def create_app(settings: Settings | None = None, *, task_interpreter=None) -> FastAPI:
    services = create_services(settings, task_interpreter=task_interpreter)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if services.database.engine.dialect.name == "sqlite":
            services.database.create_all()
        with services.database.session() as session:
            services.repository.seed_catalog(session)
            services.repository.seed_review_jobs(session)
            # Facts approved before lifecycle write-back still update their model once.
            backfill_lifecycle(session, services.repository, services.audit)
            session.commit()
            services.ingestion.reconcile_historical_permanent_failures(session)
            services.ingestion.reconcile_misclassified_not_modified_failures(session)
            published = services.repository.public_snapshot(session)
            services.ingestion.delete_retired_sources(
                session,
                {
                    source_id
                    for item in (
                        *published.claims,
                        *published.graph.edges,
                        *(entry for entries in published.timeline.values() for entry in entries),
                    )
                    for source_id in item.source_ids
                },
                preserve_history=True,
            )
            services.ingestion.reconcile_source_portfolio(session)
            services.clear_false_conflicts(session)
            rewrite_legacy_release_reasons(session)
        yield
        if services.embedding_provider is not None:
            services.embedding_provider.close()
        services.database.dispose()

    app = FastAPI(
        title="AI Radar API",
        version="0.1.0",
        description="Evidence-first knowledge API with a protected human review gate.",
        lifespan=lifespan,
    )
    app.state.settings = services.app_settings

    @app.exception_handler(RequestValidationError)
    async def safe_account_validation(request: Request, error: RequestValidationError):
        if request.url.path.startswith("/api/v2/admin/users"):
            return JSONResponse(
                status_code=422,
                content={"detail": "账户资料格式不正确，请检查邮箱、角色、密码长度和账户版本。"},
            )
        if request.url.path in {
            "/api/v2/auth/bootstrap",
            "/api/v2/auth/login",
            "/api/v2/auth/register",
        }:
            return JSONResponse(
                status_code=422,
                content={
                    "detail": [
                        {key: issue[key] for key in ("type", "loc", "msg")}
                        for issue in error.errors()
                    ]
                },
            )
        return await request_validation_exception_handler(request, error)

    app.state.database = services.database
    app.state.repository = services.repository
    app.state.auth = services.auth
    app.state.audit = services.audit
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(services.app_settings.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Accept", "Authorization", "Content-Type", "X-Admin-Token"],
        expose_headers=["X-Total-Count"],
    )

    app.state.services = services
    app.include_router(system.router)
    app.include_router(auth.router)
    app.include_router(automation.router)
    app.include_router(account.router)
    app.include_router(research.router)
    app.include_router(share.router)
    app.include_router(admin.router)
    app.include_router(decision.router)
    app.include_router(knowledge.router)
    app.include_router(ingestion.router)
    app.include_router(review.router)
    return app


app = create_app()
