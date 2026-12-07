"""Data contracts for rewrite tree trace logging and delamination block ticket archiving."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from glass_vial_query.closure_syn_graph.contracts import RewriteTreePlan
from glass_vial_query.pharma_compat_gate.contracts import CompatDecision


@dataclass(frozen=True)
class VialRewriteTicket:
    """Complete archived audit record for one vial query rewrite & compatibility decision."""

    trace_id: str
    query_id: str
    raw_query: str
    dict_version: int
    config_hash: str
    canonical_grade: str
    verdict: str
    is_ood: bool
    delamination_blocked: bool
    rewrite_plan_dict: dict[str, Any]
    compat_decision_dict: dict[str, Any]
    calibration_dict: dict[str, Any]
    created_at: str
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_components(
        cls,
        *,
        trace_id: str,
        query_id: str,
        raw_query: str,
        dict_version: int,
        config_hash: str,
        canonical_grade: str,
        rewrite_plan: RewriteTreePlan,
        compat_decision: CompatDecision,
        calibration_dict: dict[str, Any],
        created_at: str,
    ) -> VialRewriteTicket:
        is_ood = bool(calibration_dict.get("is_ood", False))
        delam_blocked = any(
            "DELAMINATION" in code for code in compat_decision.blocking_codes
        ) or (bool(rewrite_plan.blocked_tickets) and len(rewrite_plan.branches) == 0)
        material_unverified = compat_decision.verdict.value == "MATERIAL_UNVERIFIED"
        if is_ood:
            verdict = "OOD_REJECTED"
        elif material_unverified:
            # Candidates still exist, but no evidence-backed grade: never report ALLOWED.
            verdict = "MATERIAL_UNVERIFIED"
        elif delam_blocked or compat_decision.verdict.value == "BLOCKED":
            verdict = "BLOCKED"
        else:
            verdict = "ALLOWED"
        reasons: list[str] = list(compat_decision.blocking_codes)
        if delam_blocked:
            for ticket in rewrite_plan.blocked_tickets:
                if ticket.ticket_code not in reasons:
                    reasons.append(ticket.ticket_code)
        for code in calibration_dict.get("reason_codes", []):
            if code not in reasons:
                reasons.append(str(code))
        return cls(
            trace_id=trace_id,
            query_id=query_id,
            raw_query=raw_query,
            dict_version=dict_version,
            config_hash=config_hash,
            canonical_grade=canonical_grade,
            verdict=verdict,
            is_ood=is_ood,
            delamination_blocked=delam_blocked,
            rewrite_plan_dict=rewrite_plan.to_dict(),
            compat_decision_dict=compat_decision.to_dict(),
            calibration_dict=calibration_dict,
            created_at=created_at,
            reason_codes=tuple(reasons),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "query_id": self.query_id,
            "raw_query": self.raw_query,
            "dict_version": self.dict_version,
            "config_hash": self.config_hash,
            "canonical_grade": self.canonical_grade,
            "verdict": self.verdict,
            "is_ood": self.is_ood,
            "delamination_blocked": self.delamination_blocked,
            "rewrite_plan": self.rewrite_plan_dict,
            "compat_decision": self.compat_decision_dict,
            "calibration": self.calibration_dict,
            "created_at": self.created_at,
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class TraceArchiveQuery:
    """Filter criteria when retrieving archived rewrite tickets."""

    limit: int = 20
    only_blocked: bool = False
    dict_version: int | None = None
    config_hash: str | None = None


@dataclass(frozen=True)
class TraceExportBundle:
    """Summary and persistence receipt for exported rewrite trace archives."""

    active_config_hash: str
    record_count: int
    blocked_count: int
    storage_mode: str
    written_path: str | None
    checksum_sha256: str
    warnings: tuple[str, ...] = ()
    cache_hit: bool = False
    records: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "record_count": self.record_count,
            "blocked_count": self.blocked_count,
            "storage_mode": self.storage_mode,
            "written_path": self.written_path,
            "checksum_sha256": self.checksum_sha256,
            "warnings": list(self.warnings),
            "cache_hit": self.cache_hit,
            "records": list(self.records),
        }
