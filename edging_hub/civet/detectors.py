"""Causal pressure detectors used by both the recorded and live paths."""

from collections import deque
from dataclasses import dataclass
from math import exp
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .stream import STALE_NS

SECOND = 1_000_000_000
Algorithm = Literal["fast", "peaks", "local"]
ALGORITHMS = ("fast", "peaks", "local")


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    baseline_kpa: float = Field(ge=-327.68, le=327.67)
    noise_kpa: float = Field(default=.02, ge=.01, le=10)
    threshold_kpa: float = Field(default=.60, gt=0, le=60)
    release_kpa: float = Field(default=.25, ge=0, le=60)
    hold_ms: int = Field(default=0, ge=0, le=2000)
    recovery_ms: int = Field(default=250, ge=0, le=5000)
    peak_height_kpa: float = Field(default=.20, gt=0, le=60)
    peak_reversal_kpa: float = Field(default=.08, gt=0, le=60)
    peak_tau_s: float = Field(default=2, gt=0, le=30)
    peak_sum_kpa: float = Field(default=.65, gt=0, le=100)
    local_rise_kpa: float = Field(default=.15, gt=0, le=60)
    local_speed_kpa_s: float = Field(default=.10, gt=0, le=60)
    local_hold_ms: int = Field(default=300, ge=100, le=2000)

    @model_validator(mode="after")
    def hysteresis(self):
        if self.release_kpa >= self.threshold_kpa:
            raise ValueError("Порог отпускания должен быть ниже порога входа".lower())
        return self


@dataclass(frozen=True)
class Decision:
    algorithm: Algorithm
    at_ns: int
    generation: int
    baseline_kpa: float
    score: float


class LocalEdgeDetector:
    """Confirm a fast, sustained rise over a short extrapolation of the local background."""

    def __init__(self, parameters: Parameters):
        self.parameters = parameters
        self.samples = deque()
        self.reset()

    def reset(self):
        self.samples.clear()
        self.key = None
        self.ready = False
        self._release()

    def phase_changed(self, phase):
        if phase in {"paused", "finished"}:
            self.reset()
        else:
            self._release()

    def _release(self):
        self.held_since = None
        self.held_baseline = None
        self.emitted = False

    def update(self, sample, *, phase, window):
        t = sample.received_ns
        key = (sample.generation, phase, window)
        if self.samples:
            elapsed = t - self.samples[-1].received_ns
            same_phase_new_window = self.key[1] == phase and self.key[2] != window
            if (self.key[0] != sample.generation or same_phase_new_window
                    or not 0 < elapsed < STALE_NS):
                self.reset()
        if sample.quality != "fresh":
            self.reset()
            return None
        if self.key != key:
            self._release()
        self.key = key
        self.samples.append(sample)
        while self.samples[0].received_ns <= t - 5_500_000_000:
            self.samples.popleft()
        older, newer, delayed, recent = [], [], [], []
        for item in self.samples:
            age = t - item.received_ns
            if age >= 3 * SECOND:
                older.append(item)
            elif age >= 500_000_000:
                newer.append(item)
                if SECOND <= age < 1_500_000_000:
                    delayed.append(item)
            else:
                recent.append(item)
        self.ready = (len(older)+len(newer) >= 44 and min(len(older),len(newer)) >= 20
                      and min(len(delayed),len(recent)) >= 3)
        if not self.ready:
            self._release()
            return None

        old_t, old_kpa = self._center(older)
        new_t, new_kpa = self._center(newer)
        short_t, short_kpa = self._center(recent)
        delay_t, delay_kpa = self._center(delayed)
        trend = (new_kpa-old_kpa) / (new_t-old_t)
        baseline = new_kpa + trend * (short_t-new_t)
        rise = short_kpa-baseline
        speed = ((short_kpa-delay_kpa)/(short_t-delay_t)-trend) * SECOND
        p = self.parameters
        release_rise = p.local_rise_kpa * (2/3)
        if self.held_since is None:
            if (rise >= p.local_rise_kpa and speed >= p.local_speed_kpa_s
                    and sample.pressure_kpa-baseline >= release_rise):
                self.held_since, self.held_baseline = t, baseline
            return None
        held_rise = short_kpa-self.held_baseline
        if min(held_rise, sample.pressure_kpa-self.held_baseline) < release_rise:
            self._release()
        elif not self.emitted and t-self.held_since >= p.local_hold_ms * 1_000_000:
            self.emitted = True
            return Decision("local", t, sample.generation, self.held_baseline, held_rise)
        return None

    @staticmethod
    def _center(samples):
        return median(row.received_ns for row in samples), median(row.pressure_kpa for row in samples)


class DetectorPair:
    def __init__(self, parameters: Parameters):
        self.parameters = parameters
        self.baseline = parameters.baseline_kpa
        self.local = LocalEdgeDetector(parameters)
        self.reset()

    def reset(self, *, clear_local=True):
        if clear_local:
            self.local.reset()
        self.key = None
        self.last = None
        self.high_since = None
        self.released_at = None
        self.fast_ready = True
        self.valley = self.crest = None
        self.score = 0.
        self.peak_ready = True

    def rebase(self, pressure_kpa):
        self.baseline = pressure_kpa
        self.reset()

    def phase_changed(self, phase):
        self.local.phase_changed(phase)

    def update(self, sample, *, phase, window):
        if sample.quality != "fresh":
            self.reset()
            return ()
        t = sample.received_ns
        key = (sample.generation, phase, window)
        if self.key != key or (self.last is not None and (t < self.last or t - self.last >= STALE_NS)):
            if self.key is not None and sample.generation != self.key[0]:
                self.baseline = self.parameters.baseline_kpa
            self.reset(clear_local=False)
        self.key = key
        dt = (t - self.last) / SECOND if self.last is not None else 0.
        self.last = t
        p = self.parameters
        signal = sample.pressure_kpa - self.baseline
        if signal < 0:
            # Follow slow leaks across phases without treating fast dips as a new baseline.
            self.baseline -= min(-signal, .04 * dt)
        elif phase in {"warmup", "play"} and signal <= max(.04, 3 * p.noise_kpa):
            self.baseline += (1 - exp(-dt / 12)) * signal
        signal = sample.pressure_kpa - self.baseline

        decisions = []
        if self._fast(t, signal):
            decisions.append(Decision("fast", t, sample.generation, self.baseline, signal))
        if self._peaks(dt, signal):
            decisions.append(Decision("peaks", t, sample.generation, self.baseline, self.score))
        local = self.local.update(sample, phase=phase, window=window)
        if local is not None:
            decisions.append(local)
        return tuple(decisions)

    def _fast(self, now, signal):
        p = self.parameters
        if signal < p.threshold_kpa:
            self.high_since = None
        if not self.fast_ready:
            if signal <= p.release_kpa:
                if self.released_at is None:
                    self.released_at = now
                if now - self.released_at >= p.recovery_ms * 1_000_000:
                    self.fast_ready = True
            else:
                self.released_at = None
            return False
        if signal < p.threshold_kpa:
            return False
        if self.high_since is None:
            self.high_since = now
        if now - self.high_since < p.hold_ms * 1_000_000:
            return False
        self.fast_ready = False
        self.released_at = None
        return True

    def _peaks(self, dt, signal):
        p = self.parameters
        self.score *= exp(-dt / p.peak_tau_s)
        if self.score < p.peak_sum_kpa * .5:
            self.peak_ready = True
        if self.valley is None or (self.crest == self.valley and signal < self.valley):
            self.valley = self.crest = signal
        elif signal > self.crest:
            self.crest = signal
        elif self.crest - signal >= p.peak_reversal_kpa:
            amplitude = self.crest - self.valley
            self.valley = self.crest = signal
            if amplitude >= p.peak_height_kpa:
                self.score += amplitude
                if self.peak_ready and self.score >= p.peak_sum_kpa:
                    self.peak_ready = False
                    return True
        return False
