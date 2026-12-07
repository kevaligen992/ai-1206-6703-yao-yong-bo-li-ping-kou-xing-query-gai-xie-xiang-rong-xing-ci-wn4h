"""Orchestration runtime and CLI entry point for pharmaceutical glass vial query rewriting."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from glass_vial_query.borosil_grade_norm.service import GradeNormalizerService
from glass_vial_query.closure_syn_graph.service import ClosureSynGraphService
from glass_vial_query.core import (
    CacheInvalidationRegistry,
    VialQueryError,
    VialWalDatabase,
    default_config_dir,
    default_db_path,
    default_export_dir,
    load_json_config,
)
from glass_vial_query.pharma_compat_gate.service import PharmaCompatGateService
from glass_vial_query.vial_dict_store.contracts import (
    DictionaryPublishRequest,
    DictionaryRollbackRequest,
)
from glass_vial_query.vial_dict_store.service import VialDictStoreService
from glass_vial_query.vial_mouth_tok.contracts import TokenKind
from glass_vial_query.vial_mouth_tok.service import MouthTokenizerService
from glass_vial_query.vial_temp_cal.service import VialCalibrationService
from glass_vial_query.vial_trace_log.service import VialTraceLogService


class VialQueryRuntime:
    """Unified runtime wiring all seven independent domain subpackages."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        config_dir: Path | str | None = None,
        export_dir: Path | str | None = None,
    ) -> None:
        self.config_dir = Path(config_dir) if config_dir is not None else default_config_dir()
        self.export_dir = Path(export_dir) if export_dir is not None else default_export_dir()
        self.rules_config = load_json_config("vial_compat_rules.json", self.config_dir)
        self.calib_config = load_json_config("rewrite_calibration.json", self.config_dir)

        self.db = VialWalDatabase(db_path if db_path is not None else default_db_path())
        self.registry = CacheInvalidationRegistry()

        self.tokenizer = MouthTokenizerService()
        self.grade_normalizer = GradeNormalizerService(self.rules_config)
        self.calibrator = VialCalibrationService(self.calib_config)
        self.syn_graph = ClosureSynGraphService(self.rules_config, self.calib_config, self.registry)
        self.compat_gate = PharmaCompatGateService(self.rules_config, self.registry)
        self.trace_log = VialTraceLogService(self.db, self.registry)
        self.dict_store = VialDictStoreService(
            self.db,
            self.registry,
            base_rules=self.rules_config,
            syn_graph=self.syn_graph,
            compat_gate=self.compat_gate,
            trace_log=self.trace_log,
        )

    def close(self) -> None:
        self.db.close()

    def health_snapshot(self) -> dict[str, Any]:
        snap = self.dict_store.current_snapshot()
        db_stat = self.db.status()
        return {
            "status": "ok",
            "service": "glass-vial-query",
            "active_version": snap.version,
            "active_config_hash": snap.config_hash,
            "storage_mode": db_stat.storage_mode,
            "wal_enabled": db_stat.wal_enabled,
            "warnings": list(db_stat.warnings),
            "cache_epochs": self.registry.snapshot(),
        }

    def rewrite_query(
        self,
        *,
        raw_query: str,
        query_id: str = "Q-ADHOC",
        drug_ph: str | float | None = None,
        lyophilization: bool | None = None,
        autoclave_121c: bool | None = None,
        requested_stopper_mm: int | None = None,
        candidate_logits: Sequence[float] | None = None,
    ) -> dict[str, Any]:
        bundle = self.tokenizer.tokenize(raw_query)
        offsets_verified = self.tokenizer.verify_all_offsets(bundle)

        # Resolve glass grade aliases from extracted tokens (fallback to USP Type I if unspecified).
        grade_aliases = list(bundle.extracted_glass_aliases)
        grade_resolutions = self.grade_normalizer.resolve_many(grade_aliases)
        matched_profiles = [res for res in grade_resolutions if res.matched and res.canonical_profile]
        if matched_profiles:
            primary_res = min(
                matched_profiles,
                key=lambda r: (r.canonical_profile.hydrolytic_class if r.canonical_profile else 99, r.canonical_representative),
            )
            target_res = max(
                matched_profiles,
                key=lambda r: (r.canonical_profile.hydrolytic_class if r.canonical_profile else 0, r.canonical_representative),
            )
        else:
            primary_res = self.grade_normalizer.resolve_grade("5.0中硼硅")
            target_res = primary_res

        primary_profile = primary_res.canonical_profile
        target_profile = target_res.canonical_profile
        canonical_id = target_profile.canonical_id if target_profile else "USP_TYPE_I_BORO_50"
        hydro_class = primary_profile.hydrolytic_class if primary_profile else 1

        # Build seed terms for synonym graph expansion.
        seed_terms: list[tuple[str, int, str]] = []
        for tok in bundle.tokens:
            if tok.token_kind == TokenKind.CAPACITY:
                cap_upper = tok.text.upper()
                if any(t.token_kind == TokenKind.VIAL_FORM for t in bundle.tokens):
                    seed_terms.append((f"{tok.text}西林瓶" if "瓶" not in tok.text else tok.text, hydro_class, "B-VIAL"))
                elif cap_upper in {"2R", "6R", "10R", "20R"}:
                    seed_terms.append((f"{cap_upper}西林瓶", hydro_class, "B-VIAL"))
            elif tok.token_kind == TokenKind.NECK_FINISH:
                seed_terms.append((tok.normalized_key, hydro_class, "B-NECK"))
            elif tok.token_kind == TokenKind.GLASS_ALIAS:
                seed_terms.append((tok.text, hydro_class, "B-GLASS"))

        if not seed_terms:
            seed_terms.append((bundle.cleaned_query[:32], hydro_class, "B-VIAL"))

        logits = list(candidate_logits) if candidate_logits is not None else [3.4, 2.0, 0.6, -0.5]
        calib = self.calibrator.assess(
            logits,
            domain_token_count=bundle.domain_token_count,
            query_text=bundle.cleaned_query,
        )

        rewrite_plan = self.syn_graph.plan_rewrites(seed_terms, grade_result=primary_res)

        effective_ph = drug_ph if drug_ph is not None else bundle.extracted_ph
        effective_lyo = lyophilization if lyophilization is not None else bundle.mentions_lyophilization
        effective_auto = autoclave_121c if autoclave_121c is not None else (True if bundle.mentions_autoclave else False)
        cap_code = bundle.extracted_capacities[0] if bundle.extracted_capacities else None
        neck_code = bundle.extracted_necks[0] if bundle.extracted_necks else None

        compat_decision = self.compat_gate.evaluate(
            grade_canonical_id=canonical_id,
            capacity_code=cap_code,
            neck_finish=neck_code,
            requested_stopper_mm=requested_stopper_mm,
            drug_ph=effective_ph,
            lyophilization=effective_lyo,
            autoclave_121c=effective_auto,
        )

        snap = self.dict_store.current_snapshot()
        ticket = self.trace_log.record_rewrite_trace(
            query_id=query_id,
            raw_query=raw_query,
            dict_version=snap.version,
            config_hash=snap.config_hash,
            canonical_grade=canonical_id,
            rewrite_plan=rewrite_plan,
            compat_decision=compat_decision,
            calibration_dict=calib.to_dict(),
        )

        return {
            "trace_id": ticket.trace_id,
            "query_id": query_id,
            "verdict": ticket.verdict,
            "is_ood": ticket.is_ood,
            "delamination_blocked": ticket.delamination_blocked,
            "dict_version": snap.version,
            "config_hash": snap.config_hash,
            "offsets_verified": offsets_verified,
            "tokenization": bundle.to_dict(),
            "grade_normalization": primary_res.to_dict(),
            "rewrite_tree": rewrite_plan.to_dict(),
            "compat_gate": compat_decision.to_dict(),
            "calibration": calib.to_dict(),
            "reason_codes": list(ticket.reason_codes),
        }

    def publish_dictionary(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            req = DictionaryPublishRequest.from_dict(payload)
        except (ValueError, TypeError) as exc:
            raise VialQueryError("ERR_INVALID_PUBLISH_PAYLOAD", str(exc)) from exc
        receipt = self.dict_store.publish(req)
        return receipt.to_dict()

    def rollback_dictionary(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            req = DictionaryRollbackRequest.from_dict(payload)
        except (ValueError, TypeError) as exc:
            raise VialQueryError("ERR_INVALID_ROLLBACK_PAYLOAD", str(exc)) from exc
        receipt = self.dict_store.rollback(req)
        return receipt.to_dict()

    def query_traces(
        self,
        *,
        limit: int = 20,
        only_blocked: bool = False,
        dict_version: int | None = None,
        export_path: Path | str | None = None,
    ) -> dict[str, Any]:
        bundle = self.trace_log.fetch_traces(
            limit=limit,
            only_blocked=only_blocked,
            dict_version=dict_version,
            export_path=export_path or (self.export_dir / "vial_traces_latest.json"),
        )
        return bundle.to_dict()


def _load_sample_queries() -> dict[str, Any]:
    sample_path = Path(__file__).resolve().parents[2] / "sample_data" / "vial_procurement_queries.json"
    return json.loads(sample_path.read_text(encoding="utf-8-sig"))


def _run_demo_mode(runtime: VialQueryRuntime) -> dict[str, Any]:
    samples = _load_sample_queries()
    results = []
    for item in samples.get("normal_queries", []):
        results.append(
            runtime.rewrite_query(
                raw_query=item["raw_query"],
                query_id=item["query_id"],
                drug_ph=item.get("drug_ph"),
                lyophilization=item.get("lyophilization"),
                autoclave_121c=item.get("autoclave_121c"),
                requested_stopper_mm=item.get("requested_stopper_mm"),
                candidate_logits=item.get("candidate_logits"),
            )
        )
    trace_bundle = runtime.query_traces(limit=10)
    return {
        "mode": "demo",
        "health": runtime.health_snapshot(),
        "processed_count": len(results),
        "results": results,
        "trace_summary": {
            "record_count": trace_bundle["record_count"],
            "blocked_count": trace_bundle["blocked_count"],
            "written_path": trace_bundle["written_path"],
        },
    }


def _run_degraded_mode(runtime: VialQueryRuntime) -> dict[str, Any]:
    samples = _load_sample_queries()
    results = []
    for item in samples.get("degraded_queries", []):
        results.append(
            runtime.rewrite_query(
                raw_query=item["raw_query"],
                query_id=item["query_id"],
                drug_ph=item.get("drug_ph"),
                lyophilization=item.get("lyophilization"),
                autoclave_121c=item.get("autoclave_121c"),
                requested_stopper_mm=item.get("requested_stopper_mm"),
                candidate_logits=item.get("candidate_logits"),
            )
        )

    # Demonstrate optimistic locking rejection on stale version.
    publish_receipt = runtime.publish_dictionary(
        {
            "expected_version": runtime.dict_store.current_snapshot().version,
            "operator": "degraded_drill",
            "change_note": "Tighten low borosilicate pH ceiling",
            "ph_rules": {"YBB_BORO_70_LOW": {"ph_min": "3.8", "ph_max": "7.6"}},
        }
    )
    stale_error: dict[str, Any] = {}
    try:
        runtime.publish_dictionary(
            {
                "expected_version": 1,
                "operator": "stale_actor",
                "change_note": "Should fail optimistic lock",
            }
        )
    except VialQueryError as exc:
        stale_error = exc.to_dict()

    trace_bundle = runtime.query_traces(limit=10, only_blocked=True)
    return {
        "mode": "degraded",
        "processed_count": len(results),
        "results": results,
        "hot_publish": publish_receipt,
        "stale_lock_rejection": stale_error,
        "blocked_trace_summary": {
            "record_count": trace_bundle["record_count"],
            "blocked_count": trace_bundle["blocked_count"],
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="glass-vial-query", description="Pharmaceutical glass vial query rewrite CLI")
    parser.add_argument("--db-path", default=None, help="Override SQLite WAL database path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run standard procurement query rewrite demonstration")
    sub.add_parser("degraded", help="Run degraded/dirty input, OOD, delamination, and stale-lock drills")

    p_rw = sub.add_parser("rewrite", help="Rewrite and validate a single vial procurement query")
    p_rw.add_argument("--query", required=True, help="Raw procurement query text")
    p_rw.add_argument("--query-id", default="Q-CLI-1")
    p_rw.add_argument("--ph", default=None, help="Formulation pH value")
    p_rw.add_argument("--lyophilization", action="store_true")
    p_rw.add_argument("--autoclave", action="store_true")
    p_rw.add_argument("--stopper-mm", type=int, default=None)
    p_rw.add_argument("--logits", default=None, help="Comma-separated logits")

    p_pub = sub.add_parser("publish", help="Publish a hot dictionary version with optimistic locking")
    p_pub.add_argument("--expected-version", type=int, required=True)
    p_pub.add_argument("--operator", default="cli_operator")
    p_pub.add_argument("--note", default="CLI dictionary publish")
    p_pub.add_argument("--ph-rules-json", default="{}")

    p_rb = sub.add_parser("rollback", help="Roll back active compatibility dictionary version")
    p_rb.add_argument("--target-version", type=int, required=True)
    p_rb.add_argument("--expected-version", type=int, required=True)
    p_rb.add_argument("--operator", default="cli_operator")
    p_rb.add_argument("--reason", default="CLI rollback")

    p_tr = sub.add_parser("trace", help="Inspect and export rewrite trace & delamination tickets")
    p_tr.add_argument("--limit", type=int, default=20)
    p_tr.add_argument("--only-blocked", action="store_true")
    p_tr.add_argument("--export-path", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = args.db_path or (":memory:" if args.command in {"demo", "degraded"} else None)
    runtime = VialQueryRuntime(db_path=db_path)
    try:
        if args.command == "demo":
            output = _run_demo_mode(runtime)
        elif args.command == "degraded":
            output = _run_degraded_mode(runtime)
        elif args.command == "rewrite":
            logits = [float(x.strip()) for x in args.logits.split(",")] if args.logits else None
            output = runtime.rewrite_query(
                raw_query=args.query,
                query_id=args.query_id,
                drug_ph=args.ph,
                lyophilization=True if args.lyophilization else None,
                autoclave_121c=True if args.autoclave else None,
                requested_stopper_mm=args.stopper_mm,
                candidate_logits=logits,
            )
        elif args.command == "publish":
            ph_rules = json.loads(args.ph_rules_json)
            output = runtime.publish_dictionary(
                {
                    "expected_version": args.expected_version,
                    "operator": args.operator,
                    "change_note": args.note,
                    "ph_rules": ph_rules,
                }
            )
        elif args.command == "rollback":
            output = runtime.rollback_dictionary(
                {
                    "target_version": args.target_version,
                    "expected_version": args.expected_version,
                    "operator": args.operator,
                    "reason": args.reason,
                }
            )
        elif args.command == "trace":
            output = runtime.query_traces(
                limit=args.limit,
                only_blocked=args.only_blocked,
                export_path=args.export_path,
            )
        else:
            raise VialQueryError("ERR_UNKNOWN_COMMAND", f"Unknown subcommand: {args.command}")
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except VialQueryError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    finally:
        runtime.close()


if __name__ == "__main__":
    raise SystemExit(main())
