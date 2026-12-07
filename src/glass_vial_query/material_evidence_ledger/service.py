"""Public service facade for the procurement material evidence ledger.

Thread-safety model: every state-changing operation executes inside a single SQLite
``BEGIN IMMEDIATE`` transaction through the shared WAL writer lock, so concurrent evidence
mutations and concurrent rewrites are globally serialized.  Recommendations are
append-only and generation-fenced: a stale or invalidated ``recommendation_id`` presented by
a concurrent rewrite is fenced off and can never be restored.
"""

from __future__ import annotations

import threading
from decimal import Decimal
from typing import Any, Sequence

from glass_vial_query.borosil_grade_norm.service import GradeNormalizerService
from glass_vial_query.closure_syn_graph.service import ClosureSynGraphService
from glass_vial_query.core import (
    CacheInvalidationRegistry,
    VialQueryError,
    VialWalDatabase,
    load_json_config,
)
from glass_vial_query.material_evidence_ledger.adjudication import (
    SpecAdjudicationInput,
    build_spec_key,
    adjudicate_spec,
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
from glass_vial_query.material_evidence_ledger.ledger_repository import (
    MaterialLedgerRepository,
    utc_now_iso,
)
from glass_vial_query.pharma_compat_gate.chemical_gate import parse_ph_decimal
from glass_vial_query.pharma_compat_gate.service import PharmaCompatGateService

# Explicit sentinel: the grade is not evidenced.  It must be larger than every real
# hydrolytic class (1..3) so synonym-graph downgrade guards keep firing on edge-intrinsic
# classes instead of being silently suppressed by an assumed default grade.
UNVERIFIED_HYDROLYTIC_CLASS = 99


class MaterialEvidenceLedgerService:
    """Procurement-scoped evidence ledger with generation-fenced recommendation adjudication."""

    def __init__(
        self,
        db: VialWalDatabase,
        *,
        grade_normalizer: GradeNormalizerService,
        compat_gate: PharmaCompatGateService,
        syn_graph: ClosureSynGraphService | None = None,
        registry: CacheInvalidationRegistry | None = None,
        rules_config: dict[str, Any] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._db = db
        self._repo = MaterialLedgerRepository(db)
        self._grade_normalizer = grade_normalizer
        self._compat_gate = compat_gate
        self._syn_graph = syn_graph
        self._registry = registry
        self._rules = rules_config if rules_config is not None else load_json_config("vial_compat_rules.json")

    # ------------------------------------------------------------ helpers
    def _new_event(
        self,
        procurement_no: str,
        generation: int,
        event_type: EvidenceEventType,
        *,
        related_evidence_id: str | None = None,
        related_recommendation_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> LedgerEvent:
        return LedgerEvent(
            event_id=self._repo.new_event_id(),
            procurement_no=procurement_no,
            event_type=event_type,
            generation=generation,
            related_evidence_id=related_evidence_id,
            related_recommendation_id=related_recommendation_id,
            detail=dict(detail or {}),
            created_at=utc_now_iso(),
        )

    def _adjudicate_and_persist(
        self,
        conn: Any,
        procurement_no: str,
        generation: int,
        spec_inputs: Sequence[SpecAdjudicationInput],
        reason: str,
    ) -> tuple[list[SpecRecommendation], list[LedgerEvent], list[str]]:
        """Re-adjudicate every affected spec under the new generation inside an open tx."""
        active_evidence = self._repo.list_active_evidence(conn, procurement_no)
        config_hash = self._compat_gate.active_config_hash
        recommendations: list[SpecRecommendation] = []
        events: list[LedgerEvent] = []
        affected_specs = {item.spec_key for item in spec_inputs}
        invalidated_ids = self._repo.invalidate_active_recommendations(
            conn,
            procurement_no,
            affected_specs,
            reason=reason,
            invalidated_at=utc_now_iso(),
        )
        for invalidated_id in invalidated_ids:
            events.append(
                self._new_event(
                    procurement_no,
                    generation,
                    EvidenceEventType.RECOMMENDATION_INVALIDATED,
                    related_recommendation_id=invalidated_id,
                    detail={"reason": reason, "specs": sorted(affected_specs)},
                )
            )

        for spec_input in spec_inputs:
            outcome = adjudicate_spec(
                spec_input,
                active_evidence,
                grade_resolver=self._grade_normalizer.resolve_grade,
                gate_evaluator=self._compat_gate.evaluate,
                config_hash=config_hash,
            )
            if outcome.verdict is MaterialVerdict.MATERIAL_UNVERIFIED:
                # An unverified specification has NO recommendation row: only an audit event.
                # This guarantees list_active_recommendations only ever contains real verdicts.
                events.append(
                    self._new_event(
                        procurement_no,
                        generation,
                        EvidenceEventType.REWRITE_ADJUDICATED_UNVERIFIED,
                        detail={
                            "spec_key": spec_input.spec_key,
                            "reason_codes": list(outcome.reason_codes),
                            "reason": reason,
                        },
                    )
                )
                continue
            now = utc_now_iso()
            recommendation = SpecRecommendation(
                recommendation_id=self._repo.new_recommendation_id(
                    procurement_no, spec_input.spec_key, generation
                ),
                procurement_no=procurement_no,
                spec_key=spec_input.spec_key,
                status=RecommendationStatus.ACTIVE,
                verdict=outcome.verdict,
                canonical_id=outcome.canonical_id,
                hydrolytic_class=outcome.hydrolytic_class,
                basis_evidence_ids=tuple(ev.evidence_id for ev in outcome.basis_evidence),
                generation=generation,
                config_hash=config_hash,
                compat_decision_dict=(
                    outcome.compat_decision.to_dict() if outcome.compat_decision is not None else {}
                ),
                created_at=now,
            )
            self._repo.insert_recommendation(conn, recommendation)
            recommendations.append(recommendation)
            events.append(
                self._new_event(
                    procurement_no,
                    generation,
                    EvidenceEventType.RECOMMENDATION_ADJUDICATED,
                    related_recommendation_id=recommendation.recommendation_id,
                    detail={
                        "spec_key": spec_input.spec_key,
                        "verdict": outcome.verdict.value,
                        "canonical_id": outcome.canonical_id,
                        "basis_evidence_ids": list(recommendation.basis_evidence_ids),
                        "reason_codes": list(outcome.reason_codes),
                    },
                )
            )
        return recommendations, events, invalidated_ids

    def _collect_spec_inputs(
        self,
        active_evidence: Sequence[MaterialEvidence],
        overrides: dict[str, Any] | None,
    ) -> list[SpecAdjudicationInput]:
        """Derive the specification universe: explicitly named specs plus evidence-scoped specs."""
        overrides = overrides or {}
        spec_keys: dict[str, SpecAdjudicationInput] = {}

        def _add(capacity_code: str | None, neck_finish: str | None) -> None:
            key = build_spec_key(capacity_code, neck_finish)
            if key in spec_keys:
                return
            spec_keys[key] = SpecAdjudicationInput(
                spec_key=key,
                capacity_code=capacity_code,
                neck_finish=neck_finish,
                requested_stopper_mm=overrides.get("requested_stopper_mm"),
                drug_ph=parse_ph_decimal(overrides.get("drug_ph")),
                lyophilization=bool(overrides.get("lyophilization", False)),
                autoclave_121c=bool(overrides.get("autoclave_121c", False)),
            )

        # Specs explicitly carried by evidence certificates.
        for evidence in active_evidence:
            for raw_spec in evidence.applicable_specs:
                capacity_code, neck_finish = _parse_spec_token(raw_spec)
                _add(capacity_code, neck_finish)
        if overrides.get("capacity_code") or overrides.get("neck_finish"):
            _add(overrides.get("capacity_code"), overrides.get("neck_finish"))
        # When no concrete specification is known, adjudication happens on demand through
        # adjudicate_rewrite(); never persist a synthetic unspecified-spec recommendation row.
        return list(spec_keys.values())

    # ------------------------------------------------------------ submit
    def submit_evidence(
        self,
        request: EvidenceSubmitRequest,
        *,
        spec_context: dict[str, Any] | None = None,
    ) -> EvidenceMutationReceipt:
        with self._lock:
            existing = self._repo.find_idempotent_evidence(
                request.procurement_no, request.idempotency_key
            )
            if existing is not None:
                # Same retry of the same supplement: return the stored credential, mint nothing new.
                generation = self._get_generation_safe(request.procurement_no)
                active = self._list_active_safe(request.procurement_no)
                replay_event = self._build_replay_event(request.procurement_no, generation, existing)
                # Audit the replay in its own committed transaction; no evidence row is duplicated.
                self._persist_event(replay_event)
                return EvidenceMutationReceipt(
                    action="submit",
                    evidence=existing,
                    generation=generation,
                    replayed=True,
                    active_recommendations=tuple(active),
                    invalidated_recommendation_ids=(),
                    events=(replay_event,),
                )

            resolution = self._grade_normalizer.resolve_grade(request.grade_alias)
            if not resolution.matched or resolution.canonical_profile is None:
                raise VialQueryError(
                    "ERR_MATERIAL_GRADE_UNRESOLVABLE",
                    f"Grade alias '{request.grade_alias}' cannot be normalized under the active dictionary",
                    {"procurement_no": request.procurement_no, "grade_alias": request.grade_alias},
                )
            profile = resolution.canonical_profile

            def _tx(conn: Any) -> EvidenceMutationReceipt:
                now = utc_now_iso()
                evidence = MaterialEvidence(
                    evidence_id=self._repo.new_evidence_id(request.procurement_no),
                    procurement_no=request.procurement_no,
                    grade_alias=request.grade_alias,
                    canonical_id=profile.canonical_id,
                    hydrolytic_class=profile.hydrolytic_class,
                    authority_tier=_authority_tier(resolution, request),
                    doc_ref=request.doc_ref,
                    applicable_specs=request.applicable_specs,
                    status=EvidenceStatus.ACTIVE,
                    idempotency_key=request.idempotency_key,
                    created_at=now,
                )
                self._repo.insert_evidence(conn, evidence)
                generation = self._repo.bump_generation(conn, request.procurement_no)
                submit_event = self._new_event(
                    request.procurement_no,
                    generation,
                    EvidenceEventType.EVIDENCE_SUBMITTED,
                    related_evidence_id=evidence.evidence_id,
                    detail={
                        "grade_alias": request.grade_alias,
                        "canonical_id": profile.canonical_id,
                        "doc_ref": request.doc_ref,
                        "applicable_specs": list(request.applicable_specs),
                        "operator": request.operator,
                    },
                )
                self._repo.insert_event(conn, submit_event)

                active_evidence = self._repo.list_active_evidence(conn, request.procurement_no)
                spec_inputs = self._collect_spec_inputs(active_evidence, spec_context)
                recommendations, adj_events, invalidated_ids = self._adjudicate_and_persist(
                    conn,
                    request.procurement_no,
                    generation,
                    spec_inputs,
                    reason=f"evidence_submitted:{evidence.evidence_id}",
                )
                for event in adj_events:
                    self._repo.insert_event(conn, event)
                all_events = [submit_event, *adj_events]
                return EvidenceMutationReceipt(
                    action="submit",
                    evidence=evidence,
                    generation=generation,
                    replayed=False,
                    active_recommendations=tuple(recommendations),
                    invalidated_recommendation_ids=tuple(invalidated_ids),
                    events=tuple(all_events),
                )

            return self._repo.run_in_tx(_tx)

    # ------------------------------------------------------------ withdraw
    def withdraw_evidence(
        self,
        request: EvidenceWithdrawRequest,
        *,
        spec_context: dict[str, Any] | None = None,
    ) -> EvidenceMutationReceipt:
        with self._lock:
            existing = self._repo.get_evidence(request.evidence_id)
            if existing is None:
                raise VialQueryError(
                    "ERR_EVIDENCE_NOT_FOUND",
                    f"Evidence '{request.evidence_id}' does not exist",
                    {"evidence_id": request.evidence_id},
                )

            # Idempotent withdrawal retry: same credential returned, no new mutation.
            if existing.status is EvidenceStatus.WITHDRAWN:
                generation = self._get_generation_safe(existing.procurement_no)
                active = self._list_active_safe(existing.procurement_no)
                replay_event = self._build_replay_event(
                    existing.procurement_no, generation, existing
                )
                self._persist_event(replay_event)
                return EvidenceMutationReceipt(
                    action="withdraw",
                    evidence=existing,
                    generation=generation,
                    replayed=True,
                    active_recommendations=tuple(active),
                    invalidated_recommendation_ids=(),
                    events=(replay_event,),
                )

            def _tx(conn: Any) -> EvidenceMutationReceipt:
                now = utc_now_iso()
                self._repo.mark_evidence_withdrawn(
                    conn, request.evidence_id, request.reason, now
                )
                withdrawn = self._repo.get_evidence(request.evidence_id)
                assert withdrawn is not None
                generation = self._repo.bump_generation(conn, withdrawn.procurement_no)
                withdraw_event = self._new_event(
                    withdrawn.procurement_no,
                    generation,
                    EvidenceEventType.EVIDENCE_WITHDRAWN,
                    related_evidence_id=withdrawn.evidence_id,
                    detail={"reason": request.reason, "operator": request.operator},
                )
                self._repo.insert_event(conn, withdraw_event)

                active_evidence = self._repo.list_active_evidence(conn, withdrawn.procurement_no)
                spec_inputs = self._collect_spec_inputs(active_evidence, spec_context)
                # The withdrawn certificate may have scoped specs no longer mentioned anywhere;
                # ensure those specs are re-adjudicated (and thus invalidated) as well.
                for raw_spec in withdrawn.applicable_specs:
                    capacity_code, neck_finish = _parse_spec_token(raw_spec)
                    key = build_spec_key(capacity_code, neck_finish)
                    if not any(item.spec_key == key for item in spec_inputs):
                        spec_inputs.append(
                            SpecAdjudicationInput(
                                spec_key=key,
                                capacity_code=capacity_code,
                                neck_finish=neck_finish,
                                requested_stopper_mm=(spec_context or {}).get("requested_stopper_mm"),
                                drug_ph=parse_ph_decimal((spec_context or {}).get("drug_ph")),
                                lyophilization=bool((spec_context or {}).get("lyophilization", False)),
                                autoclave_121c=bool((spec_context or {}).get("autoclave_121c", False)),
                            )
                        )

                recommendations, adj_events, invalidated_ids = self._adjudicate_and_persist(
                    conn,
                    withdrawn.procurement_no,
                    generation,
                    spec_inputs,
                    reason=f"evidence_withdrawn:{withdrawn.evidence_id}",
                )
                for event in adj_events:
                    self._repo.insert_event(conn, event)
                return EvidenceMutationReceipt(
                    action="withdraw",
                    evidence=withdrawn,
                    generation=generation,
                    replayed=False,
                    active_recommendations=tuple(recommendations),
                    invalidated_recommendation_ids=tuple(invalidated_ids),
                    events=tuple([withdraw_event, *adj_events]),
                )

            return self._repo.run_in_tx(_tx)

    # ------------------------------------------------------------ reads
    def get_evidence(self, evidence_id: str) -> MaterialEvidence:
        evidence = self._repo.get_evidence(evidence_id)
        if evidence is None:
            raise VialQueryError(
                "ERR_EVIDENCE_NOT_FOUND",
                f"Evidence '{evidence_id}' does not exist",
                {"evidence_id": evidence_id},
            )
        return evidence

    def list_evidence(self, procurement_no: str) -> tuple[MaterialEvidence, ...]:
        return tuple(self._repo.list_evidence(procurement_no))

    def list_active_recommendations(self, procurement_no: str) -> tuple[SpecRecommendation, ...]:
        return tuple(self._list_active_safe(procurement_no))

    def list_all_recommendations(self, procurement_no: str) -> tuple[SpecRecommendation, ...]:
        return tuple(self._repo.list_recommendations(procurement_no))

    def list_events(self, procurement_no: str) -> tuple[LedgerEvent, ...]:
        return tuple(self._repo.list_events(procurement_no))

    def current_generation(self, procurement_no: str) -> int:
        return self._get_generation_safe(procurement_no)

    def get_recommendation(self, recommendation_id: str) -> SpecRecommendation:
        rec = self._repo.get_recommendation(recommendation_id)
        if rec is None:
            raise VialQueryError(
                "ERR_RECOMMENDATION_NOT_FOUND",
                f"Recommendation '{recommendation_id}' does not exist",
                {"recommendation_id": recommendation_id},
            )
        return rec

    # ------------------------------------------------------------ rewrite adjudication
    def adjudicate_rewrite(
        self,
        *,
        procurement_no: str,
        capacity_code: str | None,
        neck_finish: str | None,
        requested_stopper_mm: int | None = None,
        drug_ph: str | float | Decimal | None = None,
        lyophilization: bool = False,
        autoclave_121c: bool = False,
        presented_recommendation_id: str | None = None,
        candidate_branches: Sequence[dict[str, Any]] | None = None,
    ) -> RewriteAdjudication:
        """Adjudicate one rewrite inside a write transaction; fences stale recommendations."""
        spec_key = build_spec_key(capacity_code, neck_finish)
        branches = tuple(candidate_branches or ())

        # Fence: a presented id must be ACTIVE under the current generation. Concurrent
        # invalidations make this check fail and the stale recommendation stays dead. The
        # fencing event is committed in its own transaction so the audit trail survives the
        # business rejection.
        if presented_recommendation_id:
            def _fence_check(conn: Any) -> tuple[bool, int]:
                generation = self._repo.get_generation(conn, procurement_no)
                presented = self._repo.get_recommendation(presented_recommendation_id)
                stale = (
                    presented is None
                    or presented.procurement_no != procurement_no
                    or presented.status is not RecommendationStatus.ACTIVE
                    or presented.generation != generation
                )
                return stale, generation

            stale, generation = self._repo.run_in_tx(_fence_check)
            if stale:
                fence_event = self._new_event(
                    procurement_no,
                    generation,
                    EvidenceEventType.FENCED_STALE_RECOMMENDATION,
                    related_recommendation_id=presented_recommendation_id,
                    detail={"current_generation": generation},
                )
                self._persist_event(fence_event)
                raise VialQueryError(
                    "ERR_STALE_RECOMMENDATION_FENCED",
                    (
                        f"Recommendation '{presented_recommendation_id}' is invalid or no longer active; "
                        "the current system adjudication must be used"
                    ),
                    {
                        "procurement_no": procurement_no,
                        "presented_recommendation_id": presented_recommendation_id,
                        "current_generation": generation,
                    },
                )

        def _tx(conn: Any) -> RewriteAdjudication:
            generation = self._repo.get_generation(conn, procurement_no)
            events: list[LedgerEvent] = []

            active_evidence = self._repo.list_active_evidence(conn, procurement_no)
            spec_input = SpecAdjudicationInput(
                spec_key=spec_key,
                capacity_code=capacity_code,
                neck_finish=neck_finish,
                requested_stopper_mm=requested_stopper_mm,
                drug_ph=parse_ph_decimal(drug_ph),
                lyophilization=lyophilization,
                autoclave_121c=autoclave_121c,
            )
            outcome = adjudicate_spec(
                spec_input,
                active_evidence,
                grade_resolver=self._grade_normalizer.resolve_grade,
                gate_evaluator=self._compat_gate.evaluate,
                config_hash=self._compat_gate.active_config_hash,
            )
            active_rec = next(
                (
                    rec
                    for rec in self._repo.list_active_recommendations(conn, procurement_no)
                    if rec.spec_key == spec_key
                ),
                None,
            )

            if outcome.verdict is MaterialVerdict.MATERIAL_UNVERIFIED:
                event = self._new_event(
                    procurement_no,
                    generation,
                    EvidenceEventType.REWRITE_ADJUDICATED_UNVERIFIED,
                    detail={
                        "spec_key": spec_key,
                        "reason_codes": list(outcome.reason_codes),
                        "candidate_branch_count": len(branches),
                    },
                )
                self._repo.insert_event(conn, event)
                events.append(event)
                return RewriteAdjudication(
                    procurement_no=procurement_no,
                    generation=generation,
                    material_status="MATERIAL_UNVERIFIED",
                    verdict=MaterialVerdict.MATERIAL_UNVERIFIED,
                    spec_key=spec_key,
                    active_recommendation=None,
                    candidate_branches=branches,
                    events=tuple(events),
                    reason_codes=outcome.reason_codes,
                )

            # Evidenced rewrite: the authoritative current recommendation row governs.
            if active_rec is None or active_rec.verdict != outcome.verdict:
                # Defensive: rows are maintained by submit/withdraw adjudication; a mismatch here
                # means the read happened without prior adjudication, so persist one now without
                # bumping generation (rewrite itself never creates a new evidence generation).
                recommendation = SpecRecommendation(
                    recommendation_id=self._repo.new_recommendation_id(
                        procurement_no, spec_key, max(generation, 1)
                    ),
                    procurement_no=procurement_no,
                    spec_key=spec_key,
                    status=RecommendationStatus.ACTIVE,
                    verdict=outcome.verdict,
                    canonical_id=outcome.canonical_id,
                    hydrolytic_class=outcome.hydrolytic_class,
                    basis_evidence_ids=tuple(ev.evidence_id for ev in outcome.basis_evidence),
                    generation=generation,
                    config_hash=self._compat_gate.active_config_hash,
                    compat_decision_dict=(
                        outcome.compat_decision.to_dict() if outcome.compat_decision is not None else {}
                    ),
                    created_at=utc_now_iso(),
                )
                self._repo.insert_recommendation(conn, recommendation)
                event = self._new_event(
                    procurement_no,
                    generation,
                    EvidenceEventType.RECOMMENDATION_ADJUDICATED,
                    related_recommendation_id=recommendation.recommendation_id,
                    detail={
                        "spec_key": spec_key,
                        "verdict": outcome.verdict.value,
                        "source": "rewrite_on_demand",
                        "reason_codes": list(outcome.reason_codes),
                    },
                )
                self._repo.insert_event(conn, event)
                events.append(event)
                active_rec = recommendation

            return RewriteAdjudication(
                procurement_no=procurement_no,
                generation=generation,
                material_status="EVIDENCED",
                verdict=active_rec.verdict,
                spec_key=spec_key,
                active_recommendation=active_rec,
                candidate_branches=branches,
                events=tuple(events),
                reason_codes=outcome.reason_codes,
            )

        return self._repo.run_in_tx(_tx)

    # ------------------------------------------------------------ internals
    def _list_active_safe(self, procurement_no: str) -> list[SpecRecommendation]:
        def _read(conn: Any) -> list[SpecRecommendation]:
            return self._repo.list_active_recommendations(conn, procurement_no)

        return self._repo.run_in_tx(_read)

    def _get_generation_safe(self, procurement_no: str) -> int:
        def _read(conn: Any) -> int:
            return self._repo.get_generation(conn, procurement_no)

        return self._repo.run_in_tx(_read)

    def _build_replay_event(
        self,
        procurement_no: str,
        generation: int,
        evidence: MaterialEvidence,
    ) -> LedgerEvent:
        return self._new_event(
            procurement_no,
            generation,
            EvidenceEventType.IDEMPOTENT_REPLAY,
            related_evidence_id=evidence.evidence_id,
            detail={"evidence_status": evidence.status.value, "idempotency_key": evidence.idempotency_key},
        )

    def _persist_event(self, event: LedgerEvent) -> None:
        def _tx(conn: Any) -> None:
            self._repo.insert_event(conn, event)

        self._repo.run_in_tx(_tx)


def _authority_tier(resolution: Any, request: EvidenceSubmitRequest) -> int:
    # Prefer the dictionary-registered tier of the submitted alias; QA supplements default to tier 2.
    tier = getattr(resolution, "authority_tier", None)
    return int(tier) if isinstance(tier, int) else 2


def _parse_spec_token(raw_spec: str) -> tuple[str | None, str | None]:
    token = str(raw_spec).strip()
    if not token:
        return None, None
    if "|" in token:
        cap_part, neck_part = token.split("|", 1)
        capacity = cap_part.strip().upper() or None
        neck = neck_part.strip() or None
        if capacity == "CAP-UNSPECIFIED":
            capacity = None
        if neck == "NECK-UNSPECIFIED":
            neck = None
        return capacity, neck
    upper = token.upper()
    if upper.endswith(("R", "ML")) and any(ch.isdigit() for ch in token):
        return upper, None
    return None, token
