"""Wire protocol of the ChargerLAB POWER-Z KM003C USB-C meter (read-only subset).

Sources:

* ChargerLAB's own "KM002C&3C API Description": the 4-byte message header, the
  GetData command with the ADC attribute (``0c 00 02 00``) and the layout of
  the ADC reply. ChargerLAB documents the same commands for all three of the
  meter's USB interfaces (WinUSB/vendor bulk, CDC virtual serial port, HID).
* The MIT-licensed community research at
  https://github.com/okhsunrog/km003c-protocol-research: the 44-byte ADC
  payload of current firmware (ChargerLAB's document shows an older 40-byte
  one; the first 36 bytes are identical), how logical packets chain inside a
  PutData reply and the temperature scale (1/128 degC per LSB).
* Measurement on a KM003C (December 2026): IBUS is negative for current
  flowing from the USB-C socket to the USB-C plug, with the screen showing
  the same magnitude.

Only what a measurement needs can be built: GetData for the ADC attribute
(:data:`READ_ONLY_REQUESTS`). The meter answers it without a session, as the
Linux ``powerz`` hwmon driver relies on. Connect and Disconnect are refused
too: on KM003C firmware tested in December 2026, Connect over the CDC serial
port starts a continuous stream of 20-byte records instead of answering
Accept, which changes the meter's state. Settings writes, streaming control,
resets, bootloader jumps and the encrypted memory/streaming commands are
refused by :func:`build_request`, and every transport checks each frame with
:func:`check_read_only` before writing it, so a transport cannot change the
meter's state. The meter's 1000-samples-per-second queue (AdcQueue) and
its memory reads need an authentication step built on keys extracted from
ChargerLAB's firmware; battfeed deliberately does not implement them.

All multi-byte values are little-endian.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

__all__ = [
    "ADC_PAYLOAD_LEN",
    "ADC_PAYLOAD_MIN_LEN",
    "ATT_ADC",
    "CMD_ACCEPT",
    "CMD_CONNECT",
    "CMD_DISCONNECT",
    "CMD_GET_DATA",
    "CMD_PUT_DATA",
    "CMD_REJECT",
    "HEADER_LEN",
    "PID_KM002C",
    "PID_KM003C",
    "READ_ONLY_REQUESTS",
    "TEMPERATURE_NOT_MEASURED",
    "VID",
    "AdcReading",
    "Header",
    "LogicalPacket",
    "ProtocolError",
    "adc_from_response",
    "build_adc_reply",
    "build_get_adc",
    "build_request",
    "check_read_only",
    "decode_adc",
    "encode_adc",
    "parse_extended_header",
    "parse_header",
    "split_put_data",
]

#: USB vendor id of ChargerLAB.
VID = 0x5FC9
#: USB product id of the KM003C.
PID_KM003C = 0x0063
#: USB product id of the KM002C, which speaks the same protocol.
PID_KM002C = 0x0061

CMD_CONNECT = 0x02
CMD_DISCONNECT = 0x03
CMD_ACCEPT = 0x05
CMD_REJECT = 0x06
CMD_GET_DATA = 0x0C
CMD_PUT_DATA = 0x41

#: GetData attribute for one ADC reading.
ATT_ADC = 0x0001

#: Requests :func:`build_request` will build: command -> allowed attributes.
READ_ONLY_REQUESTS: dict[int, frozenset[int]] = {
    CMD_GET_DATA: frozenset({ATT_ADC}),
}

#: Every frame starts with a 4-byte header; logical packets add a 4-byte one each.
HEADER_LEN = 4
#: ADC payload length on current firmware.
ADC_PAYLOAD_LEN = 44
#: Bytes needed to decode the fields battfeed uses (through the internal VDD).
ADC_PAYLOAD_MIN_LEN = 36
#: ``temp_raw`` value the firmware writes when it has no temperature reading.
#: Seen on every plain ADC reply from a KM003C in testing; the community
#: research also reports it during 1000 SPS streaming and after a sample-rate
#: change.
TEMPERATURE_NOT_MEASURED = -32768

_ADC_HEAD = struct.Struct("<6ih5H")  # vbus, ibus, vbus_avg, ibus_avg, 2 uncalibrated; temp; 5 lines


class ProtocolError(ValueError):
    """A frame that cannot be decoded, or a request outside the read-only allowlist."""


# -- requests -----------------------------------------------------------------
def build_request(cmd: int, transaction_id: int, attribute: int = 0) -> bytes:
    """Build a 4-byte control request, refusing anything outside the allowlist.

    Layout (ChargerLAB API description): bits 0-6 type, bit 7 reserved,
    bits 8-15 transaction id, bit 16 unused, bits 17-31 attribute.

    Raises:
        ProtocolError: when ``(cmd, attribute)`` is not in
            :data:`READ_ONLY_REQUESTS`.
        ValueError: when ``transaction_id`` is not 0-255.
    """
    allowed = READ_ONLY_REQUESTS.get(cmd)
    if allowed is None or attribute not in allowed:
        raise ProtocolError(
            f"refusing to build command {cmd:#04x} with attribute {attribute:#06x}: "
            "not in battfeed's read-only allowlist"
        )
    if not 0 <= transaction_id <= 0xFF:
        raise ValueError(f"transaction_id must be 0-255, got {transaction_id}")
    word = (cmd & 0x7F) | (transaction_id << 8) | ((attribute & 0x7FFF) << 17)
    return struct.pack("<I", word)


def check_read_only(request: bytes) -> None:
    """Raise :class:`ProtocolError` unless ``request`` is a read-only allowlisted frame.

    Transports call this before writing, so only frames that
    :func:`build_request` could have built ever reach the meter.
    """
    if len(request) != HEADER_LEN:
        raise ProtocolError(
            f"refusing to send a {len(request)}-byte frame: not in battfeed's read-only allowlist"
        )
    header = parse_header(request)
    allowed = READ_ONLY_REQUESTS.get(header.type)
    if allowed is None or header.attribute not in allowed:
        raise ProtocolError(
            f"refusing to send command {header.type:#04x} with attribute "
            f"{header.attribute:#06x}: not in battfeed's read-only allowlist"
        )
    # Reserved and unused bits must be clear: only exact builder output passes.
    if request != build_request(header.type, header.transaction_id, header.attribute):
        raise ProtocolError(
            f"refusing to send {request.hex(' ')}: reserved bits set, not in battfeed's "
            "read-only allowlist"
        )


def build_get_adc(transaction_id: int) -> bytes:
    """GetData (0x0C) for one ADC reading: ``0c <tid> 02 00``."""
    return build_request(CMD_GET_DATA, transaction_id, ATT_ADC)


# -- responses ----------------------------------------------------------------
@dataclass(frozen=True)
class Header:
    """The 4-byte header every frame starts with."""

    type: int
    transaction_id: int
    #: Bits 17-31 (the attribute of a control frame; opaque in a PutData frame).
    attribute: int
    raw: int


def parse_header(frame: bytes) -> Header:
    """Decode the first four bytes of ``frame``."""
    if len(frame) < HEADER_LEN:
        raise ProtocolError(f"frame too short for a header: {len(frame)} byte(s)")
    (word,) = struct.unpack_from("<I", frame, 0)
    return Header(
        type=word & 0x7F,
        transaction_id=(word >> 8) & 0xFF,
        attribute=(word >> 17) & 0x7FFF,
        raw=word,
    )


@dataclass(frozen=True)
class LogicalPacket:
    """One attribute's data inside a PutData frame."""

    attribute: int
    #: Sample count for AdcQueue packets; 0 otherwise.
    chunk: int
    payload: bytes


def parse_extended_header(word: int) -> tuple[int, bool, int, int]:
    """Split a logical-packet header into ``(attribute, more, chunk, size)``.

    Bits 0-14 attribute, bit 15 "more packets follow", bits 16-21 chunk,
    bits 22-31 payload size in bytes.
    """
    return word & 0x7FFF, bool((word >> 15) & 1), (word >> 16) & 0x3F, (word >> 22) & 0x3FF


def split_put_data(frame: bytes) -> list[LogicalPacket]:
    """Split a PutData (0x41) frame into its logical packets.

    The chain ends where the bytes end, even when the last packet still
    claims that more follow: firmware 2.x does that when a requested
    attribute is not served.
    """
    header = parse_header(frame)
    if header.type != CMD_PUT_DATA:
        raise ProtocolError(f"expected a PutData frame (0x41), got type {header.type:#04x}")
    packets: list[LogicalPacket] = []
    offset = HEADER_LEN
    while offset + HEADER_LEN <= len(frame):
        (word,) = struct.unpack_from("<I", frame, offset)
        attribute, more, chunk, size = parse_extended_header(word)
        start = offset + HEADER_LEN
        end = start + size
        if end > len(frame):
            raise ProtocolError(
                f"logical packet for attribute {attribute:#06x} claims {size} byte(s), "
                f"only {len(frame) - start} present"
            )
        packets.append(LogicalPacket(attribute=attribute, chunk=chunk, payload=frame[start:end]))
        offset = end
        if not more:
            break
    return packets


@dataclass(frozen=True)
class AdcReading:
    """One ADC reply in device units (decoded, not yet converted)."""

    vbus_uv: int
    #: Signed: negative from the input socket (USB-C female) to the output
    #: plug (USB-C male), positive the other way (measured on a KM003C).
    ibus_ua: int
    vbus_avg_uv: int
    ibus_avg_ua: int
    #: 1/128 degC per LSB; :data:`TEMPERATURE_NOT_MEASURED` when absent.
    temperature_raw: int
    cc1_tenth_mv: int
    cc2_tenth_mv: int
    dplus_tenth_mv: int
    dminus_tenth_mv: int
    vdd_tenth_mv: int

    @property
    def temperature_celsius(self) -> float | None:
        """Meter temperature, or ``None`` when the firmware has no reading."""
        if self.temperature_raw == TEMPERATURE_NOT_MEASURED:
            return None
        return self.temperature_raw / 128.0


def decode_adc(payload: bytes) -> AdcReading:
    """Decode an ADC payload (40 bytes on old firmware, 44 on current).

    Only the first 36 bytes are used; the tail differs between firmware
    generations and carries nothing battfeed needs.
    """
    if len(payload) < ADC_PAYLOAD_MIN_LEN:
        raise ProtocolError(
            f"ADC payload too short: {len(payload)} byte(s), need {ADC_PAYLOAD_MIN_LEN}"
        )
    vbus, ibus, vbus_avg, ibus_avg, _vbus_ori, _ibus_ori, temp, cc1, cc2, dp, dm, vdd = (
        _ADC_HEAD.unpack_from(payload, 0)
    )
    return AdcReading(
        vbus_uv=vbus,
        ibus_ua=ibus,
        vbus_avg_uv=vbus_avg,
        ibus_avg_ua=ibus_avg,
        temperature_raw=temp,
        cc1_tenth_mv=cc1,
        cc2_tenth_mv=cc2,
        dplus_tenth_mv=dp,
        dminus_tenth_mv=dm,
        vdd_tenth_mv=vdd,
    )


def adc_from_response(frame: bytes, *, transaction_id: int | None = None) -> AdcReading:
    """Extract the ADC reading from the reply to :func:`build_get_adc`.

    Raises:
        ProtocolError: on a Reject, a mismatched transaction id, or a PutData
            frame without an ADC packet.
    """
    header = parse_header(frame)
    if header.type == CMD_REJECT:
        raise ProtocolError("the meter rejected the ADC request")
    if transaction_id is not None and header.transaction_id != transaction_id:
        raise ProtocolError(
            f"reply carries transaction id {header.transaction_id}, expected {transaction_id}"
        )
    for packet in split_put_data(frame):
        if packet.attribute == ATT_ADC:
            return decode_adc(packet.payload)
    raise ProtocolError("PutData reply holds no ADC packet")


# -- device-side frames (for the mock meter and tests) ------------------------
def encode_adc(reading: AdcReading) -> bytes:
    """Encode ``reading`` as a 44-byte current-firmware ADC payload."""
    head = _ADC_HEAD.pack(
        reading.vbus_uv,
        reading.ibus_ua,
        reading.vbus_avg_uv,
        reading.ibus_avg_ua,
        reading.vbus_avg_uv,
        reading.ibus_avg_ua,
        reading.temperature_raw,
        reading.cc1_tenth_mv,
        reading.cc2_tenth_mv,
        reading.dplus_tenth_mv,
        reading.dminus_tenth_mv,
        reading.vdd_tenth_mv,
    )
    # Offset 36: the constant 0x8000 word; 38-43: rate index and firmware extras.
    return head + struct.pack("<H", 0x8000) + bytes(6)


def build_adc_reply(transaction_id: int, payload: bytes) -> bytes:
    """Build the PutData frame a meter sends in answer to :func:`build_get_adc`."""
    if len(payload) > 0x3FF:
        raise ValueError("payload too long for one logical packet")
    obj_words = (len(payload) + 2 * HEADER_LEN) // 4 - 3
    header = CMD_PUT_DATA | (transaction_id << 8) | ((obj_words & 0x3FF) << 22)
    extended = ATT_ADC | (len(payload) << 22)
    return struct.pack("<II", header, extended) + payload
