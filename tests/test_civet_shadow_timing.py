"""Service-only trace. Synthetic pressure and browser times only."""

import asyncio
from struct import pack

import pytest

from edging_hub.civet.browser import BrowserConnection, BrowserHello, BrowserTransport
from edging_hub.civet.capture import CivetCapture
from edging_hub.civet.recordings import decode_recording
from edging_hub.civet.transport import SimulatedTransport
from test_civet_browser_transport import D0
from test_civet_observer import pressure
from test_civet_wave_zone import trace


def frame(seq, ms):
    return pack("!IdIHB", seq, ms, 5, 0, 4) + D0


def test_callback_clock_is_advisory_and_distinguishes_bursts(tmp_path):
    async def scenario():
        cap = CivetCapture(tmp_path/"c.db", BrowserTransport())
        peer = BrowserConnection(None, BrowserHello(ticket="t", device="d", timing=True))
        clock = [0]
        stream = cap.stream
        stream.clock = lambda: clock[0]
        stream._token = token = object()
        stream.state = "waiting"
        await peer.subscribe(lambda raw, timing: stream._receive(token, raw, timing))
        cap.begin("g", "service", 0, parameters={})
        for i, (callback, arrival) in enumerate([(0,0),(100,100),(200,200),(300,300),(400,400),
                                                  (500,1020),(600,1021),(1220,1641)],1):
            clock[0] = arrival * 1_000_000
            assert peer.accept_frame({"bytes":frame(i,callback)})
        _, rows = decode_recording(await cap.log.export("g"))
        samples = [r for r in rows if r["kind"] == "pressure"]
        assert len(samples) == 8 and all(r["pressure_kpa"] == 7.9 for r in samples)
        assert [r["reason"] for r in rows if r["kind"] == "gap"] == ["stale","stale"]
        assert samples[5]["received_ns"] == 1020000000
        assert samples[5]["quality"] == "stabilizing"
        assert samples[5]["browser"]["interval_ms"] == 100
        assert samples[5]["browser"]["server_interval_ms"] == 620
        assert samples[5]["browser"]["indicator"] == "fresh"
        assert samples[-1]["browser"]["interval_ms"] == 620
        assert samples[-1]["browser"]["seq"] == 8
        assert "browser" not in stream.status()["sample"]
    asyncio.run(scenario())


@pytest.mark.parametrize("raw",[D0,frame(1,float("nan")),frame(1,-1),frame(0,2),frame(1,2)+bytes(64)])
def test_bad_timing_frame_does_not_reach_listener(raw):
    peer = BrowserConnection(None, BrowserHello(ticket="t", device="d", timing=True))
    peer.listener = lambda *_: pytest.fail("Malformed packet delivered")
    assert not peer.accept_frame({"bytes":raw})


@pytest.mark.parametrize("interrupt", [False, True])
def test_plateau_without_lead_requires_continuity(tmp_path, interrupt):
    async def scenario():
        cap = CivetCapture(tmp_path/"log.db", SimulatedTransport())
        cap.begin("g", "service", 0, parameters={})
        for i in range(139):
            if interrupt and i == 128:
                cap.on_sensor_event(dict(kind="gap", received_ns=i*100_000_000, reason="stale"))
            value = .02*(-1)**i if i < 120 else min(.125,(i-119)*.035)
            pressure(cap, i, 20+value)
        _, rows = decode_recording(await cap.log.export("g"))
        samples = [r for r in rows if r["kind"] == "pressure"]
        assert len(samples) == 139
        assert samples[0]["wave_trace"]["status"] == "warmup"
        assert any("approach" in r["wave_trace"].get("smooth_blockers",[]) for r in samples[120:])
        assert not [r for r in rows if r["kind"] == "wave_observation"]
        hits = [r for r in rows if r["kind"] == "wave_v21_observation"]
        if interrupt:
            assert not hits and samples[-1]["wave_trace"]["status"] == "warmup"
        else:
            assert hits and hits[0]["held_ms"] >= 400 and not hits[0]["v2"]
        assert not cap.candidates and not cap.last_automatic
    asyncio.run(scenario())


def test_legacy_decision_has_priority_when_only_one_event_fits(tmp_path):
    async def scenario():
        cap = CivetCapture(tmp_path/"bounded.db", SimulatedTransport())
        cap.log.capacity = 130  # Context, samples 0..127 and one decision.
        cap.begin("g", "service", 0, parameters={})
        for i in range(128):
            pressure(cap, i, trace(i))
        cap.sync(dict(id="g", phase="finished", reason="normal", elapsed=13), handy=False)
        metadata, rows = decode_recording(await cap.log.export("g"))
        assert metadata["status"] == "incomplete"
        assert [r["kind"] for r in rows[-4:]] == [
            "pressure", "wave_observation", "gap", "recording_end"
        ]
        assert rows[-4]["wave_trace"]["v21"] and rows[-2]["reason"] == "queue_overflow"
    asyncio.run(scenario())
