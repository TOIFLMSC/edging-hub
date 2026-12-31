"""Thin, lazy-loaded Bleak adapter. Bleak selects WinRT on Windows."""

from contextlib import suppress
from hashlib import sha256
from importlib import import_module
from secrets import token_urlsafe

from .protocol import ADVERTISED_NAME, BATTERY, COMMAND, PRESSURE, SERVICE
from .transport import Device


class BluetoothUnavailable(RuntimeError):
    def __init__(self, message):
        super().__init__(message)
        self.public_message = message


def load_bleak():
    try:
        return import_module("bleak")
    except ImportError as exc:
        raise BluetoothUnavailable("Для Bluetooth Civet установите дополнение edging-hub[civet]") from exc


class BleakConnection:
    def __init__(self, client):
        self.client = client
        service = client.services.get_service(SERVICE)
        if service is None:
            raise BluetoothUnavailable("У выбранного устройства нет службы Civet")
        self.command = service.get_characteristic(COMMAND)
        self.pressure = service.get_characteristic(PRESSURE)
        properties = self.command.properties if self.command else []
        if not {"write", "write-without-response"}.intersection(properties):
            raise BluetoothUnavailable("Устройство не поддерживает команды Civet")
        if not self.pressure or "notify" not in self.pressure.properties:
            raise BluetoothUnavailable("Устройство не поддерживает уведомления Civet")
        self.response = "write-without-response" not in properties

    async def subscribe(self, notify):
        await self.client.start_notify(self.pressure, lambda _sender, data: notify(bytes(data)))

    async def write(self, command):
        await self.client.write_gatt_char(self.command, command, response=self.response)

    async def unsubscribe(self):
        await self.client.stop_notify(self.pressure)

    async def close(self):
        await self.client.disconnect()

    async def battery(self):
        raw = await self.client.read_gatt_char(BATTERY)
        return raw[0] if len(raw) == 1 and raw[0] <= 100 else None


class BleakTransport:
    source = "bluetooth"

    def __init__(self, *, load=load_bleak):
        self.load = load
        self.devices = {}
        self.device_ids = {}

    async def scan(self):
        self.devices.clear()
        try:
            results = await self.load().BleakScanner.discover(timeout=5, return_adv=True)
        except OSError as exc:
            raise BluetoothUnavailable("Bluetooth недоступен. Проверьте адаптер и настройки Windows") from exc
        devices = []
        for device, advertisement in results.values():
            if (ADVERTISED_NAME not in {device.name, advertisement.local_name}
                    and SERVICE not in advertisement.service_uuids):
                continue
            token = self.device_ids.get(device.address)
            if token is None:
                token = self.device_ids[device.address] = token_urlsafe(12)
            self.devices[token] = device
            # The suffix distinguishes identical names in the local selection list only.
            fingerprint = sha256(("edging-hub-civet:" + device.address.upper()).encode()).hexdigest()
            devices.append(Device(token, f"Civet · {device.address[-8:]}", fingerprint))
        return devices

    async def connect(self, device_id, on_disconnect):
        client = self.load().BleakClient(self.devices[device_id], disconnected_callback=lambda _client: on_disconnect())
        try:
            await client.connect()
            return BleakConnection(client)
        except BaseException:
            with suppress(Exception):
                await client.disconnect()
            raise
