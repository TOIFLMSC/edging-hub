import asyncio
import json

from edging_hub.civet.recordings import CivetRecordings, decode_recording, encode
from edging_hub.civet.capture import CivetCapture
from edging_hub.civet.transport import SimulatedTransport


def test_complete_round_trip_preserves_gaps_order_and_negative_pressure(tmp_path):
    async def scenario():
        path = tmp_path / 'civet.sqlite3'
        recordings = CivetRecordings(path)
        await recordings.open()
        recordings.begin('game', 'service', 'simulator', 1_000)
        recordings.append({'kind': 'pressure', 'received_ns': 1_001, 'generation': 1,
                           'local_seq': 1, 'pressure_kpa': -0.25})
        recordings.append({'kind': 'gap', 'received_ns': 1_101, 'generation': 1,
                           'last_valid_ns': 1_001, 'reason': 'disconnect'})
        recordings.append({'kind': 'manual', 'received_ns': 1_102, 'action': 'E', 'accepted': True,
                           'generation': 1, 'quality': 'disconnected', 'profile_revision': None})
        recordings.finish('game', 1_205, 'player_stopped')
        await recordings.flush()
        reopened = CivetRecordings(path)
        await reopened.open()
        metadata, records = decode_recording(await reopened.export('game'))
        assert metadata['mode'] == 'service'
        assert metadata['status'] == 'complete'
        assert metadata['schema_version'] == 1
        assert metadata['pressure_unit'] == 'kPa'
        assert await reopened.metadata('game') == json.loads((await reopened.export('game')).splitlines()[0])
        assert [item['kind'] for item in records] == ['pressure', 'gap', 'manual', 'recording_end']
        assert records[0]['pressure_kpa'] == -0.25
        assert records[2]['quality'] == 'disconnected'
        assert await reopened.delete('game') is True
        assert await reopened.metadata('game') is None
    asyncio.run(scenario())


def test_replay_splits_jsonl_only_on_lf():
    header = {"schema_version": 1, "pressure_unit": "kPa"}
    context = {"kind": "context", "pattern": "A\u2028B"}
    assert decode_recording(encode(header) + "\n" + encode(context) + "\n") == (header, [context])


def test_interrupted_recording_and_queue_overflow_have_explicit_quality(tmp_path):
    async def scenario():
        path = tmp_path / 'civet.sqlite3'
        recordings = CivetRecordings(path, capacity=1)
        await recordings.open()
        recordings.begin('game', 'battle', 'bluetooth', 10)
        for at in (11, 12, 13):
            recordings.append({'kind': 'pressure', 'received_ns': at, 'pressure_kpa': 10.0})
        await recordings.flush()
        reopened = CivetRecordings(path)
        await reopened.open()
        meta, records = decode_recording(await reopened.export('game'))
        assert meta['status'] == 'incomplete'
        assert records[1] == {'kind': 'gap', 'received_ns': 12, 'last_valid_ns': 11,
                              'reason': 'queue_overflow'}
    asyncio.run(scenario())


def test_ruin_input_and_followup_credits_reference_one_episode(tmp_path):
    async def scenario():
        capture = CivetCapture(tmp_path / 'civet.sqlite3', SimulatedTransport())
        await capture.stream.scan()
        await capture.stream.connect('simulated')
        capture.begin('game', 'service', 1, parameters={})
        marked = {'time': 1.2, 'kind': 'ruin_marked', 'event': 'ruin', 'source': 'manual'}
        credits = [
            {'time': 4, 'kind': 'credited', 'event': 'edge', 'source': 'manual'},
            {'time': 4, 'kind': 'credited', 'event': 'ruin', 'source': 'manual'},
            {'time': 4, 'kind': 'rest', 'event': 'ruin'},
        ]
        capture.transition(action='R', command='ruin', input_clock=None, phase='play',
                           events=[marked], effects=[marked], received_ns=2)
        capture.transition(action=None, command=None, input_clock=None, phase='ruin_manual',
                           events=credits, effects=[], received_ns=None)
        episodes = await capture.log.episodes('game')
        assert len(episodes) == 1 and episodes[0]['event'] == 'ruin'
        _, rows = decode_recording(await capture.log.export('game'))
        assert [row['episode_id'] for row in rows if row.get('episode_id')] == [episodes[0]['id']] * 5
    asyncio.run(scenario())


def test_toggling_recording_does_not_split_an_active_edge_episode(tmp_path):
    async def scenario():
        capture = CivetCapture(tmp_path / 'civet.sqlite3', SimulatedTransport())
        await capture.stream.scan()
        await capture.stream.connect('simulated')
        capture.begin('game', 'battle', 1, parameters={})
        countdown = {'time': 1, 'kind': 'countdown', 'event': 'edge'}
        ready = {'time': 2, 'kind': 'edge_ready', 'event': 'edge'}
        holding = {'time': 3, 'kind': 'event_started', 'event': 'edge', 'source': 'manual'}
        capture.transition(action=None, command=None, input_clock=None, phase='countdown',
                           events=[countdown], effects=[], received_ns=None)
        capture.change_recording(False)
        capture.transition(action=None, command=None, input_clock=None, phase='edge_ready',
                           events=[ready], effects=[], received_ns=None)
        capture.change_recording(True)
        capture.transition(action='confirm_edge', command='edge', input_clock=None, phase='edge_ready',
                           events=[holding], effects=[holding], received_ns=2)
        episodes = await capture.log.episodes('game')
        assert len(episodes) == 1
        _, rows = decode_recording(await capture.log.export('game'))
        game_events = [row for row in rows if row['kind'] == 'game_event']
        assert [row['event']['kind'] for row in game_events] == ['countdown', 'event_started']
        assert {row['episode_id'] for row in game_events} == {episodes[0]['id']}
    asyncio.run(scenario())


def test_starting_with_opt_out_marks_the_later_recording_as_incomplete(tmp_path):
    async def scenario():
        capture = CivetCapture(tmp_path / 'civet.sqlite3', SimulatedTransport())
        await capture.stream.scan()
        await capture.stream.connect('simulated')
        capture.begin('game', 'battle', 1, parameters={}, enabled=False)
        capture.change_recording(True)
        capture.log.finish('game', 2, 'player_stopped')
        metadata, rows = decode_recording(await capture.log.export('game'))
        assert metadata['status'] == 'incomplete'
        assert [row['reason'] for row in rows if row['kind'] == 'gap'] == ['recording_disabled']
    asyncio.run(scenario())


def test_late_connection_without_any_valid_pressure_preserves_diagnostics(tmp_path):
    async def scenario():
        capture = CivetCapture(tmp_path / 'civet.sqlite3', SimulatedTransport())
        now = [1]
        capture.stream.clock = lambda: now[0]
        capture.begin('game', 'battle', now[0], parameters={})
        now[0] += 200_000_000
        devices = await capture.stream.scan()
        await capture.stream.connect(devices[0].id)
        now[0] += 501_000_000
        capture.stream.poll()
        capture.sync({'id': 'game', 'phase': 'finished', 'elapsed': .7, 'reason': 'player_stopped'}, handy=False)
        metadata, rows = decode_recording(await capture.log.export('game'))
        assert metadata['status'] == 'incomplete'
        assert [row['reason'] for row in rows if row['kind'] == 'gap'] == ['awaiting_sensor', 'stale']
        assert not any(row['kind'] == 'pressure' for row in rows)
    asyncio.run(scenario())
