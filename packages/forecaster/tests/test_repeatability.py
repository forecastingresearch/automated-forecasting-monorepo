from math import comb, inf, nan
from random import Random

import pytest
from fri_forecaster.repeatability import Monitor, PanelMonitor, _ranks


@pytest.mark.parametrize("n", [1, 10, 28, 29, 60, 150, 512])
@pytest.mark.parametrize("p", [0.5, 0.9, 0.95])
def test_order_statistic_tails(n, p):
    lo, hi = _ranks(n, p, 0.90)
    mass = [comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(n + 1)]
    assert sum(mass[:lo]) <= 0.05 + 1e-10
    assert sum(mass[hi:]) <= 0.05 + 1e-10
    assert sum(mass[: lo + 1]) >= 0.05 - 1e-10
    assert sum(mass[hi - 1 :]) >= 0.05 - 1e-10


def test_cold_start_ties_and_reset():
    m = Monitor()
    assert m.estimate.interval(3) is None
    for _ in range(28):
        assert m.observe(4, 4).rate == 0.5
    assert m.estimate.upper is None
    for _ in range(44):
        m.observe(4, 4)
    assert m.estimate.interval(3) == (3, 3)
    assert m.estimate.rate == 0.05
    for _ in range(24):
        m.observe(1, 4)
    assert m.estimate.resets == 1
    assert m.estimate.pairs == 0 and m.estimate.rate == 0.5
    for _ in range(80):
        m.observe(1, 4)
    assert m.estimate.interval(7) == (4, 10)
    assert m.estimate.rate == 0.05


def test_tail_uncertainty_and_bounded_history():
    m = Monitor(window=96)
    for i in range(101):
        m.observe(0, int(i % 11 == 0))
    assert m.estimate.pairs == 96
    assert m.estimate.lower == 0 and m.estimate.upper == 1
    assert m.estimate.rate == m.ceiling


def test_pairs_and_settings():
    for kw in (
        {"floor": 0},
        {"ceiling": 2},
        {"window": 2},
        {"quantile": 0.9999},
        {"confidence": 1},
        {"relative_precision": 0},
    ):
        with pytest.raises(ValueError):
            Monitor(**kw)
    m = Monitor()
    for x in (True, None, nan, inf, "a"):
        with pytest.raises(ValueError):
            m.observe(1, x)
    assert m.estimate.pairs == 0


def test_panel_covariance_missing_and_order():
    p = PanelMonitor({"a": 1, "b": 2})
    for _ in range(48):
        p.observe({"a": 2, "b": 5}, {"b": 4, "a": 4})
    assert p.ensemble.estimate.radius == 0
    assert p.members["a"].estimate.radius == 2
    assert p.members["b"].estimate.radius == 1
    assert p.rate == 0.05
    p.observe({"a": 2, "b": 5}, {"b": 4, "a": None})
    assert p.members["a"].estimate.pairs == 48
    assert p.members["b"].estimate.pairs == 49
    assert p.ensemble.estimate.pairs == 49
    p.observe({"a": None, "b": None}, {"a": 3, "b": 1})
    assert p.ensemble.estimate.pairs == 49
    for row in ({"a": 1}, {"a": 2, "b": nan}):
        with pytest.raises(ValueError):
            p.observe(row, {"a": 3, "b": 1})
    assert p.ensemble.estimate.pairs == 49


def test_missing_member_reweights_each_run():
    p = PanelMonitor({"a": 1, "b": 2})
    for _ in range(36):
        p.observe({"a": 2, "b": 5}, {"b": 6, "a": None})
    assert p.ensemble.estimate.radius == 2
    assert p.members["a"].estimate.pairs == 0
    assert p.rate == 0.5


def test_adaptive_stream():
    noise, coin = Random(17), Random(37)
    m = Monitor()
    hits = observed = count = 0
    for _ in range(6000):
        sample = m.select(coin)
        x, y = noise.gauss(0, 1), noise.gauss(0, 1)
        interval = m.estimate.interval(x)
        if interval:
            observed += 1
            hits += interval[0] <= y <= interval[1]
        if sample:
            count += 1
            m.observe(x, y)
    assert 0.84 < hits / observed < 0.96
    assert 300 < count < 1500


def test_two_misses_temporarily_accelerate_without_erasing_history():
    m = Monitor()
    for _ in range(80):
        m.observe(1, 2)
    assert m.observe(1, 5).rate == m.floor
    assert m.observe(1, 5).rate == m.ceiling
    for _ in range(6):
        m.observe(1, 2)
    assert m.estimate.rate == m.floor
    assert m.estimate.pairs == 88


def test_tied_coordinates_can_move_together():
    p = PanelMonitor({"a": 1, "b": 2})
    for _ in range(45):
        p.observe({"a": 1, "b": 2}, {"a": 3, "b": 4})
    assert p.ensemble.estimate.radius == pytest.approx(2)
