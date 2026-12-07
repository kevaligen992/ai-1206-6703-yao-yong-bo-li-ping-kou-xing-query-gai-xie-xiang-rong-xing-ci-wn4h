"""Order-invariant Disjoint-Set (Union-Find) for pharmaceutical glass grade aliases."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from glass_vial_query.borosil_grade_norm.contracts import (
    CanonicalGradeProfile,
    GradeAliasEntry,
    GradeResolutionResult,
)
from glass_vial_query.core import VialQueryError


def normalize_alias_key(raw_alias: str) -> str:
    cleaned = unicodedata.normalize("NFKC", raw_alias).strip().lower()
    return " ".join(cleaned.split())


@dataclass
class _NodeMeta:
    entry: GradeAliasEntry
    parent: str


class GradeAliasUnionFind:
    """Disjoint-set structure choosing canonical representative strictly by rank tuple."""

    def __init__(self) -> None:
        self._nodes: dict[str, _NodeMeta] = {}
        self._profiles: dict[str, CanonicalGradeProfile] = {}

    def register_profile(self, profile: CanonicalGradeProfile) -> None:
        self._profiles[profile.canonical_id] = profile

    def register_alias(
        self,
        raw_alias: str,
        canonical_id: str,
        hydrolytic_class: int,
        authority_tier: int = 3,
    ) -> str:
        norm = normalize_alias_key(raw_alias)
        if not norm:
            raise VialQueryError("ERR_EMPTY_GRADE_ALIAS", "Glass grade alias cannot be empty")
        entry = GradeAliasEntry(
            raw_alias=raw_alias.strip(),
            normalized_alias=norm,
            authority_tier=authority_tier,
            canonical_id=canonical_id,
            hydrolytic_class=hydrolytic_class,
        )
        if norm in self._nodes:
            existing = self._nodes[norm].entry
            if existing.hydrolytic_class != hydrolytic_class:
                raise VialQueryError(
                    "ERR_GRADE_CLASS_CONFLICT",
                    f"Alias '{raw_alias}' conflicts between hydrolytic class "
                    f"{existing.hydrolytic_class} and {hydrolytic_class}",
                    {
                        "alias": raw_alias,
                        "existing_class": existing.hydrolytic_class,
                        "incoming_class": hydrolytic_class,
                    },
                )
            if entry.rank_key() < existing.rank_key():
                self._nodes[norm].entry = entry
            return self.find(norm)
        self._nodes[norm] = _NodeMeta(entry=entry, parent=norm)
        return norm

    def find(self, alias_key: str) -> str:
        norm = normalize_alias_key(alias_key)
        if norm not in self._nodes:
            return norm
        root = norm
        while self._nodes[root].parent != root:
            root = self._nodes[root].parent
        # Iterative path compression.
        curr = norm
        while curr != root:
            nxt = self._nodes[curr].parent
            self._nodes[curr].parent = root
            curr = nxt
        return root

    def union(self, alias_a: str, alias_b: str) -> str:
        norm_a = normalize_alias_key(alias_a)
        norm_b = normalize_alias_key(alias_b)
        if norm_a not in self._nodes or norm_b not in self._nodes:
            raise VialQueryError(
                "ERR_UNKNOWN_GRADE_ALIAS",
                f"Cannot union unregistered aliases: '{alias_a}', '{alias_b}'",
            )
        root_a = self.find(norm_a)
        root_b = self.find(norm_b)
        if root_a == root_b:
            return root_a
        meta_a = self._nodes[root_a].entry
        meta_b = self._nodes[root_b].entry
        if meta_a.hydrolytic_class != meta_b.hydrolytic_class:
            raise VialQueryError(
                "ERR_GRADE_CLASS_CONFLICT",
                f"Cannot merge incompatible hydrolytic classes: {meta_a.raw_alias} "
                f"(Class {meta_a.hydrolytic_class}) vs {meta_b.raw_alias} (Class {meta_b.hydrolytic_class})",
                {
                    "left": meta_a.raw_alias,
                    "right": meta_b.raw_alias,
                    "left_class": meta_a.hydrolytic_class,
                    "right_class": meta_b.hydrolytic_class,
                },
            )
        # Deterministic canonical representative rule: smaller rank_key wins regardless of merge order.
        winner, loser = (root_a, root_b) if meta_a.rank_key() <= meta_b.rank_key() else (root_b, root_a)
        self._nodes[loser].parent = winner
        return winner

    def equivalence_cluster(self, alias: str) -> tuple[str, ...]:
        norm = normalize_alias_key(alias)
        if norm not in self._nodes:
            return ()
        root = self.find(norm)
        members = [
            node.entry.raw_alias
            for key, node in self._nodes.items()
            if self.find(key) == root
        ]
        return tuple(sorted(set(members)))

    def resolve(self, alias: str) -> GradeResolutionResult:
        norm = normalize_alias_key(alias)
        if norm not in self._nodes:
            return GradeResolutionResult(
                input_alias=alias,
                canonical_representative=alias.strip(),
                canonical_profile=None,
                equivalence_members=(),
                matched=False,
            )
        root = self.find(norm)
        rep_entry = self._nodes[root].entry
        profile = self._profiles.get(rep_entry.canonical_id)
        input_entry = self._nodes[norm].entry
        return GradeResolutionResult(
            input_alias=alias,
            canonical_representative=rep_entry.raw_alias,
            canonical_profile=profile,
            equivalence_members=self.equivalence_cluster(norm),
            matched=True,
            authority_tier=input_entry.authority_tier,
        )
