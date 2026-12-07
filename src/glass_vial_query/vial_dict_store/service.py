"""Public service facade for dictionary versioning and cross-module cache invalidation."""

from __future__ import annotations

import threading
from typing import Any

from glass_vial_query.closure_syn_graph.service import ClosureSynGraphService
from glass_vial_query.core import (
    CacheInvalidationRegistry,
    VialWalDatabase,
    load_json_config,
)
from glass_vial_query.pharma_compat_gate.service import PharmaCompatGateService
from glass_vial_query.vial_dict_store.contracts import (
    DictionaryPublishRequest,
    DictionaryRollbackRequest,
    DictionarySnapshot,
    PropagationReceipt,
)
from glass_vial_query.vial_dict_store.dict_version_manager import DictVersionRepository
from glass_vial_query.vial_trace_log.service import VialTraceLogService


class VialDictStoreService:
    """Coordinates SQLite WAL dictionary versions and propagates config_hash invalidation."""

    def __init__(
        self,
        db: VialWalDatabase,
        registry: CacheInvalidationRegistry,
        *,
        base_rules: dict[str, Any] | None = None,
        syn_graph: ClosureSynGraphService | None = None,
        compat_gate: PharmaCompatGateService | None = None,
        trace_log: VialTraceLogService | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._base_rules = base_rules if base_rules is not None else load_json_config("vial_compat_rules.json")
        self._db = db
        self._registry = registry
        self._repo = DictVersionRepository(db, self._base_rules)
        self._syn_graph = syn_graph
        self._compat_gate = compat_gate
        self._trace_log = trace_log
        current = self._repo.current_snapshot()
        self._propagate(current, reason="bootstrap")

    def _propagate(self, snapshot: DictionarySnapshot, reason: str) -> tuple[str, ...]:
        notified = list(self._registry.notify(snapshot.config_hash, snapshot.version, reason=reason))
        ph_overrides: dict[str, dict[str, Any]] = {}
        for item in snapshot.rules_payload.get("glass_grades", []):
            cid = str(item.get("canonical_id", ""))
            if cid:
                ph_overrides[cid] = {
                    "ph_min": item.get("ph_min"),
                    "ph_max": item.get("ph_max"),
                    "supports_lyophilization": item.get("supports_lyophilization"),
                    "supports_autoclave_121c": item.get("supports_autoclave_121c"),
                }

        if self._syn_graph is not None:
            self._syn_graph.invalidate_cache(
                snapshot.config_hash,
                snapshot.version,
                updated_synonyms=list(snapshot.rules_payload.get("closure_synonyms", [])),
            )
            if "closure_syn_graph" not in notified:
                notified.append("closure_syn_graph")

        if self._compat_gate is not None:
            self._compat_gate.invalidate_cache(
                snapshot.config_hash,
                snapshot.version,
                ph_overrides=ph_overrides,
            )
            if "pharma_compat_gate" not in notified:
                notified.append("pharma_compat_gate")

        if self._trace_log is not None:
            self._trace_log.invalidate_cache(snapshot.config_hash, snapshot.version)
            if "vial_trace_log" not in notified:
                notified.append("vial_trace_log")

        return tuple(notified)

    def current_snapshot(self) -> DictionarySnapshot:
        with self._lock:
            return self._repo.current_snapshot()

    def list_history(self) -> list[DictionarySnapshot]:
        with self._lock:
            return self._repo.list_history()

    def publish(self, request: DictionaryPublishRequest) -> PropagationReceipt:
        with self._lock:
            prev_version, snap = self._repo.publish(request)
            invalidated = self._propagate(snap, reason="publish")
            return PropagationReceipt(
                action="publish",
                active_version=snap.version,
                active_config_hash=snap.config_hash,
                previous_version=prev_version,
                invalidated_modules=invalidated,
                snapshot=snap,
            )

    def rollback(self, request: DictionaryRollbackRequest) -> PropagationReceipt:
        with self._lock:
            prev_version, snap = self._repo.rollback(request)
            invalidated = self._propagate(snap, reason="rollback")
            return PropagationReceipt(
                action="rollback",
                active_version=snap.version,
                active_config_hash=snap.config_hash,
                previous_version=prev_version,
                invalidated_modules=invalidated,
                snapshot=snap,
            )
