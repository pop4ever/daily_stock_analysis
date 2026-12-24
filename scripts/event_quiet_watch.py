#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""观察队列看门狗：摘要文本 + 「全天只拦不放」判定（纯决策，不推送、不写库）。

接线：deploy/dsa-event-local.sh 每轮调用；
  08 点轮 → 若昨日有 quiet 行，打印一行摘要（脚本外用 alert_or_log P2 推）；
  任意轮 → 近 24h 拦截数 ≥ 阈值 且 放行数 == 0 → 打印告警行（P1）。
判定全部在这里，是为了能被单测钉住（判断写进 shell 就是测不到——本仓多次吃过）。
"""
import json
import os
import sys
from datetime import datetime, timedelta


def load_quiet(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # 半行（并发写坏）只丢该行，不炸决策
    return out


def digest(records, day):
    """day='YYYY-MM-DD' → 当日被挡摘要一行；无记录返回 ''。"""
    rows = [r for r in records if str(r.get("recorded_at", "")).startswith(day)]
    if not rows:
        return ""
    top = sorted(rows, key=lambda r: -len(r.get("cands") or []))[:3]
    tiers = {}
    for r in rows:
        tiers[r.get("impact_tier", "unknown")] = tiers.get(r.get("impact_tier", "unknown"), 0) + 1
    tstr = " ".join(f"{k}×{v}" for k, v in sorted(tiers.items()))
    return (f"DSA 观察队列 {day}: 被挡 {len(rows)} 条（{tstr}）；"
            "候选最多：" + "；".join(
                f"{r.get('event_summary','')[:24]}({len(r.get('cands') or [])}只)" for r in top))


def all_block_alert(records, now, pushed_24h, block_min=8):
    """近 24h 拦截 ≥ block_min 且放行 == 0 → 告警行（阈值或 rubric 坏了）。

    「0 放行」本身在小样本里不能断定出问题（可能真没大事），所以必须叠加
    "拦截数够多"——只拦 1 条就报警是噪音，连拦 8 条一次没放才值得看。
    """
    since = (now - timedelta(hours=24)).isoformat()
    blocked = [r for r in records if str(r.get("recorded_at", "")) >= since]
    if len(blocked) >= block_min and pushed_24h == 0:
        return (f"DSA 事件门近24h全拦：拦 {len(blocked)} 放 0 —— "
                "查 impact_tier 分布（rubric 过严或模型输出退化）；"
                "回退：env EVENT_GATE_OFF=1")
    return ""


if __name__ == "__main__":
    quiet = load_quiet(os.environ.get("DSA_QUIET_PATH") or os.path.expanduser(
        "~/dsa-data/event_quiet.jsonl"))
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    now = datetime.now()
    if mode == "digest":
        day = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        print(digest(quiet, day))
    elif mode == "allblock":
        pushed = int(os.environ.get("DSA_PUSHED_24H", "0") or 0)
        print(all_block_alert(quiet, now, pushed))
