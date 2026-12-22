#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日同步通达信板块与成分股快照（TDX TQ Local, AM02 127.0.0.1:17709 → 本地 JSON）。

为什么是快照而不是运行时调用：管线运行时只读本地文件，AM02 休眠/重启/掉登录
不挡 18:00 的分析（计划 docs/event-driven-plan.md §8.3 的 L1 层）。

用法:
  python3 scripts/sync_tdx_concepts.py            # 同步 + 校验，失败退出码非 0
  python3 scripts/sync_tdx_concepts.py --check    # 只查快照新鲜度

链路: 本机 18709 --ssh隧道--> AM02 127.0.0.1:17709 (TdxW.exe 内嵌 JSON-RPC)
失败告警: ~/.config/tdx-concept-sync.json 里配了 feishu webhook 就推飞书(每天至多一条)。
依赖: 仅标准库 + ssh；/usr/bin/python3 可跑(launchd 不需要 venv)。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(REPO, "data", "concept_map.json")
CFG = os.path.expanduser("~/.config/tdx-concept-sync.json")
LOCAL_PORT = 18709
SSH_HOST = "win11"
CTL = "/tmp/tdx_concept_tunnel_ctl"
STALE_DAYS = 7
RPC_URL = f"http://127.0.0.1:{LOCAL_PORT}/"


def _log(msg: str):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------- 隧道 ----------
def tunnel_open() -> bool:
    """已有活隧道就复用；否则 ssh -M -S 起 master。返回 18709 是否可用。"""
    probe = ("curl -s --connect-timeout 3 -X POST http://127.0.0.1:%d/ "
             "-H 'Content-Type: application/json; charset=utf-8' "
             """-d '{"id":0,"method":"get_sector_list","params":{"list_type":0}}' """
             "| head -c 40") % LOCAL_PORT
    if subprocess.run(["bash", "-c", probe], capture_output=True, timeout=10).stdout.strip():
        return True
    _log("开隧道…")
    r = subprocess.run(
        ["ssh", "-M", "-S", CTL, "-f", "-N",
         "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=8",
         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
         f"-L{LOCAL_PORT}:127.0.0.1:17709", SSH_HOST],
        capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        _log(f"隧道失败: {r.stderr.strip()[:200]}")
        return False
    for _ in range(10):
        if subprocess.run(["bash", "-c", probe], capture_output=True, timeout=10).stdout.strip():
            return True
        time.sleep(0.5)
    return False


def tunnel_close():
    subprocess.run(["ssh", "-S", CTL, "-O", "exit", SSH_HOST],
                   capture_output=True, timeout=10)


# ---------- JSON-RPC ----------
def rpc(method: str, params: dict, timeout=20):
    body = json.dumps({"id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(
        RPC_URL, data=body, headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    res = d.get("result", {})
    if isinstance(res, dict) and str(res.get("ErrorId", "0")) != "0":
        raise RuntimeError(f"{method} ErrorId={res.get('ErrorId')}: {str(res.get('Msg'))[:120]}")
    return res.get("Value", res)


# ---------- 板块分类 ----------
def classify(code: str) -> str:
    try:
        n = int(code.split(".")[0])
    except ValueError:
        return "other"
    if n >= 881000:
        return "industry"
    if 880201 <= n <= 880399:
        return "region"
    if 880400 <= n <= 880999:
        return "concept"
    return "special"


# ---------- 飞书告警（每天至多一条，别打爆配额） ----------
def alert(msg: str):
    cfg = json.load(open(CFG)) if os.path.exists(CFG) else {}
    url, secret = cfg.get("feishu_webhook"), cfg.get("feishu_secret")
    if not url:
        _log(f"(无飞书配置，仅日志) {msg}")
        return
    ts = str(int(time.time()))
    sign = base64.b64encode(hmac.new(f"{ts}\n{secret}".encode(),
                                     digestmod=hashlib.sha256).digest()).decode()
    body = json.dumps({"timestamp": ts, "sign": sign, "msg_type": "text",
                       "content": {"text": f"【TDX板块同步】{msg}"}}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}), timeout=15)
    except Exception as e:
        _log(f"飞书告警也没发出去: {e}")


def sync() -> int:
    if not tunnel_open():
        alert("ssh 隧道起不来（AM02 离线或 sshd 挂了？），今日快照未更新")
        return 2
    owned_tunnel = True  # 本进程开的隧道，用完关掉；借用的也统一收线（下次同步重开）
    try:
        t0 = time.time()
        sectors = rpc("get_sector_list", {"list_type": 1})
        if not isinstance(sectors, list) or len(sectors) < 500:
            alert(f"板块列表异常：只拿到 {len(sectors) if isinstance(sectors, list) else type(sectors)} 个")
            return 2
        _log(f"板块 {len(sectors)} 个，开始逐板块取成分…")

        boards, n_stocks, failures = {}, 0, []
        for i, s in enumerate(sectors, 1):
            name, code = str(s.get("Name", "")).strip(), str(s.get("Code", "")).strip()
            if not name or not code:
                continue
            try:
                stocks = rpc("get_stock_list_in_sector",
                             {"block_code": code, "list_type": 1})
                rows = [{"code": str(x.get("Code", "")).strip(),
                         "name": str(x.get("Name", "")).strip()}
                        for x in (stocks or []) if x.get("Code")]
                boards[name] = {"code": code, "kind": classify(code), "stocks": rows}
                n_stocks += len(rows)
            except Exception as e:
                failures.append(f"{name}:{type(e).__name__}")
            if i % 100 == 0:
                _log(f"  {i}/{len(sectors)} …")
            time.sleep(0.05)

        out = {
            "fetched_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
            "n_boards": len(boards),
            "n_constituents": n_stocks,
            "failed_boards": failures[:10],
            "boards": boards,
        }
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        tmp = OUT + ".tmp"
        json.dump(out, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
        os.replace(tmp, OUT)

        # 验收门：细分科技板块覆盖（计划 S2）
        keys = ("半导体", "芯片", "存储", "算力", "光模块", "储能")
        hits = [b for b in boards if any(k in b for k in keys)]
        n_concept = sum(1 for v in boards.values() if v["kind"] == "concept")
        ok = len(boards) >= 500 and n_concept >= 400 and len(hits) >= 8
        _log(f"完成: {len(boards)} 板块 / {n_stocks} 成分 / 失败 {len(failures)} 个 / "
             f"细分科技板块 {len(hits)} 个 / {time.time()-t0:.0f}s → {'✅ 校验通过' if ok else '❌ 校验未过'}")
        if not ok:
            alert(f"快照写入但验收未过（板块 {len(boards)}，细分科技 {len(hits)}），请人工查")
            return 2
        return 0
    except Exception as e:
        alert(f"同步异常: {type(e).__name__} {str(e)[:150]}")
        _log(f"异常: {type(e).__name__}: {e}")
        return 2
    finally:
        if owned_tunnel:
            tunnel_close()


def check() -> int:
    if not os.path.exists(OUT):
        print("快照不存在")
        return 2
    d = json.load(open(OUT, encoding="utf-8"))
    ts = datetime.fromisoformat(d["fetched_at"])
    age = datetime.now(timezone(ts.utcoffset())) - ts
    stale = age > timedelta(days=STALE_DAYS)
    print(f"快照 {d['fetched_at']}（{age.days}天前）｜{d['n_boards']} 板块 / "
          f"{d['n_constituents']} 成分｜{'❌ 过期' if stale else '✅ 新鲜'}")
    return 2 if stale else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    sys.exit(check() if a.check else sync())
