import asyncio
from types import SimpleNamespace

import pytest

from edging_hub.civet.protocol import ADVERTISED_NAME, BATTERY, COMMAND, PRESSURE, SERVICE
from edging_hub.civet.winrt import BleakTransport


@pytest.mark.parametrize('properties, response', [(['write'], True), (['write-without-response', 'write'], False)])
def test_adapter_verifies_service_and_uses_advertised_write_mode(properties, response):
    async def scenario():
        calls = []
        devices = [SimpleNamespace(name=ADVERTISED_NAME, address=address) for address in ('one', 'two')]
        advertisement = SimpleNamespace(local_name=ADVERTISED_NAME, service_uuids=[])
        characteristics = {name: SimpleNamespace(uuid=name, properties=options) for name, options in
                           [(COMMAND, properties), (PRESSURE, ['notify'])]}

        class Scanner:
            @staticmethod
            async def discover(**options):
                assert options['return_adv']
                return {device.address: (device, advertisement) for device in devices}

        class Client:
            def __init__(self, device, *, disconnected_callback):
                assert device is devices[1]
                self.callback = disconnected_callback
                self.services = SimpleNamespace(
                    get_service=lambda uuid: SimpleNamespace(get_characteristic=characteristics.get)
                    if uuid == SERVICE else None,
                )

            async def connect(self):
                calls.append('connect')

            async def start_notify(self, characteristic, callback):
                calls.append(('notify', characteristic.uuid))
                callback(characteristic, bytearray(b'abc'))

            async def write_gatt_char(self, characteristic, payload, *, response):
                calls.append(('write', characteristic.uuid, payload, response))

            async def read_gatt_char(self, characteristic):
                assert characteristic == BATTERY
                return b'\x53'

            async def stop_notify(self, characteristic):
                calls.append(('unsubscribe', characteristic.uuid))

            async def disconnect(self):
                calls.append('close')
                self.callback(self)

        transport = BleakTransport(load=lambda: SimpleNamespace(BleakClient=Client, BleakScanner=Scanner))
        one, two = await transport.scan()
        assert one.id != two.id
        assert two.id != 'two'
        assert [device.id for device in await transport.scan()] == [one.id, two.id]
        packets, drops = [], []
        conn = await transport.connect(two.id, lambda: drops.append(True))
        await conn.subscribe(packets.append)
        await conn.write(b'command')
        assert await conn.battery() == 83
        await conn.unsubscribe()
        await conn.close()
        assert calls == ['connect', ('notify', PRESSURE), ('write', COMMAND, b'command', response),
                         ('unsubscribe', PRESSURE), 'close']
        assert packets == [b'abc']
        assert drops == [True]
    asyncio.run(scenario())
