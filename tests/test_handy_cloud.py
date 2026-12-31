import asyncio
import json
from random import Random

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from edging_hub.account_handy import AccountHandy
from edging_hub.accounts import Accounts
from edging_hub.app import create_app
from edging_hub.audio import Metronome, TempoRamp
from edging_hub.handy import StrokeRange
from edging_hub.handy_cloud import (
    CLOUD_DEVICE_TIMEOUT, HANDY_ENVELOPES, HORIZON, LEASE, CloudAPI, CloudCredentials, CloudHandy, HandyCloudError,
    HandyCloudUnavailable, HandyCloudUnconfirmed, NativeStroke, Recovery, StrokeEnvelope, beat_slots,
    plan_cycle_splice, position_at,
    trajectory,
    trajectory_vertices,
)
from edging_hub.live import Command, LiveGame
from edging_hub.presets import Preset, SettingsInput
from edging_hub.session import Session
from edging_hub.store import Store
from cloud_handy_fixture import MockCloud
from test_session import preset as session_preset


def sample(at, stop_at=None):
    return {'moving': True, 'clock': at, 'stop_at': stop_at,
            'ticks': [(i, 100. + i, True) for i in range(8)]}


async def prepare(remote=None):
    now = [100.]
    if remote is None:
        remote = MockCloud()
    cloud = CloudHandy(client_factory=lambda _: remote, clock=lambda: now[0])
    await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
    assert not remote.playing
    cloud.arm(True)
    cloud.heartbeat()
    cloud.sync(sample(now[0]))
    return now, remote, cloud


def test_cloud_replaces_future_points_on_stroke_edit_and_honors_timed_cutoff():
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        assert remote.playing and max(p['t'] for p in remote.points) <= HORIZON * 1000
        play = next(body for _, path, body in remote.calls if path == '/hsp/play')
        assert play['add']['tail_point_stream_index'] == len(play['add']['points']) - 1
        old_points = cloud.stream.points
        cloud.set_stroke(StrokeRange(lower=45, upper=50))
        now[0] = 100.40
        cloud.heartbeat()
        cloud.sync(sample(now[0], stop_at=101.))
        await cloud.step()
        assert remote.playing and remote.calls[-1][1] == '/hsp/play'
        assert remote.calls[-1][2]['start_time'] == 400
        assert remote.calls[-1][2]['add']['flush'] is True
        assert sum(path == '/hsp/setup' for _, path, _ in remote.calls) == 1
        assert position_at(cloud.stream.points, now[0]) == pytest.approx(position_at(old_points, now[0]))
        assert remote.points[-1]['x'] >= 45
        assert remote.points[-1]['t'] <= 1000
        assert not any(path == '/hsp/stop' for _, path, _ in remote.calls)
        cloud.stop()
        await cloud.step()
        assert not remote.playing and not remote.points

    asyncio.run(run())


def test_full_range_can_start_at_the_physical_upper_endpoint():
    async def run():
        _, remote, cloud = await prepare()
        request = remote.request

        async def reply(method, path, body=None):
            if path == '/slider/state':
                return {'position': 1.0016}
            return await request(method, path, body)

        remote.request = reply
        cloud.set_stroke(StrokeRange(lower=0, upper=100))
        await cloud.step()
        assert remote.playing and remote.points[0]['x'] == 100

    asyncio.run(run())


def test_animation_exposes_only_the_acknowledged_wire_points():
    async def run():
        now, remote, cloud = await prepare()
        cloud.set_stroke(StrokeRange(lower=23, upper=58))
        assert cloud.motion_view(now[0]) is None
        await cloud.step()
        points = cloud.motion_view(now[0])['points']
        assert [t for t, _ in points] == [cloud.stream.epoch + p['t'] / 1000 for p in remote.points]
        assert [x for _, x in points] == pytest.approx([p['x'] for p in remote.points])
        cloud.pause()
        assert cloud.motion_view(now[0]) is None

    asyncio.run(run())


@pytest.mark.parametrize(('bpm', 'now', 'cutoff', 'left', 'right'), [
    (3, 110.08, None, 100.08, 120.08), (60, 101.58, 102.08, 101.08, 102.08),
])
def test_manual_animation_gets_full_slot_without_extending_audible_ticks(tmp_path, monkeypatch,
                                                                        bpm, now, cutoff, left, right):
    monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now)
    live = LiveGame(Store(tmp_path / 'animation.sqlite'))
    live.owner = live.connect()
    live.meter.update('steady', bpm, 'play', 100., stop_at=cutoff)
    view = live.view(live.owner)
    assert right not in [t for _, t, _ in view['beat']['ticks']]
    assert [left, right] == [t for _, t, _ in view['manual_motion']][:2]


def test_manual_animation_keeps_the_slot_started_before_resume(tmp_path, monkeypatch):
    monkeypatch.setattr('edging_hub.live.perf_counter', lambda: 110.08)
    live = LiveGame(Store(tmp_path / 'resume-animation.sqlite'))
    live.owner = live.connect()
    live.meter.update('steady', 3, 'play', 100.)
    live.meter.update('steady', 0, 'paused', 105.08)
    live.meter.update('steady', 3, 'play', 110.08)
    view = live.view(live.owner)
    assert view['beat']['position'] == pytest.approx(.25)
    assert [t for _, t, _ in view['manual_motion'][:2]] == [105.08, 125.08]


def test_handy_animation_mode_survives_the_new_socket_before_claim(tmp_path, monkeypatch):
    async def run():
        now, _, cloud = await prepare()
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now[0])
        store = Store(tmp_path / 'motion-reconnect.sqlite')
        preset = store.save(Preset(warmup_enabled=False))
        live = LiveGame(store, handy_cloud=cloud)
        owner = live.connect()
        live.command(Command(ticket=owner, command_id='play', action='play', preset=preset['id'],
                             handy=True, handy_stroke=cloud.stroke, handy_connection=cloud.connection_id))
        live.disconnect(owner)
        ticket = live.connect()
        before = live.view(ticket)
        assert before['handy_selected'] and before['handy_motion'] is None and not before['control']
        live.command(Command(ticket=ticket, command_id='claim', action='claim', game=live.game.id))
        after = live.view(ticket)
        assert after['handy_selected'] and after['handy_motion'] is None and after['control']

    asyncio.run(run())


@pytest.mark.parametrize('max_bpm', [60, 120])
def test_owner_motion_preview_does_not_reveal_edge_outcome(tmp_path, monkeypatch, max_bpm):
    async def run(outcome):
        now = 8.5
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now)
        remote = MockCloud()
        remote.info.update(hw_model_name='H01', fw_version='4.4.0')
        remote.stroke_window.update(min_absolute=3, max_absolute=107)
        cloud = CloudHandy(client_factory=lambda _: remote, clock=lambda: now)
        await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
        path = tmp_path / f'{outcome}.db'
        live = LiveGame(Store(path), handy_cloud=cloud)
        monkeypatch.setattr('edging_hub.app.LiveGame', lambda *args, **kwargs: live)
        app = create_app(path, handy_cloud=cloud)
        p = session_preset('ruin', edges=int(outcome == 'edge'), ruins=1 + int(outcome == 'ruin'),
                           full=int(outcome == 'full'), interval=3)
        p.edge.auto_confirm, p.edge.phase = False, (5, 5)
        live.game = game = Session.start(p, Random(0), store=live.store, max_bpm=max_bpm)
        monkeypatch.setattr(game._rng, 'random', lambda: 0.)
        live.owner = live.connect()
        live.sync(game.advance(4), 4)
        live.sync(game.handle('confirm', 'confirm_edge', at=4), 4)
        live.sync(game.advance(now), now)
        live.handy_selected = True
        cloud.arm(True)
        cloud.heartbeat()
        cloud.sync(live.meter.motion_frame(now))
        await cloud.step()
        async def preview(phase='edge_hold'):
            view = live.view(live.owner)
            assert view['state']['phase'] == phase
            if phase == 'edge_hold':
                assert 'stop_in' not in view['beat']
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
                settings = await client.get('/api/handy')
            assert settings.status_code == 200
            public = settings.json()
            assert public['message'] == view['handy_status']
            public['connection_id'] = public['connection_id'] == cloud.connection_id
            return view['handy_motion'], view['handy_effective_stroke'], public

        initial = await preview()
        assert initial[0]['until'] == pytest.approx(8.95)
        assert initial[0]['points'][-1][0] == pytest.approx(8.95)
        assert position_at(initial[0]['points'], 8.945) == pytest.approx(
            position_at(cloud.stream.visual_points, 8.945), abs=.5)
        assert (cloud.stream.visual_points[-1][0] > 9) == (outcome != 'edge')
        now = 8.97
        cloud.sync(live.meter.motion_frame(now))

        waiting_for_stop, allow_stop = asyncio.Event(), asyncio.Event()
        request = remote.request

        async def delay_stop(method, endpoint, body=None):
            if method == 'PUT' and endpoint == '/hsp/stop':
                waiting_for_stop.set()
                await allow_stop.wait()
            return await request(method, endpoint, body)

        remote.request = delay_stop
        step = asyncio.create_task(cloud.step())
        try:
            if outcome == 'edge':
                await asyncio.wait_for(waiting_for_stop.wait(), timeout=1)
                assert cloud.stopping and not cloud.available
            else:
                await step
            tail = await preview()
            assert tail[0] is None and tail[1] is None
        finally:
            allow_stop.set()
            await step
            remote.request = request
        assert remote.playing == (outcome != 'edge')
        live.apply('pause-at-boundary', 'pause')
        paused = await preview('paused')
        await cloud.step()
        now += .6
        live.apply('resume-at-boundary', 'resume')
        resumed = await preview()
        assert not live.view(live.owner)['handy_waiting']
        await cloud.step()
        assert not remote.playing
        cloud.arm(False)
        await cloud.step()
        assert (await preview())[2]['message'] == 'Handy остановлен'
        return initial, tail, paused, resumed

    ordinary, ruined, full = [asyncio.run(run(outcome)) for outcome in ('edge', 'ruin', 'full')]
    assert ordinary == ruined == full


def test_native_stroke_window_maps_physical_points_once():
    async def run():
        _, remote, cloud = await prepare()
        remote.stroke_window = {'min': .2, 'max': .6}
        cloud.set_stroke(StrokeRange(lower=30, upper=50))
        await cloud.step()
        assert remote.playing
        assert remote.points[0]['x'] == 20  # Current position is relative to the device window.
        assert min(point['x'] for point in remote.points[1:]) == 25
        assert max(point['x'] for point in remote.points) == 75
        assert not any(method == 'PUT' and path == '/slider/stroke' for method, path, _ in remote.calls)

    asyncio.run(run())


def test_out_of_range_physical_stroke_does_not_start_with_half_range():
    async def run():
        _, remote, cloud = await prepare()
        remote.stroke_window = {'min': 0., 'max': .4}
        cloud.set_stroke(StrokeRange(lower=0, upper=100))
        await cloud.step()
        assert not remote.playing and not cloud.armed
        assert '0–40%' in cloud.message
        assert not any(path == '/hsp/play' for _, path, _ in remote.calls)

    asyncio.run(run())


@pytest.mark.parametrize('unreadable', [False, True])
def test_changed_or_unreadable_native_stroke_disarms_before_sending_another_packet(unreadable):
    async def run():
        now, remote, cloud = await prepare()
        remote.stroke_window = {'min': 0., 'max': .4}
        await cloud.step()
        assert remote.playing
        remote.stroke_window = {} if unreadable else {'min': 0., 'max': 1.}
        await cloud.check_active_stroke()
        now[0] += .5
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert not cloud.armed and not remote.playing and not remote.points
        assert cloud.message.startswith('Не удалось сверить' if unreadable else 'Аппаратный ход изменился')
        assert not any(path == '/hsp/add' for _, path, _ in remote.calls)

    asyncio.run(run())


def test_ordinary_refill_appends_only_points_beyond_confirmed_tail():
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        initial = remote.points.copy()
        now[0] += .65
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        _, operation, refill = remote.calls[-1]
        assert operation == '/hsp/add' and refill['flush'] is False
        assert refill['points'][0]['t'] > initial[-1]['t']
        assert refill['tail_point_stream_index'] == len(initial) + len(refill['points']) - 1
        assert remote.points[:len(initial)] == initial

    asyncio.run(run())


class ProMockCloud(MockCloud):
    def __init__(self):
        super().__init__()
        self.info = {'fw_version': '4.3.0', 'hw_model_name': 'H02_pro'}
        self.stroke_window |= {'min_absolute': 5, 'max_absolute': 119.326}
        self.settings = {'x_max_speed': 450, 'x_limit_start': 0,
                         'x_limit_stop': 124.326, 'overclock_enabled': False}
        self.profile_read_started = None
        self.profile_read_error = None
        self.release_profile_read = None

    def hold_profile_read(self, error=None):
        self.profile_read_started = asyncio.Event()
        self.release_profile_read = asyncio.Event()
        self.profile_read_error = error

    async def request(self, method, path, body=None):
        if path == '/mode':
            return {'mode': 4}
        if path == '/settings/slider':
            if self.profile_read_started is not None:
                self.profile_read_started.set()
                await self.release_profile_read.wait()
                if self.profile_read_error is not None:
                    raise self.profile_read_error
            return self.settings
        return await super().request(method, path, body)


def test_recovery_from_failed_profile_read_requires_one_confirmed_stop():
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        cloud.arm(True, auto_reconnect=True)
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        request = remote.request
        paths = []

        async def fail_profile(method, path, body=None):
            paths.append(path)
            if path == '/settings/slider' and paths.count(path) == 1:
                raise HandyCloudUnavailable('offline')
            return await request(method, path, body)

        remote.request = fail_profile
        for _ in range(3):
            now[0] += .4
            cloud.heartbeat()
            cloud.sync(sample(now[0]))
            await cloud.step()
        assert cloud.playing and not cloud.recovering
        assert paths.count('/hsp/stop') == paths.count('/hsp/flush') == paths.count('/hsp/state') == 1
        assert paths.index('/hsp/state') < paths.index('/hsp/setup') < paths.index('/hsp/play')
        assert paths[paths.index('/hsp/play') - 1] == '/settings/slider'

    asyncio.run(run())


def test_refill_starts_early_when_a_slow_write_reduces_the_safe_buffer():
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())

        async def slow_write(path):
            if path == '/hsp/play':
                now[0] += .30
                cloud.heartbeat()
                cloud.sync(sample(now[0]))

        remote.before = slow_write
        await cloud.step()
        assert cloud.playing
        remote.before = None
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert remote.calls[-1][1] == '/hsp/add'
        assert cloud.stream.points[-1][0] - now[0] == pytest.approx(HORIZON)

    asyncio.run(run())


@pytest.mark.parametrize('stale', [False, True])
def test_late_add_ack_cannot_extend_the_old_buffer(stale):
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        cloud.auto_reconnect = True
        await cloud.step()
        old_end = cloud.stream.points[-1][0]
        request = remote.request

        async def reply(method, path, body=None):
            result = await request(method, path, body)
            if path == '/hsp/add' and stale:
                return result | {'tail_point_stream_index': remote.tail - 1}
            if path == ('/hsp/state' if stale else '/hsp/add'):
                now[0] = old_end
                cloud.heartbeat()
                cloud.sync(sample(now[0]))
            return result

        remote.request = reply
        now[0] += .4
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert not cloud.armed and not cloud.playing and not remote.playing
        assert not cloud.recovering and cloud.faulted
        assert [path for _, path, _ in remote.calls].count('/hsp/add') == 1

    asyncio.run(run())


def test_periodic_check_does_not_race_a_slow_pro_refill():
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        await cloud.step()
        now[0] += .98
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        remote.hold_profile_read()
        pending = asyncio.create_task(cloud.step())
        await asyncio.wait_for(remote.profile_read_started.wait(), 1)
        native_calls = len(remote.calls)
        try:
            await asyncio.wait_for(cloud.check_active_stroke(periodic=True), .25)
            assert len(remote.calls) == native_calls + 1 and remote.calls[-1][1] == '/slider/stroke'
            assert not pending.done()
            remote.settings['x_max_speed'] = 800
        finally:
            remote.release_profile_read.set()
            await pending
        assert cloud.faulted and not remote.playing
        assert not any(path == '/hsp/add' for _, path, _ in remote.calls)

    asyncio.run(run())


def test_periodic_stroke_check_skips_only_a_recent_profile_measurement():
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        await cloud.step()
        request = remote.request
        checks = []

        async def track(method, path, body=None):
            checks.append(path)
            return await request(method, path, body)

        remote.request = track
        await cloud.check_active_stroke(periodic=True)
        assert checks == ['/slider/stroke']
        now[0] += .4
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        remote.settings['x_max_speed'] = 800
        await cloud.step()
        assert checks[1] == '/settings/slider'
        assert not cloud.armed and not cloud.playing and not remote.playing

    asyncio.run(run())


@pytest.mark.parametrize('phase', ['watch', 'first_play', 'refill', 'replacement'])
def test_handy_pro_disarms_if_device_settings_change(phase):
    async def run():
        remote = ProMockCloud()
        now, _, cloud = await prepare(remote)
        assert cloud.maximum_bpm == 450
        after_setup = phase == 'first_play'
        if after_setup:
            cloud.sync(sample(now[0]) | {'prepare': True})
        await cloud.step()
        assert remote.playing is not after_setup
        start_at = cloud.prepared_start
        remote.settings |= {'x_max_speed': 800, 'overclock_enabled': True}
        if phase == 'watch':
            await cloud.check_active_stroke()
        now[0] += .05 if after_setup else .5
        cloud.heartbeat()
        cloud.sync(sample(now[0]) | ({'start_at': start_at} if after_setup else {}))
        if phase in {'refill', 'replacement'}:
            if phase == 'replacement':
                cloud.set_stroke(StrokeRange(lower=30, upper=45))
            remote.hold_profile_read()
            refill = asyncio.create_task(cloud.step())
            try:
                await asyncio.wait_for(remote.profile_read_started.wait(), timeout=1)
                assert not refill.done()
                assert not any(path == '/hsp/add' for _, path, _ in remote.calls)
            finally:
                remote.release_profile_read.set()
                await refill
        else:
            await cloud.step()
        assert 'Параметры привода Handy изменились' in cloud.message
        assert not cloud.armed and not remote.playing and not remote.points
        assert not any(path == '/hsp/add' for _, path, _ in remote.calls)
        assert sum(path == '/hsp/play' for _, path, _ in remote.calls) == (0 if after_setup else 1)

    asyncio.run(run())


@pytest.mark.parametrize('case', ['transient', 'changed', 'offline', 'late', 'twice'])
def test_pro_refill_retries_only_a_safe_read_inside_the_buffer(case):
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        await cloud.step()
        now[0] += 1.7 if case == 'late' else .4
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        request = remote.request
        reads = []
        remote.calls.clear()

        async def unreliable(method, path, body=None):
            if path == '/settings/slider':
                reads.append(path)
                if case == 'offline':
                    raise HandyCloudUnavailable('offline')
                if len(reads) == 1 or case == 'twice':
                    raise HandyCloudUnconfirmed('lost GET') from TimeoutError()
                if case == 'changed':
                    remote.settings['x_max_speed'] = 800
            return await request(method, path, body)

        remote.request = unreliable
        await cloud.step()
        assert len(reads) == (1 if case in {'late', 'offline'} else 2)
        writes = [path for _, path, _ in remote.calls if path in {'/hsp/play', '/hsp/add'}]
        if case == 'transient':
            assert remote.playing and writes == ['/hsp/add'] and not cloud.recovering
        else:
            assert not remote.playing and not writes and cloud.faulted

    asyncio.run(run())


@pytest.mark.parametrize('action', ['pause', 'disarm'])
@pytest.mark.parametrize('phase', ['prepare', 'refill', 'repair'])
def test_stop_preempts_blocked_pro_read_without_waiting_for_reply(action, phase):
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        if phase != 'prepare':
            await cloud.step()
            now[0] += .4
            cloud.heartbeat()
            cloud.sync(sample(now[0]))
        if phase == 'repair':
            cloud.auto_reconnect = True
            assert cloud._begin_recovery(HandyCloudUnavailable('offline'))
            assert cloud.frame is None
        remote.hold_profile_read()
        remote.calls.clear()
        pending = asyncio.create_task(cloud.step())
        try:
            await asyncio.wait_for(remote.profile_read_started.wait(), 1)
            if action == 'pause':
                cloud.pause()
            else:
                cloud.arm(False)
            done, _ = await asyncio.wait([pending], timeout=.3)
            assert done, 'stop blocked on profile GET'
            await pending
            paths = [path for _, path, _ in remote.calls]
            if phase == 'refill':
                assert paths == ['/hsp/stop', '/hsp/flush', '/hsp/state']
            assert not {'/hsp/setup', '/hsp/add', '/hsp/play'}.intersection(paths)
            assert not remote.playing and cloud.stop_confirmed and not cloud.recovering
        finally:
            remote.release_profile_read.set()
            await pending

    asyncio.run(run())


@pytest.mark.parametrize('phase', ['cutoff_covered', 'timeout', 'cloud_error', 'preparing', 'prepared'])
def test_handy_pro_can_resume_after_pause_cancels_a_profile_read(phase):
    async def run():
        remote = ProMockCloud()
        now, _, cloud = await prepare(remote)
        cloud.auto_reconnect = True
        prefill = phase not in {'preparing', 'prepared'}
        if prefill:
            cloud.sync(sample(now[0], stop_at=101.))
            await cloud.step()
            assert cloud.stream.points[-1][0] == pytest.approx(100.998)
            now[0] = 100.92
        if phase == 'prepared':
            cloud.sync(sample(now[0]) | {'prepare': True})
            await cloud.step()
            assert cloud.prepared_start is not None
        cloud.heartbeat()
        frame = sample(now[0], stop_at=101. if prefill else None)
        cloud.sync(frame | ({'start_at': cloud.prepared_start} if phase == 'prepared' else {}))
        if phase == 'cutoff_covered':
            remote.hold_profile_read()
            await cloud.step()
            assert not remote.profile_read_started.is_set()
            cloud.pause()
            await cloud.step()
        else:
            error = TimeoutError() if phase == 'timeout' else HandyCloudUnavailable('Test read failure')
            remote.hold_profile_read(error)
            if prefill:
                cloud.set_stroke(StrokeRange(lower=30, upper=45))
            pending = asyncio.create_task(cloud.step())
            try:
                await asyncio.wait_for(remote.profile_read_started.wait(), timeout=1)
                now[0] = 100.96
                cloud.pause()
            finally:
                remote.release_profile_read.set()
                await pending
        assert cloud.armed and not cloud.fault_reason and not cloud.recovering
        assert not remote.playing and not remote.points
        assert sum(path == '/hsp/play' for _, path, _ in remote.calls) == int(prefill)
        assert not any(path == '/hsp/add' for _, path, _ in remote.calls)
        remote.profile_read_started = None
        now[0] = 101.2
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert remote.playing

    asyncio.run(run())


def test_refill_deduplicates_rounded_timestamp_against_the_acked_tail():
    async def run():
        now, remote, cloud = await prepare()

        def frame():
            return sample(now[0]) | {'ticks': [(i, 99.8002 + i, True) for i in range(8)]}

        cloud.sync(frame())
        await cloud.step()
        old_tail = remote.points[-1]['t']
        now[0] += .65
        cloud.heartbeat()
        cloud.sync(frame())
        await cloud.step()
        refill = remote.calls[-1][2]['points']
        assert refill[0]['t'] > old_tail

    asyncio.run(run())


def test_full_stroke_reaches_both_endpoints_at_sixty_bpm():
    points = trajectory(sample(100), StrokeRange(lower=0, upper=100), 100, 101, 0)
    assert position_at(points, 100.44) == pytest.approx(100)
    assert position_at(points, 100.5) == pytest.approx(100)
    assert position_at(points, 100.95) == pytest.approx(0)
    assert position_at(points, 101) == pytest.approx(0)


def test_start_reaches_lower_bound_on_first_beat_from_outside_a_narrow_stroke():
    stroke = StrokeRange(lower=20, upper=25)
    first = 101.60
    following = first + 60 / 360
    frame = {'ticks': [(0, first, True), (1, following, True)]}
    points = trajectory(frame, stroke, 100.06, following, 100, hold_until=101.28, speed=310)
    assert position_at(points, 101.28) == 100
    assert position_at(points, first) == pytest.approx(20)
    assert position_at(points, (first + following) / 2) == pytest.approx(25)
    assert position_at(points, following) == pytest.approx(20)


def test_motion_uses_each_slot_duration_and_shortens_only_the_upper_reach():
    stroke = StrokeRange(lower=20, upper=80)
    frame = sample(100) | {'ticks': [(0, 100., True), (1, 101., True),
                                     (2, 101.25, False), (3, 101.5, True), (4, 102.5, True)]}

    def reach(duration):
        return 65 if duration >= .5 else 12

    points = trajectory(frame, stroke, 100, 102.5, 20, reach=reach)
    assert position_at(points, 100.5) == pytest.approx(80)
    assert position_at(points, 101.125) == pytest.approx(32)
    assert position_at(points, 101.25) == pytest.approx(20)
    assert position_at(points, 101.375) == pytest.approx(20)
    assert position_at(points, 102.) == pytest.approx(80)
    assert min(position for _, position in points) == pytest.approx(20)


def test_dense_trajectory_fits_hsp_packet_without_losing_reversals():
    frame = sample(100) | {'ticks': [(i, 100 + i * .125, True) for i in range(27)]}
    points = trajectory(frame, StrokeRange(lower=20, upper=30), 100, 102.52, 20, speed=300)
    reduced = trajectory_vertices(points)
    assert len(points) > 100 >= len(reduced)
    assert all(position_at(reduced, t) == pytest.approx(x) for t, x in points)


@pytest.mark.parametrize('position', [26., 38., 65.])
def test_replanned_stroke_has_one_reversal_and_no_step_to_a_smaller_upper_bound(position):
    frame = sample(100) | {'ticks': [(0, 100., True), (1, 101., True), (2, 102., True)]}
    stroke = StrokeRange(lower=10, upper=90)

    def reach(_):
        return 30

    splice = plan_cycle_splice(frame, stroke, 100.2, position, reach=reach, speed=250)
    points = trajectory(frame, stroke, 100.2, 101., position, reach=reach, splice=splice)
    assert points[0] == (100.2, position)
    assert points[-1] == pytest.approx((101., 10.))
    heights = [height for _, height in points]
    peak = heights.index(max(heights))
    assert heights[:peak + 1] == sorted(heights[:peak + 1])
    assert heights[peak:] == sorted(heights[peak:], reverse=True)
    assert max(heights) == pytest.approx(max(position, 40.))
    if position > 40:
        # The old top was already passed. Descend straight to the lower endpoint.
        assert position_at(points, 100.5) == pytest.approx(41.76056338)


@pytest.mark.parametrize(('available', 'peak'), [(.091, 40.), (.09, 40.), (.06, 40.), (.01, 37.)])
def test_replanned_rise_can_use_the_unexpired_part_of_the_upper_hold(available, peak):
    frame = sample(100)
    position = 35.
    stroke = StrokeRange(lower=10, upper=90)

    def reach(_):
        return 30

    start = 100.5 - available
    splice = plan_cycle_splice(frame, stroke, start, position, reach=reach, speed=200)
    points = trajectory(frame, stroke, start, 101., position, reach=reach, speed=200, splice=splice)
    assert position_at(points, 100.5) == pytest.approx(peak)
    assert all(x <= peak + .0001 for _, x in points)
    assert points[-1][1] == pytest.approx(10.)


@pytest.mark.parametrize(('model', 'steady', 'accelerated', 'switch'), [
    ('H01', 118, 380, 100.685), ('H02_pro', 126, 450, 100.675),
])
def test_cloud_replaces_the_end_of_an_ongoing_stroke_without_a_second_upper_stop(model, steady, accelerated, switch):
    async def run():
        remote = ProMockCloud() if model == 'H02_pro' else MockCloud()
        remote.info['hw_model_name'] = model
        if model == 'H01':
            remote.stroke_window.update(min_absolute=3, max_absolute=107)
        now, _, cloud = await prepare(remote)
        cloud.set_stroke(StrokeRange(lower=10, upper=100))
        meter = Metronome()
        meter.update('steady', steady, 'play', 100.520)
        cloud.sync(meter.motion_frame(now[0], lookahead=HORIZON))
        await cloud.step()
        old = cloud.stream.points.copy()
        now[0] = switch
        cloud.heartbeat()
        meter.update('steady', steady, 'countdown', switch, ramp=TempoRamp(switch, 3., steady, accelerated))
        frame = meter.motion_frame(switch, lookahead=HORIZON)
        cloud.sync(frame)
        await cloud.step()
        cutover = switch + .12
        (left, right, _), = beat_slots(frame, cutover, cutover)
        start = position_at(old, cutover)
        assert start > cloud.stroke.lower + cloud.reach(right - left)
        current = cloud.stream.points
        assert position_at(current, cutover) == pytest.approx(start)
        assert position_at(current, right) == pytest.approx(10.)
        # Interpolate on the new single descent, including through the new nominal upper limit.
        falling_until = left + (right - left) * .91
        for time, position in current:
            if cutover < time < falling_until:
                assert position == pytest.approx(start + (10 - start) * (time - cutover) / (falling_until - cutover))
        plays = [body for _, path, body in remote.calls if path == '/hsp/play']
        assert len(plays) == 2 and plays[-1]['add']['flush']

    asyncio.run(run())


def test_delayed_pro_read_rebuilds_acceleration_from_current_frame_and_range():
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        meter = Metronome()
        meter.update('steady', 37, 'play', now[0])
        cloud.sync(meter.motion_frame(now[0], lookahead=HORIZON))
        await cloud.step()
        original = cloud.stream
        epoch = original.epoch
        now[0] += .4
        cloud.heartbeat()
        cloud.sync(meter.motion_frame(now[0], lookahead=HORIZON))
        remote.hold_profile_read()
        task = asyncio.create_task(cloud.step())
        await asyncio.wait_for(remote.profile_read_started.wait(), 1)
        now[0] += .307
        cloud.set_stroke(StrokeRange(lower=24, upper=56))
        meter.update('steady', 37, 'countdown', now[0], ramp=TempoRamp(now[0], 3., 37, 150))
        frame = meter.motion_frame(now[0], lookahead=HORIZON)
        cloud.heartbeat()
        cloud.sync(frame)
        remote.release_profile_read.set()
        await task
        assert cloud.stream is original and original.epoch == epoch
        assert original.frame == frame and original.stroke == StrokeRange(lower=24, upper=56)
        assert remote.calls[-1][1] == '/hsp/play' and remote.calls[-1][2]['add']['flush']
        assert not any(path == '/hsp/add' for _, path, _ in remote.calls)

    asyncio.run(run())


@pytest.mark.parametrize('model', ['H01', 'H02_pro'])
def test_refill_continues_a_corrected_upstroke_when_a_slow_beat_spans_two_packets(model):
    async def run():
        remote = ProMockCloud() if model == 'H02_pro' else MockCloud()
        remote.info['hw_model_name'] = model
        if model == 'H01':
            remote.stroke_window.update(min_absolute=3, max_absolute=107)
        now, _, cloud = await prepare(remote)
        cloud.set_stroke(StrokeRange(lower=10, upper=100))
        meter = Metronome(preview_lead=.12)
        meter.update('steady', 30, 'play', 100.)
        cloud.sync(meter.motion_frame(100., lookahead=HORIZON))
        await cloud.step()
        now[0] = 100.4
        cloud.heartbeat()
        meter.update('steady', 10, 'countdown', now[0])
        cloud.sync(meter.motion_frame(now[0], lookahead=HORIZON))
        await cloud.step()
        last_time, last_position = cloud.stream.points[-1]
        assert 90 < last_position < 100
        now[0] = 100.9
        cloud.heartbeat()
        cloud.sync(meter.motion_frame(now[0], lookahead=HORIZON))
        await cloud.step()
        assert remote.calls[-1][1] == '/hsp/add'
        heights = [last_position, *(x for at, x in cloud.stream.points if at > last_time)]
        peak = heights.index(max(heights))
        assert max(heights) == pytest.approx(100.)
        assert heights[:peak + 1] == sorted(heights[:peak + 1])
        assert heights[peak:] == sorted(heights[peak:], reverse=True)

    asyncio.run(run())


@pytest.mark.parametrize(('model', 'wide_bpm', 'narrow_bpm'), [('H01', 230, 380), ('H02_pro', 260, 450)])
def test_full_uses_the_fastest_tempo_that_keeps_the_selected_wide_stroke(model, wide_bpm, narrow_bpm):
    async def run():
        remote = ProMockCloud() if model == 'H02_pro' else MockCloud()
        remote.info['hw_model_name'] = model
        if model == 'H01':
            remote.stroke_window.update(min_absolute=3, max_absolute=107)
        now, _, cloud = await prepare(remote)
        cloud.set_stroke(StrokeRange(lower=20, upper=90))
        assert cloud.full_bpm(480) == wide_bpm
        assert cloud.full_bpm(115) == 115
        assert cloud.full_stroke == StrokeRange(lower=20, upper=60)
        cloud.set_stroke(StrokeRange(lower=20, upper=38))
        assert cloud.full_bpm(480) == narrow_bpm
        assert cloud.full_stroke == cloud.stroke
        bpm = cloud.full_bpm(480)
        frame = sample(now[0]) | {'ticks': [(i, 100 + i * 60 / bpm, True) for i in range(16)], 'full': True}
        cloud.sync(frame)
        await cloud.step()
        assert remote.playing
        assert max(point['x'] for point in remote.points) == 38
        assert min(point['x'] for point in remote.points) == 20

    asyncio.run(run())


def test_calibrated_reach_interpolates_in_time_and_rejects_unmeasured_tempos():
    envelope = StrokeEnvelope(((60, 104.), (120, 60.), (240, 20.)))
    assert envelope.max_bpm == 240
    assert envelope.width_mm(1.25) == 104
    assert envelope.width_mm(.75) == 82
    assert envelope.width_mm(.375) == 40
    assert envelope.width_mm(.25) == 20
    with pytest.raises(HandyCloudError):
        envelope.width_mm(.125)


def test_handy_one_calibration_uses_the_loaded_bench_points():
    envelope = HANDY_ENVELOPES['H01']
    verified = [(94, 104.), (118, 83.2), (157, 62.4), (230, 41.6), (360, 26.), (380, 20.8)]
    for bpm, reach in verified:
        assert envelope.width_mm(60 / bpm) == pytest.approx(reach)
    assert envelope.max_bpm == 380
    widths = [envelope.width_mm(60 / bpm) for bpm in range(1, 381)]
    assert widths == sorted(widths, reverse=True)
    with pytest.raises(HandyCloudError):
        envelope.width_mm(60 / 381)


@pytest.mark.parametrize(('bpm', 'upper'), [(360, 45), (380, 40)])
def test_handy_one_loaded_profile_reaches_the_adapted_upper_with_fixed_lower(bpm, upper):
    async def run():
        now = [100.]
        remote = MockCloud()
        remote.info.update(hw_model_name='H01', fw_version='4.4.0')
        remote.stroke_window.update(min_absolute=3, max_absolute=107)
        cloud = CloudHandy(client_factory=lambda _: remote, clock=lambda: now[0])
        await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
        cloud.set_stroke(StrokeRange(lower=20, upper=80))
        cloud.arm(True)
        cloud.heartbeat()
        ticks = [(i, round(100 + i * 60 / bpm, 6), True) for i in range(15)]
        cloud.sync(sample(100) | {'ticks': ticks})
        await cloud.step()
        assert remote.playing
        assert min(point['x'] for point in remote.points) == 20
        assert max(point['x'] for point in remote.points) == upper
        now[0] += .05
        assert cloud.effective_stroke == StrokeRange(lower=20, upper=upper)

    asyncio.run(run())


def test_partial_native_window_preserves_the_same_physical_travel_budget():
    window = NativeStroke(20, 80, length_mm=62.4)
    assert window.travel_percent(31.2) == pytest.approx(30)
    assert window.to_point(window.lower + window.travel_percent(31.2)) == 50


def test_calibrated_cloud_sends_adaptive_points_and_reports_the_current_reach(monkeypatch):
    async def run():
        monkeypatch.setitem(HANDY_ENVELOPES, 'fixture', StrokeEnvelope(((60, 104.), (240, 13.))))
        now = [100.]
        remote = MockCloud()
        remote.info['hw_model_name'] = 'fixture'
        remote.stroke_window.update(min_absolute=3, max_absolute=107)
        cloud = CloudHandy(client_factory=lambda _: remote, clock=lambda: now[0])
        await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
        cloud.set_stroke(StrokeRange(lower=20, upper=80))
        cloud.arm(True)
        cloud.heartbeat()
        cloud.sync(sample(now[0]) | {'ticks': [(0, 100., True), (1, 101., True),
                                               (2, 101.25, False), (3, 102., True)]})
        await cloud.step()
        assert cloud.maximum_bpm == 240
        assert max(p['x'] for p in remote.points if p['t'] < 1000) == 80
        assert max(p['x'] for p in remote.points if 1000 <= p['t'] <= 1250) == 32
        now[0] = 101.05
        cloud.sync(sample(now[0]))
        assert cloud.effective_stroke == StrokeRange(lower=20, upper=32)

    asyncio.run(run())


def test_cloud_caps_game_tempo_without_changing_manual_setting(tmp_path):
    async def run():
        store = Store(tmp_path / 'tempo.sqlite3')
        preset = store.save(Preset(warmup_enabled=False, tempo_percent=50, standard_bpm=(150, 150)))
        remote = MockCloud()
        cloud = CloudHandy(client_factory=lambda _: remote)
        await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
        store.settings(SettingsInput(max_bpm=180))
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        result = live.command(Command(ticket=ticket, command_id='start', action='play',
                                      preset=preset['id'], handy=True, handy_stroke=cloud.stroke,
                                      handy_connection=cloud.connection_id))
        assert result['tempo_cap'] == 30
        assert store.settings().max_bpm == 180

    asyncio.run(run())


def test_cloud_play_rejects_a_stale_or_missing_range_from_another_tab(tmp_path):
    async def run():
        store = Store(tmp_path / 'stroke-conflict.sqlite3')
        preset = store.save(Preset(warmup_enabled=False))
        remote = MockCloud()
        cloud = CloudHandy(client_factory=lambda _: remote)
        await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        previous = cloud.stroke
        cloud.set_stroke(StrokeRange(lower=0, upper=100))
        for seen in (previous, None):
            command = Command(ticket=ticket, command_id='start', action='play', preset=preset['id'],
                              handy=True, handy_stroke=seen)
            with pytest.raises(HTTPException, match='Границы Handy изменились'):
                live.command(command)
        assert not live.active() and not cloud.armed

    asyncio.run(run())


def test_same_range_on_a_replacement_cloud_device_requires_a_new_confirmation(tmp_path):
    async def run():
        store = Store(tmp_path / 'device-conflict.sqlite3')
        preset = store.save(Preset(warmup_enabled=False))
        old, replacement = MockCloud(), MockCloud()
        remotes = iter([old, replacement])
        cloud = CloudHandy(client_factory=lambda _: next(remotes))
        await cloud.configure(CloudCredentials(connection_key='first', api_key='application'))
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        connection = cloud.connection_id
        await cloud.configure(CloudCredentials(connection_key='second', api_key='application'))
        start = Command(ticket=ticket, command_id='start', action='play', preset=preset['id'],
                        handy=True, handy_stroke=cloud.stroke, handy_connection=connection)
        with pytest.raises(HTTPException, match='Подключение Handy изменилось'):
            live.command(start)
        assert not live.active() and not cloud.armed

    asyncio.run(run())


def test_cloud_resume_requires_the_current_stroke_and_connection(tmp_path, monkeypatch):
    async def run():
        store = Store(tmp_path / 'resume-conflict.sqlite3')
        preset = store.save(Preset(warmup_enabled=False))
        now, remote, cloud = await prepare()
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now[0])
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        old_stroke = cloud.stroke
        live.command(Command(ticket=ticket, command_id='start', action='play', preset=preset['id'],
                             handy=True, handy_stroke=old_stroke, handy_connection=cloud.connection_id))
        game = live.game.id
        live.command(Command(ticket=ticket, command_id='pause', action='pause', game=game))
        cloud.set_stroke(StrokeRange(lower=30, upper=40))
        resume = Command(ticket=ticket, command_id='resume', action='resume', game=game,
                         handy_stroke=old_stroke, handy_connection=cloud.connection_id)
        with pytest.raises(HTTPException, match='Границы Handy изменились'):
            live.command(resume)
        with pytest.raises(HTTPException, match='Подключение Handy изменилось'):
            live.command(resume.model_copy(update={'handy_stroke': cloud.stroke, 'handy_connection': 'stale'}))
        assert live.state['phase'] == 'paused' and not remote.playing
        assert live.command(resume.model_copy(update={'handy_stroke': cloud.stroke}))['phase'] != 'paused'

    asyncio.run(run())


@pytest.mark.parametrize('managed', [False, True])
def test_paused_handy_reconnect_requires_the_game_owner_and_an_explicit_resume(tmp_path, monkeypatch, managed):
    async def run():
        now, remote, cloud = await prepare()
        cloud.arm(False)
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now[0])
        handy_keys, binding = None, {}
        if managed:
            accounts = Accounts.prepare(tmp_path / 'accounts')
            owner = accounts.user('admin')
            device = accounts.add_device(owner.id, 'device', 'H01', select=True)
            remote.info['hw_model_name'] = 'H01'
            handy_keys = AccountHandy(accounts, SecretStr('application')).for_account(owner.id)
            await handy_keys.configure(cloud)
            binding = {'device': device.id, 'connection': cloud.connection_id}
        app = create_app(tmp_path / 'reconnect.sqlite3', handy_cloud=cloud, handy_keys=handy_keys)
        live = app.state.live
        preset = live.store.save(Preset(warmup_enabled=False))
        owner, viewer = live.connect(), live.connect()
        old_connection = cloud.connection_id
        state = live.command(Command(ticket=owner, action='play', command_id='start', preset=preset['id'],
                                     handy=True, handy_stroke=cloud.stroke, handy_connection=old_connection))
        scope = {'ticket': owner, 'game': state['id']}
        connect_path = '/api/handy/cloud/reconnect'
        resume = dict(scope, action='resume', command_id='resume')
        stop = dict(scope, action='handy_stop', command_id='stop')
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
            assert (await client.post(connect_path, json=scope | binding)).status_code == 409
            paused = live.command(Command(**scope, action='pause', command_id='pause'))
            version = live.view(owner)['handy_reconnect_version']
            assert version is not None and live.view(viewer)['handy_reconnect_version'] is None
            selection = scope | binding | {'version': version}
            assert (await client.post(connect_path, json=selection | {'ticket': viewer})).status_code == 403
            assert (await client.post(connect_path, json=selection | {'game': 'old'})).status_code == 409
            assert (await client.post(connect_path, json=binding)).status_code == 409
            if managed:
                assert (await client.post(connect_path, json=selection | {'device': 'wrong'})).status_code == 409
                assert (await client.post(connect_path, json=selection | {'connection': 'old'})).status_code == 409
            assert cloud.armed

            checking, release = asyncio.Event(), asyncio.Event()
            body_started, finish_body = asyncio.Event(), asyncio.Event()

            async def delayed_request_body():
                payload = json.dumps(selection).encode()
                body_started.set()
                yield payload[:1]
                await finish_body.wait()
                yield payload[1:]

            async def hold_connection_check(path):
                if path == '/connected':
                    checking.set()
                    await release.wait()

            remote.before = hold_connection_check
            reconnect = asyncio.create_task(client.post(connect_path, json=selection))
            repeated = None
            delayed = None
            try:
                await asyncio.wait_for(checking.wait(), 2)
                assert live.view(owner)['handy_reconnect_pending']
                assert (await client.post('/api/live', json=resume)).status_code == 409
                assert not cloud.armed and not remote.playing
                repeated = asyncio.create_task(client.post(connect_path, json=selection))
                assert (await asyncio.wait_for(asyncio.shield(repeated), 1)).status_code == 409
                delayed = asyncio.create_task(client.post(
                    connect_path, headers={'content-type': 'application/json'}, content=delayed_request_body()))
                await asyncio.wait_for(body_started.wait(), 2)
                assert (await client.post('/api/live', json=stop)).status_code == 200
            finally:
                release.set()
                response = await reconnect
                if repeated is not None:
                    await repeated
                finish_body.set()
                if delayed is not None:
                    assert (await delayed).status_code == 409
            assert response.status_code == 409
            assert not live.view(owner)['handy_resume_ready'] and not cloud.armed

            public_connection = (await client.get('/api/handy')).json()['connection_id']
            retry_binding = binding | {'connection': public_connection} if managed else binding
            response = await client.post(
                connect_path, json=scope | retry_binding | {'version': live.view(owner)['handy_reconnect_version']})
            assert response.status_code == 200
            connection = response.json()['connection_id']
            assert connection != old_connection and live.view(owner)['handy_resume_ready']
            assert not live.view(viewer)['handy_resume_ready']
            assert not cloud.armed and not remote.playing and not remote.points
            assert (await client.post('/api/live', json=stop)).status_code == 200
            assert live.view(owner)['handy_resume_ready']

            now[0] += 7
            intent = dict(resume, handy=True, handy_stroke=cloud.stroke.model_dump())
            assert (await client.post('/api/live', json=resume)).status_code == 409
            assert (await client.post('/api/live', json=intent | {'handy_connection': old_connection})).status_code == 409
            duplicate = intent | {'handy_connection': connection, 'command_id': 'pause'}
            assert (await client.post('/api/live', json=duplicate)).json()['phase'] == 'paused'
            assert not cloud.armed
            resumed = (await client.post('/api/live', json=intent | {'handy_connection': connection})).json()
            assert resumed['phase'] != 'paused' and resumed['id'] == paused['id']
            assert resumed['elapsed'] == paused['elapsed'] and cloud.armed
            assert not live.view(owner)['handy_resume_ready']
            assert (await client.post('/api/live', json=stop)).status_code == 200
            assert cloud.armed

    asyncio.run(run())


def test_armed_cloud_waits_for_first_heartbeat_before_preparing_motion():
    async def run():
        now, remote, cloud = await prepare()
        cloud.arm(True)
        cloud.sync(sample(now[0]) | {'prepare': True})
        await cloud.step()
        assert cloud.armed and cloud.prepared_start is None
        assert '/hsp/setup' not in [path for _, path, _ in remote.calls]
        now[0] += LEASE
        await cloud.step()
        assert not cloud.armed
        cloud.heartbeat()
        await cloud.step()
        assert '/hsp/setup' not in [path for _, path, _ in remote.calls]

    asyncio.run(run())


def test_late_prepare_error_does_not_invalidate_a_reconnected_handy():
    async def run():
        _, remote, cloud = await prepare()
        old_connection = cloud.connection_id
        preparing, release = asyncio.Event(), asyncio.Event()

        async def delay_old_prepare(path):
            if path == '/slider/stroke':
                preparing.set()
                await release.wait()
                raise HandyCloudUnavailable('Проверка старого подключения не ответила')

        remote.before = delay_old_prepare
        old_prepare = asyncio.create_task(cloud.step())
        try:
            await asyncio.wait_for(preparing.wait(), 2)
            cloud.arm(False)
            remote.before = None
            await cloud.configure(recheck=True)
            assert cloud.available and cloud.connection_id != old_connection
        finally:
            release.set()
            await old_prepare
        assert cloud.available and not cloud.armed and not remote.playing and not remote.points

    asyncio.run(run())


def test_connected_cloud_rejects_new_settings_above_its_limit(tmp_path):
    cloud = CloudHandy(client_factory=lambda _: MockCloud())
    app = create_app(tmp_path / 'maximum.sqlite3', handy_cloud=cloud)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert client.put('/api/settings', json={'max_bpm': 180}).status_code == 200
        result = client.post('/api/handy/cloud', json={'connection_key': 'device', 'api_key': 'app'})
        assert result.status_code == 200
        assert result.json()['max_bpm'] == 60
        assert client.put('/api/settings', json={'max_bpm': 180, 'media_cache_mib': 64}).status_code == 200
        assert client.put('/api/settings', json={'max_bpm': 181}).status_code == 422
        assert client.get('/api/settings').json()['max_bpm'] == 180
        assert client.put('/api/settings', json={'max_bpm': 55}).status_code == 200


def test_handy_one_reports_and_validates_its_loaded_cap_through_the_app(tmp_path):
    remote = MockCloud()
    remote.info.update(hw_model_name='H01', fw_version='4.4.0')
    remote.stroke_window.update(min_absolute=3, max_absolute=107)
    cloud = CloudHandy(client_factory=lambda _: remote)
    app = create_app(tmp_path / 'h01.sqlite3', handy_cloud=cloud)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert client.put('/api/settings', json={'max_bpm': 480}).status_code == 200
        connection = client.post('/api/handy/cloud', json={'connection_key': 'device', 'api_key': 'app'})
        assert connection.status_code == 200
        assert connection.json()['max_bpm'] == 380
        assert client.get('/api/settings').json()['max_bpm'] == 480
        assert client.put('/api/settings', json={'max_bpm': 381}).status_code == 422
        assert client.put('/api/settings', json={'max_bpm': 380}).status_code == 200


def test_scheduled_cutoff_does_not_disarm_if_the_next_phase_is_already_moving():
    async def run():
        now, remote, cloud = await prepare()
        cloud.sync(sample(100, stop_at=101))
        await cloud.step()
        now[0] = 101.01
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert cloud.armed and not remote.playing
        assert [path for _, path, _ in remote.calls[-3:]] == ['/hsp/stop', '/hsp/flush', '/hsp/state']
        await cloud.step()
        assert cloud.armed and remote.playing

    asyncio.run(run())


def drive_between_cloud_steps(live, now, at):
    # Simulate a healthy 25 ms game clock separately from the slower HTTP worker.
    while now[0] + .025 < at:
        now[0] += .025
        live.tick()


def test_live_waits_for_cloud_then_uses_one_clock_for_the_first_beat(tmp_path, monkeypatch):
    async def run():
        now, remote, cloud = await prepare()
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now[0])
        store = Store(tmp_path / 'start.db')
        preset = store.save(Preset(warmup_enabled=False, tempo_percent=35))
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        live.command(Command(ticket=ticket, command_id='start', action='play', preset=preset['id'],
                             handy=True, handy_stroke=cloud.stroke, handy_connection=cloud.connection_id))
        live.handy_signal(ticket, 'handy_heartbeat:320')
        assert cloud.ack_lead == pytest.approx(.46)

        await cloud.step()
        target = cloud.prepared_start
        assert target > now[0] and not remote.playing
        assert live.view(ticket)['beat']['moving'] is False

        async def tick(at):
            drive_between_cloud_steps(live, now, at)
            now[0] = at
            live.handy_signal(ticket, 'handy_heartbeat:320')
            live.tick()
            await cloud.step()

        await tick(100.05)
        assert remote.playing
        pre_roll = live.view(ticket)
        assert pre_roll['handy_waiting'] and pre_roll['state']['elapsed'] == 0
        assert pre_roll['beat']['delay'] == pytest.approx(target - now[0])
        assert pre_roll['beat']['ticks'][0][1] == pytest.approx(target)
        peak = next(p for p in remote.points if p['x'] > cloud.stroke.lower)
        assert cloud.stream.epoch + peak['t'] / 1000 > target
        for at in (100.45, 100.65, 100.85, 101.05, target, target + .10):
            await tick(at)
        assert not live.view(ticket)['handy_waiting']
        assert live.state['elapsed'] == pytest.approx(.1)

    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['recover', 'stop', 'stop_during_check', 'pause', 'disconnect',
                                     'offline', 'stroke', 'retry', 'add_retry', 'expires_during_check', 'concurrent'])
def test_live_reconnects_a_lost_stream_without_pausing_until_retries_fail(tmp_path, monkeypatch, outcome):
    async def run():
        now, remote, cloud = await prepare()
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now[0])
        store = Store(tmp_path / 'reconnect.db')
        preset = store.save(Preset(warmup_enabled=False, tempo_percent=35, interval=(40, 40), standard_bpm=(40, 40)))
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        game = live.command(Command(ticket=ticket, command_id='start', action='play', preset=preset['id'],
                                    handy=True, handy_stroke=cloud.stroke, handy_connection=cloud.connection_id))['id']

        async def tick(at):
            drive_between_cloud_steps(live, now, at)
            now[0] = max(now[0], at)
            live.handy_signal(ticket, 'handy_heartbeat:20')
            live.tick()
            await cloud.step()

        await tick(100.)
        first = cloud.prepared_start
        for at in (100.05, 100.45, 100.65, 100.85, 101.05, first, first + .1):
            await tick(at)
        assert cloud.playing
        original_stream = remote.stream
        connection = cloud.connection_id
        if outcome == 'concurrent':
            async def fail_append_and_read(path):
                if path == '/hsp/add':
                    await cloud.check_active_stroke()
                    remote.before = None
                if path in {'/hsp/add', '/slider/stroke'}:
                    raise HandyCloudUnavailable('Нет связи с Handy Cloud')

            remote.before = fail_append_and_read
        else:
            remote.lose_next_add_reply = remote.lose_add_readback = True
        await tick(first + .45)
        assert cloud.armed and not cloud.faulted
        assert live.state['phase'] == 'play'
        elapsed = live.state['elapsed']

        if outcome == 'stop':
            live.command(Command(ticket=ticket, command_id='stop', action='handy_stop', game=game))
        elif outcome == 'stop_during_check':
            async def stop_while_checking(path):
                if path == '/info':
                    await asyncio.sleep(0)
                    live.command(Command(ticket=ticket, command_id='stop', action='handy_stop', game=game))

            remote.before = stop_while_checking
        elif outcome == 'pause':
            live.command(Command(ticket=ticket, command_id='pause', action='pause', game=game))
        elif outcome == 'disconnect':
            live.disconnect(ticket)
        elif outcome == 'offline':
            remote.offline = True
        elif outcome == 'stroke':
            remote.stroke_window = {'min': 0., 'max': .95}
        elif outcome == 'expires_during_check':
            async def expire_while_checking(path):
                if path == '/info':
                    now[0] = cloud.recovery.deadline + .025
                    live.tick()
                    assert live.state['phase'] == 'paused'
                    assert not cloud.armed

            remote.before = expire_while_checking
        elif outcome in {'retry', 'add_retry'}:
            blocked_path = '/hsp/play' if outcome == 'retry' else '/hsp/add'

            async def fail_each_write(path):
                if path == blocked_path:
                    raise HandyCloudUnconfirmed('Нет подтверждения')

            remote.before = fail_each_write

        for index in range(1, 111):
            await tick(first + .45 + index * .2)
            if outcome in {'recover', 'concurrent'} and cloud.playing and remote.stream != original_stream:
                break
        starts = [path for _, path, _ in remote.calls if path == '/hsp/setup']
        if outcome in {'recover', 'concurrent'}:
            assert len(starts) == 2 and cloud.playing and not cloud.faulted
            assert cloud.connection_id == connection
            assert sum(path == '/hstp/clocksync?s=true' for _, path, _ in remote.calls) == 2
            assert live.state['id'] == game and live.state['phase'] == 'play'
            assert live.state['elapsed'] > elapsed + CLOUD_DEVICE_TIMEOUT
        elif outcome in {'stop', 'stop_during_check', 'pause', 'disconnect'}:
            assert len(starts) == 1 and not cloud.armed and not remote.playing
            assert live.state['phase'] == ('paused' if outcome in {'pause', 'disconnect'} else 'play')
        elif outcome in {'retry', 'add_retry'}:
            assert 1 < len(starts) <= 4 and cloud.faulted and not cloud.armed
            assert live.state['phase'] == 'paused'
        else:
            assert len(starts) == 1 and cloud.faulted and not cloud.armed
            assert live.state['phase'] == 'paused'

    asyncio.run(run())


@pytest.mark.parametrize('remaining', [.08, .5])
def test_recovery_play_never_sends_motion_beyond_the_deadline(remaining):
    async def run():
        now, remote, cloud = await prepare()
        cloud.heartbeat(20)
        cutoff = now[0] + remaining
        cloud.recovery = Recovery(deadline=cutoff, retry_at=now[0], can_start=True)

        async def accept_late(path):
            if path == '/hsp/play':
                now[0] = cutoff + .02
                cloud.expire_recovery()

        remote.before = accept_late
        await cloud.step()
        writes = [body for _, path, body in remote.calls if path == '/hsp/play']
        if remaining < .1:
            assert not writes
        else:
            assert len(writes) == 1
            assert max(point['t'] for point in writes[0]['add']['points']) <= round(remaining * 1000)
            assert not cloud.armed and not remote.playing and not remote.points

    asyncio.run(run())


def test_confirmed_recovery_play_can_continue_past_the_obsolete_deadline():
    async def run():
        now, remote, cloud = await prepare()
        cloud.heartbeat(20)
        cutoff = now[0] + .8
        cloud.recovery = Recovery(deadline=cutoff, retry_at=now[0], can_start=True)
        await cloud.step()
        assert cloud.playing and not cloud.recovering
        assert cloud.recovery.deadline == cutoff
        assert max(point['t'] for point in remote.points) <= 800

        now[0] = cutoff - .1
        cloud.heartbeat(20)
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert cloud.playing and cloud.recovery is None and max(point['t'] for point in remote.points) > 800

    asyncio.run(run())


def test_replacement_play_does_not_clear_the_recovery_budget():
    async def run():
        now, remote, cloud = await prepare()
        cloud.heartbeat(20)
        recovery = Recovery(deadline=105, retry_at=now[0], attempts=2, can_start=True)
        cloud.recovery = recovery
        await cloud.step()
        assert cloud.playing and not cloud.recovering

        now[0] += .4
        cloud.heartbeat(20)
        cloud.set_stroke(StrokeRange(lower=30, upper=45))
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert remote.calls[-1][1] == '/hsp/play'
        assert cloud.recovery is recovery and recovery.attempts == 2

    asyncio.run(run())


def test_cloud_error_cannot_start_recovery_from_an_expired_game_frame():
    async def run():
        now, remote, cloud = await prepare()
        cloud.arm(True, auto_reconnect=True)
        cloud.heartbeat(20)
        cloud.sync(sample(now[0]))

        async def fail_after_the_frame_expires(path):
            if path == '/hsp/play':
                now[0] += .45
                raise HandyCloudUnavailable('Нет связи с Handy Cloud')

        remote.before = fail_after_the_frame_expires
        await cloud.step()
        assert cloud.faulted and not cloud.armed and cloud.recovery is None

    asyncio.run(run())


@pytest.mark.parametrize('started', [False, True])
def test_planned_rest_preserves_the_budget_without_pausing_a_revalidated_device(started):
    async def run():
        now, remote, cloud = await prepare()
        cloud.arm(True, auto_reconnect=True)
        cloud.heartbeat(20)
        old_budget = Recovery(deadline=101., retry_at=now[0], attempts=3, can_start=True)
        cloud.recovery = old_budget
        if started:
            cloud.sync(sample(now[0]))
            await cloud.step()
            assert cloud.playing

        cloud.sync({'moving': False})
        await cloud.step()
        now[0] = 101.1
        cloud.heartbeat(20)
        await cloud.step()
        assert not cloud.recovering and not cloud.faulted and not remote.playing
        assert cloud.recovery is old_budget and old_budget.attempts == 3

        async def fail_next_play(path):
            if path == '/hsp/play':
                raise HandyCloudUnconfirmed('Нет подтверждения')

        remote.before = fail_next_play
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert cloud.faulted and not cloud.armed and cloud.recovery is None

    asyncio.run(run())


def test_recovery_during_prepare_preserves_the_shared_first_beat(tmp_path, monkeypatch):
    async def run():
        now, remote, cloud = await prepare()
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now[0])
        store = Store(tmp_path / 'prepare-reconnect.db')
        preset = store.save(Preset(warmup_enabled=False, interval=(40, 40), standard_bpm=(40, 40)))
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        live.command(Command(ticket=ticket, command_id='start', action='play', preset=preset['id'],
                             handy=True, handy_stroke=cloud.stroke, handy_connection=cloud.connection_id))

        async def miss_first_read(path):
            if path == '/slider/stroke':
                remote.before = None
                raise HandyCloudUnavailable('Нет связи с Handy Cloud')

        remote.before = miss_first_read

        async def tick(at):
            drive_between_cloud_steps(live, now, at)
            now[0] = at
            live.handy_signal(ticket, 'handy_heartbeat:20')
            live.tick()
            await cloud.step()

        await tick(100.)
        await tick(100.1)
        await tick(100.2)
        frame = live.view(ticket)
        assert frame['state']['elapsed'] == 0 and frame['handy_waiting']
        assert not frame['beat']['moving'] and not remote.playing

        first = cloud.prepared_start
        await tick(100.25)
        frame = live.view(ticket)
        assert frame['handy_waiting'] and frame['beat']['delay'] == pytest.approx(first - now[0])
        await tick(first - .1)
        await tick(first)
        await tick(first + .1)
        assert not live.view(ticket)['handy_waiting']
        assert live.state['elapsed'] == pytest.approx(.1)

    asyncio.run(run())


def test_failed_stop_during_rest_fences_the_next_recovery_play():
    async def run():
        now, remote, cloud = await prepare()
        cloud.arm(True, auto_reconnect=True)
        cloud.heartbeat(20)
        cloud.sync(sample(now[0]))
        cloud.recovery = Recovery(deadline=120., retry_at=now[0], attempts=1, can_start=True)
        await cloud.step()
        assert cloud.playing and not cloud.recovering

        async def miss_stop(path):
            if path in {'/hsp/stop', '/hsp/flush'}:
                raise HandyCloudUnconfirmed('Нет подтверждения остановки')

        remote.before = miss_stop
        cloud.sync({'moving': False})
        await cloud.step()
        assert cloud.unconfirmed and remote.playing and remote.points
        verify_at = cloud.verify_at

        remote.before = None
        now[0] += .5
        cloud.heartbeat(20)
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert sum(path == '/hsp/setup' for _, path, _ in remote.calls) == 1
        assert cloud.verify_at == verify_at and not cloud.playing

        while now[0] < verify_at + .1:
            now[0] += .25
            cloud.heartbeat(20)
            cloud.sync(sample(now[0]))
            await cloud.step()
        paths = [path for _, path, _ in remote.calls]
        assert paths.count('/hsp/setup') == 2 and cloud.playing
        last_stop = max(i for i, path in enumerate(paths) if path == '/hsp/stop')
        last_setup = max(i for i, path in enumerate(paths) if path == '/hsp/setup')
        assert paths[last_stop:last_stop + 3] == ['/hsp/stop', '/hsp/flush', '/hsp/state']
        assert last_stop + 2 < last_setup

    asyncio.run(run())


@pytest.mark.parametrize('heartbeat_first', [False, True])
def test_expired_control_during_clock_gap_requires_protective_pause(heartbeat_first):
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        cloud.arm(True, auto_reconnect=True)
        cloud.heartbeat(20)
        cloud.sync(sample(now[0]) | {'context': ('one', 'play')})
        await cloud.step()
        assert remote.playing
        now[0] += 3.1
        if heartbeat_first:
            cloud.heartbeat(20)
        await cloud.step()
        assert cloud.faulted and not cloud.armed and not remote.playing
        assert cloud.recovery is None

    asyncio.run(run())


@pytest.mark.parametrize('when', ['before_gap', 'during_gap'])
def test_unconfirmed_stroke_change_blocks_clock_restart(when):
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        cloud.arm(True, auto_reconnect=True)
        cloud.heartbeat(20)
        cloud.sync(sample(now[0]) | {'context': ('one', 'play')})
        await cloud.step()
        assert remote.playing
        if when == 'during_gap':
            now[0] += .35
        cloud.set_stroke(StrokeRange(lower=10, upper=95))
        if when == 'before_gap':
            now[0] += .35
        await cloud.step()
        assert not remote.playing and cloud.faulted and not cloud.armed
        assert cloud.recovery is None

    asyncio.run(run())


@pytest.mark.parametrize('next_context', [None, ('one', 'play')])
def test_missing_sensor_context_cannot_turn_clock_gap_into_network_restart(next_context):
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        cloud.arm(True, auto_reconnect=True)
        cloud.heartbeat(20)
        cloud.sync(sample(now[0]) | {'context': None})
        await cloud.step()
        assert remote.playing
        now[0] += 1.9
        cloud.heartbeat(20)
        cloud.sync(sample(now[0]) | {'context': next_context})
        await cloud.step()
        assert not remote.playing and cloud.faulted and not cloud.armed
        assert cloud.recovery is None

    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['recover', 'pause', 'stop', 'hidden', 'changed', 'no_ack',
                                     'late', 'unconfirmed', 'no_heartbeat', 'unstable', 'new_device',
                                     'tick_first', 'civet_drop'])
def test_short_clock_gap_requires_fresh_control_and_stable_unchanged_frames(outcome):
    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        cloud.arm(True, auto_reconnect=True)
        cloud.heartbeat(20)
        context = ('one', 'play')
        cloud.sync(sample(now[0]) | {'context': context})
        await cloud.step()
        assert remote.playing
        remote.calls.clear()
        now[0] += 1.9 if outcome == 'tick_first' else .35
        if outcome == 'tick_first':
            cloud.heartbeat(20)
            cloud.sync(sample(now[0]) | {'context': context})
        if outcome == 'unconfirmed':
            remote.lose_next_hsp_state = True
        await cloud.step()
        assert not remote.playing and not remote.points
        assert [path for _, path, _ in remote.calls][:3] == ['/hsp/stop', '/hsp/flush', '/hsp/state']
        if outcome == 'unconfirmed':
            assert cloud.faulted and not cloud.armed
            return
        assert cloud.recovering and cloud.clock_challenge
        token = cloud.clock_challenge
        if outcome == 'pause':
            cloud.pause()
        elif outcome == 'stop':
            cloud.arm(False)
        elif outcome == 'hidden':
            cloud.clock_ack(token, visible=False)
        elif outcome == 'changed':
            context = ('one', 'edge_hold')
        elif outcome == 'new_device':
            remote.info['fw_version'] = '9.9.9'
        elif outcome == 'civet_drop':
            async def drop(path):
                if path == '/hsp/setup':
                    cloud.check_clock_context = lambda _: False
            remote.before = drop
        elif outcome == 'late':
            now[0] = 103.01
        for i in range(65):
            now[0] += .12 if outcome == 'unstable' else .05
            if outcome != 'no_heartbeat':
                cloud.heartbeat(20)
            if outcome not in {'hidden', 'no_heartbeat', 'tick_first'}:
                cloud.clock_ack('stale' if outcome == 'no_ack' else token, visible=True)
            cloud.sync(sample(now[0]) | {'context': context})
            await cloud.step()
            if i == 0:
                assert not remote.playing
            if remote.playing:
                break
        if outcome == 'recover':
            assert remote.playing and not cloud.recovering and now[0] < 103
            assert max(t for t, _ in cloud.stream.points) <= 103
        else:
            assert not cloud.armed and not remote.playing
            assert not any(path == '/hsp/play' for _, path, _ in remote.calls)

    asyncio.run(run())


def test_stale_frame_during_unconfirmed_play_disarms_without_a_retry():
    async def run():
        now, remote, cloud = await prepare()
        send = remote.request

        async def reply(method, path, body=None):
            state = await send(method, path, body)
            if path == '/hsp/play':
                now[0] += .40
                return state | {'stream_id': 0, 'play_state': 2}
            return state

        remote.request = reply
        await cloud.step()
        assert not remote.playing and not remote.points
        assert not cloud.armed and cloud.faulted
        now[0] += .7
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert sum(path == '/hsp/play' for _, path, _ in remote.calls) == 1

    asyncio.run(run())


def test_planned_green_light_cutoff_does_not_freeze_game_time(tmp_path, monkeypatch):
    async def run():
        now = [100.]
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now[0])
        remote = MockCloud()
        cloud = CloudHandy(client_factory=lambda _: remote, clock=lambda: now[0])
        await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
        store = Store(tmp_path / 'green-light.sqlite3')
        store.settings(SettingsInput(max_bpm=60))
        config = Preset(warmup_enabled=False, interval=(1, 1), patterns=('red_green',)).model_dump()
        for event in ('edge', 'ruin', 'full'):
            config[event].update(enabled=False, count=(0, 0))
        config.update(final={'full': 0, 'ruin': 0, 'denial': 100}, denial_enabled=True)
        config['stroking'].update(light_cycles=(2, 2), red_seconds=(2, 2), green_seconds=(3, 3))
        preset = store.save(Preset.model_validate(config))
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        live.command(Command(ticket=ticket, command_id='start', action='play', preset=preset['id'],
                             handy=True, handy_stroke=cloud.stroke, handy_connection=cloud.connection_id))
        live.handy_signal(ticket, 'handy_heartbeat:20')
        for ms in range(1, 18501):
            now[0] = 100 + ms / 1000
            if ms % 500 == 0:
                live.handy_signal(ticket, 'handy_heartbeat:20')
            if ms % 25 == 0:
                live.tick()
            if ms % 51 == 0:
                await cloud.step()
            if live.state['elapsed'] >= 6.1:
                break
        assert live.state['elapsed'] >= 6.1
        assert live.state['pattern'] == 'red_light'

    asyncio.run(run())


@pytest.mark.parametrize('server_time', [False, 0, 1_700_000_000])
def test_invalid_cloud_server_time_cannot_send_motion(server_time):
    async def run():
        _, remote, cloud = await prepare()
        request = remote.request

        async def reply(method, path, body=None):
            if path == '/servertime':
                return {'server_time': server_time}
            return await request(method, path, body)

        remote.request = reply
        await cloud.step()
        assert cloud.faulted and not cloud.armed
        assert not any(path in {'/hsp/play', '/hsp/setup'} for _, path, _ in remote.calls)

    asyncio.run(run())


@pytest.mark.parametrize('synced', [{}, {'time': 1000, 'clock_offset': 12, 'rtd': False}])
def test_configure_requires_a_valid_clock_sync_reply(synced):
    async def run():
        remote = MockCloud()
        request = remote.request

        async def reply(method, path, body=None):
            if path == '/hstp/clocksync?s=true':
                return synced
            return await request(method, path, body)

        remote.request = reply
        cloud = CloudHandy(client_factory=lambda _: remote)
        with pytest.raises(HandyCloudError, match='синхронизацию часов'):
            await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
        assert not cloud.available and not cloud.armed

    asyncio.run(run())


@pytest.mark.parametrize('confirmed', [False, True])
def test_replacement_readback_at_scheduled_stop_preserves_only_confirmed_permission(confirmed):
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        assert remote.playing
        request = remote.request
        readback = False

        async def reply(method, path, body=None):
            nonlocal readback
            state = await request(method, path, body)
            if path == '/hsp/state' and remote.playing:
                readback = True
                now[0] = 100.46
                if confirmed:
                    return state
                return state | {'stream_id': 0, 'play_state': 2}
            if path == '/hsp/play':
                return state | {'stream_id': 0, 'play_state': 2}
            return state

        remote.request = reply
        now[0] = 100.43
        cloud.set_stroke(StrokeRange(lower=45, upper=50))
        cloud.heartbeat()
        cloud.sync(sample(now[0], stop_at=100.50))
        await cloud.step()
        assert readback
        assert not remote.playing and not remote.points
        assert cloud.armed is confirmed and cloud.faulted is not confirmed
        remote.request = request
        now[0] = 100.95
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert sum(path == '/hsp/play' for _, path, _ in remote.calls) == (3 if confirmed else 2)

    asyncio.run(run())


def test_unconfirmed_replacement_after_old_cutoff_cannot_restart_in_next_phase():
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        request = remote.request

        async def reply(method, path, body=None):
            state = await request(method, path, body)
            if path == '/hsp/play':
                now[0] = 100.51
                cloud.sync(sample(now[0]))
                return state | {'stream_id': 0, 'play_state': 2}
            return state

        remote.request = reply
        now[0] = 100.43
        cloud.set_stroke(StrokeRange(lower=45, upper=50))
        cloud.heartbeat()
        cloud.sync(sample(now[0], stop_at=100.50))
        await cloud.step()
        assert not remote.playing and not remote.points
        assert not cloud.armed and cloud.faulted

    asyncio.run(run())


@pytest.mark.parametrize('explicit_pause', [False, True])
def test_unconfirmed_replacement_requires_reconnect_after_pause_or_rest(explicit_pause):
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        request = remote.request

        async def reply(method, path, body=None):
            state = await request(method, path, body)
            if path == '/hsp/play':
                if explicit_pause:
                    cloud.pause()
                else:
                    cloud.sync({'moving': False})
                return state | {'stream_id': 0, 'play_state': 2}
            return state

        remote.request = reply
        now[0] = 100.40
        cloud.set_stroke(StrokeRange(lower=45, upper=50))
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert not remote.playing and not remote.points
        assert not cloud.armed and cloud.unconfirmed
        now[0] = cloud.verify_at
        await cloud.step()
        assert not cloud.armed and not cloud.unconfirmed
        assert not cloud.available and cloud.can_reconnect
        assert 'не подтвердил' in cloud.message

    asyncio.run(run())


def test_unexpected_worker_error_stops_and_flushes_before_exit():
    async def run():
        _, remote, cloud = await prepare()
        await cloud.step()
        assert remote.playing

        async def broken_step():
            raise RuntimeError('worker failure')

        cloud.step = broken_step
        await cloud.run()
        assert not remote.playing and not remote.points
        assert not cloud.available and not cloud.armed

    asyncio.run(run())


def test_preroll_holds_position_and_late_state_confirmation_stops_the_stream():
    async def run():
        now, remote, cloud = await prepare()
        cloud.set_stroke(StrokeRange(lower=0, upper=100))
        cloud.sync(sample(100) | {'prepare': True})
        await cloud.step()
        start_at, move_from = cloud.prepared_start, cloud.stream.move_from
        assert move_from < start_at and not remote.playing
        request = remote.request

        async def reply(method, path, body=None):
            result = await request(method, path, body)
            if path == '/hsp/play':
                initial = [p['x'] for p in remote.points if p['t'] / 1000 + cloud.stream.epoch < move_from - .001]
                assert initial and set(initial) == {20}
                return result | {'play_state': 4}
            if path == '/hsp/state' and remote.playing:
                now[0] = start_at + .02
                cloud.heartbeat()
                cloud.sync(sample(now[0]))
            return result

        remote.request = reply
        now[0] += .05
        cloud.sync(sample(now[0]) | {'start_at': start_at})
        await cloud.step()
        assert cloud.faulted and not cloud.armed and not remote.playing and not remote.points
        assert cloud.message == 'Handy не успел подтвердить общий старт'

    asyncio.run(run())


@pytest.mark.parametrize(('initial_delay', 'confirmed_delay', 'notice', 'playing'), [
    (500, 500, .25, False), (320, 320, .25, False), (10, 10, .25, True),
    (10, 320, .25, False), (10, 600, .50, False),
])
def test_common_start_uses_browser_latency_to_check_ack_deadline(initial_delay, confirmed_delay, notice, playing):
    async def run():
        now, remote, cloud = await prepare()
        cloud.heartbeat(initial_delay)
        cloud.sync(sample(now[0]) | {'prepare': True})
        await cloud.step()
        start_at = cloud.prepared_start
        request = remote.request

        async def reply(method, path, body=None):
            result = await request(method, path, body)
            if path == '/hsp/play':
                now[0] = start_at - notice
                cloud.heartbeat(confirmed_delay)
                cloud.sync(sample(now[0]) | {'start_at': start_at})
            return result

        remote.request = reply
        now[0] += .06
        cloud.sync(sample(now[0]) | {'start_at': start_at})
        await cloud.step()
        assert remote.playing == cloud.armed == bool(remote.points) == playing
        if not playing:
            assert cloud.faulted and cloud.message == 'Handy не успел подтвердить общий старт'

    asyncio.run(run())


def test_initial_cloud_packet_moves_on_the_first_slow_beat():
    async def run():
        now, remote, cloud = await prepare()
        cloud.set_stroke(StrokeRange(lower=20, upper=100))
        cloud.sync(sample(now[0]) | {'prepare': True})
        await cloud.step()
        start_at = cloud.prepared_start
        meter = Metronome()
        meter.update('steady', 8, 'play', start_at, scheduled_start=True)

        def motion_frame():
            return meter.motion_frame(now[0], preparing=True, lookahead=HORIZON) | {'start_at': start_at}

        async def delay_reply(path):
            if path == '/hsp/play':
                now[0] += .51
                cloud.heartbeat(20)
                cloud.sync(motion_frame())

        remote.before = delay_reply
        now[0] += .05
        cloud.sync(motion_frame())
        await cloud.step()
        assert remote.playing
        first_beat = (start_at - cloud.stream.epoch) * 1000
        assert remote.points[-1]['t'] > first_beat and remote.points[-1]['x'] > 20

    asyncio.run(run())


@pytest.mark.parametrize(('second_rtt', 'prepared'), [(.4, True), (1.3, False)])
def test_cloud_clock_retries_a_slow_probe_before_setting_up_motion(second_rtt, prepared):
    async def run():
        now, remote, cloud = await prepare()
        clock_delays = iter([1.4, second_rtt])

        async def delay_reply(path):
            if path == '/servertime':
                now[0] += next(clock_delays)
                cloud.heartbeat()
                cloud.sync(sample(now[0]) | {'prepare': True})

        remote.before = delay_reply
        cloud.sync(sample(now[0]) | {'prepare': True})
        await cloud.step()
        paths = [path for _, path, _ in remote.calls]
        assert paths.count('/servertime') == 2
        assert ('/hsp/setup' in paths) == prepared
        assert '/hsp/play' not in paths
        if prepared:
            assert cloud.stream.cloud_offset == pytest.approx(1_700_000_000_000 - 101_600, abs=.01, rel=0)
            assert cloud.armed
        else:
            assert not cloud.armed and cloud.faulted
            assert cloud.message == 'Handy Cloud не подтвердил часы с допустимой задержкой'

    asyncio.run(run())


def test_cloud_clock_measures_the_exchange_after_tls_connection(monkeypatch):
    now = [100.]

    class Connection:
        status = 200

        def connect(self):
            now[0] += .3

        def request(self, method, path, body, headers):
            assert method == 'GET' and path.endswith('/servertime')
            assert now[0] == pytest.approx(100.3)

        def getresponse(self):
            now[0] += .2
            return self

        def read(self, limit):
            return b'{"server_time":1700000000000}'

        def close(self):
            pass

    monkeypatch.setattr('edging_hub.handy_cloud.HTTPSConnection', lambda *_args, **_options: Connection())
    monkeypatch.setattr('edging_hub.handy_cloud.perf_counter', lambda: now[0])
    api = CloudAPI(CloudCredentials(connection_key='device', api_key='application'))
    sample = asyncio.run(api.request('GET', '/servertime'))
    assert sample['exchange'] == pytest.approx((100.3, 100.5))


def test_cloud_reuses_the_add_connection_without_sharing_it_with_stop(monkeypatch):
    opened = []
    sent = []

    class Connection:
        status = 200
        sock = None

        def connect(self):
            self.sock = object()
            opened.append(self)

        def request(self, method, path, body, headers):
            sent.append((self, path))

        def getresponse(self):
            return self

        def read(self, limit):
            return b'{"result":{"points":1}}'

        def close(self):
            self.sock = None

    async def run():
        api = CloudAPI(CloudCredentials(connection_key='device', api_key='application'))
        await api.request('PUT', '/hsp/add', {'points': []})
        await api.request('PUT', '/hsp/add', {'points': []})
        await api.request('PUT', '/hsp/stop')
        assert len(opened) == 2 and sent[0][0] is sent[1][0] and sent[2][0] is not sent[0][0]
        await api.request('GET', '/settings/slider')
        await api.request('GET', '/settings/slider')
        assert len(opened) == 3 and sent[3][0] is sent[4][0] is opened[2]
        # A concurrent watcher (or a cancelled read still in a thread) cannot block a fresh read.
        with api.profile_lock:
            await asyncio.wait_for(api.request('GET', '/settings/slider'), 1)
            await asyncio.wait_for(api.request('PUT', '/hsp/stop'), 1)
        assert len(opened) == 5 and sent[5][0] is opened[3] and sent[6][0] is opened[4]

    monkeypatch.setattr('edging_hub.handy_cloud.HTTPSConnection', lambda *_args, **_options: Connection())
    asyncio.run(run())


def test_stroke_changes_recompute_untransmitted_start_and_expired_plans_are_never_sent():
    async def run():
        now, remote, cloud = await prepare()
        cloud.sync(sample(100) | {'prepare': True})
        await cloud.step()
        original_start = cloud.prepared_start
        cloud.set_stroke(StrokeRange(lower=90, upper=100))
        updated = cloud.prepared_start
        assert updated > original_start
        cloud.sync(sample(100) | {'start_at': original_start})
        await cloud.step()
        assert not remote.playing
        now[0] = updated + .01
        cloud.heartbeat()
        cloud.sync(sample(now[0]) | {'start_at': updated})
        await cloud.step()
        assert not any(path == '/hsp/play' for _, path, _ in remote.calls)
        assert not cloud.armed

    asyncio.run(run())


def test_service_pro_records_controller_range_and_limits_queued_motion(tmp_path):
    from types import SimpleNamespace

    from edging_hub.civet.capture import CivetCapture
    from edging_hub.civet.transport import SimulatedTransport

    async def run():
        now, remote, cloud = await prepare(ProMockCloud())
        capture = CivetCapture(tmp_path/'civet.db', SimulatedTransport())
        live = LiveGame(Store(tmp_path/'game.db'), handy_cloud=cloud, civet=capture)
        capture.begin('service', 'service', 0, parameters={}, with_handy=True)
        live.handy_selected = True
        live.civet_wait_since = -400.
        state = dict(phase='edge_ready', civet_wait=True, bpm=60)
        assert live.handy_cutoff(state, None) == 100.
        assert live.handy_cutoff(state, 99.5) == 99.5
        assert live.handy_cutoff(dict(state, phase='edge_hold'), None) is None
        live.civet_wait_since = -399.
        cloud.sync(sample(100., stop_at=live.handy_cutoff(state, None)))
        await cloud.step()
        assert remote.playing and cloud.stream.points[-1][0] <= 101.
        now[0] += .1
        info = live.service_motion(state)
        assert info['stream_active'] and not info['stopped']
        assert info['requested'] == cloud.stroke.model_dump()
        assert info['effective'] == cloud.effective_stroke.model_dump()
        assert live.service_motion(dict(state, phase='rest', bpm=0))['stop_reason'] == 'rest'
        live.game = SimpleNamespace(edge_window=1, edge_context='edge')
        live.state = dict(state, phase='paused', id='service', elapsed=1., bpm=0)
        live.sync_civet(live.state)
        assert capture.snapshot['handy_motion']['stream_active']
        cloud.pause()
        await cloud.step()
        live.tick()
        info = capture.snapshot['handy_motion']
        assert info['stop_reason'] == 'paused' and info['stopped'] and not info['stream_active']

    asyncio.run(run())


def test_scheduled_resume_uses_the_same_first_tick_in_browser_and_handy():
    meter = Metronome()
    meter.update('steady', 60, 'play', 100)
    meter.update('steady', 0, 'rest', 100.58)
    meter.update('steady', 60, 'play', 103, scheduled_start=True)
    browser = meter.frame(102.48)
    device = meter.motion_frame(102.48, preparing=True)
    assert browser['delay'] == pytest.approx(.52)
    assert browser['ticks'][0] == device['ticks'][0] == (1, 103, 1)


def test_media_ack_cannot_release_a_failed_handy_start(tmp_path, monkeypatch):
    async def run():
        now, _, cloud = await prepare()
        monkeypatch.setattr('edging_hub.live.perf_counter', lambda: now[0])
        store = Store(tmp_path / 'media-start.db')
        preset = store.save(Preset(warmup_enabled=False, tempo_percent=35))
        live = LiveGame(store, handy_cloud=cloud)
        ticket = live.connect()
        start = Command(ticket=ticket, command_id='start', action='play', preset=preset['id'],
                        handy=True, handy_stroke=cloud.stroke, handy_connection=cloud.connection_id)
        live.command(start)
        cloud.arm(False)
        now[0] += .1
        shown = Command(ticket=ticket, command_id='shown', action='shown', game=live.game.id, painted_at=now[0])
        assert live.command(shown)['phase'] == 'paused'
        assert live.state['elapsed'] == 0 and not live.view(ticket)['beat']['moving']

    asyncio.run(run())


def test_lost_stop_ack_is_rechecked_without_rearming():
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        request = remote.request
        lost = True

        async def reply(method, path, body=None):
            nonlocal lost
            result = await request(method, path, body)
            if path == '/hsp/stop' and lost:
                lost = False
                raise HandyCloudError('Нет подтверждения от Handy Cloud')
            return result

        remote.request = reply
        cloud.stop()
        await cloud.step()
        assert not cloud.armed and not cloud.available and not remote.playing
        assert cloud.verify_at == now[0] + CLOUD_DEVICE_TIMEOUT
        now[0] = cloud.verify_at
        await cloud.step()
        assert cloud.available and not cloud.armed and not remote.playing
        assert sum(path == '/hsp/play' for _, path, _ in remote.calls) == 1

    asyncio.run(run())


def test_reconnect_can_retry_an_unconfirmed_normal_stop_after_the_network_recovers(tmp_path):
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        assert remote.playing

        cloud.pause()
        remote.offline = True
        await cloud.step()
        assert cloud.unconfirmed and not cloud.faulted
        now[0] = cloud.verify_at
        await cloud.step()
        assert cloud.unconfirmed and not cloud.available and cloud.verify_at is None

        remote.offline = False
        app = create_app(tmp_path / 'handy.db', handy_cloud=cloud)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
            status = (await client.get('/api/handy')).json()
            assert status['can_reconnect'] and not status['ready']
            old_connection = cloud.connection_id

            async def lose_connection_check(path):
                if path == '/connected':
                    raise HandyCloudError('Нет подтверждения от Handy Cloud')

            remote.before = lose_connection_check
            response = await client.post('/api/handy/cloud/reconnect', json={})
            assert response.status_code == 409
            assert not cloud.unconfirmed and not remote.playing and not remote.points
            status = (await client.get('/api/handy')).json()
            assert status['can_reconnect'] and not status['ready'] and status['connection_id'] is None
            cloud.arm(True)
            assert not cloud.armed

            remote.before = None
            response = await client.post('/api/handy/cloud/reconnect', json={})
            assert response.status_code == 200
            assert response.json()['ready'] and response.json()['connection_id'] != old_connection
        assert not remote.playing and not remote.points
        assert cloud.available and not cloud.unconfirmed and not cloud.armed

    asyncio.run(run())


@pytest.mark.parametrize('supply_keys', [False, True])
def test_handy_connect_checks_that_the_remote_stream_is_stopped_and_empty(supply_keys):
    async def run():
        _, remote, cloud = await prepare()

        async def lose_stroke_check(path):
            if path == '/slider/stroke':
                raise HandyCloudError('Нет подтверждения от Handy Cloud')

        remote.before = lose_stroke_check
        await cloud.step()
        assert cloud.faulted and not cloud.unconfirmed and not cloud.armed

        remote.before = None
        remote.playing = True
        remote.points = [{'t': 0, 'x': 20}]
        credentials = CloudCredentials(connection_key='device', api_key='application') if supply_keys else None
        before = len(remote.calls)
        with pytest.raises(HandyCloudError, match='Остановите Handy'):
            await cloud.configure(credentials)
        assert all(method == 'GET' for method, _, _ in remote.calls[before:])
        assert not cloud.available and not cloud.armed

        remote.playing = False
        remote.points = []
        await cloud.configure(credentials)
        assert cloud.available and not cloud.armed

    asyncio.run(run())


def test_network_failure_during_stop_keeps_the_first_handy_fault():
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        now[0] += .4
        cloud.sync(sample(now[0]))

        async def lose_add_reply(path):
            if path == '/hsp/add':
                remote.stroke_window['max'] = .8
                await cloud.check_active_stroke()
                raise HandyCloudError('Нет подтверждения от Handy Cloud')

        remote.before = lose_add_reply
        await cloud.step()
        assert cloud.unconfirmed
        now[0] = cloud.verify_at
        await cloud.step()
        assert not cloud.unconfirmed and not cloud.available
        assert cloud.message.startswith('Аппаратный ход изменился')

    asyncio.run(run())


@pytest.mark.parametrize('acknowledgment', ['accepted', 'old_tail', 'late', 'paused'])
def test_lost_add_ack_needs_fresh_confirmation_before_the_old_buffer_ends(acknowledgment):
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        old_end = cloud.stream.points[-1][0]
        old_tail = remote.tail
        request = remote.request

        async def reply(method, path, body=None):
            result = await request(method, path, body)
            if path == '/hsp/state' and remote.playing:
                if acknowledgment == 'old_tail':
                    return result | {'tail_point_stream_index': old_tail}
                if acknowledgment == 'late':
                    now[0] = old_end
                if acknowledgment == 'paused':
                    cloud.pause()
            return result

        remote.request = reply
        remote.lose_next_add_reply = True
        now[0] += .4
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        count = len(remote.calls)
        await cloud.step()

        paths = [path for _, path, _ in remote.calls[count:]]
        assert paths[:2] == ['/hsp/add', '/hsp/state']
        assert paths.count('/hsp/add') == 1
        if acknowledgment == 'accepted':
            assert cloud.armed and cloud.playing and remote.playing
            assert cloud.verify_at is None and cloud.stream.points[-1][0] > old_end
            assert '/hsp/stop' not in paths
            now[0] += .4
            cloud.heartbeat()
            cloud.sync(sample(now[0]))
            await cloud.step()
            assert cloud.playing and remote.calls[-1][1] == '/hsp/add'
        else:
            assert not cloud.armed and not remote.playing and not remote.points
            assert cloud.unconfirmed and cloud.verify_at is not None

    asyncio.run(run())


def test_pausing_cancels_a_pending_add_readback_and_stops_the_device():
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        request = remote.request
        readback_started = asyncio.Event()

        async def reply(method, path, body=None):
            if path == '/hsp/state' and remote.playing:
                readback_started.set()
                await asyncio.Event().wait()
            return await request(method, path, body)

        remote.request = reply
        remote.lose_next_add_reply = True
        now[0] += .4
        cloud.sync(sample(now[0]))
        step = asyncio.create_task(cloud.step())
        try:
            await asyncio.wait_for(readback_started.wait(), 1)
            assert remote.playing
            cloud.pause()
            await asyncio.wait_for(asyncio.shield(step), .25)
            assert not remote.playing and not remote.points
            assert cloud.unconfirmed and not cloud.armed
        finally:
            step.cancel()
            await asyncio.gather(step, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize('stage', ['connect', 'response', 'malformed', 'device_offline'])
def test_cloud_reconciles_only_missing_transport_confirmation(stage, monkeypatch, caplog):
    calls = []

    class Connection:
        status = 200
        sock = None

        def connect(self):
            if stage == 'connect':
                raise ConnectionRefusedError('private device key')
            self.sock = object()

        def request(self, method, path, body, headers):
            calls.append((method, path))

        def getresponse(self):
            if stage == 'response':
                raise TimeoutError('private device key')
            return self

        def read(self, limit):
            if stage == 'device_offline':
                return b'{"error":{"code":1001,"name":"DeviceNotConnected","connected":false}}'
            return b'{"result":null}'

        def close(self):
            pass

    monkeypatch.setattr('edging_hub.handy_cloud.HTTPSConnection', lambda *_args, **_options: Connection())
    api = CloudAPI(CloudCredentials(connection_key='private-device-key', api_key='private-application-key'))
    with pytest.raises(HandyCloudError) as failure:
        asyncio.run(api.request('PUT', '/hsp/add', {'points': []}))

    expected = {'connect': HandyCloudUnavailable, 'response': HandyCloudUnconfirmed,
                'malformed': HandyCloudError, 'device_offline': HandyCloudUnavailable}[stage]
    assert type(failure.value) is expected
    assert len(calls) == (0 if stage == 'connect' else 1)
    if stage in {'connect', 'response'}:
        assert f'phase={stage}' in caplog.text
    assert all(secret not in caplog.text for secret in ('private-device-key', 'private-application-key',
                                                         'private device key'))


@pytest.mark.parametrize('operation', ['/hsp/play', '/hsp/add'])
def test_transitional_reply_is_checked_against_fresh_state(operation):
    async def run():
        now, remote, cloud = await prepare()
        if operation == '/hsp/add':
            await cloud.step()
            now[0] += .4
            cloud.sync(sample(now[0]))
        request = remote.request

        async def reply(method, path, body=None):
            result = await request(method, path, body)
            if path == operation:
                return result | {'play_state': 4}
            if path == '/hsp/state':
                return result | {'stream_id': str(result['stream_id'])}
            return result

        remote.request = reply
        await cloud.step()
        assert cloud.armed and remote.playing
        assert remote.calls[-2][1] == operation and remote.calls[-1][1] == '/hsp/state'
        assert sum(path == '/hsp/play' for _, path, _ in remote.calls) == 1
        assert not any(path == '/hsp/stop' for _, path, _ in remote.calls)

    asyncio.run(run())


def test_mismatched_stream_confirmed_by_state_stops_motion():
    async def run():
        _, remote, cloud = await prepare()
        request = remote.request

        async def reply(method, path, body=None):
            result = await request(method, path, body)
            if path in {'/hsp/play', '/hsp/state'} and remote.playing:
                return result | {'stream_id': 0}
            return result

        remote.request = reply
        await cloud.step()
        assert not cloud.armed and not remote.playing
        assert sum(path == '/hsp/play' for _, path, _ in remote.calls) == 1
        assert [path for _, path, _ in remote.calls][-4:] == ['/hsp/state', '/hsp/stop', '/hsp/flush', '/hsp/state']

    asyncio.run(run())


def test_state_readback_must_confirm_new_points_not_only_playing():
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        now[0] += .4
        cloud.sync(sample(now[0]))
        request = remote.request

        async def reply(method, path, body=None):
            if path == '/hsp/add':
                return {'play_state': 4, 'stream_id': remote.stream, 'tail_point_stream_index': remote.tail}
            return await request(method, path, body)

        remote.request = reply
        await cloud.step()
        assert not cloud.armed and not remote.playing and not remote.points

    asyncio.run(run())


def test_setup_requires_confirmed_stream_id_before_play():
    async def run():
        _, remote, cloud = await prepare()
        request = remote.request

        async def reply(method, path, body=None):
            result = await request(method, path, body)
            if path == '/hsp/setup':
                return {'play_state': 0}
            if path == '/hsp/state':
                return result | {'stream_id': 0}
            return result

        remote.request = reply
        await cloud.step()
        assert not remote.playing and not cloud.armed
        assert not any(path == '/hsp/play' for _, path, _ in remote.calls)

    asyncio.run(run())


@pytest.mark.parametrize('held_path', ['/hsp/setup', '/hsp/play', '/hsp/add'])
def test_cloud_stop_fences_late_response(held_path):
    async def run():
        now, remote, cloud = await prepare()
        if held_path == '/hsp/add':
            await cloud.step()
            now[0] += .4
            cloud.sync(sample(now[0]))
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(path):
            if path == held_path:
                entered.set()
                await release.wait()

        remote.before = hold
        task = asyncio.create_task(cloud.step())
        await asyncio.wait_for(entered.wait(), 1)
        cloud.arm(False)
        release.set()
        await task
        await cloud.step()
        paths = [path for _, path, _ in remote.calls]
        assert paths[-3:] == ['/hsp/stop', '/hsp/flush', '/hsp/state']
        assert not remote.playing and not remote.points
        if held_path == '/hsp/setup':
            assert '/hsp/play' not in paths

    asyncio.run(run())


def test_cloud_loss_leaves_short_finite_buffer_and_requires_reconnect():
    async def run():
        now, remote, cloud = await prepare()
        await cloud.step()
        accepted = remote.points.copy()
        remote.offline = True
        now[0] += .4
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert cloud.armed is False and cloud.available is False
        assert remote.points == accepted and accepted[-1]['t'] <= HORIZON * 1000
        assert 'не подтверждена' in cloud.message
        remote.offline = False
        count = len(remote.calls)
        cloud.heartbeat()
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert len(remote.calls) == count

        now, remote, cloud = await prepare()
        await cloud.step()
        now[0] += LEASE + .01
        cloud.heartbeat()  # A frame arriving after expiry must not renew the lease.
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert not cloud.armed and not remote.playing and not remote.points

    asyncio.run(run())


def test_failed_device_replacement_disables_previously_connected_device():
    async def run():
        now, remote, cloud = await prepare()
        cloud.arm(False)
        other = MockCloud()
        other.offline = True
        cloud.client_factory = lambda _: other
        with pytest.raises(HandyCloudError):
            await cloud.configure(CloudCredentials(connection_key='other', api_key='application'))
        assert not cloud.available
        cloud.arm(True)
        cloud.sync(sample(now[0]))
        await cloud.step()
        assert not remote.playing

    asyncio.run(run())


@pytest.mark.parametrize('stale_reply', [False, True])
def test_delayed_delivery_keeps_stop_unconfirmed_until_a_second_check(tmp_path, stale_reply):
    async def run():
        remote = MockCloud()
        remote.info['hw_model_name'] = 'H01'
        remote.stroke_window.update(min_absolute=0., max_absolute=104.)
        now, remote, cloud = await prepare(remote)
        assert cloud.maximum_bpm == 380

        request = remote.request
        lose_readback = stale_reply

        async def delay_play(method, path, body=None):
            nonlocal lose_readback
            if path == '/hsp/play':
                remote.calls.append((method, path, body))
                if stale_reply:
                    return {'play_state': 2, 'points': 0}
                raise HandyCloudError('Timeout')
            if path == '/hsp/state' and lose_readback:
                lose_readback = False
                raise HandyCloudError('Timeout')
            return await request(method, path, body)

        remote.request = delay_play
        await cloud.step()
        assert not cloud.available and cloud.unconfirmed and not remote.playing
        with pytest.raises(HandyCloudError):
            await cloud.configure(CloudCredentials(connection_key='device', api_key='application'))
        late_play = next(body for _, path, body in remote.calls if path == '/hsp/play')
        remote.request = request
        await remote.request('PUT', '/hsp/play', late_play)
        assert remote.playing and cloud.unconfirmed
        now[0] = cloud.verify_at + .01
        entered, release = asyncio.Event(), asyncio.Event()

        async def delay_stop(path):
            if path == '/hsp/stop':
                entered.set()
                await release.wait()

        remote.before = delay_stop
        cleanup = asyncio.create_task(cloud.step())
        await asyncio.wait_for(entered.wait(), 1.)
        other = MockCloud()
        cloud.client_factory = lambda _: other
        try:
            with pytest.raises(HandyCloudError):
                await cloud.configure(CloudCredentials(connection_key='other', api_key='application'))
        finally:
            release.set()
            await cleanup
        assert not other.calls
        assert not remote.playing and not remote.points and not cloud.unconfirmed
        assert not cloud.available  # The user must verify the connection again.
        assert cloud.message == 'Timeout'

        app = create_app(tmp_path / 'handy.db', handy_cloud=cloud)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
            status = (await client.get('/api/handy')).json()
            assert status['can_reconnect'] and not status['ready'] and status['message'] == 'Timeout'

            remote.offline = True
            response = await client.post('/api/handy/cloud/reconnect', json={})
            assert response.status_code == 409 and not cloud.armed and not cloud.available
            assert (await client.get('/api/handy')).json()['can_reconnect']

            remote.offline = False
            del remote.info['hw_model_name']
            response = await client.post('/api/handy/cloud/reconnect', json={})
            assert response.status_code == 200
            status = response.json()
            assert status['ready'] and not status['can_reconnect'] and status['max_bpm'] == 60
            assert status['message'] == 'Handy Cloud подключён'
        assert cloud.available and not cloud.armed and not other.calls and not remote.playing

    asyncio.run(run())
