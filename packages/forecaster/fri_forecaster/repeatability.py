"""Offline, scalar repeatability monitor. No provider calls or scheduler hooks.

Use a separate instance for each question, configuration and output (member or
ensemble). Supply disjoint random pairs. An interval predicts another output
under comparable conditions, not the event or the oracle's latent mean.
"""

from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from math import ceil, exp, isfinite, lgamma, log, log1p, sqrt
from random import Random


@dataclass(frozen=True)
class Estimate:
    pairs: int
    radius: float | None
    lower: float
    upper: float | None  # unbounded while there is insufficient tail evidence
    rate: float
    resets: int

    def interval(self, score: float) -> tuple[float, float] | None:
        if not isfinite(score):
            raise ValueError("Nonfinite forecast")
        if self.radius is None:
            return None
        return score - self.radius, score + self.radius


@lru_cache(maxsize=4096)
def _ranks(n: int, p: float, confidence: float) -> tuple[int, int]:
    """One-based order statistics enclosing the quantile at fixed n.

    For continuous data K, the count below the quantile, is binomial(n,p).
    Choose lo,hi with P(K < lo) and P(K >= hi) each <= (1-confidence)/2.
    Ranks 0 and n+1 are sentinels for the support endpoints.
    """
    tail = (1 - confidence) / 2
    cdf = 0.0
    lo = 0
    for k in range(n + 1):
        cdf += exp(
            lgamma(n + 1)
            - lgamma(k + 1)
            - lgamma(n - k + 1)
            + k * log(p)
            + (n - k) * log1p(-p)
        )
        if cdf <= tail:
            lo = k + 1
        if cdf >= 1 - tail:
            return lo, k + 1
    return lo, n + 1


def _shift(old: list[float], new: list[float]) -> bool:
    """Two-sample Kolmogorov–Smirnov distance as an alarm, not a sequential test."""
    a, b = sorted(old), sorted(new)
    limit = 1.63 * sqrt(1 / len(a) + 1 / len(b))
    return any(
        abs(bisect_right(a, x) / len(a) - bisect_right(b, x) / len(b)) > limit
        for x in a + b
    )


class Monitor:
    """Bounded history. All defaults are offline pilot settings."""

    def __init__(
        self,
        *,
        quantile: float = 0.90,
        confidence: float = 0.90,
        relative_precision: float = 0.20,
        floor: float = 0.05,
        ceiling: float = 0.50,
        window: int = 512,
        block: int = 24,
    ):
        if not (
            0 < quantile < 1
            and 0 < confidence < 1
            and 0 < relative_precision < 1
            and 0 < floor <= ceiling <= 1
        ):
            raise ValueError("Invalid probability or precision")
        if (
            type(block) is not int
            or type(window) is not int
            or block < 8
            or window < 3 * block
        ):
            raise ValueError("Need at least three blocks of eight or more pairs")
        if _ranks(window, quantile, confidence)[1] > window:
            raise ValueError("Window too small to bound this quantile")
        self.quantile, self.confidence = quantile, confidence
        self.precision, self.floor, self.ceiling = relative_precision, floor, ceiling
        self._gaps = deque(maxlen=window)
        self._block = block
        self._seen = self._resets = 0
        self._misses = self._burst = 0
        self.estimate = Estimate(0, None, 0.0, None, ceiling, 0)

    def select(self, rng: Random) -> bool:
        """Draw before seeing the original forecast. Never select repeats recursively."""
        return rng.random() < self.estimate.rate

    def observe(self, original: float, repeat: float) -> Estimate:
        if not all(type(v) in (int, float) and isfinite(v) for v in (original, repeat)):
            raise ValueError("A complete finite pair is required")
        gap = abs(float(repeat) - float(original))
        if not isfinite(gap):
            raise ValueError("Nonfinite difference")
        # Two consecutive misses temporarily accelerate data collection.
        # Only a block-level alarm can discard calibration data.
        last = self.estimate.radius
        self._misses = self._misses + 1 if last is not None and gap > last else 0
        self._burst = 6 if self._misses >= 2 else max(0, self._burst - 1)
        self._gaps.append(gap)
        self._seen += 1
        gaps = list(self._gaps)
        n = len(gaps)
        if (
            n >= 3 * self._block
            and self._seen % self._block == 0
            and _shift(gaps[: -self._block], gaps[-self._block :])
        ):
            # Rebuild from fresh pairs rather than fitting to the trigger batch.
            self._gaps.clear()
            self._seen = self._misses = self._burst = 0
            self._resets += 1
            self.estimate = Estimate(0, None, 0.0, None, self.ceiling, self._resets)
            return self.estimate
        gaps.sort()
        lo, hi = _ranks(n, self.quantile, self.confidence)
        lower = gaps[lo - 1] if lo else 0.0
        upper = gaps[hi - 1] if hi <= n else None
        rate = self.ceiling
        radius = None
        if upper is not None:
            radius = gaps[ceil(n * self.quantile) - 1]
            # Half-width relative to the estimated radius. For a zero radius,
            # only an all-zero band counts as precise.
            if radius or upper == 0:
                error = (upper - lower) / radius / 2 if radius else 0.0
                ramp = min(1.0, max(0.0, error / self.precision - 1))
                rate = self.floor + ramp * (self.ceiling - self.floor)
        if self._burst:
            rate = self.ceiling
        self.estimate = Estimate(n, radius, lower, upper, rate, self._resets)
        return self.estimate


class PanelMonitor:
    """One scalar question per panel. One random decision replays the entire panel."""

    def __init__(self, weights: dict[str, float], **settings):
        if not weights or not all(isfinite(w) and w > 0 for w in weights.values()):
            raise ValueError("Positive frozen panel weights required")
        self._weights = dict(weights)
        self.members = {name: Monitor(**settings) for name in weights}
        self.ensemble = Monitor(**settings)

    @property
    def rate(self) -> float:
        return max(m.estimate.rate for m in [self.ensemble, *self.members.values()])

    def select(self, rng: Random) -> bool:
        return rng.random() < self.rate

    def observe(
        self, original: dict[str, float | None], repeat: dict[str, float | None]
    ) -> None:
        """Each run may have missing members. Never convert missing values to zero."""
        from .panel import aggregate

        for row in (original, repeat):
            if row.keys() != self._weights.keys():
                raise ValueError(
                    "Panel changed. Use None for individual missing answers"
                )
            if any(
                v is not None and (type(v) not in (int, float) or not isfinite(v))
                for v in row.values()
            ):
                raise ValueError("Invalid panel forecast")
        a = [original[k] for k in self._weights]
        b = [repeat[k] for k in self._weights]
        totals = [
            aggregate(row, weights=list(self._weights.values())) for row in (a, b)
        ]
        pairs = [(self.ensemble, *totals), *zip(self.members.values(), a, b)]
        complete = [(m, x, y) for m, x, y in pairs if x is not None and y is not None]
        if any(not isfinite(y - x) for _, x, y in complete):
            raise ValueError("Nonfinite difference")
        for monitor, x, y in complete:
            monitor.observe(x, y)
