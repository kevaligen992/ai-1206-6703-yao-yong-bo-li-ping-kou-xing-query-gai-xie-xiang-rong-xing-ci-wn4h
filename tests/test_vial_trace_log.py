"""Unit tests for config-hash-bound rewrite trace archiving and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from glass_vial_query.closure_syn_graph import ClosureSynGraphService
from glass_vial_query.core import CacheInvalidationRegistry, VialWalDatabase
from glass_vial_query.pharma_compat_gate import PharmaCompatGateService
from glass_vial_query.vial_trace_log import VialTraceLogService


class TestVialTraceLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = VialWalDatabase(Path(self._tmp.name) / "traces.sqlite3")
        self.registry = CacheInvalidationRegistry()
        self.syn = ClosureSynGraphService(registry=self.registry)
        self.gate = PharmaCompatGateService(registry=self.registry)
        self.trace_log = VialTraceLogService(self.db, self.registry, initial_config_hash="hash_v1")

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_record_and_filter_blocked_vs_allowed_tickets(self) -> None:
        plan_ok = self.syn.plan_rewrites([("2R西林瓶", 1, "B-VIAL")])
        dec_ok = self.gate.evaluate(grade_canonical_id="USP_TYPE_I_BORO_50", drug_ph="7.0")
        self.trace_log.record_rewrite_trace(
            query_id="Q-OK",
            raw_query="2R 中硼硅",
            dict_version=1,
            config_hash="hash_v1",
            canonical_grade="USP_TYPE_I_BORO_50",
            rewrite_plan=plan_ok,
            compat_decision=dec_ok,
            calibration_dict={"is_ood": False, "reason_codes": ["OK_IN_DOMAIN_CALIBRATED"]},
        )

        plan_blk = self.syn.plan_rewrites([("5.0中硼硅", 1, "B-GLASS")])
        dec_blk = self.gate.evaluate(grade_canonical_id="YBB_BORO_70_LOW", drug_ph="9.5")
        self.trace_log.record_rewrite_trace(
            query_id="Q-BLK",
            raw_query="5.0中硼硅 替换低硼硅 pH9.5",
            dict_version=1,
            config_hash="hash_v1",
            canonical_grade="YBB_BORO_70_LOW",
            rewrite_plan=plan_blk,
            compat_decision=dec_blk,
            calibration_dict={"is_ood": False, "reason_codes": ["OK_IN_DOMAIN_CALIBRATED"]},
        )

        all_bundle = self.trace_log.fetch_traces(limit=10, export_path=Path(self._tmp.name) / "all.json")
        self.assertEqual(all_bundle.record_count, 2)
        self.assertEqual(all_bundle.blocked_count, 1)

        blk_bundle = self.trace_log.fetch_traces(
            limit=10, only_blocked=True, export_path=Path(self._tmp.name) / "blk.json"
        )
        self.assertEqual(blk_bundle.record_count, 1)
        self.assertEqual(blk_bundle.records[0]["query_id"], "Q-BLK")
        self.assertTrue(blk_bundle.records[0]["delamination_blocked"])

    def test_atomic_json_export_integrity_and_checksum(self) -> None:
        plan = self.syn.plan_rewrites([("20ml西林瓶", 1, "B-VIAL")])
        dec = self.gate.evaluate(grade_canonical_id="USP_TYPE_I_BORO_50", drug_ph="7.2")
        self.trace_log.record_rewrite_trace(
            query_id="Q-EXP",
            raw_query="20ml西林瓶",
            dict_version=1,
            config_hash="hash_v1",
            canonical_grade="USP_TYPE_I_BORO_50",
            rewrite_plan=plan,
            compat_decision=dec,
            calibration_dict={"is_ood": False, "reason_codes": []},
        )
        out_path = Path(self._tmp.name) / "exports" / "atomic_traces.json"
        bundle = self.trace_log.fetch_traces(limit=5, export_path=out_path)
        self.assertTrue(out_path.is_file())
        raw_bytes = out_path.read_bytes()
        self.assertEqual(hashlib.sha256(raw_bytes).hexdigest(), bundle.checksum_sha256)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        self.assertEqual(parsed["record_count"], 1)
        self.assertEqual(parsed["active_config_hash"], "hash_v1")

    def test_unwritable_export_path_uses_degraded_memory_fallback(self) -> None:
        blocker = Path(self._tmp.name) / "file_blocking_dir"
        blocker.write_text("occupied", encoding="utf-8")
        bad_export = blocker / "nested" / "traces.json"
        bundle = self.trace_log.fetch_traces(limit=5, export_path=bad_export)
        self.assertEqual(bundle.storage_mode, "degraded_memory_fallback")
        self.assertIsNone(bundle.written_path)
        self.assertTrue(any("WARN_READONLY_STORAGE_FALLBACK" in w for w in bundle.warnings))

    def test_view_cache_hit_and_config_hash_invalidation(self) -> None:
        out_path = Path(self._tmp.name) / "cache_test.json"
        b1 = self.trace_log.fetch_traces(limit=5, export_path=out_path)
        self.assertFalse(b1.cache_hit)
        b2 = self.trace_log.fetch_traces(limit=5, export_path=out_path)
        self.assertTrue(b2.cache_hit)

        self.trace_log.invalidate_cache("hash_v2", new_version=2)
        b3 = self.trace_log.fetch_traces(limit=5, export_path=out_path)
        self.assertFalse(b3.cache_hit)
        self.assertEqual(b3.active_config_hash, "hash_v2")

    def test_ood_ticket_verdict_recorded_accurately(self) -> None:
        plan = self.syn.plan_rewrites([("保温杯", 1, "O")])
        dec = self.gate.evaluate(grade_canonical_id="USP_TYPE_I_BORO_50")
        ticket = self.trace_log.record_rewrite_trace(
            query_id="Q-OOD",
            raw_query="304不锈钢保温杯",
            dict_version=1,
            config_hash="hash_v1",
            canonical_grade="USP_TYPE_I_BORO_50",
            rewrite_plan=plan,
            compat_decision=dec,
            calibration_dict={"is_ood": True, "reason_codes": ["OOD_NON_PHARMA_CONTAINER"]},
        )
        self.assertEqual(ticket.verdict, "OOD_REJECTED")
        self.assertTrue(ticket.is_ood)
        self.assertIn("OOD_NON_PHARMA_CONTAINER", ticket.reason_codes)

    def test_filter_by_dict_version(self) -> None:
        plan = self.syn.plan_rewrites([("2R西林瓶", 1, "B-VIAL")])
        dec = self.gate.evaluate(grade_canonical_id="USP_TYPE_I_BORO_50")
        self.trace_log.record_rewrite_trace(
            query_id="Q-V1",
            raw_query="2R",
            dict_version=1,
            config_hash="h1",
            canonical_grade="USP_TYPE_I_BORO_50",
            rewrite_plan=plan,
            compat_decision=dec,
            calibration_dict={"is_ood": False, "reason_codes": []},
        )
        self.trace_log.record_rewrite_trace(
            query_id="Q-V2",
            raw_query="10R",
            dict_version=2,
            config_hash="h2",
            canonical_grade="USP_TYPE_I_BORO_50",
            rewrite_plan=plan,
            compat_decision=dec,
            calibration_dict={"is_ood": False, "reason_codes": []},
        )
        v2_only = self.trace_log.fetch_traces(
            limit=10, dict_version=2, export_path=Path(self._tmp.name) / "v2.json"
        )
        self.assertEqual(v2_only.record_count, 1)
        self.assertEqual(v2_only.records[0]["query_id"], "Q-V2")
