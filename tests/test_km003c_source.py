"""Km003cSource tests: mock transport and fake handles only, no hardware or extras."""

from __future__ import annotations

import sys
import types

import pytest

from battfeed import available_sources, create_source
from battfeed.sources.km003c import Km003cSource
from battfeed.sources.km003c import source as source_mod
from battfeed.sources.km003c import transports as transports_mod
from battfeed.sources.km003c.protocol import (
    PID_KM003C,
    TEMPERATURE_NOT_MEASURED,
    VID,
    AdcReading,
    ProtocolError,
    adc_from_response,
    build_adc_reply,
    build_get_adc,
    encode_adc,
)
from battfeed.sources.km003c.source import sample_from_reading
from battfeed.sources.km003c.transports import (
    SerialTransport,
    Transport,
    TransportError,
    UsbTransport,
)

CORE_KEYS = {"voltage_volt", "current_ampere", "power_watt"}
EXTENDED_KEYS = CORE_KEYS | {
    "voltage_average_volt",
    "current_average_ampere",
    "meter_temperature_celsius",
    "cc1_voltage_volt",
    "cc2_voltage_volt",
    "dplus_voltage_volt",
    "dminus_voltage_volt",
}


def _reading(**overrides) -> AdcReading:
    # IBUS as the meter reports 2 A flowing from its socket to its plug.
    base = dict(
        vbus_uv=9_000_000,
        ibus_ua=-2_000_000,
        vbus_avg_uv=8_990_000,
        ibus_avg_ua=-1_990_000,
        temperature_raw=30 * 128,
        cc1_tenth_mv=12_000,
        cc2_tenth_mv=0,
        dplus_tenth_mv=6_000,
        dminus_tenth_mv=6_000,
        vdd_tenth_mv=33_000,
    )
    base.update(overrides)
    return AdcReading(**base)


# --- registration and availability ------------------------------------------------
def test_registered_as_builtin_source():
    assert "km003c" in available_sources()
    source = create_source("km003c", transport="mock")
    assert isinstance(source, Km003cSource)


def test_listed_in_the_builtin_table():
    # Found even without package metadata (frozen builds, stale editable installs).
    from battfeed.registry import _BUILTINS, _load

    assert _load(_BUILTINS["km003c"]) is Km003cSource


def test_availability_is_none_or_a_reason():
    result = Km003cSource.availability()
    assert result is None or "km003c" in result


def test_missing_dependency_names_the_extra(monkeypatch):
    monkeypatch.setattr(source_mod, "_module_available", lambda name: False)
    with pytest.raises(ImportError, match=r"battfeed\[km003c\]"):
        Km003cSource(transport="serial")
    with pytest.raises(ImportError, match=r"battfeed\[km003c-usb\]"):
        Km003cSource(transport="usb")
    assert "km003c" in (Km003cSource.availability() or "")


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"transport": "ble"}, "transport must be"),
        ({"transport": "mock", "object_side": "left"}, "object_side"),
        ({"transport": "mock", "extended": "yes"}, "extended"),
    ],
)
def test_invalid_options(kwargs, message):
    with pytest.raises(ValueError, match=message):
        Km003cSource(**kwargs)


# --- sample mapping ---------------------------------------------------------------
def test_output_side_flips_the_meter_sign():
    sample = sample_from_reading(_reading())
    assert set(sample) == CORE_KEYS
    assert sample["voltage_volt"] == pytest.approx(9.0)
    assert sample["current_ampere"] == pytest.approx(2.0)
    assert sample["power_watt"] == pytest.approx(18.0)


def test_input_side_keeps_the_meter_sign():
    sample = sample_from_reading(_reading(), object_side="input")
    assert sample["current_ampere"] == pytest.approx(-2.0)
    assert sample["power_watt"] == pytest.approx(-18.0)
    assert sample["voltage_volt"] == pytest.approx(9.0)


def test_extended_columns():
    sample = sample_from_reading(_reading(), object_side="input", extended=True)
    assert set(sample) == EXTENDED_KEYS
    assert sample["current_average_ampere"] == pytest.approx(-1.99)
    assert sample["meter_temperature_celsius"] == pytest.approx(30.0)
    assert sample["cc1_voltage_volt"] == pytest.approx(1.2)
    assert sample["dplus_voltage_volt"] == pytest.approx(0.6)


def test_missing_temperature_keeps_an_empty_column():
    # The column must exist in every row: BDF CSV headers are fixed by the first batch.
    sample = sample_from_reading(_reading(temperature_raw=TEMPERATURE_NOT_MEASURED), extended=True)
    assert set(sample) == EXTENDED_KEYS
    assert sample["meter_temperature_celsius"] == ""


#: A reply captured from a KM003C: charger on the socket, phone on the plug,
#: screen showing 8.80 V and 1.59 A.
HARDWARE_ADC_REPLY = bytes.fromhex(
    "41 01 80 02 01 00 00 0b 81 59 86 00 15 b9 e7 ff 0d 51 86 00 7a bc e7 ff"
    " 18 50 86 00 cf c9 e7 ff 00 80 45 3c d9 00 6d 18 6d 18 61 7e 00 80 03 f0 00 00 ff 02"
)


def test_captured_hardware_reply_decodes_with_charging_positive():
    reading = adc_from_response(HARDWARE_ADC_REPLY, transaction_id=1)
    sample = sample_from_reading(reading, extended=True)  # phone on the plug side
    assert sample["voltage_volt"] == pytest.approx(8.804737)
    assert sample["current_ampere"] == pytest.approx(1.591019)
    assert sample["power_watt"] == pytest.approx(14.008504, abs=1e-5)
    assert sample["meter_temperature_celsius"] == ""
    assert sample["cc1_voltage_volt"] == pytest.approx(1.5429)
    assert sample_from_reading(reading, object_side="input")["current_ampere"] < 0


def test_sample_mapping_rejects_an_unknown_side():
    with pytest.raises(ValueError, match="object_side"):
        sample_from_reading(_reading(), object_side="plug")


# --- the source over the mock meter ---------------------------------------------------
def test_mock_poll_returns_one_sample():
    source = Km003cSource(transport="mock")
    try:
        samples = source.poll()
        assert len(samples) == 1
        sample = samples[0]
        assert set(sample) == CORE_KEYS
        assert 8.5 < sample["voltage_volt"] < 9.5
        assert sample["current_ampere"] > 0
        assert sample["power_watt"] == pytest.approx(
            sample["voltage_volt"] * sample["current_ampere"], rel=1e-6
        )
        later = source.poll()[0]
        assert later["current_ampere"] < sample["current_ampere"]  # the mock phone tapers
    finally:
        source.close()


def test_transaction_ids_wrap_around():
    source = Km003cSource(transport="mock")
    for _ in range(300):
        assert len(source.poll()) == 1
    source.close()


def test_close_is_idempotent_and_poll_reconnects():
    source = Km003cSource(transport="mock")
    source.poll()
    source.close()
    source.close()
    assert len(source.poll()) == 1
    source.close()


def test_metadata():
    source = Km003cSource(transport="mock", object_side="input", extended=True)
    source.poll()
    meta = source.metadata()
    assert meta["instrument_model"] == "ChargerLAB POWER-Z KM003C"
    assert meta["transport"] == "mock"
    assert meta["port"] == "mock"
    assert meta["object_side"] == "input"
    assert meta["extended"] is True
    source.close()


def test_metadata_before_the_first_poll_knows_the_port():
    source = Km003cSource(transport="mock")
    assert source.metadata()["port"] == "mock"
    assert len(source.poll()) == 1
    source.close()


def test_metadata_survives_an_unreachable_meter(monkeypatch):
    monkeypatch.setattr(source_mod, "build_transport", lambda kind, port: _DeadMeter())
    meta = Km003cSource(transport="mock").metadata()
    assert meta["port"] is None
    assert meta["usb_serial"] is None


class _RecordingMeter(Transport):
    """Answers ADC requests and records every request frame it receives."""

    kind = "fake"

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.closed = False

    def open(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def exchange(self, request: bytes) -> bytes:
        self.requests.append(request)
        reading = AdcReading(8_800_000, 1_500_000, 8_800_000, 1_500_000, 0, 0, 0, 0, 0, 0)
        return build_adc_reply(request[1], encode_adc(reading))


def test_only_adc_requests_reach_the_meter(monkeypatch):
    # Connect starts a record stream on real firmware, so no session handshake is sent.
    meter = _RecordingMeter()
    monkeypatch.setattr(source_mod, "build_transport", lambda kind, port: meter)
    source = Km003cSource(transport="mock")
    source.metadata()
    source.poll()
    source.poll()
    source.close()
    assert [r[0] for r in meter.requests] == [0x0C, 0x0C]
    assert all(r[2:] == bytes.fromhex("0200") for r in meter.requests)
    assert meter.closed


class _FlakyFactory:
    """Builds transports; the first one fails its first exchange like a dead port."""

    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0

    def __call__(self, kind: str, port: object) -> Transport:
        factory = self

        class _Meter(_RecordingMeter):
            def __init__(self, broken: bool) -> None:
                super().__init__()
                self.broken = broken

            def open(self) -> None:
                factory.opened += 1

            def close(self) -> None:
                factory.closed += 1

            def exchange(self, request: bytes) -> bytes:
                if self.broken:
                    raise TransportError("serial I/O failed: device disconnected")
                return super().exchange(request)

        return _Meter(broken=self.opened == 0)


def test_failed_poll_closes_the_port_and_the_next_poll_reopens(monkeypatch):
    factory = _FlakyFactory()
    monkeypatch.setattr(source_mod, "build_transport", factory)
    source = Km003cSource(transport="mock")
    with pytest.raises(TransportError, match="disconnected"):
        source.poll()
    assert (factory.opened, factory.closed) == (1, 1)
    assert len(source.poll()) == 1
    assert factory.opened == 2
    source.close()


class _IdentityMeter(_RecordingMeter):
    def identity(self) -> dict[str, object]:
        return {"port": "COM9", "model": "KM002C"}


def test_instrument_model_follows_the_meter(monkeypatch):
    monkeypatch.setattr(source_mod, "build_transport", lambda kind, port: _IdentityMeter())
    meta = Km003cSource(transport="mock").metadata()
    assert meta["instrument_model"] == "ChargerLAB POWER-Z KM002C"


class _RejectingMeter(Transport):
    kind = "fake"

    def __init__(self) -> None:
        self.closed = False

    def open(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def exchange(self, request: bytes) -> bytes:
        return bytes([0x06, request[1], 0, 0])


def test_rejected_adc_request_raises(monkeypatch):
    meter = _RejectingMeter()
    monkeypatch.setattr(source_mod, "build_transport", lambda kind, port: meter)
    source = Km003cSource(transport="mock")
    with pytest.raises(ProtocolError, match="rejected the ADC request"):
        source.poll()
    source.close()
    assert meter.closed


class _DeadMeter(Transport):
    kind = "fake"

    def open(self) -> None:
        raise TransportError("no KM003C serial port found")

    def close(self) -> None:
        pass

    def exchange(self, request: bytes) -> bytes:  # pragma: no cover - never reached
        raise AssertionError


def test_unreachable_meter_raises_for_the_harvester(monkeypatch):
    monkeypatch.setattr(source_mod, "build_transport", lambda kind, port: _DeadMeter())
    source = Km003cSource(transport="mock")
    with pytest.raises(TransportError, match="no KM003C"):
        source.poll()


# --- transports with fake handles --------------------------------------------------
class _FakeSerial:
    def __init__(self, incoming: bytes) -> None:
        self.incoming = bytearray(incoming)
        self.written = bytearray()
        self.resets = 0

    def write(self, data: bytes) -> int:
        self.written += data
        return len(data)

    def read(self, count: int) -> bytes:
        chunk, self.incoming = bytes(self.incoming[:count]), self.incoming[count:]
        return chunk

    def reset_input_buffer(self) -> None:
        self.resets += 1

    def close(self) -> None:
        pass


def test_serial_reads_a_reply_by_its_headers():
    # The fake's reset_input_buffer only counts, so bytes model data that
    # arrives after the reset; the second reply must stay queued.
    reply3 = build_adc_reply(3, encode_adc(_reading()))
    reply4 = build_adc_reply(4, encode_adc(_reading()))
    handle = _FakeSerial(reply3 + reply4)
    transport = SerialTransport(port="COM9")
    transport._serial = handle
    assert transport.exchange(build_get_adc(3)) == reply3
    assert bytes(handle.written) == build_get_adc(3)
    assert transport.exchange(build_get_adc(4)) == reply4
    assert handle.resets == 2  # input flushed before every write


def test_serial_discards_a_stale_reply():
    stale = build_adc_reply(2, encode_adc(_reading()))  # a late answer to the previous poll
    reply = build_adc_reply(3, encode_adc(_reading()))
    transport = SerialTransport(port="COM9")
    transport._serial = _FakeSerial(stale + reply)
    assert transport.exchange(build_get_adc(3)) == reply


def test_serial_gives_up_on_a_run_of_other_ids_and_resyncs():
    others = build_adc_reply(9, encode_adc(_reading())) * 20
    handle = _FakeSerial(others)
    transport = SerialTransport(port="COM9")
    transport._serial = handle
    with pytest.raises(TransportError, match="streaming"):
        transport.exchange(build_get_adc(3))
    assert handle.resets == 2  # before the write, then the resync


def test_serial_timeout_raises_and_resyncs():
    reply = build_adc_reply(3, encode_adc(_reading()))
    handle = _FakeSerial(reply[:20])
    transport = SerialTransport(port="COM9")
    transport._serial = handle
    with pytest.raises(TransportError, match="timed out"):
        transport.exchange(build_get_adc(3))
    assert handle.resets == 2  # before the write, then the resync


@pytest.mark.parametrize("frame", [b"\x03\x04\x00\x00", b"\x02\x01\x00\x00", b"\x0c\x01\x04\x00"])
def test_transports_refuse_frames_outside_the_allowlist(frame):
    serial = SerialTransport(port="COM9")
    handle = _FakeSerial(b"")
    serial._serial = handle
    with pytest.raises(ProtocolError, match="allowlist"):
        serial.exchange(frame)
    assert handle.written == bytearray()
    usb_transport = UsbTransport()
    device = _FakeUsbDevice([])
    usb_transport._device = device
    with pytest.raises(ProtocolError, match="allowlist"):
        usb_transport.exchange(frame)
    assert device.written == []
    mock = transports_mod.MockTransport()
    mock.open()
    with pytest.raises(ProtocolError, match="allowlist"):
        mock.exchange(frame)


class _FakeUsbDevice:
    """``stale`` is readable at once; ``transfers`` arrive after the next write."""

    def __init__(self, transfers: list[bytes], stale: list[bytes] | None = None) -> None:
        self.readable = list(stale or [])
        self.pending = list(transfers)
        self.written: list[bytes] = []

    def write(self, endpoint: int, data: bytes, timeout: int) -> int:
        self.written.append(bytes(data))
        self.readable.extend(self.pending)
        self.pending = []
        return len(data)

    def read(self, endpoint: int, size: int, timeout: int) -> bytes:
        if not self.readable:
            raise TimeoutError("USB read timed out")
        return self.readable.pop(0)


def test_usb_assembles_a_reply_split_across_transfers():
    reply = build_adc_reply(8, encode_adc(_reading()))
    transport = UsbTransport()
    transport._device = _FakeUsbDevice([reply[:30], reply[30:]])
    assert transport.exchange(build_get_adc(8)) == reply


def test_usb_drains_stale_data_before_writing():
    stale = build_adc_reply(7, encode_adc(_reading()))
    reply = build_adc_reply(8, encode_adc(_reading()))
    transport = UsbTransport()
    transport._device = _FakeUsbDevice([reply], stale=[stale])
    assert transport.exchange(build_get_adc(8)) == reply


def test_usb_discards_a_reply_with_another_id():
    other = build_adc_reply(5, encode_adc(_reading()))
    reply = build_adc_reply(8, encode_adc(_reading()))
    transport = UsbTransport()
    transport._device = _FakeUsbDevice([other, reply])
    assert transport.exchange(build_get_adc(8)) == reply


def test_usb_timeout_becomes_a_transport_error():
    transport = UsbTransport()
    transport._device = _FakeUsbDevice([])
    with pytest.raises(TransportError, match="USB I/O failed"):
        transport.exchange(build_get_adc(8))


def _fake_pyserial(monkeypatch, ports):
    serial_mod = types.ModuleType("serial")
    tools_mod = types.ModuleType("serial.tools")
    list_ports_mod = types.ModuleType("serial.tools.list_ports")
    list_ports_mod.comports = lambda: ports  # type: ignore[attr-defined]
    tools_mod.list_ports = list_ports_mod  # type: ignore[attr-defined]
    serial_mod.tools = tools_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serial", serial_mod)
    monkeypatch.setitem(sys.modules, "serial.tools", tools_mod)
    monkeypatch.setitem(sys.modules, "serial.tools.list_ports", list_ports_mod)


def _port(device, vid, pid, serial_number="0123456789"):
    return types.SimpleNamespace(
        device=device, vid=vid, pid=pid, serial_number=serial_number, description="POWER-Z"
    )


def test_discover_lists_meter_serial_ports(monkeypatch):
    _fake_pyserial(
        monkeypatch,
        [_port("COM3", 0x1234, 0x0001), _port("COM7", VID, PID_KM003C)],
    )
    monkeypatch.setattr(source_mod, "_module_available", lambda name: True)
    candidates = Km003cSource.discover()
    assert candidates == [
        {
            "option": "port",
            "value": "COM7",
            "usb_serial": "0123456789",
            "description": "POWER-Z",
            "model": "KM003C",
        }
    ]


def test_auto_port_is_ambiguous_with_two_meters(monkeypatch):
    _fake_pyserial(monkeypatch, [_port("COM7", VID, PID_KM003C), _port("COM8", VID, PID_KM003C)])
    with pytest.raises(TransportError, match="several"):
        transports_mod.SerialTransport()._resolve_port()


def test_auto_port_with_no_meter(monkeypatch):
    _fake_pyserial(monkeypatch, [])
    with pytest.raises(TransportError, match="no KM003C"):
        transports_mod.SerialTransport()._resolve_port()
