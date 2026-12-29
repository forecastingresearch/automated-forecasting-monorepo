"""Seeded offline experiment. Hidden repeats measure coverage without training on them."""

from random import Random
from statistics import mean, median

from fri_forecaster.repeatability import PanelMonitor


def simulate(seed, scenario, size=6000):
    stream, coin = Random(seed), Random(seed + 1000)
    weights = {"A": 0.4, "B": 0.3, "C": 0.2, "D": 0.1}
    panel = PanelMonitor(weights)
    hits, count, selected, first_alarm = 0, 0, 0, None
    for i in range(size):
        take = panel.select(coin)
        scale = 4 if scenario == "shift" and i >= size // 2 else 1

        def forecast(scale=scale):
            common = stream.gauss(0, scale)
            return {
                k: common
                + scale
                * (
                    stream.paretovariate(2)
                    if scenario == "heavy"
                    else stream.gauss(0, 1)
                )
                for k in weights
            }

        a, b = forecast(), forecast()
        # Score every fresh pair against the previous estimate, even when unselected.
        interval = panel.ensemble.estimate.interval(
            sum(a[k] * w for k, w in weights.items())
        )
        if interval is not None:
            count += 1
            hits += (
                interval[0] <= sum(b[k] * w for k, w in weights.items()) <= interval[1]
            )
        if take:
            selected += 1
            before = panel.ensemble.estimate.resets
            panel.observe(a, b)
            if (
                panel.ensemble.estimate.resets > before
                and first_alarm is None
                and i >= size // 2
            ):
                first_alarm = i - size // 2 + 1
    return (
        selected / size,
        hits / count,
        count / size,
        panel.ensemble.estimate.resets,
        first_alarm,
    )


if __name__ == "__main__":
    for scenario in ("stable", "heavy", "shift"):
        rows = [simulate(i, scenario) for i in range(100, 120)]
        rates, hits, available, resets, delays = zip(*rows, strict=True)
        print(
            scenario,
            "repeat rate",
            round(mean(rates), 4),
            "coverage",
            round(mean(hits), 4),
            "availability",
            round(mean(available), 4),
            "total ensemble resets",
            sum(resets),
        )
        if scenario == "shift":
            detected = [d for d in delays if d is not None]
            print(
                "streams with post-change alarms",
                len(detected),
                "median query delay",
                median(detected) if detected else None,
            )
