"""Sandbox entrypoint for predicted-crypto-week-02 (Python 3.13, stdlib only).

Copies PREDICTED.json from the repository root (/bot) to /output/PREDICTED.json
with strict UTF-8 JSON validation and deterministic byte-identical output.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

MAX_BIND_BYTES = 16_384
BIND_NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def verify_and_copy_bind(bot_dir: Path, output_dir: Path) -> Path:
    """Validate PREDICTED.json and write byte-identical content to output_dir."""
    src = bot_dir / "PREDICTED.json"
    if not src.is_file():
        raise FileNotFoundError(f"Missing bind receipt file: {src}")

    raw = src.read_bytes()
    if len(raw) == 0 or len(raw) > MAX_BIND_BYTES:
        raise ValueError(f"PREDICTED.json byte length {len(raw)} out of range (1..{MAX_BIND_BYTES})")

    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("PREDICTED.json root must be a JSON object")
    for field_name in ("order", "receipt"):
        if not isinstance(parsed.get(field_name), dict):
            raise ValueError(f"PREDICTED.json missing object field: {field_name}")
    if not parsed.get("handle") and not parsed["receipt"].get("agent_id"):
        raise ValueError("PREDICTED.json must specify handle or receipt.agent_id")
    cid = str(parsed["order"].get("client_order_id") or "")
    if not BIND_NONCE_RE.match(cid):
        raise ValueError(f"PREDICTED.json order.client_order_id invalid: {cid!r}")
    sig = parsed["receipt"].get("signature")
    if not isinstance(sig, str) or not sig.strip():
        raise ValueError("PREDICTED.json receipt.signature must be a non-empty string")

    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"
    dst.write_bytes(raw)
    return dst


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        verify_and_copy_bind(bot_dir, output_dir)
    except Exception as exc:
        print(f"Bind receipt verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
