from math import ceil
from random import Random

from .presets import Preset

EVENTS = ("edge", "ruin", "full")


def interval_at(bounds: tuple[int, int], elapsed: float, nominal: int, rng: Random) -> int:
    low, high = bounds
    remaining = max(0, nominal - elapsed)
    upper = min(high, low + max(1, ceil((high - low) * remaining / nominal)))
    return rng.randint(low, upper)


def key_probability(elapsed, nominal, opening, work_left):
    active = max(0, elapsed - opening)
    progress = min(1., active / max(1, nominal - opening))
    pressure = min(1., work_left / max(1, nominal - elapsed))
    # Retain a small chance at the first draw and room for a temporary event late in play.
    return .04 + .78 * progress**2 + .15 * pressure * (.1 + .9 * progress)


def draw_plan(preset: Preset, rng: Random):
    weights = preset.final.model_dump()
    final = rng.choices(list(weights), weights=list(weights.values()), k=1)[0]
    targets = {}
    for kind in EVENTS:
        event = getattr(preset, kind)
        if not event.enabled or (kind == "full" and final == "denial"):
            targets[kind] = 0
        else:
            low, high = event.count
            targets[kind] = rng.randint(max(low, int(final == kind)), high)
    return final, targets, rng.randint(*preset.duration) * 60
