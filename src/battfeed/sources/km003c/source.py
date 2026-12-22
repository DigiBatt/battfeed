"""Poll a ChargerLAB POWER-Z KM003C USB-C meter (read-only)."""

from __future__ import annotations

import importlib.util
import logging
from typing import Any, Mapping

from .protocol import AdcReading, adc_from_response, build_get_adc
from .transports import Transport, build_transport, find_serial_ports

__all__ = ["Km003cSource", "sample_from_reading"]

logger = logging.getLogger(__name__)

_TRANSPORT_KINDS = ("serial", "usb", "mock")
#: transport kind -> (module that must be importable, pip extra that provides it)
_HW_DEPS = {"serial": ("serial", "km003c"), "usb": ("usb", "km003c-usb")}
_OBJECT_SIDES = ("output", "input")
_INSTRUMENT_VENDOR = "ChargerLAB POWER-Z"


def _module_available(name: str) -> bool:
    """True when ``import name`` would succeed. Does not import the module."""
    return importlib.util.find_spec(name) is not None


def sample_from_reading(
    reading: AdcReading, *, object_side: str = "output", extended: bool = False
) -> dict[str, float | int | str]:
    """Map one decoded :class:`AdcReading` to BDF columns.

    Always present:

    * ``voltage_volt``: VBUS, from microvolts.
    * ``current_ampere``: IBUS, from microamps, signed for the test object
      (see below).
    * ``power_watt``: their product, with the same sign.

    With ``extended=True`` (columns outside the canonical BDF vocabulary, so
    off by default):

    * ``voltage_average_volt``, ``current_average_ampere``: the meter's own
      smoothed averages.
    * ``meter_temperature_celsius``: the meter's internal temperature (not
      the battery's); left out when the firmware reports no reading (the
      tested KM003C never reported one). A CSV header inferred from the
      first batch keeps the column only if that batch carries it; pass an
      explicit column list to the sink to keep it regardless.
    * ``cc1_voltage_volt``, ``cc2_voltage_volt``, ``dplus_voltage_volt``,
      ``dminus_voltage_volt``: the USB-C configuration-channel and data-line
      voltages.

    Sign rule (BDF convention: positive current charges the test object).
    The meter reports negative current for flow from its input socket
    (USB-C female) to its output plug (USB-C male), measured on a KM003C.
    ``object_side="output"`` (the default) means the battery under test sits
    on the output side, for example a phone or power bank being charged
    through the meter, so the meter's sign is flipped.
    ``object_side="input"`` means the battery under test feeds the input
    side, for example a power bank discharging into a phone, and the
    meter's sign is kept.
    """
    if object_side not in _OBJECT_SIDES:
        raise ValueError(f'object_side must be "output" or "input", got {object_side!r}')
    sign = -1.0 if object_side == "output" else 1.0
    voltage = reading.vbus_uv / 1e6
    current = sign * reading.ibus_ua / 1e6
    sample: dict[str, float | int | str] = {
        "voltage_volt": voltage,
        "current_ampere": current,
        "power_watt": round(voltage * current, 6),
    }
    if extended:
        sample["voltage_average_volt"] = reading.vbus_avg_uv / 1e6
        sample["current_average_ampere"] = sign * reading.ibus_avg_ua / 1e6
        temperature = reading.temperature_celsius
        if temperature is not None:
            sample["meter_temperature_celsius"] = temperature
        sample["cc1_voltage_volt"] = reading.cc1_tenth_mv / 1e4
        sample["cc2_voltage_volt"] = reading.cc2_tenth_mv / 1e4
        sample["dplus_voltage_volt"] = reading.dplus_tenth_mv / 1e4
        sample["dminus_voltage_volt"] = reading.dminus_tenth_mv / 1e4
    return sample


class Km003cSource:
    """Read voltage and current from a ChargerLAB POWER-Z KM003C USB-C meter.

    The meter sits inline in a USB-C connection, so the battery under test is
    whatever is plugged into one side of it: a power bank, a phone, a
    tablet, a laptop. Each :meth:`poll` asks the meter for one ADC reading
    (the command ChargerLAB documents for its meters) and returns one sample;
    the harvester's interval sets the rate. ChargerLAB's own software polls
    about every 200 ms. The serial transport has been run on a KM003C; the
    USB transport and the KM002C have not been tested on hardware.

    Field mapping, units and the sign rule are documented on
    :func:`sample_from_reading`. ``test_time_second`` is left to the
    harvester: the ADC reply carries no device timestamp.

    The connection is lazy: nothing talks to the meter until the first
    :meth:`poll`, which opens the transport. There is no session handshake:
    the meter answers the ADC request directly. :meth:`close` releases the
    port (idempotent; a later poll reopens it). A transport failure makes
    :meth:`poll` raise, which is deliberate: the harvester's error policy
    owns retry and backoff.

    Safety: read-only. Only the ADC request can be built (see
    :mod:`battfeed.sources.km003c.protocol`). The meter's
    1000-samples-per-second queue needs an authentication step built on keys
    extracted from ChargerLAB's firmware, which battfeed does not implement.

    Args:
        transport: ``"serial"`` (default; the meter's virtual serial port,
            needs ``pip install "battfeed[km003c]"``), ``"usb"`` (the vendor
            bulk interface, needs ``pip install "battfeed[km003c-usb]"``) or
            ``"mock"`` (a simulated meter, no hardware and no extras).
        port: Serial port for ``transport="serial"`` (``"COM5"``,
            ``"/dev/ttyACM0"``), or ``"auto"`` (default) to use the single
            KM003C found by its USB id. Ignored by the other transports.
        object_side: ``"output"`` (default) when the battery under test is on
            the meter's output (USB-C plug) side, ``"input"`` when it feeds
            the input (USB-C socket) side. Sets the current's sign.
        extended: Also emit the meter's averages, its internal temperature
            and the CC/D+/D- line voltages (non-canonical columns).
    """

    def __init__(
        self,
        transport: str = "serial",
        port: str | None = "auto",
        object_side: str = "output",
        extended: bool = False,
    ) -> None:
        transport = str(transport).lower()
        if transport not in _TRANSPORT_KINDS:
            raise ValueError(
                f"transport must be one of {list(_TRANSPORT_KINDS)}, got {transport!r}"
            )
        object_side = str(object_side).lower()
        if object_side not in _OBJECT_SIDES:
            raise ValueError(
                f'object_side must be "output" or "input", got {object_side!r} '
                "(the side of the meter the battery under test is plugged into)"
            )
        if not isinstance(extended, bool):
            raise ValueError(f"extended must be true or false, got {extended!r}")
        dep = _HW_DEPS.get(transport)
        if dep is not None and not _module_available(dep[0]):
            module, extra = dep
            raise ImportError(
                f"Km003cSource(transport={transport!r}) needs the optional {module!r} "
                f'package, which is not installed. Install it with: pip install "battfeed[{extra}]".'
            )
        self.name = "km003c"
        self._transport_kind = transport
        self._port = port
        self._object_side = object_side
        self._extended = extended
        self._transport: Transport | None = None
        self._tid = 0

    @classmethod
    def availability(cls) -> str | None:
        """Return None if a hardware transport can run here, else the reason.

        Checks for the optional libraries without importing them. The
        ``mock`` transport works either way.
        """
        if any(_module_available(module) for module, _extra in _HW_DEPS.values()):
            return None
        return (
            'needs pip install "battfeed[km003c]" (serial) or "battfeed[km003c-usb]" (usb); '
            'transport="mock" needs neither'
        )

    @classmethod
    def discover(cls, timeout_s: float = 1.0) -> list[dict[str, Any]]:
        """List KM003C meters visible as serial ports (see ``battfeed discover``).

        Each candidate's ``value`` plugs into the ``port`` option. Needs the
        ``battfeed[km003c]`` extra; meters used through the ``usb`` transport
        need no selector (the first one found is used).
        """
        del timeout_s  # enumeration is instant
        if not _module_available("serial"):
            return []
        return [
            {"option": "port", "value": c["port"], **{k: v for k, v in c.items() if k != "port"}}
            for c in find_serial_ports()
        ]

    def metadata(self) -> Mapping[str, Any]:
        """Describe the meter; opens it first so the port and USB serial are known.

        The harvester asks for metadata before the first poll. A meter that
        cannot be reached yet leaves ``port`` / ``usb_serial`` unknown instead
        of failing: the poll that follows raises and the error policy retries.
        """
        identity: dict[str, Any] = {}
        try:
            identity = self._ensure_open().identity()
        except Exception as exc:
            logger.info("KM003C identity unavailable for metadata: %s", exc)
        return {
            "source": self.name,
            "kind": "chargerlab-km003c",
            "instrument_model": f"{_INSTRUMENT_VENDOR} {identity.get('model', 'KM003C')}",
            "transport": self._transport_kind,
            "port": identity.get("port", self._port if self._transport_kind == "serial" else None),
            "usb_serial": identity.get("usb_serial"),
            "object_side": self._object_side,
            "extended": self._extended,
            "notes": (
                "Inline USB-C meter: voltage and current of the USB-C connection the "
                "battery under test is plugged into. Current sign follows BDF (positive "
                f"charges the test object), with the test object on the meter's "
                f"{self._object_side} side. test_time_second is the harvester's collection "
                "clock; the meter's ADC reply has no timestamp."
            ),
        }

    def poll(self) -> list[dict[str, float | int | str]]:
        """Return one sample, or raise when the meter cannot be reached.

        Any failure closes the transport, so the next poll reopens the meter:
        an unplugged and replugged cable, or a port that died while the
        computer slept, recovers without restarting the run.
        """
        transport = self._ensure_open()
        try:
            tid = self._next_tid()
            frame = transport.exchange(build_get_adc(tid))
            reading = adc_from_response(frame, transaction_id=tid)
        except Exception:
            self.close()
            raise
        return [
            sample_from_reading(reading, object_side=self._object_side, extended=self._extended)
        ]

    def close(self) -> None:
        """Release the meter. Idempotent."""
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()

    # -- internals -----------------------------------------------------------
    def _next_tid(self) -> int:
        self._tid = (self._tid + 1) & 0xFF
        return self._tid

    def _ensure_open(self) -> Transport:
        """Open the transport on first use."""
        if self._transport is not None:
            return self._transport
        transport = build_transport(self._transport_kind, self._port)
        try:
            transport.open()
        except Exception:
            transport.close()
            raise
        self._transport = transport
        return transport
