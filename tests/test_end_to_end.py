"""End-to-end tests covering CLI subcommands, HTTP API roundtrips, and cross-module state propagation."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from glass_vial_query.cli import VialQueryRuntime, main as cli_main
from glass_vial_query.server import create_http_server


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.export_dir = Path(self._tmp.name) / "exports"
        self.runtime = VialQueryRuntime(db_path=self.db_path, export_dir=self.export_dir)
        self.server, _ = create_http_server(host="127.0.0.1", port=0, runtime=self.runtime)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)
        self.runtime.close()
        self._tmp.cleanup()

    def _request(self, method: str, path: str, body: dict | str | None = None) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        headers = {}
        if body is not None:
            raw = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            data = raw.encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_healthz_and_routes_catalog(self) -> None:
        st_h, health = self._request("GET", "/healthz")
        self.assertEqual(st_h, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["active_version"], 1)

        st_r, routes = self._request("GET", "/routes")
        self.assertEqual(st_r, 200)
        paths = {item["path"] for item in routes["routes"]}
        self.assertIn("/api/vial/rewrite", paths)
        self.assertIn("/api/vial/compat/publish", paths)
        self.assertIn("/api/vial/compat/rollback", paths)
        self.assertIn("/api/vial/trace", paths)

    def test_http_rewrite_normal_degraded_and_ood_roundtrip(self) -> None:
        # 1. BOM/fullwidth/zero-width query without an evidential grade: candidates survive,
        #    but compatibility must not be asserted on a default glass grade.
        st0, res0 = self._request(
            "POST",
            "/api/vial/rewrite",
            {
                "query_id": "HTTP-BOM-UNVERIFIED",
                "procurement_no": "PO-BOM-LIFE",
                "raw_query": "﻿🧪２０ｍｌ​中硼硅西林瓶 ２０ｍｍ压盖 ｐｈ9.2 冻干",
                "requested_stopper_mm": 20,
                "candidate_logits": [500.0, 498.5, -500.0, 496.0],
            },
        )
        self.assertEqual(st0, 200)
        self.assertTrue(res0["offsets_verified"])
        self.assertFalse(res0["material_evidenced"])
        self.assertEqual(res0["verdict"], "MATERIAL_UNVERIFIED")
        self.assertIn("ERR_MATERIAL_EVIDENCE_MISSING", res0["reason_codes"])
        self.assertGreaterEqual(len(res0["rewrite_tree"]["branches"]), 1)

        # Supplement the material certificate under the same procurement number.
        st_ev, ev = self._request(
            "POST",
            "/api/vial/procurement/evidence/submit",
            {
                "procurement_no": "PO-BOM-LIFE",
                "grade_alias": "5.0中硼硅",
                "doc_ref": "COA-2026-BORO50-001",
                "applicable_specs": ["20ML|20mm压盖"],
                "idempotency_key": "idem-bom-001",
            },
        )
        self.assertEqual(st_ev, 200)
        self.assertFalse(ev["replayed"])
        self.assertEqual(ev["active_recommendations"][0]["verdict"], "RECOMMENDED")

        st1, res1 = self._request(
            "POST",
            "/api/vial/rewrite",
            {
                "query_id": "HTTP-BOM-1",
                "procurement_no": "PO-BOM-LIFE",
                "raw_query": "﻿🧪２０ｍｌ​中硼硅西林瓶 ２０ｍｍ压盖 ｐｈ9.2 冻干",
                "requested_stopper_mm": 20,
                "candidate_logits": [500.0, 498.5, -500.0, 496.0],
            },
        )
        self.assertEqual(st1, 200)
        self.assertTrue(res1["offsets_verified"])
        self.assertTrue(res1["material_evidenced"])
        self.assertEqual(res1["verdict"], "ALLOWED")
        self.assertEqual(res1["calibration"]["probability_sum"], "1.000000000000")

        # 2. Non-pharma OOD query triggers explicit OOD rejection.
        st2, res2 = self._request(
            "POST",
            "/api/vial/rewrite",
            {
                "query_id": "HTTP-OOD-1",
                "raw_query": "304不锈钢双层保温杯 500ml运动水壶",
                "candidate_logits": [0.9, 0.85, 0.8, 0.78],
            },
        )
        self.assertEqual(st2, 200)
        self.assertTrue(res2["is_ood"])
        self.assertEqual(res2["verdict"], "OOD_REJECTED")

        # 3. Trace retrieval confirms all archived tickets.
        st_t, traces = self._request("GET", "/api/vial/trace?limit=10")
        self.assertEqual(st_t, 200)
        self.assertEqual(traces["record_count"], 3)

    def test_http_publish_rollback_and_cross_module_verdict_change(self) -> None:
        # Under v1, low borosilicate at pH 7.8 is ALLOWED.
        st_before, before = self._request(
            "POST",
            "/api/vial/rewrite",
            {
                "query_id": "HTTP-PH-V1",
                "raw_query": "20ml 低硼硅 20mm压盖 pH7.8",
                "lyophilization": False,
                "requested_stopper_mm": 20,
            },
        )
        self.assertEqual(st_before, 200)
        self.assertEqual(before["verdict"], "ALLOWED")

        # Publish v2 tightening YBB_BORO_70_LOW ph_max to 7.6.
        st_pub, pub = self._request(
            "POST",
            "/api/vial/compat/publish",
            {
                "expected_version": 1,
                "operator": "qa_director",
                "change_note": "Tighten low-borosilicate ceiling",
                "ph_rules": {"YBB_BORO_70_LOW": {"ph_min": "3.8", "ph_max": "7.6"}},
            },
        )
        self.assertEqual(st_pub, 200)
        self.assertEqual(pub["active_version"], 2)
        self.assertNotEqual(pub["active_config_hash"], before["config_hash"])

        # Same query under v2 is now BLOCKED.
        st_after, after = self._request(
            "POST",
            "/api/vial/rewrite",
            {
                "query_id": "HTTP-PH-V2",
                "raw_query": "20ml 低硼硅 20mm压盖 pH7.8",
                "lyophilization": False,
                "requested_stopper_mm": 20,
            },
        )
        self.assertEqual(st_after, 200)
        self.assertEqual(after["verdict"], "BLOCKED")
        self.assertIn("ERR_PH_OUT_OF_RANGE", after["reason_codes"])

        # Stale publish using expected_version=1 returns HTTP 400 ERR_STALE_DICT_VERSION.
        st_stale, stale_err = self._request(
            "POST",
            "/api/vial/compat/publish",
            {"expected_version": 1, "operator": "stale", "change_note": "old"},
        )
        self.assertEqual(st_stale, 400)
        self.assertEqual(stale_err["error_code"], "ERR_STALE_DICT_VERSION")

        # Rollback to v1 restores ALLOWED verdict.
        st_rb, rb = self._request(
            "POST",
            "/api/vial/compat/rollback",
            {"target_version": 1, "expected_version": 2, "operator": "qa_director", "reason": "revert"},
        )
        self.assertEqual(st_rb, 200)
        self.assertEqual(rb["active_version"], 1)

        st_restored, restored = self._request(
            "POST",
            "/api/vial/rewrite",
            {
                "query_id": "HTTP-PH-RESTORED",
                "raw_query": "20ml 低硼硅 20mm压盖 pH7.8",
                "lyophilization": False,
                "requested_stopper_mm": 20,
            },
        )
        self.assertEqual(st_restored, 200)
        self.assertEqual(restored["verdict"], "ALLOWED")

    def test_http_400_on_malformed_and_invalid_payloads(self) -> None:
        st_bad_json, err_json = self._request("POST", "/api/vial/rewrite", "{broken_json")
        self.assertEqual(st_bad_json, 400)
        self.assertEqual(err_json["error_code"], "ERR_MALFORMED_JSON")

        st_missing, err_missing = self._request("POST", "/api/vial/rewrite", {"query_id": "NO-QUERY"})
        self.assertEqual(st_missing, 400)
        self.assertEqual(err_missing["error_code"], "ERR_MISSING_RAW_QUERY")

        st_empty, err_empty = self._request("POST", "/api/vial/rewrite", {"raw_query": "\ufeff\u200b"})
        self.assertEqual(st_empty, 400)
        self.assertEqual(err_empty["error_code"], "ERR_EMPTY_QUERY")

    def test_cli_demo_and_degraded_subcommands(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["demo"])
        self.assertEqual(rc_demo, 0)
        demo_out = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_out["mode"], "demo")
        self.assertEqual(demo_out["processed_count"], 3)

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["degraded"])
        self.assertEqual(rc_deg, 0)
        deg_out = json.loads(buf_deg.getvalue())
        self.assertEqual(deg_out["mode"], "degraded")
        self.assertEqual(deg_out["processed_count"], 5)
        self.assertEqual(deg_out["stale_lock_rejection"]["error_code"], "ERR_STALE_DICT_VERSION")

    def test_cli_rewrite_publish_rollback_trace_sequence(self) -> None:
        cli_db = Path(self._tmp.name) / "cli_seq.sqlite3"
        out1 = io.StringIO()
        with redirect_stdout(out1):
            rc1 = cli_main(["--db-path", str(cli_db), "rewrite", "--query", "2R 5.0中硼硅 13mm钳口 pH9.0", "--lyophilization", "--stopper-mm", "13"])
        self.assertEqual(rc1, 0)
        rw_json = json.loads(out1.getvalue())
        self.assertEqual(rw_json["verdict"], "ALLOWED")

        out2 = io.StringIO()
        with redirect_stdout(out2):
            rc2 = cli_main(["--db-path", str(cli_db), "publish", "--expected-version", "1", "--note", "cli upgrade"])
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(out2.getvalue())["active_version"], 2)

        out3 = io.StringIO()
        with redirect_stdout(out3):
            rc3 = cli_main(["--db-path", str(cli_db), "rollback", "--target-version", "1", "--expected-version", "2"])
        self.assertEqual(rc3, 0)
        self.assertEqual(json.loads(out3.getvalue())["active_version"], 1)

        out4 = io.StringIO()
        with redirect_stdout(out4):
            rc4 = cli_main(["--db-path", str(cli_db), "trace", "--limit", "5", "--export-path", str(self.export_dir / "cli_trace.json")])
        self.assertEqual(rc4, 0)
        self.assertEqual(json.loads(out4.getvalue())["record_count"], 1)
