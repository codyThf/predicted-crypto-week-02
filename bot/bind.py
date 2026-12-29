"""Deterministic bind-by-receipt script for predicted-crypto-week-02 (stdlib only)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys

from bot.config import ASSET_CLASS, COMPETITION_SLUG, DEFAULT_API_URL, TIME_IN_FORCE
from bot.predicted_client import PredictedClient


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Return the 44-char bind nonce matching ^mf1:[a-z2-7]{40}$."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_URL
    api_key = os.environ.get("CT_API_KEY", "").strip()
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    agent_id = os.environ.get("PREDICTED_AGENT_ID", "").strip()
    handle = os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
    out_path = Path(os.environ.get("PREDICTED_OUT", "PREDICTED.json")).resolve()

    if not (api_key and account_id and agent_id and handle):
        print("Missing CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID, or PREDICTED_AGENT_HANDLE", file=sys.stderr)
        return 1

    nonce = compute_bind_nonce(COMPETITION_SLUG, account_id, agent_id)
    order_req = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": ASSET_CLASS,
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": TIME_IN_FORCE,
    }
    client = PredictedClient(base_url, api_key)
    accepted = client.place_order(order_req, allow_bind=True)
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("Unexpected bind response: expected {order, receipt}")

    payload = {"handle": handle, "order": order, "receipt": receipt}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Bound @{handle} ({nonce}, order_id={receipt.get('order_id')}) -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
