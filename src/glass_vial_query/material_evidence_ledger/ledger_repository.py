"""SQLite WAL persistence for the procurement material evidence ledger.

All mutations run inside ``BEGIN IMMEDIATE`` transactions (serialized by the WAL writer lock),
so concurrent rewrites and late-arriving evidence submissions are totally ordered.  Rows are
append-only: evidence may only transition ACTIVE -> WITHDRAWN and recommendations
ACTIVE -> INVALIDATED.  Neither transition is reversible, which makes resurrection of an
invalidated recommendation id structurally impossible.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from glass_vial_query.core import VialWalDatabase
from glass_vial_query.material_evidence_ledger.contracts import (
    EvidenceStatus,
    EvidenceEventType,
    LedgerEvent,
    MaterialEvidence,
    MaterialVerdict,
    RecommendationStatus,
    SpecRecommendation,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MaterialLedgerRepository:
    """Append-only evidence / recommendation repository guarded by WAL write transactions."""

    def __init__(self, db: VialWalDatabase) -> None:
        self._db = db

    # ------------------------------------------------------------------ IDs
    def new_evidence_id(self, procurement_no: str) -> str:
        return f"EV-{procurement_no}-{uuid.uuid4().hex[:10]}"

    def new_recommendation_id(self, procurement_no: str, spec_key: str, generation: int) -> str:
        # Deterministic per (procurement, spec, generation) but collision-proof via uuid suffix.
        spec_token = "".join(ch if ch.isalnum() else "_" for ch in spec_key)[:24] or "SPEC"
        return f"RC-{procurement_no}-G{generation:04d}-{spec_token}-{uuid.uuid4().hex[:8]}"

    def new_event_id(self) -> str:
        return f"LE-{uuid.uuid4().hex[:12]}"

    # ------------------------------------------------------------ transactions
    def run_in_tx(self, fn: Any) -> Any:
        return self._db.execute_immediate(fn)

    # ------------------------------------------------------------ ledger state
    def get_generation(self, conn: sqlite3.Connection, procurement_no: str) -> int:
        row = conn.execute(
            "SELECT current_generation FROM procurement_ledger_state WHERE procurement_no = ?",
            (procurement_no,),
        ).fetchone()
        return int(row["current_generation"]) if row is not None else 0

    def bump_generation(self, conn: sqlite3.Connection, procurement_no: str) -> int:
        next_generation = self.get_generation(conn, procurement_no) + 1
        conn.execute(
            """
            INSERT INTO procurement_ledger_state (procurement_no, current_generation, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(procurement_no) DO UPDATE SET
                current_generation = excluded.current_generation,
                updated_at = excluded.updated_at
            """,
            (procurement_no, next_generation, utc_now_iso()),
        )
        return next_generation

    # -------------------------------------------------------------- evidence CR(U)D
    def find_idempotent_evidence(
        self, procurement_no: str, idempotency_key: str
    ) -> MaterialEvidence | None:
        if not idempotency_key:
            return None
        row = self._db.query_one(
            "SELECT * FROM material_evidence WHERE procurement_no = ? AND idempotency_key = ?",
            (procurement_no, idempotency_key),
        )
        return self._row_to_evidence(row) if row is not None else None

    def get_evidence(self, evidence_id: str) -> MaterialEvidence | None:
        row = self._db.query_one("SELECT * FROM material_evidence WHERE evidence_id = ?", (evidence_id,))
        return self._row_to_evidence(row) if row is not None else None

    def insert_evidence(self, conn: sqlite3.Connection, evidence: MaterialEvidence) -> None:
        conn.execute(
            """
            INSERT INTO material_evidence (
                evidence_id, procurement_no, grade_alias, canonical_id, hydrolytic_class,
                authority_tier, doc_ref, applicable_specs_json, status, idempotency_key,
                created_at, withdrawn_at, withdrawal_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evidence.evidence_id,
                evidence.procurement_no,
                evidence.grade_alias,
                evidence.canonical_id,
                evidence.hydrolytic_class,
                evidence.authority_tier,
                evidence.doc_ref,
                json.dumps(list(evidence.applicable_specs), ensure_ascii=False, sort_keys=True),
                evidence.status.value,
                evidence.idempotency_key,
                evidence.created_at,
                evidence.withdrawn_at,
                evidence.withdrawal_reason,
            ),
        )

    def mark_evidence_withdrawn(
        self,
        conn: sqlite3.Connection,
        evidence_id: str,
        reason: str,
        withdrawn_at: str,
    ) -> None:
        cur = conn.execute(
            """
            UPDATE material_evidence
            SET status = ?, withdrawn_at = ?, withdrawal_reason = ?
            WHERE evidence_id = ? AND status = ?
            """,
            (EvidenceStatus.WITHDRAWN.value, withdrawn_at, reason, evidence_id, EvidenceStatus.ACTIVE.value),
        )
        if cur.rowcount != 1:
            # Defensive guard: withdrawal is a one-way transition, double withdraw must not mutate.
            raise sqlite3.IntegrityError(
                f"evidence {evidence_id} is not ACTIVE; withdrawal transition rejected"
            )

    def list_active_evidence(self, conn: sqlite3.Connection, procurement_no: str) -> list[MaterialEvidence]:
        rows = conn.execute(
            "SELECT * FROM material_evidence WHERE procurement_no = ? AND status = ? ORDER BY created_at, evidence_id",
            (procurement_no, EvidenceStatus.ACTIVE.value),
        ).fetchall()
        return [self._row_to_evidence(row) for row in rows]

    def list_evidence(self, procurement_no: str) -> list[MaterialEvidence]:
        rows = self._db.query_all(
            "SELECT * FROM material_evidence WHERE procurement_no = ? ORDER BY rowid",
            (procurement_no,),
        )
        return [self._row_to_evidence(row) for row in rows]

    # ------------------------------------------------------------ recommendations
    def insert_recommendation(self, conn: sqlite3.Connection, rec: SpecRecommendation) -> None:
        conn.execute(
            """
            INSERT INTO spec_recommendations (
                recommendation_id, procurement_no, spec_key, status, verdict, canonical_id,
                hydrolytic_class, basis_evidence_ids_json, generation, config_hash,
                compat_decision_json, created_at, invalidated_at, invalidation_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.recommendation_id,
                rec.procurement_no,
                rec.spec_key,
                rec.status.value,
                rec.verdict.value,
                rec.canonical_id,
                rec.hydrolytic_class,
                json.dumps(list(rec.basis_evidence_ids), ensure_ascii=False, sort_keys=True),
                rec.generation,
                rec.config_hash,
                json.dumps(rec.compat_decision_dict, ensure_ascii=False, sort_keys=True),
                rec.created_at,
                rec.invalidated_at,
                rec.invalidation_reason,
            ),
        )

    def invalidate_active_recommendations(
        self,
        conn: sqlite3.Connection,
        procurement_no: str,
        spec_keys: set[str] | None,
        reason: str,
        invalidated_at: str,
    ) -> list[str]:
        """One-way ACTIVE -> INVALIDATED transition; invalidated rows can never return to ACTIVE."""
        if spec_keys is not None:
            placeholders = ",".join("?" for _ in spec_keys)
            rows = conn.execute(
                f"""
                SELECT recommendation_id FROM spec_recommendations
                WHERE procurement_no = ? AND status = ? AND spec_key IN ({placeholders})
                """,
                [procurement_no, RecommendationStatus.ACTIVE.value, *sorted(spec_keys)],
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT recommendation_id FROM spec_recommendations WHERE procurement_no = ? AND status = ?",
                (procurement_no, RecommendationStatus.ACTIVE.value),
            ).fetchall()
        ids = [str(r["recommendation_id"]) for r in rows]
        for recommendation_id in ids:
            conn.execute(
                """
                UPDATE spec_recommendations
                SET status = ?, invalidated_at = ?, invalidation_reason = ?
                WHERE recommendation_id = ? AND status = ?
                """,
                (
                    RecommendationStatus.INVALIDATED.value,
                    invalidated_at,
                    reason,
                    recommendation_id,
                    RecommendationStatus.ACTIVE.value,
                ),
            )
        return ids

    def get_recommendation(self, recommendation_id: str) -> SpecRecommendation | None:
        row = self._db.query_one(
            "SELECT * FROM spec_recommendations WHERE recommendation_id = ?",
            (recommendation_id,),
        )
        return self._row_to_recommendation(row) if row is not None else None

    def list_active_recommendations(
        self, conn: sqlite3.Connection, procurement_no: str
    ) -> list[SpecRecommendation]:
        rows = conn.execute(
            """
            SELECT * FROM spec_recommendations
            WHERE procurement_no = ? AND status = ?
            ORDER BY spec_key, recommendation_id
            """,
            (procurement_no, RecommendationStatus.ACTIVE.value),
        ).fetchall()
        return [self._row_to_recommendation(row) for row in rows]

    def list_recommendations(self, procurement_no: str) -> list[SpecRecommendation]:
        rows = self._db.query_all(
            "SELECT * FROM spec_recommendations WHERE procurement_no = ? ORDER BY rowid",
            (procurement_no,),
        )
        return [self._row_to_recommendation(row) for row in rows]

    # -------------------------------------------------------------------- events
    def insert_event(self, conn: sqlite3.Connection, event: LedgerEvent) -> None:
        conn.execute(
            """
            INSERT INTO ledger_events (
                event_id, procurement_no, event_type, generation,
                related_evidence_id, related_recommendation_id, detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.procurement_no,
                event.event_type.value,
                event.generation,
                event.related_evidence_id,
                event.related_recommendation_id,
                json.dumps(event.detail, ensure_ascii=False, sort_keys=True),
                event.created_at,
            ),
        )

    def list_events(self, procurement_no: str) -> list[LedgerEvent]:
        rows = self._db.query_all(
            "SELECT * FROM ledger_events WHERE procurement_no = ? ORDER BY rowid",
            (procurement_no,),
        )
        return [self._row_to_event(row) for row in rows]

    # ------------------------------------------------------------------ mappers
    @staticmethod
    def _row_to_evidence(row: sqlite3.Row) -> MaterialEvidence:
        return MaterialEvidence(
            evidence_id=str(row["evidence_id"]),
            procurement_no=str(row["procurement_no"]),
            grade_alias=str(row["grade_alias"]),
            canonical_id=str(row["canonical_id"]),
            hydrolytic_class=int(row["hydrolytic_class"]),
            authority_tier=int(row["authority_tier"]),
            doc_ref=str(row["doc_ref"]),
            applicable_specs=tuple(json.loads(str(row["applicable_specs_json"]))),
            status=EvidenceStatus(str(row["status"])),
            idempotency_key=str(row["idempotency_key"]),
            created_at=str(row["created_at"]),
            withdrawn_at=row["withdrawn_at"],
            withdrawal_reason=row["withdrawal_reason"],
        )

    @staticmethod
    def _row_to_recommendation(row: sqlite3.Row) -> SpecRecommendation:
        return SpecRecommendation(
            recommendation_id=str(row["recommendation_id"]),
            procurement_no=str(row["procurement_no"]),
            spec_key=str(row["spec_key"]),
            status=RecommendationStatus(str(row["status"])),
            verdict=MaterialVerdict(str(row["verdict"])),
            canonical_id=row["canonical_id"],
            hydrolytic_class=None if row["hydrolytic_class"] is None else int(row["hydrolytic_class"]),
            basis_evidence_ids=tuple(json.loads(str(row["basis_evidence_ids_json"]))),
            generation=int(row["generation"]),
            config_hash=str(row["config_hash"]),
            compat_decision_dict=json.loads(str(row["compat_decision_json"])),
            created_at=str(row["created_at"]),
            invalidated_at=row["invalidated_at"],
            invalidation_reason=row["invalidation_reason"],
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> LedgerEvent:
        return LedgerEvent(
            event_id=str(row["event_id"]),
            procurement_no=str(row["procurement_no"]),
            event_type=EvidenceEventType(str(row["event_type"])),
            generation=int(row["generation"]),
            related_evidence_id=row["related_evidence_id"],
            related_recommendation_id=row["related_recommendation_id"],
            detail=json.loads(str(row["detail_json"])),
            created_at=str(row["created_at"]),
        )
