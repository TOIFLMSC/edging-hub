import asyncio
from random import Random
from time import perf_counter

import pytest
from fastapi import HTTPException

from handy_fixture import MockHandy
from edging_hub.civet.browser import BrowserConnection, BrowserHello
from edging_hub.civet.capture import CivetCapture
from edging_hub.civet.detectors import Parameters
from edging_hub.civet.refill import Refill
from edging_hub.civet.transport import SimulatedTransport
from edging_hub.handy_cloud import CloudHandy
from edging_hub.live import Command, LiveGame
from edging_hub.store import Store

from test_session import preset, start


def test_idle_civet_tick_skips_account_lookup_but_never_bypasses_authorization(tmp_path):
    capture = CivetCapture(tmp_path/'civet.db', SimulatedTransport())
    live = LiveGame(Store(tmp_path/'hub.db'), civet=capture)
    checks = []
    live.owner = live.connect(lambda: checks.append(1) or False)
    live.state = {'phase': 'edge_ready'}
    live.apply_civet(10.)
    assert not checks
    capture.candidates.append({'purpose': 'edge'})
    live.apply_civet(11.)
    assert checks == [1] and not capture.candidates
    capture.run = object()
    live.state['civet_wait'] = True
    live.apply_civet(12.)
    assert checks == [1, 1] and live.civet_wait_since is None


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


@pytest.mark.parametrize('blind,outcome', [
    (True,'signal'), (False,'signal'), (True,'limit'), (False,'limit'),
    (False,'confirm_edge'), (False,'E'), (False,'fault'), (False,'pause'), (False,'browser_loss'),
])
def test_handy_wait_safety_deadline(tmp_path,monkeypatch,blind,outcome):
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
                             civet_mode='service',civet_blind=blind,handy=True))
        clock[0] += 80.5
        packet = bytes.fromhex('d001000000000000e80300000000000000')
        for _ in range(6):
            clock[0] += .101
            transport.connection.notify(packet)
        live.tick()
        assert live.state['phase']=='edge_ready' and live.handy.armed
        if blind:
            assert live.view(owner)['civet_motion'] is None
        assert capture.run.use == 'record'
        deadline = live.civet_wait_since + 500
        for _ in range(150):
            clock[0] += .101
            transport.connection.notify(packet)
            live.tick()
        assert live.handy.armed and not live.state.get('civet_fallback')
        if outcome == 'browser_loss':
            live.civet_browser = True
            peer = transport.peer = BrowserConnection(None, BrowserHello(ticket=owner, device='fixture-civet'))
            live.civet_handy_link = (peer, capture.stream.gaps)
            peer.drop()
            transport.connection.drop()
            result = live.command(Command(ticket=owner,command_id='race',action='confirm_edge',game=live.game.id))
            assert result['phase']=='paused' and live.civet_handy_lost and not live.handy.armed
            await capture.stream.close()
            return
        if outcome == 'signal':
            transport.connection.drop()
            live.tick()
        else:
            if outcome == 'fault':
                cloud = CloudHandy(clock=lambda:clock[0])
                live.handy = live.handy_cloud = cloud
                cloud.fault_reason = 'lost'
                live.tick()
                assert live.state['phase']=='paused' and live.civet_wait_since + 500 == deadline
                cloud.fault_reason = None
                def check_arm(enabled, **kwargs):
                    assert not enabled
                monkeypatch.setattr(cloud, 'arm', check_arm)
            elif outcome == 'pause':
                live.apply('pause','pause')
            clock[0] = deadline - .7
            for _ in range(6):
                clock[0] += .101
                transport.connection.notify(packet)
            if outcome not in {'fault','pause'}:
                live.tick()
                assert live.handy.armed
            clock[0] = deadline + .001
            transport.connection.notify(packet)
            if outcome in {'confirm_edge','E'}:
                result = live.command(Command(ticket=owner,command_id='late',action=outcome,game=live.game.id))
                assert not live.handy.armed and result['phase']=='edge_hold'
                await capture.stream.close()
                return
            if outcome in {'fault','pause'}:
                live.apply('resume','resume',rearm_handy=outcome=='fault')
            else:
                live.tick()
        assert not live.handy.armed
        assert live.state['phase']=='edge_ready' and live.state['civet_fallback']
        assert capture.snapshot['handy_motion']['stop_reason'] == ('signal' if outcome=='signal' else 'wait_limit')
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


@pytest.mark.parametrize('with_handy', [False, True])
@pytest.mark.parametrize('stale_during_resume', [False, True])
def test_refill_freezes_game_and_ignores_pump_packets(tmp_path, monkeypatch, with_handy, stale_during_resume):
    async def scenario():
        clock = [perf_counter()]
        def elapsed_clock():
            return clock[0]

        def clock_ns():
            return round(clock[0] * 1e9)

        monkeypatch.setattr('edging_hub.live.perf_counter', elapsed_clock)
        monkeypatch.setattr('edging_hub.live.perf_counter_ns', clock_ns)
        monkeypatch.setattr('edging_hub.civet.capture.perf_counter_ns', clock_ns)
        transport = SimulatedTransport()
        capture = CivetCapture(tmp_path / 'civet.db', transport)
        capture.stream.clock = clock_ns
        await capture.stream.scan()
        await capture.stream.connect('simulated')
        store = Store(tmp_path / 'hub.db')
        key = store.save(preset('denial', edges=1, ruins=0, full=0, interval=80))['id']
        output = MockHandy() if with_handy else None
        live = LiveGame(store, civet=capture, handy_output=output)
        ticket = live.connect()
        live.command(Command(ticket=ticket, command_id='start', action='play', preset=key, handy=with_handy))
        game = live.game.id

        def sample(kpa, ticks=1):
            pressure = round(kpa * 100).to_bytes(2, 'little', signed=True)
            data = bytes.fromhex('d001000000000000') + pressure + bytes(7)
            for _ in range(ticks):
                clock[0] += .101
                transport.connection.notify(data)
                live.tick()

        sample(2, 20)
        sample(.3, 10)
        sample(2)
        assert live.state['phase'] == 'play'
        sample(.3, 31)
        assert live.refill_status() == 'pump' and live.state['phase'] == 'paused'
        assert live.state['bpm'] == 0
        if output:
            assert output.position is None and output.stops
        frozen = live.state['elapsed']
        resume = Command(ticket=ticket, game=game, command_id='resume', action='resume')
        with pytest.raises(HTTPException, match='стабильного давления'):
            live.command(resume)
        sample(4, 25)
        assert live.refill_status() == 'pump'
        assert not capture.samples and not capture.reference_samples
        done = Command(ticket=ticket, game=game, command_id='done', action='civet_refill_done')
        live.command(done)
        sample(.3, 83)
        assert live.refill_status() == 'pump' and live.state['elapsed'] == frozen
        live.command(done)
        assert live.refill_status() == 'pump'
        done = done.model_copy(update={'command_id':'done-retry'})
        live.command(done)
        sample(1, 15)
        sample(4)
        sample(1, 12)
        assert live.refill_status() == 'settling' and live.state['elapsed'] == frozen
        transport.connection.drop()
        live.tick()
        assert live.refill_status() == 'lost' and live.state['phase'] == 'paused'
        await capture.stream.connect('simulated')
        sample(1, 30)
        assert live.refill_status() == 'pump'
        live.command(done)
        assert live.refill_status() == 'pump'
        done = done.model_copy(update={'command_id':'done-after-drop'})
        live.command(done)
        if stale_during_resume:
            def delay_resume(**notice):
                if notice['action'] == 'resume':
                    clock[0] += .55
                capture.transition(**notice)
            live.game.on_transition = delay_resume
            sample(1, 21)
            if with_handy:
                live.command(resume)
            assert live.state['phase'] == 'paused' and not live.meter.frame(elapsed_clock())['moving']
            assert live.refill_status() == 'lost'
            if output:
                assert output.position is None
            live.game.on_transition = capture.transition
            sample(1, 12)
            live.command(done.model_copy(update={'command_id':'done-after-stale-resume'}))
            resume = resume.model_copy(update={'command_id':'resume-after-reconnect'})
        sample(1, 21)
        if with_handy:
            assert live.refill_status() == 'ready' and live.state['phase'] == 'paused'
            assert output.position is None
            live.command(resume)
        assert live.state['phase'] == 'play' and live.refill_status() is None
        assert live.state['elapsed'] == frozen
        assert capture.display_origin == 1
        await capture.stream.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('model', ['H01', 'H02', 'H02_pro'])
def test_unconfirmed_handy_stop_takes_priority_over_civet_link_loss(tmp_path, model):
    cloud = CloudHandy()
    cloud.device_version = ('4.0.0', model)
    capture = CivetCapture(tmp_path / 'civet.db', SimulatedTransport())
    live = LiveGame(Store(tmp_path / 'hub.db'), civet=capture, handy_cloud=cloud)
    live.handy_session = True
    capture.begin('game', 'battle', 0, parameters={}, with_handy=True)
    capture.refill.state = 'pump'
    cloud.stopping = True
    assert live.refill_status() == 'handy_stopping'
    cloud.stopping = False
    cloud.unconfirmed = True
    assert live.refill_status() == 'handy_unconfirmed'
    cloud.unconfirmed = False
    assert live.refill_status() == 'lost'


@pytest.mark.parametrize('phase', ['full_cooldown', 'ruin_recovery'])
def test_refill_monitors_cooldown_and_rejects_batched_outliers(phase):
    refill = Refill()

    def packet(ns, pressure):
        refill.update(dict(received_ns=ns, generation=1, quality='fresh', pressure_kpa=pressure), phase)

    for index in range(52):
        packet(index * 100_000_000, 2 if index < 21 else .3)
    assert refill.state == 'pump'
    refill.confirmed('owner')
    for index in range(52, 73):
        packet(index * 100_000_000, 1)
    assert refill.state == 'ready'
    packet(7_205_000_000, .1)
    assert refill.state == 'settling' and not refill.settle
    for index in range(73, 94):
        packet(index * 100_000_000, 1)
    assert refill.state == 'ready' and refill.finish() == 1
    for index in range(94, 125):
        packet(index * 100_000_000, .3)
    assert refill.state == 'pump'
