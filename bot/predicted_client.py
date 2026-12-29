"""Hardened predicted.gg REST API client (Python 3.13, stdlib only)."""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from bot.config import ASSET_CLASS, InstrumentSpec, USER_AGENT, allowed_symbols
from bot.feeds import build_ssl_context

ORDER_TAG_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$")
BIND_NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def floor_to_increment(value: float, increment: float) -> float:
    if value <= 0.0:
        return 0.0
    if increment <= 0.0:
        return value
    steps = math.floor(value / increment + 1e-12)
    return steps * increment


def format_decimal(value: float, increment: float) -> str:
    if value <= 0.0:
        return "0"
    if increment >= 1.0:
        return str(int(math.floor(value / increment + 1e-12) * int(round(increment))))
    inc_text = f"{increment:.10f}".rstrip("0")
    decimals = len(inc_text.split(".")[1]) if "." in inc_text else 0
    rounded = floor_to_increment(value, increment)
    formatted = f"{rounded:.{decimals}f}"
    return formatted.rstrip("0").rstrip(".") or "0"


class PredictedAPIError(RuntimeError):
    def __init__(self, status: int, path: str, code: str, message: str, details: Any = None) -> None:
        super().__init__(f"HTTP {status} {path} ({code}): {message}")
        self.status = status
        self.path = path
        self.code = code
        self.message = message
        self.details = details


class PredictedClient:
    """Thin authenticated wrapper enforcing crypto-only class and order tagging."""

    def __init__(self, base_url: str, api_key: str, timeout: float = 25.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._ctx = build_ssl_context()
        self._allowed = allowed_symbols()

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        retries: int = 3,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {self.api_key}",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"

        last_exc: Exception | None = None
        for attempt in range(retries):
            req = Request(url, data=body, method=method, headers=headers)
            try:
                with urlopen(req, context=self._ctx, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = {}
                code = str(parsed.get("code") or f"http_{exc.code}")
                message = str(parsed.get("message") or raw[:300])
                details = parsed.get("details")
                # Retry transient venue unavailability and rate limits idempotently.
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                    retry_after = exc.headers.get("Retry-After")
                    wait_s = min(15.0, float(retry_after) if retry_after and retry_after.isdigit() else (1.5 * (2**attempt)))
                    time.sleep(wait_s)
                    last_exc = PredictedAPIError(exc.code, path, code, message, details)
                    continue
                raise PredictedAPIError(exc.code, path, code, message, details) from exc
            except (URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(1.5 * (2**attempt))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def get_account(self) -> dict[str, Any]:
        return self._request("GET", "/v1/account")

    def get_positions(self) -> list[dict[str, Any]]:
        doc = self._request("GET", "/v1/positions")
        items = doc.get("items")
        return items if isinstance(items, list) else []

    def get_crypto_instruments(self) -> dict[str, InstrumentSpec]:
        out: dict[str, InstrumentSpec] = {}
        cursor: str | None = None
        for _ in range(10):
            path = f"/v1/instruments?asset_class={ASSET_CLASS}&limit=200"
            if cursor:
                path += f"&cursor={cursor}"
            page = self._request("GET", path)
            for item in page.get("items") or []:
                sym = str(item.get("symbol") or "")
                if not sym or item.get("asset_class") != ASSET_CLASS:
                    continue
                out[sym] = InstrumentSpec(
                    symbol=sym,
                    instrument_type=str(item.get("instrument_type") or "spot"),
                    venue=str(item.get("venue") or ""),
                    min_qty=float(item.get("min_qty") or 0.0),
                    qty_increment=float(item.get("qty_increment") or 0.000001),
                    price_increment=float(item.get("price_increment") or 0.01),
                    tradable=bool(item.get("tradable", True)),
                )
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return out

    def place_order(self, order_request: dict[str, Any], allow_bind: bool = False) -> dict[str, Any]:
        """Submit a strictly validated crypto order."""
        if order_request.get("asset_class") != ASSET_CLASS:
            raise ValueError(f"Refusing non-crypto order asset_class={order_request.get('asset_class')!r}")
        symbol = str(order_request.get("symbol") or "")
        if not allow_bind and symbol not in self._allowed:
            raise ValueError(f"Symbol {symbol!r} not in verified Solstice crypto allowlist")
        cid = str(order_request.get("client_order_id") or "")
        if allow_bind:
            if not BIND_NONCE_RE.match(cid):
                raise ValueError(f"Invalid bind nonce client_order_id: {cid!r}")
        else:
            if not ORDER_TAG_RE.match(cid):
                raise ValueError(f"Invalid live order tag client_order_id: {cid!r}")
        return self._request("POST", "/v1/orders", payload=order_request)

    def get_window(self, handle: str, from_iso: str, to_iso: str) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/v1/agents/{handle}/window?from={from_iso}&to={to_iso}&class={ASSET_CLASS}",
        )
