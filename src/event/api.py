# -*- coding: utf-8 -*-
"""事件选股对外 API：main.py 的 Phase 3 胶水只调这里。

run_event_screen(hours, top) → {"event": ..., "screen": ...}；
event_context_markdown(ctx) → 报告/推送用的「事件驱动」块（纯函数，可单测）。
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Callable, Optional

from .discovery import adjudicate, fetch_news
from .mapping import screen as mapping_screen


def run_event_screen(hours: int = 6, top: int = 5, rank: int = 1,
                     excludes: Optional[list] = None,
                     min_cands: int = 8,
                     warn: Callable[[str], None] = print) -> Optional[dict]:
    """跑完段1+段2。返回 {"event", "screen"}；无事件/失败返回 None（warn 已说明）。"""
    news = fetch_news(hours, warn)
    if not news:
        warn("无可用新闻流，事件模式放弃")
        return None
    try:
        event = adjudicate(news, rank, excludes)
    except Exception as e:  # noqa: BLE001 - 事件模式不得带崩常规流程，warn 后放弃
        warn(f"事件裁决失败: {type(e).__name__}: {e}")
        return None
    try:
        res = mapping_screen(event, top=top, min_cands=min_cands, warn=warn)
    except Exception as e:  # noqa: BLE001
        raw = str(getattr(e, "raw", "") or "")[:400]
        warn(f"事件映射失败: {type(e).__name__}: {e}"
             + (f" | raw: {raw}" if raw else ""))
        return None
    if not res.get("picks"):
        warn("事件选股结果为空，放弃事件模式")
        return None
    return {"event": event, "screen": res}


def event_context_markdown(ctx: dict) -> str:
    """「事件驱动」报告块（推送头部 / artifact 存档共用）。

    版式（2026-12-22 按用户要求定稿）：新闻原文 → 新闻分析 → 事件标的。
    新闻必须带来源与时间，放在所有股票内容之前。
    """
    ev, scr = ctx["event"], ctx["screen"]
    lines = ["# 🎯 事件驱动选股", ""]

    news_items = ev.get("news_items") or []
    if news_items:
        lines.append("## 📰 事件新闻")
        lines.append("")
        for n in news_items:
            src = "/".join(n.get("sources", []) or ["未知来源"])
            tm = str(n.get("time", "") or "")
            tm_short = tm[5:16] if len(tm) >= 16 else tm  # MM-DD HH:MM
            lines.append(f"**【{src}｜{tm_short}】{n.get('title', '')}**")
            content = str(n.get("content", "") or "").strip()
            if content and content != n.get("title"):
                lines.append(f"> {content}")
            lines.append("")
    else:
        lines.append("## 📰 事件新闻")
        lines.append("")
        lines.append(f"**{ev.get('event_summary', '')}**（裁决未回传原文行，仅摘要）")
        lines.append("")

    lines.append("## 🧭 新闻分析")
    lines.append("")
    if ev.get("event_summary"):
        lines.append(f"**事件**：{ev['event_summary']}")
        lines.append("")
    meta = []
    for k, label in (("category", "类别"), ("direction", "方向"),
                     ("priced_tier", "定价程度"), ("tradeability", "可交易性")):
        if ev.get(k) not in ("", None):
            meta.append(f"{label}:{ev.get(k)}")
    lines.append("**" + "｜".join(meta) + "**")
    if ev.get("why_beneficiary"):
        lines.append(f"- **受益逻辑**：{ev['why_beneficiary']}")
    if ev.get("why_victim"):
        lines.append(f"- **受损逻辑**：{ev['why_victim']}")
    if ev.get("why"):
        lines.append(f"- **裁决理由**：{ev['why']}")
    if scr.get("boards"):
        lines.append(f"- **命中板块**：{'、'.join(scr['boards'])}"
                     f"（来源：{scr.get('source', '')}，候选池 {scr.get('n_cands', '?')} 只）")
    lines.append("")

    lines.append("## 🎯 事件标的（按事件关联度排序；技术面/基本面见下方个股报告）")
    lines.append("")
    for i, p in enumerate(scr.get("picks", []), 1):
        tag = "🎯事件主体 " if p.get("event_role") == "事件主体" else ""
        lines.append(f"{i}. {tag}**{p.get('name', '')}（{p.get('code', '')}）**"
                     f" 关联 {p.get('score', '?')}｜{p.get('link_type', '')}"
                     f"｜{p.get('direction', '')}")
        if p.get("logic"):
            lines.append(f"   - {p['logic']}")
    for p in scr.get("prots_missing", []):
        lines.append(f"⚠️ 事件主体 {p.get('name')}（{p.get('code')}）未进 Top，见个股报告复核")
    return "\n".join(lines)


def save_event_context(ctx: dict, reports_dir: str) -> str:
    """事件上下文落 reports/（随 workflow artifact 上传），返回路径。"""
    os.makedirs(reports_dir, exist_ok=True)
    path = os.path.join(reports_dir,
                        f"event_context_{datetime.now():%Y%m%d}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(event_context_markdown(ctx))
        f.write("\n\n---\n\n<details><summary>原始 JSON</summary>\n\n```json\n")
        import json
        f.write(json.dumps({"event": ctx["event"],
                            "news_items": ctx["event"].get("news_items", []),
                            "boards": ctx["screen"].get("boards"),
                            "source": ctx["screen"].get("source"),
                            "picks": [{k: p.get(k) for k in
                                       ("code", "name", "score", "direction",
                                        "link_type", "logic", "boards")}
                                      for p in ctx["screen"].get("picks", [])]},
                           ensure_ascii=False, indent=1))
        f.write("\n```\n</details>\n")
    return path
