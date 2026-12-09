from uuid import uuid4

from fastapi.testclient import TestClient

from edging_hub.app import create_app
from edging_hub.audio import Metronome
from edging_hub.handy import HandyPlayback, StrokeRange
from handy_fixture import MockHandy


def test_stroke_follows_full_cycles_and_rebounds_immediately():
    output = MockHandy()
    handy = HandyPlayback(StrokeRange(lower=20, upper=60), output)
    handy.arm(True)
    frame = {"moving": True, "ticks": [(0, 0, True), (1, 2, False), (2, 3, True), (3, 4, True)]}
    for at, position in [(0, 20), (0.5, 40), (1, 60), (1.5, 40), (2, 20), (2.5, 20), (3.5, 60)]:
        handy.sync(frame | {"clock": at})
        assert output.position == position
    handy.set_stroke(StrokeRange(lower=5, upper=15))
    assert output.position == 15 and output.stops == 0
    handy.set_stroke(StrokeRange(lower=70, upper=90))
    assert output.position == 70 and output.stops == 0
    handy.sync(frame | {"clock": 3.75})
    assert output.position == 80


def test_motion_follows_long_slots_and_emits_extremes_between_samples():
    output = MockHandy()
    handy = HandyPlayback(StrokeRange(lower=20, upper=60), output)
    meter = Metronome()
    meter.update("steady", 1, "play", 100)
    handy.arm(True)
    for elapsed, position in [(0, 20), (15, 40), (30, 60), (45, 40), (60, 20)]:
        handy.sync(meter.motion_frame(meter.first + elapsed))
        assert output.position == position

    handy.arm(True)
    output.moves.clear()
    meter.reset()
    meter.update("steady", 360, "play", 200)
    for step in range(9):
        handy.sync(meter.motion_frame(meter.first + step * .025))
    assert [point for point in output.moves if point in (20, 60)] == [20, 60, 20]


def test_stroke_commands_are_live_owned_persist_and_stop(tmp_path):
    url = "http://127.0.0.1:8764"
    path = tmp_path / "handy.db"
    output = MockHandy()
    with TestClient(create_app(path, handy_output=output), base_url=url) as client:
        def set_stroke(lower, upper, **auth):
            return client.put("/api/handy", json={"stroke": {"lower": lower, "upper": upper}, **auth})

        assert (set_stroke(60, 20).status_code, set_stroke(60, 60).status_code,
                set_stroke(-1, 60).status_code, set_stroke(20, 101).status_code) == (422, 422, 422, 422)
        assert set_stroke(20, 60).status_code == 200
        assert output.position is None

        preset = client.post("/api/presets", json=client.get("/api/defaults").json()).json()["id"]
        socket = "ws://127.0.0.1:8764/api/live/ws"
        headers = {"Origin": url}

        def command(action, **fields):
            return client.post("/api/live", json=dict(ticket=ticket, command_id=str(uuid4()), action=action, **fields))

        with client.websocket_connect(socket, headers=headers) as owner:
            ticket = owner.receive_json()["ticket"]
            started = command("play", preset=preset, handy=True)
            assert started.status_code == 200
            game = started.json()["id"]
            assert 20 <= output.position <= 60
            before = output.stops
            assert set_stroke(70, 90).status_code == 403
            assert set_stroke(70, 90, ticket=ticket, game="wrong").status_code == 409
            assert set_stroke(70, 90, ticket=ticket, game=game).json()["stroke"] == {"lower": 70, "upper": 90}
            assert 70 <= output.position <= 90 and output.stops == before
            assert command("pause", game=game).json()["phase"] == "paused"
            assert output.position is None
            set_stroke(25, 65, ticket=ticket, game=game)
            assert output.position is None
            assert command("resume", game=game).json()["phase"] == "warmup"
            assert 25 <= output.position <= 65
        assert output.position is None

        with client.websocket_connect(socket, headers=headers) as next_owner:
            ticket = next_owner.receive_json()["ticket"]
            assert command("claim", game=game).json()["phase"] == "paused"
            assert output.position is None
            assert command("resume", game=game).json()["phase"] == "warmup"
            assert 25 <= output.position <= 65
            assert command("handy_stop", game=game).json()["phase"] == "warmup"
            assert output.position is None
            command("pause", game=game)
            command("resume", game=game)
            assert output.position is None

    with TestClient(create_app(path), base_url=url) as client:
        assert client.get("/api/handy").json() == {"stroke": {"lower": 25, "upper": 65}, "mock": False}
