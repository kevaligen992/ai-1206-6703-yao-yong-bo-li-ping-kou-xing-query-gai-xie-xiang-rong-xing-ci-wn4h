"""SQLite WAL BEGIN IMMEDIATE optimistic version manager for hot dictionary updates."""

from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from glass_vial_query.core import (
    StaleDictionaryVersionError,
    VialQueryError,
    VialWalDatabase,
    compute_config_hash,
)
from glass_vial_query.vial_dict_store.contracts import (
    DictionaryPublishRequest,
    DictionaryRollbackRequest,
    DictionarySnapshot,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def merge_rules_payload(
    base_rules: dict[str, Any],
    ph_rules: dict[str, dict[str, Any]],
    extra_synonyms: tuple[dict[str, Any], ...],
) -> dict[str, Any]:
    merged = copy.deepcopy(base_rules)
    for grade in merged.get("glass_grades", []):
        cid = str(grade.get("canonical_id", ""))
        if cid in ph_rules:
            ov = ph_rules[cid]
            for key in ("ph_min", "ph_max", "supports_lyophilization", "supports_autoclave_121c"):
                if key in ov:
                    grade[key] = ov[key]
    if extra_synonyms:
        base_syn = list(merged.get("closure_synonyms", []))
        base_syn.extend(copy.deepcopy(list(extra_synonyms)))
        merged["closure_synonyms"] = base_syn
    return merged


class DictVersionRepository:
    """Manages versioned dictionary snapshots inside SQLite WAL BEGIN IMMEDIATE transactions."""

    def __init__(self, db: VialWalDatabase, base_rules: dict[str, Any]) -> None:
        self._db = db
        self._base_rules = copy.deepcopy(base_rules)
        self._ensure_seeded()

    def _ensure_seeded(self) -> None:
        def _seed(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT active_version, active_config_hash FROM vial_dict_state WHERE state_key = 'current'"
            ).fetchone()
            if row is not None:
                return
            initial_hash = compute_config_hash(self._base_rules)
            now = _utc_now()
            rules_json = json.dumps(self._base_rules, ensure_ascii=False, sort_keys=True)
            conn.execute(
                """
                INSERT INTO vial_dict_versions (version, config_hash, operator, change_note, rules_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (1, initial_hash, "system_seed", "Initial pharmacopoeia compatibility rules", rules_json, now),
            )
            conn.execute(
                """
                INSERT INTO vial_dict_state (state_key, active_version, active_config_hash, updated_at)
                VALUES ('current', 1, ?, ?)
                """,
                (initial_hash, now),
            )

        self._db.execute_immediate(_seed)

    def current_snapshot(self) -> DictionarySnapshot:
        row = self._db.query_one(
            """
            SELECT v.version, v.config_hash, v.operator, v.change_note, v.rules_json, v.created_at
            FROM vial_dict_state s
            JOIN vial_dict_versions v ON s.active_version = v.version
            WHERE s.state_key = 'current'
            """
        )
        if row is None:
            raise VialQueryError("ERR_MISSING_ACTIVE_DICT", "Active dictionary state row missing")
        return DictionarySnapshot(
            version=int(row["version"]),
            config_hash=str(row["config_hash"]),
            operator=str(row["operator"]),
            change_note=str(row["change_note"]),
            rules_payload=json.loads(str(row["rules_json"])),
            created_at=str(row["created_at"]),
        )

    def list_history(self) -> list[DictionarySnapshot]:
        rows = self._db.query_all(
            "SELECT version, config_hash, operator, change_note, rules_json, created_at "
            "FROM vial_dict_versions ORDER BY version ASC"
        )
        return [
            DictionarySnapshot(
                version=int(r["version"]),
                config_hash=str(r["config_hash"]),
                operator=str(r["operator"]),
                change_note=str(r["change_note"]),
                rules_payload=json.loads(str(r["rules_json"])),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def publish(self, req: DictionaryPublishRequest) -> tuple[int, DictionarySnapshot]:
        merged = merge_rules_payload(self._base_rules, req.ph_rules, req.extra_synonyms)
        new_hash = compute_config_hash(merged)
        rules_json = json.dumps(merged, ensure_ascii=False, sort_keys=True)
        now = _utc_now()

        def _tx(conn: sqlite3.Connection) -> tuple[int, DictionarySnapshot]:
            state_row = conn.execute(
                "SELECT active_version FROM vial_dict_state WHERE state_key = 'current'"
            ).fetchone()
            if state_row is None:
                raise VialQueryError("ERR_MISSING_ACTIVE_DICT", "Dictionary state not initialized")
            active_ver = int(state_row["active_version"])
            if active_ver != req.expected_version:
                raise StaleDictionaryVersionError(
                    "ERR_STALE_DICT_VERSION",
                    f"Optimistic lock conflict: expected version {req.expected_version}, active is {active_ver}",
                    {"expected_version": req.expected_version, "active_version": active_ver},
                )
            max_row = conn.execute("SELECT COALESCE(MAX(version), 0) AS max_v FROM vial_dict_versions").fetchone()
            next_ver = int(max_row["max_v"]) + 1
            conn.execute(
                """
                INSERT INTO vial_dict_versions (version, config_hash, operator, change_note, rules_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (next_ver, new_hash, req.operator, req.change_note, rules_json, now),
            )
            conn.execute(
                """
                UPDATE vial_dict_state
                SET active_version = ?, active_config_hash = ?, updated_at = ?
                WHERE state_key = 'current'
                """,
                (next_ver, new_hash, now),
            )
            snap = DictionarySnapshot(
                version=next_ver,
                config_hash=new_hash,
                operator=req.operator,
                change_note=req.change_note,
                rules_payload=merged,
                created_at=now,
            )
            return active_ver, snap

        return self._db.execute_immediate(_tx)

    def rollback(self, req: DictionaryRollbackRequest) -> tuple[int, DictionarySnapshot]:
        now = _utc_now()

        def _tx(conn: sqlite3.Connection) -> tuple[int, DictionarySnapshot]:
            state_row = conn.execute(
                "SELECT active_version FROM vial_dict_state WHERE state_key = 'current'"
            ).fetchone()
            if state_row is None:
                raise VialQueryError("ERR_MISSING_ACTIVE_DICT", "Dictionary state not initialized")
            active_ver = int(state_row["active_version"])
            if active_ver != req.expected_version:
                raise StaleDictionaryVersionError(
                    "ERR_STALE_DICT_VERSION",
                    f"Optimistic lock conflict on rollback: expected {req.expected_version}, active is {active_ver}",
                    {"expected_version": req.expected_version, "active_version": active_ver},
                )
            target_row = conn.execute(
                "SELECT version, config_hash, operator, change_note, rules_json, created_at "
                "FROM vial_dict_versions WHERE version = ?",
                (req.target_version,),
            ).fetchone()
            if target_row is None:
                raise VialQueryError(
                    "ERR_UNKNOWN_DICT_VERSION",
                    f"Target rollback version {req.target_version} does not exist",
                    {"target_version": req.target_version},
                )
            target_hash = str(target_row["config_hash"])
            conn.execute(
                """
                UPDATE vial_dict_state
                SET active_version = ?, active_config_hash = ?, updated_at = ?
                WHERE state_key = 'current'
                """,
                (req.target_version, target_hash, now),
            )
            snap = DictionarySnapshot(
                version=int(target_row["version"]),
                config_hash=target_hash,
                operator=str(target_row["operator"]),
                change_note=str(target_row["change_note"]),
                rules_payload=json.loads(str(target_row["rules_json"])),
                created_at=str(target_row["created_at"]),
            )
            return active_ver, snap

        return self._db.execute_immediate(_tx)
