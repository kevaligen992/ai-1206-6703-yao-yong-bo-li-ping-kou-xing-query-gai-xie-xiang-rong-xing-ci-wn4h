"""Procurement-scoped material evidence ledger and generation-fenced recommendation adjudication."""

from glass_vial_query.material_evidence_ledger.adjudication import (
    SpecAdjudicationInput,
    SpecAdjudicationOutcome,
    build_spec_key,
    select_authoritative_evidence,
)
from glass_vial_query.material_evidence_ledger.contracts import (
    EvidenceEventType,
    EvidenceMutationReceipt,
    EvidenceStatus,
    EvidenceSubmitRequest,
    EvidenceWithdrawRequest,
    LedgerEvent,
    MaterialEvidence,
    MaterialVerdict,
    RecommendationStatus,
    RewriteAdjudication,
    SpecRecommendation,
)
from glass_vial_query.material_evidence_ledger.service import (
    MaterialEvidenceLedgerService,
    UNVERIFIED_HYDROLYTIC_CLASS,
)

__all__ = [
    "EvidenceEventType",
    "EvidenceMutationReceipt",
    "EvidenceStatus",
    "EvidenceSubmitRequest",
    "EvidenceWithdrawRequest",
    "LedgerEvent",
    "MaterialEvidence",
    "MaterialEvidenceLedgerService",
    "MaterialVerdict",
    "RecommendationStatus",
    "RewriteAdjudication",
    "SpecAdjudicationInput",
    "SpecAdjudicationOutcome",
    "SpecRecommendation",
    "UNVERIFIED_HYDROLYTIC_CLASS",
    "build_spec_key",
    "select_authoritative_evidence",
]
