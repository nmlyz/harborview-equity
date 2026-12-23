"""Sandbox entrypoint: validate PREDICTED.json and copy it to the output dir.

Runs offline with no secrets. The live strategy is bot.py, which runs on
the operator's own infrastructure against the predicted.gg paper API.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    try:
        doc = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"PREDICTED.json unreadable: {exc}", file=sys.stderr)
        return 1
    order = doc.get("order") or {}
    receipt = doc.get("receipt") or {}
    nonce = order.get("client_order_id", "")
    if not doc.get("handle") or not nonce.startswith("mf1:") or len(nonce) != 44:
        print("PREDICTED.json missing handle or bind nonce", file=sys.stderr)
        return 1
    if receipt.get("client_order_id") != nonce or not receipt.get("signature"):
        print("PREDICTED.json receipt does not match the bind order", file=sys.stderr)
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, output_dir / "PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
