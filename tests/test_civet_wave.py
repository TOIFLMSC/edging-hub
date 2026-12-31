"""Only detection is under test. No manual mark, game phase or motor is an input."""

import pytest

from edging_hub.civet.stream import Sample
from edging_hub.civet.wave import WaveDetector


def feed(detector, i, pressure, *, fresh=True, generation=1, ns=None):
    return detector.update(Sample(
        i * 100_000_000 if ns is None else ns, i, generation, pressure,
        "fresh" if fresh else "stabilizing",
    ))


@pytest.mark.parametrize("base", [9.5, 23.8, 29.0])
def test_wave_is_causal_and_relative(base):
    detector = WaveDetector()
    for i in range(120):
        pressure = base - .0003 * i + (.06 if i >= 94 else 0)
        wave = feed(detector, i, pressure)
        assert not wave or not wave.detected
    results = [feed(detector, i, base + min(.23, .09 + .07 * (i - 120))) for i in range(120, 128)]
    hits = [v for v in results if v and v.detected]
    assert hits and 12_100_000_000 <= hits[0].at_ns <= 12_500_000_000


@pytest.mark.parametrize("cause", ["gap", "quality", "generation", "duplicate", "refill", "batch", "lost"])
def test_no_candidate_across_discontinuity(cause):
    detector = WaveDetector()
    for i in range(120):
        feed(detector, i, 20 + .06 * (i >= 95))
    if cause == "refill":
        detector.reset()
    for i in range(120, 125):
        ns = i * 100_000_000
        if cause == "gap":
            ns += 400_000_000
        if cause == "duplicate":
            ns -= 100_000_000
        if cause == "batch":
            ns = 12_000_000_000 + (i - 120) * 100_000
        wave = feed(detector, i + (cause == "lost"), 20 + min(.25, .09 + .07 * (i - 120)),
                    generation=2 if cause == "generation" else 1,
                    fresh=cause != "quality" or i > 120, ns=ns)
        assert not wave or not wave.detected


def test_step_after_shallow_rise_is_not_a_wave():
    detector = WaveDetector()
    for i in range(200):
        wave = feed(detector, i, 20 + .06 * (i >= 95) + .25 * (i >= 120))
        assert not wave or not wave.detected


def test_plateau_cannot_create_its_own_approach():
    detector = WaveDetector()
    for i in range(190):
        wave = feed(detector, i, 20 + min(.21, max(0, (i - 120) * .05)))
        assert not wave or not wave.detected


def test_single_high_outlier_and_noisy_background_are_rejected():
    detector = WaveDetector()
    for i in range(300):
        pressure = 22 + .06 * (i >= 95) + .5 * (i == 120)
        if i >= 140:
            pressure += .14 * (-1)**i if i < 275 else .40
        wave = feed(detector, i, pressure)
        assert not wave or not wave.detected
