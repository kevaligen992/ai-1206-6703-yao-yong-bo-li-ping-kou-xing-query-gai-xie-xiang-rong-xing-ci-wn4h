"""Data contracts for temperature-scaled probability calibration and energy-based OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any


class OodVerdict(str, Enum):
    IN_DOMAIN = "IN_DOMAIN"
    OOD_REJECTED = "OOD_REJECTED"


@dataclass(frozen=True)
class EceMetrics:
    """Expected Calibration Error comparison before and after temperature scaling."""

    uncalibrated_ece: float
    calibrated_ece: float
    fitted_temperature: float
    sample_count: int
    ece_reduced: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "uncalibrated_ece": round(self.uncalibrated_ece, 6),
            "calibrated_ece": round(self.calibrated_ece, 6),
            "fitted_temperature": round(self.fitted_temperature, 4),
            "sample_count": self.sample_count,
            "ece_reduced": self.ece_reduced,
        }


@dataclass(frozen=True)
class CalibrationAssessment:
    """Complete probability calibration and Helmholtz free-energy OOD assessment."""

    temperature: float
    raw_logits: tuple[float, ...]
    probabilities: tuple[Decimal, ...]
    probability_sum: Decimal
    log_sum_exp: float
    helmholtz_free_energy: float
    top_confidence: float
    ood_verdict: OodVerdict
    is_ood: bool
    reason_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": round(self.temperature, 4),
            "raw_logits": [round(x, 6) for x in self.raw_logits],
            "probabilities": [str(p) for p in self.probabilities],
            "probability_sum": str(self.probability_sum),
            "log_sum_exp": round(self.log_sum_exp, 6),
            "helmholtz_free_energy": round(self.helmholtz_free_energy, 6),
            "top_confidence": round(self.top_confidence, 6),
            "ood_verdict": self.ood_verdict.value,
            "is_ood": self.is_ood,
            "reason_codes": list(self.reason_codes),
        }
