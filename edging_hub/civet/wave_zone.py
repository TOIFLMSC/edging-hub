"""Parallel Wave v2 and v2.1 observers for the nominal 10 Hz Civet stream.

Feed the continuous stream, including samples before the eligible window.
Reset explicitly on pause, refill or recording discontinuity. No manual
marks, actions, BPM or game phase enter the algorithm. Consumers score the
first detection per window; consecutive detections are not separate events.
"""

from dataclasses import dataclass
from itertools import accumulate

from .stream import Sample
from .wave import WaveDetector


@dataclass(frozen=True, slots=True)
class Zone:
    at_ns: int
    prominence: float
    lead: float
    approach: float
    roughness: float
    background_roughness: float
    wave: bool
    smooth: bool
    detected: bool


def _roughness(values: list[float], start: int, count: int) -> float:
    # Mean absolute second difference. A linear leak cancels out.
    return sum(abs(values[i] - 2 * values[i + 1] + values[i + 2])
               for i in range(start, start + count)) / count


class ZoneDetector:
    """Evaluate two pressure shapes. Never connected to game commands."""

    def __init__(self):
        self._wave = WaveDetector()
        self._candidate_ns: int | None = None
        self._hold_start: int | None = None
        self._hold_last: int | None = None
        self.trace = {}

    def reset(self):
        self._wave.reset()
        self._candidate_ns = self._hold_start = self._hold_last = None
        self.trace = {}

    def update(self, sample: Sample) -> Zone | None:
        self.trace = {"status": "warmup", "v2": False, "v21": False}
        zone = self._evaluate(sample)
        # v2.1 preserves every v2 decision. Its additional path does not
        # require approach, but requires stricter smoothing for 400 ms.
        if (zone is None or zone.prominence < .09 or zone.background_roughness < .03
                or zone.roughness > .40 * zone.background_roughness):
            self._hold_last = self._hold_start = None
        else:
            if self._hold_last is None or not 50_000_000 <= zone.at_ns - self._hold_last <= 250_000_000:
                self._hold_start = zone.at_ns
            self._hold_last = zone.at_ns
        if zone is not None:
            held = zone.at_ns - self._hold_start if self._hold_start is not None else 0
            self.trace.update(v2=zone.detected, v21=zone.detected or held >= 400_000_000,
                              held_ms=held / 1e6, holding=self._hold_start is not None)
        return zone

    def _evaluate(self, sample):
        prev = self._candidate_ns
        self._candidate_ns = None
        wave = self._wave.update(sample)
        history = self._wave.history
        t = sample.received_ns
        # Reuse v1's continuity checks. Reject mismatched sampling rates,
        # stale windows and packet bursts instead of treating them as motion.
        if wave is None:
            if sample.quality != "fresh":
                self.trace["status"] = "stabilizing"
            elif self._wave.start is not None and t - self._wave.start >= 9_000_000_000:
                self.trace["status"] = "insufficient_samples"
            return None
        if (len(history) < 87
                or t - history[-87].received_ns < 8_000_000_000
                or not 250_000_000 <= t - history[-5].received_ns <= 650_000_000):
            self.trace["status"] = "cadence"
            return None
        x = [p.pressure_kpa for p in reversed(history)]
        if any(round(x[i] - x[i + 1], 3) >= self._wave.step_kpa
               or round(x[i] - x[i + 2], 3) >= .20 for i in range(40)):
            self.trace["status"] = "step"
            return None

        # x[0] is the current sample. Compare the last half second with
        # the highest 1.5 s mean before the recent rise, not the global level.
        sums = list(accumulate(x, initial=0.0))
        ceiling = max(sums[i + 15] - sums[i] for i in range(13, 73)) / 15
        prominence = round(sums[5] / 5 - ceiling, 7)
        lead = round((sums[25] - sums[10]) / 15 - (sums[80] - sums[25]) / 55, 7)
        recent = round(_roughness(x, 0, 8), 7)
        background = round(_roughness(x, 12, 45), 7)

        # A prominent wave or a strong prior trend must corroborate v1.
        # For smaller rises require a pronounced decrease in jitter.
        # Reject a flat shelf and a pulse that has already returned to baseline.
        growth = round((sums[5] - sums[20] + sums[15]) / 5, 7)
        residual = round(x[0] - ceiling, 7)
        if growth < .05 or residual < .04:
            self.trace.update(status="flat" if growth < .05 else "returned", growth=growth,
                              residual=residual, prominence=prominence)
            return None
        strong = wave.detected and (prominence >= .18 or lead >= .09)
        smooth = (prominence >= .09 and wave.approach >= .025 and background >= .03
                  and recent <= .60 * background)
        if strong or smooth:
            self._candidate_ns = t
        confirmed = (self._candidate_ns is not None and prev is not None
                     and 50_000_000 <= t - prev <= 250_000_000)
        blockers = [key for key, failed in (
            ("prominence", prominence < .09), ("approach", wave.approach < .025),
            ("background", background < .03), ("roughness", recent > .60 * background)
        ) if failed]
        self.trace.update(
            status="confirmed" if confirmed else "pending" if strong or smooth else "rejected",
            rise=wave.rise, lead=lead, approach=wave.approach, prominence=prominence,
            roughness=recent, background_roughness=background, smooth_blockers=blockers,
            strong_blockers=[key for key, failed in (
                ("v1", not wave.detected), ("prominence_or_lead", prominence < .18 and lead < .09)
            ) if failed],
            hold_blockers=[k for k in blockers if k not in ("approach", "roughness")]
            + (["roughness"] if recent > .40 * background else []),
        )
        return Zone(t, prominence, lead, wave.approach, recent, background, strong, smooth, confirmed)
