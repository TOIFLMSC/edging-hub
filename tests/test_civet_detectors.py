import pytest

from edging_hub.civet.detectors import DetectorPair, Parameters
from edging_hub.civet.stream import Sample


def run(values, settings=None):
    detectors = DetectorPair(settings or Parameters(baseline_kpa=10))
    return [event for ns, delta, generation, quality, window in values
            for event in detectors.update(Sample(ns * 1_000_000, ns, generation, 10 + delta, quality),
                                          phase='edge_ready', window=window)]


def test_fast_threshold_and_peak_accumulator_distinguish_patterns():
    assert [(e.algorithm, e.at_ns) for e in run([
        (0, 0, 1, 'fresh', 'a'), (100, .61, 1, 'fresh', 'a'),
    ])] == [('fast', 100_000_000)]
    series = [(at, value, 1, 'fresh', 'a') for at, value in
              [(0, 0), (100, .30), (200, 0), (500, 0), (600, .30), (700, 0),
               (1000, 0), (1100, .30), (1200, 0)]]
    assert [(e.algorithm, e.at_ns) for e in run(series)] == [('peaks', 1_200_000_000)]
    assert run(series[:-1]) == []


def test_hold_cannot_cross_gap_or_edge_window():
    y = Parameters(baseline_kpa=10, hold_ms=200)
    trace = [(0, 0, 1, 'fresh', 'a'), (100, .8, 1, 'fresh', 'a'),
             (200, .8, 1, 'fresh', 'a'), (300, .8, 2, 'stabilizing', 'a'),
             (400, .8, 2, 'fresh', 'b'), (600, .8, 2, 'fresh', 'b')]
    assert [(e.algorithm, e.at_ns) for e in run(trace, y)] == [('fast', 600_000_000)]
    assert run(trace[:-1], y) == []


def test_profile_validation():
    with pytest.raises(ValueError, match='порог'):
        Parameters(baseline_kpa=2, threshold_kpa=.3, release_kpa=.4)
