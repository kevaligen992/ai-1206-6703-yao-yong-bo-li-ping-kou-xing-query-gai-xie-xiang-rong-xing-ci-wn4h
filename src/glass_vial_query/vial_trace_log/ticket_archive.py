"""SQLite WAL ticket repository and atomic JSON export implementation."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from glass_vial_query.core import (
    AtomicExportReceipt,
    VialWalDatabase,
    atomic_write_json,
)
from glass_vial_query.vial_trace_log.contracts import (
    TraceArchiveQuery,
    VialRewriteTicket,
)


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TicketArchiveRepository:
    """Stores and retrieves rewrite tickets inside SQLite WAL tables."""

    def __init__(self, db: VialWalDatabase) -> None:
        self._db = db

    def generate_trace_id(self, query_id: str) -> str:
        short_hex = uuid.uuid4().hex[:10]
        return f"TRC-{query_id}-{short_hex}"

    def now_iso(self) -> str:
        return _utc_stamp()

    def append_ticket(self, ticket: VialRewriteTicket) -> None:
        payload_json = json.dumps(ticket.to_dict(), ensure_ascii=False, sort_keys=True)

        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO vial_rewrite_traces (
                    trace_id, query_id, raw_query, dict_version, config_hash,
                    verdict, is_ood, delamination_blocked, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket.trace_id,
                    ticket.query_id,
                    ticket.raw_query,
                    ticket.dict_version,
                    ticket.config_hash,
                    ticket.verdict,
                    1 if ticket.is_ood else 0,
                    1 if ticket.delamination_blocked else 0,
                    payload_json,
                    ticket.created_at,
                ),
            )

        self._db.execute_immediate(_insert)

    def list_tickets(self, criteria: TraceArchiveQuery) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if criteria.only_blocked:
            clauses.append("(delamination_blocked = 1 OR verdict != 'ALLOWED')")
        if criteria.dict_version is not None:
            clauses.append("dict_version = ?")
            params.append(int(criteria.dict_version))
        if criteria.config_hash:
            clauses.append("config_hash = ?")
            params.append(criteria.config_hash)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT payload_json
            FROM vial_rewrite_traces
            {where_sql}
            ORDER BY rowid DESC
            LIMIT ?
        """
        params.append(max(1, min(500, int(criteria.limit))))
        rows = self._db.query_all(sql, tuple(params))
        return [json.loads(str(row["payload_json"])) for row in rows]

    def export_json(
        self,
        dest_path: Path | str,
        records: list[dict[str, Any]],
        active_config_hash: str,
    ) -> AtomicExportReceipt:
        bundle = {
            "exported_at": _utc_stamp(),
            "active_config_hash": active_config_hash,
            "record_count": len(records),
            "blocked_count": sum(1 for r in records if r.get("verdict") != "ALLOWED"),
            "records": records,
        }
        return atomic_write_json(dest_path, bundle)
