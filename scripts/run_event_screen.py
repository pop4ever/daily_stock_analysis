#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""事件选股 CLI（src/event 包的前端；取代 scripts/spike_event_screen.py，后者留作 Phase 0 存档）。

用法（用 DSA 的 venv，akshare 钉 1.20.37）：
  ~/dsa-venv/bin/python scripts/run_event_screen.py --hours 6 --top 5
  ~/dsa-venv/bin/python scripts/run_event_screen.py --event-rank 2 --exclude "已选事件摘要"
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.event.discovery import adjudicate, fetch_news  # noqa: E402
from src.event.mapping import screen  # noqa: E402


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=6, help="电报流取最近几小时")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--event-rank", type=int, default=1)
    ap.add_argument("--exclude", default="", help="已选事件摘要，；分隔，裁决时避开")
    ap.add_argument("--min-cands", type=int, default=8, help="板块候选少于该数走 L3 兜底")
    args = ap.parse_args()

    t0 = time.time()
    print(f"事件选股 | {time.strftime('%F %T')} | 排名 {args.event_rank}")
    news = fetch_news(args.hours)
    excludes = [e.strip() for e in args.exclude.split("；") if e.strip()]
    event = adjudicate(news, args.event_rank, excludes)

    print(f"\n事件: {event['event_summary']}")
    print(f"类别={event.get('category')} 方向={event.get('direction')} "
          f"定价={event.get('priced_tier')} 可交易={event.get('tradeability')}")
    if event.get("why_beneficiary"):
        print(f"受益: {event['why_beneficiary']}")
    if event.get("why_victim"):
        print(f"受损: {event['why_victim']}")
    if event.get("protagonists"):
        print(f"新闻点名: {event['protagonists']}")

    res = screen(event, top=args.top, min_cands=args.min_cands)

    print(f"\n{'=' * 72}")
    print(f"候选池来源: {res['source']}｜板块: {res['boards'] or '（未命中）'}"
          f"｜粗筛后候选 {res['n_cands']} 只")
    print("-" * 72)
    for i, p in enumerate(res["picks"], 1):
        role = "🎯" if p.get("event_role") == "事件主体" else "  "
        print(f"{i}. {role} {p['code']} {p['name']:<10} 关联 {p.get('score')}  "
              f"{p.get('link_type')}  [{p.get('direction')}]")
        print(f"      路径: {p.get('logic')}")
        print(f"      板块: {'/'.join(p['boards'])} | 主营: {p.get('main_business', '')[:70]}")
    for p in res["prots_missing"]:
        print(f"⛔ 事件主体未进 Top：{p['code']} {p['name']}（人工复核）")
    print(f"{'=' * 72}\n总耗时 {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
