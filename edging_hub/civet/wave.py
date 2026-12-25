"""Experimental pressure features for shadow replay only. Never dispatch game actions."""

from collections import deque
from dataclasses import dataclass
from math import isfinite, sqrt
from statistics import median

from .stream import STALE_NS, Sample

_SECOND = 1_000_000_000


@dataclass(frozen=True, slots=True)
class Wave:
    at_ns: int
    baseline: float
    rise: float
    approach: float
    spread: float
    detected: bool


class WaveDetector:
    """One result per eligible sample, not one event per threshold crossing.

    The caller must reset on pauses, gaps and refills, and use only the first
    matching sample per eligible window. A mark is never a detector input.
    """

    # The sensor reports hundredths of kPa. Half-steps account for even medians.
    rise_kpa = .19
    approach_kpa = .03
    max_spread_kpa = .08
    release_kpa = .15
    step_kpa = .16

    def __init__(self):
        self.history: deque[Sample] = deque(maxlen=150)
        self.reset()

    def reset(self):
        self.history.clear()
        self.start = None
        self.step_at = None
        self.step_reference = None
        self.high_since = None

    def update(self, sample: Sample) -> Wave | None:
        t = sample.received_ns
        if sample.quality != "fresh" or not isfinite(sample.pressure_kpa):
            self.reset()
            return None
        if self.history:
            last = self.history[-1]
            if (sample.generation != last.generation or sample.local_seq != last.local_seq + 1
                    or not 0 < t - last.received_ns < STALE_NS):
                self.reset()
        if len(self.history) >= 4:
            # A large single-sample step can imitate a sustained wave. Check
            # against several preceding samples as well as the immediate one.
            prior = median(self.history[-i].pressure_kpa for i in range(1, 5))
            reference = max(prior, self.history[-1].pressure_kpa)
            if (self.step_reference is not None
                    and round(sample.pressure_kpa - self.step_reference, 3) >= self.step_kpa):
                self.step_at = t
            self.step_reference = (
                reference if round(sample.pressure_kpa - reference, 3) >= self.step_kpa else None
            )
        if self.start is None:
            self.start = t
        self.history.append(sample)
        while self.history[0].received_ns <= t - 9 * _SECOND:
            self.history.popleft()
        if t - self.start < 9 * _SECOND or self.history[0].received_ns > t - 8_500_000_000:
            return None

        background, approach, fast = [], [], []
        for point in self.history:
            age = t - point.received_ns
            if age < _SECOND // 2:
                fast.append(point)
            elif age >= _SECOND:
                background.append(point.pressure_kpa)
                if age < 3 * _SECOND:
                    approach.append(point.pressure_kpa)
        if len(background) < 64 or len(approach) < 16 or len(fast) < 4:
            return None
        baseline = median(background)
        mean = sum(background) / len(background)
        spread = sqrt(sum((x - mean) ** 2 for x in background) / len(background))
        rise = round(median(p.pressure_kpa for p in fast) - baseline, 3)
        lead = round(median(approach) - baseline, 3)
        elevated = [p.received_ns for p in fast if round(p.pressure_kpa - baseline, 3) >= self.release_kpa]
        sustained = len(elevated) >= 2 and elevated[-1] - elevated[0] >= 100_000_000
        # A long step must not create its own "approach" when it rolls
        # into the older window. Admit only the start of an excursion.
        if rise < self.release_kpa:
            self.high_since = None
        elif rise >= self.rise_kpa and self.high_since is None:
            self.high_since = t
        onset = self.high_since is not None and t - self.high_since <= _SECOND // 2
        clean = self.step_at is None or t - self.step_at >= 4 * _SECOND
        detected = (rise >= self.rise_kpa and lead >= self.approach_kpa
                    and spread < self.max_spread_kpa and sustained and clean
                    and self.step_reference is None and onset)
        return Wave(t, baseline, rise, lead, spread, detected)
