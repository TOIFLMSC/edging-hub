import asyncio
from time import monotonic, sleep

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from edging_hub.account_app import ACCOUNT_PROTOCOL, COOKIE, create_account_app
from edging_hub.accounts import Accounts
from edging_hub.app import create_app
from edging_hub.civet.browser import BrowserConnection, BrowserHello, BrowserTransport
from edging_hub.civet.capture import CivetCapture
from edging_hub.civet.protocol import RESET_BASELINE, reporting_command
from edging_hub.civet.stream import Sample
from edging_hub.civet.transport import SimulatedTransport
from edging_hub.handy_cloud import CloudHandy
from edging_hub.live import Command, GAME_UI_PROTOCOL, LiveGame
from edging_hub.presets import Preset
from edging_hub.store import Store
from tests.handy_fixture import MockHandy

ORIGIN = "https://hub.example.test"
CIVET = "wss://hub.example.test/api/civet/ws"
LIVE = "wss://hub.example.test/api/live/ws"
HEADERS = {"origin": ORIGIN}
PASSWORD = "browser transport fixture password"
D0 = bytes.fromhex("d001000000000000160300000000000000")


def handshake(socket, ticket):
    socket.send_json({"ticket":ticket, "device":"fixture-civet"})
    opening = socket.receive_json()
    assert opening["type"] == "open"
    socket.send_json({"id":opening["id"], "ok":True, "battery":72})
    writing = socket.receive_json()
    assert writing["type"] == "write"
    assert bytes(writing["data"]) == reporting_command(True)
    socket.send_json({"id":writing["id"], "ok":True})
    ready = socket.receive_json()
    assert ready["type"] == "ready"
    return ready["link_id"]


def feed(socket):
    for _ in range(7):
        socket.send_bytes(D0)
        sleep(.09)


def until(check):
    deadline = monotonic() + 4
    while not check():
        assert monotonic() < deadline
        sleep(.025)


def test_civet_socket_rejects_anonymous_foreign_origin_and_other_accounts(tmp_path):
    accounts = Accounts.prepare(tmp_path)
    _, owner = accounts.activate("admin", accounts.setup_file.read_text().strip(), PASSWORD)
    _, code = accounts.add("guest")
    _, guest = accounts.activate("guest", code, PASSWORD)
    with TestClient(create_account_app(accounts, public_origin=ORIGIN), base_url=ORIGIN) as client:
        for cookie, protocol, origin in ((None, "admin", ORIGIN), (owner, "admin", "https://other.example.test"),
                                         (guest, "guest", ORIGIN)):
            client.cookies.clear()
            if cookie:
                client.cookies.set(COOKIE + "_443", cookie)
            with pytest.raises(WebSocketDisconnect) as error, client.websocket_connect(
                    CIVET, headers={"origin":origin}, subprotocols=[ACCOUNT_PROTOCOL + protocol]):
                pytest.fail("Unauthorized browser Civet socket")
            assert error.value.code == 1008
        client.cookies.set(COOKIE + "_443", owner)
        with client.websocket_connect(CIVET, headers=HEADERS, subprotocols=[ACCOUNT_PROTOCOL + "admin"]) as peer:
            peer.send_json({"ticket":"unknown-ticket", "device":"fixture-civet"})
            with pytest.raises(WebSocketDisconnect) as error:
                peer.receive_json()
            assert error.value.code == 1008


@pytest.mark.parametrize("loss", ["silent", "disconnect"])
def test_browser_civet_game_loses_handy_and_does_not_restart_on_recovery(tmp_path, loss):
    path = tmp_path / "hub.sqlite3"
    preset = Store(path).save(Preset(name="Civet fixture", warmup_enabled=False))
    output, transport = MockHandy(), BrowserTransport()
    app = create_app(path, public_origin=ORIGIN, handy_output=output, civet_transport=transport)
    with TestClient(app, base_url=ORIGIN) as client, client.websocket_connect(LIVE, headers=HEADERS) as live:
        ticket = live.receive_json()["ticket"]
        with client.websocket_connect(CIVET, headers=HEADERS) as peer:
            expected_link = handshake(peer, ticket)
            feed(peer)
            data = client.get("/api/civet").json()
            assert data["source"] == "web-bluetooth" and data["sample"]["pressure_kpa"] == 7.9
            assert data["battery"] == 72
            with client.websocket_connect(LIVE, headers=HEADERS) as other:
                other_ticket = other.receive_json()["ticket"]
                assert client.post("/api/civet/disconnect", json={"ticket":other_ticket},
                                   headers=HEADERS).status_code == 403
                wrong_tab = client.post("/api/live", headers=HEADERS, json=dict(
                    ticket=other_ticket, action="play", command_id="other", preset=preset["id"],
                    ui_protocol=GAME_UI_PROTOCOL, handy=True))
                assert wrong_tab.status_code == 409
            started = client.post("/api/live", headers=HEADERS, json=dict(
                ticket=ticket, action="play", command_id="play", preset=preset["id"],
                ui_protocol=GAME_UI_PROTOCOL, handy=True, civet_browser_link=expected_link))
            started.raise_for_status()
            feed(peer)
            assert output.moves and output.position is not None
            if loss == "silent":
                until(lambda: output.stops > 0)
                feed(peer)
                assert app.state.live.state["phase"] == "paused"
                assert not app.state.live.handy.armed and output.position is None
        until(lambda: output.stops > 0 and transport.peer is None and app.state.live.state["phase"] == "paused")
        with client.websocket_connect(CIVET, headers=HEADERS) as wrong:
            wrong.send_json({"ticket":ticket, "device":"different-civet"})
            assert wrong.receive_json()["type"] == "error"
        with client.websocket_connect(CIVET, headers=HEADERS) as replacement:
            handshake(replacement, ticket)
            feed(replacement)
            assert app.state.live.state["phase"] == "paused"
            assert not app.state.live.handy.armed and output.position is None
            assert app.state.live.view(ticket)["civet_handy_lost"]


@pytest.mark.parametrize("source", ["browser", "native"])
def test_clock_guard_rechecks_sensor_between_game_ticks(tmp_path, source):
    store = Store(tmp_path / "hub.sqlite3")
    preset = store.save(Preset(name="Clock test", warmup_enabled=False))
    transport = BrowserTransport() if source == "browser" else SimulatedTransport()
    capture = CivetCapture(tmp_path / "civet.sqlite3", transport)
    cloud = CloudHandy()
    live = LiveGame(store, handy_cloud=cloud, civet=capture)
    ticket = live.connect()
    live.command(Command(ticket=ticket, action="play", command_id="play", preset=preset["id"]))
    live.handy_selected = True
    if source == "browser":
        peer = transport.peer = BrowserConnection(None, BrowserHello(ticket=ticket, device="fixture-civet"))
        live.civet_handy_link = (peer, capture.stream.gaps)
    capture.stream.state = "streaming"
    capture.stream.sample = Sample(capture.stream.clock(), 1, 1, 7.9, "fresh")
    context = live.clock_context()
    assert context and cloud.check_clock_context(context)
    if source == "browser":
        peer.drop()
    else:
        capture.stream.generation += 1
    assert not cloud.check_clock_context(context)


@pytest.mark.parametrize("rearming", [False, True])
def test_previous_resume_cannot_use_recovered_civet_generation(tmp_path, rearming):
    store = Store(tmp_path / "hub.sqlite3")
    preset = store.save(Preset(name="Civet fixture", warmup_enabled=False))
    transport = BrowserTransport()
    capture = CivetCapture(tmp_path / "civet.sqlite3", transport)
    cloud = CloudHandy()
    cloud.client = object()
    cloud.connection_id = "fixture-cloud"
    live = LiveGame(store, handy_cloud=cloud, civet=capture)
    ticket = live.connect()
    live.command(Command(ticket=ticket, action="play", command_id="play", preset=preset["id"]))
    live.apply("pause", "pause")
    live.handy_session = True
    live.civet_handy_lost = True
    peer = transport.peer = BrowserConnection(None, BrowserHello(ticket=ticket, device="fixture-civet"))
    capture.stream.state = "streaming"
    capture.stream.sample = Sample(capture.stream.clock(), 1, 1, 7.9, "fresh")
    if rearming:
        attempt = live.begin_handy_reconnect(ticket, live.game.id, live.handy_reconnect_version)
        attempt.connection_id = cloud.connection_id
    else:
        cloud.armed = True
        live.handy_selected = True
        live.civet_handy_link = (peer, capture.stream.gaps)
    expected = peer.binding(capture.stream.gaps)
    capture.stream.gaps += 1
    capture.stream.sample = Sample(capture.stream.clock(), 2, 2, 7.9, "fresh")
    if not rearming:
        live.tick()
    with pytest.raises(HTTPException, match="Поток Civet изменился"):
        live.command(Command(ticket=ticket, game=live.game.id, action="resume", command_id="old-resume",
                             handy=rearming, handy_stroke=cloud.stroke, handy_connection=cloud.connection_id,
                             civet_browser_link=expected))
    assert live.state["phase"] == "paused" and not cloud.armed
    live.tick()
    assert live.handy_reconnect is None


def test_unanswered_gatt_write_drops_the_sensor_link():
    class Socket:
        async def send_json(self, payload):
            assert payload["type"] == "write"

    async def scenario():
        peer = BrowserConnection(Socket(), BrowserHello(ticket="test-ticket", device="fixture-civet"))
        closed = []
        peer.on_disconnect = lambda: closed.append(True)
        with pytest.raises(TimeoutError):
            await peer.write(RESET_BASELINE)
        assert peer.closed and closed == [True]

    asyncio.run(scenario())
