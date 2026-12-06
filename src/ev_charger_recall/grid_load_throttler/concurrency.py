"""Optimistic concurrency and stale-plan ordering guards for grid load modifications.

When two operators / upstream planners concurrently modify the same feeder limit
plan, the plan that was issued earlier (older ``updated_at`` / base version) must
never overwrite the newer limit result that has already been persisted. The guard
is deliberately pure so the ordering rule can be unit-tested without SQLite.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class StaleThrottlePlanError(RuntimeError):
    """Raised when a CAS write is rejected because the plan is stale or conflicted."""

    def __init__(self, result: "ThrottlePlanWriteDecision") -> None:
        self.decision = result
        super().__init__(
            f"Throttle plan write rejected for {result.schedule_id}: {result.reason_code}"
        )


@dataclass(frozen=True)
class ThrottlePlanWriteDecision:
    """Deterministic verdict of whether an incoming plan may overwrite the stored one."""

    schedule_id: str
    apply: bool
    reason_code: str
    current_version: int
    current_updated_at: int
    incoming_updated_at: int
    expected_version: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "applied": self.apply,
            "reason_code": self.reason_code,
            "current_version": self.current_version,
            "current_updated_at": self.current_updated_at,
            "incoming_updated_at": self.incoming_updated_at,
            "expected_version": self.expected_version,
        }


def evaluate_plan_write(
    schedule_id: str,
    *,
    current_exists: bool,
    current_version: int,
    current_updated_at: int,
    incoming_updated_at: int,
    expected_version: int | None = None,
    expected_updated_at: int | None = None,
) -> ThrottlePlanWriteDecision:
    """Apply CAS token checks first, then the monotonic plan-freshness guard.

    Ordering rule: an incoming plan with an issuance timestamp older than the
    stored result is always stale and must not overwrite it, even if the caller
    omitted an explicit expected version.
    """
    base = dict(
        schedule_id=schedule_id,
        current_version=int(current_version),
        current_updated_at=int(current_updated_at),
        incoming_updated_at=int(incoming_updated_at),
        expected_version=expected_version,
    )

    if expected_version is not None and int(expected_version) != int(current_version):
        return ThrottlePlanWriteDecision(apply=False, reason_code="VERSION_CONFLICT", **base)

    if expected_updated_at is not None and int(expected_updated_at) != int(current_updated_at):
        return ThrottlePlanWriteDecision(apply=False, reason_code="UPDATED_AT_CONFLICT", **base)

    if current_exists and int(incoming_updated_at) < int(current_updated_at):
        return ThrottlePlanWriteDecision(
            apply=False,
            reason_code="STALE_PLAN_OLDER_THAN_CURRENT",
            **base,
        )

    return ThrottlePlanWriteDecision(apply=True, reason_code="APPLIED", **base)


def plan_order_key(plan: dict[str, Any]) -> tuple[int, int, str]:
    """Monotonic ordering key for concurrent plans: issuance time, version, id."""
    return (
        int(plan.get("updated_at", plan.get("start_ts", 0))),
        int(plan.get("version", plan.get("plan_seq", 0)) or 0),
        str(plan.get("schedule_id", "")),
    )


def newest_concurrent_plan(plans: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the deterministically newest plan among a concurrent batch.

    Ties break by ``version``/``plan_seq`` then ``schedule_id`` so resolution is
    deterministic and the earlier-issued plan loses to the newer limit result.
    """
    if not plans:
        return None
    return max(plans, key=plan_order_key)
