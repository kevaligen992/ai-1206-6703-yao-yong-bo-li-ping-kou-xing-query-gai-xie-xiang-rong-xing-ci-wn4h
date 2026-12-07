"""Data contracts for borosilicate glass grade normalization and hydrolytic class ranking."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class CanonicalGradeProfile:
    """Pharmacopoeia glass grade specification with chemical tolerance bounds."""

    canonical_id: str
    display_name: str
    hydrolytic_class: int
    thermal_expansion_ppm: Decimal
    ph_min: Decimal
    ph_max: Decimal
    supports_lyophilization: bool
    supports_autoclave_121c: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_id": self.canonical_id,
            "display_name": self.display_name,
            "hydrolytic_class": self.hydrolytic_class,
            "thermal_expansion_ppm": str(self.thermal_expansion_ppm),
            "ph_min": str(self.ph_min),
            "ph_max": str(self.ph_max),
            "supports_lyophilization": self.supports_lyophilization,
            "supports_autoclave_121c": self.supports_autoclave_121c,
        }


@dataclass(frozen=True)
class GradeAliasEntry:
    """Single glass grade alias with pharmacopoeia authority priority tier (1=highest)."""

    raw_alias: str
    normalized_alias: str
    authority_tier: int
    canonical_id: str
    hydrolytic_class: int

    def rank_key(self) -> tuple[int, int, str]:
        return (self.authority_tier, self.hydrolytic_class, self.normalized_alias)


@dataclass(frozen=True)
class GradeResolutionResult:
    """Deterministic resolution output for a colloquial or pharmacopoeia glass grade."""

    input_alias: str
    canonical_representative: str
    canonical_profile: CanonicalGradeProfile | None
    equivalence_members: tuple[str, ...]
    matched: bool
    conflict_code: str | None = None
    authority_tier: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_alias": self.input_alias,
            "canonical_representative": self.canonical_representative,
            "canonical_profile": self.canonical_profile.to_dict() if self.canonical_profile else None,
            "equivalence_members": list(self.equivalence_members),
            "matched": self.matched,
            "conflict_code": self.conflict_code,
            "authority_tier": self.authority_tier,
        }
