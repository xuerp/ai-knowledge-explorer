"""Durable monetary reservation. One in-flight call per approved budget.

Amounts are integer millionths of the configured currency.
A call the provider failed before returning usage (timeout, connection error,
HTTP 4xx/5xx) and a successful response whose provider omitted usage are both charged
their full reservation and keep the budget open, unless MISSING_USAGE_LOCK_STREAK such
calls happen in a row. A receipt with malformed usage, a different model or usage beyond
its bounds still closes the budget at once: spend can no longer be reconciled. A call whose process
stopped mid-call (no finish after STALE_RESERVATION_SECONDS) also keeps its
maximum reservation, but only frees the in-flight slot: otherwise every later
call reads "another call is in progress" forever. A fully
receipted call whose output fails validation is charged its actual cost and
recorded as failed; it does not close the budget. The total call cap and the
per-user daily cap bound repeated failures. No retry or automatic month rollover
can replenish an explicitly approved allocation.
"""

import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .database import ModelBudgetRecord as Budget
from .database import ModelCallRecord as Call

# Call states charged their full reservation without closing the budget, unless
# MISSING_USAGE_LOCK_STREAK of them happen in a row.
TOLERATED_UNMETERED_STATES = ("usage-missing", "provider-error")

# Consecutive unmetered calls (no usage receipt) tolerated before the budget closes.
MISSING_USAGE_LOCK_STREAK = 3
# No call waits longer than 300 seconds for a response, so a reservation older than
# this belongs to a process that stopped (a restart or crash mid-call).
STALE_RESERVATION_SECONDS = 15 * 60


class ModelBudgetUnavailable(ValueError):
    """A refused reservation. ``reason`` says which limit refused it, for operators."""

    def __init__(self, message: str, reason: str = "budget-unavailable"):
        super().__init__(message)
        self.reason = reason


class ModelBudgetBusy(ModelBudgetUnavailable):
    """Another call on this budget is still running; not an exhausted allowance."""

    def __init__(self, message: str):
        super().__init__(message, "budget-busy")


def budget_refusal_reason(cfg, row, profile: str, cost: int = 0, now=None) -> str | None:
    """Which configured limit refuses the next call, or None when a call can start.

    The budget profile includes the month and caps, so changing any of them on an
    existing budget ID reads as a changed budget: a new month or cap needs a new ID.
    """
    current = now or datetime.now(UTC)
    if current.strftime("%Y-%m") != cfg.month:
        return "budget-month-expired"
    if row is None:
        return None
    if row.profile_sha256 != profile:
        return "budget-changed"
    if row.blocked:
        return "budget-locked"
    if row.used_calls >= cfg.max_calls:
        return "budget-calls-exhausted"
    if row.charged_units + cost > min(row.limit_units, cfg.effective_limit_units) or (
        row.charged_units >= cfg.effective_limit_units
    ):
        return "budget-amount-exhausted"
    if row.active_attempt_id is not None:
        return "budget-busy"
    return None


class ModelBudget:
    def __init__(self, database, config):
        self.database, self.config = database, config
        self.profile = hashlib.sha256(
            json.dumps(config.profile(), sort_keys=True).encode()
        ).hexdigest()

    def release_stale_reservation(self, now=None) -> str | None:
        """Free a budget held by a call whose process stopped mid-call.

        The interrupted call keeps its full reservation, the upper bound of its cost,
        so spend is never under-recorded; the budget stays open for the next call.
        Returns the released attempt ID, or None when nothing was stale.
        """
        current = now or datetime.now(UTC)
        with self.database.session() as session:
            row = session.get(Budget, self.config.budget_id)
            if row is None or row.active_attempt_id is None:
                return None
            call = session.get(Call, row.active_attempt_id)
            started = call.created_at if call is not None else None
            if started is not None and started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            if started is not None and (current - started).total_seconds() < (
                STALE_RESERVATION_SECONDS
            ):
                return None
            attempt_id = row.active_attempt_id
            released = session.execute(
                update(Budget)
                .where(Budget.id == row.id, Budget.active_attempt_id == attempt_id)
                .values(active_attempt_id=None)
            )
            if released.rowcount != 1:
                return None
            if call is not None and call.state == "reserved":
                call.state = "interrupted"
                call.charged_units = call.reserved_units
            session.commit()
            return attempt_id

    def reserve(self, user_id, purpose, input_bound, output_bound):
        cfg = self.config
        now = datetime.now(UTC)
        self.release_stale_reservation(now)
        if user_id not in cfg.user_ids or now.strftime("%Y-%m") != cfg.month:
            raise ModelBudgetUnavailable(
                "Model access is outside the approved account/month scope.",
                "budget-month-expired" if user_id in cfg.user_ids else "budget-scope",
            )
        cost = self.cost(input_bound, output_bound)
        attempt_id = str(uuid4())
        with self.database.session() as session:
            insert = sqlite_insert if session.bind.dialect.name == "sqlite" else postgres_insert
            session.execute(
                insert(Budget)
                .values(
                    id=cfg.budget_id,
                    profile_sha256=self.profile,
                    limit_units=cfg.limit_units,
                    charged_units=0,
                    used_calls=0,
                    blocked=False,
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            locked = session.execute(
                update(Budget)
                .where(
                    Budget.id == cfg.budget_id,
                    Budget.profile_sha256 == self.profile,
                    Budget.blocked.is_(False),
                    Budget.active_attempt_id.is_(None),
                    Budget.used_calls < cfg.max_calls,
                    Budget.charged_units + cost <= Budget.limit_units,
                    Budget.charged_units + cost <= cfg.effective_limit_units,
                )
                .values(
                    charged_units=Budget.charged_units + cost,
                    used_calls=Budget.used_calls + 1,
                    active_attempt_id=attempt_id,
                )
            )
            if locked.rowcount != 1:
                row = session.get(Budget, cfg.budget_id)
                if (
                    row is not None
                    and row.active_attempt_id is not None
                    and not row.blocked
                    and row.profile_sha256 == self.profile
                ):
                    # The previous request is still being answered. Telling the
                    # user their allowance is spent would be wrong.
                    raise ModelBudgetBusy("Another model call on this budget is in progress.")
                raise ModelBudgetUnavailable(
                    "Model budget is closed, exhausted, changed or in use.",
                    budget_refusal_reason(cfg, row, self.profile, cost, now)
                    or "budget-unavailable",
                )
            daily = session.scalar(
                select(func.count())
                .select_from(Call)
                .where(
                    Call.budget_id == cfg.budget_id,
                    Call.user_id == user_id,
                    Call.created_at >= now.replace(hour=0, minute=0, second=0, microsecond=0),
                )
            )
            if daily >= cfg.user_daily_calls:
                raise ModelBudgetUnavailable(
                    "Daily model allowance is exhausted.", "budget-daily-exhausted"
                )
            session.add(
                Call(
                    id=attempt_id,
                    budget_id=cfg.budget_id,
                    user_id=user_id,
                    purpose=purpose,
                    reserved_units=cost,
                    charged_units=cost,
                    state="reserved",
                    created_at=now,
                )
            )
            session.commit()
        return attempt_id

    def cost(self, input_tokens, output_tokens):
        cfg = self.config
        return (
            input_tokens * cfg.input_rate + output_tokens * cfg.output_rate + 999_999
        ) // 1_000_000

    def finish(self, attempt_id, receipt, *, validated, input_bound, output_bound):
        counts = [receipt.get(key) for key in ("promptTokens", "completionTokens", "totalTokens")]
        known = (
            all(type(value) is int and value >= 0 for value in counts)
            and counts[2] == counts[0] + counts[1]
            and counts[2] > 0
            and receipt.get("returnedModel") == self.config.model
        )
        in_bounds = known and counts[0] <= input_bound and counts[1] <= output_bound
        returned_model = receipt.get("returnedModel")
        # HTTP 200 from the approved model with no usage block at all: the call is
        # real but unmetered. Its full reservation is an upper bound on its cost.
        unmetered = (
            not known
            and receipt.get("usageMissing") is True
            and receipt.get("httpStatus") == 200
            and returned_model in (None, self.config.model)
        )
        # The provider failed before answering (timeout, connection error, HTTP
        # 4xx/5xx): no token count at all. Also charged its full reservation.
        provider_error = (
            not known
            and not unmetered
            and all(value is None for value in counts)
            and (receipt.get("httpStatus") is None or receipt.get("httpStatus") >= 400)
            and returned_model in (None, self.config.model)
        )
        with self.database.session() as session:
            row = session.get(Call, attempt_id)
            if row is None or row.state != "reserved":
                raise ValueError("Model reservation is missing or already settled.")
            actual = self.cost(counts[0], counts[1]) if known else row.reserved_units
            # A provider overage is neither a validated call nor a missing
            # receipt. Record the full observed estimate and close allocation.
            reserved_charge = actual if in_bounds else row.reserved_units
            if unmetered or provider_error:
                previous = session.scalars(
                    select(Call.state)
                    .where(Call.budget_id == row.budget_id, Call.id != attempt_id)
                    .order_by(Call.created_at.desc())
                    .limit(MISSING_USAGE_LOCK_STREAK - 1)
                ).all()
                # Third unmetered call in a row only if the two before it were unmetered too.
                tolerated = not (
                    len(previous) == MISSING_USAGE_LOCK_STREAK - 1
                    and all(state in TOLERATED_UNMETERED_STATES for state in previous)
                )
            else:
                tolerated = False
            closes = not in_bounds and not tolerated
            settled = session.execute(
                update(Budget)
                .where(
                    Budget.id == row.budget_id,
                    Budget.active_attempt_id == attempt_id,
                )
                .values(
                    charged_units=Budget.charged_units - row.reserved_units + reserved_charge,
                    active_attempt_id=None,
                    # Close only when spend cannot be reconciled. A receipted
                    # validation failure is charged and counted, not a lockout.
                    blocked=closes,
                )
            )
            if settled.rowcount != 1:
                raise ValueError("Model reservation ownership changed.")
            row.charged_units = actual
            if unmetered:
                row.state = "usage-missing"
            elif provider_error:
                row.state = "provider-error"
            elif not known:
                row.state = "usage-unknown"
            elif not in_bounds:
                row.state = "usage-out-of-bounds"
            else:
                row.state = "validated" if validated else "failed"
            row.receipt_json = json.dumps(
                {
                    key: receipt[key]
                    for key in (
                        "httpStatus",
                        "responseId",
                        "requestedOutputTokens",
                        "requestedEffort",
                        "returnedModel",
                        "promptTokens",
                        "completionTokens",
                        "totalTokens",
                        "finishReason",
                        "elapsedMs",
                        "usageMissing",
                        "errorType",
                    )
                    if key in receipt
                }
            )
            session.commit()
        if closes:
            raise ValueError("Model receipt is unknown or outside approved bounds.")
