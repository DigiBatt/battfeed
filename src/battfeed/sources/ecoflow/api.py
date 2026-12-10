"""Read-only client for EcoFlow's official developer (IoT open platform) HTTP API.

EcoFlow issues an access key and a secret key per account on its developer
portal (developer-eu.ecoflow.com for Europe). Every request carries the access
key, a random nonce, a millisecond timestamp and an HMAC-SHA256 signature over
the sorted query parameters followed by those three values, keyed with the
secret key. The secret key itself never leaves this process.

Only two read endpoints are reachable through :class:`EcoflowOpenApi`: the
device list and the full quota snapshot of one device. The command endpoint
(``PUT /iot-open/sign/device/quota``) is deliberately not implemented, and
:meth:`EcoflowOpenApi._get` refuses any path outside :data:`READ_PATHS`, so
read-only is a property of the client rather than of its callers (invariant I1).
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping

__all__ = [
    "AUTH_ERROR_CODES",
    "DEVICE_LIST_PATH",
    "EcoflowApiError",
    "EcoflowAuthError",
    "EcoflowOpenApi",
    "HOSTS",
    "QUOTA_ALL_PATH",
    "READ_PATHS",
    "canonical_query",
    "resolve_host",
    "sign",
]

#: Region aliases for the API host. EcoFlow binds a developer key to the region
#: of the account; a key used against the wrong region fails with code 8513.
HOSTS: dict[str, str] = {
    "eu": "api-e.ecoflow.com",
    "us": "api-a.ecoflow.com",
    "global": "api.ecoflow.com",
}

DEVICE_LIST_PATH = "/iot-open/sign/device/list"
QUOTA_ALL_PATH = "/iot-open/sign/device/quota/all"

#: The only paths the client will request.
READ_PATHS: frozenset[str] = frozenset({DEVICE_LIST_PATH, QUOTA_ALL_PATH})

#: Response codes that mean the credentials were refused. 8513 covers both a
#: wrong key and a key issued for another region.
AUTH_ERROR_CODES: frozenset[str] = frozenset({"8513"})

#: ``http_get(url, headers, timeout_s) -> (status, body)``; injectable for tests.
HttpGet = Callable[[str, Mapping[str, str], float], tuple[int, bytes]]


class EcoflowApiError(RuntimeError):
    """The API answered with an error, or could not be reached.

    ``code`` is EcoFlow's response code (a string) when the failure came from
    an API response, else ``None`` (network failure, HTTP error, bad JSON).
    """

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class EcoflowAuthError(EcoflowApiError):
    """The access key or secret key was refused; retrying will not help."""


def resolve_host(host: str) -> str:
    """Map a region alias (``eu``/``us``/``global``) to its host name.

    Any other value is taken as a host name, with an optional ``https://``
    prefix and trailing slash removed.
    """
    value = host.strip()
    alias = HOSTS.get(value.lower())
    if alias:
        return alias
    for prefix in ("https://", "http://"):
        if value.lower().startswith(prefix):
            value = value[len(prefix) :]
    value = value.rstrip("/")
    if not value or "/" in value:
        raise ValueError(f"host must be eu, us, global or a bare host name, got {host!r}")
    return value


def _flatten(prefix: str, value: Any, out: list[tuple[str, str]]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            _flatten(f"{prefix}.{key}" if prefix else str(key), item, out)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _flatten(f"{prefix}[{index}]", item, out)
    else:
        out.append((prefix, str(value)))


def canonical_query(params: Mapping[str, Any] | None) -> str:
    """Flatten and sort request parameters the way EcoFlow signs them.

    Nested mappings become dotted keys (``params.id``), lists become indexed
    keys (``ids[0]``), and the ``key=value`` pairs are sorted by key in ASCII
    order and joined with ``&``.
    """
    if not params:
        return ""
    pairs: list[tuple[str, str]] = []
    _flatten("", params, pairs)
    pairs.sort(key=lambda pair: pair[0])
    return "&".join(f"{key}={value}" for key, value in pairs)


def sign(secret_key: str, access_key: str, nonce: str, timestamp: str, query: str = "") -> str:
    """Return the hex HMAC-SHA256 signature EcoFlow expects for one request."""
    target = f"accessKey={access_key}&nonce={nonce}&timestamp={timestamp}"
    if query:
        target = f"{query}&{target}"
    return hmac.new(secret_key.encode("utf-8"), target.encode("utf-8"), hashlib.sha256).hexdigest()


def _urllib_get(url: str, headers: Mapping[str, str], timeout_s: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310 (https only)
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read() or b""


class EcoflowOpenApi:
    """Signed, read-only access to the device list and device quotas.

    Args:
        access_key: Developer access key (sent in a header).
        secret_key: Developer secret key (used only to sign; never sent).
        host: Region alias or host name; see :func:`resolve_host`.
        timeout_s: Per-request timeout.
        http_get: Injectable transport for tests.
        clock: Injectable wall clock (seconds) for the request timestamp.
    """

    def __init__(
        self,
        access_key: str,
        secret_key: str,
        host: str = "eu",
        timeout_s: float = 10.0,
        http_get: HttpGet | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._access_key = access_key.strip()
        self._secret_key = secret_key.strip()
        if not self._access_key or not self._secret_key:
            raise ValueError("EcoFlow access key and secret key must both be non-empty")
        self.host = resolve_host(host)
        self._timeout_s = timeout_s
        self._http_get: HttpGet = http_get or _urllib_get
        self._clock = clock

    def device_list(self) -> list[dict[str, Any]]:
        """Return the devices bound to the developer account.

        Each entry carries at least ``sn`` and ``online`` (1 or 0); EcoFlow
        usually adds ``deviceName`` and ``productName``.
        """
        data = self._get(DEVICE_LIST_PATH)
        if not isinstance(data, list):
            raise EcoflowApiError(f"device list: expected a list, got {type(data).__name__}")
        return [entry for entry in data if isinstance(entry, dict)]

    def quota_all(self, serial: str) -> dict[str, Any]:
        """Return the latest full quota snapshot the cloud holds for ``serial``.

        Keys are dotted module paths such as ``bms_bmsStatus.vol``; values
        are numbers, strings or lists, as the device reported them.
        """
        data = self._get(QUOTA_ALL_PATH, {"sn": serial})
        if not isinstance(data, dict):
            raise EcoflowApiError(f"quota: expected an object, got {type(data).__name__}")
        return data

    def _get(self, path: str, params: Mapping[str, str] | None = None) -> Any:
        if path not in READ_PATHS:
            raise ValueError(f"refusing non-read EcoFlow path {path!r}")
        query = canonical_query(params)
        nonce = str(100000 + secrets.randbelow(900000))
        timestamp = str(int(self._clock() * 1000))
        headers = {
            "accessKey": self._access_key,
            "nonce": nonce,
            "timestamp": timestamp,
            "sign": sign(self._secret_key, self._access_key, nonce, timestamp, query),
            "Accept": "application/json",
            "User-Agent": "battfeed-ecoflow",
        }
        url = f"https://{self.host}{path}"
        if params:
            # Values are signed raw but sent URL-encoded; serial numbers are
            # alphanumeric, so both forms agree for the parameters used here.
            url += "?" + urllib.parse.urlencode(sorted(params.items()))
        try:
            status, body = self._http_get(url, headers, self._timeout_s)
        except (OSError, http.client.HTTPException) as exc:
            raise EcoflowApiError(f"EcoFlow API unreachable ({self.host}): {exc}") from exc
        return _unwrap(path, status, body)


def _unwrap(path: str, status: int, body: bytes) -> Any:
    """Return the ``data`` member of a successful response, else raise."""
    try:
        payload = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    if not isinstance(payload, dict):
        raise EcoflowApiError(f"{path}: HTTP {status}, response is not a JSON object")
    raw_code = payload.get("code")
    code = None if raw_code is None else str(raw_code)
    message = str(payload.get("message") or "")
    if code == "0" or (code is None and message.lower() == "success"):
        return payload.get("data")
    text = f"{path}: EcoFlow error {code}: {message or 'no message'} (HTTP {status})"
    if code in AUTH_ERROR_CODES:
        raise EcoflowAuthError(
            text + " -- check the access/secret key and that host matches the account region",
            code=code,
        )
    raise EcoflowApiError(text, code=code)
