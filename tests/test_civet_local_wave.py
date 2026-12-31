"""Only synthetic pressure. Browser time must not depend on server delivery."""
import asyncio
import json
from pathlib import Path
from shutil import which
from struct import pack
import subprocess

import pytest

from edging_hub.civet.browser import BrowserConnection, BrowserHello, BrowserTransport
from edging_hub.civet.capture import CivetCapture
from edging_hub.civet.recordings import decode_recording
from edging_hub.civet.wave_zone import ZoneDetector
from test_civet_browser_transport import D0
from test_civet_wave_zone import point, trace


def test_local_wave_parity():
    if not which("node"):
        pytest.skip("Node is required for cross-runtime replay")
    fixtures = []
    for base in (9, 20, 28):
        for smooth in (False, True):
            fixtures.append([[i * 100, trace(i, base, smooth=smooth)] for i in range(160)])
        fixtures.append([[i * 100, base + (.02*(-1)**i if i < 120 else min(.125, (i-119)*.035))]
                         for i in range(165)])
    fixtures += [[[t + (500 if t >= 12800 else 0), p] for t, p in fixtures[-1]],
                 [[i*100, round(trace(i), 2)] for i in range(150)],
                 [[i*100, 12 + (i >= 115)] for i in range(180)]]
    script = """
import {LocalWave} from './edging_hub/web/civet-wave.js';
import {readFileSync} from 'node:fs';
console.log(JSON.stringify(JSON.parse(readFileSync(0,'utf8')).map(rows=>{
  const detector=new LocalWave();
  return rows.map(([t,p])=>detector.update(t,p));
})));
"""
    output = subprocess.run([which("node"), "--input-type=module", "-e", script],
                            cwd=Path(__file__).resolve().parents[1], text=True, input=json.dumps(fixtures),
                            capture_output=True, check=True, timeout=15)
    for rows, browser in zip(fixtures, json.loads(output.stdout), strict=True):
        detector = ZoneDetector()
        for i, ((at, p), observed) in enumerate(zip(rows, browser, strict=True)):
            if i and at - rows[i-1][0] >= 500:
                detector.reset()
            detector.update(point(i, p, ns=at*1_000_000))
            expected = detector.trace
            assert observed == dict(status=expected['status'], v2=expected['v2'], v21=expected['v21'],
                                    held=expected.get('held_ms', 0)), (at, p, expected)


def test_delayed_browser_frames_are_diagnostic_only(tmp_path):
    async def scenario():
        cap = CivetCapture(tmp_path/"log.db", BrowserTransport())
        peer = BrowserConnection(None, BrowserHello(ticket="t", device="d", timing=True, local=True))
        clock = [0]
        stream = cap.stream
        stream.clock = lambda: clock[0]
        stream._token = token = object()
        stream.state = "waiting"
        await peer.subscribe(lambda raw, timing: stream._receive(token, raw, timing))
        cap.begin("g", "service", 1, parameters={})
        def send(i, callback, arrival, echo):
            clock[0] = arrival*1_000_000
            packet = pack("!IdIHBdBBH", i, callback, 0, 0, 4, echo/1000, 8, 2, 400)+D0
            assert peer.accept_frame({"bytes":packet})
        for i in range(1, 6):
            peer.uplink(i/10, cap)
            send(i, i*100, i*100+50, i*100)
        assert stream.state == "streaming" and peer.ack == 5
        assert cap.samples and 'browser' not in cap.samples[-1]
        stream.poll(999_000_000)
        assert stream.state == 'streaming'
        stream.set_baseline(7.9, tolerance_kpa=.2)
        assert stream.state == 'waiting'
        stream.poll(1_000_000_000)
        assert stream.state == 'stale'
        # Five delayed packets arrive spaced out. They cannot refill the readiness window.
        for i in range(6,11):
            peer.uplink(i/10, cap)
            send(i, i*100, i*100+500, i*100)
        assert stream.gaps == 1 and stream.state == 'stale' and not cap.samples and not cap.candidates
        # A fabricated echo or browser burst cannot make the stream fresh either.
        send(11, 1100, 1600, 1599)
        for i in range(12,17):
            peer.uplink((i+5)/10, cap)
            send(i, 1200+i, i*100+550, i*100+500)
        assert stream.state == 'waiting'
        for i in range(17,21):
            peer.uplink((i+5)/10, cap)
            send(i, i*100-400, i*100+550, i*100+500)
        assert stream.state == 'streaming'
        # A packet younger than 500 ms can still predate recording consent.
        cap.change_recording(False)
        peer.uplink(2.60, cap)
        cap.change_recording(True)
        cap.record_from_ns = 2_650_000_000
        send(21, 1700, 2700, 2600)
        peer.uplink(2.7, cap)
        send(22, 1800, 2800, 2700)
        assert "echo_ns" not in cap.samples[-1]
        _, rows = decode_recording(await cap.log.export('g'))
        recorded = [r['browser']['seq'] for r in rows if r['kind']=='pressure']
        assert 21 not in recorded and 22 in recorded
        backlog = [r for r in rows if r['kind']=='browser_backlog']
        assert len(backlog)==5 and all(r['browser']['age_bound_ms']==500 for r in backlog)
        assert backlog[0]['browser']['wave']==dict(status='rejected',v2=False,v21=True,held_ms=400)
        assert not any(r['kind'].startswith('wave_') for r in rows)

    asyncio.run(scenario())
