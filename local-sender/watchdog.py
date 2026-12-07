#!/usr/bin/env python3
"""本地工作台看门狗与信号推送调度器。

建议每分钟运行一次。工作台目录通过 TREND_WORKBENCH_DIR 配置，
不再写死某一台电脑的 /home/... 路径。Render 服务自身不依赖本脚本。
"""

import json
import os
import shlex
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
DEFAULT_DIRS = [
    HOME / "workspace" / "trend-workbench-v2.0.0" / "趋势判断工作台",
    HOME / "workspace" / "trend-workbench" / "趋势判断工作台",
    HOME / "trend-workbench" / "趋势判断工作台",
]
WORKBENCH_DIR = Path(os.environ.get("TREND_WORKBENCH_DIR", "")).expanduser() if os.environ.get("TREND_WORKBENCH_DIR") else next(
    (p for p in DEFAULT_DIRS if (p / "server.mjs").exists()), DEFAULT_DIRS[0]
)
WORKBENCH_BASE = os.environ.get("TREND_WORKBENCH_URL", "http://127.0.0.1:43127").rstrip("/")
START_COMMAND = os.environ.get("TREND_WORKBENCH_START_COMMAND", "node server.mjs --port 43127")
SENDER_PATH = Path(__file__).resolve().parent / "sender.py"
LOG_PATH = Path(os.environ.get("TW_WATCHDOG_LOG", "/tmp/tw-watchdog.log"))


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def health_ok() -> bool:
    try:
        req = urllib.request.Request(f"{WORKBENCH_BASE}/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        # 兼容不同版本工作台的健康响应字段。
        return (data.get("app") == "trend-workbench" or
                data.get("service") == "trend-workbench" or
                data.get("status") == "ok")
    except Exception as e:
        log(f"工作台 /health 不通（{type(e).__name__}: {e}）")
        return False


def restart_workbench() -> bool:
    server_file = WORKBENCH_DIR / "server.mjs"
    if not server_file.exists():
        log(f"找不到工作台启动文件：{server_file}。请设置 TREND_WORKBENCH_DIR；不会盲目启动")
        return False
    log(f"工作台未就绪，尝试启动：{WORKBENCH_DIR}")
    restart_log = Path(os.environ.get("TW_WORKBENCH_LOG", "/tmp/tw-workbench.log"))
    try:
        restart_log.parent.mkdir(parents=True, exist_ok=True)
        with restart_log.open("a", encoding="utf-8") as f:
            subprocess.Popen(
                shlex.split(START_COMMAND), cwd=str(WORKBENCH_DIR),
                stdout=f, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )
    except Exception as e:
        log(f"启动工作台失败（{type(e).__name__}: {e}）")
        return False
    for _ in range(8):
        time.sleep(5)
        if health_ok():
            log("工作台启动成功，/health 已恢复")
            hold_session()
            return True
    log("启动后 40 秒仍未就绪；本轮不推信号，下轮继续检查")
    return False


def run_sender() -> None:
    helper = (Path(__file__).resolve().parent.parent.parent
              / "custom-connectors" / "custom.gongzuo" / "bin" / "gongzuo.py")
    if not helper.exists():
        log("custom.gongzuo 连接器未建：仅检查工作台，不发送信号")
        return
    if not health_ok():
        log("工作台尚未就绪，本轮跳过信号采集")
        return
    try:
        proc = subprocess.run(
            [sys.executable, str(SENDER_PATH)], capture_output=True,
            text=True, timeout=180, check=False,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        for line in output.strip().splitlines():
            log(f"sender：{line}")
        if proc.returncode != 0:
            log(f"sender 异常退出，exit={proc.returncode}")
    except subprocess.TimeoutExpired:
        log("sender 超过 180 秒仍未完成；终止本轮，避免无限挂起")
    except Exception as e:
        log(f"sender 运行失败（{type(e).__name__}: {e}）")


def main() -> int:
    if not health_ok():
        if not restart_workbench():
            return 0
    else:
        log("工作台运行正常")
    run_sender()
    return 0


def hold_session() -> None:
    """工作台 90 秒没窗口就自动退出，所以重启后要挂一个 session 占住，
    否则它很快又会自己退出，下一轮又得重启。用 curl 长连接挂 3600 秒，
    到期后下一轮看门狗发现工作台掉了会再重启并重新占住。"""
    session_log = Path(os.environ.get("TW_SESSION_LOG", "/tmp/tw-session.log"))
    try:
        session_log.parent.mkdir(parents=True, exist_ok=True)
        with session_log.open("a", encoding="utf-8") as f:
            subprocess.Popen(
                ["curl", "-s", "-N", "--max-time", "3600",
                 f"{WORKBENCH_BASE}/session"],
                stdout=f, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )
        log("已挂 session 占住工作台（3600 秒）")
    except Exception as e:
        log(f"挂 session 失败（{type(e).__name__}: {e}），工作台可能 90 秒后退出，下轮再拉起")


if __name__ == "__main__":
    sys.exit(main())
