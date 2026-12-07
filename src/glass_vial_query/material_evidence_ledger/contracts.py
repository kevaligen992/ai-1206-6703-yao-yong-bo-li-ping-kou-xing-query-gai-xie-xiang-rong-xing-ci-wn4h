"""Data contracts for procurement-scoped material evidence ledger and adjudicated recommendations.

The ledger is the authoritative state machine deciding which vial specifications may still be
recommended for a given procurement number (采购号).  Evidence records are append-only; once
admitted they can only be withdrawn, never deleted.  Recommendation rows are likewise
append-only: an invalidated recommendation id is never resurrected by concurrent rewrites or
late-arriving evidence records — every re-adjudication mints new recommendation ids under a
strictly increasing adjudication generation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EvidenceStatus(str, Enum):
    ACTIVE = "ACTIVE"
    WITHDRAWN = "WITHDRAWN"


class RecommendationStatus(str, Enum):
    ACTIVE = "ACTIVE"
    INVALIDATED = "INVALIDATED"


class MaterialVerdict(str, Enum):
    """System-adjudicated verdict for one (procurement, specification) pair."""

    RECOMMENDED = "RECOMMENDED"
    INCOMPATIBLE = "INCOMPATIBLE"
    MATERIAL_UNVERIFIED = "MATERIAL_UNVERIFIED"


class EvidenceEventType(str, Enum):
    EVIDENCE_SUBMITTED = "EVIDENCE_SUBMITTED"
    EVIDENCE_WITHDRAWN = "EVIDENCE_WITHDRAWN"
    RECOMMENDATION_ADJUDICATED = "RECOMMENDATION_ADJUDICATED"
    RECOMMENDATION_INVALIDATED = "RECOMMENDATION_INVALIDATED"
    REWRITE_ADJUDICATED_UNVERIFIED = "REWRITE_ADJUDICATED_UNVERIFIED"
    FENCED_STALE_RECOMMENDATION = "FENCED_STALE_RECOMMENDATION"
    IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"


@dataclass(frozen=True)
class MaterialEvidence:
    """One append-only material certificate (材质补证) scoped to a procurement number."""

    evidence_id: str
    procurement_no: str
    grade_alias: str
    canonical_id: str
    hydrolytic_class: int
    authority_tier: int
    doc_ref: str
    applicable_specs: tuple[str, ...]
    status: EvidenceStatus
    idempotency_key: str
    created_at: str
    withdrawn_at: str | None = None
    withdrawal_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "procurement_no": self.procurement_no,
            "grade_alias": self.grade_alias,
            "canonical_id": self.canonical_id,
            "hydrolytic_class": self.hydrolytic_class,
            "authority_tier": self.authority_tier,
            "doc_ref": self.doc_ref,
            "applicable_specs": list(self.applicable_specs),
            "status": self.status.value,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at,
            "withdrawn_at": self.withdrawn_at,
            "withdrawal_reason": self.withdrawal_reason,
        }


@dataclass(frozen=True)
class EvidenceSubmitRequest:
    procurement_no: str
    grade_alias: str
    doc_ref: str
    applicable_specs: tuple[str, ...] = ()
    idempotency_key: str = ""
    operator: str = "qa_operator"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EvidenceSubmitRequest":
        if not str(raw.get("procurement_no", "")).strip():
            raise ValueError("procurement_no is required")
        if not str(raw.get("grade_alias", "")).strip():
            raise ValueError("grade_alias is required")
        if not str(raw.get("doc_ref", "")).strip():
            raise ValueError("doc_ref is required")
        specs = raw.get("applicable_specs", ())
        if isinstance(specs, str):
            specs = [specs]
        return cls(
            procurement_no=str(raw["procurement_no"]).strip(),
            grade_alias=str(raw["grade_alias"]).strip(),
            doc_ref=str(raw["doc_ref"]).strip(),
            applicable_specs=tuple(str(s).strip() for s in specs if str(s).strip()),
            idempotency_key=str(raw.get("idempotency_key", "")).strip(),
            operator=str(raw.get("operator", "qa_operator")).strip() or "qa_operator",
        )


@dataclass(frozen=True)
class EvidenceWithdrawRequest:
    evidence_id: str
    reason: str = "Material certificate withdrawn"
    operator: str = "qa_operator"
    idempotency_key: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EvidenceWithdrawRequest":
        if not str(raw.get("evidence_id", "")).strip():
            raise ValueError("evidence_id is required")
        return cls(
            evidence_id=str(raw["evidence_id"]).strip(),
            reason=str(raw.get("reason", "Material certificate withdrawn")).strip(),
            operator=str(raw.get("operator", "qa_operator")).strip() or "qa_operator",
            idempotency_key=str(raw.get("idempotency_key", "")).strip(),
        )


@dataclass(frozen=True)
class SpecRecommendation:
    """One system-adjudicated recommendation row for a (procurement, specification) pair."""

    recommendation_id: str
    procurement_no: str
    spec_key: str
    status: RecommendationStatus
    verdict: MaterialVerdict
    canonical_id: str | None
    hydrolytic_class: int | None
    basis_evidence_ids: tuple[str, ...]
    generation: int
    config_hash: str
    compat_decision_dict: dict[str, Any]
    created_at: str
    invalidated_at: str | None = None
    invalidation_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "recommendation_id": self.recommendation_id,
            "procurement_no": self.procurement_no,
            "spec_key": self.spec_key,
            "status": self.status.value,
            "verdict": self.verdict.value,
            "canonical_id": self.canonical_id,
            "hydrolytic_class": self.hydrolytic_class,
            "basis_evidence_ids": list(self.basis_evidence_ids),
            "generation": self.generation,
            "config_hash": self.config_hash,
            "compat_decision": self.compat_decision_dict,
            "created_at": self.created_at,
            "invalidated_at": self.invalidated_at,
            "invalidation_reason": self.invalidation_reason,
        }


@dataclass(frozen=True)
class LedgerEvent:
    """Append-only audit event making every recommendation change fully traceable."""

    event_id: str
    procurement_no: str
    event_type: EvidenceEventType
    generation: int
    related_evidence_id: str | None
    related_recommendation_id: str | None
    detail: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "procurement_no": self.procurement_no,
            "event_type": self.event_type.value,
            "generation": self.generation,
            "related_evidence_id": self.related_evidence_id,
            "related_recommendation_id": self.related_recommendation_id,
            "detail": self.detail,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EvidenceMutationReceipt:
    """Result of a submit/withdraw mutation, including the freshly adjudicated recommendation set."""

    action: str
    evidence: MaterialEvidence
    generation: int
    replayed: bool
    active_recommendations: tuple[SpecRecommendation, ...]
    invalidated_recommendation_ids: tuple[str, ...]
    events: tuple[LedgerEvent, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "evidence": self.evidence.to_dict(),
            "generation": self.generation,
            "replayed": self.replayed,
            "active_recommendations": [rec.to_dict() for rec in self.active_recommendations],
            "invalidated_recommendation_ids": list(self.invalidated_recommendation_ids),
            "events": [evt.to_dict() for evt in self.events],
        }


@dataclass(frozen=True)
class RewriteAdjudication:
    """Output of a rewrite request against the ledger for one procurement."""

    procurement_no: str
    generation: int
    material_status: str  # EVIDENCED | MATERIAL_UNVERIFIED
    verdict: MaterialVerdict
    spec_key: str
    active_recommendation: SpecRecommendation | None
    candidate_branches: tuple[dict[str, Any], ...]
    events: tuple[LedgerEvent, ...]
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "procurement_no": self.procurement_no,
            "generation": self.generation,
            "material_status": self.material_status,
            "verdict": self.verdict.value,
            "spec_key": self.spec_key,
            "active_recommendation": (
                self.active_recommendation.to_dict() if self.active_recommendation is not None else None
            ),
            "candidate_branches": list(self.candidate_branches),
            "events": [evt.to_dict() for evt in self.events],
            "reason_codes": list(self.reason_codes),
        }
