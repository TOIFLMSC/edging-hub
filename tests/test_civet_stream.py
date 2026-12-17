import asyncio

import pytest

from edging_hub.civet.protocol import RESET_BASELINE
from edging_hub.civet.stream import CivetStream
from edging_hub.civet.transport import SimulatedTransport


def test_pressure_is_signed_and_only_valid_d0_updates_stream():
    async def scenario():
        now = [0]
        transport = SimulatedTransport()
        events = []
        stream = CivetStream(transport, clock=lambda: now[0], on_event=events.append)
        assert await stream.scan()
        await stream.connect('simulated')
        link = transport.connection
        assert link.calls == ['subscribe', ('write', bytes.fromhex('5001d0' + '00' * 14))]
        packet = bytes.fromhex('d001000000000000e7ff00000000000000')
        for tick in (0, 105, 201, 300, 398):
            now[0] = tick * 1_000_000
            link.notify(packet)
        assert stream.status()['state'] == 'streaming'
        assert stream.status()['sample']['pressure_kpa'] == -0.25
        now[0] = 898_000_000
        link.notify(b'\x66' + bytes(16))
        link.notify(b'\xd0' + bytes(15))
        assert stream.status()['state'] == 'stale'
        assert stream.status()['sample']['received_ns'] == 398_000_000
        assert stream.status()['malformed'] == 1
        assert sum(event['kind'] == 'gap' for event in events) == 1
        now[0] += 1
        link.notify(packet)
        assert stream.status()['state'] == 'waiting'
        assert stream.status()['sample']['generation'] == 2
        await stream.close()
        assert link.calls[-3:] == [('write', bytes.fromhex('500100' + '00' * 14)), 'unsubscribe', 'close']
    asyncio.run(scenario())


def test_old_connection_notifications_and_baseline_after_recovery():
    async def scenario():
        now = [0]
        transport = SimulatedTransport()
        stream = CivetStream(transport, clock=lambda: now[0])
        await stream.scan()
        stream.set_baseline(7.9, tolerance_kpa=0.5)
        await stream.connect('simulated')
        first = transport.connection
        first.drop()
        await stream.connect('simulated')
        second = transport.connection
        first.notify(bytes.fromhex('d001000000000000160300000000000000'))
        first.drop()
        assert stream.status()['sample'] is None
        for _ in range(5):
            second.notify(bytes.fromhex('d001000000000000a80600000000000000'))
            now[0] += 100_000_000
        assert stream.status()['state'] == 'streaming'
        assert stream.status()['sample']['generation'] == 2
        assert stream.status()['baseline_matches'] is False
        await stream.close()
    asyncio.run(scenario())


def test_five_buffered_packets_do_not_complete_stream_recovery():
    async def scenario():
        now = [0]
        transport = SimulatedTransport()
        events = []
        stream = CivetStream(transport, clock=lambda: now[0], on_event=events.append)
        await stream.scan()
        await stream.connect('simulated')
        packet = bytes.fromhex('d001000000000000160300000000000000')
        now[0] = 500_000_000
        for _ in range(5):
            transport.connection.notify(packet)
        assert stream.status()['state'] == 'waiting'
        assert sum(event['kind'] == 'pressure' for event in events) == 5
        for _ in range(4):
            now[0] += 100_000_000
            transport.connection.notify(packet)
        assert stream.status()['state'] == 'streaming'
    asyncio.run(scenario())


def test_gatt_write_failure_cleans_up_and_does_not_select_other_device():
    async def scenario():
        transport = SimulatedTransport(devices=('one', 'two'))
        stream = CivetStream(transport)
        assert [device.id for device in await stream.scan()] == ['one', 'two']
        transport.fail_write = True
        await stream.connect('two')
        assert stream.status()['state'] == 'error'
        assert transport.selected == 'two'
        assert transport.connection.calls[-2:] == ['unsubscribe', 'close']
    asyncio.run(scenario())


def test_reset_disallows_unconfirmed_changes_and_invalidates_baseline():
    async def scenario():
        transport = SimulatedTransport()
        stream = CivetStream(transport)
        await stream.scan()
        await stream.connect('simulated')
        with pytest.raises(ValueError):
            await stream.reset_baseline(confirmed=True, output_stopped=False, probe_disconnected=True)
        assert stream.status()['generation'] == 1
        stream.set_baseline(7.9, tolerance_kpa=0.5)
        await stream.reset_baseline(confirmed=True, output_stopped=True, probe_disconnected=True)
        assert transport.connection.calls[-1] == ('write', RESET_BASELINE)
        assert stream.status()['sample'] is None and stream.status()['generation'] == 2
    asyncio.run(scenario())
