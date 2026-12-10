"""EcoFlow source: request signing, quota mapping, pacing, online state, metadata."""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.parse

import pytest

from battfeed import cli
from battfeed.registry import available_sources, create_source
from battfeed.sources.ecoflow import EcoflowSource
from battfeed.sources.ecoflow.api import (
    QUOTA_ALL_PATH,
    EcoflowApiError,
    EcoflowAuthError,
    EcoflowOpenApi,
    canonical_query,
    resolve_host,
    sign,
)
from battfeed.sources.ecoflow.quota import sample_from_quota
from battfeed.sources.ecoflow.source import MockEcoflowApi
from battfeed.testing import check_source

SN = "TESTDELTA2000001"

#: A DELTA 2 snapshot in the official API's flat layout, discharging into a
#: small AC load (current negative while the station supplies power).
DELTA2: dict = {
    "bms_bmsStatus.vol": 52990,
    "bms_bmsStatus.amp": -450,
    "bms_bmsStatus.temp": 27,
    "bms_bmsStatus.soc": 85,
    "bms_bmsStatus.f32ShowSoc": 85.1,
    "bms_bmsStatus.soh": 100,
    "bms_bmsStatus.cycles": 4,
    "bms_bmsStatus.designCap": 20000,
    "bms_bmsStatus.fullCap": 20000,
    "bms_bmsStatus.remainCap": 17141,
    "bms_bmsStatus.maxCellVol": 3313,
    "bms_bmsStatus.minCellVol": 3310,
    "bms_bmsStatus.maxCellTemp": 27,
    "bms_bmsStatus.minCellTemp": 25,
    "bms_bmsStatus.maxMosTemp": 35,
    "bms_bmsStatus.inputWatts": 0,
    "bms_bmsStatus.outputWatts": 24,
    "bms_bmsStatus.sysVer": 34275877,
    "bms_bmsStatus.cellVol": [3311 + (i % 3) for i in range(16)],
    "bms_bmsStatus.cellTemp": [25, 26, 26, 27, 26],
    "pd.wattsInSum": 0,
    "pd.wattsOutSum": 43,
    "inv.inputWatts": 0,
    "inv.outputWatts": 43,
    "mppt.inWatts": 0,
}


class FakeClient:
    def __init__(self, devices=None, quota=None):
        self.devices = (
            devices
            if devices is not None
            else [{"sn": SN, "online": 1, "productName": "DELTA 2", "deviceName": "Delta 2"}]
        )
        self.quota = quota if quota is not None else dict(DELTA2)
        self.calls: list = []
        self.fail: Exception | None = None

    def device_list(self):
        self.calls.append("list")
        if self.fail:
            raise self.fail
        return [dict(device) for device in self.devices]

    def quota_all(self, serial):
        self.calls.append(("quota", serial))
        if self.fail:
            raise self.fail
        return dict(self.quota)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make(client=None, clock=None, **options) -> EcoflowSource:
    options.setdefault("serial", SN)
    source = EcoflowSource(client=client or FakeClient(), **options)
    source._monotonic = clock or Clock()
    return source


# --- signing and requests ---------------------------------------------------


def test_signature_matches_ecoflow_documented_example():
    query = canonical_query({"sn": "123456789", "params": {"cmdSet": 11, "id": 24, "eps": 0}})
    assert query == "params.cmdSet=11&params.eps=0&params.id=24&sn=123456789"
    signature = sign(
        "WIbFEKre0s6sLnh4ei7SPUeYnptHG6V",
        "Fp4SvIprYSDPXtYJidEtUAd1o",
        "345164",
        "1671171709428",
        query,
    )
    assert signature == "07c13b65e037faf3b153d51613638fa80003c4c38d2407379a7f52851af1473e"


def test_canonical_query_flattens_lists_and_handles_empty():
    assert canonical_query(None) == ""
    assert canonical_query({"b": [1, 2], "a": "x"}) == "a=x&b[0]=1&b[1]=2"


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("eu", "api-e.ecoflow.com"),
        ("US", "api-a.ecoflow.com"),
        ("global", "api.ecoflow.com"),
        ("https://api-e.ecoflow.com/", "api-e.ecoflow.com"),
    ],
)
def test_resolve_host(given, expected):
    assert resolve_host(given) == expected


@pytest.mark.parametrize("bad", ["", "https://", "api.ecoflow.com/iot-open"])
def test_resolve_host_rejects_paths_and_empty(bad):
    with pytest.raises(ValueError):
        resolve_host(bad)


def _api(responder, clock=lambda: 1671171709.428):
    seen: list = []

    def http_get(url, headers, timeout_s):
        seen.append((url, dict(headers), timeout_s))
        return responder(url)

    return EcoflowOpenApi("AK", "SK", host="eu", http_get=http_get, clock=clock), seen


def test_quota_request_is_signed_and_unwrapped():
    body = json.dumps({"code": "0", "message": "Success", "data": DELTA2}).encode()
    api, seen = _api(lambda url: (200, body))
    assert api.quota_all(SN)["bms_bmsStatus.vol"] == 52990
    url, headers, _ = seen[0]
    parts = urllib.parse.urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "api-e.ecoflow.com",
        QUOTA_ALL_PATH,
    )
    assert urllib.parse.parse_qs(parts.query) == {"sn": [SN]}
    assert headers["accessKey"] == "AK"
    assert headers["timestamp"] == "1671171709428"
    expected = hmac.new(
        b"SK",
        f"sn={SN}&accessKey=AK&nonce={headers['nonce']}&timestamp=1671171709428".encode(),
        hashlib.sha256,
    ).hexdigest()
    assert headers["sign"] == expected
    assert "SK" not in json.dumps(headers)


def test_device_list_request_has_no_query():
    body = json.dumps({"code": "0", "message": "Success", "data": [{"sn": SN, "online": 1}]})
    api, seen = _api(lambda url: (200, body.encode()))
    assert api.device_list() == [{"sn": SN, "online": 1}]
    assert "?" not in seen[0][0]


def test_client_refuses_paths_outside_the_read_set():
    api, seen = _api(lambda url: (200, b"{}"))
    with pytest.raises(ValueError, match="refusing"):
        api._get("/iot-open/sign/device/quota")
    assert seen == []


def test_auth_error_code_raises_auth_error():
    body = json.dumps({"code": "8513", "message": "accessKey is invalid"}).encode()
    api, _ = _api(lambda url: (200, body))
    with pytest.raises(EcoflowAuthError, match="region") as info:
        api.device_list()
    assert info.value.code == "8513"


def test_other_error_code_raises_api_error_with_code():
    body = json.dumps({"code": "1006", "message": "device offline"}).encode()
    api, _ = _api(lambda url: (200, body))
    with pytest.raises(EcoflowApiError, match="device offline") as info:
        api.quota_all(SN)
    assert info.value.code == "1006"
    assert not isinstance(info.value, EcoflowAuthError)


def test_non_json_and_network_failures_raise_api_error():
    api, _ = _api(lambda url: (502, b"<html>bad gateway</html>"))
    with pytest.raises(EcoflowApiError, match="HTTP 502"):
        api.quota_all(SN)

    def down(url):
        raise OSError("connection refused")

    api, _ = _api(down)
    with pytest.raises(EcoflowApiError, match="unreachable"):
        api.device_list()


def test_unexpected_data_shapes_raise():
    api, _ = _api(lambda url: (200, json.dumps({"code": "0", "data": {"x": 1}}).encode()))
    with pytest.raises(EcoflowApiError, match="expected a list"):
        api.device_list()
    api, _ = _api(lambda url: (200, json.dumps({"code": "0", "data": []}).encode()))
    with pytest.raises(EcoflowApiError, match="expected an object"):
        api.quota_all(SN)


def test_empty_keys_rejected():
    with pytest.raises(ValueError):
        EcoflowOpenApi(" ", "SK")


# --- quota mapping ----------------------------------------------------------


def test_core_columns_converted_to_si_with_bdf_sign():
    assert sample_from_quota(DELTA2) == {
        "voltage_volt": 52.99,
        "current_ampere": -0.45,
        "surface_temperature_celsius": 27.0,
        "state_of_charge_percent": 85.1,
        "cycle_count": 4,
    }


def test_soc_falls_back_to_integer_soc():
    quota = {k: v for k, v in DELTA2.items() if k != "bms_bmsStatus.f32ShowSoc"}
    assert sample_from_quota(quota)["state_of_charge_percent"] == 85.0


def test_extended_columns():
    sample = sample_from_quota(DELTA2, extended=True)
    assert sample["state_of_health_percent"] == 100.0
    assert sample["design_capacity_ampere_hour"] == 20.0
    assert sample["remaining_capacity_ampere_hour"] == 17.141
    assert sample["maximum_cell_voltage_volt"] == 3.313
    assert sample["minimum_cell_temperature_celsius"] == 25.0
    assert sample["maximum_mosfet_temperature_celsius"] == 35.0
    assert sample["pack_output_power_watt"] == 24.0
    assert sample["device_output_power_watt"] == 43.0
    assert sample["ac_output_power_watt"] == 43.0
    assert sample["cell_01_voltage_volt"] == 3.311
    assert sample["cell_16_voltage_volt"] == 3.311
    assert "cell_17_voltage_volt" not in sample
    assert sample["cell_thermistor_5_temperature_celsius"] == 26.0
    assert all(isinstance(value, (int, float)) for value in sample.values())


def test_partial_or_mismatched_cell_lists_are_not_emitted():
    partial = dict(DELTA2, **{"bms_bmsStatus.cellVol": [3461, 3485, 3454]})
    assert not any(k.startswith("cell_0") for k in sample_from_quota(partial, extended=True))
    full = sample_from_quota(DELTA2, extended=True, cell_count=15)
    assert not any(k.startswith("cell_0") for k in full)
    malformed = dict(DELTA2, **{"bms_bmsStatus.cellVol": [3300] * 15 + ["x"]})
    assert not any(k.startswith("cell_0") for k in sample_from_quota(malformed, extended=True))


def test_nested_layout_and_extra_pack():
    nested = {"bms_slave": {"vol": 52000, "amp": 1200, "temp": 22, "soc": 40, "cycles": 9}}
    assert sample_from_quota(nested, pack="extra") == {
        "voltage_volt": 52.0,
        "current_ampere": 1.2,
        "surface_temperature_celsius": 22.0,
        "state_of_charge_percent": 40.0,
        "cycle_count": 9,
    }
    with pytest.raises(ValueError, match="pack"):
        sample_from_quota(DELTA2, pack="slave")


def test_booleans_and_junk_values_are_ignored():
    quota = {"bms_bmsStatus.vol": True, "bms_bmsStatus.amp": "n/a", "bms_bmsStatus.temp": "21.5"}
    assert sample_from_quota(quota) == {"surface_temperature_celsius": 21.5}


# --- source -----------------------------------------------------------------


def test_registered_as_builtin_and_entry_point():
    assert available_sources()["ecoflow"] is EcoflowSource
    source = create_source("ecoflow", api="mock")
    assert source.name == "ecoflow"


def test_missing_keys_fail_with_instructions(monkeypatch):
    monkeypatch.delenv("ECOFLOW_ACCESS_KEY", raising=False)
    monkeypatch.delenv("ECOFLOW_SECRET_KEY", raising=False)
    with pytest.raises(ValueError, match="ECOFLOW_ACCESS_KEY"):
        EcoflowSource(serial=SN)


def test_keys_from_environment_and_no_network_with_explicit_serial(monkeypatch):
    monkeypatch.setenv("ECOFLOW_ACCESS_KEY", "env-access")
    monkeypatch.setenv("ECOFLOW_SECRET_KEY", "env-secret")
    source = EcoflowSource(serial=SN, host="us")
    assert source._client.host == "api-a.ecoflow.com"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"pack": "slave"}, "pack"),
        ({"api": "ble"}, "api"),
        ({"extended": "yes"}, "extended"),
        ({"min_interval_s": -1}, "min_interval_s"),
        ({"online_check_s": 0}, "online_check_s"),
        ({"timeout_s": float("nan")}, "timeout_s"),
        ({"serial": " "}, "serial"),
    ],
)
def test_invalid_options(options, message):
    with pytest.raises(ValueError, match=message):
        make(**options)


def test_auto_serial_resolution():
    assert make(serial="auto")._serial == SN
    with pytest.raises(ValueError, match="no device"):
        make(client=FakeClient(devices=[]), serial="auto")
    two = FakeClient(devices=[{"sn": "A1", "online": 1}, {"sn": "B2", "online": 0}])
    with pytest.raises(ValueError, match="ambiguous: A1 .*online.*B2 .*offline"):
        make(client=two, serial="auto")
    broken = FakeClient()
    broken.fail = EcoflowAuthError("refused", code="8513")
    with pytest.raises(ValueError, match="serial='auto': refused"):
        make(client=broken, serial="auto")


def test_poll_returns_one_fresh_sample():
    source = make()
    first = source.poll()
    assert first == [sample_from_quota(DELTA2)]


def test_polls_are_paced_by_min_interval():
    clock, client = Clock(), FakeClient()
    source = make(client=client, clock=clock, min_interval_s=10)
    assert len(source.poll()) == 1
    clock.t += 9
    assert source.poll() == []
    clock.t += 1
    assert len(source.poll()) == 1
    assert client.calls.count(("quota", SN)) == 2


def test_offline_station_yields_nothing_until_rechecked():
    clock = Clock()
    client = FakeClient(devices=[{"sn": SN, "online": 0}])
    source = make(client=client, clock=clock, min_interval_s=0, online_check_s=60)
    assert source.poll() == []
    clock.t += 30
    assert source.poll() == []
    assert ("quota", SN) not in client.calls
    assert client.calls.count("list") == 1
    client.devices = [{"sn": SN, "online": 1}]
    clock.t += 30
    assert len(source.poll()) == 1
    assert client.calls.count("list") == 2


def test_failed_fetch_is_retried_on_the_next_poll():
    clock, client = Clock(), FakeClient()
    source = make(client=client, clock=clock, min_interval_s=10)
    client.fail = EcoflowApiError("timeout")
    with pytest.raises(EcoflowApiError):
        source.poll()
    client.fail = None
    clock.t += 1
    assert len(source.poll()) == 1  # no pacing delay after a failure


def test_unbound_device_raises():
    source = make(client=FakeClient(devices=[{"sn": "OTHER", "online": 1}]))
    with pytest.raises(EcoflowApiError, match="not bound"):
        source.poll()


def test_missing_pack_raises():
    source = make(pack="extra")
    with pytest.raises(EcoflowApiError, match="pack='extra'"):
        source.poll()


def test_partial_cell_list_after_full_one_is_dropped():
    clock, client = Clock(), FakeClient()
    source = make(client=client, clock=clock, extended=True, min_interval_s=0)
    assert "cell_16_voltage_volt" in source.poll()[0]
    client.quota = dict(DELTA2, **{"bms_bmsStatus.cellVol": [3300] * 8})
    clock.t += 1
    assert not any(k.startswith("cell_0") for k in source.poll()[0])


def test_metadata_describes_station_without_keys(monkeypatch):
    monkeypatch.setenv("ECOFLOW_ACCESS_KEY", "env-access")
    monkeypatch.setenv("ECOFLOW_SECRET_KEY", "env-secret")
    source = make()
    info = source.metadata()
    assert info["product_name"] == "DELTA 2"
    assert info["online"] is True
    assert info["design_capacity_ampere_hour"] == 20.0
    assert info["bms_firmware_raw"] == "34275877"
    text = json.dumps(info)
    assert "env-access" not in text and "env-secret" not in text
    assert source.metadata() is info  # cached


def test_metadata_partial_when_cloud_fails_and_not_cached():
    client = FakeClient()
    client.fail = EcoflowApiError("down")
    source = make(client=client)
    assert source.metadata()["product_name"] is None
    client.fail = None
    assert source.metadata()["product_name"] == "DELTA 2"


def test_discover_lists_account_devices():
    client = FakeClient(
        devices=[{"sn": "A1", "online": 1, "productName": "DELTA 2"}, {"online": 1}]
    )
    assert EcoflowSource.discover(client=client) == [
        {"option": "serial", "value": "A1", "ready": True, "product": "DELTA 2", "name": None}
    ]


def test_mock_api_satisfies_contract():
    check_source(EcoflowSource(api="mock", min_interval_s=0, extended=True))


def test_mock_api_discharges_over_polls():
    clock = Clock()
    source = EcoflowSource(api="mock", min_interval_s=0)
    source._monotonic = clock
    first = source.poll()[0]
    clock.t += 5
    second = source.poll()[0]
    assert first["current_ampere"] == -6.0
    assert second["state_of_charge_percent"] < first["state_of_charge_percent"]
    assert source.metadata()["serial"] == MockEcoflowApi.SERIAL


def test_cli_scrubs_ecoflow_keys_from_the_environment(monkeypatch):
    monkeypatch.setenv("ECOFLOW_ACCESS_KEY", "env-access")
    monkeypatch.setenv("ECOFLOW_SECRET_KEY", "env-secret")
    values = cli._resolve_secret_values("ecoflow", {"serial": SN})
    assert "env-access" in values and "env-secret" in values
