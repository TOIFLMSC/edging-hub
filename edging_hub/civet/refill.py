"""Detect sustained low pressure and discard the pump interval."""
from collections import deque
from statistics import median

from .stream import STALE_NS

SECOND = 1_000_000_000
LOW_KPA = .45
RESTORED_KPA = .8
STABLE_SPAN_KPA = .20
LOW_TIME = 3 * SECOND
SETTLE_TIME = 2 * SECOND
SETTLE_TIMEOUT = 8 * SECOND
MONITORED = {"warmup", "play", "countdown", "edge_ready", "edge_hold",
             "ruin_active", "ruin_recovery", "full_active", "full_cooldown"}


class Refill:
    def __init__(self):
        self.state = None
        self.last = self.low_since = self.working_since = None
        self.working = False
        self.continue_owner = None
        self.pause_owner = None
        self.settle_since = None
        self.settle = deque(maxlen=128)

    def discontinuity(self):
        self.last = self.low_since = self.working_since = None
        self.working = False
        self.settle.clear()
        if self.state is not None:
            self.state = "pump"
            self.continue_owner = None

    def confirmed(self, owner):
        if self.state == "pump":
            self.state = "settling"
            self.continue_owner = owner
            self.settle_since = None
            self.settle.clear()

    def update(self, event, phase):
        now = event["received_ns"]
        if event["quality"] != "fresh":
            if self.last is not None:
                self.discontinuity()
            return False
        old = self.last
        if old is not None and (event["generation"] != old[0] or now - old[1] >= STALE_NS):
            self.discontinuity()
        pressure = event["pressure_kpa"]
        if self.last is not None and now - self.last[1] < SECOND / 40:
            # Batched notifications cannot add time, but their outliers still invalidate it.
            if self.state in {"settling", "ready"} and (pressure < RESTORED_KPA or any(
                    abs(pressure - value) > STABLE_SPAN_KPA for _, value in self.settle)):
                self.settle.clear()
                self.state = "settling"
            if pressure > LOW_KPA:
                self.low_since = None
            if pressure < RESTORED_KPA:
                self.working_since = None
            return False
        self.last = event["generation"], now
        if self.state in {"settling", "ready"}:
            if self.settle_since is None:
                self.settle_since = now
            if self.state == "settling" and now - self.settle_since >= SETTLE_TIMEOUT:
                self.state = "pump"
                self.continue_owner = None
                self.settle.clear()
                return False
            if pressure < RESTORED_KPA:
                self.settle.clear()
                self.state = "settling"
                return False
            self.settle.append((now, pressure))
            while len(self.settle) > 1 and self.settle[1][0] <= now - SETTLE_TIME:
                self.settle.popleft()
            values = [value for _, value in self.settle]
            self.state = ("ready" if now - self.settle[0][0] >= SETTLE_TIME
                          and max(values) - min(values) <= STABLE_SPAN_KPA else "settling")
            if self.state == "ready":
                self.settle_since = None
            return False
        if self.state is not None or phase not in MONITORED:
            self.low_since = self.working_since = None
            return False
        if pressure >= RESTORED_KPA:
            if self.working_since is None:
                self.working_since = now
            self.working |= now - self.working_since >= SECOND
        else:
            self.working_since = None
        if not self.working or pressure > LOW_KPA:
            self.low_since = None
            return False
        if self.low_since is None:
            self.low_since = now
        if now - self.low_since < LOW_TIME:
            return False
        self.state = "pump"
        return True

    def finish(self):
        baseline = median(value for _, value in self.settle)
        self.state = self.low_since = self.working_since = None
        self.continue_owner = self.pause_owner = self.settle_since = None
        self.working = True
        self.settle.clear()
        return baseline
