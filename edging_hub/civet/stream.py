import asyncio
import logging
from dataclasses import asdict, dataclass
from statistics import median
from time import perf_counter_ns

from .protocol import RESET_BASELINE, parse_pressure_kpa, reporting_command

log = logging.getLogger(__name__)
STALE_NS = 500_000_000
READY_SAMPLES = 5
READY_SPACING_NS = 75_000_000


@dataclass(frozen=True)
class Sample:
    received_ns: int
    local_seq: int
    generation: int
    pressure_kpa: float
    quality: str


class CivetStream:
    """Owns the current BLE link and emits ordered samples and connection events."""

    def __init__(self, transport, *, clock=perf_counter_ns, on_event=None):
        self.transport = transport
        self.clock = clock
        self.on_event = on_event
        self.state = "disconnected"
        self.devices = {}
        self.connection = None
        self.selected = None
        self.battery = None
        self.sample = None
        self.generation = 0
        self.gaps = 0
        self.malformed = 0
        self.other_notifications = 0
        self.error = None
        self.baseline_matches = None
        self._baseline = None
        self._initial_samples = []
        self._echo_ns = self._last_ready_callback = None
        self._last_ready_sample = None
        self._sequence = 0
        self._browser_previous = None
        self._token = None
        self._waiting_since = None
        self._subscribed = False
        self._reporting = False
        self._lock = asyncio.Lock()

    def _publish(self, kind, at, **fields):
        if self.on_event:
            self.on_event({"kind": kind, "received_ns": at, "generation": self.generation, **fields})

    def _set_state(self, state, at, *, force=False):
        if state != self.state or force:
            self.state = state
            self._publish("connection", at, state=state, error=self.error)

    async def scan(self):
        async with self._lock:
            active = self._token is not None
            self.error = None
            if not active:
                self._set_state("scanning", self.clock())
            try:
                found = await self.transport.scan()
            except Exception as exc:
                self.error = getattr(exc, "public_message", "Поиск Civet не удался")
                if not active:
                    self._set_state("error", self.clock(), force=True)
                return []
            self.devices = {device.id: device for device in found}
            if self._token is None:
                self._set_state("disconnected", self.clock())
            return found

    async def connect(self, device_id):
        async with self._lock:
            if device_id not in self.devices:
                raise ValueError("Выберите Civet из списка поиска")
            await self._close_locked()
            token = self._token = object()
            self.selected = self.devices[device_id]
            self.generation += 1
            self._set_state("connecting", self.clock())
            try:
                self.connection = await self.transport.connect(device_id, lambda: self._dropped(token))
                self._require_active(token)
                self._browser_previous = None
                await self.connection.subscribe(lambda payload, timing=None: self._receive(token, payload, timing))
                self._subscribed = True
                self._require_active(token)
                now = self.clock()
                self._waiting_since = now
                self._set_state("waiting", now)
                await self.connection.write(reporting_command(True))
                self._reporting = True
                self._require_active(token)
                self._publish("reporting_enabled", self.clock())
                try:
                    battery = await self.connection.battery()
                    if token is self._token:
                        self.battery = battery
                except Exception:
                    log.debug("Civet battery unavailable")
            except asyncio.CancelledError:
                await self._close_locked()
                raise
            except Exception as exc:
                await self._close_locked()
                self.error = getattr(exc, "public_message", "Не удалось подключить Civet или включить поток")
                self._set_state("error", self.clock(), force=True)

    def _require_active(self, token):
        if self._token is not token:
            raise ConnectionError("Civet disconnected during setup")

    def _gap(self, now, reason):
        self.gaps += 1
        last = self.sample.received_ns if self.sample else None
        self._publish("gap", now, reason=reason, last_valid_ns=last)

    def _dropped(self, token):
        if self._token is not token:
            return
        self._token = None
        now = self.clock()
        self._gap(now, "disconnect")
        self._reset_window()
        self._set_state("disconnected", now)

    async def close(self):
        async with self._lock:
            await self._close_locked()

    async def _close_locked(self):
        connection, self.connection = self.connection, None
        was_active = self._token is not None and self.state in {"waiting", "streaming", "stale"}
        self._token = None
        self._waiting_since = None
        self.error = None
        self.battery = None
        self._reset_window()
        now = self.clock()
        if was_active:
            self._gap(now, "closed")
        self.sample = None
        self._set_state("disconnected", now)
        if connection is not None:
            try:
                if self._reporting:
                    await connection.write(reporting_command(False))
            except Exception:
                log.debug("Civet reporting stop unavailable")
            try:
                if self._subscribed:
                    await connection.unsubscribe()
            except Exception:
                log.debug("Civet unsubscribe unavailable")
            try:
                await connection.close()
            except Exception:
                log.debug("Civet close unavailable")
        self._reporting = self._subscribed = False

    def _reset_window(self):
        self._initial_samples.clear()
        self._last_ready_sample = None
        self._last_ready_callback = None
        # A baseline change resets readiness but cannot extend a retained sample's lifetime.
        if self.sample is None:
            self._echo_ns = None
        self.baseline_matches = None

    def set_baseline(self, pressure_kpa, *, tolerance_kpa):
        self._baseline = (pressure_kpa, tolerance_kpa)
        self._reset_window()
        if self.state == "streaming":
            self._waiting_since = self.clock()
            self._set_state("waiting", self._waiting_since)

    def clear_baseline(self):
        if self._baseline is not None:
            self._baseline = None
            self.baseline_matches = None

    async def reset_baseline(self, *, confirmed, output_stopped, probe_disconnected, guard=None):
        if not (confirmed and output_stopped and probe_disconnected):
            raise ValueError("Сброс требует подтверждения, остановки привода и отсоединения насадки")
        async with self._lock:
            if guard is not None:
                guard()
            if self.connection is None or self._token is None:
                raise ConnectionError("Подключите Civet перед сбросом")
            await self.connection.write(RESET_BASELINE)
            now = self.clock()
            self._gap(now, "baseline_reset")
            self._baseline = None
            self.generation += 1
            self.sample = None
            self._waiting_since = now
            self._reset_window()
            self._set_state("waiting", now, force=True)

    def _stale(self, now):
        if self.state in {"waiting", "streaming"}:
            self._gap(now, "stale")
            self._reset_window()
            self._set_state("stale", now)

    def poll(self, now=None):
        if self.state not in {"waiting", "streaming"}:
            return
        now = self.clock() if now is None else now
        last = self._echo_ns or (self.sample.received_ns if self.sample else self._waiting_since)
        if last is not None and now - last >= STALE_NS:
            self._stale(now)

    def _receive(self, token, payload, timing=None):
        if self._token is not token or self.state not in {"waiting", "streaming", "stale"}:
            return
        now = self.clock()
        self.poll(now)
        pressure = parse_pressure_kpa(payload)
        if pressure is None:
            if payload[:1] == b"\xd0":
                self.malformed += 1
            else:
                self.other_notifications += 1
            return
        callback = None
        echo = None
        if timing is not None and "echo_ns" in timing:
            echo = timing.pop("echo_ns")
            callback = timing["callback_ms"]
            timing["age_bound_ms"] = round((now - echo) / 1e6, 3) if echo else None
            if self._browser_previous:
                seq, previous, _ = self._browser_previous
                if timing["seq"] != seq+1 or not 0 < callback - previous < 500:
                    self._stale(now)
            if not echo or not 0 <= now - echo < STALE_NS:
                self._stale(now)
                self._browser_previous = (timing["seq"], callback, now)
                self._publish("browser_backlog", now, browser=timing, pressure_kpa=pressure, echo_ns=echo)
                return
            self._echo_ns = echo
        if self.state == "stale":
            self.generation += 1
            self._waiting_since = now
            self._set_state("waiting", now)
        # WinRT may deliver several buffered values at once. Preserve them in the log,
        # but use separated arrivals to establish the cadence of a recovered link.
        if (len(self._initial_samples) < READY_SAMPLES
                and (self._last_ready_sample is None or now - self._last_ready_sample >= READY_SPACING_NS)
                and (callback is None or self._last_ready_callback is None or callback-self._last_ready_callback >= 75)):
            self._last_ready_sample = now
            self._last_ready_callback = callback
            self._initial_samples.append(pressure)
            if self.state == "waiting" and len(self._initial_samples) == READY_SAMPLES:
                if self._baseline is not None:
                    baseline, tolerance = self._baseline
                    self.baseline_matches = abs(median(self._initial_samples) - baseline) <= tolerance
                self._set_state("streaming", now)
        self._sequence += 1
        quality = "fresh" if self.state == "streaming" else "stabilizing"
        self.sample = Sample(now, self._sequence, self.generation, pressure, quality)
        # Interval differences are meaningful across clocks. Absolute offsets are not.
        if timing is not None:
            if self._browser_previous is not None:
                seq, callback, arrival = self._browser_previous
                timing.update(seq_delta=timing["seq"]-seq,
                              interval_ms=round(timing["callback_ms"]-callback, 3),
                              server_interval_ms=round((now-arrival)/1e6, 3))
            self._browser_previous = timing["seq"], timing["callback_ms"], now
        self._publish("pressure", now, local_seq=self._sequence, pressure_kpa=pressure, quality=quality,
                      **({"echo_ns": echo} if echo is not None else {}),
                      **({"browser": timing} if timing is not None else {}))

    def status(self):
        now = self.clock()
        self.poll(now)
        return {
            "state": self.state,
            "source": self.transport.source,
            "name": self.selected.name if self.selected else None,
            "sample": asdict(self.sample) if self.sample else None,
            "age_ms": (now - self.sample.received_ns) / 1_000_000 if self.sample else None,
            "generation": self.generation,
            "battery": self.battery,
            "malformed": self.malformed,
            "other_notifications": self.other_notifications,
            "error": self.error,
            "baseline_matches": self.baseline_matches,
        }
