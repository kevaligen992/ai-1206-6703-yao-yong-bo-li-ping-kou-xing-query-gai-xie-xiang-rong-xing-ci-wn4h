"""Chemical pH window, lyophilization, autoclave sterilization, and closure diameter checks."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from glass_vial_query.borosil_grade_norm.contracts import CanonicalGradeProfile
from glass_vial_query.pharma_compat_gate.contracts import (
    CompatDecision,
    CompatGateRequest,
    CompatVerdict,
    GateRuleCheck,
)


def parse_ph_decimal(raw_ph: str | float | int | Decimal | None) -> Decimal | None:
    if raw_ph is None or raw_ph == "":
        return None
    return Decimal(str(raw_ph)).quantize(Decimal("0.01"))


def evaluate_compatibility_rules(
    request: CompatGateRequest,
    profile: CanonicalGradeProfile,
    capacity_specs: dict[str, dict[str, Any]],
    neck_finishes: dict[str, dict[str, Any]],
    config_hash: str,
) -> CompatDecision:
    """Evaluate all chemical and mechanical closure constraints deterministically."""
    checks: list[GateRuleCheck] = []
    blocking_codes: list[str] = []

    # 1. Drug pH tolerance window check (inclusive [ph_min, ph_max] for formulation bounds).
    if request.drug_ph is not None:
        ph_ok = profile.ph_min <= request.drug_ph <= profile.ph_max
        code = "OK_PH_WINDOW" if ph_ok else "ERR_PH_OUT_OF_RANGE"
        detail = (
            f"Formulation pH {request.drug_ph} within [{profile.ph_min}, {profile.ph_max}] for {profile.canonical_id}"
            if ph_ok
            else f"Formulation pH {request.drug_ph} exceeds {profile.canonical_id} tolerance [{profile.ph_min}, {profile.ph_max}]"
        )
        checks.append(GateRuleCheck("ph_tolerance", ph_ok, code, detail))
        if not ph_ok:
            blocking_codes.append(code)

        if request.drug_ph >= Decimal("8.00") and profile.hydrolytic_class > 1:
            alk_code = "ERR_ALKALINE_DELAMINATION_RISK"
            checks.append(
                GateRuleCheck(
                    "alkaline_delamination_guard",
                    False,
                    alk_code,
                    f"Alkaline pH {request.drug_ph} requires Hydrolytic Class 1 (5.0 borosilicate), got Class {profile.hydrolytic_class}",
                )
            )
            blocking_codes.append(alk_code)
        else:
            checks.append(
                GateRuleCheck(
                    "alkaline_delamination_guard",
                    True,
                    "OK_ALKALINE_GUARD",
                    "Alkaline delamination threshold satisfied",
                )
            )

    # 2. Lyophilization freeze-drying thermal shock and bottom wall uniformity check.
    if request.lyophilization:
        lyo_ok = profile.supports_lyophilization
        forming = None
        if request.capacity_code:
            cap_meta = capacity_specs.get(request.capacity_code.upper())
            if cap_meta:
                forming = str(cap_meta.get("forming", ""))
        forming_ok = forming != "molded"
        passed = lyo_ok and forming_ok
        code = "OK_LYO_COMPAT" if passed else "ERR_LYO_UNSUPPORTED"
        detail = (
            f"{profile.canonical_id} tubular vial validated for lyophilization"
            if passed
            else f"Lyophilization blocked: supports_lyo={lyo_ok}, forming={forming or 'unknown'}"
        )
        checks.append(GateRuleCheck("lyophilization_thermal_shock", passed, code, detail))
        if not passed:
            blocking_codes.append(code)

    # 3. 121C terminal autoclave sterilization check.
    if request.autoclave_121c:
        auto_ok = profile.supports_autoclave_121c
        code = "OK_AUTOCLAVE_121C" if auto_ok else "ERR_AUTOCLAVE_UNSUPPORTED"
        detail = (
            f"{profile.canonical_id} rated for 121C steam sterilization"
            if auto_ok
            else f"{profile.canonical_id} (thermal exp {profile.thermal_expansion_ppm} ppm) fails 121C autoclave margin"
        )
        checks.append(GateRuleCheck("autoclave_121c_sterilization", auto_ok, code, detail))
        if not auto_ok:
            blocking_codes.append(code)

    # 4. Neck finish and stopper/cap radial diameter compatibility check.
    expected_diameter: int | None = None
    recommended_stoppers: tuple[str, ...] = ()
    recommended_caps: tuple[str, ...] = ()

    if request.capacity_code and request.capacity_code.upper() in capacity_specs:
        expected_diameter = int(capacity_specs[request.capacity_code.upper()]["neck_diameter_mm"])

    neck_meta = None
    if request.neck_finish:
        for key, spec in neck_finishes.items():
            if key.lower() == request.neck_finish.lower() or str(spec.get("canonical_neck", "")).lower() == request.neck_finish.lower():
                neck_meta = spec
                break
    if neck_meta is not None:
        neck_mm = int(neck_meta["diameter_mm"])
        recommended_stoppers = tuple(neck_meta.get("compatible_stoppers", ()))
        recommended_caps = tuple(neck_meta.get("compatible_caps", ()))
        if expected_diameter is not None and neck_mm != expected_diameter:
            checks.append(
                GateRuleCheck(
                    "capacity_neck_alignment",
                    False,
                    "ERR_CLOSURE_DIAMETER_MISMATCH",
                    f"Capacity {request.capacity_code} expects {expected_diameter}mm neck, got {neck_mm}mm ({request.neck_finish})",
                )
            )
            blocking_codes.append("ERR_CLOSURE_DIAMETER_MISMATCH")
        else:
            checks.append(
                GateRuleCheck(
                    "capacity_neck_alignment",
                    True,
                    "OK_NECK_ALIGNMENT",
                    f"Neck diameter {neck_mm}mm aligns with vial capacity",
                )
            )
        if request.requested_stopper_mm is not None and request.requested_stopper_mm != neck_mm:
            checks.append(
                GateRuleCheck(
                    "stopper_diameter_alignment",
                    False,
                    "ERR_CLOSURE_DIAMETER_MISMATCH",
                    f"Requested {request.requested_stopper_mm}mm stopper mismatches {neck_mm}mm neck finish",
                )
            )
            if "ERR_CLOSURE_DIAMETER_MISMATCH" not in blocking_codes:
                blocking_codes.append("ERR_CLOSURE_DIAMETER_MISMATCH")
    elif expected_diameter is not None and request.requested_stopper_mm is not None:
        match_ok = expected_diameter == request.requested_stopper_mm
        code = "OK_STOPPER_DIAMETER" if match_ok else "ERR_CLOSURE_DIAMETER_MISMATCH"
        checks.append(
            GateRuleCheck(
                "stopper_diameter_alignment",
                match_ok,
                code,
                (
                    f"Stopper {request.requested_stopper_mm}mm matches capacity neck {expected_diameter}mm"
                    if match_ok
                    else f"Requested {request.requested_stopper_mm}mm stopper mismatches {request.capacity_code} ({expected_diameter}mm)"
                ),
            )
        )
        if not match_ok:
            blocking_codes.append(code)

    verdict = CompatVerdict.BLOCKED if blocking_codes else CompatVerdict.ALLOWED
    return CompatDecision(
        config_hash=config_hash,
        verdict=verdict,
        checks=tuple(checks),
        blocking_codes=tuple(dict.fromkeys(blocking_codes)),
        recommended_stoppers=recommended_stoppers,
        recommended_caps=recommended_caps,
        cache_hit=False,
    )
