from fastapi.testclient import TestClient
import sqlite3

from edging_hub.app import create_app
from edging_hub.live import GAME_UI_PROTOCOL, Command, LiveGame
from edging_hub.presets import Preset
from edging_hub.store import Store


def test_web_assets_must_revalidate_including_conditional_responses(tmp_path):
    with TestClient(create_app(tmp_path / 'web.db'), base_url='http://127.0.0.1:8764') as client:
        for path in ('/', '/game.js', '/presets.js', '/game.css'):
            first = client.get(path)
            assert first.status_code == 200 and first.headers.get('cache-control') == 'no-cache'
            cached = client.get(path, headers={'If-None-Match': first.headers['etag']})
            assert cached.status_code == 304 and cached.headers.get('cache-control') == 'no-cache'


def test_browser_game_start_and_claim_reject_ui_without_browser_metronome(tmp_path):
    url = 'http://127.0.0.1:8764'
    socket = 'ws://127.0.0.1:8764/api/live/ws'
    with TestClient(create_app(tmp_path / 'live.db'), base_url=url) as client:
        key = client.post('/api/presets', json=client.get('/api/defaults').json()).json()['id']
        headers = {'Origin': url}
        with client.websocket_connect(socket, headers=headers) as owner:
            ticket = owner.receive_json()['ticket']
            command = dict(ticket=ticket, action='play', command_id='play', preset=key)
            outdated = client.post('/api/live', json=command, headers=headers)
            assert outdated.status_code == 409 and 'Обновите вкладку' in outdated.json()['detail']
            assert client.post('/api/live', json=command | {'ui_protocol': 4}, headers=headers).status_code == 409
            assert client.get('/api/live').json()['preset'] is None
            state = client.post('/api/live', json=command | {'ui_protocol': GAME_UI_PROTOCOL}, headers=headers)
            assert state.status_code == 200
        with client.websocket_connect(socket, headers=headers) as viewer:
            command = dict(ticket=viewer.receive_json()['ticket'], action='claim', command_id='claim',
                           game=state.json()['id'])
            assert client.post('/api/live', json=command, headers=headers).status_code == 409
            claimed = client.post('/api/live', json=command | {'ui_protocol': GAME_UI_PROTOCOL}, headers=headers)
            assert claimed.status_code == 200 and claimed.json()['phase'] == 'paused'


def test_two_tabs_rotation_and_journal(tmp_path):
    url = "http://127.0.0.1:8764"
    with TestClient(create_app(tmp_path/"live.db"),base_url=url) as client:
        preset = client.get("/api/defaults").json()
        preset["full"]["count"] = [1,1]
        preset["final"] = dict(full=100,ruin=0,denial=0)
        key = client.post("/api/presets",json=preset).json()["id"]
        def send(ticket, action, **fields):
            return client.post("/api/live",json=dict(ticket=ticket,action=action,**fields))
        def connect():
            return client.websocket_connect("ws://127.0.0.1:8764/api/live/ws",headers={"Origin":url})
        with connect() as viewer:
            watch = viewer.receive_json()["ticket"]
            with connect() as owner:
                old = owner.receive_json()["ticket"]
                state = send(old,"play",preset=key,command_id="start").json()
                game = state["id"]
                assert send(watch,"play",preset=key,command_id="second").status_code == 409
                assert send(watch,"R",game=game,command_id="foreign").status_code == 403
                assert send(watch,"shown",game=game,command_id="foreign-media").status_code == 403
                assert send(old,"shown",game=game,command_id="local-file").status_code == 200
                assert send(old,"shown",game=game,command_id="local-file").status_code == 200
                assert send(old,"pause",game=game,command_id="pause").json()["phase"] == "paused"
                assert send(old,"resume",game=game,command_id="active-on-close").json()["phase"] == "warmup"
            assert send(old,"resume",game=game,command_id="stale").status_code == 403
            assert send(old,"shown",game=game,command_id="stale-media").status_code == 403
            assert send(watch,"claim",game=game,command_id="claim").json()["phase"] == "paused"
            send(watch,"resume",game=game,command_id="resume")
            state = send(watch,"O",game=game,command_id="early").json()
            assert state["phase"] == "question" and state["bpm"] == 0
            assert not {"targets","remaining","nominal","final","due"}.intersection(state)
            assert send(watch,"end",game=game,command_id="end").json()["reason"] == "player_stopped"
            log = client.get("/api/history/"+game).json()["journal"]
            assert log[-1]["kind"] == "finished"
            assert sum(e["kind"]=="media_shown" for e in log) == 1


def test_library_finishes_only_the_session_it_displayed(tmp_path):
    url = 'http://127.0.0.1:8764'
    with TestClient(create_app(tmp_path / 'live.db'), base_url=url) as client:
        key = client.post('/api/presets', json=client.get('/api/defaults').json()).json()['id']
        with client.websocket_connect('ws://127.0.0.1:8764/api/live/ws', headers={'Origin': url}) as owner:
            ticket = owner.receive_json()['ticket']
            command = dict(ticket=ticket, action='play', command_id='start', preset=key)
            first = client.post('/api/live', json=command).json()['id']
        assert client.get('/api/live').json() == {'preset': key, 'id': first}
        path = '/api/live/' + first + '/finish'
        assert client.post(path, json={}, headers={'Origin': 'https://example.org'}).status_code == 403
        assert client.post(path, json={}, headers={'Origin': url}).status_code == 200
        archived = client.get('/api/history/' + first).json()
        assert archived['reason'] == 'player_stopped' and archived['journal'][-1]['kind'] == 'finished'
        assert 'final' not in archived
        with client.websocket_connect('ws://127.0.0.1:8764/api/live/ws', headers={'Origin': url}) as owner:
            second = client.post('/api/live', json=command | {
                'ticket': owner.receive_json()['ticket'], 'command_id': 'next'}).json()['id']
            assert client.post(path, json={}, headers={'Origin': url}).status_code == 409
            assert client.get('/api/live').json()['id'] == second


def test_driver_recovers_paused_after_transient_write_failure(tmp_path,monkeypatch):
    clock = [100.]
    monkeypatch.setattr("edging_hub.live.perf_counter", lambda: clock[0])
    store = Store(tmp_path/"recover.db")
    key = store.save(Preset(interval=(1,1), warmup_enabled=False))["id"]
    live = LiveGame(store)
    ticket = live.connect()
    game = live.command(Command(ticket=ticket,action="play",command_id="start",preset=key))["id"]
    write = store.record_game
    def fail(*args,**kwargs):
        raise sqlite3.OperationalError("database locked")
    monkeypatch.setattr(store,"record_game",fail)
    clock[0] += 1
    live.tick()
    assert live.view(ticket)["state"]["phase"] == "paused"
    assert not live.view(ticket)["beat"]["moving"]
    monkeypatch.setattr(store,"record_game",write)
    clock[0] += 4
    live.tick()
    assert live.state["phase"] == "paused" and live.state["elapsed"] == 0
    live.command(Command(ticket=ticket,action="resume",game=game,command_id="resume"))
    clock[0] += 2
    live.tick()
    assert live.state["elapsed"] == 2


def test_disconnect_stops_manual_ruin_clock_even_when_pause_is_locked(tmp_path, monkeypatch):
    clock = [100.]
    monkeypatch.setattr("edging_hub.live.perf_counter", lambda: clock[0])
    store = Store(tmp_path / "ruin-disconnect.db")
    key = store.save(Preset())["id"]
    live = LiveGame(store)
    ticket = live.connect()
    game = live.command(Command(ticket=ticket, action="play", command_id="start", preset=key))["id"]
    clock[0] += 2
    live.command(Command(ticket=ticket, action="R", command_id="ruin", game=game))
    assert live.view(ticket)["state"]["actions"] == []
    live.disconnect(ticket)
    clock[0] += 30
    live.tick()
    replacement = live.connect()
    claimed = live.command(Command(ticket=replacement, action="claim", command_id="claim", game=game))
    assert (claimed["phase"], claimed["elapsed"], claimed["actions"]) == ("paused", 2, ["resume"])
    resumed = live.command(Command(ticket=replacement, action="resume", command_id="resume", game=game))
    assert resumed["phase"] == "ruin_manual" and resumed["counts"]["ruin"] == 0
    clock[0] += 12
    live.tick()
    assert live.state["counts"] == {"edge": 1, "ruin": 1, "full": 0}
