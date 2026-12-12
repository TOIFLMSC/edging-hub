"""Causal pressure detectors used by both the recorded and live paths."""

from dataclasses import dataclass
from math import exp
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .stream import STALE_NS

SECOND = 1_000_000_000
ALGORITHMS = ("fast", "peaks")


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

    @model_validator(mode="after")
    def hysteresis(self):
        if self.release_kpa >= self.threshold_kpa:
            raise ValueError("Порог отпускания должен быть ниже порога входа".lower())
        return self


@dataclass(frozen=True)
class Decision:
    algorithm: Literal["fast", "peaks"]
    at_ns: int
    generation: int
    baseline_kpa: float
    score: float


class DetectorPair:
    def __init__(self, parameters: Parameters):
        self.parameters = parameters
        self.baseline = parameters.baseline_kpa
        self.reset()

    def reset(self):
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

    def update(self, sample, *, phase, window):
        if sample.quality != "fresh":
            self.reset()
            return ()
        t = sample.received_ns
        key = (sample.generation, phase, window)
        if self.key != key or (self.last is not None and (t < self.last or t - self.last >= STALE_NS)):
            if self.key is not None and sample.generation != self.key[0]:
                self.baseline = self.parameters.baseline_kpa
            self.reset()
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
