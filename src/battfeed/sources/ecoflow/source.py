"""Poll an EcoFlow power station's battery through EcoFlow's official cloud API."""

from __future__ import annotations

import logging
import math
import os
import time
from typing import Any, Callable, Mapping, Protocol

from .api import EcoflowApiError, EcoflowOpenApi, resolve_host
from .quota import MIN_CELL_LIST, PACK_PREFIXES, cell_values, quota_value, sample_from_quota

__all__ = ["EcoflowSource", "MockEcoflowApi"]

logger = logging.getLogger(__name__)

ACCESS_KEY_ENV = "ECOFLOW_ACCESS_KEY"
SECRET_KEY_ENV = "ECOFLOW_SECRET_KEY"

_APIS = ("official", "mock")


class EcoflowClient(Protocol):
    """The two read calls the source needs; :class:`EcoflowOpenApi` provides them."""

    def device_list(self) -> list[dict[str, Any]]: ...

    def quota_all(self, serial: str) -> dict[str, Any]: ...


class EcoflowSource:
    """Read one battery pack of an EcoFlow power station from EcoFlow's cloud.

    Uses the official developer API: the station reports to EcoFlow's cloud
    over Wi-Fi, and each poll fetches the latest full quota snapshot the cloud
    holds (``GET /iot-open/sign/device/quota/all``). The station must be bound
    to the EcoFlow account that owns the developer keys. Written against the
    DELTA 2 family's quota keys; other models that use the same
    ``bms_bmsStatus`` names work too.

    Emitted columns (see :func:`battfeed.sources.ecoflow.quota.sample_from_quota`):
    ``voltage_volt``, ``current_ampere`` (positive = charging),
    ``surface_temperature_celsius``, ``state_of_charge_percent`` and
    ``cycle_count``; ``extended=true`` adds state of health, capacities, cell
    extremes, per-cell voltages and thermistors, and power flows. Those extra
    columns are outside the BDF vocabulary, which is why they are opt-in.

    Polling is paced for a cloud API: a call to :meth:`poll` sooner than
    ``min_interval_s`` after the last fetch returns no samples, so a 1 s
    harvester interval does not turn into one request per second. Online
    state comes from the device list, checked every ``online_check_s``; while
    the station is offline, polls return no samples instead of repeating the
    cloud's last snapshot. Network and API errors raise, and the harvester
    retries them.

    Args:
        serial: Station serial number. ``"auto"`` picks the only device on the
            account at construction and fails when there are none or several
            (``battfeed discover --source ecoflow`` lists them).
        pack: ``main``, or ``extra`` (DELTA 2 extra battery), ``extra1`` /
            ``extra2`` (DELTA 2 Max extra batteries).
        host: ``eu`` (default), ``us``, ``global``, or an API host name. It
            must match the region of the account.
        access_key: Developer access key; default from ``ECOFLOW_ACCESS_KEY``.
        secret_key: Developer secret key; default from ``ECOFLOW_SECRET_KEY``.
        api: ``official``, or ``mock`` for a simulated DELTA 2 that needs no
            keys and no network.
        extended: Emit the non-vocabulary columns listed above.
        min_interval_s: Shortest time between two cloud fetches.
        online_check_s: How often to re-read the device list for online state.
        timeout_s: HTTP timeout per request.
        client: Injectable client for tests (overrides ``api``).
    """

    def __init__(
        self,
        serial: str = "auto",
        pack: str = "main",
        host: str = "eu",
        access_key: str | None = None,
        secret_key: str | None = None,
        api: str = "official",
        extended: bool = False,
        min_interval_s: float = 5.0,
        online_check_s: float = 60.0,
        timeout_s: float = 10.0,
        client: EcoflowClient | None = None,
    ) -> None:
        self.name = "ecoflow"
        if pack not in PACK_PREFIXES:
            raise ValueError(f"pack must be one of {sorted(PACK_PREFIXES)}, got {pack!r}")
        if api not in _APIS:
            raise ValueError(f"api must be one of {list(_APIS)}, got {api!r}")
        if not isinstance(extended, bool):
            raise ValueError(f"extended must be true or false, got {extended!r}")
        for option, value, allow_zero in (
            ("min_interval_s", min_interval_s, True),
            ("online_check_s", online_check_s, False),
            ("timeout_s", timeout_s, False),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{option} must be a number, got {value!r}")
            if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
                raise ValueError(
                    f"{option} must be {'>= 0' if allow_zero else '> 0'}, got {value!r}"
                )
        if not isinstance(serial, str) or not serial.strip():
            raise ValueError(f"serial must be a serial number or 'auto', got {serial!r}")

        self._pack = pack
        self._api_kind = api
        self._extended = extended
        self._min_interval_s = float(min_interval_s)
        self._online_check_s = float(online_check_s)
        self._monotonic: Callable[[], float] = time.monotonic  # tests replace it
        if client is not None:
            self._client: EcoflowClient = client
            self._host = "injected"
        elif api == "mock":
            self._client = MockEcoflowApi()
            self._host = "mock"
        else:
            self._host = resolve_host(host)
            self._client = EcoflowOpenApi(
                *_credentials(access_key, secret_key), host=self._host, timeout_s=timeout_s
            )

        serial = serial.strip()
        if serial == "auto":
            serial = _resolve_auto_serial(self._client)
        self._serial = serial

        self._last_fetch: float | None = None
        self._next_online_check: float | None = None
        self._online: bool | None = None
        self._cell_count: int | None = None
        self._metadata_cache: dict[str, Any] | None = None

    @classmethod
    def availability(cls) -> str | None:
        """Pure standard library, so always available; keys are checked on construction."""
        return None

    @classmethod
    def discover(
        cls,
        timeout_s: float = 10.0,
        host: str = "eu",
        access_key: str | None = None,
        secret_key: str | None = None,
        client: EcoflowClient | None = None,
    ) -> list[dict[str, Any]]:
        """List the stations bound to the developer account (``battfeed discover``).

        ``ready`` is the station's online flag: an offline station is still a
        valid ``serial`` but yields no samples until it reconnects.
        """
        resolved = client or EcoflowOpenApi(
            *_credentials(access_key, secret_key), host=host, timeout_s=timeout_s
        )
        return [
            {
                "option": "serial",
                "value": str(device.get("sn")),
                "ready": _is_online(device),
                "product": device.get("productName"),
                "name": device.get("deviceName"),
            }
            for device in resolved.device_list()
            if device.get("sn")
        ]

    def metadata(self) -> Mapping[str, Any]:
        """Describe the station and pack; cached after the first complete fetch.

        Fetch failures are tolerated: the static fields are returned with
        device fields left ``None``, and nothing is cached, so the next call
        tries again. Keys are never included.
        """
        if self._metadata_cache is not None:
            return self._metadata_cache
        prefix = PACK_PREFIXES[self._pack]
        info: dict[str, Any] = {
            "source": self.name,
            "kind": "ecoflow-cloud-battery",
            "api": self._api_kind,
            "host": self._host,
            "serial": self._serial,
            "pack": self._pack,
            "quota_prefix": prefix,
            "product_name": None,
            "device_name": None,
            "online": None,
            "pack_serial": None,
            "hardware_version": None,
            "bms_firmware_raw": None,
            "design_capacity_ampere_hour": None,
            "notes": (
                "EcoFlow official cloud API, quota/all snapshots; pack voltage mV, "
                "current mA (positive = charging, BDF convention), capacities mAh, "
                "temperatures degC, converted to SI. Sample time is when the snapshot "
                "was fetched, not when the station measured it."
            ),
        }
        try:
            device = self._find_device(self._client.device_list())
            info["product_name"] = device.get("productName")
            info["device_name"] = device.get("deviceName")
            info["online"] = _is_online(device)
            quota = self._client.quota_all(self._serial)
        except EcoflowApiError as exc:
            logger.warning("EcoFlow metadata fetch failed (returning partial): %s", exc)
            return info
        info["pack_serial"] = _text(quota_value(quota, f"{prefix}.packSn"))
        info["hardware_version"] = _text(quota_value(quota, f"{prefix}.hwVersion"))
        info["bms_firmware_raw"] = _text(quota_value(quota, f"{prefix}.sysVer"))
        design = quota_value(quota, f"{prefix}.designCap")
        if isinstance(design, (int, float)) and not isinstance(design, bool):
            info["design_capacity_ampere_hour"] = round(design / 1000.0, 3)
        self._metadata_cache = info
        return info

    def poll(self) -> list[dict[str, float | int | str]]:
        """Fetch one snapshot and return it as a sample, or nothing when paced or offline."""
        now = self._monotonic()
        if self._last_fetch is not None and now - self._last_fetch < self._min_interval_s:
            return []
        if self._next_online_check is None or now >= self._next_online_check:
            online = _is_online(self._find_device(self._client.device_list()))
            self._next_online_check = now + self._online_check_s
            if online != self._online:
                if online:
                    logger.info("EcoFlow %s is online", self._serial)
                else:
                    logger.warning(
                        "EcoFlow %s is offline; no samples until it reconnects", self._serial
                    )
            self._online = online
        if not self._online:
            self._last_fetch = now
            return []

        quota = self._client.quota_all(self._serial)
        self._last_fetch = now
        prefix = PACK_PREFIXES[self._pack]
        cells = len(cell_values(quota, f"{prefix}.cellVol"))
        if cells >= MIN_CELL_LIST and cells > (self._cell_count or 0):
            self._cell_count = cells
        sample = sample_from_quota(
            quota, pack=self._pack, extended=self._extended, cell_count=self._cell_count
        )
        if "voltage_volt" not in sample and "current_ampere" not in sample:
            raise EcoflowApiError(
                f"EcoFlow {self._serial}: snapshot has no {prefix} voltage or current "
                f"(is pack={self._pack!r} connected?)"
            )
        return [dict(sample)]

    def close(self) -> None:
        """Nothing to release: every request is a separate HTTPS call."""

    def _find_device(self, devices: list[dict[str, Any]]) -> dict[str, Any]:
        for device in devices:
            if str(device.get("sn")) == self._serial:
                return device
        raise EcoflowApiError(
            f"EcoFlow device {self._serial} is not bound to this developer account "
            f"({len(devices)} device(s) listed)"
        )


def _credentials(access_key: str | None, secret_key: str | None) -> tuple[str, str]:
    access = access_key or os.environ.get(ACCESS_KEY_ENV, "")
    secret = secret_key or os.environ.get(SECRET_KEY_ENV, "")
    if not access.strip() or not secret.strip():
        raise ValueError(
            f"EcoFlow developer keys missing: set {ACCESS_KEY_ENV} and {SECRET_KEY_ENV} "
            "(issued on the EcoFlow developer portal, e.g. developer-eu.ecoflow.com), "
            "or use api=mock for a simulated station"
        )
    return access, secret


def _resolve_auto_serial(client: EcoflowClient) -> str:
    """Resolve ``serial="auto"`` to the account's only device; never guess."""
    try:
        devices = [device for device in client.device_list() if device.get("sn")]
    except EcoflowApiError as exc:
        raise ValueError(f"serial='auto': {exc}") from exc
    if len(devices) == 1:
        serial = str(devices[0]["sn"])
        logger.info("serial='auto' resolved to %s", serial)
        return serial
    if not devices:
        raise ValueError(
            "serial='auto': no device is bound to this EcoFlow developer account; "
            "add the station in the EcoFlow app with the same account first"
        )
    listing = ", ".join(
        f"{device['sn']} ({device.get('productName') or '?'}, "
        f"{'online' if _is_online(device) else 'offline'})"
        for device in devices
    )
    raise ValueError(f"serial='auto' is ambiguous: {listing}. Pass serial=... to pick one.")


def _is_online(device: Mapping[str, Any]) -> bool:
    value = device.get("online")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        try:
            return int(value) == 1
        except ValueError:
            return False
    return False


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, (list, dict)):
        return None
    text = str(value).strip()
    return text or None


class MockEcoflowApi:
    """A simulated DELTA 2 on a 300 W load, for dry runs without keys or network.

    Each :meth:`quota_all` call advances the simulation by ``step_s`` seconds
    of discharge, so a run shows falling voltage and state of charge.
    """

    SERIAL = "MOCKDELTA2000001"

    def __init__(self, step_s: float = 5.0) -> None:
        self._step_s = step_s
        self._remain_mah = 17_000.0

    def device_list(self) -> list[dict[str, Any]]:
        return [
            {
                "sn": self.SERIAL,
                "deviceName": "DELTA 2 (mock)",
                "productName": "DELTA 2",
                "online": 1,
            }
        ]

    def quota_all(self, serial: str) -> dict[str, Any]:
        if serial != self.SERIAL:
            raise EcoflowApiError(f"mock: unknown device {serial}", code="1006")
        current_ma = -6_000
        self._remain_mah = max(0.0, self._remain_mah + current_ma * self._step_s / 3600.0)
        soc = 100.0 * self._remain_mah / 20_000.0
        cell_mv = [
            int(3150 + 2.2 * soc + offset)
            for offset in (0, 1, -1, 2, 0, -2, 1, 0, 3, -1, 0, 1, -3, 2, 0, -1)
        ]
        return {
            "bms_bmsStatus.vol": sum(cell_mv),
            "bms_bmsStatus.amp": current_ma,
            "bms_bmsStatus.temp": 27,
            "bms_bmsStatus.soc": int(soc),
            "bms_bmsStatus.f32ShowSoc": round(soc, 2),
            "bms_bmsStatus.soh": 100,
            "bms_bmsStatus.cycles": 4,
            "bms_bmsStatus.designCap": 20_000,
            "bms_bmsStatus.fullCap": 20_000,
            "bms_bmsStatus.remainCap": int(self._remain_mah),
            "bms_bmsStatus.maxCellVol": max(cell_mv),
            "bms_bmsStatus.minCellVol": min(cell_mv),
            "bms_bmsStatus.maxCellTemp": 28,
            "bms_bmsStatus.minCellTemp": 26,
            "bms_bmsStatus.maxMosTemp": 35,
            "bms_bmsStatus.inputWatts": 0,
            "bms_bmsStatus.outputWatts": 310,
            "bms_bmsStatus.cellVol": cell_mv,
            "bms_bmsStatus.cellTemp": [26, 27, 27, 28, 27],
            "bms_bmsStatus.sysVer": 34275877,
            "pd.wattsInSum": 0,
            "pd.wattsOutSum": 300,
            "inv.inputWatts": 0,
            "inv.outputWatts": 300,
            "mppt.inWatts": 0,
        }
