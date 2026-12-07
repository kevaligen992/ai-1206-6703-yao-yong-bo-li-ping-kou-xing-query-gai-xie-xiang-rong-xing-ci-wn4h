"""Shifted LogSumExp, Decimal largest-remainder normalization, ECE fitting, and Helmholtz OOD scoring."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_DOWN, getcontext
from typing import Sequence

from glass_vial_query.core import VialQueryError
from glass_vial_query.vial_temp_cal.contracts import EceMetrics

PROB_QUANTUM = Decimal("0.000000000001")  # 1e-12


def shifted_log_sum_exp(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, list[float]]:
    """Compute shifted LogSumExp(z / T) and overflow-safe Softmax probabilities."""
    if not logits:
        raise VialQueryError("ERR_EMPTY_LOGITS", "Candidate logits sequence cannot be empty")
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise VialQueryError("ERR_INVALID_TEMPERATURE", f"Temperature must be finite > 0, got {temperature}")
    for val in logits:
        if not math.isfinite(val):
            raise VialQueryError("ERR_NON_FINITE_LOGIT", f"Non-finite logit encountered: {val}")

    scaled = [float(z) / temperature for z in logits]
    max_s = max(scaled)
    exps = [math.exp(s - max_s) for s in scaled]
    denom = sum(exps)
    lse = max_s + math.log(denom)
    probs = [e / denom for e in exps]
    return lse, probs


def quantize_probabilities_decimal(
    probs: Sequence[float],
    quantum: Decimal = PROB_QUANTUM,
) -> tuple[tuple[Decimal, ...], Decimal]:
    """Quantize probability vector with largest-remainder conservation so sum == Decimal('1.000000000000')."""
    if not probs:
        raise VialQueryError("ERR_EMPTY_PROBS", "Probability vector cannot be empty")
    raw_dec = [Decimal(repr(max(0.0, float(p)))) for p in probs]
    total_raw = sum(raw_dec, Decimal(0))
    if total_raw <= Decimal(0):
        raise VialQueryError("ERR_ZERO_PROB_SUM", "Probability mass must be positive")
    normalized = [val / total_raw for val in raw_dec]

    scale_units = int((Decimal("1") / quantum).to_integral_value())
    floored_units: list[int] = []
    remainders: list[tuple[Decimal, int]] = []
    for idx, p_dec in enumerate(normalized):
        scaled = p_dec * scale_units
        floor_u = int(scaled.to_integral_value(rounding=ROUND_DOWN))
        floored_units.append(floor_u)
        remainders.append((scaled - Decimal(floor_u), idx))

    deficit = scale_units - sum(floored_units)
    if deficit > 0:
        remainders.sort(key=lambda item: (-item[0], item[1]))
        for k in range(deficit):
            target_idx = remainders[k % len(remainders)][1]
            floored_units[target_idx] += 1
    elif deficit < 0:
        remainders.sort(key=lambda item: (item[0], -item[1]))
        rem_to_drop = -deficit
        for _, target_idx in remainders:
            if rem_to_drop == 0:
                break
            if floored_units[target_idx] > 0:
                take = min(floored_units[target_idx], rem_to_drop)
                floored_units[target_idx] -= take
                rem_to_drop -= take

    result = tuple((Decimal(u) * quantum).quantize(quantum) for u in floored_units)
    return result, sum(result, Decimal(0))


def decimal_softmax_oracle(logits: Sequence[float], temperature: float = 1.0) -> list[Decimal]:
    """High-precision Decimal exp reference oracle for numerical stability validation."""
    ctx = getcontext()
    old_prec = ctx.prec
    try:
        ctx.prec = 50
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(z)) / t_dec for z in logits]
        max_s = max(scaled)
        exps = [(s - max_s).exp() for s in scaled]
        denom = sum(exps, Decimal(0))
        return [e / denom for e in exps]
    finally:
        ctx.prec = old_prec


def helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, float, list[float]]:
    """Compute overflow-safe Helmholtz free energy E(z; T) = -T * LogSumExp(z / T)."""
    lse, probs = shifted_log_sum_exp(logits, temperature=temperature)
    free_energy = -temperature * lse
    return free_energy, lse, probs


def compute_ece(
    logits_batch: Sequence[Sequence[float]],
    labels: Sequence[int],
    *,
    temperature: float = 1.0,
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error across equal-width confidence bins."""
    if not logits_batch or len(logits_batch) != len(labels):
        raise VialQueryError("ERR_INVALID_CALIBRATION_BATCH", "Logits batch and labels must be non-empty and equal length")

    bin_totals = [0] * num_bins
    bin_conf_sums = [0.0] * num_bins
    bin_acc_sums = [0.0] * num_bins
    n_samples = len(logits_batch)

    for logits, label in zip(logits_batch, labels):
        _, probs = shifted_log_sum_exp(logits, temperature=temperature)
        pred_idx = max(range(len(probs)), key=lambda i: probs[i])
        conf = probs[pred_idx]
        acc = 1.0 if pred_idx == label else 0.0
        bin_idx = min(num_bins - 1, max(0, int(conf * num_bins)))
        bin_totals[bin_idx] += 1
        bin_conf_sums[bin_idx] += conf
        bin_acc_sums[bin_idx] += acc

    ece = 0.0
    for b in range(num_bins):
        if bin_totals[b] == 0:
            continue
        avg_conf = bin_conf_sums[b] / bin_totals[b]
        avg_acc = bin_acc_sums[b] / bin_totals[b]
        ece += (bin_totals[b] / n_samples) * abs(avg_acc - avg_conf)
    return ece


def fit_temperature_grid_search(
    logits_batch: Sequence[Sequence[float]],
    labels: Sequence[int],
    *,
    min_temp: float = 0.25,
    max_temp: float = 6.0,
    steps: int = 115,
    num_bins: int = 10,
) -> EceMetrics:
    """Fit temperature scalar T minimizing NLL on validation logits and compare ECE."""
    uncal_ece = compute_ece(logits_batch, labels, temperature=1.0, num_bins=num_bins)
    best_temp = 1.0
    best_nll = float("inf")

    for step in range(steps + 1):
        cand_t = min_temp + (max_temp - min_temp) * (step / max(1, steps))
        nll = 0.0
        for logits, label in zip(logits_batch, labels):
            _, probs = shifted_log_sum_exp(logits, temperature=cand_t)
            p_true = max(1e-15, probs[label])
            nll -= math.log(p_true)
        if nll < best_nll:
            best_nll = nll
            best_temp = cand_t

    cal_ece = compute_ece(logits_batch, labels, temperature=best_temp, num_bins=num_bins)
    return EceMetrics(
        uncalibrated_ece=uncal_ece,
        calibrated_ece=cal_ece,
        fitted_temperature=best_temp,
        sample_count=len(logits_batch),
        ece_reduced=cal_ece < uncal_ece,
    )
