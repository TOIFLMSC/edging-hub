import asyncio
from random import Random
from time import perf_counter

import pytest

from handy_fixture import MockHandy
from edging_hub.civet.capture import CivetCapture
from edging_hub.civet.detectors import Parameters
from edging_hub.civet.transport import SimulatedTransport
from edging_hub.live import Command, LiveGame
from edging_hub.store import Store

from test_session import preset, start


def test_sensor_confirmation_obeys_current_edge_window(tmp_path):
    p = preset("denial", edges=1, ruins=0, full=0, interval=80, rest=0)
    game, _ = start(tmp_path, p)
    game.use_civet_wait(True)
    assert game.advance(80)["phase"] == "countdown"
    window = game.edge_window
    assert game.civet_edge("before", window, at=80)["phase"] == "countdown"
    assert game.advance(92)["phase"] == "edge_ready"
    assert game.civet_edge("old", window-1, at=92)["phase"] == "edge_ready"
    hold = game.civet_edge("now", window, at=92)
    assert hold["phase"] == "edge_hold"
    assert game.civet_edge("duplicate", window, at=92)["seconds_left"] == hold["seconds_left"]


def test_hand_off_to_manual_keeps_yes_available(tmp_path):
    p = preset("denial", edges=1, ruins=0, full=0, interval=80, rest=0)
    game, _ = start(tmp_path, p)
    game.use_civet_wait(True)
    game.advance(81)
    state = game.civet_fallback(at=82)
    assert state["phase"] == "edge_ready" and state["bpm"] == 0
    assert game.civet_edge("after", game.edge_window, at=82)["phase"] != "edge_hold"
    assert game.handle("manual", "confirm_edge", at=83)["phase"] == "edge_hold"


@pytest.mark.parametrize('manual_first',[False,True])
def test_live_civet_confirmation_and_false_feedback(tmp_path,monkeypatch,manual_first):
    monkeypatch.setattr("edging_hub.session.Random", lambda: Random(4))

    async def scenario():
        clock = [perf_counter()]
        monkeypatch.setattr('edging_hub.live.perf_counter',lambda:clock[0])
        monkeypatch.setattr('edging_hub.live.perf_counter_ns',lambda:round(clock[0]*1e9))
        monkeypatch.setattr('edging_hub.civet.capture.perf_counter_ns',lambda:round(clock[0]*1e9))
        store = Store(tmp_path/'hub.db')
        p = preset("denial",edges=1,ruins=0,full=0,interval=80,rest=0)
        key = store.save(p)['id']
        transport = SimulatedTransport()
        capture = CivetCapture(tmp_path/'civet.db',transport)
        capture.stream.clock = lambda:round(clock[0]*1e9)
        await capture.stream.scan()
        await capture.stream.connect('simulated')
        capture.calibration.active['edge'] = {
            'id':'test-audit-revision','audit':'injected-only-in-test','device':'simulated','source':'simulator',
            'setup':{'with_handy':False},'parameters':Parameters(baseline_kpa=10).model_dump(),
            'purpose':'edge','algorithm':'fast',
        }
        capture.calibration.valid_audits.add('injected-only-in-test')
        capture.calibration.audited_contexts['injected-only-in-test'] = frozenset({'edge'})
        live = LiveGame(store,civet=capture)
        ticket = live.connect()
        live.command(Command(ticket=ticket,command_id='play',action='play',preset=key,civet_use='auto'))
        clock[0] += 81.05
        live.tick()
        assert live.state['phase']=='edge_ready'
        for _ in range(6):
            clock[0] += .101
            transport.connection.notify(bytes.fromhex('d001000000000000e80300000000000000'))
        clock[0] += .101
        transport.connection.notify(bytes.fromhex('d001000000000000380400000000000000'))
        if manual_first:
            live.command(Command(ticket=ticket,command_id='manual',action='confirm_edge',game=live.game.id))
        live.tick()
        assert live.state['phase']=='edge_hold'
        if manual_first:
            assert capture.last_automatic is None
        else:
            assert capture.last_automatic
            before = live.state.copy()
            feedback = Command(ticket=ticket,command_id='mark',action='civet_false_edge',game=live.game.id,
                               civet_candidate=capture.last_automatic)
            assert live.command(feedback)==before
            assert live.command(feedback)==before
            assert len(capture.false_marks)==1
        await capture.stream.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('cleared',[False,True])
def test_early_stop_requires_separate_clearance_and_does_not_rearm(tmp_path,monkeypatch,cleared):
    async def scenario():
        clock = [perf_counter()]
        monkeypatch.setattr('edging_hub.live.perf_counter',lambda:clock[0])
        monkeypatch.setattr('edging_hub.live.perf_counter_ns',lambda:round(clock[0]*1e9))
        store = Store(tmp_path/'hub.db')
        key = store.save(preset("denial",edges=1,ruins=0,full=0,interval=80))['id']
        transport = SimulatedTransport()
        capture = CivetCapture(tmp_path/'civet.db',transport)
        capture.stream.clock = lambda:round(clock[0]*1e9)
        await capture.stream.scan()
        await capture.stream.connect('simulated')
        capture.calibration.active['early'] = {
            'id':'early-audit-revision','audit':'mock','device':'simulated','source':'simulator',
            'setup':{'with_handy':True},'parameters':Parameters(baseline_kpa=10).model_dump(),
            'purpose':'early','algorithm':'fast',
        }
        capture.calibration.valid_audits.add('mock')
        if cleared:
            capture.calibration.motion_clearances.add(('early-audit-revision','early'))
        output = MockHandy()
        live = LiveGame(store,civet=capture,handy_output=output)
        live.command(Command(ticket=live.connect(),command_id='play',action='play',preset=key,civet_use='auto',handy=True))
        for _ in range(6):
            clock[0] += .101
            transport.connection.notify(bytes.fromhex('d001000000000000e80300000000000000'))
            live.tick()
        assert live.state['phase']=='play' and live.handy.armed
        clock[0] += .101
        transport.connection.notify(bytes.fromhex('d001000000000000380400000000000000'))
        live.tick()
        assert live.state['phase']==('paused' if cleared else 'play')
        assert live.handy.armed is not cleared
        if cleared:
            assert output.position is None and output.stops
        transport.connection.drop()
        await capture.stream.connect('simulated')
        clock[0] += .2
        live.tick()
        assert live.handy.armed is not cleared
        await capture.stream.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('lose_signal',[False,True])
def test_blind_handy_control_still_has_manual_wait_safety_deadline(tmp_path,monkeypatch,lose_signal):
    monkeypatch.setattr("edging_hub.session.Random", lambda: Random(4))

    async def scenario():
        clock = [perf_counter()]
        monkeypatch.setattr('edging_hub.live.perf_counter',lambda:clock[0])
        monkeypatch.setattr('edging_hub.live.perf_counter_ns',lambda:round(clock[0]*1e9))
        store = Store(tmp_path/'hub.db')
        key = store.save(preset("denial",edges=1,ruins=0,full=0,interval=80))['id']
        transport = SimulatedTransport()
        capture = CivetCapture(tmp_path/'civet.db',transport)
        capture.stream.clock = lambda:round(clock[0]*1e9)
        await capture.stream.scan()
        await capture.stream.connect('simulated')
        output = MockHandy()
        live = LiveGame(store,civet=capture,handy_output=output)
        owner = live.connect()
        live.command(Command(ticket=owner,command_id='play',action='play',preset=key,
                             civet_mode='service',civet_blind=True,handy=True))
        clock[0] += 80.5
        packet = bytes.fromhex('d001000000000000e80300000000000000')
        for _ in range(6):
            clock[0] += .101
            transport.connection.notify(packet)
        live.tick()
        assert live.state['phase']=='edge_ready' and live.handy.armed
        assert live.view(owner)['civet_motion'] is None
        if lose_signal:
            transport.connection.drop()
            live.tick()
        else:
            for _ in range(100):
                clock[0] += .101
                transport.connection.notify(packet)
                live.tick()
        assert not live.handy.armed
        assert live.state['phase']=='edge_ready' and live.state['civet_fallback']
        assert live.command(Command(ticket=owner,command_id='manual',action='confirm_edge',
                                    game=live.game.id))['phase']=='edge_hold'
        await capture.stream.close()
    asyncio.run(scenario())


def test_disconnected_civet_does_not_replace_the_regular_timer_and_scale_follows_device(tmp_path):
    async def scenario():
        transport = SimulatedTransport(devices=('a','b'))
        capture = CivetCapture(tmp_path/'civet.db',transport)
        capture.calibration.active['edge'] = {
            'id':'a-revision','audit':'test','device':'a','source':'simulator',
            'setup':{'with_handy':False},'parameters':Parameters(baseline_kpa=10).model_dump(),
            'purpose':'edge','algorithm':'fast',
        }
        capture.calibration.valid_audits.add('test')
        capture.calibration.audited_contexts['test'] = frozenset({'edge'})
        await capture.stream.scan()
        await capture.stream.connect('a')
        await capture.stream.close()
        capture.begin('game','battle',1,parameters={},use='auto')
        assert not capture.allowed('edge',handy=False) and capture.scale is None
        await capture.stream.connect('a')
        assert capture.scale['baseline_kpa']==10
        assert not capture.allowed('edge',handy=False,context='final-full')
        await capture.stream.connect('b')
        assert capture.scale is None and not capture.allowed('edge',handy=False)
        await capture.stream.close()
    asyncio.run(scenario())
