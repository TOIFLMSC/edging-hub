"""Estimate a typical duration from independent, reproducible scheduler runs."""

from functools import lru_cache
from math import ceil, floor
from random import Random

from .presets import Preset
from .schedule import EVENTS
from .session import Session


def minimum_duration(preset):
    """Lower bound for a scheduled run when it is too long to sample."""
    confirm = Session.ESTIMATE_CONFIRM_SECONDS
    lead = preset.edge.countdown[0] + confirm + preset.edge.phase[0]
    opening = preset.warmup_seconds if preset.warmup_enabled else 0
    full_cooldown = sum(seconds for seconds, _ in Session.FULL_COOLDOWN)
    rest = {"edge": preset.edge.rest[0],
            "ruin": confirm + preset.ruin.rest[0] + Session.RUIN_RECOVERY_SECONDS,
            "full": confirm + preset.full.rest[0] + full_cooldown}
    bounds = []
    for final, weight in preset.final.model_dump().items():
        if not weight:
            continue
        intermediate = {
            kind: max(0, event.count[0] - int(final == kind))
            for kind in EVENTS if (event := getattr(preset, kind)).enabled and (final != "denial" or kind != "full")
        }
        leads = sum(intermediate.values()) + 1
        # Each granted Edge, including the one before Ruin or Full, starts an Edge gap.
        edge_chain = leads * lead + (leads - 1) * preset.edge.gap[0]
        work = leads * lead + sum(count * (preset.interval[0] + rest[kind])
                                  for kind, count in intermediate.items())
        chains = []
        for kind in ("ruin", "full"):
            same_final = final == kind
            count = intermediate.get(kind, 0) + int(same_final)
            if count:
                chains.append((count + int(not same_final)) * lead + (count - 1) * getattr(preset, kind).gap[0])
        finish = {"full": confirm + full_cooldown, "ruin": confirm + Session.RUIN_FINAL_REST_SECONDS}.get(final, 0)
        bounds.append(max(preset.duration[0] * 60 + lead, opening + max(edge_chain, work, *chains)) + finish)
    return min(bounds)


@lru_cache(maxsize=32)
def estimate_duration(config_json, max_bpm):
    preset = Preset.model_validate_json(config_json)
    samples = []
    for seed in range(24):
        elapsed = Session.duration_sample(preset, Random(seed), max_bpm)
        if elapsed is None:
            # Respect the calculation budget for exceptionally long presets.
            return minimum_duration(preset), None
        samples.append(elapsed)
    samples.sort()
    trim = len(samples) // 10
    return floor(samples[trim]), ceil(samples[-1 - trim])
