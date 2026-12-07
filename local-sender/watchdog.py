#!/usr/bin/env python3
"""看门狗：保证本地 Trend Workbench 一直跑、信号能推给 Render（v1.5.0）。

每轮（挂在每 1 分钟的定时任务里）只做两件事：
1. 查工作台 /health，挂了就重启（nohup node server.mjs --port 43127），
   工作台 90 秒没窗口就自动退出，靠这步把它拉起来；
2. 跑一轮 sender.py（信号推送器）。密钥只从环境变量
   SIGNAL_WEBHOOK_SECRET 读，脚本本身绝不写密钥、绝不打印密钥。
   没设密钥时 sender 会自己退出，本轮只记一条日志，不报错、不崩。

本脚本不下单、不改 Render、不碰密钥。退出码永远 0，适合挂定时任务。
日志写 /tmp/tw-watchdog.log。
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
WORKBENCH_DIR = HOME / "workspace" / "trend-workbench-v2.0.0" / "趋势判断工作台"
WORKBENCH_BASE = os.environ.get("TREND_WORKBENCH_URL", "http://127.0.0.1:43127")
SENDER_PATH = Path(__file__).resolve().parent / "sender.py"
LOG_PATH = Path("/tmp/tw-watchdog.log")


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def health_ok() -> bool:
    try:
        req = urllib.request.Request(
            f"{WORKBENCH_BASE}/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data.get("app") == "trend-workbench"
    except Exception as e:
        log(f"工作台 /health 不通（{e}）")
        return False


def restart_workbench() -> bool:
    log("工作台挂了，尝试重启")
    log_path = Path("/tmp/tw-watchdog-restart.log")
    try:
        with log_path.open("a", encoding="utf-8") as f:
            subprocess.Popen(
                ["nohup", "node", "server.mjs", "--port", "43127"],
                cwd=str(WORKBENCH_DIR), stdout=f, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True)
    except Exception as e:
        log(f"重启失败（{e}）")
        return False
    for _ in range(6):
        time.sleep(5)
        if health_ok():
            log("工作台已重启，/health 通了")
            return True
    log("工作台重启后 30 秒仍不通，下一轮再试")
    return False


def run_sender() -> None:
    if not os.environ.get("SIGNAL_WEBHOOK_SECRET"):
        log("未设置 SIGNAL_WEBHOOK_SECRET，sender 本轮不推送（只保活工作台）")
        return
    try:
        proc = subprocess.run(
            [sys.executable, str(SENDER_PATH)],
            capture_output=True, text=True, timeout=120)
        out = (proc.stdout or "") + (proc.stderr or "")
        for line in out.strip().splitlines():
            log(f"sender：{line}")
    except Exception as e:
        log(f"sender 运行失败（{e}）")


def main() -> int:
    if not health_ok():
        restart_workbench()
    else:
        log("工作台在跑")
    run_sender()
    return 0


if __name__ == "__main__":
    sys.exit(main())
