"""Exclusive browser games. Only snapshots and an append-only journal cross the network."""
import asyncio
from contextlib import closing
from functools import lru_cache
from hashlib import sha256
from http.client import HTTPSConnection
from io import BytesIO
import json
from pathlib import Path
from random import Random
import secrets
import sqlite3
import time
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr

from .deployment import game_start
from .handy import StrokeRange
from .handy_cloud import HandyCloudError
from .live import Command, GAME_UI_PROTOCOL
from .presets import Preset
from .session import Session

# A browser must stop writing well before an abandoned reservation can be reclaimed.
LEASE_SECONDS = 120
RESERVE_SECONDS = 150
TOKEN_SECONDS = 8 * 3600
SOURCES = ('audio browser_engine dialogue handy handy_cloud live presets schedule session store '
           'civet/browser civet/calibration civet/capture civet/detectors civet/late civet/protocol '
           'civet/recordings civet/refill civet/stream civet/transport civet/wave civet/wave_zone').split()


@lru_cache(1)
def engine_zip():
    base = Path(__file__).parent
    out = BytesIO()
    with ZipFile(out, 'w', ZIP_DEFLATED) as archive:
        for package in ('edging_hub', 'edging_hub/civet'):
            archive.writestr(package+'/__init__.py', '')
        for file in [s+'.py' for s in SOURCES] + ['dialogue.json']:
            archive.writestr('edging_hub/'+file, (base/file).read_bytes())
    return out.getvalue()


def client_token(config, origin, key):
    # Only a temporary, device-restricted token leaves the server. Never log this URL.
    try:
        secret = json.loads(config.read_bytes())['authentication_key']
        params = urlencode(dict(to=key, origin=origin, ttl=TOKEN_SECONDS))
        with closing(HTTPSConnection('www.handyfeeling.com', timeout=8)) as client:
            client.request('GET', '/api/handy-rest/v3/auth/token/issue?'+params,
                           headers={'Authorization':'Bearer '+secret})
            response = client.getresponse()
            token = json.loads(response.read(65536))['result']['token'] if response.status == 200 else None
            if isinstance(token, str) and token:
                return token
    except Exception:
        pass
    raise HTTPException(503, 'Handy Cloud не выдал временный доступ. Проверьте ключ приложения на сервере.')


def digest(secret):
    return sha256(secret.get_secret_value().encode()).hexdigest()


class Update(BaseModel):
    game: str = Field(max_length=64)
    access: SecretStr = Field(max_length=128)
    ticket: str | None = Field(default=None, max_length=100)
    seq: int = Field(ge=1, le=2**53)
    rows: list[dict] = Field(max_length=2000)
    events: list[dict] = Field(max_length=2000)
    state: dict | None = None
    locked: bool = True
    stroke: StrokeRange | None = None
    abandon: bool = False
    quiet: bool = False
    more: bool = False
    unconfirmed: bool = False


class Reservation:
    def __init__(self, live, key, state, plan, until, device):
        self.live, self.game, self.until, self.device = live, key, until, device
        self.locked = True
        self.mode = plan['civet_mode']
        live.browser_run = self
        live.game = SimpleNamespace(id=key)
        live.preset = plan['preset_id']
        live.name = plan['preset']['name']
        live.media = Preset.model_validate(plan['preset']).media
        live.state = state
        live.handy_selected = False
        live.handy_session = False
        live.handy_reconnect = None

    def view(self):
        return dict(available=False, control=False, browser_busy=True, preset=self.live.preset,
                    state=None, beat=None, name=self.live.name, media_settings={})

    def release(self):
        live = self.live
        if self.device and live.handy_cloud:
            # A surviving server-side connection must never bypass the saved-stop check.
            if live.handy_cloud.device_id == self.device and live.access_revoked:
                live.handy_cloud.disconnect()
        live.browser_run = live.owner = live.game = live.state = None
        live.preset = live.media = live.start_command = None
        live.access_revoked = False
        live.meter.reset()

    def expire(self):
        if time.time() < self.until:
            return
        self.live.access_revoked = True
        with closing(self.live.store.connect()) as db, db:
            db.execute("UPDATE browser_game SET closed=1 WHERE game=?", (self.game,))
            db.execute("UPDATE games SET reason='interrupted',state=json_set(state,'$.reason','interrupted',"
                       "'$.phase','finished') WHERE id=? AND reason IS NULL", (self.game,))
        if self.live.civet:
            with closing(self.live.civet.log._connect()) as db, db:
                db.execute("UPDATE recording SET status='incomplete',reason='interrupted' "
                           "WHERE game_id=? AND status='open'",(self.game,))
        self.release()


def restore(live):
    with closing(live.store.connect()) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS browser_game (
          game TEXT PRIMARY KEY, capability TEXT NOT NULL, until REAL NOT NULL, device TEXT,
          seq INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0)""")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS browser_single ON browser_game(closed) WHERE closed=0")
        result = db.execute("SELECT game,state,plan,until,device FROM browser_game JOIN games ON id=game "
                            "WHERE closed=0").fetchone()
    if result:
        game, state, plan, until, device = result
        Reservation(live, game, json.loads(state), json.loads(plan), until, device).expire()


def write_sensor(db, run, update, closing_game):
    # Both journals and the idempotency cursor commit together. Never replay into a live stream.
    key = update.game
    existing = db.execute("SELECT status FROM sensor.recording WHERE game_id=?", (key,)).fetchone()
    if not existing and update.rows:
        stamp = update.rows[0]['received_ns']
        db.execute("INSERT INTO sensor.recording VALUES(?,?,?,?,?,NULL,'open',NULL)",
                   (key, str(uuid4()), run.mode, 'web-bluetooth', stamp))
    db.executemany("INSERT INTO sensor.event(game_id,data) VALUES(?,?)",
                   ((key,json.dumps(r,allow_nan=False)) for r in update.rows))
    if closing_game:
        last = db.execute("SELECT data FROM sensor.event WHERE game_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        if last:
            row = json.loads(last[0])
            complete = row.get('kind') == 'recording_end' and not update.abandon
            db.execute("UPDATE sensor.recording SET status=?,ended_ns=?,reason=? WHERE game_id=?",
                       ('complete' if complete else 'incomplete', row['received_ns'],row.get('reason','interrupted'),key))


def synchronize(live, keys, update):
    run = live.browser_run
    key = update.game
    now = time.time()
    if len(update.model_dump_json()) > 2_000_000:
        raise HTTPException(413, 'Слишком большой пакет')
    with closing(live.store.connect()) as db, db:
        if live.civet:
            db.execute('ATTACH DATABASE ? AS sensor',(str(live.civet.log.path),))
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT capability,seq,closed,until FROM browser_game WHERE game=?", (key,)).fetchone()
        if not row or not secrets.compare_digest(row[0],digest(update.access)) or live.access_revoked:
            raise HTTPException(403, 'Нет доступа к этой сессии')
        if row[1] == update.seq:
            return dict(seq=row[1],closed=bool(row[2]),lease=max(0, row[3]-now-30))
        if not run or run.game != key or row[2] or row[1]+1 != update.seq or row[3] <= now:
            raise HTTPException(409, 'Сессия сменилась или нарушен порядок синхронизации')
        state = update.state or live.state
        if (state.get('id') != key or not isinstance(state.get('phase'),str)
                or not isinstance(state.get('elapsed'), (int,float)) or not isinstance(state.get('counts'), dict)
                or any(type(r.get('received_ns')) is not int or not 0 <= r['received_ns'] < 2**63
                       or not isinstance(r.get('kind'), str) for r in update.rows)):
            raise HTTPException(422,'Ошибка журнала игры')
        if update.abandon:
            state = dict(state, phase='finished', reason='interrupted')
        done = state['phase']=='finished' and not update.more and (
            not run.device or update.quiet or update.unconfirmed)
        if live.civet:
            write_sensor(db,run,update,done)
        if update.stroke and run.device and live.handy.stroke != update.stroke:
            live.handy.validate_stroke(update.stroke)
            keys.accounts.update_device(keys.account_id,run.device,stroke=update.stroke)
            live.handy.set_stroke(update.stroke)
        db.execute("UPDATE games SET state=?,reason=? WHERE id=?",
                   (json.dumps(state,allow_nan=False),state.get('reason') if done else None,key))
        db.executemany("INSERT INTO game_events(game,data) VALUES(?,?)",
                       ((key,json.dumps(e,allow_nan=False)) for e in update.events))
        db.execute("UPDATE browser_game SET seq=?,until=?,closed=? WHERE game=?",
                   (update.seq,now+RESERVE_SECONDS,done,key))
    run.until, run.locked = now+RESERVE_SECONDS, update.locked
    if done:
        if live.civet and run.mode == 'service':
            live.civet.calibration.pending.add(key)
        if run.device and update.quiet:
            keys.mark_motion(run.device,False)
        elif run.device:
            live.access_revoked = True
        run.release()
    else:
        live.state = state
        if update.ticket in live.tickets:
            live.owner = update.ticket
    return dict(seq=update.seq,closed=done,lease=LEASE_SECONDS)


def browser_router(live, keys, connecting, root, managed, origin):
    routes = APIRouter(prefix="/api/browser")
    config = root/'browser-cloud.json'
    restore(live)
    live.browser_available = config.is_file()

    @routes.get('/engine')
    async def code():
        return Response(engine_zip(), media_type='application/zip')

    @routes.post('/start')
    async def start(cmd: Command, request: Request):
        if not live.browser_available or cmd.action!='play' or cmd.ui_protocol!=GAME_UI_PROTOCOL:
            raise HTTPException(409,'Обновите вкладку игры')
        if cmd.ticket not in live.tickets or live.active() or live.browser_run or connecting.locked():
            raise HTTPException(409,'Игра уже запущена или вкладка устарела')
        if cmd.civet_mode=='service' and not (live.civet and cmd.civet_browser_link and live.store.settings().civet_recording):
            raise HTTPException(409,'Подключите Civet и включите запись')
        async with connecting:
            cloud, device, access = live.handy_cloud, None, None
            if cmd.handy:
                if not keys or not cloud or not cloud.available:
                    raise HTTPException(409,'Подключите Handy в настройках')
                live.validate_handy_selection(cmd)
                device = keys.selected()
                if not device or device.id != cloud.device_id or device.stop_pending:
                    raise HTTPException(409,'Проверьте выбранное устройство')
                connection = keys.accounts.device_key(keys.account_id,device.id)
                token = await asyncio.to_thread(client_token,config,origin or request.headers['origin'],connection)
                if not request.scope.get('auth_active',lambda: True)() or cmd.ticket not in live.tickets:
                    raise HTTPException(403,'Вкладка недоступна')
                if keys.selected() != device or not cloud.available or cloud.armed:
                    raise HTTPException(409,'Выбранное устройство изменилось')
                live.validate_handy_selection(cmd)
                access = dict(id=device.id,model=device.model,limit=device.max_bpm,key=connection,
                              token=token,stroke=cloud.stroke.model_dump())
            with game_start(root,managed):
                if live.active() or live.browser_run:
                    raise HTTPException(409,'Уже идёт сессия')
                try:
                    preset, revision, cap = live.store.play_config(cmd.preset)
                except KeyError:
                    raise HTTPException(404,'Генератор не найден') from None
                if access:
                    cap = min(cap,cloud.maximum_bpm)
                seed, secret = secrets.randbits(52), secrets.token_urlsafe(32)
                until = time.time()+RESERVE_SECONDS
                class Start:
                    def record_game(self, key, state, events, *, plan):
                        with closing(live.store.connect()) as db, db:
                            db.execute("INSERT INTO browser_game(game,capability,until,device) VALUES(?,?,?,?)",
                                       (key,digest(SecretStr(secret)),until,device.id if device else None))
                            db.execute("INSERT INTO games(id,plan,state) VALUES(?,?,?)",
                                       (key,json.dumps(plan),json.dumps(state)))
                            db.executemany("INSERT INTO game_events(game,data) VALUES(?,?)",
                                           ((key,json.dumps(e)) for e in events))
                        self.plan = plan
                store = Start()
                sensor = live.browser_civet_peer()
                if bool(sensor) != bool(cmd.civet_browser_link) or (sensor and (
                        sensor.closed or sensor.ticket != cmd.ticket or
                        sensor.link_id != cmd.civet_browser_link.partition(':')[0])):
                    raise HTTPException(409,'Переподключите Civet перед стартом')
                if device:
                    keys.mark_motion(device.id,True)
                game = Session.start(preset,Random(seed),store=store,max_bpm=cap,preset_id=cmd.preset,
                                     revision=revision,civet_mode=cmd.civet_mode)
                state = game.public_state()
                Reservation(live,game.id,state,store.plan,until,device.id if device else None)
                live.owner = cmd.ticket
                target = (live.repost_target.model_dump() | {'selection':live.repost_selection}
                          if live.repost_target else None)
                return dict(game=game.id,seed=seed,revision=revision,cap=cap,access=secret,lease=LEASE_SECONDS,
                            preset=store.plan['preset'], settings=live.store.settings().model_dump(mode='json'),
                            sensor=sensor.device.fingerprint if sensor else None,device=access,target=target,
                            profiles=live.civet.calibration.active if sensor else {},
                            audits=live.civet.calibration.audited_contexts if sensor else {},
                            clearances=live.civet.calibration.motion_clearances if sensor else [],
                            token_seconds=TOKEN_SECONDS)

    @routes.post('/sync')
    async def sync(update: Update):
        try:
            return synchronize(live,keys,update)
        except (ValueError,HandyCloudError) as exc:
            raise HTTPException(422,'Проверьте журнал и границы хода') from exc
        except sqlite3.OperationalError as exc:
            raise HTTPException(503,'Сохранение временно недоступно') from exc
    return routes
