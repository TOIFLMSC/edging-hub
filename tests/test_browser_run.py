import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from random import Random
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient

from edging_hub import browser_run
from edging_hub.browser_engine import Engine, FetchCloud
from edging_hub.browser_run import Update, restore, synchronize
from edging_hub.handy_cloud import CloudAPI, CloudCredentials, HandyCloudUnconfirmed
from edging_hub.live import LiveGame
from edging_hub.session import Session
from edging_hub.store import Store
from tests.worker_fixture import build


def start(client, live, ticket):
    return client.post('/api/browser/start', json={
        'ticket':ticket, 'action':'play', 'preset':live.store.list()[0]['id'],
        'command_id':'one', 'ui_protocol':5,
    })


@pytest.mark.parametrize("kinds,reason,abandon,expected", [
    (["pressure"], "finished", False, "complete"),
    (["pressure", "signal_loss", "pressure"], "finished", False, "complete"),
    (["manual"], "finished", False, "incomplete"),
    (["pressure", "queue_overflow", "pressure"], "finished", False, "incomplete"),
    (["pressure"], "interrupted", False, "incomplete"),
    (["pressure"], "finished", True, "incomplete"),
])
def test_browser_recording_checks_previous_batches(kinds, reason, abandon, expected):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            ATTACH DATABASE ':memory:' AS sensor;
            CREATE TABLE sensor.recording(game_id, uid, mode, source, started_ns, ended_ns, status, reason);
            CREATE TABLE sensor.event(id INTEGER PRIMARY KEY, game_id, data);
        """)
        run = SimpleNamespace(mode="service")
        update = SimpleNamespace(game="current", rows=[], abandon=abandon)
        for i, kind in enumerate(kinds):
            row = {"kind": kind, "received_ns": i}
            if kind in ("queue_overflow", "signal_loss"):
                row.update(kind="gap", reason=kind)
            update.rows.append(row)
        browser_run.write_sensor(db, run, update, False)
        update.rows = [{"kind": "recording_end", "received_ns": len(kinds), "reason": reason}]
        browser_run.write_sensor(db, run, update, True)
        assert db.execute("SELECT status FROM sensor.recording").fetchone()[0] == expected


def test_retries_ordering_exclusive_restart_and_journal(tmp_path):
    app = build(tmp_path)
    live = app.state.live
    with TestClient(app,base_url='http://127.0.0.1',headers={'Origin':'http://127.0.0.1'}) as client, client.websocket_connect('ws://127.0.0.1/api/live/ws') as ws:
        ticket = ws.receive_json()['ticket']
        spec = start(client, live, ticket).json()
        assert not spec['device']
        assert start(client, live, live.connect()).status_code == 409
        assert client.post('/api/live', json={'ticket':ticket,'game':spec['game'],
                           'action':'claim','command_id':'next','ui_protocol':5}).status_code == 409
        engine = Engine(spec)
        with pytest.raises(ValueError, match="Handy"):
            asyncio.run(engine.message({"type":"stroke","stroke":{"lower":10,"upper":35}}))
        state = engine.command(dict(action='play', command_id='one', preset=live.preset, ui_protocol=5))
        assert live.state == state
        data = dict(access=spec['access'],game=spec['game'],seq=1,**engine.drain())
        sync = '/api/browser/sync'
        assert client.post(sync,json=data | dict(access='wrong')).status_code == 403
        assert client.post(sync,json=data | dict(seq=2)).status_code == 409
        assert client.post(sync,json=data).is_success
        assert client.post(sync,json=data).is_success
        restarted = LiveGame(live.store)
        restore(restarted)
        assert restarted.active() and restarted.browser_run.game == spec['game']
        assert restarted.view(restarted.connect())['browser_busy']
        engine.command(dict(action='stop_session',command_id='two',ui_protocol=5))
        update = Update(access=spec['access'],game=spec['game'],seq=2,**engine.drain())
        assert synchronize(restarted,None,update)['closed']
        assert synchronize(restarted,None,update)['closed']
        assert not restarted.active()
        events = live.store.result(spec['game'])['journal']
        assert sum(e['kind']=='finished' for e in events)==1
        assert sum(e['kind']=='started' for e in events)==1


def test_manual_session_without_sensor_journal(tmp_path, monkeypatch):
    app = build(tmp_path)
    live = app.state.live
    with TestClient(app, base_url='http://127.0.0.1', headers={'Origin':'http://127.0.0.1'}) as client:
        spec = start(client, live, live.connect()).json()
        monkeypatch.setattr(live.civet.log, "path", tmp_path / "missing" / "journal.db")
        update = Update(access=spec['access'], game=spec['game'], seq=1, rows=[], events=[])
        assert synchronize(live, None, update)['seq'] == 1
        restarted = LiveGame(live.store)
        restarted.civet = live.civet
        restore(restarted)
        restarted.browser_run.until = 0
        restarted.browser_run.expire()
        assert not restarted.active()


def test_restored_session_closes_prior_sensor_batch(tmp_path):
    app = build(tmp_path)
    live = app.state.live
    with TestClient(app, base_url='http://127.0.0.1', headers={'Origin':'http://127.0.0.1'}) as client:
        spec = start(client, live, live.connect()).json()
        rows = [dict(kind="pressure", received_ns=1), dict(kind="recording_end", received_ns=2, reason="finished")]
        update = Update(access=spec['access'], game=spec['game'], seq=1, rows=rows, events=[])
        assert synchronize(live, None, update)['seq'] == 1
        restarted = LiveGame(live.store)
        restarted.civet = live.civet
        restore(restarted)
        update.seq, update.rows = 2, []
        update.state = dict(restarted.state, phase="finished", reason="finished")
        assert synchronize(restarted, None, update)['closed']
        assert spec['game'] in restarted.civet.calibration.pending
        with closing(live.civet.log._connect()) as db:
            assert db.execute("SELECT status FROM recording WHERE game_id=?", (spec['game'],)).fetchone()[0] == "complete"
            assert live.civet.log._metadata(db, spec['game'])["clock"] == "browser_monotonic_ns"


def test_expired_reservation_cannot_be_reclaimed_by_old_tab(tmp_path, monkeypatch):
    app = build(tmp_path)
    live = app.state.live
    with TestClient(app,base_url='http://127.0.0.1',headers={'Origin':'http://127.0.0.1'}) as client:
        spec = start(client,live,live.connect()).json()
        now = live.browser_run.until + 1
        monkeypatch.setattr(browser_run,'time',type('Clock',(),dict(time=lambda:now)))
        live.tick()
        assert not live.active()
        assert live.store.result(spec['game'])['reason']=='interrupted'
        assert client.post('/api/browser/sync',json=dict(access=spec['access'],game=spec['game'],
                           seq=1,rows=[],events=[])).status_code==409


def test_cloud_grant_not_in_db_and_requires_quiet_end(tmp_path,monkeypatch):
    app = build(tmp_path)
    live = app.state.live
    monkeypatch.setattr(browser_run,'client_token',lambda *_:'fixture-client-only')
    with TestClient(app,base_url='http://127.0.0.1',headers={'Origin':'http://127.0.0.1'}) as client:
        ticket = live.connect()
        info = client.get('/api/handy').json()
        result=client.post('/api/browser/start',headers={'Origin':'http://127.0.0.1'},json=dict(
            ticket=ticket,action='play',preset=live.store.list()[0]['id'],command_id='p',ui_protocol=5,
            handy=True,handy_stroke=info['stroke'],handy_connection=info['connection_id']))
        assert result.is_success, result.status_code
        spec = result.json()
        assert spec['device']['token']=='fixture-client-only'
        assert 'fixture-application' not in result.text
        assert client.post('/api/handy/cloud/reconnect',json={}).status_code==409
        with closing(live.store.connect()) as db:
            dump=''.join(db.iterdump())
            assert not any(v in dump for v in [spec['access'],'fixture-client-only','fixture-device'])
        body = dict(access=spec['access'],game=spec['game'],abandon=True,seq=1,rows=[],events=[])
        assert not client.post('/api/browser/sync',json=body).json()['closed']
        assert live.active()
        assert client.post('/api/browser/sync',json=body | dict(seq=2,quiet=True)).json()['closed']
        assert not live.active()


def test_engine_parity_over_first_99_seconds(tmp_path):
    app = build(tmp_path)
    live = app.state.live
    with TestClient(app,base_url='http://127.0.0.1',headers={'Origin':'http://127.0.0.1'}) as client:
        spec = start(client,live,live.connect()).json()
        engine = Engine(spec)
        engine.command(dict(action='play',command_id='one',preset=live.preset,ui_protocol=5))
        preset,rev,cap = live.store.play_config(live.preset)
        other = Session.start(preset,Random(spec['seed']),store=Store(tmp_path/'reference.sqlite3'),
                              game_id=spec['game'],max_bpm=cap,
                              revision=rev,preset_id=live.preset)
        for i in range(1,100):
            a = engine.live.game.advance(i)
            b = other.advance(i)
            assert a == b
        assert json.dumps(engine.drain(),allow_nan=False)


def test_timeout_decode_in_shared_transport():
    with pytest.raises(HandyCloudUnconfirmed):
        CloudAPI.decode('/hsp/add',{'error':{'code':1002}},1.,1.5)


@pytest.mark.parametrize('failure,retry', [
    ('network', True), ('timeout', True), ('http_429', False), ('http_503', False),
    ('device_timeout', False), ('device_offline', False), ('json', False), ('size', False),
])
def test_browser_retries_only_transient_profile_reads(monkeypatch, failure, retry):
    from test_handy_cloud import ProMockCloud, prepare, sample

    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        await cloud.step()
        now[0] += .4
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        calls, diagnostics = [], []
        cloud.diagnostic = lambda *event: diagnostics.append(event)
        credentials = CloudCredentials(connection_key='private-connection', api_key='private-token')
        cloud.client = FetchCloud(credentials, cloud)

        async def request(method, path, headers, body, timeout):
            calls.append((path, timeout))
            assert timeout > 0
            if len(calls) == 1:
                if failure == 'json':
                    return SimpleNamespace(payload='private-token')
                if failure.startswith('device_'):
                    error = 1002 if failure == 'device_timeout' else 1001
                    return SimpleNamespace(payload=json.dumps({'error': {'code': error}}))
                return SimpleNamespace(failure=failure)
            result = await remote.request(method, path, json.loads(body) if body else None)
            return SimpleNamespace(payload=json.dumps({'result': result}))

        monkeypatch.setitem(sys.modules, 'js', SimpleNamespace(cloudRequest=request))
        await cloud.step()
        paths = [path for path, _ in calls]
        assert paths.count('/settings/slider') == 1 + retry
        assert paths.count('/hsp/add') == retry
        assert cloud.playing is retry
        assert any(event[:2] == ('settings_slider', failure) for event in diagnostics)
        assert 'private-' not in repr(diagnostics)

    asyncio.run(run())


@pytest.mark.parametrize('remaining', [.722, .847])
def test_independent_pro_watch_has_no_following_write_but_keeps_the_original_cutoff(monkeypatch, remaining):
    from test_handy_cloud import ProMockCloud, prepare, sample

    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        await cloud.step()
        cloud.stream.rtt = .4
        now[0] = cloud.stream.points[-1][0] - remaining
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        cloud.client = FetchCloud(CloudCredentials(connection_key='device', api_key='token'), cloud)
        events = []
        cloud.diagnostic = lambda *event: events.append(event)

        async def request(method, path, headers, body, timeout):
            result = await remote.request(method, path)
            if path == '/settings/slider':
                assert remaining * 1000 - 41 <= timeout <= remaining * 1000 - 39
                return SimpleNamespace(payload=json.dumps({'result':result}), budget=timeout-10)
            return SimpleNamespace(payload=json.dumps({'result':result}))

        monkeypatch.setitem(sys.modules, 'js', SimpleNamespace(cloudRequest=request))
        await cloud.check_active_stroke(periodic=True)
        watch, = [e for e in events if e[0] == 'profile_watch']
        assert watch[1] == 'ok' and watch[3] == pytest.approx(remaining * 1000 - 50, abs=1)
        assert cloud.client.timeout_ms('/settings/slider') == pytest.approx(remaining * 1000 - 540, abs=1)
        assert cloud.playing

    asyncio.run(run())


def test_browser_deadlines_follow_rtt_buffer_and_ownership():
    from test_handy_cloud import ProMockCloud, prepare

    async def run():
        now, _, cloud = await prepare(ProMockCloud())
        await cloud.step()
        client = FetchCloud(CloudCredentials(connection_key='device', api_key='token'), cloud)
        now[0] += .2
        assert client.timeout_ms('/hsp/add') > 1000
        assert client.timeout_ms('/settings/slider') > 1000
        baseline = client.timeout_ms('/hsp/add')
        client.rtt['/hsp/add'] = .45
        assert baseline < client.timeout_ms('/hsp/add') <= 1560
        cloud.stream.rtt = .24
        assert client.timeout_ms('/settings/slider') <= 1200
        now[0] += 1.35
        assert client.timeout_ms('/settings/slider') == 0
        assert 0 < client.timeout_ms('/hsp/add') <= 210
        cloud.lease_until = now[0] + .1
        assert 0 < client.timeout_ms('/hsp/add') <= 60
        cloud.stopping = True
        assert client.timeout_ms('/hsp/state') == 1000
        assert client.timeout_ms('/hsp/stop') == 1000
        assert client.timeout_ms('/hsp/flush') == 1000

    asyncio.run(run())


def test_retire_waits_for_recheck_after_a_late_failed_write():
    from edging_hub.handy_cloud import CloudHandy
    from tests.cloud_handy_fixture import MockCloud

    async def run():
        now = [100.]
        remote = MockCloud()
        cloud = CloudHandy(clock=lambda:now[0])
        cloud.client = remote
        engine = Engine.__new__(Engine)
        engine.cloud = cloud
        engine.halt = lambda:cloud.arm(False)
        cloud.stream = object()
        blocked = asyncio.Event()

        async def before(path):
            if path == '/hsp/play':
                await blocked.wait()
                raise HandyCloudUnconfirmed('lost')

        remote.before = before
        put = asyncio.create_task(cloud._motion_request('/hsp/play',{}))
        retiring = asyncio.create_task(engine.message(dict(type='retire')))
        await asyncio.sleep(0)
        now[0] += .9
        blocked.set()
        with pytest.raises(HandyCloudUnconfirmed):
            await put
        await cloud._stop_remote()
        now[0] = cloud.verify_at-.1
        await cloud.step()
        await asyncio.sleep(.07)
        assert not retiring.done()
        now[0] += .2
        await cloud.step()
        assert await asyncio.wait_for(retiring,1.)
        assert sum(path=='/hsp/stop' for _,path,_ in remote.calls)==2

    asyncio.run(run())
