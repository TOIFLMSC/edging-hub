"""Synthetic streams only. These tests never call a device or start a game."""

import pytest

from edging_hub.civet.stream import Sample
from edging_hub.civet.wave_zone import ZoneDetector


def point(i, value, *, ns=None, generation=1, quality="fresh"):
    return Sample(i * 100_000_000 if ns is None else ns, i, generation, value, quality)


def trace(i, baseline=20, *, smooth=False):
    noise = .018 * (-1) ** i if smooth and i < 120 else 0
    rise = min(.13 if smooth else .24, max(0, i - 119) * .04)
    return baseline - i * .0002 + noise + .08 * (i >= 95) + rise


@pytest.mark.parametrize("smooth", [True, False])
def test_first_signal_is_relative_and_needs_confirmation(smooth):
    results = []
    for base in (9, 20, 28):
        detector = ZoneDetector()
        values = [detector.update(point(i, trace(i, base, smooth=smooth))) for i in range(140)]
        first = next(i for i, v in enumerate(values) if v and v.detected)
        assert 120 < first < 140
        assert values[first].at_ns == first * 100_000_000
        assert values[first - 1].wave or values[first - 1].smooth
        assert values[first].smooth if smooth else values[first].wave
        results.append(first)
    assert len(set(results)) == 1


@pytest.mark.parametrize("failure", ["gap", "lost", "generation", "duplicate", "bad", "reset", "nan"])
def test_pending_confirmation_does_not_cross_discontinuity(failure):
    detector = ZoneDetector()
    for i in range(140):
        value = detector.update(point(i, trace(i)))
        if value and value.wave:
            break
    assert value and value.wave and not value.detected
    if failure == "reset":
        detector.reset()
    for j in range(i + 1, i + 28):
        sample = point(j + (failure == "lost"), float("nan") if failure == "nan" else trace(j),
                       generation=2 if failure == "generation" else 1,
                       quality="stale" if failure == "bad" else "fresh",
                       ns=j * 100_000_000 + {"gap": 400_000_000, "duplicate": -100_000_000}.get(failure, 0))
        assert detector.update(sample) is None


@pytest.mark.parametrize("event", ["leak", "spike", "step", "movement", "stop", "burst", "wrong_rate"])
def test_negative_streams(event):
    detector = ZoneDetector()
    for i in range(220):
        x = 20 - .0005 * i
        ns = i * 100_000_000
        if event in ("movement", "stop"):
            if event == "movement" or i < 120:
                x += .04 * (-1) ** i
        if event in ("step", "spike"):
            x += .08 * (i >= 95) + .25 * (i == 120 or (event == "step" and i > 120))
        if event in ("burst", "wrong_rate"):
            x = trace(i, smooth=True)
            if event == "wrong_rate":
                ns //= 2
            elif i >= 120:
                ns = 12_000_000_000 + (i - 120) * 100_000
        value = detector.update(point(i, x, ns=ns))
        assert not value or not value.detected


def test_three_sample_pulse_must_not_confirm_after_return_to_baseline():
    detector = ZoneDetector()
    for i in range(200):
        value = detector.update(point(i, 20 + .10 * (i >= 95) + .15 * (120 <= i < 123)))
        assert not value or not value.detected


def test_noisy_background_to_flat_step_cannot_create_its_own_lead():
    detector = ZoneDetector()
    for i in range(200):
        level = 20 + .01 * (-1) ** (i + 1) if i < 120 else 20.16
        value = detector.update(point(i, level))
        assert not value or not value.detected
