from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    fingerprint: str | None = None


class Connection(Protocol):
    async def subscribe(self, notify: Callable[[bytes], None]) -> None: ...
    async def write(self, command: bytes) -> None: ...
    async def unsubscribe(self) -> None: ...
    async def close(self) -> None: ...
    async def battery(self) -> int | None: ...


class Transport(Protocol):
    source: str

    async def scan(self) -> list[Device]: ...
    async def connect(self, device_id: str, on_disconnect: Callable[[], None]) -> Connection: ...


class SimulatedConnection:
    def __init__(self, on_disconnect, fail_write):
        self.calls = []
        self._on_disconnect = on_disconnect
        self._notify = None
        self._fail_write = fail_write

    async def subscribe(self, notify):
        self.calls.append("subscribe")
        self._notify = notify

    async def write(self, command):
        self.calls.append(("write", command))
        if self._fail_write:
            raise OSError("Simulated GATT write failure")

    async def unsubscribe(self):
        self.calls.append("unsubscribe")

    async def close(self):
        self.calls.append("close")

    async def battery(self):
        return None

    def notify(self, payload):
        # Retain the callback after close so tests can inject an already queued notification.
        if self._notify:
            self._notify(payload)

    def drop(self):
        self._on_disconnect()


class SimulatedTransport:
    source = "simulator"

    def __init__(self, devices=("simulated",)):
        self.devices = [Device(device_id, "Симулятор Civet") for device_id in devices]
        self.connection = None
        self.selected = None
        self.fail_write = False

    async def scan(self):
        return self.devices.copy()

    async def connect(self, device_id, on_disconnect):
        if device_id not in {device.id for device in self.devices}:
            raise ValueError("Unknown simulated Civet")
        self.selected = device_id
        self.connection = SimulatedConnection(on_disconnect, self.fail_write)
        return self.connection
