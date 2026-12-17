import pytest

from edging_hub.civet.protocol import parse_pressure_kpa, reporting_command


@pytest.mark.parametrize(('pressure_bytes', 'expected'), [
    ('1603', 7.9), ('a806', 17.04), ('e7ff', -0.25), ('0000', 0),
])
def test_pressure_decodes_documented_signed_little_endian_values(pressure_bytes, expected):
    packet = bytes.fromhex(f'd001000000000000{pressure_bytes}00000000000000')
    assert parse_pressure_kpa(packet) == expected


def test_other_notifications_and_wrong_lengths_are_not_pressure():
    for packet in (b'', b'\x66' + bytes(16), b'\xd0' + bytes(15), b'\xd0' + bytes(17)):
        assert parse_pressure_kpa(packet) is None


def test_reporting_command_matches_wire_bytes():
    assert reporting_command(True) == bytes.fromhex('5001d00000000000000000000000000000')
    assert reporting_command(False) == bytes.fromhex('5001000000000000000000000000000000')
