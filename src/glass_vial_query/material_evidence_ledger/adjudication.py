"""Pure domain adjudication logic deciding which specifications remain recommendable.

The engine never invents a grade when evidence is missing: without an active material
certificate a specification is returned as ``MATERIAL_UNVERIFIED`` and no default glass grade
is used to assert compatibility.  When evidence exists, the authoritative highest-tier
certificate (lowest hydrolytic class on ties) supplies the canonical grade and the real
compatibility gate produces the audited verdict.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Sequence

from glass_vial_query.borosil_grade_norm.contracts import GradeResolutionResult
from glass_vial_query.material_evidence_ledger.contracts import (
    MaterialEvidence,
    MaterialVerdict,
)
from glass_vial_query.pharma_compat_gate.contracts import CompatDecision, CompatVerdict


@dataclass(frozen=True)
class SpecAdjudicationInput:
    """Everything the engine needs to rule on one (procurement, specification) pair."""

    spec_key: str
    capacity_code: str | None
    neck_finish: str | None
    requested_stopper_mm: int | None
    drug_ph: Decimal | None
    lyophilization: bool
    autoclave_121c: bool


@dataclass(frozen=True)
class SpecAdjudicationOutcome:
    spec_key: str
    verdict: MaterialVerdict
    canonical_id: str | None
    hydrolytic_class: int | None
    basis_evidence: tuple[MaterialEvidence, ...]
    grade_resolution: GradeResolutionResult | None
    compat_decision: CompatDecision | None
    reason_codes: tuple[str, ...]

    @property
    def is_recommendable(self) -> bool:
        return self.verdict is MaterialVerdict.RECOMMENDED


def build_spec_key(capacity_code: str | None, neck_finish: str | None) -> str:
    cap = (capacity_code or "CAP-UNSPECIFIED").strip().upper()
    neck = (neck_finish or "NECK-UNSPECIFIED").strip().lower()
    return f"{cap}|{neck}"


def select_authoritative_evidence(
    evidences: Sequence[MaterialEvidence],
) -> MaterialEvidence | None:
    """Deterministic authority rule: highest authority tier, then strongest hydrolytic class."""
    if not evidences:
        return None
    return min(
        evidences,
        key=lambda ev: (
            ev.authority_tier,
            ev.hydrolytic_class,
            ev.canonical_id,
            ev.evidence_id,
        ),
    )


def evidence_covers_spec(evidence: MaterialEvidence, spec_key: str) -> bool:
    # Empty applicable_specs means the certificate covers every specification of the procurement.
    return not evidence.applicable_specs or spec_key in evidence.applicable_specs


def adjudicate_spec(
    spec_input: SpecAdjudicationInput,
    active_evidence: Sequence[MaterialEvidence],
    *,
    grade_resolver: Any,
    gate_evaluator: Any,
    config_hash: str,
) -> SpecAdjudicationOutcome:
    """Rule on a single specification using only active evidence — never a default grade."""
    covering = tuple(
        ev for ev in active_evidence if evidence_covers_spec(ev, spec_input.spec_key)
    )
    authoritative = select_authoritative_evidence(covering)
    if authoritative is None:
        return SpecAdjudicationOutcome(
            spec_key=spec_input.spec_key,
            verdict=MaterialVerdict.MATERIAL_UNVERIFIED,
            canonical_id=None,
            hydrolytic_class=None,
            basis_evidence=(),
            grade_resolution=None,
            compat_decision=None,
            reason_codes=("ERR_MATERIAL_EVIDENCE_MISSING",),
        )

    resolution: GradeResolutionResult = grade_resolver(authoritative.grade_alias)
    if not resolution.matched or resolution.canonical_profile is None:
        # The certificate names an alias the active dictionary cannot normalize: unverifiable.
        return SpecAdjudicationOutcome(
            spec_key=spec_input.spec_key,
            verdict=MaterialVerdict.MATERIAL_UNVERIFIED,
            canonical_id=None,
            hydrolytic_class=authoritative.hydrolytic_class,
            basis_evidence=covering,
            grade_resolution=resolution,
            compat_decision=None,
            reason_codes=("ERR_MATERIAL_GRADE_UNRESOLVABLE",),
        )

    profile = resolution.canonical_profile
    decision: CompatDecision = gate_evaluator(
        grade_canonical_id=profile.canonical_id,
        capacity_code=spec_input.capacity_code,
        neck_finish=spec_input.neck_finish,
        requested_stopper_mm=spec_input.requested_stopper_mm,
        drug_ph=spec_input.drug_ph,
        lyophilization=spec_input.lyophilization,
        autoclave_121c=spec_input.autoclave_121c,
    )
    # Defensive: the gate always stamps its verdict with the currently active config hash.
    if decision.config_hash != config_hash:
        decision = CompatDecision(
            config_hash=config_hash,
            verdict=decision.verdict,
            checks=decision.checks,
            blocking_codes=decision.blocking_codes,
            recommended_stoppers=decision.recommended_stoppers,
            recommended_caps=decision.recommended_caps,
            cache_hit=False,
        )

    if decision.verdict is CompatVerdict.ALLOWED:
        verdict = MaterialVerdict.RECOMMENDED
        reasons: tuple[str, ...] = ("OK_EVIDENCE_BASED_RECOMMENDATION",)
    else:
        verdict = MaterialVerdict.INCOMPATIBLE
        reasons = tuple(decision.blocking_codes) or ("ERR_COMPAT_GATE_BLOCKED",)

    return SpecAdjudicationOutcome(
        spec_key=spec_input.spec_key,
        verdict=verdict,
        canonical_id=profile.canonical_id,
        hydrolytic_class=profile.hydrolytic_class,
        basis_evidence=covering,
        grade_resolution=resolution,
        compat_decision=decision,
        reason_codes=reasons,
    )
