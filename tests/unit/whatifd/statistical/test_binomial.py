"""Verify exact bounds by directly summing the binomial probabilities."""

import math

import pytest

from whatifd.statistical.binomial import binomial_upper_bound


@pytest.mark.parametrize(
    ("events", "trials", "alpha"),
    [(1, 10, 0.05), (5, 10, 0.05), (9, 10, 0.05), (1, 80, 0.025), (400, 800, 0.05 / 3)],
)
def test_upper_bound_inverts_binomial_lower_tail(events: int, trials: int, alpha: float) -> None:
    upper = binomial_upper_bound(events, trials, alpha)
    assert events / trials < upper < 1
    cdf = math.fsum(
        math.comb(trials, k) * upper**k * (1 - upper) ** (trials - k) for k in range(events + 1)
    )
    assert cdf == pytest.approx(alpha, abs=1e-12)


def test_zero_and_all_events() -> None:
    assert binomial_upper_bound(0, 5, 0.05) == pytest.approx(1 - 0.05 ** (1 / 5))
    assert binomial_upper_bound(5, 5, 0.05) == 1
