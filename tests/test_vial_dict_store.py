"""Unit tests for SQLite WAL dictionary publishing, optimistic locking, rollback, and propagation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from glass_vial_query.closure_syn_graph import ClosureSynGraphService
from glass_vial_query.core import (
    CacheInvalidationRegistry,
    StaleDictionaryVersionError,
    VialQueryError,
    VialWalDatabase,
)
from glass_vial_query.pharma_compat_gate import CompatVerdict, PharmaCompatGateService
from glass_vial_query.vial_dict_store import (
    DictionaryPublishRequest,
    DictionaryRollbackRequest,
    VialDictStoreService,
)
from glass_vial_query.vial_trace_log import VialTraceLogService


class TestVialDictStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dict_wal.sqlite3"
        self.db = VialWalDatabase(self.db_path)
        self.registry = CacheInvalidationRegistry()
        self.syn_graph = ClosureSynGraphService(registry=self.registry)
        self.compat_gate = PharmaCompatGateService(registry=self.registry)
        self.trace_log = VialTraceLogService(self.db, self.registry)
        self.store = VialDictStoreService(
            self.db,
            self.registry,
            syn_graph=self.syn_graph,
            compat_gate=self.compat_gate,
            trace_log=self.trace_log,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_wal_mode_enabled_and_initial_seed_present(self) -> None:
        status = self.db.status()
        self.assertEqual(status.storage_mode, "sqlite_wal")
        self.assertTrue(status.wal_enabled)
        snap = self.store.current_snapshot()
        self.assertEqual(snap.version, 1)
        self.assertEqual(len(snap.config_hash), 64)

    def test_optimistic_lock_rejects_stale_publish(self) -> None:
        receipt = self.store.publish(
            DictionaryPublishRequest(
                expected_version=1,
                operator="qa_lead",
                change_note="Tighten low borosilicate pH",
                ph_rules={"YBB_BORO_70_LOW": {"ph_min": "3.8", "ph_max": "7.6"}},
            )
        )
        self.assertEqual(receipt.active_version, 2)

        with self.assertRaises(StaleDictionaryVersionError) as ctx:
            self.store.publish(
                DictionaryPublishRequest(
                    expected_version=1,
                    operator="stale_worker",
                    change_note="Stale overwrite",
                )
            )
        self.assertEqual(ctx.exception.code, "ERR_STALE_DICT_VERSION")
        self.assertEqual(self.store.current_snapshot().version, 2)

    def test_publish_and_rollback_propagate_config_hash_to_three_modules(self) -> None:
        # Warm caches in all 3 downstream modules under version 1.
        self.syn_graph.plan_rewrites([("2R西林瓶", 1, "B-VIAL")])
        d_v1 = self.compat_gate.evaluate(grade_canonical_id="YBB_BORO_70_LOW", drug_ph="7.8")
        self.assertEqual(d_v1.verdict, CompatVerdict.ALLOWED)
        self.trace_log.fetch_traces(limit=5, export_path=Path(self._tmp.name) / "exp1.json")

        self.assertEqual(self.syn_graph.cache_size, 1)
        self.assertEqual(self.compat_gate.cache_size, 1)
        self.assertEqual(self.trace_log.cache_size, 1)

        pub = self.store.publish(
            DictionaryPublishRequest(
                expected_version=1,
                operator="qa_lead",
                change_note="Tighten low borosilicate pH upper bound to 7.6",
                ph_rules={"YBB_BORO_70_LOW": {"ph_min": "3.8", "ph_max": "7.6"}},
            )
        )
        self.assertIn("closure_syn_graph", pub.invalidated_modules)
        self.assertIn("pharma_compat_gate", pub.invalidated_modules)
        self.assertIn("vial_trace_log", pub.invalidated_modules)
        self.assertEqual(self.syn_graph.cache_size, 0)
        self.assertEqual(self.compat_gate.cache_size, 0)
        self.assertEqual(self.trace_log.cache_size, 0)

        d_v2 = self.compat_gate.evaluate(grade_canonical_id="YBB_BORO_70_LOW", drug_ph="7.8")
        self.assertFalse(d_v2.cache_hit)
        self.assertEqual(d_v2.verdict, CompatVerdict.BLOCKED)
        self.assertEqual(d_v2.config_hash, pub.active_config_hash)

        rb = self.store.rollback(
            DictionaryRollbackRequest(
                target_version=1,
                expected_version=2,
                operator="qa_lead",
                reason="Restore v1 pH tolerance",
            )
        )
        self.assertEqual(rb.active_version, 1)
        d_restored = self.compat_gate.evaluate(grade_canonical_id="YBB_BORO_70_LOW", drug_ph="7.8")
        self.assertEqual(d_restored.verdict, CompatVerdict.ALLOWED)

    def test_rollback_rejects_unknown_version_and_stale_expected_version(self) -> None:
        with self.assertRaises(VialQueryError) as ctx_unk:
            self.store.rollback(DictionaryRollbackRequest(target_version=99, expected_version=1))
        self.assertEqual(ctx_unk.exception.code, "ERR_UNKNOWN_DICT_VERSION")

        with self.assertRaises(StaleDictionaryVersionError) as ctx_stale:
            self.store.rollback(DictionaryRollbackRequest(target_version=1, expected_version=5))
        self.assertEqual(ctx_stale.exception.code, "ERR_STALE_DICT_VERSION")

    def test_dictionary_history_persisted_across_reopen(self) -> None:
        self.store.publish(
            DictionaryPublishRequest(
                expected_version=1,
                operator="arch_wang",
                change_note="Add 10R lyophilized alias",
                extra_synonyms=(
                    {"src": "10R冻干瓶", "dst": "10R 5.0中硼硅+20mm塞", "src_class": 1, "dst_class": 1, "weight": 0.94},
                ),
            )
        )
        self.db.close()

        reopened = VialWalDatabase(self.db_path)
        try:
            new_reg = CacheInvalidationRegistry()
            reopened_store = VialDictStoreService(reopened, new_reg)
            snap = reopened_store.current_snapshot()
            self.assertEqual(snap.version, 2)
            self.assertEqual(len(reopened_store.list_history()), 2)
        finally:
            reopened.close()

    def test_unwritable_db_path_falls_back_gracefully(self) -> None:
        blocker = Path(self._tmp.name) / "regular_file_blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        degraded_db = VialWalDatabase(blocker / "nested.sqlite3")
        try:
            status = degraded_db.status()
            self.assertEqual(status.storage_mode, "degraded_memory_fallback")
            self.assertTrue(any("WARN_READONLY_STORAGE_FALLBACK" in w for w in status.warnings))
            reg = CacheInvalidationRegistry()
            store = VialDictStoreService(degraded_db, reg)
            self.assertEqual(store.current_snapshot().version, 1)
        finally:
            degraded_db.close()
