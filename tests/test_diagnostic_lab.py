"""Exercise the real browser routes with a local account and simulated devices."""
import asyncio
import json
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from edging_hub import browser_run, diagnostic_lab as lab
from edging_hub.account_app import ACCOUNT_PROTOCOL, COOKIE, create_account_app
from edging_hub.account_handy import AccountHandy
from edging_hub.accounts import Accounts
from edging_hub.browser_engine import Engine
from edging_hub.civet.browser import BrowserConnection, BrowserHello
from edging_hub.live import GAME_UI_PROTOCOL
from edging_hub.presets import Preset
from edging_hub.store import Store
from tests.worker_fixture import Pro, build
from edging_hub.handy_cloud import HandyCloudError

START = "/api/browser/start"
SYNC = "/api/browser/sync"
PERMIT = "/api/diagnostic/permit"


@pytest.fixture
def stand(tmp_path, monkeypatch):
    app = build(tmp_path)
    accounts = Accounts(tmp_path / "users")
    admin, _ = accounts.activate("admin", accounts.setup_file.read_text().strip(), "test password length")
    live = app.state.live
    auth = SimpleNamespace(active=True)
    monkeypatch.setattr(lab, "preview_enabled", lambda *_: True)
    monkeypatch.setattr(browser_run, "client_token", lambda *_: "simulated")

    async def authenticated(scope, receive, send):
        await app(dict(scope, auth_active=lambda: auth.active), receive, send)

    client = TestClient(authenticated, base_url="http://127.0.0.1", headers={"Origin": "http://127.0.0.1"})
    ticket = live.connect(lambda: auth.active)
    body = dict(ticket=ticket, scenario="smoke", handy=False, civet=False, ttl=10)
    command = dict(ticket=ticket, action="play", preset="diagnostic", ui_protocol=GAME_UI_PROTOCOL,
                   command_id="test")
    return SimpleNamespace(client=client, live=live, auth=auth, body=body, command=command,
                           accounts=accounts, admin=admin)


def grant(stand, **changes):
    response = stand.client.post(PERMIT, json=stand.body | changes)
    assert response.status_code == 200, response.text
    return {lab.HEADER: response.json()["permit"]}


def start(stand, headers, **changes):
    response = stand.client.post(START, headers=headers, json=stand.command | changes)
    assert response.status_code == 200, response.text
    spec = response.json()
    assert spec["diagnostic"] and spec["seed"] == 42
    return spec


def batch(stand, spec):
    return dict(ticket=stand.body["ticket"], game=spec["game"], access=spec["access"], seq=1,
                events=[], rows=[])


def test_only_preview_with_matching_origin(tmp_path, monkeypatch):
    origin = "https://stage.example.test"
    config = tmp_path / "diagnostics.json"
    config.write_text(json.dumps(dict(origin=origin, channel="-100123")))
    monkeypatch.setenv("PULL_CD_REVISION", "a" * 40)
    monkeypatch.setattr(lab, "Path", lambda _: tmp_path / "adapter.py")
    assert not lab.preview_enabled(origin, tmp_path)
    (tmp_path / "adapter.py").touch()
    assert lab.preview_enabled(origin, tmp_path)
    assert lab.diagnostic_channel(origin, tmp_path) == "-100123"
    assert not lab.preview_enabled("https://prod.example.test", tmp_path)
    config.write_text("{}")
    assert not lab.preview_enabled(origin, tmp_path)
    config.write_text(json.dumps(dict(origin=origin, channel="123")))
    assert not lab.diagnostic_channel(origin, tmp_path)
    monkeypatch.delenv("PULL_CD_REVISION")
    assert not lab.preview_enabled(origin, tmp_path)


def test_guest_and_missing_auth_denied(stand, monkeypatch):
    guest, code = stand.accounts.add("guest")
    stand.accounts.activate("guest", code, "guest test password")
    keys = AccountHandy(stand.accounts, None).for_account(guest.id)
    request = SimpleNamespace(scope={"auth_active": lambda: True})
    assert not lab.can_diagnose(request, keys, None, None)
    keys = AccountHandy(stand.accounts, None).for_account(stand.admin.id)
    assert lab.can_diagnose(request, keys, None, None)
    request.scope.clear()
    assert not lab.can_diagnose(request, keys, None, None)
    monkeypatch.setattr(lab, "preview_enabled", lambda *_: False)
    assert stand.client.get("/api/diagnostic").status_code == 404
    assert stand.client.post(PERMIT, json=stand.body).status_code == 404


def test_permit_authorization_and_one_use(stand, monkeypatch):
    client, live = stand.client, stand.live
    assert client.get("/api/diagnostic").json()["available"]
    assert client.post(PERMIT, json=stand.body | {"ttl": 91}).status_code == 422
    assert client.post(PERMIT, json=stand.body | {"scenario": "custom"}).status_code == 422
    assert client.post(PERMIT, json=stand.body | {"scenario": "media"}).status_code == 409
    assert client.post(START, json=stand.command).status_code == 409
    headers = grant(stand)
    other = live.connect(lambda: True)
    assert client.post(START, headers=headers, json=stand.command | {"ticket": other}).status_code == 403
    assert client.post(START, headers=headers, json=stand.command).status_code == 403
    headers = grant(stand)
    stand.auth.active = False
    assert client.get("/api/diagnostic").status_code == 403
    assert client.post(START, headers=headers, json=stand.command).status_code == 403
    stand.auth.active = True
    live.diagnostic_busy = lambda: True
    assert client.post(START, headers=headers, json=stand.command).status_code == 409
    assert client.post(PERMIT, json=stand.body).status_code == 409
    live.diagnostic_busy = lambda: False
    headers = grant(stand)
    expires = live.diagnostic_permit.expires
    monkeypatch.setattr(lab, "time", SimpleNamespace(monotonic=lambda: expires + 1))
    assert client.post(START, headers=headers, json=stand.command).status_code == 403


def test_worker_isolated_from_journals_and_recovery(stand):
    live, client = stand.live, stand.client
    headers = grant(stand)
    spec = start(stand, headers)
    assert not spec["target"] and not spec["preset"]["media"]["sources"]
    assert client.get("/api/live").json()["id"] is None
    assert client.post(PERMIT, json=stand.body).status_code == 409
    engine = Engine(spec)
    assert engine.command(stand.command) == live.state
    update = batch(stand, spec) | engine.drain()
    assert client.post(SYNC, json=update).status_code == 403
    assert client.post(SYNC, headers=headers, json=update | {"ticket": "wrong"}).status_code == 409
    assert client.post(SYNC, headers=headers, json=update | {"access": "wrong"}).status_code == 403
    assert client.post(SYNC, headers=headers, json=update | {"seq": 2}).status_code == 409
    ack = client.post(SYNC, headers=headers, json=update).json()
    assert 0 < ack["lease"] <= 4 and "metrics" in ack
    assert client.post(SYNC, headers=headers, json=update).json()["lease"] <= ack["lease"]
    engine.command(dict(action="stop_session", command_id="stop"))
    reply = client.post(SYNC, headers=headers, json=update | engine.drain() | {"seq": 2}).json()
    assert reply["closed"] and not live.active()
    assert client.post(START, headers=headers, json=stand.command).status_code == 403
    with closing(live.store.connect()) as db:
        for table in ("browser_game", "games", "game_events"):
            assert not db.execute(f"SELECT * FROM {table}").fetchall()
    assert not live.store.history()
    assert not live.civet.calibration.pending


def test_lease_and_ttl_do_not_allow_reclaim(stand, monkeypatch):
    clock = SimpleNamespace(now=100.)
    monkeypatch.setattr(browser_run, "time", SimpleNamespace(time=lambda: 1, monotonic=lambda: clock.now))
    headers = grant(stand, ttl=5)
    spec = start(stand, headers)
    update = batch(stand, spec)
    clock.now += 3
    assert stand.client.post(SYNC, headers=headers, json=update).json()["lease"] == 2
    clock.now += 2
    stand.live.tick()
    assert not stand.live.active()
    assert stand.client.post(SYNC, headers=headers, json=update | {"seq": 2}).status_code == 403
    headers = grant(stand)
    start(stand, headers)
    stand.live.disconnect(stand.body["ticket"])
    stand.live.tick()
    assert not stand.live.active()


def test_permit_cannot_follow_a_reconnected_handy(stand):
    cloud = stand.live.handy_cloud
    headers = grant(stand, handy=True)
    cloud.connection_id = "different-connection"
    command = stand.command | dict(handy=True, handy_connection=cloud.connection_id,
                                   handy_stroke=cloud.stroke.model_dump())
    assert stand.client.post(START, headers=headers, json=command).status_code == 409
    assert not stand.live.active()
    assert not stand.accounts.devices(stand.admin.id)[0].stop_pending


def test_permit_cannot_follow_a_replaced_sensor(stand, monkeypatch):
    live = stand.live
    def connect():
        peer = BrowserConnection(None, BrowserHello(ticket=stand.body["ticket"], device="fixture"))
        live.civet.stream.transport.peer = peer
        monkeypatch.setattr(live, "browser_civet_link", lambda ticket: (peer, 0))
        return peer
    connect()
    headers = grant(stand, civet=True)
    command = stand.command | dict(civet_browser_link=connect().binding(0))
    assert stand.client.post(START, headers=headers, json=command).status_code == 409
    assert not live.active()


@pytest.mark.parametrize("change", ["limit", "native", "missing", "partial"])
def test_diagnostic_refuses_changed_hardware_before_motion(stand, change):
    cloud = stand.live.handy_cloud
    if change == "partial":
        cloud.pro_slider = None
    spec = start(stand, grant(stand, handy=True), handy=True, handy_connection=cloud.connection_id,
                 handy_stroke=cloud.stroke.model_dump())
    remote = Pro()
    original = remote.request

    async def changed(method, path, body=None):
        reply = await original(method, path, body)
        if path == '/settings/slider' and change == 'partial':
            return dict(x_max_speed=800)
        if path == '/settings/slider' and change == 'limit':
            return reply | dict(x_max_speed=800)
        return reply

    if change == "native":
        remote.stroke_window.update(max=.95)
    if change == "missing":
        spec['device'].pop('hardware', None)
    remote.request = changed
    engine = Engine(spec, factory=lambda _: remote)
    with pytest.raises(HandyCloudError, match='профиль'):
        asyncio.run(engine.prepare())
    assert engine.motor is None and not engine.cloud.available
    assert not any(path in ('/hsp/add', '/hsp/play') for _,path,_ in remote.calls)


def test_handy_stop_guard_and_stroke(stand):
    client, live = stand.client, stand.live
    device = stand.accounts.devices(stand.admin.id)[0]
    headers = grant(stand, handy=True)
    spec = start(stand, headers, handy=True, handy_connection=live.handy_cloud.connection_id,
                 handy_stroke=live.handy.stroke.model_dump())
    update = batch(stand, spec) | dict(abandon=True, stroke={"lower": 30, "upper": 70})
    assert not client.post(SYNC, headers=headers, json=update).json()["closed"]
    assert stand.accounts.device(stand.admin.id, device.id).stop_pending
    assert client.post(SYNC, headers=headers, json=update | dict(seq=2, quiet=True)).json()["closed"]
    assert stand.accounts.device(stand.admin.id, device.id) == device


def test_civet_handoff_does_not_write_sensor_events(stand, monkeypatch):
    live = stand.live
    sensor = BrowserConnection(None, BrowserHello(ticket=stand.body["ticket"], device="fixture"))
    live.civet.stream.transport.peer = sensor
    monkeypatch.setattr(live, "browser_civet_link", lambda ticket: (sensor, 0))
    headers = grant(stand, civet=True)
    spec = start(stand, headers, civet_browser_link=sensor.binding(0))
    sensor.closed = True
    live.civet.stream.transport.peer = None
    live.tick()
    assert live.active()
    update = batch(stand, spec) | dict(abandon=True, rows=[{"kind": "sample", "received_ns": 1}])
    assert stand.client.post(SYNC, headers=headers, json=update).json()["closed"]
    assert not live.civet.calibration.pending
    assert not live.civet.log.active


@pytest.mark.parametrize("scenario", ["media", "history"])
def test_media_is_bound_to_dedicated_peer_and_account(stand, monkeypatch, scenario):
    account = SimpleNamespace(value="fixture")
    stand.live.diagnostic_account = lambda: account.value
    stand.live.diagnostic_media_available = lambda peer: peer == "-100123"
    monkeypatch.setattr(lab, "diagnostic_channel", lambda *_: "-100123")
    headers = grant(stand, scenario=scenario, ttl=65)
    account.value = "another"
    assert stand.client.post(START, headers=headers, json=stand.command).status_code == 409
    headers = grant(stand, scenario=scenario, ttl=65)
    spec = start(stand, headers)
    assert spec["preset"]["media"]["sources"] == ["tg:diagnostic:0"]
    media = spec["preset"]["media"]
    assert media["video_limit"] >= 900 and media["video_mode"] == "limited"
    assert media["gif_mode"] == "fixed" and media["gif_seconds"] == media["video_seconds"] == 5
    assert stand.live.browser_run.peer == "-100123"
    account.value = "third"
    stand.live.tick()
    assert not stand.live.active()


@pytest.mark.parametrize("handy", [False, True])
def test_channel_revocation_stops_renewal_and_the_player(stand, monkeypatch, handy):
    live = stand.live
    live.diagnostic_account = lambda: "fixture"
    live.diagnostic_media_available = lambda peer: True
    monkeypatch.setattr(lab, "diagnostic_channel", lambda *_: "-100123")
    headers = grant(stand, scenario="media", handy=handy)
    motor = dict(handy=True, handy_connection=live.handy_cloud.connection_id,
                 handy_stroke=live.handy.stroke.model_dump()) if handy else {}
    spec = start(stand, headers, **motor)
    monkeypatch.setattr(lab, "diagnostic_channel", lambda *_: "-100456")
    assert stand.client.post(SYNC, headers=headers, json=batch(stand, spec)).status_code == 409
    assert live.owner is None and live.active() == handy
    if handy:
        assert live.browser_run.retired
        assert stand.accounts.device(stand.admin.id, spec["device"]["id"]).stop_pending


def test_lost_handy_owner_keeps_pending_stop(stand, monkeypatch):
    clock = SimpleNamespace(now=100.)
    monkeypatch.setattr(browser_run, "time", SimpleNamespace(time=lambda: 1, monotonic=lambda: clock.now))
    live = stand.live
    device = stand.accounts.devices(stand.admin.id)[0]
    headers = grant(stand, handy=True)
    command = dict(handy=True, handy_connection=live.handy_cloud.connection_id,
                   handy_stroke=live.handy.stroke.model_dump())
    spec = start(stand, headers, **command)
    live.disconnect(stand.body["ticket"])
    live.tick()
    assert live.active() and not live.owner
    update = batch(stand, spec) | dict(abandon=True, quiet=True)
    assert stand.client.post(SYNC, headers=headers, json=update).status_code == 409
    clock.now += 22
    live.tick()
    assert not live.active()
    assert stand.accounts.device(stand.admin.id, device.id).stop_pending
    ticket = live.connect(lambda: True)
    # Disconnected devices now fail before issuance, not just at launch.
    assert stand.client.post(PERMIT, json=stand.body | {"ticket": ticket, "handy": True}).status_code == 409
    assert stand.client.post(START, headers=headers, json=stand.command | command | {"ticket": ticket}).status_code == 403
    assert stand.accounts.device(stand.admin.id, device.id).stop_pending


def test_shared_stand_and_revoked_web_session(tmp_path, monkeypatch):
    monkeypatch.setattr(lab, "preview_enabled", lambda *_: True)
    (tmp_path / "browser-cloud.json").write_text("{}")
    accounts = Accounts.prepare(tmp_path)
    password = "test password length"
    admin, admin_cookie = accounts.activate("admin", accounts.setup_file.read_text().strip(), password)
    guest, code = accounts.add("guest")
    guest, guest_cookie = accounts.activate("guest", code, password)
    preset = Store(accounts.profile_path(guest) / "hub.sqlite3").save(Preset(name="Guest"))
    app = create_account_app(accounts)

    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost"}) as client:
        def login(cookie):
            client.cookies.clear()
            client.cookies.set(COOKIE + "_80", cookie)

        def socket(name):
            return client.websocket_connect("ws://localhost/api/live/ws", subprotocols=[ACCOUNT_PROTOCOL + name])

        login(admin_cookie)
        with socket("admin") as owner:
            ticket = owner.receive_json()["ticket"]
            body = dict(ticket=ticket, scenario="smoke", handy=False, civet=False, ttl=30)
            command = dict(ticket=ticket, action="play", preset="diagnostic", ui_protocol=GAME_UI_PROTOCOL,
                           command_id="test")
            stand = SimpleNamespace(client=client, body=body, command=command)
            headers = grant(stand)
            login(guest_cookie)
            assert client.get("/api/diagnostic").status_code == 403
            with socket("guest") as other:
                guest_cmd = dict(command, ticket=other.receive_json()["ticket"], preset=preset["id"])
                spec = client.post(START, json=guest_cmd).json()
                login(admin_cookie)
                assert client.post(START, headers=headers, json=command).status_code == 409
                assert client.post(PERMIT, json=body).status_code == 409
                login(guest_cookie)
                update = dict(game=spec["game"], access=spec["access"], seq=1, events=[], rows=[], abandon=True)
                assert client.post(SYNC, json=update).json()["closed"]
                login(admin_cookie)
                assert client.post(START, headers=headers, json=command).status_code == 403
                headers = grant(stand)
                spec = start(stand, headers)
                login(guest_cookie)
                assert client.post(START, json=guest_cmd).status_code == 409
                login(admin_cookie)
                assert client.post(SYNC, headers=headers, json=batch(stand, spec) | {"abandon": True}).json()["closed"]
                headers = grant(stand)
                assert client.post("/api/auth/logout", json={}).is_success
                login(accounts.login(admin.username, password)[1])
                assert client.post(START, headers=headers, json=command).status_code == 403
                assert client.post(PERMIT, json=body).status_code == 403


def test_tempo_changes_during_first_24_seconds(stand):
    spec = start(stand, grant(stand, scenario="tempo", ttl=65))
    engine = Engine(spec)
    initial = engine.command(stand.command)
    frames = [engine.live.game.advance(second) for second in range(1, 25)]
    assert any(f["pattern"] != initial["pattern"] or f["bpm"] != initial["bpm"] for f in frames)
    assert all(f["bpm"] <= f["tempo_cap"] <= spec["cap"] for f in frames)


def test_unfinished_game_blocks_even_after_restart(stand):
    headers = grant(stand)
    store = stand.live.store
    store.record_game("interrupted", {"phase": "play"}, [], plan={})
    assert not stand.live.active()
    assert stand.client.get("/api/diagnostic").json()["busy"]
    assert stand.client.post(START, headers=headers, json=stand.command).status_code == 409
    assert stand.client.post(PERMIT, json=stand.body).status_code == 409
    with closing(store.connect()) as db:
        assert db.execute("SELECT reason FROM games WHERE id='interrupted'").fetchone() == (None,)
