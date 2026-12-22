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
  ``0x81``) through ``pyusb``, the path the community research documents.
  Not yet run on hardware. On Linux the in-kernel ``powerz`` hwmon driver may
  own the interface; it is detached on open and reattached on close. On
  Windows pyusb needs a libusb backend.
* ``mock``: a simulated meter, no hardware and no extras.

Every transport checks each request with
:func:`~battfeed.sources.km003c.protocol.check_read_only` before writing it,
and returns only a reply whose transaction id matches the request: stale
replies (a late answer to an earlier request) are discarded.

Frames up to the ADC reply (52 bytes) fit in one 64-byte USB packet; the
serial transport reads a reply by its headers because a serial port has no
packet boundaries.
"""

from __future__ import annotations

import logging
import math
import time
from abc import ABC, abstractmethod
from typing import Any

from .protocol import (
    ATT_ADC,
    CMD_GET_DATA,
    CMD_PUT_DATA,
    HEADER_LEN,
    PID_KM002C,
    PID_KM003C,
    VID,
    AdcReading,
    build_adc_reply,
    check_read_only,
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
_MODELS = {PID_KM003C: "KM003C", PID_KM002C: "KM002C"}
#: Frames with another transaction id discarded before a reply counts as lost.
_MAX_DISCARDED = 16
_STREAMING_HINT = (
    "if another program sent Connect, the meter may be streaming records "
    "(a Disconnect stops that; battfeed does not send one), or the reply was lost"
)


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
                    "model": _MODELS[port.pid],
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
        if self._port_name:
            port = self._port_name
            self._identity_from_enumeration(port)
        else:
            port = self._resolve_port()
        try:
            handle = serial.Serial(
                port, baudrate=115200, timeout=self._timeout_s, write_timeout=self._timeout_s
            )
        except Exception as exc:
            raise TransportError(f"cannot open {port}: {exc}") from exc
        try:
            handle.reset_input_buffer()
        except Exception as exc:
            handle.close()
            raise TransportError(f"cannot use {port}: {exc}") from exc
        self._serial = handle
        self._identity.setdefault("port", port)
        logger.info("KM003C opened on %s", port)

    def _identity_from_enumeration(self, port: str) -> None:
        """Fill model and USB serial for an explicit port when it is a known meter."""
        try:
            candidates = find_serial_ports()
        except Exception:  # enumeration is a nicety here
            return
        for candidate in candidates:
            if str(candidate["port"]).lower() == port.lower():
                self._identity = {k: v for k, v in candidate.items() if v is not None}
                return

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
        check_read_only(request)
        if self._serial is None:
            self.open()
        tid = request[1]
        try:
            self._serial.reset_input_buffer()  # drop anything left from earlier exchanges
            self._serial.write(request)
            deadline = time.monotonic() + self._timeout_s
            discarded = 0
            while True:
                frame = self._read_frame()
                if parse_header(frame).transaction_id == tid:
                    return frame
                discarded += 1
                if discarded >= _MAX_DISCARDED or time.monotonic() > deadline:
                    raise TransportError(
                        f"no reply with transaction id {tid} after discarding {discarded} "
                        f"frame(s) with other ids; {_STREAMING_HINT}"
                    )
        except TransportError:
            self._resync()
            raise
        except Exception as exc:
            self._resync()
            raise TransportError(f"serial I/O failed: {exc}") from exc

    def _read_frame(self) -> bytes:
        head = self._read_exact(HEADER_LEN)
        length = _reply_length(head)
        if length is None:
            head += self._read_exact(HEADER_LEN)
            length = _reply_length(head)
        assert length is not None
        return head + self._read_exact(length - len(head))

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
        self._detached_kernel_driver = False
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
        try:
            for pid in _PIDS:
                device = usb.core.find(idVendor=VID, idProduct=pid)
                if device is not None:
                    break
        except Exception as exc:  # usb.core.NoBackendError: no libusb on this machine
            raise TransportError(
                f"cannot search USB ({exc}); pyusb needs a libusb backend "
                '(on Windows, or use transport="serial")'
            ) from exc
        if device is None:
            raise TransportError("no KM003C found on USB (id 5fc9:0063)")
        self._detached_kernel_driver = False
        try:
            if device.is_kernel_driver_active(self.interface):
                device.detach_kernel_driver(self.interface)
                self._detached_kernel_driver = True
        except (NotImplementedError, usb.core.USBError):
            pass  # no kernel drivers on this platform, or already detached
        try:
            try:
                device.get_active_configuration()
            except usb.core.USBError:
                device.set_configuration()
            usb.util.claim_interface(device, self.interface)
        except usb.core.USBError as exc:
            self._reattach_kernel_driver(device)
            raise TransportError(f"cannot claim the KM003C vendor interface: {exc}") from exc
        self._device = device
        try:
            serial_number = usb.util.get_string(device, device.iSerialNumber)
        except Exception:  # pragma: no cover - descriptor read is a nicety
            serial_number = None
        self._identity = {"model": _MODELS.get(int(device.idProduct), "KM003C")}
        if serial_number:
            self._identity["usb_serial"] = serial_number
        logger.info("KM003C opened on USB")

    def exchange(self, request: bytes) -> bytes:
        check_read_only(request)
        if self._device is None:
            self.open()
        tid = request[1]
        try:
            self._drain()
            self._device.write(self.endpoint_out, request, self._timeout_ms)
            deadline = time.monotonic() + self._timeout_ms / 1000
            discarded = 0
            while True:
                frame = self._read_frame()
                if len(frame) >= HEADER_LEN and parse_header(frame).transaction_id == tid:
                    return frame
                discarded += 1
                if discarded >= _MAX_DISCARDED or time.monotonic() > deadline:
                    raise TransportError(
                        f"no reply with transaction id {tid} after discarding {discarded} "
                        f"frame(s) with other ids; {_STREAMING_HINT}"
                    )
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"USB I/O failed: {exc}") from exc

    def _read_frame(self) -> bytes:
        frame = bytes(self._device.read(self.endpoint_in, 1024, self._timeout_ms))
        length = _reply_length(frame) if len(frame) >= HEADER_LEN else None
        while length is not None and len(frame) < length:
            frame += bytes(self._device.read(self.endpoint_in, 1024, self._timeout_ms))
        return frame

    def _drain(self, max_transfers: int = 64) -> None:
        """Discard whatever is waiting on the IN endpoint (a short read timeout ends it)."""
        for _ in range(max_transfers):
            try:
                self._device.read(self.endpoint_in, 1024, 10)
            except Exception:
                return

    def close(self) -> None:
        device, self._device = self._device, None
        if device is None:
            return
        try:
            import usb.util
        except ImportError:  # pragma: no cover - open() needed it
            return
        try:
            usb.util.release_interface(device, self.interface)
        except Exception:  # pragma: no cover - best effort
            logger.debug("USB release failed", exc_info=True)
        # Reattach before dispose: disposing first would make pyusb reopen the handle.
        self._reattach_kernel_driver(device)
        try:
            usb.util.dispose_resources(device)
        except Exception:  # pragma: no cover - best effort
            logger.debug("USB dispose failed", exc_info=True)

    def _reattach_kernel_driver(self, device: Any) -> None:
        if not self._detached_kernel_driver:
            return
        self._detached_kernel_driver = False
        try:
            device.attach_kernel_driver(self.interface)
        except Exception:  # pragma: no cover - best effort
            logger.debug("reattaching the kernel driver failed", exc_info=True)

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
        check_read_only(request)
        header = parse_header(request)
        tid = header.transaction_id
        assert header.type == CMD_GET_DATA and header.attribute == ATT_ADC  # allowlist above
        return build_adc_reply(tid, encode_adc(self._reading()))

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
