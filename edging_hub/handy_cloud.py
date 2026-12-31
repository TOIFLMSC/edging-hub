"""Opt-in Handy Cloud bench controller. All motor requests are serialized here."""

import asyncio
from bisect import bisect_left, bisect_right
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
import sys
if sys.platform != 'emscripten':
    from http.client import HTTPException, HTTPSConnection
else:
    HTTPException, HTTPSConnection = OSError, None
import json
import logging
from math import floor, isfinite
from secrets import randbelow, token_urlsafe
from threading import Lock
from time import perf_counter

from pydantic import BaseModel, SecretStr, field_validator

from .handy import StrokeRange


MAX_POSITION = 100
MAX_UNCALIBRATED_BPM = 60
FULL_STROKE_WIDTH = 40
HANDY_2_MODELS = frozenset({'H02_pro', 'H02', 'H02_1', 'H02_std', 'H02P'})
HANDY_PRO_MODELS = frozenset({'H02_pro'})
PRO_STOCK_SPEED_MM_S = 450
MAX_HSP_POINTS = 100
HORIZON = 1.80
LEASE = 2.0
WRITE_INTERVAL = .36
FRAME_AGE = .30
POINT_INTERVAL = .050
MAX_SPEED = 250  # Percent per second, covers a full stroke with dwell at 60 BPM.
CLOUD_DEVICE_TIMEOUT = 5.0  # Documented default for device acknowledgements.
CLOUD_CLOCK_MAX_RTT = .75
RECOVERY_WINDOW = 20.0
CLOCK_RESTART_WINDOW = 3.
RECOVERY_DELAYS = (.0, .75, 1.5)
REPLACEMENT_LEAD = .12
START_LEAD = 1.28
PRO_START_CHECK_LEAD = .65
ACK_MIN_LEAD = .16
ACK_FRAME_MARGIN = .14  # Up to 80 ms to publish the frame plus time to schedule audio.
MAX_BROWSER_DELAY_MS = 1000
DEFAULT_BROWSER_DELAY_MS = 500
WORKER_FAILED = 'Ошибка контроллера Handy. Перезапустите Edging Hub'
FRAME_EXPIRED = 'Handy потерял актуальную шкалу метронома. Подключите устройство заново'
MAX_CLOCK_MS = 2**53 - 1
log = logging.getLogger(__name__)
profile_source = ContextVar('profile_source', default='setup')


class HandyCloudError(Exception):
    def __init__(self, message, *, outcome='rejected'):
        super().__init__(message)
        self.outcome = outcome


class HandyCloudUnavailable(HandyCloudError):
    pass


class HandyCloudUnconfirmed(HandyCloudUnavailable):
    pass


class HandyCloudTransportError(HandyCloudUnconfirmed):
    """No HTTP response. Only a safe, repeatable read may be retried."""


@dataclass(frozen=True)
class StrokeEnvelope:
    # Each pair is (validated BPM, full-cycle reach in mm), slowest first.
    limits: tuple[tuple[int, float], ...]

    @property
    def max_bpm(self):
        return self.limits[-1][0]

    def width_mm(self, period):
        if period < 60 / self.max_bpm - .000002:
            raise HandyCloudError('Такт короче проверенного предела Handy')
        for (slow, wide), (fast, narrow) in zip(self.limits, self.limits[1:]):
            if period >= 60 / fast:
                fraction = min(1., (period - 60 / fast) / (60 / slow - 60 / fast))
                return narrow + (wide - narrow) * fraction
        return self.limits[-1][1]


# Handy 1, FW 4.4.0. Verified commanded widths on the loaded 104 mm bench rail.
# See docs/research/handy-speed-loaded.md for the physical travel by tempo.
HANDY_1_ENVELOPE = StrokeEnvelope((
    (94, 104.), (118, 83.2), (157, 62.4), (230, 41.6), (360, 26.), (380, 20.8),
))
# Handy 2 Pro, FW 4.3.0, factory speed. See docs/research/handy-2-pro.md.
HANDY_PRO_ENVELOPE = StrokeEnvelope((
    (115, 114.326), (126, 91.4608), (175, 68.5956), (260, 45.7304), (360, 28.5815),
    (430, 22.8652), (450, 22.8652),
))
HANDY_ENVELOPES = {'H01': HANDY_1_ENVELOPE, **dict.fromkeys(HANDY_PRO_MODELS, HANDY_PRO_ENVELOPE)}


class CloudCredentials(BaseModel):
    connection_key: SecretStr
    api_key: SecretStr

    @field_validator('connection_key', 'api_key')
    @classmethod
    def valid_header(cls, value):
        secret = value.get_secret_value().strip()
        if not 1 <= len(secret) <= 4096 or any(not 32 < ord(c) < 127 for c in secret.removeprefix('Bearer ')):
            raise ValueError('Проверьте ключ Handy')
        return SecretStr(secret)


class CloudAPI:
    def __init__(self, credentials):
        self.headers = {'X-Connection-Key': credentials.connection_key.get_secret_value()}
        access = credentials.api_key.get_secret_value()
        self.headers['Authorization' if access.startswith('Bearer ') else 'X-Api-Key'] = access
        self.add_connection = None
        self.add_lock = Lock()
        self.last_add_at = 0.
        self.profile_connection = None
        self.profile_lock = Lock()
        self.last_profile_at = 0.

    async def request(self, method, path, body=None):
        return await asyncio.to_thread(self._request, method, path, body)

    def _request(self, method, path, body):
        # Reuse TLS, never the measurement. A cancelled to_thread GET can still be
        # draining its socket. Never queue another check or Stop behind that read.
        if method == 'GET' and path == '/settings/slider' and self.profile_lock.acquire(blocking=False):
            try:
                if self.profile_connection is None:
                    self.profile_connection = HTTPSConnection('www.handyfeeling.com', timeout=1.)
                if perf_counter() - self.last_profile_at >= HORIZON:
                    self.profile_connection.close()
                return self._exchange(self.profile_connection, method, path, body, keep_alive=True)
            finally:
                self.last_profile_at = perf_counter()
                self.profile_lock.release()
        if method == 'PUT' and path == '/hsp/add':
            # Keep the frequent appends warm without blocking Stop or readback behind this socket.
            with self.add_lock:
                if self.add_connection is None:
                    self.add_connection = HTTPSConnection('www.handyfeeling.com', timeout=1.)
                if perf_counter() - self.last_add_at >= HORIZON:
                    self.add_connection.close()
                try:
                    return self._exchange(self.add_connection, method, path, body, keep_alive=True)
                finally:
                    self.last_add_at = perf_counter()
        if path == '/hstp/clocksync?s=true':
            timeout = 4.5
        elif path in {'/servertime', '/slider/state', '/slider/stroke', '/hsp/setup'}:
            timeout = 2.
        else:
            timeout = 1.
        conn = HTTPSConnection('www.handyfeeling.com', timeout=timeout)
        return self._exchange(conn, method, path, body)

    def _exchange(self, conn, method, path, body, *, keep_alive=False):
        headers = self.headers | {'Content-Type': 'application/json'}
        request_body = None if body is None else json.dumps(body)
        started = perf_counter()
        phase = 'connect'
        reusable = False
        try:
            # Capture the request midpoint after DNS, TCP and TLS.
            if not keep_alive or conn.sock is None:
                conn.connect()
            sent = perf_counter()
            phase = 'request'
            conn.request(method, '/api/handy-rest/v3' + path, request_body, headers=headers)
            phase = 'response'
            response = conn.getresponse()
            if response.status == 429:
                quota = {key: response.getheader('X-RateLimit-' + key)
                         for key in ('Limit', 'Remaining', 'Reset')}
                log.warning('Handy Cloud %s %s HTTP 429: limit=%s remaining=%s reset=%s',
                            method, path, *(state_number(quota, key) for key in quota))
                raise HandyCloudError('Handy Cloud ограничил частоту запросов')
            if response.status in {401, 403}:
                raise HandyCloudError('Handy Cloud отклонил ключ или права доступа')
            if response.status in {502, 503, 504}:
                raise HandyCloudUnconfirmed(f'Handy Cloud временно недоступен (HTTP {response.status})')
            if response.status != 200:
                raise HandyCloudError(f'Handy Cloud вернул HTTP {response.status}')
            phase = 'body'
            contents = response.read(65536)
            phase = 'json'
            payload = json.loads(contents)
            reusable = keep_alive and len(contents) < 65536
            received = perf_counter()
        except (OSError, HTTPException, ValueError) as exc:
            log.warning('Handy Cloud %s %s: phase=%s error=%s elapsed_ms=%.0f request_bytes=%d',
                        method, path, phase, type(exc).__name__, 1000 * (perf_counter() - started),
                        len(request_body or ''))
            error_type = HandyCloudUnavailable if phase == 'connect' else HandyCloudUnconfirmed
            raise error_type('Нет подтверждения от Handy Cloud') from exc
        finally:
            if not reusable:
                conn.close()
        return self.decode(path, payload, sent, received)

    @staticmethod
    def decode(path, payload, sent, received):
        if not isinstance(payload, dict):
            raise HandyCloudError('Устройство не подтвердило запрос Handy Cloud', outcome='invalid')
        error = payload.get('error')
        code = state_number(error, 'code') if isinstance(error, dict) else None
        if code == 1002:
            log.warning('Handy Cloud %s: device timeout elapsed_ms=%.0f', path, 1000 * (received - sent))
            raise HandyCloudUnconfirmed('Устройство не подтвердило запрос Handy Cloud', outcome='device_timeout')
        if code == 1001 or payload.get('connected') is False and path != '/connected':
            raise HandyCloudUnavailable('Handy сейчас не подключён к облаку', outcome='device_offline')
        if error:
            raise HandyCloudError('Устройство не подтвердило запрос Handy Cloud')
        result = payload if path == '/servertime' else payload.get('result')
        if not isinstance(result, dict):
            raise HandyCloudError('Неожиданный ответ Handy Cloud', outcome='invalid')
        if path == '/servertime':
            return result | {'exchange': (sent, received)}
        return result


@dataclass
class ClockGuard:
    context: tuple
    token: str = field(default_factory=lambda: token_urlsafe(12))
    visible_until: float = 0.
    last_frame: float | None = None
    steady_since: float | None = None

    def observe(self, at):
        if self.last_frame is None or not 0 < at - self.last_frame <= .10:
            self.steady_since = at
        self.last_frame = at

    def ready(self, now):
        return (now < self.visible_until and self.steady_since is not None
                and now - self.last_frame <= .10 and self.last_frame - self.steady_since >= .15)


@dataclass
class Recovery:
    deadline: float
    retry_at: float
    attempts: int = 0
    can_start: bool = False
    restored: bool = False
    guard: ClockGuard | None = None
    started_at: float | None = None
    stop_checked: bool = False


@dataclass(frozen=True)
class CycleSplice:
    left: float
    right: float
    points: tuple[tuple[float, float], ...]


@dataclass
class Stream:
    generation: int
    id: int
    epoch: float
    cloud_offset: float
    points: list[tuple[float, float]] = field(default_factory=list)
    visual_points: list[tuple[float, float]] = field(default_factory=list)
    tail: int = -1
    stroke: StrokeRange | None = None
    requested_stroke: StrokeRange | None = None
    splice: CycleSplice | None = None
    frame: dict | None = None
    rtt: float = 0.
    profile_rtt: float = 0.
    profile_checked_at: float | None = None
    initial: float | None = None
    start_at: float | None = None
    move_from: float | None = None
    paused: bool = False


@dataclass(frozen=True)
class NativeStroke:
    lower: float
    upper: float
    length_mm: float | None = None
    origin_mm: float | None = None

    def validate(self, stroke):
        if stroke.lower < self.lower - .001 or stroke.upper > self.upper + .001:
            raise HandyCloudError(f'Аппаратный ход Handy {self.lower:g}–{self.upper:g}%. '
                                  'Выберите диапазон внутри него или измените границы на устройстве.')

    def from_relative(self, position):
        return self.lower + (self.upper - self.lower) * min(1., max(0., position))

    def to_point(self, position):
        return min(100, max(0, round(100 * (position - self.lower) / (self.upper - self.lower))))

    def travel_percent(self, length_mm):
        return (self.upper - self.lower) * length_mm / self.length_mm


def state_number(state, key):
    value = state.get(key)
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 10 and value.isascii() and value.isdecimal():
        return int(value)
    return None


def valid_clock_ms(value, minimum=0, maximum=MAX_CLOCK_MS):
    return type(value) in (int, float) and minimum <= value <= maximum


def log_hsp_state(operation, stream, state):
    log.warning('Handy HSP %s: expected stream=%d, response stream=%s, play_state=%s, points=%s, '
                'current_time=%s, last_point_time=%s, tail=%s', operation, stream.id,
                *(state_number(state, k) for k in ('stream_id', 'play_state', 'points',
                                                   'current_time', 'last_point_time', 'tail_point_stream_index')))


def stopped_stream(state):
    return state_number(state, 'play_state') in {0, 2} and state_number(state, 'points') == 0


def active_stream(state, stream):
    return (state_number(state, 'stream_id') == stream.id and state_number(state, 'play_state') == 1
            and state_number(state, 'tail_point_stream_index') == stream.tail)


def position_at(points, at):
    for (start, low), (end, high) in zip(points, points[1:]):
        if at <= end:
            return low + (high - low) * max(0., (at - start) / (end - start))
    return points[-1][1]


def trajectory_vertices(points):
    """Drop interior samples on a straight segment before sending HSP points."""
    vertices = []
    for point in points:
        if len(vertices) >= 2:
            start, middle = vertices[-2:]
            if abs(position_at((start, point), middle[0]) - middle[1]) < .0001:
                vertices[-1] = point
                continue
        vertices.append(point)
    return vertices


def beat_slots(frame, start, end):
    ticks = frame['ticks']
    return [(left[1], right[1], left[2]) for left, right in zip(ticks, ticks[1:])
            if left[1] < end and right[1] > start]


def half_stroke_times(left, right):
    half = (right - left) / 2
    # Hold each target briefly so the motor can reach it before the reversal.
    travel = half - min(.16, .18 * half)
    return half, travel


def stroke_progress(at, left, right):
    half, travel = half_stroke_times(left, right)
    elapsed = at - left
    if elapsed < half:
        return min(1., elapsed / travel)
    return max(0., 1 - (elapsed - half) / travel)


def plan_cycle_splice(frame, stroke, start, position, *, reach, speed, previous=None):
    """Rebuild the open half-stroke from the last point already committed to Handy."""
    slot = next(((left, right) for left, right, hit in beat_slots(frame, start, start) if hit), None)
    if slot is None:
        return None
    left, right = slot
    if previous and (left, right) == (previous.left, previous.right):
        return previous
    lower, width = stroke.lower, stroke.upper - stroke.lower
    if reach is not None:
        width = min(width, reach(right - left))
    half, travel = half_stroke_times(left, right)
    middle = left + half
    top, rising_until, falling_until = lower + width, left + travel, middle + travel
    points = [(start, position)]
    descending = previous and previous.left == left and start >= previous.points[-2][0]
    if position <= top and start < middle and not descending:
        # Use the upper dwell if the new target cannot be reached before it starts.
        earliest_peak = start + (top - position) / speed
        peak_at = min(middle, max(rising_until, earliest_peak))
        peak = min(top, position + speed * (peak_at - start))
        if peak_at > start:
            points.append((peak_at, peak))
        if peak_at < middle:
            points.append((middle, peak))
    # Above the new upper target, start one continuous descent without stopping at that target.
    points.append((falling_until if start < falling_until else right, lower))
    return CycleSplice(left, right, tuple(points))


def trajectory(frame, stroke, start, end, position, *, hold_until=None, reach=None, speed=MAX_SPEED,
               splice=None):
    """Sample a bounded segment, keeping beat boundaries and reversal points."""
    width = stroke.upper - stroke.lower
    slots = [(left, right, width if reach is None else min(width, reach(right - left)))
             for left, right, hit in beat_slots(frame, start, end) if hit]
    events = {start, end}
    if splice:
        events.update(at for at, _ in splice.points if start < at < end)
    events.update(start + i * POINT_INTERVAL for i in range(1, 1 + int((end - start) / POINT_INTERVAL)))
    if hold_until is not None and start < hold_until < end:
        events.add(hold_until)
    for left, right, _ in slots:
        half, travel = half_stroke_times(left, right)
        events.update(t for t in (left, left + travel, left + half, left + half + travel, right)
                      if start < t < end)
    last = start
    points = [(start, position)]
    for at in sorted(t for t in events if start < t <= end):
        if hold_until is not None and at <= hold_until:
            points.append((at, position))
            last = at
            continue
        if splice and at < splice.right:
            target = position_at(splice.points, at)
        else:
            excursion = next((slot_width * stroke_progress(at, left, right)
                              for left, right, slot_width in slots if left <= at < right), 0.)
            target = stroke.lower + excursion
        # Approach the actual target directly, including when starting outside the range.
        rate = speed if stroke.lower <= position <= stroke.upper else MAX_SPEED
        delta = rate * (at - last)
        position = max(position - delta, min(position + delta, target))
        points.append((at, position))
        last = at
    return points


class CloudHandy:
    def __init__(self, *, client_factory=CloudAPI, clock=perf_counter):
        self.client_factory, self.clock = client_factory, clock
        self.opened_at = self.clock()
        self.client = None
        self.native_stroke = None
        self.fault_reason = None
        self.stroke = StrokeRange(lower=20, upper=40)
        self.armed = self.configuring = self.stopping = self.verifying = self.unconfirmed = False
        self.auto_reconnect = False
        self.recovery = None
        self.device_version = None
        self.device_id = self.user_max_bpm = None
        self.mark_motion = None
        self.pro_slider = None
        self.message = 'Подключите Handy Cloud в настройках'
        self.frame = self.stream = None
        self.envelope = None
        self.heartbeat_received = False
        self.ack_lead = ACK_FRAME_MARGIN + DEFAULT_BROWSER_DELAY_MS / 1000
        self.connection_id = None
        self.generation = 0
        self.lease_until = self.next_write = 0.
        self.verify_at = None
        self.append_readback = None
        self.profile_read = None
        self.lock_hardware = False
        self.check_clock_context = None
        self.diagnostic = None
        self.closed = asyncio.Event()

    def report(self, operation, outcome, started=None, value=0):
        if self.diagnostic is not None:
            elapsed = 0 if started is None else round((self.clock() - started) * 1000)
            self.diagnostic(operation, outcome, max(0, elapsed), value)

    def buffer_left(self):
        if not getattr(self.stream, 'points', None):
            return 0.
        return max(0., self.stream.points[-1][0] - self.clock())

    def hardware_profile(self):
        if self.device_version and self.device_version[1] in HANDY_PRO_MODELS:
            if self.pro_slider is None or type(self.pro_slider[0]) is not bool:
                return None
        native = self.native_stroke
        if native is None:
            return None
        return dict(bounds=[native.lower, native.upper, native.length_mm, native.origin_mm],
                    drive=list(self.pro_slider) if self.pro_slider is not None else None)

    @property
    def available(self):
        return (self.client is not None and self.connection_id is not None
                and not (self.configuring or self.stopping or self.verifying
                         or self.faulted or self.unconfirmed or self.closed.is_set()))

    @property
    def faulted(self):
        return self.fault_reason is not None

    @property
    def recovering(self):
        return self.recovery is not None and not self.recovery.restored

    @property
    def clock_guard(self):
        return self.recovery.guard if self.recovering else None

    @property
    def clock_challenge(self):
        return self.clock_guard.token if self.clock_guard else None

    def clock_ack(self, token, *, visible):
        guard = self.clock_guard
        if guard and guard.token == token:
            if visible:
                guard.visible_until = self.clock() + .75
            else:
                self.cancel_clock_restart()

    def cancel_clock_restart(self):
        if self.clock_guard:
            self._record_fault(FRAME_EXPIRED)

    @property
    def can_reconnect(self):
        needs_check = self.connection_id is None or self.faulted or self.unconfirmed
        return self.client is not None and needs_check and not self.closed.is_set()

    @property
    def maximum_bpm(self):
        cap = self.hardware_bpm
        return min(cap, self.user_max_bpm) if self.user_max_bpm is not None else cap

    @property
    def hardware_bpm(self):
        return self.envelope.max_bpm if self.envelope else MAX_UNCALIBRATED_BPM

    def require_quiet(self, *, allow_unconfirmed=False):
        if self.configuring or self.armed or self._stop_pending() or (self.unconfirmed and not allow_unconfirmed):
            raise HandyCloudError('Дождитесь подтверждённой остановки Handy')

    def disconnect(self, *, allow_unconfirmed=False):
        self.require_quiet(allow_unconfirmed=allow_unconfirmed)
        self.client = self.native_stroke = self.envelope = self.connection_id = self.pro_slider = None
        self.device_version = self.device_id = self.user_max_bpm = self.fault_reason = None
        self.unconfirmed = False
        self.message = 'Подключите Handy Cloud перед началом игры'

    @staticmethod
    async def device_info(client):
        if (await client.request('GET', '/connected')).get('connected') is not True:
            raise HandyCloudError('Handy сейчас не подключён к облаку')
        info = await client.request('GET', '/info')
        firmware = str(info.get('fw_version', ''))
        major = firmware.lstrip('v').split('.')[0]
        if not major.isdigit() or int(major) < 4:
            raise HandyCloudError('Handy Cloud требует прошивку FW4 или новее')
        model = info.get('hw_model_name')
        return firmware, model if isinstance(model, str) and len(model) <= 32 else None

    @staticmethod
    async def check_new_handy_idle(client):
        mode = (await client.request('GET', '/mode')).get('mode')
        if mode == 10:
            raise HandyCloudError('Handy заблокировал движение. Проверьте дисплей и приложение Handy')
        if mode == 4:
            if stopped_stream(await client.request('GET', '/hsp/state')):
                return
        elif mode == 7 or (mode == 0 and (await client.request('GET', '/hamp/state')).get('play_state') == 0):
            speed = (await client.request('GET', '/slider/state')).get('speed_absolute')
            if type(speed) in (int, float) and speed == 0:
                return
        raise HandyCloudError('Остановите Handy и повторите подключение')

    @staticmethod
    async def read_pro_slider(client, source='setup'):
        token = profile_source.set(source)
        try:
            settings = await client.request('GET', '/settings/slider')
        finally:
            profile_source.reset(token)
        values = tuple(settings.get(name) for name in ('x_max_speed', 'x_limit_start', 'x_limit_stop'))
        if any(type(value) not in (int, float) or not isfinite(value) for value in values):
            return None
        speed, lower, upper = values
        if speed <= 0 or not 0 <= lower < upper:
            return None
        return (settings.get('overclock_enabled'), speed, lower, upper)

    async def wait_for_saved_motion_window(self):
        remaining = self.opened_at + CLOUD_DEVICE_TIMEOUT + HORIZON - self.clock()
        if remaining > 0:
            # An accepted cloud request from the former process can still be in flight.
            await asyncio.sleep(remaining)

    async def verify_saved_stop(self, credentials, device_id):
        await self.wait_for_saved_motion_window()
        self.require_quiet()
        client = self.client_factory(credentials)
        _, model = await self.device_info(client)
        mode = (await client.request('GET', '/mode')).get('mode') if model in HANDY_2_MODELS else None
        if mode in (0, 7, 10):
            await self.check_new_handy_idle(client)
            self.mark_motion(device_id, False)
            return
        self.client, self.device_id = client, device_id
        self.connection_id = None
        if not await self._stop_remote():
            raise HandyCloudError(self.message)

    def reach(self, period):
        width = self.native_stroke.travel_percent(self.envelope.width_mm(period))
        return max(1, floor(round(width, 3)))

    @property
    def full_stroke(self):
        lower = self.stroke.lower
        return StrokeRange(lower=lower, upper=min(self.stroke.upper, lower + FULL_STROKE_WIDTH))

    def full_bpm(self, cap):
        cap = min(cap, self.maximum_bpm)
        if self.envelope is None:
            return cap
        span = min(self.stroke.upper - self.stroke.lower, FULL_STROKE_WIDTH)
        # Calibrated reach is monotonic with the beat period.
        return max(1, bisect_left(range(1, cap + 1), True, key=lambda bpm: self.reach(60 / bpm) < span))

    @property
    def effective_stroke(self):
        if not self.envelope or not self.playing:
            return None
        now = self.clock()
        stream = self.stream
        for left, right, hit in beat_slots(stream.frame, now, now):
            if hit and stream.points[0][0] <= now <= stream.points[-1][0]:
                lower = stream.stroke.lower
                return StrokeRange(lower=lower, upper=min(stream.stroke.upper, lower + self.reach(right - left)))
        return None

    def motion_view(self, now, *, preview_until=None):
        if not self.playing or not self.stream.visual_points:
            return None
        points = self.stream.visual_points
        cutoff = self.frame.get('stop_at')
        end = min(points[-1][0], self.lease_until, cutoff if cutoff is not None else float('inf'))
        if preview_until is not None:
            # Match the earliest point where a scheduled HSP stop can invalidate the stream.
            end = min(end, preview_until - POINT_INTERVAL)
        if not points[0][0] <= now < end:
            return None
        first = max(0, bisect_right(points, now, key=lambda point: point[0]) - 1)
        last = bisect_right(points, end, key=lambda point: point[0])
        visible = points[first:last]
        if visible[-1][0] < end:
            # At a hidden phase boundary, clip the acknowledged plan before wire rounding.
            # Otherwise the quantized vertex past the boundary can reveal the hidden suffix.
            source = points if preview_until is None else self.stream.points
            visible.append((end, round(position_at(source, end), 6)))
        stroke = self.effective_stroke or self.stream.stroke
        return dict(clock=now, until=end, points=visible, stroke=stroke.model_dump())

    def _stop_pending(self):
        return self.stopping or self.verifying or self.stream is not None or self.verify_at is not None

    @property
    def stop_confirmed(self):
        return not self.unconfirmed and not self._stop_pending()

    async def wait_for_stop(self):
        # The worker may still need to fence an HSP command whose reply was lost.
        try:
            async with asyncio.timeout(CLOUD_DEVICE_TIMEOUT + HORIZON):
                while self._stop_pending() and not self.closed.is_set():
                    await asyncio.sleep(.05)
        except TimeoutError:
            raise HandyCloudError('Дождитесь остановки Handy') from None

    async def configure(self, credentials=None, *, stroke=None, recheck=False):
        if self.closed.is_set():
            raise HandyCloudError(WORKER_FAILED)
        if self.configuring or self.armed or self._stop_pending():
            raise HandyCloudError('Дождитесь остановки Handy')
        if credentials is None and not (self.can_reconnect or recheck and self.available):
            raise HandyCloudError('Сначала подключите Handy Cloud в настройках')
        self.configuring = True
        # A confirmed stop does not validate the connection for a new session.
        self.connection_id = None
        try:
            if self.unconfirmed and not await self._stop_remote():
                raise HandyCloudError(self.message)
            client = self.client
            if credentials is not None:
                self.client = self.native_stroke = self.envelope = self.pro_slider = None
                client = self.client_factory(credentials)
            firmware, model = await self.device_info(client)
            await self._sync_device_clock(client)
            native_stroke = await self._read_native_stroke(client)
            if stroke is not None:
                native_stroke.validate(stroke)
            if model in HANDY_2_MODELS:
                await self.check_new_handy_idle(client)
            elif not stopped_stream(await client.request('GET', '/hsp/state')):
                raise HandyCloudError('Остановите Handy и повторите подключение')
            self.pro_slider = await self.read_pro_slider(client) if model in HANDY_PRO_MODELS else None
            certified_profile = (model not in HANDY_PRO_MODELS or self.pro_slider is not None
                                 and self.pro_slider[0] is False and self.pro_slider[1] == PRO_STOCK_SPEED_MM_S)
            self.envelope = (HANDY_ENVELOPES.get(model) if native_stroke.length_mm and certified_profile else None)
            self.native_stroke = native_stroke
            self.client = client
            self.device_version = (firmware, model)
            if stroke is not None:
                self.set_stroke(stroke)
            self.connection_id = token_urlsafe(18)
            self.fault_reason = None
            self.message = 'Handy Cloud подключён'
        except HandyCloudError as exc:
            self.message = str(exc)
            raise
        finally:
            self.configuring = False

    @staticmethod
    async def _sync_device_clock(client):
        synced = await client.request('GET', '/hstp/clocksync?s=true')
        if not (valid_clock_ms(synced.get('time')) and valid_clock_ms(synced.get('rtd'))
                and valid_clock_ms(synced.get('clock_offset'), minimum=-MAX_CLOCK_MS)):
            raise HandyCloudError('Handy Cloud не подтвердил синхронизацию часов')

    def _expire_control(self):
        if self.clock_guard or self._clock_gap():
            self._record_fault(FRAME_EXPIRED)
        else:
            self.arm(False)

    def heartbeat(self, browser_delay_ms=DEFAULT_BROWSER_DELAY_MS):
        if self.armed:
            now = self.clock()
            if now >= self.lease_until:
                self._expire_control()
            else:
                self.heartbeat_received = True
                self.lease_until = now + LEASE
                self.ack_lead = max(ACK_MIN_LEAD, ACK_FRAME_MARGIN + browser_delay_ms / 1000)

    def arm(self, enabled, *, auto_reconnect=False):
        self.stop()
        # During repair there may be no active frame for stop() to invalidate.
        if self.profile_read is not None:
            self.profile_read.cancel()
        self.armed = enabled and self.available
        self.auto_reconnect = self.armed and auto_reconnect
        if self.recovering:
            self.report('recovery', 'cancelled', self.recovery.started_at, self.recovery.attempts)
        self.recovery = None
        self.heartbeat_received = False
        if self.armed:
            self.lease_until = self.clock() + LEASE

    def stop(self):
        if self.frame is not None:
            self.generation += 1
            self.frame = None
            if self.append_readback is not None:
                self.append_readback.cancel()
            if self.profile_read is not None:
                self.profile_read.cancel()
            if self.stream is not None:
                self.message = 'Останавливаем Handy…'

    def pause(self):
        if self.stream is not None:
            self.stream.paused = True
        if self.recovering:
            self.arm(False)
        else:
            self.recovery = None
            self.stop()

    def set_stroke(self, stroke):
        if stroke != self.stroke and (self.clock_guard or self._clock_gap()):
            self._record_fault(FRAME_EXPIRED)
        if stroke != self.stroke and self.prepared_start is not None and self.clock() < self.stream.start_at:
            if self.stream.tail < 0:
                travel = abs(self.stream.initial - stroke.lower) / MAX_SPEED
                self.stream.start_at = self.stream.move_from + travel
            else:
                self.stop()
        self.stroke = stroke

    def validate_stroke(self, stroke):
        if self.native_stroke is not None:
            self.native_stroke.validate(stroke)

    async def check_active_stroke(self, *, periodic=False):
        stream = self.stream
        if stream is None or not stream.points or not self.valid(stream.generation):
            return
        pro_settings = self.pro_slider
        try:
            observed = await self._read_native_stroke(self.client)
            # The writer owns an in-flight read and validates its result before
            # sending anything. Keep the independent hardware stroke check above.
            recent_check = periodic and (self.profile_read is not None or (
                stream.profile_checked_at is not None and self.clock() - stream.profile_checked_at < .80))
            if (observed == self.native_stroke and self.stream is stream and self.valid(stream.generation)
                    and self.device_version and self.device_version[1] in HANDY_PRO_MODELS and not recent_check):
                pro_settings = await self.read_pro_slider(self.client, 'watch')
        except HandyCloudUnavailable as exc:
            if self.stream is stream and self.valid(stream.generation) and self._begin_recovery(exc):
                return
            observed = None
        except HandyCloudError:
            observed = None
        if self.stream is stream and self.valid(stream.generation):
            if observed != self.native_stroke:
                if observed is not None:
                    self.native_stroke = observed
                self._record_fault('Аппаратный ход изменился. Проверьте границы и подключите Handy заново'
                                   if observed is not None else 'Не удалось сверить аппаратный ход Handy')
            elif pro_settings != self.pro_slider:
                self._record_fault('Параметры привода Handy изменились. Подключите его заново')

    @staticmethod
    async def _read_native_stroke(client):
        window = await client.request('GET', '/slider/stroke')
        lower, upper = window.get('min'), window.get('max')
        if type(lower) not in (int, float) or type(upper) not in (int, float) or not 0 <= lower < upper <= 1:
            raise HandyCloudError('Handy не вернул аппаратные границы хода')
        minimum, maximum = window.get('min_absolute'), window.get('max_absolute')
        length = maximum - minimum if type(minimum) in (int, float) and type(maximum) in (int, float) else None
        length = length if length is not None and isfinite(length) and length > 0 else None
        return NativeStroke(lower * 100, upper * 100, length, minimum if length is not None else None)

    @property
    def prepared_start(self):
        # A new game tick can refresh an expired frame without discarding the shared start time.
        if not self.stopping and self.armed and self.stream is not None and self.stream.generation == self.generation:
            return self.stream.start_at
        return None

    @property
    def playing(self):
        return bool(not self.stopping and self.stream and self.stream.points and self.valid(self.stream.generation))

    def needs_start_before(self, cutoff):
        if cutoff is not None and self.clock() >= cutoff - POINT_INTERVAL:
            # Allow the game to reach its timed stop instead of freezing it for another pre-roll.
            return False
        return self.stopping or self.stream is None or self.stream.generation != self.generation

    def _clock_gap(self):
        return bool(self.frame and 'context' in self.frame and self.stream
                    and self.stream.points and self._frame_stale(self.stream.generation))

    def sync(self, frame):
        guard = self.clock_guard
        if frame['moving'] and self._clock_gap():
            # The driver can wake before the motor worker. Do not erase evidence
            # of the gap or convert it to an ordinary buffer underrun.
            if guard or not self.frame['context'] or self.frame['context'] != frame.get('context'):
                self._record_fault(FRAME_EXPIRED)
            return
        if guard:
            if not frame['moving'] or frame.get('context') != guard.context or not frame.get('ticks'):
                self._record_fault(FRAME_EXPIRED)
                return
            guard.observe(frame['clock'])
        if self.armed and frame['moving']:
            self.frame = frame
        else:
            if self.recovery is not None and self.recovery.can_start:
                # A revalidated idle device can finish the scheduled rest without a test stroke.
                self.recovery.restored = True
            self.stop()

    def valid(self, generation):
        if not self.armed or not self.heartbeat_received or self.generation != generation or self.frame is None:
            return False
        now = self.clock()
        if self.recovering and (not self.recovery.can_start or now >= self.recovery.deadline):
            return False
        guard = self.clock_guard
        if guard:
            if self.check_clock_context and not self.check_clock_context(guard.context):
                return False
            if not guard.ready(now):
                return False
        stop_at = self.frame.get('stop_at')
        return (now < self.lease_until and now - self.frame['clock'] < FRAME_AGE
                and (stop_at is None or now < stop_at - POINT_INTERVAL))

    def _frame_stale(self, generation):
        return (self.armed and self.generation == generation and self.frame is not None
                and self.clock() - self.frame['clock'] >= FRAME_AGE)

    def _can_keep_reply(self, stream, confirmed):
        if self._frame_stale(stream.generation):
            self._log_frame_delay('motion_reply')
            if confirmed and stream.points:
                # step() will fence the old stream before considering a restart.
                return False
            raise HandyCloudError(FRAME_EXPIRED)
        if self.valid(stream.generation):
            return True
        # Only a user-controlled pause requires another action before the next phase.
        # An automatic rest may already have invalidated this stream's generation.
        if not confirmed and self.armed and not stream.paused and self.recovery is None:
            raise HandyCloudError('Handy Cloud не подтвердил активную шкалу перед остановкой')
        return False

    def _record_fault(self, message):
        if self.recovery is not None and self.unconfirmed and self.verify_at is None:
            # Confirm the stop once more if the network comes back after the restart budget.
            self.verify_at = self.clock() + CLOUD_DEVICE_TIMEOUT
        if not self.faulted:
            self.fault_reason = message
        if self.recovering:
            self.report('recovery', 'failed', self.recovery.started_at, self.recovery.attempts)
        log.warning('Handy остановлен из-за ошибки: %s', message)
        self.arm(False)
        if self.stream is None:
            self.message = ('Остановка Handy не подтверждена. Проверьте устройство' if self.unconfirmed
                            else self.fault_reason)

    async def _fault(self, message):
        self._record_fault(message)
        if self.stream is not None:
            await self._stop_remote()

    def expire_recovery(self):
        if self.clock_guard and self.clock() >= min(self.lease_until, self.recovery.deadline):
            self._record_fault(FRAME_EXPIRED)
        elif self.recovering and self.clock() >= self.recovery.deadline:
            # The game can revoke motion permission while the network worker is blocked in I/O.
            self._record_fault('Не удалось автоматически переподключить Handy')

    def _begin_recovery(self, error):
        now = self.clock()
        if self.clock_guard:
            return False  # A second failure cannot extend the short restart window.
        if (not isinstance(error, HandyCloudUnavailable) or not self.auto_reconnect or not self.armed
                or not self.heartbeat_received or self.frame is None or now >= self.lease_until
                or self._frame_stale(self.generation)):
            return False
        if self.recovery is None:
            self.recovery = Recovery(deadline=now + RECOVERY_WINDOW, retry_at=now, started_at=now)
        elif self.recovery.attempts >= len(RECOVERY_DELAYS) or now >= self.recovery.deadline:
            return False
        self.recovery.can_start = False
        self.recovery.restored = False
        self.recovery.stop_checked = False
        self.report('recovery_reason', error.outcome, value=round(self.buffer_left() * 1000))
        self.report('recovery', 'started', self.recovery.started_at, self.recovery.attempts)
        self.stop()
        log.warning('Handy recovering after transient error: %s', error)
        return True

    def _can_repair(self, recovery):
        return self.recovery is recovery and self.clock() < min(self.lease_until, recovery.deadline)

    async def _repair(self, recovery):
        if not recovery.can_start and recovery.attempts >= len(RECOVERY_DELAYS):
            await self._fault('Не удалось автоматически переподключить Handy')
            return False
        if recovery.can_start:
            return True
        if self.stream is not None:
            await self._stop_remote()
        if (not self._can_repair(recovery) or self.clock() < recovery.retry_at
                or self.verify_at is not None and self.clock() < self.verify_at):
            return False
        recovery.attempts += 1
        self.report('recovery', 'attempt', recovery.started_at, recovery.attempts)
        try:
            if recovery.guard:
                if not self.stop_confirmed:
                    raise HandyCloudError(FRAME_EXPIRED)
            elif not recovery.stop_checked and not await self._recheck_stop():
                return False
            recovery.stop_checked = False
            if not self._can_repair(recovery):
                return False
            if not (await self.client.request('GET', '/connected')).get('connected'):
                raise HandyCloudUnavailable('Handy сейчас не подключён к облаку')
            if not self._can_repair(recovery):
                return False
            info = await self.client.request('GET', '/info')
            if not self._can_repair(recovery):
                return False
            native = await self._read_native_stroke(self.client)
            if not self._can_repair(recovery):
                return False
            if (str(info.get('fw_version', '')), info.get('hw_model_name')) != self.device_version:
                raise HandyCloudError('Версия устройства Handy изменилась. Подключите Handy заново')
            if native != self.native_stroke:
                raise HandyCloudError('Аппаратный ход изменился. Проверьте границы и подключите Handy заново')
            if self.device_version[1] in HANDY_PRO_MODELS:
                observed = await self._worker_profile()
                if not self._can_repair(recovery):
                    return False
                if observed != self.pro_slider:
                    raise HandyCloudError('Параметры привода Handy изменились. Подключите его заново')
            self.validate_stroke(self.stroke)
            await self._sync_device_clock(self.client)
            if not self._can_repair(recovery):
                return False
        except HandyCloudUnavailable as exc:
            if self.recovery is recovery:
                self.report('recovery', 'retry', recovery.started_at, recovery.attempts)
                log.warning('Handy recovery attempt %d failed: %s', recovery.attempts, exc)
        except HandyCloudError as exc:
            if self.recovery is recovery:
                await self._fault(str(exc))
        else:
            recovery.can_start = True
            self.report('recovery', 'ready', recovery.started_at, recovery.attempts)
            self.frame = None  # Require a fresh frame before restarting from the current position.
        finally:
            recovery.retry_at = self.clock() + RECOVERY_DELAYS[min(recovery.attempts, len(RECOVERY_DELAYS) - 1)]
        return False

    def _log_frame_delay(self, source):
        now = self.clock()
        log.warning('Handy invalid frame source=%s age_ms=%.0f lease_left_ms=%.0f buffer_left_ms=%.0f',
                    source, (now - self.frame['clock']) * 1000, (self.lease_until - now) * 1000,
                    (self.stream.points[-1][0] - now) * 1000 if self.stream.points else 0)

    async def _stop_invalid_stream(self):
        if self._frame_stale(self.stream.generation):
            self._log_frame_delay('stream_check')
            context = self.frame.get('context')
            now = self.clock()
            end = self.frame['clock'] + CLOCK_RESTART_WINDOW
            if (context and self.auto_reconnect and self.recovery is None and self.heartbeat_received
                    and now < min(end, self.lease_until) and self.stream.points
                    and self.stream.frame.get('context') == context and not self.unconfirmed
                    and self.stream.requested_stroke == self.stroke
                    and self.verify_at is None and not self.frame.get('prepare')):
                self.stop()
                attempt = self.recovery = Recovery(end, now, guard=ClockGuard(context), started_at=now)
                self.report('recovery_reason', 'clock_gap', value=round(self.buffer_left() * 1000))
                self.report('recovery', 'started', now)
                if not await self._stop_remote() and self.recovery is attempt:
                    self._record_fault(FRAME_EXPIRED)
                return
            await self._fault(FRAME_EXPIRED)
        elif self.clock_guard and self.stream.generation == self.generation:
            await self._fault(FRAME_EXPIRED)
        else:
            await self._stop_remote()

    async def _stop_remote(self):
        self.stopping = True
        try:
            # The first stop of an unconfirmed HSP write can follow a user pause.
            if self.stream is not None and self.verify_at is not None and not self.faulted and self.recovery is None:
                self._record_fault('Handy Cloud не подтвердил команду движения')
            return await self._verify_stop()
        finally:
            self.stopping = False

    async def _verify_stop(self):
        client = self.client
        confirmed = True
        for path in ('/hsp/stop', '/hsp/flush'):
            try:
                await client.request('PUT', path)
            except HandyCloudError as exc:
                log.warning('Handy %s: %s', path, exc)
                confirmed = False
        try:
            state = await client.request('GET', '/hsp/state')
            confirmed &= stopped_stream(state)
        except HandyCloudError as exc:
            log.warning('Handy stop readback: %s', exc)
            confirmed = False
        self.stream = None
        if confirmed and self.verify_at is None and self.mark_motion and self.device_id:
            try:
                self.mark_motion(self.device_id, False)
            except HandyCloudError:
                confirmed = False
        if not confirmed and not self.verifying and self.verify_at is None:
            self.verify_at = self.clock() + CLOUD_DEVICE_TIMEOUT
        confirmed = confirmed and self.verify_at is None
        if self.recovering:
            self.recovery.stop_checked = confirmed
            self.report('recovery', 'stopped' if confirmed else 'waiting', self.recovery.started_at,
                        self.recovery.attempts)
        self.unconfirmed = not confirmed
        if not confirmed:
            self.message = 'Остановка Handy не подтверждена. Проверьте устройство'
        elif self.fault_reason:
            self.message = self.fault_reason
        else:
            self.message = 'Handy остановлен'
        if not confirmed:
            if self.recovery is None:
                self.arm(False)
            else:
                # Recovery still has a retry budget, but the previous stream is no longer fenced.
                self.recovery.can_start = self.recovery.restored = False
        return confirmed

    async def _recheck_stop(self):
        self.verifying = True
        try:
            self.verify_at = None
            return await self._stop_remote()
        finally:
            self.verifying = False

    def _defer_stop_verification(self):
        # An unconfirmed HSP command may arrive after an initial Stop/Flush.
        self.verify_at = self.clock() + CLOUD_DEVICE_TIMEOUT + HORIZON
        self.report('buffer', 'unconfirmed', value=round(self.buffer_left() * 1000))

    async def _motion_request(self, path, body):
        try:
            return await self.client.request('PUT', path, body)
        except HandyCloudError as exc:
            log.warning('Handy PUT %s: %s', path, exc)
            self._defer_stop_verification()
            raise

    async def _append(self, stream, add, previous_end):
        try:
            return await self._motion_request('/hsp/add', add)
        except HandyCloudUnconfirmed as lost_reply:
            # The device can still be playing the old, confirmed buffer.
            deadline = min(previous_end, self.lease_until)
            remaining = deadline - self.clock()
            if remaining <= 0 or not self.valid(stream.generation):
                raise
            readback = self.append_readback = asyncio.create_task(self.client.request('GET', '/hsp/state'))
            try:
                done, _ = await asyncio.wait((readback,), timeout=remaining)
                if not done or readback.cancelled():
                    raise lost_reply
                state = readback.result()
            except HandyCloudError:
                raise lost_reply from None
            finally:
                self.append_readback = None
                if not readback.done():
                    readback.cancel()
                    with suppress(asyncio.CancelledError):
                        await readback
            if (self.clock() >= deadline or not self.valid(stream.generation)
                    or not active_stream(state, stream)):
                raise
            self.verify_at = None
            log.warning('Handy HSP add confirmed after missing reply: points=%d tail=%d',
                        len(add['points']), stream.tail)
            return state

    async def _read_start(self, generation):
        native = await self._read_native_stroke(self.client)
        if not self.valid(generation):
            return
        if (self.lock_hardware or self.recovery is not None) and native != self.native_stroke:
            raise HandyCloudError('Аппаратный ход изменился. Проверьте границы и подключите Handy заново')
        self.native_stroke = native
        if self.envelope and self.native_stroke.length_mm is None:
            raise HandyCloudError('Handy не вернул длину аппаратного хода')
        if self.device_version and self.device_version[1] in HANDY_PRO_MODELS:
            pro_slider = await self._worker_profile()
            if not self.valid(generation):
                return
            if pro_slider != self.pro_slider:
                raise HandyCloudError('Параметры привода Handy изменились. Подключите его заново')
        self.validate_stroke(self.stroke)
        for _ in range(2):
            before = self.clock()
            sample = await self.client.request('GET', '/servertime')
            before, after = sample.get('exchange', (before, self.clock()))
            server_time = sample.get('server_time')
            if not self.valid(generation):
                return
            if not valid_clock_ms(server_time, minimum=10**12, maximum=10**13):
                raise HandyCloudError('Handy Cloud не вернул время сервера')
            if after - before <= CLOUD_CLOCK_MAX_RTT:
                break
        else:
            raise HandyCloudError('Handy Cloud не подтвердил часы с допустимой задержкой')
        offset = server_time - (before + after) * 500
        slider = await self.client.request('GET', '/slider/state')
        if not self.valid(generation):
            return
        position = slider.get('position')
        if self.pro_slider is not None and native.origin_mm is not None:
            absolute = slider.get('position_absolute')
            if type(absolute) in (int, float) and self.pro_slider[2] <= absolute <= self.pro_slider[3]:
                position = min(1., max(0., (absolute - native.origin_mm) / native.length_mm))
        if type(position) not in (int, float) or not -.02 <= position <= 1.02:
            raise HandyCloudError('Handy не вернул положение штока')
        return offset, native.from_relative(position)

    async def _start(self, generation):
        if self.unconfirmed or self.verify_at is not None:
            return
        if self.frame.get('prepare'):
            self.message = 'Готовим Handy к запуску…'
        try:
            start_state = await self._read_start(generation)
        except HandyCloudError:
            # A cancelled read cannot affect a later phase. HSP writes below still require a stop check.
            if self.generation != generation:
                return
            raise
        if start_state is None:
            return
        offset, initial = start_state
        if self.mark_motion and self.device_id:
            self.mark_motion(self.device_id, True)
        self.stream = Stream(generation, 1 + randbelow(2**32 - 1), self.clock(), offset)
        setup = await self._motion_request('/hsp/setup', {'stream_id': self.stream.id})
        setup_stream = state_number(setup, 'stream_id')
        if setup_stream != self.stream.id:
            self._defer_stop_verification()
            if not self.valid(generation):
                return
            if setup_stream is None:
                log_hsp_state('setup', self.stream, setup)
                setup = await self.client.request('GET', '/hsp/state')
            if state_number(setup, 'stream_id') != self.stream.id:
                log_hsp_state('before play', self.stream, setup)
                raise HandyCloudError('Handy не подтвердил идентификатор при подготовке шкалы')
            self.verify_at = None
        if not self.valid(generation):
            return
        # The measured position can overshoot the nominal endpoints slightly.
        self.stream.initial = initial
        if self.frame.get('prepare'):
            profile_check = PRO_START_CHECK_LEAD if self.device_version[1] in HANDY_PRO_MODELS else 0.
            self.stream.move_from = self.clock() + START_LEAD + profile_check
            travel = abs(self.stream.initial - self.stroke.lower) / MAX_SPEED
            self.stream.start_at = self.stream.move_from + travel
        else:
            await self._send(self.stream.initial)

    def _write_end(self, frame, now):
        cutoff = frame.get('stop_at')
        end = min(now + HORIZON, self.lease_until, cutoff - .002 if cutoff is not None else float('inf'))
        return min(end, self.recovery.deadline) if self.recovering else end

    def _replace_buffer(self, stream, frame, now, end):
        last = stream.points[-1][0]
        return (self._planned_stroke(frame) != stream.stroke or end < last - .002
                or beat_slots(frame, now, last) != beat_slots(stream.frame, now, last))

    def _planned_stroke(self, frame):
        return self.full_stroke if frame.get('full') else self.stroke

    async def _worker_profile(self, stream=None, buffered_until=None):
        # Only the serialized motor worker owns this task. The independent
        # watcher cannot overwrite it, and no motion write is ever cancelled.
        self.profile_read = asyncio.create_task(self._profile_for_write(stream, buffered_until))
        try:
            return await self.profile_read
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise HandyCloudUnavailable('Проверка привода отменена') from None
        finally:
            self.profile_read = None

    async def _profile_for_write(self, stream, buffered_until):
        try:
            return await self.read_pro_slider(self.client, 'write' if stream is not None else 'setup')
        except HandyCloudUnavailable as exc:
            # One transport retry for this read only, inside the original deadline.
            # Never retry an explicit device error, a write or an ambiguous Play.
            now = self.clock()
            transport = isinstance(exc, HandyCloudTransportError) or isinstance(exc.__cause__, (OSError, HTTPException))
            if (not transport or buffered_until is None
                    or not self.valid(stream.generation) or self.stream is not stream
                    or min(buffered_until, self._write_end(self.frame, now)) - now < max(.20, 2 * stream.rtt)):
                raise
            log.warning('Handy retrying profile GET buffer_left_ms=%.0f', (buffered_until - now) * 1000)
            self.report('profile_retry', exc.outcome, value=round((buffered_until - now) * 1000))
            return await self.read_pro_slider(self.client, 'write')

    async def _send(self, initial=None):
        stream = self.stream
        if self.device_version and self.device_version[1] in HANDY_PRO_MODELS:
            # The companion app can change the drive profile between any two writes.
            buffered_until = stream.points[-1][0] if initial is None else None
            remaining = None
            if buffered_until is not None:
                now = self.clock()
                end = self._write_end(self.frame, now)
                if (end - now < POINT_INTERVAL or end - buffered_until < POINT_INTERVAL
                        and not self._replace_buffer(stream, self.frame, now, end)):
                    return
                remaining = max(0., buffered_until - now)
            profile_started = self.clock()
            try:
                async with asyncio.timeout(remaining):
                    pro_slider = await self._worker_profile(stream, buffered_until)
            except (TimeoutError, HandyCloudError) as exc:
                if self.stream is not stream or not self.valid(stream.generation):
                    return
                if isinstance(exc, TimeoutError):
                    raise HandyCloudUnavailable('Не удалось вовремя сверить параметры привода Handy',
                                                outcome='timeout') from exc
                raise
            if (self.stream is not stream or not self.valid(stream.generation)
                    or initial is not None and stream.start_at is not None
                    and self.frame.get('start_at') != stream.start_at):
                return
            if pro_slider != self.pro_slider:
                raise HandyCloudError('Параметры привода Handy изменились. Подключите его заново')
            stream.profile_checked_at = self.clock()
            stream.profile_rtt = stream.profile_checked_at - profile_started
            if buffered_until is not None and self.clock() >= buffered_until:
                raise HandyCloudUnavailable('Handy исчерпал буфер движения', outcome='buffer_empty')
        frame = self.frame
        if frame.get('prepare'):
            self._log_frame_delay('prepare')
            raise HandyCloudError(FRAME_EXPIRED)
        requested_stroke = self.stroke
        stroke = self._planned_stroke(frame)
        self.validate_stroke(stroke)
        now = self.clock()
        cutoff = frame.get('stop_at')
        end = self._write_end(frame, now)
        scheduled_start = initial is not None and stream.start_at is not None
        if self.recovering and initial is not None and (end - now < self.ack_lead + POINT_INTERVAL
                                                      or scheduled_start and end - stream.start_at < POINT_INTERVAL):
            return

        def ack_deadline():
            return min(end, stream.start_at - self.ack_lead, stream.move_from)

        if scheduled_start and now >= ack_deadline():
            raise HandyCloudError('Handy не успел подтвердить общий старт')
        if end - now < POINT_INTERVAL:
            return
        reach = self.reach if self.envelope else None
        speed = MAX_SPEED
        if self.envelope:
            speed = max(speed, *(self.native_stroke.travel_percent(width) / half_stroke_times(0, 60 / bpm)[1]
                                 for bpm, width in self.envelope.limits))
        splice = None
        if initial is not None:
            points = trajectory(frame, stroke, now, end, initial, hold_until=stream.move_from, reach=reach, speed=speed)
            payload = points
            flush = True
        else:
            last = stream.points[-1][0]
            flush = self._replace_buffer(stream, frame, now, end)
            lead = min(.72, max(REPLACEMENT_LEAD, stream.rtt))
            start = max(stream.points[0][0], now - lead)
            cutover = min(end, now + lead, last) if flush else last
            if not flush and end - cutover < POINT_INTERVAL:
                return
            prefix = [(start, position_at(stream.points, start))]
            prefix.extend(point for point in stream.points if start < point[0] < cutover)
            position = position_at(stream.points, cutover)
            # Refills within the same long beat continue the acknowledged correction.
            if stroke == stream.stroke and stream.splice and cutover < stream.splice.right:
                splice = stream.splice
            if flush and requested_stroke == stream.requested_stroke:
                splice = plan_cycle_splice(frame, stroke, cutover, position, reach=reach, speed=speed, previous=splice)
            extension = trajectory(frame, stroke, cutover, end, position, hold_until=stream.move_from,
                                   reach=reach, speed=speed, splice=splice)
            points = prefix + extension
            payload = points if flush else extension[1:]
        samples = {round((at - stream.epoch) * 1000): self.native_stroke.to_point(x)
                   for at, x in trajectory_vertices(payload)}
        self.next_write = now + WRITE_INTERVAL
        if not flush:
            samples.pop(round((last - stream.epoch) * 1000), None)
        if not samples:
            return
        if len(samples) > MAX_HSP_POINTS:
            raise HandyCloudError('Слишком много точек для очереди Handy')
        stream.tail += len(samples)
        add = {'points': [{'t': t, 'x': x} for t, x in samples.items()],
               'tail_point_stream_index': stream.tail, 'flush': flush}
        operation = 'play' if flush else 'add'
        self.report('buffer', 'before_write', value=round(self.buffer_left() * 1000))
        if flush:
            # FW4.4.0 can stop on Add with flush. Replace within Play, using
            # the same stream and time reference to preserve phase.
            result = await self._motion_request('/hsp/play', {
                'start_time': round((now - stream.epoch) * 1000),
                'server_time': round(stream.cloud_offset + now * 1000),
                'loop': False, 'pause_on_starving': False, 'add': add,
            })
        else:
            result = await self._append(stream, add, last)
        stream.rtt = self.clock() - now
        log.info('Handy HSP %s: flush=%s, rtt_ms=%.0f, points=%d, tail=%d, current_ms=%s, last_ms=%s',
                 operation, flush, 1000 * stream.rtt, len(samples), stream.tail,
                 state_number(result, 'current_time'), state_number(result, 'last_point_time'))
        confirmed = active_stream(result, stream)
        if not confirmed:
            self._defer_stop_verification()
        if not self._can_keep_reply(stream, confirmed):
            return
        if scheduled_start and self.clock() >= ack_deadline():
            raise HandyCloudError('Handy не успел подтвердить общий старт')
        if confirmed and cutoff is not None and end == cutoff - .002 and self.clock() >= end:
            await self._stop_remote()
            return
        if not confirmed:
            log_hsp_state(operation, stream, result)
            # The mutation response can represent an earlier state. Re-read only;
            # do not send another Play or Add while the accepted stream is unknown.
            if self.clock() >= end:
                raise HandyCloudError('Handy Cloud подтвердил движение слишком поздно')
            if scheduled_start:
                try:
                    state = await asyncio.wait_for(self.client.request('GET', '/hsp/state'),
                                                   max(0., ack_deadline() - self.clock()))
                except TimeoutError as exc:
                    raise HandyCloudError('Handy не успел подтвердить общий старт') from exc
            else:
                state = await self.client.request('GET', '/hsp/state')
            confirmed = active_stream(state, stream)
            if confirmed:
                self.verify_at = None
            if not self._can_keep_reply(stream, confirmed):
                return
            if not confirmed:
                log_hsp_state('state after ' + operation, stream, state)
                raise HandyCloudError('Устройство не подтвердило активную шкалу Handy Cloud')
            if scheduled_start and self.clock() >= ack_deadline():
                raise HandyCloudError('Handy не успел подтвердить общий старт')
        if self.clock() >= end:
            raise HandyCloudError('Handy Cloud подтвердил движение слишком поздно')
        if initial is None and self.clock() >= last:
            self.report('buffer', 'late_ack', value=0)
            raise HandyCloudError('Handy Cloud подтвердил движение слишком поздно')
        # Translate the acknowledged wire coordinates back to the stationary physical scale.
        visual = [] if flush else stream.visual_points
        visual.extend((stream.epoch + t / 1000, self.native_stroke.from_relative(x / 100))
                      for t, x in samples.items())
        first = max(0, bisect_right(visual, self.clock(), key=lambda point: point[0]) - 1)
        stream.visual_points = visual[first:]
        stream.points = points
        stream.stroke = stroke
        stream.requested_stroke = requested_stroke
        stream.splice = splice
        stream.frame = frame
        # Pull the next refill forward on a slow link while retaining the finite horizon.
        delay = stream.profile_rtt + stream.rtt
        interval = max(.20, WRITE_INTERVAL - .5 * max(0., delay - .15))
        # Start the GET ahead of the next write on a slow link. Never extend
        # the confirmed horizon or reuse a previous profile for a write.
        advance = min(.10, stream.profile_rtt / 2)
        self.next_write = now + max(.20, interval - advance)
        self.report('buffer', 'confirmed', now, round(self.buffer_left() * 1000))
        if self.valid(stream.generation):
            self.message = 'Handy следует за метрономом'
            if not flush and self.recovery is not None and self.recovery.restored:
                self.recovery = None

    async def step(self):
        self.expire_recovery()
        if self.armed and self.clock() >= self.lease_until:
            self._expire_control()
        if self.recovery is not None:
            if not await self._repair(self.recovery):
                return
        elif self.verify_at is not None and self.clock() >= self.verify_at:
            await self._recheck_stop()
        if self.stream and not self.valid(self.stream.generation):
            await self._stop_invalid_stream()
        if not self.valid(self.generation) or self.clock() < self.next_write:
            return
        generation = self.generation
        connection_id = self.connection_id
        try:
            if self.stream is None:
                await self._start(generation)
            elif not self.stream.points:
                if not self.frame.get('prepare') and self.frame.get('start_at') == self.stream.start_at:
                    await self._send(self.stream.initial)
            elif self.clock() < self.stream.points[-1][0]:
                await self._send()
            elif (cutoff := self.stream.frame.get('stop_at')) is not None and cutoff - .003 <= self.stream.points[-1][0]:
                await self._stop_remote()
            else:
                raise HandyCloudUnavailable('Handy исчерпал буфер движения', outcome='buffer_empty')
        except HandyCloudError as exc:
            # A reconnect can replace the handle while a preparation read is in flight.
            # Changes to an existing HSP stream remain fenced by the stop verification.
            if connection_id != self.connection_id:
                return
            # The concurrent stroke check can already have fenced this request's generation.
            already_recovering = (self.recovery is not None and generation != self.generation
                                  and isinstance(exc, HandyCloudUnavailable))
            if not already_recovering and not self._begin_recovery(exc):
                await self._fault(str(exc))
        if self.recovering and self.playing:
            # Play is confirmed. Keep the original retry budget until an Add is also confirmed.
            self.recovery.restored = True
            self.report('recovery', 'restored', self.recovery.started_at, self.recovery.attempts)
            log.info('Handy recovered on a fresh stream')
        if self.stream and not self.valid(self.stream.generation):
            await self._stop_invalid_stream()

    async def watch_stroke(self):
        while not self.closed.is_set():
            await self.check_active_stroke(periodic=True)
            with suppress(TimeoutError):
                await asyncio.wait_for(self.closed.wait(), .80)

    async def run(self):
        watcher = asyncio.create_task(self.watch_stroke())
        try:
            while not self.closed.is_set():
                if watcher.done():
                    watcher.result()
                previous = self.stream.points if self.stream else None
                await self.step()
                wait = .05
                if self.stream and self.stream.points and self.stream.points is not previous:
                    # An ACK may have consumed the whole refill interval. Only
                    # skip the idle wait after progress, never spin at a cutoff.
                    wait = min(wait, self.next_write - self.clock())
                if wait <= 0:
                    await asyncio.sleep(0)
                else:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.closed.wait(), wait)
        except Exception:
            log.exception('Handy controller stopped unexpectedly')
            self.closed.set()
            await self._fault(WORKER_FAILED)
        finally:
            watcher.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await watcher
            except Exception:
                log.exception('Handy stroke watcher stopped unexpectedly')
            finally:
                if self.stream:
                    await self._stop_remote()
                if self.verify_at is not None:
                    await asyncio.sleep(max(0., self.verify_at - self.clock()))
                    await self._recheck_stop()
