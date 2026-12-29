# Forecast repeatability experiment

This is a standalone Python component. It estimates how much a fresh forecast might move with the same inputs. There are no live jobs, API changes, or extra charges. An interval measures repeatability. Accuracy against resolved outcomes requires a separate evaluation.

## Running the experiment

From the repository root, with Python 3.11+ and pytest installed, run

```sh
PYTHONPATH=packages/forecaster pytest -q packages/forecaster/tests/test_repeatability.py
PYTHONPATH=packages/forecaster python3 packages/forecaster/examples/repeatability.py
```

The simulation draws 20 streams of 6,000 questions per scenario with four correlated model outputs. Each run uses a fresh common shock shared by all members plus independent member noise. One scenario replaces the individual Gaussian noise with a heavy-tailed Pareto draw. Another multiplies all noise scales by four halfway through. The monitor sees only randomly selected repeats. The evaluator checks the previous interval against every simulated pair for which an interval was available, before updating. All rates below are averages across streams, with random seeds 100 through 119 reserved for this check.

| Simulation | Queries repeated | Ensemble intervals available | Fresh scores inside interval | Ensemble resets over 20 streams |
| --- | ---: | ---: | ---: | ---: |
| Stable | 7.92% | 98.89% | 89.90% | 3 |
| Heavy tails | 10.56% | 98.86% | 89.62% | 4 |
| Fourfold increase | 9.99% | 97.80% | 88.79% | 26 |

After the increase all 20 streams raised an ensemble alarm, with a median delay of 80.5 queries. There were also false alarms under stable conditions. The results are illustrative. They do not verify coverage with real forecasts or guarantee it for individual inputs.

**Small studies have a different cost profile.** Across 1,000 simulated 65-query streams with independent Gaussian member noise and no previous data, the panel repeated 32.3 queries on average. Only 7.8 queries per stream had an ensemble interval ready in advance. At the end, 85.3% of streams had enough evidence for an interval. A later retrospective interval relies on stability across the stream.

## Using the component

```python
from random import Random
from fri_forecaster.repeatability import PanelMonitor

monitor = PanelMonitor({"a": 0.6, "b": 0.4})
rng = Random(17)
selected = monitor.select(rng)  # decide before seeing this forecast
if selected:
    monitor.observe({"a": 0.35, "b": 0.40}, {"a": 0.32, "b": 0.42})
estimate = monitor.ensemble.estimate
interval = estimate.interval(0.37)  # None during calibration
next_probability = monitor.rate
```

Use one monitor per domain, forecasting question, unit, frozen panel, instrument and oracle configuration. For a single scalar stream use `Monitor`. A caller should log the selection probability and decision, keep sessions separate with identical evidence, and supply each disjoint pair once in original order. Never feed back targeted reruns or select a repeat for another repeat. For a production restart, replay the ordered pair log. No storage or duplicate suppression is built in. Clamp displayed intervals to the physical support when relevant.

A panel decision applies to the whole question. The maximum rate across members and the ensemble controls selection, so a chronically absent member can keep sampling expensive. Missing answers are explicit `None` entries. The shared Forecast aggregator renormalizes weights separately in each run. The monitor compares the two aggregates directly, preserving correlated errors and missingness. Each member uses only its complete pairs. A run with no usable answers contributes no ensemble pair.

## Pilot settings

- Retain up to 512 absolute paired differences. The radius is the nearest-rank 90th percentile. The same marginal interval applies to comparable queries. Pooling assumes their difference distribution is sufficiently stable across queries.
- Use binomial order statistics to bracket that percentile with a central 90% fixed-sample band. This second 90% refers to uncertainty in the radius. Before the upper endpoint is finite (29 pairs with these settings), return no interval and request the ceiling rate. Do not count all pairwise combinations of repeated scores as independent observations.
- The repeat probability is 5% when the band's half-width is at most 20% of the radius. It rises linearly to 50% at 40% relative half-width. A zero radius with nonzero upper endpoint requests the ceiling.
- Two consecutive misses raise the sampling rate for six further observed pairs. Every 24 pairs, once at least 72 are present, compare the last block to earlier retained pairs using the two-sample Kolmogorov–Smirnov distance. If it exceeds `1.63 * sqrt(1/n_old + 1/n_new)`, discard the window including the trigger block and restart calibration. Start a fresh monitor immediately for any known configuration change.
- Rate control and drift alarms are heuristics. A fixed-sample band is not an anytime confidence sequence. Repeated inspection, adaptive collection, changing query mix, missing answers and correlated batches can all affect calibration. The sampling rate is a probability, not a spending cap. A live caller would need separate budget enforcement and ongoing independent audits.
