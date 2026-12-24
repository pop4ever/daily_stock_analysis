# -*- coding: utf-8 -*-
"""事件选股对外 API：main.py 的 Phase 3 胶水只调这里。

run_event_screen(hours, top) → {"event": ..., "screen": ...}；
event_context_markdown(ctx) → 报告/推送用的「事件驱动」块（纯函数，可单测）。
"""
from __future__ import annotations

import traceback
import os
from datetime import datetime
from typing import Callable, Optional

from .discovery import adjudicate, fetch_news
from .mapping import screen as mapping_screen, UNSTABLE_SPREAD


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
        raw = (str(getattr(e, "raw", "") or "")[:400]
                 + "\n" + traceback.format_exc()[-1500:])
        warn(f"事件映射失败: {type(e).__name__}: {e}"
             + (f" | raw: {raw}" if raw else ""))
        return None
    if res.get("gate") == "quiet":
        _record_quiet(event, res, warn)
        return {"gate": "quiet", "event": event, "screen": res}
    return _finish_event(event, res, warn)


def _quiet_path() -> str:
    """观察队列文件与台账同目录（EVENT_TELEMETRY_PATH 的 dirname）。"""
    import os
    base = os.environ.get("EVENT_TELEMETRY_PATH") or os.path.expanduser(
        "~/dsa-data/event_picks.jsonl")
    return os.path.join(os.path.dirname(base), "event_quiet.jsonl")


def _record_quiet(event: dict, res: dict, warn=print) -> None:
    """被挡事件全量落观察队列。必须带 code+px 锚，否则后验校准的 blocked 臂是空的。"""
    import json as _json
    from datetime import datetime
    rec = {"recorded_at": datetime.now().isoformat(timespec="seconds"),
           "event_summary": event.get("event_summary", ""),
           "impact_tier": event.get("impact_tier", "") or "unknown",
           "is_sudden": bool(event.get("is_sudden")),
           "gate_why": event.get("gate_why", ""), "gate_decision": res.get("gate_why", ""),
           "signals": res.get("signals") or {},
           "buy_side": str(event.get("buy_side", ""))[:200],
           "cands": res.get("quiet_cands") or []}
    try:
        with open(_quiet_path(), "a", encoding="utf-8") as f:
            f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:
        warn(f"观察队列写入失败（不影响本轮）: {exc}")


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
            raw = (str(getattr(e, "raw", "") or "")[:400]
                 + "\n" + traceback.format_exc()[-1500:])
            warn(f"事件映射失败: {type(e).__name__}: {e}"
                 + (f" | raw: {raw}" if raw else ""))
            return None
        if res.get("gate") == "quiet":
            # 被门挡下：落观察队列（含候选+价格锚），继续看下一个排名——
            # 不是"整轮放弃"，更不是"推一张精简卡"（用户痛点就是打断次数）。
            _record_quiet(event, res, warn)
            excludes.append(event.get("event_summary", ""))
            continue
        # 第五层：措辞换了、关键词也可能换了，但入选的是同一批票（实测 4/5 相同）→
        # 不重复推，翻下一个排名
        from .state import codes_repeat
        _codes = [p.get("code") for p in (res.get("picks") or []) if p.get("code")]
        _rep = codes_repeat(_codes)
        if _rep:
            warn(f"候选#{rank} 与已推送 {_rep} 入选重合 ≥2（同题材重复），看下一个")
            excludes.append(event.get("event_summary", ""))
            continue
        ctx = _finish_event(event, res, warn)
        if ctx is not None:
            return ctx
        # 这个排名映射完啥可推的都没有 → 排除它、往后翻排名，而不是像以前那样整轮放弃
        excludes.append(event.get("event_summary", ""))
    warn(f"候选事件（前 {max_ranks} 个）均已推送过，无新事件")
    return None


CIRCLED = list("①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮")


def _finish_event(event: dict, res: dict, warn) -> Optional[dict]:
    """收尾：picks 空**不等于**无事可说。

    2026-12-23 的 Bug#1（云端评审 REFUTED 的那条，我自己也没验可达性）：
    这里原来一句 `if not picks: return None`，于是 G5 的「无可买方向 + 避开清单」
    端到端**根本走不到**，避开清单连台账都没进（return 在 _record_picks 之前）。
    """
    picks, avoid = res.get("picks") or [], res.get("avoid") or []
    # 模型明确判定没有可买一侧 → 哪怕一个标的都没抓到，也要把这张卡推出去，
    # 否则会退化成"整轮静默放弃"，用户完全看不出这套系统今天判了个"没法买"。
    # 只在显式 none 时短路；字段缺失（老模型/截断）当未知，不影响正常轮。
    none_side = str(event.get("buy_side", "")).strip().lower() in ("none", "no", "无", "没有")
    if (not picks and not avoid) and not none_side:
        warn("事件选股结果为空，放弃事件模式")
        return None
    if not picks:
        warn(f"本轮无可买方向：{len(avoid)} 只全是受损方（A 股个股做空不可执行），"
             f"推避开清单而不是买入清单")
    from .telemetry import record as _record_picks
    _record_picks(event, res, warn=warn)
    return {"event": event, "screen": res}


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


def _smp_render(p, ev_txt, raw, comp, lines):
    """受益分采样明细：中位数 + 原始多次 + 极差 + 覆盖率，缺项就不写该段。"""
    n_s, n_r = p.get("n_samples"), p.get("n_runs")
    partial = n_s is not None and n_r and n_s < n_r
    cover = (f"（{n_s}/{n_r} 次采样出现，本次 " if partial else f"（{n_s} 次 ")
    smp = (f"受益分中位 {round(float(p.get('benefit_median', 0) or 0), 1)}"
           f"{cover}{raw}"
           f"，极差 {p.get('benefit_spread', 0)}"
           f"{'，⚠️位次不稳' if comp.get('unstable') else ''}）")
    lines.append(f"   - {ev_txt}｜{smp}")


def _yi(v):
    """亿元金额：过万亿改「万亿」，其余按量级收敛小数位。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x >= 10000:
        return f"{x / 10000:.2f}万亿"
    return f"{x:.0f}亿" if x >= 100 else f"{x:.1f}亿"


def _val_line(p: dict) -> str:
    v = p.get("val") or {}
    if p.get("val_missing") or not v:
        return "⚠️ 估值不可用（TQ Local 与腾讯均未取到），本只未过市值门槛判定"

    def n(key, unit=""):
        x = v.get(key)
        if not isinstance(x, (int, float)):
            return None
        if key.startswith("pe") and x <= 0:
            return "PE不适用(亏损)" if key == "pe_ttm" else None
        if key == "dy_ratio" and x == 0:
            return "无分红"
        return f"{x:g}{unit}"

    parts = [x for x in (n("pe_ttm", "(TTM)"), n("pe_dyn", "(动)"), n("pb", "PB"),
                         n("dy_ratio", "%股息"), _yi(v.get("mcap_yi")) and
                         f"总市值 {_yi(v.get('mcap_yi'))}",
                         _yi(v.get("float_mcap_yi")) and
                         f"流通 {_yi(v.get('float_mcap_yi'))}") if x]
    # 来源只列**这一行真显示了的字段**的源：px（现价，只显示在台账里）来自腾讯时，
    # 整只标 "TQ Local+腾讯" 会让读者以为 PE/市值也是双源核对过的
    shown = ("pe_ttm", "pe_dyn", "pb", "dy_ratio", "mcap_yi", "float_mcap_yi")
    prov = v.get("prov") or {}
    srcs, asofs = [], []
    for k in shown:
        pr = prov.get(k) or {}
        if pr.get("src") and pr["src"] not in srcs:
            srcs.append(pr["src"])
        if pr.get("asof") and pr["asof"] not in asofs:
            asofs.append(pr["asof"])
    src_label = "+".join(sorted(srcs)) if srcs else (v.get("src") or "?")   # 排序保证同一份数不同字段顺序下标注一致
    if not asofs and v.get("asof"):
        asofs = [str(v["asof"])]      # 老记录/无 prov 时退回记录级数据日期，别把日期弄丢
    if asofs:
        fmt = "、".join(f"{a[:4]}-{a[4:6]}-{a[6:8]}" if len(a) >= 8 else a for a in asofs)
        src_label += f"，{fmt}"
    tail = f"（{src_label}）"
    return "估值：" + "｜".join(parts) + tail


DIR_LABEL = {"利好": "✅利好", "利空": "⛔利空", "中性": "⚪中性", "多空分化": "⚠️方向分歧"}
# 位次不稳的阈值**必须与打分层同一个常量**（`mapping.UNSTABLE_SPREAD`）。
# 我第一版在卡片里自带 15.0，而打分层是 10 → 同一只票"详讲说稳、一眼版说要人工"。
# 同一个概念两份口径 = 必然分叉，这里直接引用，不再定义第二个数。


def direction_label(p: dict) -> str:
    """方向标签。取不到方向时**不猜"中性"**——那是把"没判出来"伪装成"判过、是中性的"。"""
    d = str(p.get("direction", "") or "").strip()
    return DIR_LABEL.get(d, "❓方向未判")


def human_review(p: dict) -> str:
    """要不要人来看一眼。返回 "" = 不需要；否则返回短理由（同时进卡片与日志）。

    规则放在模块层而不是渲染循环里，是为了能被直接测（判断埋在 f-string 里就测不到）。
    每条都是"机器的把握不够"，不是"这只好不好"：
    """
    rc = str(p.get("dir_recheck", "") or "").strip()
    d = str(p.get("direction", "") or "").strip()
    if rc and rc != "unknown" and d and rc != d:
        return "👤方向复核不一致"          # 复核是独立一次判断，不一致就必须有人裁决
    if d not in DIR_LABEL:
        # 方向本身没判出来 → 这才是根因。放在"未复核"之前：否则报的是"没复核"，
        # 而真正的问题是"根本没判出方向"（优先级排错过一次，测试抓出来的）
        return "👤方向缺失"
    if rc == "unknown":
        return "👤方向未复核"              # 没复核 ≠ 复核通过
    if d == "多空分化":
        return "👤事件多空分歧"
    comp = p.get("comp") or {}
    if comp.get("no_evidence"):
        return "👤主营未验真"
    if int(p.get("n_samples") or 1) < 2:
        return "👤单次采样"
    if float(p.get("benefit_spread") or 0) > UNSTABLE_SPREAD:
        return "👤位次不稳"
    return ""


def event_context_markdown(ctx: dict) -> str:
    """「事件驱动」报告块（推送头部 / artifact 存档共用）。

    版式（2026-12-23 二次调整）：**一眼版名单**（开门见山）→ 新闻原文 → 新闻分析 →
    逐只详讲（每只一个四级标题）。
    2026-12-22 曾定稿「新闻放在所有股票内容之前」；2026-12-23 用户要求 5 只一开卡就显眼，
    所以提到最前的是**名单本身**（一行一只，不含详讲），新闻原文仍紧随其后、
    在所有**讲解**之前——两条要求不冲突，别把这段注释删掉。
    """
    ev, scr = ctx["event"], ctx["screen"]
    lines = ["# 🎯 事件驱动选股", ""]

    # 一眼版：先说买了谁。卡很长（新闻原文在最前），不置顶就得翻到底才看见代码。
    top_picks = scr.get("picks") or []
    picks_now = top_picks
    if top_picks:
        lines.append("## 🎯 本轮标的（一眼版）")
        lines.append("")
        for i, p in enumerate(top_picks, 1):
            comp = p.get("comp") or {}
            score = round(comp.get("total", p.get("score", 0)) or 0)
            role = "　🎯事件主体" if p.get("event_role") == "事件主体" else ""
            need = human_review(p)
            need_txt = f"　{need}" if need else ""
            # 顺序按用户 2026-12-24 要求：**方向**（能不能买）→ 要不要人工 → 关联度放最后
            # （关联度是排序依据，不是结论；一开卡先看的是"这只现在是利好还是利空"）
            lines.append(f"- **{CIRCLED[i - 1] if i <= len(CIRCLED) else i} "
                         f"{p.get('name', '')} {p.get('code', '')}"
                         f"　{direction_label(p)}{need_txt}　关联 {score}{role}**")
        lines.append("")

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

    dd = scr.get("deep_dive") or {}
    tags = dd.get("tags") or {}
    n_picks = len(scr.get("picks", []) or [])

    why = str(scr.get("why_these_stocks", "") or "").strip()
    if why or dd.get("money_flow"):
        lines.append(f"## 🧲 为什么是这 {n_picks} 只")
        lines.append("")
        if dd.get("money_flow"):
            lines.append(f"**💰 钱先到哪个环节**：{dd['money_flow']}")
            lines.append("")
        if why:
            lines.append(why)
            lines.append("")

    avoid = scr.get("avoid") or []
    if not picks_now:
        # 事件只有受损侧：A 股个股做空不可执行，没有可买方向就明说，绝不拿利空名单凑 5 只
        lines.append("## ⚠️ 本轮无可买方向（事件只有受损侧）")
        lines.append("")
        lines.append("> 只做多框架下，受损方**不是买入建议**；下面只是别买它、"
                     "以及撞到你自选股时要留意的风险提示。")
        lines.append("")
    else:
        lines.append("## 🎯 事件标的（按事件关联分排序；技术面/基本面见下方个股报告）")
        lines.append("")
    picks_now = avoid
    for i, p in enumerate(scr.get("picks", []), 1):
        comp = p.get("comp") or {}
        parts = comp.get("parts") or {}
        tag = "🎯事件主体 " if p.get("event_role") == "事件主体" else ""
        tg = tags.get(str(p.get("code", ""))) or {}
        chain = f"｜{tg['chain']}" if tg.get("chain") else ""
        role = f"·{tg['stage_role']}" if tg.get("stage_role") else ""
        # 详讲里每只都要"跳得出来"：四级标题 + 前后留白（原来的 `1. **名**` 夹在
        # 长段落之间，滚两屏就找不到这只从哪开始）
        if lines and lines[-1] != "":
            lines.append("")
        mark = CIRCLED[i - 1] if i <= len(CIRCLED) else str(i)
        lines.append(f"#### {mark} {p.get('name', '')}（{p.get('code', '')}）"
                     f"｜关联 {round(comp.get('total', p.get('score', 0)) or 0)} {tag}".rstrip())
        lines.append("")
        lines.append(f"- 路径：{p.get('link_type', '')}｜{p.get('direction', '')}{chain}{role}"
                     .rstrip("｜"))
        # 方向可复核：事件级方向与这只票方向相反 = 它是「利空事件里的受益方」，
        # 这类最值钱但必须说明白，别让读者以为标签打架没人管
        _ev_dir, _p_dir = str(ev.get("direction", "") or ""), str(p.get("direction", "") or "")
        if _ev_dir == "利空" and _p_dir == "利好":
            lines.append("   - ⚠️ 方向与事件相反：事件整体利空，这只是受益方（别当利空股）")
        elif _p_dir and _ev_dir and "多空分化" not in (_p_dir, _ev_dir) and _p_dir != _ev_dir:
            lines.append(f"   - ⚠️ 方向分歧：事件判 {_ev_dir}，这只判 {_p_dir}")
        _rc = str(p.get("dir_recheck", "") or "")
        if _rc and _rc != "unknown" and _p_dir and _rc != _p_dir:
            lines.append(f"   - 🔴 **方向复核不一致**：打分判 {_p_dir}，独立复核判 {_rc}"
                         f"｜{p.get('dir_recheck_why', '')}"
                         "\n     （方向决定它进不进买入清单，这条分歧请人工看一眼）")
        elif _rc == "unknown" and _p_dir:
            lines.append("   - ℹ️ 方向复核未取到（**不是**「复核通过」）")
        if parts:
            def _num(v):
                f = float(v)
                return str(int(f)) if abs(f - int(f)) < 1e-9 else f"{f:g}"
            lines.append("   - 构成：" + " + ".join(f"{k} {_num(v)}" for k, v in parts.items()))
        ev = p.get("anchor_verified") or {}
        raw = "/".join(str(x) for x in (p.get("benefit_raw") or []))
        ev_txt = (f'证据："{ev.get("anchor")}" 逐字命中{ev.get("core_tier", "主营")}'
                  if ev.get("verified") else "⚠️ 无主营证据（模型摘录的词未在主营原文中找到）")
        if p.get("n_samples") is None and p.get("benefit_median") is None:
            lines.append("   - ⚠️ 本轮未见该只的采样明细（打分未返回或不完整）")
        else:
            _smp_render(p, ev_txt, raw, comp, lines)
        detail = []
        if p.get("logic"):
            detail.append(f"传导：{p['logic']}")
        cw = str(tg.get("chain_why", "") or "")
        if cw and cw not in (str(p.get("logic", "")), str(ev.get("anchor", ""))) \
                and ev.get("anchor", "") not in cw:
            detail.append(f"卡位：{cw}")
        if p.get("rank_note"):
            detail.append(f"排位：{p['rank_note']}")
        if detail:
            lines.append("   - " + "｜".join(detail))
        lines.append("   - " + _val_line(p))
    # 同一只股票只出一行：主角被门槛剔掉时，"门槛剔除"与"事件主体"两条合并成一条
    prot_codes = {p.get("code") for p in scr.get("protagonists", []) or []}
    for d in scr.get("dropped_valuation", []) or []:
        tag = "🎯事件主体 " if d.get("code") in prot_codes else ""
        why = d.get("dropped_reason") or d.get("reason") or "估值/市值不达标"
        lines.append(f"⚠️ 门槛剔除 {tag}{d.get('name')}（{d.get('code')}）：{why}，不做个股分析")
    for p in scr.get("prots_dropped", []) or []:
        if p.get("code") in {d.get("code") for d in scr.get("dropped_valuation", []) or []}:
            continue      # 上面那行已经带过「🎯事件主体」了
        lines.append(f"⚠️ 事件主体 {p.get('name')}（{p.get('code')}）被门槛剔除，不做个股分析")
    # 原先写「见个股报告复核」是假话：stock_codes 只取 picks，落选主角根本没有报告
    for p in scr.get("prots_missing", []) or []:
        lines.append(f"⚠️ 事件主体 {p.get('name')}（{p.get('code')}）未进 Top-{len(scr.get('picks') or [])}，本轮不做个股分析")
    if scr.get("budget_exceeded"):
        lines.append(f"⏱ 本轮超出时长预算（卡在「{scr['budget_exceeded']}」），"
                     f"其后的增强步骤（多轮粗筛/额外采样/深挖/估值门槛）被跳过——"
                     f"结果是**偏保守**的，不是「没有事件」")
    if scr.get("gate_shortfall"):
        lines.append(f"⚠️ 门槛剔得太多：本轮只凑到 {len(scr.get('picks') or [])} 只，"
                     f"缺 {scr['gate_shortfall']} 只（候补深度 EVENT_GATE_EXTRA 不够）")
    if scr.get("valuation_error"):
        lines.append(f"⚠️ 本轮估值/市值门槛不可用（{scr['valuation_error']}），"
                     f"标的未按市值筛选")

    if dd.get("falsify"):
        lines.append("")
        lines.append("## 🚩 什么会让我们错")
        lines.append("")
        for f in dd["falsify"]:
            lines.append(f"- {f}")

    lines.append("")
    if avoid:
        lines.append("")
        lines.append("## ⛔ 同事件受损（避开清单，**不是买入建议**）")
        lines.append("")
        lines.append("> A 股个股做空现实不可执行（转融券暂停、融券券源枯竭），这里只是别买；"
                     "撞上你的自选股就当风险提示。")
        lines.append("")
        for a in avoid[:6]:
            comp = a.get("comp") or {}
            lines.append(f"- **{a.get('name', '')} {a.get('code', '')}**"
                         f"｜{a.get('link_type', '')}｜暴露分 "
                         f"{round(comp.get('total', a.get('score', 0)) or 0)}")
        lines.append("")

    lines.append("## 📐 分数口径")
    lines.append("")
    lines.append("关联分 = 证据 20 + 主营核心度 20 + 环节受益 30 + 直接性 20（满分 90）。")
    lines.append("前两项由**代码核验**：模型必须逐字摘出主营原文里的证据词，"
                 "摘不出来该项记 0；主营简介按收入贡献排序，命中位置越靠前算越核心。")
    lines.append("环节受益是模型判断，已取 **3 次采样中位数**并公示极差——"
                 "实测单次打分同只股票极差中位 7 分、最坏 22 分，极差 >10 标「位次不稳」。")
    lines.append("直接性看代码事实：是否被新闻点名、命中几个相关板块。")
    lines.append("估值与市值来自**通达信 TQ Local（AM02 客户端）主源 + 腾讯财经备源**，"
                 "逐字段互补（北交所只有腾讯有数），每个数标来源与数据日期；"
                 "两源口径不同（实测 600938：TQ 动PE 9.03 = 腾讯静PE 9.03，"
                 "TQ PE-TTM 10.13 对腾讯 10.30），所以不跨源混算。")
    lines.append("**ST/退市风险警示一律剔除**（名字判定，进模型前就走，不占打分预算）。"
                 "**门槛**：总市值 < 30 亿剔除（方案「不买 30 亿以下」，"
                 "可用 `EVENT_MIN_MCAP_YI` 调）；可选组内分位线 `EVENT_MCAP_QUANTILE`"
                 "（默认关；开了则取「绝对地板与组内分位的较大者」——它是相对量，"
                 "永远砍掉约一半，砍的是「比同组小」而非「有风险」，故不默认开）；"
                 "**PE 上限默认关闭**"
                 "（`EVENT_PE_MAX`）——事件语境下「多少倍算贵」没有客观线，"
                 "且亏损股 PE 为负会把好标的误杀，给了正数才生效。"
                 "**取不到估值不剔除**，只在卡片标 ⚠️。")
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
                            "deep_dive": ctx["screen"].get("deep_dive", {}),
                            "boards": ctx["screen"].get("boards"),
                            "source": ctx["screen"].get("source"),
                            "picks": [{k: p.get(k) for k in
                                       ("code", "name", "score", "direction",
                                        "link_type", "logic", "boards")}
                                      for p in ctx["screen"].get("picks", [])]},
                           ensure_ascii=False, indent=1))
        f.write("\n```\n</details>\n")
    return path
