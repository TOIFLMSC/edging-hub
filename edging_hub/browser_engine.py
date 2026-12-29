"""Runs inside a dedicated Pyodide worker. No database or server clock in the control loop."""
import asyncio
import json
from pathlib import Path
from random import Random
from time import perf_counter, perf_counter_ns
from uuid import uuid4

from .civet.browser import BrowserConnection, BrowserHello, BrowserTransport
from .civet.capture import CivetCapture
from .civet.transport import Device
from .handy import StrokeRange
from .handy_cloud import CloudAPI, CloudHandy, HandyCloudError, HandyCloudUnconfirmed
from .live import Command, LiveGame
from .presets import Preset, Settings


class Journal:
    def __init__(self, spec):
        self.spec = spec
        self.events = []
        self.commands = set()
        self.config = Settings.model_validate(spec["settings"])

    def settings(self):
        return self.config

    def play_config(self, key):
        return Preset.model_validate(self.spec["preset"]), self.spec["revision"], self.spec["cap"]

    def has_command(self, game, command):
        return command in self.commands

    def record_game(self, game, state, events, *, command=None, plan=None):
        if command:
            self.commands.add(command)
        if plan is None:
            self.events.extend(events)
        return True


class FetchCloud:
    def __init__(self, credentials):
        self.headers = CloudAPI(credentials).headers

    async def request(self, method, path, body=None):
        from js import cloudRequest
        sent = perf_counter()
        try:
            raw = await cloudRequest(method, path, json.dumps(self.headers),
                                     "" if body is None else json.dumps(body))
            result = json.loads(raw)
        except Exception:
            raise HandyCloudUnconfirmed("Handy Cloud не подтвердил запрос") from None
        return CloudAPI.decode(path, result, sent, perf_counter())


class Engine:
    def __init__(self, spec, factory=FetchCloud):
        self.spec = spec
        self.store = Journal(spec)
        self.sensor = CivetCapture(Path('no-database'), BrowserTransport()) if spec.get('sensor') else None
        self.cloud = CloudHandy(client_factory=factory) if spec.get('device') else None
        self.live = LiveGame(self.store, handy_cloud=self.cloud, civet=self.sensor)
        self.ticket = self.live.connect()
        self.motor = None
        self.peer = None
        self.last_tick = None
        self.stroke = None
        self.started = False
        if self.sensor:
            self.sensor.calibration.active = spec.get('profiles', {})
            self.sensor.calibration.motion_clearances = {tuple(v) for v in spec.get('clearances', [])}
            self.sensor.calibration.audited_contexts = {key: frozenset(v) for key, v in spec.get('audits', {}).items()}
            self.sensor.calibration.valid_audits = set(self.sensor.calibration.audited_contexts)
            self.attach()

    def attach(self):
        sensor = self.sensor
        stream = sensor.stream
        peer = BrowserConnection(None, BrowserHello(device=self.spec["sensor"], ticket=self.ticket,
                                                    timing=True, local=True))
        # The account server already fingerprinted the Web Bluetooth identifier.
        fingerprint = self.spec['sensor']
        peer.device = Device(fingerprint, peer.device.name, fingerprint)
        self.peer = stream.transport.peer = peer
        stream.selected = peer.device
        stream.connection = peer
        stream.state = 'waiting'
        stream._waiting_since = perf_counter_ns()
        stream._token = object()
        stream._browser_previous = None
        stream._reset_window()
        stream._publish('reporting_enabled', stream.clock())

    def sample(self, packet, age_ms):
        if not self.sensor or not self.peer or self.peer.closed:
            return
        def notify(raw, timing):
            now = perf_counter_ns()
            timing['echo_ns'] = now - round(max(0, age_ms) * 1e6)
            stream = self.sensor.stream
            stream._receive(stream._token, raw, timing)
        self.peer.listener = notify
        self.peer.accept_frame({'bytes':bytes(packet)})

    async def configure(self):
        from .handy_cloud import CloudCredentials
        cloud = self.cloud
        d = self.spec['device']
        await cloud.configure(CloudCredentials(connection_key=d['key'], api_key='Bearer '+d['token']),
                              stroke=cloud.stroke)
        if cloud.device_version[1] != d['model']:
            cloud.disconnect()
            raise HandyCloudError('Модель Handy изменилась')
        cloud.device_id = d['id']
        cloud.user_max_bpm = d['limit']

    async def prepare(self):
        if self.cloud:
            self.cloud.set_stroke(StrokeRange.model_validate(self.spec['device']['stroke']))
            await self.configure()
            self.motor = asyncio.create_task(self.cloud.run())

    def command(self, data):
        live = self.live
        data = dict(data, ticket=self.ticket, game=self.spec['game'])
        if self.cloud and data.get('handy_stroke'):
            data['handy_connection'] = self.cloud.connection_id
        if data['action'] in {'play','resume'}:
            if self.sensor:
                if self.sensor.stream.state != 'streaming' or self.peer.closed:
                    raise ValueError('Дождитесь свежего потока Civet')
                data['civet_browser_link'] = self.peer.binding(self.sensor.stream.gaps)
            else:
                data.pop('civet_browser_link', None)
        if data['action'] == 'play':
            if self.started:
                raise ValueError('Игра уже запущена')
            if bool(self.cloud) != data.get('handy', False):
                raise ValueError('Настройки устройства изменились')
            result = live.command(Command.model_validate(data), game_id=data['game'], rng=Random(self.spec['seed']))
            self.started = True
            return result
        return live.command(Command.model_validate(data))

    def halt(self):
        live = self.live
        if self.cloud:
            live.stop_handy(perf_counter())
        if live.active() and live.state['phase'] not in {'paused','question'}:
            live.apply(str(uuid4()), 'system_pause')

    def tick(self):
        now = perf_counter()
        if self.last_tick and now-self.last_tick >= .30 and self.cloud and self.cloud.armed:
            self.halt()
        self.last_tick = now
        if self.sensor:
            self.sensor.stream.poll()
        self.live.tick()

    def view(self):
        frame = self.live.view(self.ticket)
        frame['repost_target'] = self.spec.get('target')
        return frame

    def drain(self):
        events, self.store.events = self.store.events, []
        rows = []
        if self.sensor:
            log = self.sensor.log
            for _, args in log._pending:
                if isinstance(args[-1], dict):
                    rows.append(args[-1])
            log._pending.clear()
            log._event_count = 0
        return dict(events=events, rows=rows, locked=self.live.repost_locked(), state=self.live.state,
                    stroke=self.stroke, quiet=not self.cloud or self.cloud.stop_confirmed,
                    unconfirmed=bool(self.cloud and self.cloud.unconfirmed and not self.cloud._stop_pending()))

    async def message(self, data):
        kind = data['type']
        if kind == 'prepare':
            await self.prepare()
            if self.sensor:
                for _ in range(40):
                    if self.sensor.stream.state == 'streaming':
                        break
                    await asyncio.sleep(.05)
        elif kind == 'sensor':
            return self.sensor.status(self.store.config.civet_recording)
        elif kind == 'command':
            return self.command(data['body'])
        elif kind == 'reconnect':
            live = self.live
            attempt = live.begin_handy_reconnect(self.ticket, self.spec['game'], data['version'])
            try:
                await self.configure()
                live.confirm_handy_reconnect(attempt, self.ticket)
            finally:
                if attempt is live.handy_reconnect and attempt.connection_id is None:
                    live.handy_reconnect = None
            return self.cloud.connection_id
        elif kind == 'signal':
            self.live.handy_signal(self.ticket, data['signal'])
        elif kind == 'stroke':
            edits = StrokeRange.model_validate(data['stroke'])
            self.cloud.validate_stroke(edits)
            self.cloud.set_stroke(edits)
            self.stroke = edits.model_dump()
            return dict(stroke=self.stroke)
        elif kind == 'marker':
            body = data['body']
            name = body['kind']
            motion = name in {'motion_stop','motion_resume'}
            if not self.sensor or not self.sensor.enabled or not self.sensor.append(dict(
                    kind='motion_marker' if motion else 'calibration_marker', received_ns=perf_counter_ns(),
                    **{'class':name}, input_clock=body.get('input_clock'))):
                raise ValueError('Метка не записана')
            return dict(marked=name)
        elif kind == 'lost' and self.peer:
            self.peer.drop()
            self.sensor.stream._dropped(self.sensor.stream._token)
            if self.started and self.cloud:
                self.live.tick()
                self.halt()
        elif kind == 'attach' and self.sensor:
            self.attach()
        elif kind == 'volume':
            if data['field'] == 'media_volume':
                self.live.media_volume = data['value']
            else:
                self.live.meter.volume = data['value']/100
        elif kind == 'halt':
            self.halt()
        elif kind == 'retire':
            self.halt()
            if self.cloud:
                # The final outstanding PUT may trigger *another* Stop/Flush at
                # timeout + horizon after its reply. The worker owns the outer deadline.
                while self.cloud._stop_pending():
                    await asyncio.sleep(.05)
                return self.cloud.stop_confirmed
            return True
        elif kind == 'snapshot':
            return self.drain()
        return None


def wire(value):
    return json.dumps(value, allow_nan=False, separators=(',', ':'))


async def message(raw):
    from js import reportErrorText
    try:
        return wire(await engine.message(json.loads(raw)))
    except Exception as exc:
        reportErrorText(str(exc) if isinstance(exc, (ValueError, HandyCloudError)) or
                        type(exc).__name__ == 'HTTPException' else type(exc).__name__)
        return ''


def start(raw):
    global engine
    engine = Engine(json.loads(raw))


def poll(render):
    engine.tick()
    if render and engine.started:
        return wire(engine.view())


def sample(raw, age):
    engine.sample(raw.to_py(), age)


def halt():
    engine.halt()


def guard(ready):
    if engine.cloud and engine.cloud.armed:
        if not ready:
            engine.halt()
        else:
            engine.live.handy_signal(engine.ticket, 'handy_heartbeat:20')
            challenge = engine.cloud.clock_challenge
            if challenge:
                engine.live.handy_signal(engine.ticket, 'handy_visible:'+challenge)
