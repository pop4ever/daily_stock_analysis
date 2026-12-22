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


def run_event_probe(hours: int = 6, top: int = 5, max_ranks: int = 3,
                    min_cands: int = 8,
                    warn: Callable[[str], None] = print,
                    is_pushed: Optional[Callable[[dict], bool]] = None) -> Optional[dict]:
    """自动探测（盘中定时）：按排名依次裁决，**跳过已推送指纹**，命中新事件才映射打分。

    与 run_event_screen 的区别：后者取排名 1 的事件（手动触发用），这里会往后翻——
    排名 1 若已推过（同一事件在 6h 窗口内持续被看到），必须看到排名 2/3 的新事件，
    否则盘中监听到的新消息永远轮不上。映射打分（~60s）只对未推送过的事件做。
    """
    from .state import event_fingerprint

    news = fetch_news(hours, warn)
    if not news:
        warn("无可用新闻流，事件模式放弃")
        return None
    excludes: list = []
    for rank in range(1, max_ranks + 1):
        try:
            event = adjudicate(news, rank, excludes)
        except Exception as e:  # noqa: BLE001
            warn(f"事件裁决失败: {type(e).__name__}: {e}")
            return None
        fp = event_fingerprint(event)
        if is_pushed is not None and is_pushed(event):
            warn(f"候选#{rank} 已推送过 ({fp})，看下一个")
            excludes.append(event["event_summary"])
            continue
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
    warn(f"候选事件（前 {max_ranks} 个）均已推送过，无新事件")
    return None


def _news_link_line(n: dict) -> str:
    """新闻原文链接行：多源各给一条；接口无链接的源（财联社）给检索兜底并标明是搜索。"""
    from .discovery import search_url

    links = [l for l in (n.get("links") or []) if l.get("url")]
    if not links and n.get("url"):
        links = [{"source": (n.get("sources") or ["-"])[0], "url": n["url"]}]
    if links:
        return "🔗 原文：" + "｜".join(f"[{l['source']}]({l['url']})" for l in links)
    parts = []
    for s in (n.get("sources") or []):
        u = search_url(s, n.get("title", ""))
        if u:
            parts.append(f"[在{s}搜索原文]({u})")
    return ("🔗 " + "｜".join(parts)) if parts else ""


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
            link_line = _news_link_line(n)
            if link_line:
                lines.append(link_line)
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

    why = str(scr.get("why_these_stocks", "") or "").strip()
    if why:
        lines.append(f"## 🧲 为什么是这 {len(scr.get('picks', []) or [])} 只")
        lines.append("")
        lines.append(why)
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
        if p.get("rank_note"):
            lines.append(f"   - 排位：{p['rank_note']}")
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
                            "why_these_stocks": ctx["screen"].get("why_these_stocks", ""),
                            "boards": ctx["screen"].get("boards"),
                            "source": ctx["screen"].get("source"),
                            "picks": [{k: p.get(k) for k in
                                       ("code", "name", "score", "direction",
                                        "link_type", "logic", "boards")}
                                      for p in ctx["screen"].get("picks", [])]},
                           ensure_ascii=False, indent=1))
        f.write("\n```\n</details>\n")
    return path
