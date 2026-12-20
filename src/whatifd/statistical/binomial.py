"""One-sided exact binomial limits for prespecified rate endpoints."""

from __future__ import annotations

import math


def binomial_upper_bound(events: int, trials: int, alpha: float) -> float:
    """Return the one-sided Clopper-Pearson upper bound at level 1 - alpha."""
    if not 0 <= events <= trials or trials <= 0 or not 0 < alpha < 0.5:
        raise ValueError("Expected 0 <= events <= trials, trials > 0, and 0 < alpha < 0.5")
    if events == trials:
        return 1.0
    log_alpha = math.log(alpha)
    if events == 0:
        return -math.expm1(log_alpha / trials)

    log_coefficient = (
        math.lgamma(trials + 1) - math.lgamma(events + 1) - math.lgamma(trials - events + 1)
    )
    lower, upper = events / trials, 1.0
    for _ in range(52):
        middle = (lower + upper) / 2
        if not lower < middle < upper:
            break
        log_cdf = _log_binomial_cdf(events, trials, middle, log_coefficient)
        if log_cdf > log_alpha:
            lower = middle
        else:
            upper = middle
    return upper


def _log_binomial_cdf(events: int, trials: int, p: float, log_coefficient: float) -> float:
    # Sum downwards from the largest mass in the lower tail. Every term is
    # relative to that mass, so the CDF can be evaluated without underflow
    # even when the absolute probabilities are very small.
    odds = (1 - p) / p
    term = total = 1.0
    for count in range(events, 0, -1):
        term *= count / (trials - count + 1) * odds
        if term == 0:
            break
        total += term
    return (
        log_coefficient
        + events * math.log(p)
        + (trials - events) * math.log1p(-p)
        + math.log(total)
    )
