"""Unit tests for Disjoint-Set borosilicate glass grade alias normalization."""

from __future__ import annotations

import itertools
import unittest

from glass_vial_query.borosil_grade_norm import GradeNormalizerService, build_default_grade_service
from glass_vial_query.borosil_grade_norm.grade_union_find import GradeAliasUnionFind
from glass_vial_query.core import VialQueryError


class TestBorosilGradeNorm(unittest.TestCase):
    def test_pharmacopoeia_equivalence_cluster(self) -> None:
        svc = build_default_grade_service()
        r1 = svc.resolve_grade("5.0中硼硅")
        r2 = svc.resolve_grade("中性硼硅")
        r3 = svc.resolve_grade("USP Type I")
        r4 = svc.resolve_grade("EP Type I")
        self.assertTrue(r1.matched and r2.matched and r3.matched and r4.matched)
        self.assertEqual(r1.canonical_representative, r2.canonical_representative)
        self.assertEqual(r2.canonical_representative, r3.canonical_representative)
        self.assertEqual(r3.canonical_representative, r4.canonical_representative)
        self.assertEqual(r1.canonical_profile.canonical_id, "USP_TYPE_I_BORO_50")
        self.assertEqual(r1.canonical_profile.hydrolytic_class, 1)

    def test_merge_order_permutation_invariance(self) -> None:
        aliases = [
            ("5.0中硼硅", 2),
            ("中性硼硅", 2),
            ("EP Type I", 1),
            ("一级耐水硼硅", 3),
        ]
        edges = [("5.0中硼硅", "中性硼硅"), ("中性硼硅", "EP Type I"), ("EP Type I", "一级耐水硼硅")]
        representatives: set[str] = set()
        clusters: set[tuple[str, ...]] = set()
        for perm in itertools.permutations(edges):
            uf = GradeAliasUnionFind()
            for name, tier in aliases:
                uf.register_alias(name, "USP_TYPE_I_BORO_50", hydrolytic_class=1, authority_tier=tier)
            for a, b in perm:
                uf.union(a, b)
            rep = uf.resolve("一级耐水硼硅").canonical_representative
            representatives.add(rep)
            clusters.add(uf.equivalence_cluster("5.0中硼硅"))
        self.assertEqual(len(representatives), 1)
        self.assertEqual(next(iter(representatives)), "EP Type I")
        self.assertEqual(len(clusters), 1)

    def test_cross_hydrolytic_class_merge_blocked(self) -> None:
        svc = build_default_grade_service()
        res = svc.try_union_existing("USP Type I", "钠钙玻璃")
        self.assertFalse(res.matched)
        self.assertEqual(res.conflict_code, "ERR_GRADE_CLASS_CONFLICT")

    def test_register_conflicting_class_for_existing_alias_raises(self) -> None:
        uf = GradeAliasUnionFind()
        uf.register_alias("5.0中硼硅", "USP_TYPE_I_BORO_50", hydrolytic_class=1, authority_tier=2)
        with self.assertRaises(VialQueryError) as ctx:
            uf.register_alias("5.0中硼硅", "USP_TYPE_III_SODA_LIME", hydrolytic_class=3, authority_tier=1)
        self.assertEqual(ctx.exception.code, "ERR_GRADE_CLASS_CONFLICT")

    def test_fullwidth_and_case_insensitive_lookup(self) -> None:
        svc = build_default_grade_service()
        res = svc.resolve_grade("　ｕｓｐ　ｔｙｐｅ　ｉｉｉ ")
        self.assertTrue(res.matched)
        self.assertEqual(res.canonical_profile.canonical_id, "USP_TYPE_III_SODA_LIME")
        self.assertEqual(res.canonical_profile.hydrolytic_class, 3)

    def test_unknown_alias_graceful_fallback_and_dynamic_pair_merge(self) -> None:
        svc = GradeNormalizerService()
        unknown = svc.resolve_grade("特种石英玻璃")
        self.assertFalse(unknown.matched)
        self.assertIsNone(unknown.canonical_profile)

        svc.merge_alias_pairs([("高纯5.0中硼硅", "5.0中硼硅", 1, "USP_TYPE_I_BORO_50")])
        resolved = svc.resolve_grade("高纯5.0中硼硅")
        self.assertTrue(resolved.matched)
        self.assertEqual(resolved.canonical_profile.hydrolytic_class, 1)
