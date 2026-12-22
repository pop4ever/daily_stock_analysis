"""已推送事件的去重状态（盘中自动探测用）。

盘中每小时跑一轮 `--event-screen --event-probe`，拉的是"最近 N 小时"的电报 →
没有去重就会把同一事件（如 18:35 发出的订单公告）在 10:00/11:00/... 每轮重复推送。

状态文件故意放在 runner 的 ``$HOME`` 下（默认 ``~/.dsa-event-state.json``，
可用 ``DSA_EVENT_STATE`` 覆盖），因为 actions/checkout clean 会把 workspace 里
untracked 的 ``data/`` 一并清掉，快照/状态都不跨 run 存活。
指纹 = 事件摘要归一化后的 sha1 前 12 位；TTL 7 天，过期自动清理。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Optional

TTL_SECONDS = 7 * 24 * 3600


def state_path() -> str:
    return os.environ.get("DSA_EVENT_STATE") or os.path.expanduser("~/.dsa-event-state.json")


def event_fingerprint(event: dict) -> str:
    """事件摘要归一化指纹（去标点/空白，跨轮稳定）。"""
    s = str((event or {}).get("event_summary", "") or "")
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", s)
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]


def load_pushed(path: Optional[str] = None) -> dict:
    p = path or state_path()
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def is_pushed(fp: str, path: Optional[str] = None, now: Optional[float] = None) -> bool:
    """该指纹是否在 TTL 内已推送过。"""
    pushed = load_pushed(path)
    ts = pushed.get(fp)
    if ts is None:
        return False
    try:
        return (now if now is not None else time.time()) - float(ts) < TTL_SECONDS
    except Exception:
        return False


def mark_pushed(fp: str, path: Optional[str] = None, now: Optional[float] = None) -> None:
    """记录已推送并顺手清理过期条目。"""
    p = path or state_path()
    t = now if now is not None else time.time()
    pushed = load_pushed(p)
    pushed[fp] = t
    pushed = {
        k: v for k, v in pushed.items()
        if isinstance(v, (int, float)) and t - float(v) < TTL_SECONDS
    }
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        tmp = f"{p}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(pushed, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except Exception:
        pass  # 状态写失败不能影响主流程（最坏情况：下次可能重复推一次）
