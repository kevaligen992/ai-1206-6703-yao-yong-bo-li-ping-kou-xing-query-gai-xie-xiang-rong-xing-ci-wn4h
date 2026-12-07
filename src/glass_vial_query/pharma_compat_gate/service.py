"""Public service facade for chemical and closure compatibility gating."""

from __future__ import annotations

import threading
from decimal import Decimal
from typing import Any

from glass_vial_query.borosil_grade_norm.contracts import CanonicalGradeProfile
from glass_vial_query.core import (
    CacheInvalidationRegistry,
    VialQueryError,
    compute_config_hash,
    load_json_config,
)
from glass_vial_query.pharma_compat_gate.chemical_gate import (
    evaluate_compatibility_rules,
    parse_ph_decimal,
)
from glass_vial_query.pharma_compat_gate.contracts import CompatDecision, CompatGateRequest


class PharmaCompatGateService:
    """Evaluates formulation compatibility rules with config_hash-bound caching."""

    def __init__(
        self,
        rules_config: dict[str, Any] | None = None,
        registry: CacheInvalidationRegistry | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._rules = rules_config if rules_config is not None else load_json_config("vial_compat_rules.json")
        self._registry = registry
        self._active_hash = compute_config_hash(self._rules)
        self._profiles: dict[str, CanonicalGradeProfile] = {}
        self._capacity_specs: dict[str, dict[str, Any]] = {}
        self._neck_finishes: dict[str, dict[str, Any]] = {}
        self._cache: dict[tuple[str, tuple[Any, ...]], CompatDecision] = {}
        self._compile_rules(self._rules)
        if self._registry is not None:
            self._registry.register("pharma_compat_gate", self.invalidate_cache)

    def _compile_rules(self, rules: dict[str, Any]) -> None:
        profiles: dict[str, CanonicalGradeProfile] = {}
        for item in rules.get("glass_grades", []):
            prof = CanonicalGradeProfile(
                canonical_id=str(item["canonical_id"]),
                display_name=str(item["display_name"]),
                hydrolytic_class=int(item["hydrolytic_class"]),
                thermal_expansion_ppm=Decimal(str(item["thermal_expansion_ppm"])),
                ph_min=Decimal(str(item["ph_min"])),
                ph_max=Decimal(str(item["ph_max"])),
                supports_lyophilization=bool(item["supports_lyophilization"]),
                supports_autoclave_121c=bool(item["supports_autoclave_121c"]),
            )
            profiles[prof.canonical_id] = prof
        self._profiles = profiles
        self._capacity_specs = {
            str(k).upper(): dict(v) for k, v in rules.get("capacity_specs", {}).items()
        }
        self._neck_finishes = {
            str(k): dict(v) for k, v in rules.get("neck_finishes", {}).items()
        }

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
        ph_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> int:
        with self._lock:
            evicted = len(self._cache)
            self._cache.clear()
            self._active_hash = new_config_hash
            if ph_overrides:
                self._apply_ph_overrides(ph_overrides)
            return evicted

    def _apply_ph_overrides(self, ph_overrides: dict[str, dict[str, Any]]) -> None:
        for cid, ov in ph_overrides.items():
            if cid not in self._profiles:
                continue
            prev = self._profiles[cid]
            self._profiles[cid] = CanonicalGradeProfile(
                canonical_id=prev.canonical_id,
                display_name=prev.display_name,
                hydrolytic_class=prev.hydrolytic_class,
                thermal_expansion_ppm=prev.thermal_expansion_ppm,
                ph_min=Decimal(str(ov.get("ph_min", prev.ph_min))),
                ph_max=Decimal(str(ov.get("ph_max", prev.ph_max))),
                supports_lyophilization=bool(ov.get("supports_lyophilization", prev.supports_lyophilization)),
                supports_autoclave_121c=bool(ov.get("supports_autoclave_121c", prev.supports_autoclave_121c)),
            )

    def get_profile(self, canonical_id: str) -> CanonicalGradeProfile:
        with self._lock:
            if canonical_id not in self._profiles:
                raise VialQueryError("ERR_UNKNOWN_CANONICAL_GRADE", f"Unknown glass grade: {canonical_id}")
            return self._profiles[canonical_id]

    def evaluate(
        self,
        *,
        grade_canonical_id: str = "USP_TYPE_I_BORO_50",
        capacity_code: str | None = None,
        neck_finish: str | None = None,
        requested_stopper_mm: int | None = None,
        drug_ph: str | float | Decimal | None = None,
        lyophilization: bool = False,
        autoclave_121c: bool = True,
    ) -> CompatDecision:
        with self._lock:
            profile = self.get_profile(grade_canonical_id)
            req = CompatGateRequest(
                grade_canonical_id=grade_canonical_id,
                capacity_code=capacity_code,
                neck_finish=neck_finish,
                requested_stopper_mm=requested_stopper_mm,
                drug_ph=parse_ph_decimal(drug_ph),
                lyophilization=lyophilization,
                autoclave_121c=autoclave_121c,
            )
            cache_key = (self._active_hash, req.cache_tuple())
            if cache_key in self._cache:
                cached = self._cache[cache_key]
                if self._registry is None or self._registry.is_fresh("pharma_compat_gate", cached.config_hash):
                    return CompatDecision(
                        config_hash=cached.config_hash,
                        verdict=cached.verdict,
                        checks=cached.checks,
                        blocking_codes=cached.blocking_codes,
                        recommended_stoppers=cached.recommended_stoppers,
                        recommended_caps=cached.recommended_caps,
                        cache_hit=True,
                    )
                self._cache.pop(cache_key, None)

            decision = evaluate_compatibility_rules(
                request=req,
                profile=profile,
                capacity_specs=self._capacity_specs,
                neck_finishes=self._neck_finishes,
                config_hash=self._active_hash,
            )
            self._cache[cache_key] = decision
            return decision
