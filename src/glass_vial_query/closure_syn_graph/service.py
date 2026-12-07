"""Public service facade for synonym graph cycle breaking and delamination-safe rewriting."""

from __future__ import annotations

import threading
from typing import Any

from glass_vial_query.borosil_grade_norm.contracts import GradeResolutionResult
from glass_vial_query.closure_syn_graph.contracts import (
    ClosureSynonymEdge,
    CycleBreakReport,
    DelaminationBlockTicket,
    RewriteBranch,
    RewriteTreePlan,
)
from glass_vial_query.closure_syn_graph.tarjan_beam_planner import (
    break_graph_cycles,
    run_bounded_beam_rewrite,
)
from glass_vial_query.core import (
    CacheInvalidationRegistry,
    compute_config_hash,
    load_json_config,
)


class ClosureSynGraphService:
    """Builds acyclic closure rewrite trees with config_hash-bound caching."""

    def __init__(
        self,
        rules_config: dict[str, Any] | None = None,
        calibration_config: dict[str, Any] | None = None,
        registry: CacheInvalidationRegistry | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._rules = rules_config if rules_config is not None else load_json_config("vial_compat_rules.json")
        self._calib = calibration_config if calibration_config is not None else load_json_config("rewrite_calibration.json")
        self._registry = registry
        self._active_hash = compute_config_hash({"rules": self._rules, "calibration": self._calib})
        self._dag_edges, self._cycle_report = self._compile_edges(self._rules.get("closure_synonyms", []))
        self._cache: dict[tuple[str, tuple[str, ...], int], RewriteTreePlan] = {}
        if self._registry is not None:
            self._registry.register("closure_syn_graph", self.invalidate_cache)

    def _compile_edges(
        self,
        raw_edges: list[dict[str, Any]],
    ) -> tuple[list[ClosureSynonymEdge], CycleBreakReport]:
        parsed = [
            ClosureSynonymEdge(
                src=str(item["src"]),
                dst=str(item["dst"]),
                src_hydrolytic_class=int(item["src_class"]),
                dst_hydrolytic_class=int(item["dst_class"]),
                weight=float(item["weight"]),
                slot_tag=str(item.get("slot_tag", "B-VIAL")),
            )
            for item in raw_edges
        ]
        return break_graph_cycles(parsed)

    @property
    def active_config_hash(self) -> str:
        with self._lock:
            return self._active_hash

    @property
    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def invalidate_cache(
        self,
        new_config_hash: str,
        new_version: int = 0,
        updated_synonyms: list[dict[str, Any]] | None = None,
    ) -> int:
        with self._lock:
            evicted = len(self._cache)
            self._cache.clear()
            self._active_hash = new_config_hash
            if updated_synonyms is not None:
                self._dag_edges, self._cycle_report = self._compile_edges(updated_synonyms)
            return evicted

    def update_synonym_rules(
        self,
        raw_edges: list[dict[str, Any]],
        new_config_hash: str,
    ) -> CycleBreakReport:
        with self._lock:
            self._cache.clear()
            self._active_hash = new_config_hash
            self._dag_edges, self._cycle_report = self._compile_edges(raw_edges)
            return self._cycle_report

    def plan_rewrites(
        self,
        seed_terms: list[tuple[str, int, str]],
        *,
        grade_result: GradeResolutionResult | None = None,
        beam_width: int | None = None,
        explicit_edges: list[ClosureSynonymEdge] | None = None,
    ) -> RewriteTreePlan:
        with self._lock:
            bw = beam_width or int(self._calib.get("beam_width", 4))
            max_steps = int(self._calib.get("max_beam_steps", 6))
            alpha = float(self._calib.get("length_norm_alpha", 0.72))
            ngram = int(self._calib.get("no_repeat_ngram_size", 2))

            seed_key = tuple(f"{term}:{cls}:{tag}" for term, cls, tag in seed_terms)
            cache_key = (self._active_hash, seed_key, bw)

            if explicit_edges is None and cache_key in self._cache:
                cached = self._cache[cache_key]
                if self._registry is None or self._registry.is_fresh("closure_syn_graph", cached.config_hash):
                    return RewriteTreePlan(
                        config_hash=cached.config_hash,
                        seed_terms=cached.seed_terms,
                        branches=cached.branches,
                        blocked_tickets=cached.blocked_tickets,
                        cycle_report=cached.cycle_report,
                        cache_hit=True,
                        diagnostics=cached.diagnostics,
                    )
                self._cache.pop(cache_key, None)

            if explicit_edges is not None:
                dag_edges, cycle_report = break_graph_cycles(explicit_edges)
            else:
                dag_edges, cycle_report = self._dag_edges, self._cycle_report

            effective_seeds = list(seed_terms)
            if grade_result and grade_result.matched and grade_result.canonical_profile:
                prof = grade_result.canonical_profile
                if not any(t[0] == grade_result.canonical_representative for t in effective_seeds):
                    effective_seeds.append((grade_result.canonical_representative, prof.hydrolytic_class, "B-GLASS"))

            branches, blocked = run_bounded_beam_rewrite(
                effective_seeds,
                dag_edges,
                beam_width=bw,
                max_steps=max_steps,
                length_alpha=alpha,
                no_repeat_ngram_size=ngram,
            )

            diagnostics: list[str] = []
            if cycle_report.broken_edges or cycle_report.self_loops_removed:
                diagnostics.append("ERR_CYCLE_DETECTED_BROKEN")
            if blocked:
                diagnostics.append("ERR_DELAMINATION_DOWNGRADE")

            plan = RewriteTreePlan(
                config_hash=self._active_hash,
                seed_terms=tuple(t[0] for t in effective_seeds),
                branches=branches,
                blocked_tickets=blocked,
                cycle_report=cycle_report,
                cache_hit=False,
                diagnostics=tuple(diagnostics),
            )
            if explicit_edges is None:
                self._cache[cache_key] = plan
            return plan
