"""Data contracts for pharmaceutical glass vial chemical and closure compatibility gating."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any


class CompatVerdict(str, Enum):
    ALLOWED = "ALLOWED"
    BLOCKED = "BLOCKED"
    CONDITIONAL = "CONDITIONAL"
    # No active material certificate backs the grade: candidates may still be returned,
    # but compatibility must never be asserted via a default glass grade.
    MATERIAL_UNVERIFIED = "MATERIAL_UNVERIFIED"


@dataclass(frozen=True)
class CompatGateRequest:
    """Normalized request parameters passed into the chemical & closure gate."""

    grade_canonical_id: str
    capacity_code: str | None
    neck_finish: str | None
    requested_stopper_mm: int | None
    drug_ph: Decimal | None
    lyophilization: bool
    autoclave_121c: bool

    def cache_tuple(self) -> tuple[Any, ...]:
        return (
            self.grade_canonical_id,
            self.capacity_code,
            self.neck_finish,
            self.requested_stopper_mm,
            str(self.drug_ph) if self.drug_ph is not None else None,
            self.lyophilization,
            self.autoclave_121c,
        )


@dataclass(frozen=True)
class GateRuleCheck:
    """Single deterministic rule check result."""

    rule_name: str
    passed: bool
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_name": self.rule_name,
            "passed": self.passed,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CompatDecision:
    """Final compatibility verdict with full rule check audit and config_hash provenance."""

    config_hash: str
    verdict: CompatVerdict
    checks: tuple[GateRuleCheck, ...]
    blocking_codes: tuple[str, ...]
    recommended_stoppers: tuple[str, ...] = ()
    recommended_caps: tuple[str, ...] = ()
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "verdict": self.verdict.value,
            "checks": [chk.to_dict() for chk in self.checks],
            "blocking_codes": list(self.blocking_codes),
            "recommended_stoppers": list(self.recommended_stoppers),
            "recommended_caps": list(self.recommended_caps),
            "cache_hit": self.cache_hit,
        }
