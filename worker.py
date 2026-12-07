#!/usr/bin/env python3
"""Render Background Worker for v1.8.0 paper-position management.

Required env: APP_URL, PAPER_ENGINE_TOKEN. Optional: ENGINE_INTERVAL_SECONDS.
This worker calls only the authenticated paper engine endpoint; it never calls
Binance order endpoints and does not require Binance API credentials.
"""
import os
import time
from datetime import datetime, timezone
import requests

APP_URL = os.environ.get("APP_URL", "").rstrip("/")
TOKEN = os.environ.get("PAPER_ENGINE_TOKEN", "")
INTERVAL = max(20, int(os.environ.get("ENGINE_INTERVAL_SECONDS", "60")))


def log(message: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {message}", flush=True)


def main() -> None:
    if not APP_URL or not TOKEN:
        raise SystemExit("APP_URL 和 PAPER_ENGINE_TOKEN 必须在 Render Worker 环境变量中设置")
    url = APP_URL + "/paper/engine/run"
    log(f"paper worker started; interval={INTERVAL}s; endpoint={url}")
    while True:
        started = time.time()
        try:
            response = requests.post(url, headers={"X-Paper-Engine-Token": TOKEN}, timeout=45)
            response.raise_for_status()
            data = response.json()
            log(f"cycle ok={data.get('ok')} actions={data.get('actions', [])} source_ok={data.get('source_ok')}")
        except Exception as exc:
            log(f"cycle failed: {type(exc).__name__}: {exc}")
        elapsed = time.time() - started
        time.sleep(max(1, INTERVAL - elapsed))


if __name__ == "__main__":
    main()
