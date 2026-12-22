"""Transports for the KM003C: bytes in, bytes out.

ChargerLAB documents the same commands on all three of the meter's USB
interfaces, so a transport only moves frames; meaning lives in
:mod:`battfeed.sources.km003c.protocol`, and the only request frames a source
hands to a transport come from its read-only builders.

* ``serial`` (default): the CDC virtual serial port, through ``pyserial``.
  The operating system binds its own CDC driver on Windows, Linux and macOS,
  so nothing needs installing beyond ``pip install "battfeed[km003c]"``.
  ChargerLAB notes that the baud rate is ignored.
* ``usb``: the vendor bulk interface (interface 0, endpoints ``0x01`` /
  ``0x81``) through ``pyusb``. The fastest path, and the one the community
  research documents. On Linux the in-kernel ``powerz`` hwmon driver may own
  the interface and is detached; on Windows pyusb needs a libusb backend.
* ``mock``: a simulated meter, no hardware and no extras.

Frames up to the ADC reply (52 bytes) fit in one 64-byte USB packet; the
serial transport reads a reply by its headers because a serial port has no
packet boundaries.
"""

from __future__ import annotations

import logging
import math
from abc import ABC, abstractmethod
from typing import Any

from .protocol import (
    ATT_ADC,
    CMD_GET_DATA,
    CMD_PUT_DATA,
    CMD_REJECT,
    HEADER_LEN,
    PID_KM002C,
    PID_KM003C,
    VID,
    AdcReading,
    build_adc_reply,
    encode_adc,
    parse_extended_header,
    parse_header,
)

__all__ = [
    "MockTransport",
    "SerialTransport",
    "Transport",
    "TransportError",
    "UsbTransport",
    "build_transport",
    "find_serial_ports",
]

logger = logging.getLogger(__name__)

_PIDS = (PID_KM003C, PID_KM002C)


class TransportError(Exception):
    """A recoverable transport failure: no device, timeout, disconnect."""


class Transport(ABC):
    """Exchange one request frame for one reply frame."""

    #: Short name recorded in metadata.
    kind: str = ""

    @abstractmethod
    def open(self) -> None:
        """Acquire the meter. Idempotent."""

    @abstractmethod
    def close(self) -> None:
        """Release the meter. Idempotent."""

    @abstractmethod
    def exchange(self, request: bytes) -> bytes:
        """Send ``request`` and return the complete reply frame."""

    def identity(self) -> dict[str, Any]:
        """Facts about the connected meter (port, USB serial number), for metadata."""
        return {}


def _reply_length(head: bytes) -> int | None:
    """Total frame length once the first eight bytes are known, if determinable.

    A control reply is just its 4-byte header. A PutData reply to an ADC
    request carries one logical packet, whose header gives the payload size.
    """
    header = parse_header(head)
    if header.type != CMD_PUT_DATA:
        return HEADER_LEN
    if len(head) < 2 * HEADER_LEN:
        return None
    _attribute, _more, _chunk, size = parse_extended_header(
        int.from_bytes(head[HEADER_LEN : 2 * HEADER_LEN], "little")
    )
    return 2 * HEADER_LEN + size


# -- serial (CDC) -------------------------------------------------------------
def find_serial_ports() -> list[dict[str, Any]]:
    """List serial ports that belong to a KM003C or KM002C (needs ``pyserial``)."""
    from serial.tools import list_ports  # lazy: optional dependency

    found = []
    for port in list_ports.comports():
        if port.vid == VID and port.pid in _PIDS:
            found.append(
                {
                    "port": port.device,
                    "usb_serial": port.serial_number,
                    "description": port.description,
                    "model": "KM003C" if port.pid == PID_KM003C else "KM002C",
                }
            )
    return found


class SerialTransport(Transport):
    """The meter's CDC virtual serial port, through ``pyserial``."""

    kind = "serial"

    def __init__(self, port: str | None = "auto", timeout_s: float = 2.0) -> None:
        self._port_name = None if port in (None, "", "auto") else str(port)
        self._timeout_s = timeout_s
        self._serial: Any = None
        self._identity: dict[str, Any] = {}

    def open(self) -> None:
        if self._serial is not None:
            return
        try:
            import serial  # lazy: optional dependency
        except ImportError as exc:  # pragma: no cover - guarded by the source
            raise TransportError('pyserial not installed: pip install "battfeed[km003c]"') from exc
        port = self._port_name or self._resolve_port()
        try:
            handle = serial.Serial(port, baudrate=115200, timeout=self._timeout_s)
        except Exception as exc:
            raise TransportError(f"cannot open {port}: {exc}") from exc
        handle.reset_input_buffer()
        self._serial = handle
        self._identity.setdefault("port", port)
        logger.info("KM003C opened on %s", port)

    def _resolve_port(self) -> str:
        candidates = find_serial_ports()
        if len(candidates) == 1:
            self._identity = {k: v for k, v in candidates[0].items() if v is not None}
            return str(candidates[0]["port"])
        if not candidates:
            raise TransportError(
                "no KM003C serial port found (USB id 5fc9:0063). Is the meter plugged into "
                "this computer with a data cable?"
            )
        listing = ", ".join(str(c["port"]) for c in candidates)
        raise TransportError(f"several KM003C serial ports found ({listing}); pass port=...")

    def exchange(self, request: bytes) -> bytes:
        if self._serial is None:
            self.open()
        try:
            self._serial.write(request)
            head = self._read_exact(HEADER_LEN)
            length = _reply_length(head)
            if length is None:
                head += self._read_exact(HEADER_LEN)
                length = _reply_length(head)
            assert length is not None
            frame = head + self._read_exact(length - len(head))
        except TransportError:
            self._resync()
            raise
        except Exception as exc:
            self._resync()
            raise TransportError(f"serial I/O failed: {exc}") from exc
        return frame

    def _read_exact(self, count: int) -> bytes:
        data = bytes(self._serial.read(count)) if count > 0 else b""
        if len(data) < count:
            raise TransportError(
                f"timed out after {self._timeout_s:g} s waiting for {count} byte(s), "
                f"got {len(data)}"
            )
        return data

    def _resync(self) -> None:
        """Drop stray input so the next exchange starts on a frame boundary."""
        try:
            if self._serial is not None:
                self._serial.reset_input_buffer()
        except Exception:  # pragma: no cover - best effort
            logger.debug("reset_input_buffer failed", exc_info=True)

    def close(self) -> None:
        handle, self._serial = self._serial, None
        if handle is not None:
            try:
                handle.close()
            except Exception:  # pragma: no cover - best effort
                logger.debug("serial close failed", exc_info=True)

    def identity(self) -> dict[str, Any]:
        return dict(self._identity)


# -- USB (vendor bulk interface) ---------------------------------------------
class UsbTransport(Transport):
    """Interface 0 (vendor bulk), through ``pyusb``."""

    kind = "usb"
    interface = 0
    endpoint_out = 0x01
    endpoint_in = 0x81

    def __init__(self, timeout_ms: int = 2000) -> None:
        self._timeout_ms = timeout_ms
        self._device: Any = None
        self._identity: dict[str, Any] = {}

    def open(self) -> None:
        if self._device is not None:
            return
        try:
            import usb.core  # lazy: optional dependency
            import usb.util
        except ImportError as exc:  # pragma: no cover - guarded by the source
            raise TransportError('pyusb not installed: pip install "battfeed[km003c-usb]"') from exc
        device = None
        for pid in _PIDS:
            device = usb.core.find(idVendor=VID, idProduct=pid)
            if device is not None:
                break
        if device is None:
            raise TransportError("no KM003C found on USB (id 5fc9:0063)")
        try:
            if device.is_kernel_driver_active(self.interface):
                device.detach_kernel_driver(self.interface)
        except (NotImplementedError, usb.core.USBError):
            pass  # no kernel drivers on this platform, or already detached
        try:
            device.get_active_configuration()
        except usb.core.USBError:
            device.set_configuration()
        try:
            usb.util.claim_interface(device, self.interface)
        except usb.core.USBError as exc:
            raise TransportError(f"cannot claim the KM003C vendor interface: {exc}") from exc
        self._device = device
        try:
            serial_number = usb.util.get_string(device, device.iSerialNumber)
        except Exception:  # pragma: no cover - descriptor read is a nicety
            serial_number = None
        self._identity = {"usb_serial": serial_number} if serial_number else {}
        logger.info("KM003C opened on USB")

    def exchange(self, request: bytes) -> bytes:
        if self._device is None:
            self.open()
        try:
            self._device.write(self.endpoint_out, request, self._timeout_ms)
            frame = bytes(self._device.read(self.endpoint_in, 1024, self._timeout_ms))
            length = _reply_length(frame) if len(frame) >= HEADER_LEN else None
            while length is not None and len(frame) < length:
                frame += bytes(self._device.read(self.endpoint_in, 1024, self._timeout_ms))
        except Exception as exc:
            raise TransportError(f"USB I/O failed: {exc}") from exc
        return frame

    def close(self) -> None:
        device, self._device = self._device, None
        if device is None:
            return
        try:
            import usb.util

            usb.util.release_interface(device, self.interface)
            usb.util.dispose_resources(device)
        except Exception:  # pragma: no cover - best effort
            logger.debug("USB release failed", exc_info=True)

    def identity(self) -> dict[str, Any]:
        return dict(self._identity)


# -- mock ---------------------------------------------------------------------
class MockTransport(Transport):
    """A simulated meter between a 20 W PD charger and a phone.

    It answers ADC requests like the real meter (same frames, built with the
    protocol encoders) and rejects anything else. The charger is on the
    meter's socket and the phone on its plug, so IBUS is negative, as the
    real meter reports it. The phone charges at 9 V; its current tapers over
    a few minutes of simulated time, one second per reading.
    """

    kind = "mock"

    def __init__(self) -> None:
        self._open = False
        self._step = 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def exchange(self, request: bytes) -> bytes:
        if not self._open:
            raise TransportError("mock meter is not open")
        header = parse_header(request)
        tid = header.transaction_id
        if header.type == CMD_GET_DATA and header.attribute == ATT_ADC:
            return build_adc_reply(tid, encode_adc(self._reading()))
        return bytes([CMD_REJECT, tid, 0, 0])

    def _reading(self) -> AdcReading:
        t = float(self._step)
        self._step += 1
        current_a = 0.3 + 1.7 * math.exp(-t / 240.0)
        voltage_v = 9.0 - 0.05 * current_a
        return AdcReading(
            vbus_uv=round(voltage_v * 1e6),
            ibus_ua=round(-current_a * 1e6),
            vbus_avg_uv=round(voltage_v * 1e6),
            ibus_avg_ua=round(-current_a * 1e6),
            temperature_raw=round((28.0 + 4.0 * (1 - math.exp(-t / 600.0))) * 128),
            cc1_tenth_mv=round(1.2 * 1e4),
            cc2_tenth_mv=0,
            dplus_tenth_mv=round(0.6 * 1e4),
            dminus_tenth_mv=round(0.6 * 1e4),
            vdd_tenth_mv=round(3.3 * 1e4),
        )

    def identity(self) -> dict[str, Any]:
        return {"port": "mock"}


def build_transport(kind: str, port: str | None = "auto") -> Transport:
    """Construct a transport by name: ``"serial"`` | ``"usb"`` | ``"mock"``."""
    kind = kind.lower()
    if kind == "serial":
        return SerialTransport(port=port)
    if kind == "usb":
        return UsbTransport()
    if kind == "mock":
        return MockTransport()
    raise TransportError(f"unknown transport {kind!r} (expected 'serial', 'usb' or 'mock')")
