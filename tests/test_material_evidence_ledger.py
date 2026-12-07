"""Tests for the procurement material evidence ledger and generation-fenced recommendations.

Covers the six business invariants:
  1. Rewrite accepts material supplements under the same procurement number and exposes
     the current system-adjudicated recommendation.
  2. Missing material still returns candidates, but no default grade may assert compatibility.
  3. After withdrawing a supplement, specifications with other evidence survive while stale
     recommendations are invalidated and never reused.
  4. Concurrent rewrites and late-arriving evidence cannot resurrect invalidated recommendations.
  5. Retrying the same supplement is idempotent: no duplicate evidence row / credential.
  6. A strong-alkali procurement can be traced from missing evidence -> supplement -> withdrawal
     with every recommendation change backed by auditable events.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from glass_vial_query.borosil_grade_norm.service import GradeNormalizerService
from glass_vial_query.closure_syn_graph.service import ClosureSynGraphService
from glass_vial_query.core import (
    CacheInvalidationRegistry,
    VialQueryError,
    VialWalDatabase,
    load_json_config,
)
from glass_vial_query.material_evidence_ledger import (
    EvidenceStatus,
    EvidenceSubmitRequest,
    EvidenceWithdrawRequest,
    MaterialEvidenceLedgerService,
    MaterialVerdict,
    RecommendationStatus,
    build_spec_key,
)
from glass_vial_query.pharma_compat_gate.service import PharmaCompatGateService


class LedgerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger.sqlite3"
        self.db = VialWalDatabase(self.db_path)
        self.registry = CacheInvalidationRegistry()
        rules = load_json_config("vial_compat_rules.json")
        self.grade_normalizer = GradeNormalizerService(rules)
        self.compat_gate = PharmaCompatGateService(rules, self.registry)
        self.syn_graph = ClosureSynGraphService(registry=self.registry)
        self.ledger = MaterialEvidenceLedgerService(
            self.db,
            grade_normalizer=self.grade_normalizer,
            compat_gate=self.compat_gate,
            syn_graph=self.syn_graph,
            registry=self.registry,
            rules_config=rules,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _alkali_context(self, **overrides):
        ctx = {
            "drug_ph": "9.8",
            "lyophilization": True,
            "autoclave_121c": True,
            "requested_stopper_mm": 20,
        }
        ctx.update(overrides)
        return ctx


class TestMissingMaterialStillYieldsCandidates(LedgerTestBase):
    def test_rewrite_without_evidence_is_unverified_but_keeps_candidates(self) -> None:
        spec_key = build_spec_key("20ML", "20mm压盖")
        adjudication = self.ledger.adjudicate_rewrite(
            procurement_no="PO-NO-EVIDENCE",
            capacity_code="20ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="9.8",
            lyophilization=True,
            autoclave_121c=True,
            candidate_branches=[{"path_terms": ["20ml西林瓶"]}],
        )
        self.assertEqual(adjudication.verdict, MaterialVerdict.MATERIAL_UNVERIFIED)
        self.assertIsNone(adjudication.active_recommendation)
        self.assertIn("ERR_MATERIAL_EVIDENCE_MISSING", adjudication.reason_codes)
        # Candidate branches are still returned for procurement discovery.
        self.assertEqual(len(adjudication.candidate_branches), 1)
        self.assertEqual(adjudication.spec_key, spec_key)
        # No recommendation row may exist while the material is unverified.
        self.assertEqual(self.ledger.list_all_recommendations("PO-NO-EVIDENCE"), ())

    def test_unresolvable_grade_alias_rejected_at_submission(self) -> None:
        with self.assertRaises(VialQueryError) as ctx:
            self.ledger.submit_evidence(
                EvidenceSubmitRequest(
                    procurement_no="PO-BAD-ALIAS",
                    grade_alias="火星特种玻璃",
                    doc_ref="FAKE-001",
                )
            )
        self.assertEqual(ctx.exception.code, "ERR_MATERIAL_GRADE_UNRESOLVABLE")
        self.assertEqual(self.ledger.list_evidence("PO-BAD-ALIAS"), ())


class TestEvidenceSubmissionAndCurrentRecommendation(LedgerTestBase):
    def test_submit_evidence_adjudicates_recommended_spec(self) -> None:
        receipt = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no="PO-STRONG-ALKALI",
                grade_alias="5.0中硼硅",
                doc_ref="COA-TYPE-I-001",
                applicable_specs=("20ML|20mm压盖",),
                idempotency_key="submit-001",
            ),
            spec_context=self._alkali_context(),
        )
        self.assertFalse(receipt.replayed)
        self.assertEqual(receipt.generation, 1)
        self.assertEqual(len(receipt.active_recommendations), 1)
        rec = receipt.active_recommendations[0]
        self.assertEqual(rec.status, RecommendationStatus.ACTIVE)
        self.assertEqual(rec.verdict, MaterialVerdict.RECOMMENDED)
        self.assertEqual(rec.canonical_id, "USP_TYPE_I_BORO_50")
        self.assertEqual(rec.basis_evidence_ids, (receipt.evidence.evidence_id,))

        # The rewrite now sees the evidence and returns the current active recommendation.
        adjudication = self.ledger.adjudicate_rewrite(
            procurement_no="PO-STRONG-ALKALI",
            capacity_code="20ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="9.8",
            lyophilization=True,
            autoclave_121c=True,
        )
        self.assertEqual(adjudication.material_status, "EVIDENCED")
        self.assertEqual(adjudication.verdict, MaterialVerdict.RECOMMENDED)
        self.assertIsNotNone(adjudication.active_recommendation)
        self.assertEqual(adjudication.active_recommendation.recommendation_id, rec.recommendation_id)

    def test_weak_grade_evidence_is_adjudicated_incompatible_for_strong_alkali(self) -> None:
        # Low borosilicate (class 2) cannot survive pH 9.8: evidence exists but verdict is INCOMPATIBLE.
        receipt = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no="PO-WEAK-GLASS",
                grade_alias="低硼硅",
                doc_ref="COA-70-LOW-001",
                applicable_specs=("20ML|20mm压盖",),
            ),
            spec_context=self._alkali_context(),
        )
        rec = receipt.active_recommendations[0]
        self.assertEqual(rec.verdict, MaterialVerdict.INCOMPATIBLE)
        blocking = rec.compat_decision_dict["blocking_codes"]
        self.assertIn("ERR_ALKALINE_DELAMINATION_RISK", blocking)

        adjudication = self.ledger.adjudicate_rewrite(
            procurement_no="PO-WEAK-GLASS",
            capacity_code="20ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="9.8",
            lyophilization=True,
            autoclave_121c=True,
        )
        self.assertEqual(adjudication.verdict, MaterialVerdict.INCOMPATIBLE)
        self.assertEqual(adjudication.active_recommendation.verdict, MaterialVerdict.INCOMPATIBLE)


class TestIdempotentRetry(LedgerTestBase):
    def test_same_idempotency_key_returns_stored_credential_without_duplicate(self) -> None:
        request = EvidenceSubmitRequest(
            procurement_no="PO-IDEM",
            grade_alias="5.0中硼硅",
            doc_ref="COA-IDEM-001",
            applicable_specs=("20ML|20mm压盖",),
            idempotency_key="idem-key-1",
        )
        first = self.ledger.submit_evidence(request, spec_context=self._alkali_context())
        second = self.ledger.submit_evidence(request, spec_context=self._alkali_context())
        third = self.ledger.submit_evidence(request, spec_context=self._alkali_context())

        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertTrue(third.replayed)
        # Exactly one evidence row and one credential id ever minted.
        evidence = self.ledger.list_evidence("PO-IDEM")
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0].evidence_id, first.evidence.evidence_id)
        # Generation must not advance on replay.
        self.assertEqual(first.generation, 1)
        self.assertEqual(second.generation, 1)
        self.assertEqual(third.generation, 1)
        # Replays are recorded as IDEMPOTENT_REPLAY audit events only.
        events = self.ledger.list_events("PO-IDEM")
        replay_events = [e for e in events if e.event_type.value == "IDEMPOTENT_REPLAY"]
        self.assertEqual(len(replay_events), 2)
        self.assertEqual(
            {e.related_evidence_id for e in replay_events},
            {first.evidence.evidence_id},
        )
        # Only one RECOMMENDATION_ADJUDICATED event exists for the single spec.
        adj_events = [e for e in events if e.event_type.value == "RECOMMENDATION_ADJUDICATED"]
        self.assertEqual(len(adj_events), 1)

    def test_withdraw_retry_is_idempotent_and_one_way(self) -> None:
        submitted = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no="PO-WD-IDEM",
                grade_alias="5.0中硼硅",
                doc_ref="COA-WD-1",
                applicable_specs=("20ML|20mm压盖",),
                idempotency_key="wd-submit-1",
            ),
            spec_context=self._alkali_context(),
        )
        evidence_id = submitted.evidence.evidence_id
        first = self.ledger.withdraw_evidence(
            EvidenceWithdrawRequest(evidence_id=evidence_id, reason="supplier certificate void"),
            spec_context=self._alkali_context(),
        )
        second = self.ledger.withdraw_evidence(
            EvidenceWithdrawRequest(evidence_id=evidence_id, reason="supplier certificate void"),
            spec_context=self._alkali_context(),
        )
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(second.evidence.status, EvidenceStatus.WITHDRAWN)
        # No duplicate withdrawal event beyond the first mutation.
        events = self.ledger.list_events("PO-WD-IDEM")
        withdrawals = [e for e in events if e.event_type.value == "EVIDENCE_WITHDRAWN"]
        self.assertEqual(len(withdrawals), 1)

    def test_withdraw_unknown_evidence_raises(self) -> None:
        with self.assertRaises(VialQueryError) as ctx:
            self.ledger.withdraw_evidence(
                EvidenceWithdrawRequest(evidence_id="EV-NEVER-EXISTED", reason="n/a")
            )
        self.assertEqual(ctx.exception.code, "ERR_EVIDENCE_NOT_FOUND")


class TestWithdrawalReAdjudication(LedgerTestBase):
    def _two_spec_setup(self):
        # Two independent certificates covering two specifications of one procurement.
        first = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no="PO-MULTI",
                grade_alias="5.0中硼硅",
                doc_ref="COA-MULTI-1",
                applicable_specs=("20ML|20mm压盖",),
                idempotency_key="multi-1",
            ),
            spec_context=self._alkali_context(),
        )
        second = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no="PO-MULTI",
                grade_alias="中性硼硅",
                doc_ref="COA-MULTI-2",
                applicable_specs=("10R|20mm压盖",),
                idempotency_key="multi-2",
            ),
            spec_context=self._alkali_context(),
        )
        return first, second

    def test_withdraw_one_certificate_keeps_other_spec_recommendation(self) -> None:
        first, second = self._two_spec_setup()
        self.assertEqual(self.ledger.current_generation("PO-MULTI"), 2)
        active_before = {r.spec_key: r for r in self.ledger.list_active_recommendations("PO-MULTI")}
        self.assertEqual(set(active_before), {"20ML|20mm压盖", "10R|20mm压盖"})

        receipt = self.ledger.withdraw_evidence(
            EvidenceWithdrawRequest(
                evidence_id=first.evidence.evidence_id,
                reason="COA-MULTI-1 revoked by supplier",
            ),
            spec_context=self._alkali_context(),
        )
        self.assertEqual(receipt.generation, 3)
        active_after = {r.spec_key: r for r in receipt.active_recommendations}
        # The 10R spec still has its own evidence basis and remains recommendable.
        self.assertIn("10R|20mm压盖", active_after)
        self.assertEqual(
            active_after["10R|20mm压盖"].verdict,
            MaterialVerdict.RECOMMENDED,
        )
        self.assertEqual(
            active_after["10R|20mm压盖"].basis_evidence_ids,
            (second.evidence.evidence_id,),
        )
        # The 20ML spec lost its only certificate: it has no recommendation row and is only
        # recorded as an unverified audit event.
        self.assertNotIn("20ML|20mm压盖", active_after)
        unverified_events = [
            e
            for e in receipt.events
            if e.event_type.value == "REWRITE_ADJUDICATED_UNVERIFIED"
            and e.detail.get("spec_key") == "20ML|20mm压盖"
        ]
        self.assertEqual(len(unverified_events), 1)
        self.assertIn("ERR_MATERIAL_EVIDENCE_MISSING", unverified_events[0].detail["reason_codes"])

    def test_invalidated_recommendation_ids_are_never_resurrected(self) -> None:
        first, _ = self._two_spec_setup()
        rec_20ml_before = next(
            r for r in self.ledger.list_all_recommendations("PO-MULTI") if r.spec_key == "20ML|20mm压盖"
        )
        self.ledger.withdraw_evidence(
            EvidenceWithdrawRequest(evidence_id=first.evidence.evidence_id, reason="revoked"),
            spec_context=self._alkali_context(),
        )
        # The old id is permanently INVALIDATED in the immutable history.
        stale = self.ledger.get_recommendation(rec_20ml_before.recommendation_id)
        self.assertEqual(stale.status, RecommendationStatus.INVALIDATED)
        self.assertIsNotNone(stale.invalidated_at)

        # Re-submit a fresh certificate: re-adjudication mints a NEW recommendation id.
        new_receipt = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no="PO-MULTI",
                grade_alias="5.0中硼硅",
                doc_ref="COA-MULTI-3",
                applicable_specs=("20ML|20mm压盖",),
                idempotency_key="multi-3",
            ),
            spec_context=self._alkali_context(),
        )
        new_rec = next(r for r in new_receipt.active_recommendations if r.spec_key == "20ML|20mm压盖")
        self.assertNotEqual(new_rec.recommendation_id, rec_20ml_before.recommendation_id)
        self.assertEqual(new_rec.status, RecommendationStatus.ACTIVE)
        # The historical invalidated row stays invalidated forever.
        self.assertEqual(
            self.ledger.get_recommendation(rec_20ml_before.recommendation_id).status,
            RecommendationStatus.INVALIDATED,
        )
        all_ids = [r.recommendation_id for r in self.ledger.list_all_recommendations("PO-MULTI")]
        self.assertEqual(len(all_ids), len(set(all_ids)))

    def test_fenced_stale_recommendation_id_rejected_on_rewrite(self) -> None:
        first, _ = self._two_spec_setup()
        stale_id = next(
            r.recommendation_id
            for r in self.ledger.list_all_recommendations("PO-MULTI")
            if r.spec_key == "20ML|20mm压盖"
        )
        self.ledger.withdraw_evidence(
            EvidenceWithdrawRequest(evidence_id=first.evidence.evidence_id, reason="revoked"),
            spec_context=self._alkali_context(),
        )
        with self.assertRaises(VialQueryError) as ctx:
            self.ledger.adjudicate_rewrite(
                procurement_no="PO-MULTI",
                capacity_code="20ML",
                neck_finish="20mm压盖",
                requested_stopper_mm=20,
                drug_ph="9.8",
                presented_recommendation_id=stale_id,
            )
        self.assertEqual(ctx.exception.code, "ERR_STALE_RECOMMENDATION_FENCED")
        # The fencing attempt is itself audited.
        events = self.ledger.list_events("PO-MULTI")
        self.assertTrue(any(e.event_type.value == "FENCED_STALE_RECOMMENDATION" for e in events))


class TestConcurrencyAndLateEvidence(LedgerTestBase):
    def test_concurrent_rewrites_and_late_evidence_never_restore_dead_recommendation(self) -> None:
        procurement_no = "PO-CONCURRENT"
        submit_receipt = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no=procurement_no,
                grade_alias="5.0中硼硅",
                doc_ref="COA-CONC-1",
                applicable_specs=("20ML|20mm压盖",),
                idempotency_key="conc-1",
            ),
            spec_context=self._alkali_context(),
        )
        first_rec_id = submit_receipt.active_recommendations[0].recommendation_id

        # The withdrawal lands first (late-arriving invalidation); afterwards concurrent
        # rewrites race against each other but must all observe the dead recommendation.
        self.ledger.withdraw_evidence(
            EvidenceWithdrawRequest(
                evidence_id=submit_receipt.evidence.evidence_id,
                reason="late certificate withdrawal",
            ),
            spec_context=self._alkali_context(),
        )
        self.assertEqual(
            self.ledger.get_recommendation(first_rec_id).status,
            RecommendationStatus.INVALIDATED,
        )

        errors: list[Exception] = []
        start_barrier = threading.Barrier(8)

        def worker(worker_id: int) -> None:
            try:
                start_barrier.wait(timeout=10)
                if worker_id % 2 == 0:
                    # Half the workers keep presenting the ORIGINAL (now dead) recommendation id.
                    try:
                        self.ledger.adjudicate_rewrite(
                            procurement_no=procurement_no,
                            capacity_code="20ML",
                            neck_finish="20mm压盖",
                            requested_stopper_mm=20,
                            drug_ph="9.8",
                            lyophilization=True,
                            autoclave_121c=True,
                            presented_recommendation_id=first_rec_id,
                        )
                        errors.append(AssertionError("stale recommendation should have been fenced"))
                    except VialQueryError as exc:
                        if exc.code != "ERR_STALE_RECOMMENDATION_FENCED":
                            errors.append(exc)
                else:
                    # The other half performs normal reads; they must never return the dead id.
                    adjudication = self.ledger.adjudicate_rewrite(
                        procurement_no=procurement_no,
                        capacity_code="20ML",
                        neck_finish="20mm压盖",
                        requested_stopper_mm=20,
                        drug_ph="9.8",
                        lyophilization=True,
                        autoclave_121c=True,
                    )
                    if (
                        adjudication.active_recommendation is not None
                        and adjudication.active_recommendation.recommendation_id == first_rec_id
                    ):
                        errors.append(AssertionError("dead recommendation id resurrected"))
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, [])
        # The original recommendation remains permanently invalidated.
        self.assertEqual(
            self.ledger.get_recommendation(first_rec_id).status,
            RecommendationStatus.INVALIDATED,
        )
        # After withdrawal the spec is unverified and no active recommendation exists for it.
        self.assertEqual(list(self.ledger.list_active_recommendations(procurement_no)), [])
        # A subsequent late evidence record creates a new generation and a brand new id.
        late = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no=procurement_no,
                grade_alias="5.0中硼硅",
                doc_ref="COA-CONC-LATE",
                applicable_specs=("20ML|20mm压盖",),
                idempotency_key="conc-late",
            ),
            spec_context=self._alkali_context(),
        )
        self.assertGreater(late.generation, submit_receipt.generation)
        self.assertNotEqual(late.active_recommendations[0].recommendation_id, first_rec_id)
        self.assertEqual(
            self.ledger.get_recommendation(first_rec_id).status,
            RecommendationStatus.INVALIDATED,
        )

    def test_generation_monotonic_under_serialized_mutations(self) -> None:
        procurement_no = "PO-GEN"
        r1 = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no=procurement_no,
                grade_alias="5.0中硼硅",
                doc_ref="G1",
                applicable_specs=("20ML|20mm压盖",),
                idempotency_key="g1",
            ),
            spec_context=self._alkali_context(),
        )
        r2 = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no=procurement_no,
                grade_alias="中性硼硅",
                doc_ref="G2",
                applicable_specs=("10R|20mm压盖",),
                idempotency_key="g2",
            ),
            spec_context=self._alkali_context(),
        )
        r3 = self.ledger.withdraw_evidence(
            EvidenceWithdrawRequest(evidence_id=r1.evidence.evidence_id, reason="x"),
            spec_context=self._alkali_context(),
        )
        self.assertLess(r1.generation, r2.generation)
        self.assertLess(r2.generation, r3.generation)
        self.assertEqual(self.ledger.current_generation(procurement_no), 3)


class TestStrongAlkaliLifecycleTraceability(LedgerTestBase):
    def test_strong_alkali_procurement_full_lifecycle_is_auditable(self) -> None:
        procurement_no = "PO-ALKALI-2026-09"

        # Stage 1: query before any certificate -> unverified, candidates retained.
        missing = self.ledger.adjudicate_rewrite(
            procurement_no=procurement_no,
            capacity_code="20ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="10.2",
            lyophilization=True,
            autoclave_121c=True,
            candidate_branches=[{"path_terms": ["20ml西林瓶"]}, {"path_terms": ["20mm压盖"]}],
        )
        self.assertEqual(missing.verdict, MaterialVerdict.MATERIAL_UNVERIFIED)
        self.assertEqual(len(missing.candidate_branches), 2)

        # Stage 2: supplement a Class 1 borosilicate certificate -> RECOMMENDED.
        submitted = self.ledger.submit_evidence(
            EvidenceSubmitRequest(
                procurement_no=procurement_no,
                grade_alias="USP Type I",
                doc_ref="COA-ALKALI-CLASS1",
                applicable_specs=("20ML|20mm压盖",),
                idempotency_key="alkali-cert-1",
            ),
            spec_context=self._alkali_context(drug_ph="10.2"),
        )
        rec_g1 = submitted.active_recommendations[0]
        self.assertEqual(rec_g1.verdict, MaterialVerdict.RECOMMENDED)
        self.assertEqual(rec_g1.canonical_id, "USP_TYPE_I_BORO_50")

        evidenced = self.ledger.adjudicate_rewrite(
            procurement_no=procurement_no,
            capacity_code="20ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="10.2",
            lyophilization=True,
            autoclave_121c=True,
        )
        self.assertEqual(evidenced.verdict, MaterialVerdict.RECOMMENDED)
        self.assertEqual(
            evidenced.active_recommendation.recommendation_id,
            rec_g1.recommendation_id,
        )

        # Stage 3: withdraw the certificate -> the old recommendation is invalidated and the
        # spec returns to unverified; nothing is silently reused.
        withdrawal = self.ledger.withdraw_evidence(
            EvidenceWithdrawRequest(
                evidence_id=submitted.evidence.evidence_id,
                reason="certificate authority withdrew endorsement",
            ),
            spec_context=self._alkali_context(drug_ph="10.2"),
        )
        self.assertIn(rec_g1.recommendation_id, withdrawal.invalidated_recommendation_ids)
        # No new recommendation row is minted for the now-unverified spec.
        self.assertEqual(
            [r for r in withdrawal.active_recommendations if r.spec_key == "20ML|20mm压盖"],
            [],
        )
        unverified_events = [
            e
            for e in withdrawal.events
            if e.event_type.value == "REWRITE_ADJUDICATED_UNVERIFIED"
            and e.detail.get("spec_key") == "20ML|20mm压盖"
        ]
        self.assertEqual(len(unverified_events), 1)

        after_withdraw = self.ledger.adjudicate_rewrite(
            procurement_no=procurement_no,
            capacity_code="20ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="10.2",
            lyophilization=True,
            autoclave_121c=True,
        )
        self.assertEqual(after_withdraw.verdict, MaterialVerdict.MATERIAL_UNVERIFIED)

        # Stage 4: audit trail connects every recommendation change to its evidence basis.
        events = self.ledger.list_events(procurement_no)
        event_types = [e.event_type.value for e in events]
        self.assertIn("REWRITE_ADJUDICATED_UNVERIFIED", event_types)
        self.assertIn("EVIDENCE_SUBMITTED", event_types)
        self.assertIn("EVIDENCE_WITHDRAWN", event_types)
        self.assertIn("RECOMMENDATION_INVALIDATED", event_types)
        self.assertIn("RECOMMENDATION_ADJUDICATED", event_types)

        history = self.ledger.list_all_recommendations(procurement_no)
        # Only one real recommendation row exists (generation 1); unverified state is event-only.
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].recommendation_id, rec_g1.recommendation_id)
        self.assertEqual(history[0].status, RecommendationStatus.INVALIDATED)
        self.assertEqual(len({r.recommendation_id for r in history}), len(history))

        # The invalidation event references the exact dead recommendation id.
        invalidation_events = [
            e for e in events if e.event_type.value == "RECOMMENDATION_INVALIDATED"
        ]
        self.assertIn(
            rec_g1.recommendation_id,
            {e.related_recommendation_id for e in invalidation_events},
        )
        # Evidence row is retained in withdrawn state for the audit trail.
        evidence = self.ledger.get_evidence(submitted.evidence.evidence_id)
        self.assertEqual(evidence.status, EvidenceStatus.WITHDRAWN)
        self.assertEqual(evidence.withdrawal_reason, "certificate authority withdrew endorsement")


if __name__ == "__main__":
    unittest.main()
