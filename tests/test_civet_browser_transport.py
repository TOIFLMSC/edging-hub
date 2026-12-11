from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from edging_hub.account_app import ACCOUNT_PROTOCOL, COOKIE, create_account_app
from edging_hub.accounts import Accounts
from edging_hub.app import create_app
from edging_hub.civet.browser import BrowserTransport
from edging_hub.civet.protocol import reporting_command
from edging_hub.live import GAME_UI_PROTOCOL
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
    assert socket.receive_json()["type"] == "ready"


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
            handshake(peer, ticket)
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
                ui_protocol=GAME_UI_PROTOCOL, handy=True))
            started.raise_for_status()
            feed(peer)
            assert output.moves and output.position is not None
            if loss == "silent":
                until(lambda: output.stops > 0)
                feed(peer)
                assert app.state.live.state["phase"] == "paused"
                assert not app.state.live.handy.armed and output.position is None
        until(lambda: output.stops > 0)
        assert app.state.live.state["phase"] == "paused"
        with client.websocket_connect(CIVET, headers=HEADERS) as replacement:
            handshake(replacement, ticket)
            feed(replacement)
            assert app.state.live.state["phase"] == "paused"
            assert not app.state.live.handy.armed and output.position is None
            assert app.state.live.view(ticket)["civet_handy_lost"]
