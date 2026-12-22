import asyncio
from random import Random
from time import perf_counter

import pytest

from edging_hub.civet.capture import CivetCapture
from edging_hub.civet.recordings import decode_recording
from edging_hub.civet.transport import SimulatedTransport
from edging_hub.live import Command, LiveGame
from edging_hub.store import Store
from test_civet_wave_zone import trace
from test_session import preset


def pressure(capture, i, value):
    capture.on_sensor_event(dict(kind="pressure", received_ns=i*100_000_000,
                                 local_seq=i, generation=1, quality="fresh", pressure_kpa=value))


@pytest.mark.parametrize("mode", ["battle", "service"])
def test_shadow_recording_uses_only_pressure_and_survives_phase_change(tmp_path, mode):
    async def scenario():
        capture = CivetCapture(tmp_path/"capture.db", SimulatedTransport())
        capture.begin("g", mode, 0, parameters={}, use="auto")
        for i in range(140):
            if i in (0, 120):
                capture.sync(dict(id="g", phase="edge_ready" if i == 0 else "edge_hold", elapsed=i/10),
                             handy=False, window=1)
            pressure(capture, i, trace(i))
        assert not capture.candidates and not capture.last_automatic
        capture.sync(dict(id="g", phase="finished", elapsed=14, reason="normal"), handy=False)
        _, rows = decode_recording(await capture.log.export("g"))
        signals = [r for r in rows if r["kind"] == "wave_observation"]
        if mode == "battle":
            assert not signals and "observer" not in rows[0]
            assert not any("wave_trace" in r or r["kind"] == "wave_v21_observation" for r in rows)
            return
        assert rows[0]["observer"] == "wave_v2"
        assert rows[0]["observers"] == ["wave_v2", "wave_v2_1"]
        assert [r["local_seq"] for r in rows if r["kind"] == "wave_v21_observation" and r["v2"]] == [
            r["local_seq"] for r in signals
        ]
        assert signals and all(s["phase"] == "edge_hold" for s in signals)
        assert all(s["received_ns"] == s["local_seq"]*100_000_000 for s in signals)
        assert not any(r["kind"] in {"decision", "candidate"} for r in rows)
    asyncio.run(scenario())


@pytest.mark.parametrize("cause", ["pause", "opt-out", "gap", "refill", "new session"])
def test_observation_never_bridges_an_interruption(tmp_path, cause):
    async def scenario():
        capture = CivetCapture(tmp_path/"capture.db", SimulatedTransport())
        capture.begin("first", "service", 0, parameters={})
        for i in range(120):
            pressure(capture, i, trace(i))
        game = "first"
        if cause == "pause":
            capture.sync(dict(id=game, phase="paused", elapsed=12), handy=False)
        elif cause == "opt-out":
            capture.change_recording(False)
        elif cause == "gap":
            capture.on_sensor_event(dict(kind="gap", received_ns=12_000_000_000))
        elif cause == "refill":
            capture.refill.state = "pump"
        else:
            capture.sync(dict(id=game, phase="finished", reason="normal", elapsed=12), handy=False)
            game = "second"
            capture.begin(game, "service", 12_000_000_000, parameters={})
        pressure(capture, 120, trace(120))
        if cause == "refill":
            capture.refill.state = "ready"
            capture.refill.settle.append((12_000_000_000, 20))
            capture.finish_refill()
        capture.change_recording(True)
        capture.sync(dict(id=game, phase="edge_ready", elapsed=12), handy=False)
        for i in range(121, 140):
            pressure(capture, i, trace(i))
        capture.sync(dict(id=game, phase="finished", reason="normal", elapsed=14), handy=False)
        _, rows = decode_recording(await capture.log.export(game))
        assert not [r for r in rows if r["kind"] in {"wave_observation", "wave_v21_observation"}]
    asyncio.run(scenario())


@pytest.mark.parametrize("db_failure", [True, False])
def test_service_ignores_timer_and_sensor_until_manual_confirmation(tmp_path, monkeypatch, db_failure):
    monkeypatch.setattr("edging_hub.session.Random", lambda: Random(4))

    async def scenario():
        now = [perf_counter()]
        monkeypatch.setattr("edging_hub.live.perf_counter", lambda: now[0])
        store = Store(tmp_path/"hub.db")
        plan = preset("denial", edges=1, ruins=0, full=0, interval=80, rest=0)
        plan.edge.auto_confirm = True
        key = store.save(plan)["id"]
        capture = CivetCapture(tmp_path/"civet.db", SimulatedTransport())
        await capture.stream.scan()
        await capture.stream.connect("simulated")
        live = LiveGame(store, civet=capture)
        ticket = live.connect()
        live.command(Command(ticket=ticket, command_id="start", action="play", preset=key,
                             civet_mode="service", civet_use="auto"))
        now[0] += 81.05
        live.tick()
        assert live.state["phase"] == "edge_ready" and not live.state["auto_confirm"]
        assert capture.run.use == "record"
        live.command(Command(ticket=ticket, command_id="timer", action="enable_edge_timer", game=live.game.id))
        for i in range(140):
            if i == 120 and db_failure:
                live.storage_failure()
            pressure(capture, i, trace(i))
        _, rows = decode_recording(await capture.log.export(live.game.id))
        if db_failure:
            assert live.view(ticket)["state"]["phase"] == "paused"
            assert capture.live_phase == "paused"
            assert not any(row["kind"] in {"wave_observation", "wave_v21_observation"} for row in rows)
            await capture.stream.close()
            return
        assert any(row["kind"] == "wave_observation" and row["phase"] == "edge_ready" for row in rows)
        now[0] += 14
        live.tick()
        assert live.state["phase"] == "edge_ready" and not live.state["auto_confirm"]
        assert not capture.last_automatic and not live.civet_hint
        live.command(Command(ticket=ticket, command_id="yes", action="confirm_edge", game=live.game.id))
        assert live.state["phase"] == "edge_hold"
        await capture.stream.close()
    asyncio.run(scenario())


def test_observer_failure_does_not_stop_raw_capture(tmp_path, monkeypatch):
    async def scenario():
        capture = CivetCapture(tmp_path/"capture.db", SimulatedTransport())
        capture.begin("g", "service", 0, parameters={})

        def fail(sample):
            raise RuntimeError("internal only")

        monkeypatch.setattr(capture.observer, "update", fail)
        for i in range(5):
            pressure(capture, i, 20)
        capture.sync(dict(id="g", phase="finished", elapsed=1, reason="normal"), handy=False)
        _, rows = decode_recording(await capture.log.export("g"))
        assert [r["kind"] for r in rows].count("wave_error") == 1
        assert [r["kind"] for r in rows].count("pressure") == 5
        assert not capture.candidates
    asyncio.run(scenario())


@pytest.mark.parametrize("cause", ["overflow", "storage"])
def test_journal_gap_restarts_observation(tmp_path, monkeypatch, cause):
    async def scenario():
        capture = CivetCapture(tmp_path/"capture.db", SimulatedTransport())
        capture.begin("g", "service", 0, parameters={})
        for i in range(120):
            pressure(capture, i, trace(i))
        if cause == "overflow":
            capture.log.capacity = 121  # Context and 120 pressure samples.
            pressure(capture, 120, trace(120))
        else:
            def unavailable(batch):
                raise OSError()
            with monkeypatch.context() as patch:
                patch.setattr(capture.log, "_commit", unavailable)
                await capture.log.flush()
            pressure(capture, 120, trace(120))
        await capture.log.flush()
        for i in range(121, 140):
            pressure(capture, i, trace(i))
        capture.sync(dict(id="g", phase="finished", reason="normal", elapsed=14), handy=False)
        meta, rows = decode_recording(await capture.log.export("g"))
        assert meta["status"] == "incomplete"
        assert [row["kind"] for row in rows].count("gap") == 1
        assert not any(row["kind"] in {"wave_observation", "wave_v21_observation"} for row in rows)
    asyncio.run(scenario())
