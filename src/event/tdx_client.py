"""通达信 TQ Local 的共用客户端：**只探测本地端口 + 发 JSON-RPC**。

隧道生命周期归 launchd `com.homelab.tdx-tunnel`（KeepAlive + ServerAlive，见
`deploy/tdx-tunnel.plist`）。本模块和它的三个消费端（`mapping`、`valuation`、
`scripts/sync_tdx_concepts.py`）都**不起、不杀、不关**隧道。

为什么必须单点（2026-12-23 架构评审实证的三条互杀路径）：

- 原先三个消费端各起各的 master：两个共用 `/tmp/tdx_concept_tunnel_ctl`，
  第三个用 `/tmp/event_tdx_ctl`，都绑同一个本地端口 18709。
- 无 `ServerAlive` 的 master 在上位机（AM02/win11）睡眠后变 TCP 半开僵尸，
  占着 18709 让下一次 `ssh -M` 直接失败——而每日板块同步脚本没有杀僵尸逻辑，
  于是**次日的同步整轮失败**，7 天后快照过期，事件模式跌到备源。
- 探测超时 ≠ 进程死亡。原先 `mapping` 把「curl 6s 没回」当僵尸判据去 `lsof | kill`，
  完全可能杀掉同步脚本**正在用的健康 master**，把它那一轮 RPC 全打断。
- 同步脚本 `finally` 无条件 `tunnel_close()`，会关掉别的消费端正在用的线。

本模块必须保持**零第三方依赖**（`/usr/bin/python3` 也要能跑），所以同步脚本用
`importlib` 按文件路径加载它，不走包导入（包链上会拉起 llm/storage 等重依赖）。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

LOCAL_PORT = int(os.environ.get("TDX_LOCAL_PORT", "18709"))
REMOTE_PORT = int(os.environ.get("TDX_REMOTE_PORT", "17709"))
SSH_HOST = os.environ.get("TDX_SSH_HOST", "win11")
URL = f"http://127.0.0.1:{LOCAL_PORT}/"
LABEL = "com.homelab.tdx-tunnel"
# 改单点之前的遗留 ControlPath：只用于安装脚本清理，运行期不再创建
LEGACY_CTLS = ("/tmp/tdx_concept_tunnel_ctl", "/tmp/event_tdx_ctl")


def hint() -> str:
    """给人与运维日志的统一说法：坏了去哪儿看，别在消费端里找。"""
    return (f"TQ Local({URL}) 不可用：查 launchd {LABEL}"
            f"（launchctl kickstart -k gui/$(id -u)/{LABEL}）与 {SSH_HOST} 上的通达信客户端是否在线")


def rpc(method: str, params: dict, timeout: float = 15):
    """发一次 JSON-RPC，返回 result.Value；任何失败返回 None（调用方自行降级）。

    不吞「形态」错误：连接失败与「回包没有 Value」分开打印，
    否则一个 curl/参数 bug 会被误读成「隧道挂了」（2026-12-22 就这么误判过一整晚）。
    """
    body = json.dumps({"id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(
        URL, data=body, headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"  [tdx_client] {method} 通道失败 {type(e).__name__}: {str(e)[:80]}")
        return None
    res = d.get("result") or {}
    if str(res.get("ErrorId", "0")) != "0":
        print(f"  [tdx_client] {method} ErrorId={res.get('ErrorId')}: "
              f"{str(res.get('Msg'))[:80]}")
        return None
    return res.get("Value")


def ok(timeout: float = 4.0) -> bool:
    """TQ 是否应答。用 get_sector_list 当探针：无副作用、便宜。"""
    return bool(rpc("get_sector_list", {"list_type": 0}, timeout=timeout))


WAIT_SEC = float(os.environ.get("TDX_WAIT_SEC", "8"))


def _wait_sec(explicit: Optional[float]) -> float:
    """`TDX_WAIT_SEC` 一旦设置就是**硬上限**，覆盖调用方显式传的值。

    否则测试里设了 0 也会被 `tunnel_open(seconds=20)` 顶掉——20 秒的"绿"不是快，
    是把等待真等完了（2026-12-23 写测试时就因此让单测跑了 28s）。
    """
    env = os.environ.get("TDX_WAIT_SEC", "").strip()
    if env:
        try:
            return float(env)
        except ValueError:
            pass
    return WAIT_SEC if explicit is None else float(explicit)


def wait_ready(seconds: Optional[float] = None,
               warn: Optional[Callable[[str], None]] = None,
               probe_timeout: float = 4.0) -> bool:
    """只**等**隧道可用（launchd 在维护它），等不到就返回 False 并给出修法。

    绝不在这里起隧道：三个消费端各自起 master 就是上一版所有互杀问题的根源。

    等待上限 `TDX_WAIT_SEC`（默认 8s）：测试与非关键路径要能快速降级。
    """
    deadline = time.time() + _wait_sec(seconds)
    while True:
        if ok(timeout=probe_timeout):
            return True
        if time.time() >= deadline:
            break
        time.sleep(0.5)
    if warn:
        warn(hint())
    return False
