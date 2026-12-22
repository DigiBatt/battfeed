"""KM003C wire protocol: request builders, frame splitting, ADC decoding."""

from __future__ import annotations

import struct

import pytest

from battfeed.sources.km003c.protocol import (
    ATT_ADC,
    CMD_CONNECT,
    CMD_DISCONNECT,
    CMD_GET_DATA,
    TEMPERATURE_NOT_MEASURED,
    AdcReading,
    ProtocolError,
    adc_from_response,
    build_adc_reply,
    build_get_adc,
    build_request,
    decode_adc,
    encode_adc,
    parse_header,
    split_put_data,
)

#: The ADC reply printed in ChargerLAB's "KM002C&3C API Description" (an
#: idle meter, older 40-byte payload layout).
#: Fields: header, logical-packet header, six i32, temperature, five u16, tail.
CHARGERLAB_EXAMPLE = bytes.fromhex(
    "41090202 0100000a 053e0000 1a000000 fa3d0000 14000000 fa3d0000 14000000 "
    "0000 7b7c 7080 8102 8302 4d84 690c d20c"
)


def _reading(**overrides) -> AdcReading:
    base = dict(
        vbus_uv=9_012_345,
        ibus_ua=1_500_000,
        vbus_avg_uv=9_010_000,
        ibus_avg_ua=1_480_000,
        temperature_raw=round(31.5 * 128),
        cc1_tenth_mv=12_000,
        cc2_tenth_mv=0,
        dplus_tenth_mv=6_000,
        dminus_tenth_mv=6_100,
        vdd_tenth_mv=33_000,
    )
    base.update(overrides)
    return AdcReading(**base)


def _ext(attribute: int, size: int, *, more: bool = False, chunk: int = 0) -> bytes:
    return struct.pack("<I", attribute | (int(more) << 15) | (chunk << 16) | (size << 22))


# --- requests -----------------------------------------------------------------
def test_get_adc_matches_chargerlab_documentation():
    assert build_get_adc(0) == bytes.fromhex("0c000200")


def test_transaction_id_lands_in_byte_one():
    assert build_get_adc(0x2A) == bytes.fromhex("0c2a0200")


@pytest.mark.parametrize(
    ("cmd", "attribute"),
    [
        (CMD_GET_DATA, 0x0002),  # AdcQueue (needs authentication)
        (CMD_GET_DATA, 0x0008),  # settings
        (CMD_GET_DATA, 0x0011),  # ADC + PD packets
        (0x04, 0),  # reset
        (0x09, 0),  # jump to the bootloader
        (0x0E, 3),  # start streaming at 1000 SPS
        (0x44, 0),  # encrypted memory read
        (0x48, 0),  # write settings
        (0x4C, 0),  # streaming authentication
        (CMD_CONNECT, 0),  # starts a continuous record stream on current firmware
        (CMD_CONNECT, 1),
        (CMD_DISCONNECT, 0),
    ],
)
def test_requests_outside_the_allowlist_are_refused(cmd, attribute):
    with pytest.raises(ProtocolError, match="read-only allowlist"):
        build_request(cmd, 0, attribute)


@pytest.mark.parametrize("tid", [-1, 256])
def test_transaction_id_range(tid):
    with pytest.raises(ValueError, match="0-255"):
        build_get_adc(tid)


# --- frames -------------------------------------------------------------------
def test_header_fields():
    header = parse_header(bytes.fromhex("0c2a0200"))
    assert (header.type, header.transaction_id, header.attribute) == (CMD_GET_DATA, 0x2A, ATT_ADC)


def test_short_frame_is_an_error():
    with pytest.raises(ProtocolError, match="too short"):
        parse_header(b"\x41\x01")


def test_chargerlab_example_decodes():
    reading = adc_from_response(CHARGERLAB_EXAMPLE, transaction_id=9)
    assert reading.vbus_uv == 0x3E05
    assert reading.ibus_ua == 0x1A
    assert reading.vbus_avg_uv == 0x3DFA
    assert reading.ibus_avg_ua == 0x14
    assert reading.temperature_celsius == 0.0
    assert reading.cc1_tenth_mv == 0x7C7B
    assert reading.cc2_tenth_mv == 0x8070
    assert reading.dplus_tenth_mv == 0x0281
    assert reading.dminus_tenth_mv == 0x0283
    assert reading.vdd_tenth_mv == 0x844D


def test_current_firmware_reply_round_trips():
    reading = _reading(ibus_ua=-2_250_000)
    frame = build_adc_reply(17, encode_adc(reading))
    assert len(frame) == 4 + 4 + 44
    decoded = adc_from_response(frame, transaction_id=17)
    assert decoded == reading
    assert decoded.temperature_celsius == pytest.approx(31.5)


def test_missing_temperature_is_none():
    reading = _reading(temperature_raw=TEMPERATURE_NOT_MEASURED)
    assert decode_adc(encode_adc(reading)).temperature_celsius is None


def test_chained_logical_packets():
    adc = encode_adc(_reading())
    pd = bytes(range(12))
    frame = (
        bytes.fromhex("41030000")
        + _ext(ATT_ADC, len(adc), more=True)
        + adc
        + _ext(0x0010, len(pd))
        + pd
    )
    packets = split_put_data(frame)
    assert [p.attribute for p in packets] == [ATT_ADC, 0x0010]
    assert packets[1].payload == pd


def test_chain_ends_where_the_bytes_end():
    """Firmware 2.x leaves next=1 on the last packet when an attribute is not served."""
    adc = encode_adc(_reading())
    frame = bytes.fromhex("41030000") + _ext(ATT_ADC, len(adc), more=True) + adc
    assert [p.attribute for p in split_put_data(frame)] == [ATT_ADC]


def test_truncated_packet_is_an_error():
    frame = bytes.fromhex("41030000") + _ext(ATT_ADC, 44) + bytes(20)
    with pytest.raises(ProtocolError, match="claims 44"):
        split_put_data(frame)


def test_reject_is_an_error():
    with pytest.raises(ProtocolError, match="rejected"):
        adc_from_response(bytes([0x06, 1, 0, 0]), transaction_id=1)


def test_transaction_id_mismatch_is_an_error():
    frame = build_adc_reply(4, encode_adc(_reading()))
    with pytest.raises(ProtocolError, match="expected 5"):
        adc_from_response(frame, transaction_id=5)


def test_put_data_without_adc_is_an_error():
    frame = bytes.fromhex("41010000") + _ext(0x0010, 4) + bytes(4)
    with pytest.raises(ProtocolError, match="no ADC packet"):
        adc_from_response(frame)


def test_short_adc_payload_is_an_error():
    with pytest.raises(ProtocolError, match="too short"):
        decode_adc(bytes(30))


def test_non_put_data_frame_cannot_be_split():
    with pytest.raises(ProtocolError, match="PutData"):
        split_put_data(bytes([0x05, 1, 0, 0]))
