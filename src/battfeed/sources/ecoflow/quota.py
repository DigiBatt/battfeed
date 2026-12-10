"""Turn an EcoFlow quota snapshot into a battfeed sample.

The official API returns one flat object per device, keyed by dotted module
paths (``bms_bmsStatus.vol``, ``pd.wattsOutSum``). The DELTA 2 family keeps
the main pack's BMS values under ``bms_bmsStatus`` and an extra battery under
``bms_slave`` (DELTA 2) or ``bms_slave_bmsSlaveStatus_1``/``_2`` (DELTA 2 Max).

Units as reported: pack voltage and cell voltages in mV, current in mA,
capacities in mAh, temperatures in degC, powers in W. The BMS current is
positive while the pack charges and negative while it discharges, which is
the BDF convention. That sign was checked on two recorded snapshots (a
DELTA 2 supplying 43 W with -450 mA, and a DELTA 2 Max taking 875 W in
against 518 W out with +5306 mA); confirm it on a live charge.
"""

from __future__ import annotations

from typing import Any, Mapping

__all__ = ["PACK_PREFIXES", "cell_values", "quota_value", "sample_from_quota"]

#: ``pack`` option -> quota key prefix of that pack's BMS status.
PACK_PREFIXES: dict[str, str] = {
    "main": "bms_bmsStatus",
    "extra": "bms_slave",
    "extra1": "bms_slave_bmsSlaveStatus_1",
    "extra2": "bms_slave_bmsSlaveStatus_2",
}

#: Device-level power flows (not specific to one pack), W.
_DEVICE_POWER: tuple[tuple[str, str], ...] = (
    ("pd.wattsInSum", "device_input_power_watt"),
    ("pd.wattsOutSum", "device_output_power_watt"),
    ("inv.inputWatts", "ac_input_power_watt"),
    ("inv.outputWatts", "ac_output_power_watt"),
    ("mppt.inWatts", "solar_input_power_watt"),
)

#: Fewest entries a cell-voltage list must have to be emitted per cell. DELTA
#: packs are 15S or 16S; the app protocol is known to deliver partial lists of
#: one to six entries, whose positions cannot be trusted.
MIN_CELL_LIST = 8


def quota_value(quota: Mapping[str, Any], key: str) -> Any:
    """Look up a dotted key, accepting flat (``"a.b"``) or nested layouts."""
    if key in quota:
        return quota[key]
    node: Any = quota
    for part in key.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _scaled(quota: Mapping[str, Any], key: str, factor: float = 1.0) -> float | None:
    value = _number(quota_value(quota, key))
    if value is None:
        return None
    return round(value * factor, 6)


def cell_values(quota: Mapping[str, Any], key: str) -> list[float]:
    """Return a numeric list stored under ``key`` (empty when absent or malformed)."""
    raw = quota_value(quota, key)
    if not isinstance(raw, (list, tuple)):
        return []
    values = [_number(item) for item in raw]
    if any(value is None for value in values):
        return []
    return [float(value) for value in values if value is not None]


def sample_from_quota(
    quota: Mapping[str, Any],
    *,
    pack: str = "main",
    extended: bool = False,
    cell_count: int | None = None,
) -> dict[str, float | int]:
    """Build one sample for ``pack`` from a quota snapshot.

    Core columns: ``voltage_volt``, ``current_ampere``,
    ``surface_temperature_celsius`` (the BMS pack temperature, from the cell
    thermistors), ``state_of_charge_percent`` (the BMS value with decimals
    when present) and ``cycle_count``.

    With ``extended`` the sample also carries state of health, the pack's
    design, full and remaining capacity, the highest and lowest cell voltage
    and temperature, the MOSFET temperature, the pack's own input and output
    power, the device-level power flows, one column per cell thermistor when
    there are at least two, and one column per cell voltage when the snapshot
    holds a complete list. A cell-voltage list is complete when it has at
    least :data:`MIN_CELL_LIST` entries and, if ``cell_count`` is given,
    exactly that many.

    Absent fields are left out rather than filled with placeholders.
    """
    try:
        prefix = PACK_PREFIXES[pack]
    except KeyError:
        raise ValueError(f"pack must be one of {sorted(PACK_PREFIXES)}, got {pack!r}") from None

    def field(name: str, factor: float = 1.0) -> float | None:
        return _scaled(quota, f"{prefix}.{name}", factor)

    sample: dict[str, float | int] = {}
    voltage = field("vol", 0.001)
    if voltage is not None:
        sample["voltage_volt"] = voltage
    current = field("amp", 0.001)
    if current is not None:
        sample["current_ampere"] = current
    temperature = field("temp")
    if temperature is not None:
        sample["surface_temperature_celsius"] = temperature
    soc = field("f32ShowSoc")
    if soc is None:
        soc = field("soc")
    if soc is not None:
        sample["state_of_charge_percent"] = soc
    cycles = field("cycles")
    if cycles is not None:
        sample["cycle_count"] = int(cycles)
    if not extended:
        return sample

    for name, column, factor in (
        ("soh", "state_of_health_percent", 1.0),
        ("designCap", "design_capacity_ampere_hour", 0.001),
        ("fullCap", "full_capacity_ampere_hour", 0.001),
        ("remainCap", "remaining_capacity_ampere_hour", 0.001),
        ("maxCellVol", "maximum_cell_voltage_volt", 0.001),
        ("minCellVol", "minimum_cell_voltage_volt", 0.001),
        ("maxCellTemp", "maximum_cell_temperature_celsius", 1.0),
        ("minCellTemp", "minimum_cell_temperature_celsius", 1.0),
        ("maxMosTemp", "maximum_mosfet_temperature_celsius", 1.0),
        ("inputWatts", "pack_input_power_watt", 1.0),
        ("outputWatts", "pack_output_power_watt", 1.0),
    ):
        value = field(name, factor)
        if value is not None:
            sample[column] = value
    for key, column in _DEVICE_POWER:
        value = _scaled(quota, key)
        if value is not None:
            sample[column] = value

    cells = cell_values(quota, f"{prefix}.cellVol")
    if len(cells) >= MIN_CELL_LIST and (cell_count is None or len(cells) == cell_count):
        width = max(2, len(str(len(cells))))
        for index, millivolt in enumerate(cells, start=1):
            sample[f"cell_{index:0{width}d}_voltage_volt"] = round(millivolt * 0.001, 6)
    thermistors = cell_values(quota, f"{prefix}.cellTemp")
    if len(thermistors) >= 2:
        for index, celsius in enumerate(thermistors, start=1):
            sample[f"cell_thermistor_{index}_temperature_celsius"] = celsius
    return sample
