"""Unit tests for closure synonym graph cycle breaking, beam search, and delamination blocker."""

from __future__ import annotations

import unittest

from glass_vial_query.closure_syn_graph import (
    ClosureSynGraphService,
    ClosureSynonymEdge,
)
from glass_vial_query.closure_syn_graph.contracts import is_legal_bio_transition
from glass_vial_query.closure_syn_graph.tarjan_beam_planner import (
    break_graph_cycles,
    iterative_tarjan_scc,
)
from glass_vial_query.core import CacheInvalidationRegistry


class TestClosureSynGraph(unittest.TestCase):
    def test_non_recursive_tarjan_handles_deep_1500_node_cycle(self) -> None:
        nodes = [f"N{i}" for i in range(1500)]
        adj: dict[str, list[ClosureSynonymEdge]] = {}
        for i in range(1499):
            adj[f"N{i}"] = [ClosureSynonymEdge(f"N{i}", f"N{i + 1}", 1, 1, 0.9)]
        adj["N1499"] = [ClosureSynonymEdge("N1499", "N0", 1, 1, 0.2)]
        sccs = iterative_tarjan_scc(nodes, adj)
        self.assertEqual(len(sccs), 1)
        self.assertEqual(len(sccs[0]), 1500)

    def test_cycle_and_self_loop_broken_deterministically(self) -> None:
        cyclic_edges = [
            ClosureSynonymEdge("2R西林瓶", "2R玻璃小瓶", 1, 1, 0.90, "B-VIAL"),
            ClosureSynonymEdge("2R玻璃小瓶", "2R注射用小瓶", 1, 1, 0.88, "I-VIAL"),
            ClosureSynonymEdge("2R注射用小瓶", "2R西林瓶", 1, 1, 0.45, "I-VIAL"),
            ClosureSynonymEdge("5.0中硼硅", "5.0中硼硅", 1, 1, 0.60, "B-GLASS"),
        ]
        dag_edges, report = break_graph_cycles(cyclic_edges)
        self.assertTrue(report.is_acyclic_after_break)
        self.assertIn("5.0中硼硅", report.self_loops_removed)
        self.assertEqual(len(report.broken_edges), 1)
        self.assertEqual(report.broken_edges[0].src, "2R注射用小瓶")
        self.assertEqual(len(dag_edges), 2)

    def test_delamination_downgrade_edge_hard_blocked(self) -> None:
        svc = ClosureSynGraphService()
        plan = svc.plan_rewrites([("5.0中硼硅", 1, "B-GLASS")])
        self.assertGreaterEqual(len(plan.blocked_tickets), 1)
        downgrade = plan.blocked_tickets[0]
        self.assertEqual(downgrade.ticket_code, "ERR_DELAMINATION_DOWNGRADE")
        self.assertEqual(downgrade.src_hydrolytic_class, 1)
        self.assertEqual(downgrade.dst_hydrolytic_class, 2)
        for branch in plan.branches:
            self.assertNotIn("低硼硅注射剂瓶", branch.path_terms)
            self.assertLessEqual(branch.effective_hydrolytic_class, 1)

    def test_upgrade_substitution_allowed_while_downgrade_blocked(self) -> None:
        svc = ClosureSynGraphService()
        plan = svc.plan_rewrites([("低硼硅", 2, "B-GLASS")])
        all_terms = {term for branch in plan.branches for term in branch.path_terms}
        self.assertIn("USP Type I 管制注射剂瓶", all_terms)
        self.assertNotIn("钠钙玻璃模制瓶", all_terms)
        self.assertTrue(any(t.dst_term == "钠钙玻璃模制瓶" for t in plan.blocked_tickets))

    def test_beam_search_length_norm_and_bio_transition_guard(self) -> None:
        self.assertFalse(is_legal_bio_transition("O", "I-VIAL"))
        self.assertFalse(is_legal_bio_transition("B-GLASS", "I-VIAL"))
        self.assertTrue(is_legal_bio_transition("B-VIAL", "I-VIAL"))

        edges = [
            ClosureSynonymEdge("2R西林瓶", "2R管制注射剂瓶", 1, 1, 0.95, "I-VIAL"),
            ClosureSynonymEdge("2R管制注射剂瓶", "2R 5.0中硼硅+13mm塞", 1, 1, 0.94, "I-VIAL"),
            ClosureSynonymEdge("2R西林瓶", "非法跳变段", 1, 1, 9.99, "I-GLASS"),  # illegal B-VIAL -> I-GLASS
        ]
        svc = ClosureSynGraphService()
        plan = svc.plan_rewrites([("2R西林瓶", 1, "B-VIAL")], explicit_edges=edges)
        top_branch = plan.branches[0]
        self.assertEqual(len(top_branch.path_terms), 3)
        self.assertNotIn("非法跳变段", top_branch.path_terms)

    def test_config_hash_invalidation_clears_cached_rewrite_plan(self) -> None:
        registry = CacheInvalidationRegistry()
        svc = ClosureSynGraphService(registry=registry)
        p1 = svc.plan_rewrites([("2R西林瓶", 1, "B-VIAL")])
        self.assertFalse(p1.cache_hit)
        p2 = svc.plan_rewrites([("2R西林瓶", 1, "B-VIAL")])
        self.assertTrue(p2.cache_hit)

        evicted = svc.invalidate_cache("new_hash_v2", new_version=2)
        self.assertEqual(evicted, 1)
        self.assertEqual(svc.cache_size, 0)
        p3 = svc.plan_rewrites([("2R西林瓶", 1, "B-VIAL")])
        self.assertFalse(p3.cache_hit)
        self.assertEqual(p3.config_hash, "new_hash_v2")
