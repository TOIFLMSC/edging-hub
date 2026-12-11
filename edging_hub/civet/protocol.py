"""Wire format published by DG-LAB for the CES-01 Civet."""

SERVICE = "0000180c-0000-1000-8000-00805f9b34fb"
COMMAND = "0000150a-0000-1000-8000-00805f9b34fb"
PRESSURE = "0000150b-0000-1000-8000-00805f9b34fb"
BATTERY = "00001500-0000-1000-8000-00805f9b34fb"
ADVERTISED_NAME = "47L124000"
PACKET_SIZE = 17
RESET_BASELINE = bytes.fromhex("66000000000000000000000002")


def parse_pressure_kpa(payload: bytes) -> float | None:
    if len(payload) != PACKET_SIZE or payload[0] != 0xD0:
        return None
    return int.from_bytes(payload[8:10], "little", signed=True) / 100


def reporting_command(enabled: bool) -> bytes:
    return bytes((0x50, 0x01, 0xD0 if enabled else 0x00)) + bytes(14)
