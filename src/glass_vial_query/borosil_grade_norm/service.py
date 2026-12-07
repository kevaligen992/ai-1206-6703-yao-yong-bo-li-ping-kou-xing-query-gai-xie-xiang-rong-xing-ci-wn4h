"""Public service facade for pharmacopoeia glass grade alias normalization."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable

from glass_vial_query.borosil_grade_norm.contracts import (
    CanonicalGradeProfile,
    GradeResolutionResult,
)
from glass_vial_query.borosil_grade_norm.grade_union_find import GradeAliasUnionFind
from glass_vial_query.core import VialQueryError, load_json_config


class GradeNormalizerService:
    """Thread-safe facade wrapping order-invariant Disjoint-Set glass grade resolution."""

    def __init__(self, rules_config: dict[str, Any] | None = None) -> None:
        self._uf = GradeAliasUnionFind()
        self._rules = rules_config if rules_config is not None else load_json_config("vial_compat_rules.json")
        self._load_rules(self._rules)

    def _load_rules(self, rules: dict[str, Any]) -> None:
        for item in rules.get("glass_grades", []):
            profile = CanonicalGradeProfile(
                canonical_id=str(item["canonical_id"]),
                display_name=str(item["display_name"]),
                hydrolytic_class=int(item["hydrolytic_class"]),
                thermal_expansion_ppm=Decimal(str(item["thermal_expansion_ppm"])),
                ph_min=Decimal(str(item["ph_min"])),
                ph_max=Decimal(str(item["ph_max"])),
                supports_lyophilization=bool(item["supports_lyophilization"]),
                supports_autoclave_121c=bool(item["supports_autoclave_121c"]),
            )
            self._uf.register_profile(profile)
            aliases = item.get("aliases", [])
            anchor: str | None = None
            for alias_spec in aliases:
                alias_name = str(alias_spec["name"])
                tier = int(alias_spec.get("authority_tier", 3))
                self._uf.register_alias(
                    raw_alias=alias_name,
                    canonical_id=profile.canonical_id,
                    hydrolytic_class=profile.hydrolytic_class,
                    authority_tier=tier,
                )
                if anchor is None:
                    anchor = alias_name
                else:
                    self._uf.union(anchor, alias_name)

    def resolve_grade(self, alias: str) -> GradeResolutionResult:
        return self._uf.resolve(alias)

    def resolve_many(self, aliases: Iterable[str]) -> list[GradeResolutionResult]:
        return [self._uf.resolve(item) for item in aliases]

    def merge_alias_pairs(
        self,
        pairs: Iterable[tuple[str, str, int, str]],
    ) -> list[str]:
        """Register and merge arbitrary (alias_a, alias_b, hydrolytic_class, canonical_id) tuples."""
        roots: list[str] = []
        for alias_a, alias_b, hydrolytic_class, canonical_id in pairs:
            self._uf.register_alias(alias_a, canonical_id, hydrolytic_class, authority_tier=2)
            self._uf.register_alias(alias_b, canonical_id, hydrolytic_class, authority_tier=2)
            roots.append(self._uf.union(alias_a, alias_b))
        return roots

    def try_union_existing(self, alias_a: str, alias_b: str) -> GradeResolutionResult:
        try:
            root = self._uf.union(alias_a, alias_b)
            return self._uf.resolve(root)
        except VialQueryError as exc:
            return GradeResolutionResult(
                input_alias=f"{alias_a} <-> {alias_b}",
                canonical_representative="",
                canonical_profile=None,
                equivalence_members=(),
                matched=False,
                conflict_code=exc.code,
            )


def build_default_grade_service() -> GradeNormalizerService:
    return GradeNormalizerService()
