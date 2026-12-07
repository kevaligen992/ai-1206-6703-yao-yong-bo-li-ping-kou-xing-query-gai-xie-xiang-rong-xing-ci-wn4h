"""Public service facade for temperature-scaled softmax calibration and OOD rejection."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Sequence

from glass_vial_query.core import load_json_config
from glass_vial_query.vial_temp_cal.contracts import (
    CalibrationAssessment,
    EceMetrics,
    OodVerdict,
)
from glass_vial_query.vial_temp_cal.energy_calibrator import (
    compute_ece,
    decimal_softmax_oracle,
    fit_temperature_grid_search,
    helmholtz_free_energy,
    quantize_probabilities_decimal,
)


class VialCalibrationService:
    """Calibrates rewrite candidate logits and rejects out-of-domain non-pharma queries."""

    def __init__(self, calibration_config: dict[str, Any] | None = None) -> None:
        self._config = calibration_config if calibration_config is not None else load_json_config("rewrite_calibration.json")
        self._temperature = float(self._config.get("default_temperature", 1.65))
        self._energy_threshold = float(self._config.get("energy_ood_threshold", -1.85))
        self._min_domain_tokens = int(self._config.get("min_domain_token_count", 1))
        self._ece_bins = int(self._config.get("ece_bins", 10))
        self._domain_keywords = tuple(str(k).lower() for k in self._config.get("pharma_domain_keywords", []))

    @property
    def temperature(self) -> float:
        return self._temperature

    def set_temperature(self, temperature: float) -> None:
        min_t = float(self._config.get("min_temperature", 0.2))
        max_t = float(self._config.get("max_temperature", 10.0))
        self._temperature = max(min_t, min(max_t, float(temperature)))

    def assess(
        self,
        logits: Sequence[float],
        *,
        domain_token_count: int = 1,
        query_text: str = "",
        temperature_override: float | None = None,
    ) -> CalibrationAssessment:
        temp = float(temperature_override) if temperature_override is not None else self._temperature
        free_energy, lse, probs = helmholtz_free_energy(logits, temperature=temp)
        dec_probs, dec_sum = quantize_probabilities_decimal(probs)
        top_conf = max(probs)

        reason_codes: list[str] = []
        query_lower = query_text.lower()
        keyword_hits = sum(1 for kw in self._domain_keywords if kw in query_lower) if query_text else domain_token_count
        effective_domain_hits = keyword_hits if query_text else domain_token_count

        energy_ood = free_energy > self._energy_threshold
        domain_ood = effective_domain_hits < self._min_domain_tokens
        is_ood = energy_ood or domain_ood

        if is_ood:
            reason_codes.append("OOD_NON_PHARMA_CONTAINER")
            if energy_ood:
                reason_codes.append("OOD_FREE_ENERGY_EXCEEDED")
            if domain_ood:
                reason_codes.append("OOD_ZERO_PHARMA_DOMAIN_TOKENS")
            verdict = OodVerdict.OOD_REJECTED
        else:
            reason_codes.append("OK_IN_DOMAIN_CALIBRATED")
            verdict = OodVerdict.IN_DOMAIN

        return CalibrationAssessment(
            temperature=temp,
            raw_logits=tuple(float(x) for x in logits),
            probabilities=dec_probs,
            probability_sum=dec_sum,
            log_sum_exp=lse,
            helmholtz_free_energy=free_energy,
            top_confidence=top_conf,
            ood_verdict=verdict,
            is_ood=is_ood,
            reason_codes=tuple(reason_codes),
        )

    def fit_calibration(
        self,
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
    ) -> EceMetrics:
        metrics = fit_temperature_grid_search(
            logits_batch,
            labels,
            min_temp=float(self._config.get("min_temperature", 0.2)),
            max_temp=float(self._config.get("max_temperature", 10.0)),
            num_bins=self._ece_bins,
        )
        if metrics.ece_reduced:
            self.set_temperature(metrics.fitted_temperature)
        return metrics

    def verify_decimal_oracle_parity(
        self,
        logits: Sequence[float],
        *,
        temperature: float | None = None,
        atol: float = 1e-6,
    ) -> tuple[bool, float]:
        temp = float(temperature) if temperature is not None else self._temperature
        _, _, probs = helmholtz_free_energy(logits, temperature=temp)
        oracle = decimal_softmax_oracle(logits, temperature=temp)
        max_diff = max(abs(Decimal(str(p)) - o) for p, o in zip(probs, oracle))
        return float(max_diff) < atol, float(max_diff)

    def evaluate_ece(
        self,
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
        *,
        temperature: float | None = None,
    ) -> float:
        temp = float(temperature) if temperature is not None else self._temperature
        return compute_ece(logits_batch, labels, temperature=temp, num_bins=self._ece_bins)
