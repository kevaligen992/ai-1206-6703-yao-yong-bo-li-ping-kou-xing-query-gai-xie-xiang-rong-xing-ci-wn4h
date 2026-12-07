"""Public service facade for config-hash-bound rewrite trace archiving and export."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from glass_vial_query.closure_syn_graph.contracts import RewriteTreePlan
from glass_vial_query.core import (
    CacheInvalidationRegistry,
    VialWalDatabase,
    default_export_dir,
)
from glass_vial_query.pharma_compat_gate.contracts import CompatDecision
from glass_vial_query.vial_trace_log.contracts import (
    TraceArchiveQuery,
    TraceExportBundle,
    VialRewriteTicket,
)
from glass_vial_query.vial_trace_log.ticket_archive import TicketArchiveRepository


class VialTraceLogService:
    """Manages rewrite trace persistence, view cache invalidation, and atomic JSON export."""

    def __init__(
        self,
        db: VialWalDatabase,
        registry: CacheInvalidationRegistry | None = None,
        initial_config_hash: str = "",
    ) -> None:
        self._lock = threading.RLock()
        self._db = db
        self._repo = TicketArchiveRepository(db)
        self._registry = registry
        self._active_hash = initial_config_hash
        self._view_cache: dict[tuple[str, int, bool, int | None], tuple[dict[str, Any], ...]] = {}
        if self._registry is not None:
            self._registry.register("vial_trace_log", self.invalidate_cache)

    @property
    def active_config_hash(self) -> str:
        with self._lock:
            return self._active_hash

    @property
    def cache_size(self) -> int:
        with self._lock:
            return len(self._view_cache)

    def invalidate_cache(self, new_config_hash: str, new_version: int = 0) -> int:
        with self._lock:
            evicted = len(self._view_cache)
            self._view_cache.clear()
            self._active_hash = new_config_hash
            return evicted

    def record_rewrite_trace(
        self,
        *,
        query_id: str,
        raw_query: str,
        dict_version: int,
        config_hash: str,
        canonical_grade: str,
        rewrite_plan: RewriteTreePlan,
        compat_decision: CompatDecision,
        calibration_dict: dict[str, Any],
    ) -> VialRewriteTicket:
        with self._lock:
            ticket = VialRewriteTicket.from_components(
                trace_id=self._repo.generate_trace_id(query_id),
                query_id=query_id,
                raw_query=raw_query,
                dict_version=dict_version,
                config_hash=config_hash,
                canonical_grade=canonical_grade,
                rewrite_plan=rewrite_plan,
                compat_decision=compat_decision,
                calibration_dict=calibration_dict,
                created_at=self._repo.now_iso(),
            )
            self._repo.append_ticket(ticket)
            self._view_cache.clear()
            if config_hash:
                self._active_hash = config_hash
            return ticket

    def fetch_traces(
        self,
        *,
        limit: int = 20,
        only_blocked: bool = False,
        dict_version: int | None = None,
        export_path: Path | str | None = None,
    ) -> TraceExportBundle:
        with self._lock:
            cache_key = (self._active_hash, limit, only_blocked, dict_version)
            cache_hit = False
            if cache_key in self._view_cache and (
                self._registry is None or self._registry.is_fresh("vial_trace_log", self._active_hash)
            ):
                records = self._view_cache[cache_key]
                cache_hit = True
            else:
                criteria = TraceArchiveQuery(
                    limit=limit,
                    only_blocked=only_blocked,
                    dict_version=dict_version,
                )
                records = tuple(self._repo.list_tickets(criteria))
                self._view_cache[cache_key] = records

            receipt_path = export_path if export_path is not None else (default_export_dir() / "vial_traces_latest.json")
            receipt = self._repo.export_json(receipt_path, list(records), self._active_hash)
            blocked_count = sum(1 for item in records if item.get("verdict") != "ALLOWED")
            db_warnings = self._db.status().warnings
            combined_warnings = tuple(dict.fromkeys(db_warnings + receipt.warnings))

            return TraceExportBundle(
                active_config_hash=self._active_hash,
                record_count=len(records),
                blocked_count=blocked_count,
                storage_mode=receipt.storage_mode if receipt.warnings else self._db.status().storage_mode,
                written_path=receipt.written_path,
                checksum_sha256=receipt.checksum_sha256,
                warnings=combined_warnings,
                cache_hit=cache_hit,
                records=records,
            )
