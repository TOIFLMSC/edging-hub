"""Bounded, in-memory aggregates. Collection is opt-in per isolated diagnostic context."""
from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from math import ceil, isfinite


# Never accept labels from Telegram responses or the client.
OPERATIONS = frozenset("""
    dialog dialogs get_peer_dialogs get_dialogs peer_dialogs dialog_info boundary
    attachment get_messages get_history history messages iter_messages resolve resolve_peer
    get_entity download download_media download_file metadata file
    cache cache_hit cache_miss prefetch prepare queue ready next replay scan plan
    shown mark_read read read_ack read_history topic topics get_forum_topics
    flood flood_wait cooldown rpc server sync telegram
""".split())
OUTCOMES = frozenset("""
    ok hit miss start complete cached new merged coalesced expired error invalid
    unavailable denied rejected deferred skipped cancelled pending retry waiting
    limit limited rate_limited flood flood_wait cooldown local_wait remote_wait
    local_flood remote_flood timeout network empty failure blocked allowed
""".split())
_current = ContextVar('diagnostic_meter', default=None)


class Meter:
    def __init__(self):
        self.counts = Counter()
        self.timings = {}
        self.values = {}

    @contextmanager
    def bind(self):
        """Bind around the diagnostic ASGI request and creation of its prefetch tasks."""
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)

    def snapshot(self):
        result = {}
        for key, count in self.counts.items():
            samples = sorted(self.timings[key])
            result[key] = dict(count=count, samples=len(samples),
                               p50_ms=samples[ceil(len(samples) * .5) - 1],
                               p95_ms=samples[ceil(len(samples) * .95) - 1],
                               max_ms=samples[-1], last_value=self.values[key])
        return result


def snapshot():
    meter = _current.get()
    return meter.snapshot() if meter else {}


def diagnostic_metric(component: str, operation: str, outcome: str,
                      elapsed_ms: float = 0, value: float = 0):
    meter = _current.get()
    if meter is None:
        return
    if (component not in ('telegram', 'media', 'cache', 'rpc', 'queue', 'prefetch')
            or operation not in OPERATIONS or outcome not in OUTCOMES):
        return
    if not all(type(x) in (int, float) and 0 <= x <= 2**40 and isfinite(x) for x in (elapsed_ms, value)):
        return
    key = f'{component}.{operation}.{outcome}'
    if key not in meter.counts and len(meter.counts) >= 128:
        return
    meter.counts[key] += 1
    if key not in meter.timings:
        meter.timings[key] = deque(maxlen=256)
    meter.timings[key].append(round(elapsed_ms, 2))
    meter.values[key] = round(value, 2)
