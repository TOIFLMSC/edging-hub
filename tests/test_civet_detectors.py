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


def local_trace(pressure, *, interrupted_at=None, new_window_at=None, pause_at=None):
    settings=Parameters(baseline_kpa=10)
    detector=DetectorPair(settings)
    events=[]
    for i in range(90):
        if i==pause_at:
            detector.phase_changed('paused')
            detector.phase_changed('edge_ready')
        decisions=detector.update(
            Sample(i*100_000_000,i,1+(interrupted_at is not None and i>=interrupted_at),
                   pressure(i),'stabilizing' if i==interrupted_at else 'fresh'),
            phase='edge_ready' if i>=68 else 'countdown',
            window=2 if new_window_at is not None and i>=new_window_at else 1)
        events.extend(event for event in decisions if event.algorithm=='local')
    return events


def test_local_edge_requires_sustained_rise_and_uses_recent_pressure():
    for level in (12.,27.):
        def drift(i):
            return level-.004*i

        assert not local_trace(drift)
        assert not local_trace(lambda i: drift(i)+(.45 if i==72 else 0))
        assert not local_trace(lambda i: drift(i)+min(.23,max(0.,(i-70)*.014)))
        events=local_trace(lambda i: drift(i)+(.24 if i>=72 else 0))
        assert len(events)==1
        assert 7_700_000_000<=events[0].at_ns<=8_000_000_000
        assert events[0].baseline_kpa==pytest.approx(drift(77),abs=.04)


def test_local_edge_clears_held_signal_on_gap_or_new_window():
    def pressure(i):
        return 16.+(.24 if i>=72 else 0)

    assert not local_trace(pressure,interrupted_at=75)
    assert not local_trace(pressure,new_window_at=75)
    assert not local_trace(pressure,pause_at=76)


def test_local_edge_does_not_count_a_buffered_peak_as_sustained():
    pressure=[(t,10.) for t in range(0,7000,100)]
    pressure.extend((t,10.24 if t<=7202 else 10.) for t in (7200,7201,7202,7305,7405,7505))
    detector=DetectorPair(Parameters(baseline_kpa=10))
    events=[event for i,(t,value) in enumerate(pressure)
            for event in detector.update(Sample(t*1_000_000,i,1,value,'fresh'),phase='edge_ready',window=1)]
    assert all(event.algorithm!='local' for event in events)


def test_local_edge_does_not_start_hold_between_two_short_peaks():
    assert not local_trace(lambda i: 10.24 if i in (72,73,74,77,78,79) else 10.)
