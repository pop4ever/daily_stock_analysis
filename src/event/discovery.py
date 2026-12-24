# -*- coding: utf-8 -*-
"""段1 事件发现：多源免费电报 → 跨源去重 → 时间窗 → LLM 事件裁决。

数据源（全部零 key，akshare 1.20.37 实测可用；1.20.88 已删这批接口，版本必须钉住）：
财联社电报 / 东财快讯 / 同花顺快讯 / 富途快讯。

裁决输出相对 spike 的两处修订（docs/event-driven-plan.md §9 记录的问题）：
1. priced_in(0-100) → priced_tier(三档)。同一事件三轮给 30/10/20，连续值不可信；
   分档锚点写进 prompt（按发酵时长与是否已兑现），输出稳定得多。
2. direction 增加「多空分化」+ why_beneficiary/why_victim 双叙事。
   MATCH 法案两轮判了相反方向——那类事件本来就双向，硬压成单方向必然漂移。
"""
from __future__ import annotations

import re
import threading
import time
from typing import Callable, List, Optional

from .llm import EventLLMError, chat_json

SOURCES = [
    ("财联社", "stock_info_global_cls", {"symbol": "全部"}),
    ("东财", "stock_info_global_em", {}),
    ("同花顺", "stock_info_global_ths", {}),
    ("富途", "stock_info_global_futu", {}),
]


class _TimedOut(Exception):
    pass


def call_with_timeout(fn, args=(), kwargs=None, seconds: float = 60):
    """线程版超时包装。SIGALRM 只能在主线程用（DSA 管线里可能是工作线程），不能再用。"""
    out: dict = {}

    def _run():
        try:
            out["ok"] = fn(*args, **(kwargs or {}))
        except BaseException as e:  # noqa: BLE001 - 原样传回
            out["err"] = e

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise _TimedOut(f"{seconds:.0f}s")
    if "err" in out:
        raise out["err"]
    return out.get("ok")


def norm_title(t: str) -> str:
    """去重键：剔标点空白，取前 30 字。跨源同一事件归一。

    注意不要做「^【.*?】前缀剥离」：【】本是 \\W 会被整体清除，前缀剥离反而会把
    整段标题都在括号里的新闻键删空（spike 潜伏 bug，单测抓出后修）。
    """
    t = re.sub(r"[\s\W]+", "", str(t or "").strip())
    return t[:30]


def parse_ts(ts: str) -> Optional[float]:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return time.mktime(time.strptime(str(ts or "").strip(), fmt))
        except ValueError:
            continue
    return None


def search_url(source: str, title: str) -> str:
    """没有原文链接的源（实测财联社接口无"链接"列）给的检索兜底链接。

    明确标注为"搜索"，不伪装成原文链接。
    """
    from urllib.parse import quote
    q = quote((title or "")[:30])
    if not q:
        return ""
    if source == "财联社":
        return f"https://www.cls.cn/searchPage?keyword={q}&type=telegram"
    return ""


def merge_news_items(items: List[dict]) -> List[dict]:
    """按 norm_title 跨源去重；同名不同源只保留一条并累积 sources 与 links。

    links 按来源各留一条原文链接——同一条新闻常有两个源，链接也各给一个。
    """
    seen: dict = {}
    merged: List[dict] = []
    for it in items:
        key = norm_title(it.get("title", "")) or norm_title(it.get("content", ""))
        if not key:
            continue
        if key in seen:
            src = it["sources"][0]
            if src not in seen[key]["sources"]:
                seen[key]["sources"].append(src)
            url = it.get("url", "")
            if url and all(l.get("source") != src for l in seen[key].get("links", [])):
                seen[key].setdefault("links", []).append({"source": src, "url": url})
            if url and not seen[key].get("url"):
                seen[key]["url"] = url
            continue
        entry = dict(it)
        entry["links"] = ([{"source": it["sources"][0], "url": it["url"]}]
                          if it.get("url") else [])
        seen[key] = entry
        merged.append(seen[key])
    return merged


def _row_to_item(label: str, row) -> Optional[dict]:
    title = str(row.get("标题", "") or "").strip()
    content = str(row.get("内容", "") or row.get("摘要", "") or "").strip()
    ts = str(row.get("发布时间", "") or "").strip()
    # 财联社列结构是 发布日期+发布时刻 分开两列，日期只出现在前者（spike 的潜在
    # bug：只读发布时间导致 20 条全是"无时间戳"被丢，本版修复）。
    if ts and "-" not in ts:
        ts = f"{str(row.get('发布日期', '') or '').strip()} {ts}".strip()
    # 原文链接：东财/同花顺/富途 有"链接"列，财联社接口没有（2026-12-22 实测列名）
    url = str(row.get("链接", "") or "").strip()
    if not title and not content:
        return None
    return {"time": ts or "?", "title": title or content[:40],
            "content": content[:400], "sources": [label], "url": url}


def fetch_news(hours: int = 6, warn: Callable[[str], None] = print) -> List[dict]:
    """多源抓取 + 去重 + 时间窗。返回按时间倒序（新→旧）。"""
    import akshare as ak

    items: List[dict] = []
    for label, fn_name, kw in SOURCES:
        fn = getattr(ak, fn_name, None)
        if fn is None:
            warn(f"[{label}] akshare 无此接口（检查版本是否被升级到 1.20.88+）")
            continue
        try:
            df = call_with_timeout(fn, kwargs=kw, seconds=60)
        except Exception as e:
            warn(f"[{label}] 失败 {type(e).__name__}: {str(e)[:90]}")
            continue
        if df is None or len(df) == 0:
            continue
        got = [_row_to_item(label, r) for _, r in df.iterrows()]
        items.extend(x for x in got if x)

    merged = merge_news_items(items)
    cutoff = time.time() - hours * 3600
    fresh: List[dict] = []
    for n in merged:
        ts = parse_ts(n["time"])
        if ts is None or ts < cutoff:
            continue
        n["epoch"] = ts
        fresh.append(n)
    fresh.sort(key=lambda x: x["epoch"], reverse=True)
    n_multi = sum(1 for n in fresh if len(n["sources"]) > 1)
    warn(f"电报合并 {len(merged)} 条 → 近 {hours}h {len(fresh)} 条（跨源重复 {n_multi} 条被并）")
    return fresh


ADJUDICATE_PROMPT = """以下是多源（财联社/东财/同花顺/富途）合并去重后的电报快讯，每行一条，`/` 分隔表示多家同时报道。

{news_lines}

从中挑出**第 {rank} 个**最值得做「事件驱动选股」的突发事件。判据：
- 有明确产业影响方向（利好谁/利空谁可推导）
- 足够新鲜（当天/近几小时），不是陈旧宏观口号
- 影响范围可界定（能落到具体细分板块）
排除：纯行情快讯、无信息量一句话、已充分兑现的旧闻。{excludes_block}
只输出 JSON：
{{"event_summary":"事件一句话摘要",
"news_ids":[支撑该事件的新闻行号，1到3个——必须是陈述事件事实本身的那几条
（公告/政策/订单/业绩/原因），**不要选纯行情反应**（"XX盘前下跌5%"、"XX涨停"、
"期权异动"、"主力资金净流出"这类），那些是结果不是事件],
"category":"业绩|政策|订单|产品|资本运作|监管|其他",
"direction":"利好|利空|中性|多空分化",
"why_beneficiary":"受益方逻辑一句话（direction=利好或多空分化时必填，否则空串）",
"why_victim":"受损方逻辑一句话（direction=利空或多空分化时必填，否则空串）",
"buy_side":"A股这一轮**能买**的是谁：环节/板块 + 一句话理由。
  利空事件也必须回答，方向有这几种：对手被限制→份额/提价受益方、替代方案受益方、
  供给收缩方、配额或指标持有者、受损方的上游转单者；
  实在一个都没有就填 none（填 none 就别硬编故事）",
"priced_tier":"未定价|初步定价|充分定价",
"impact_tier":"重大|中等|轻微",
"is_sudden":true,
"gate_why":"≤40字：判大/判小的具体依据（哪个主体、多大金额、几条源）",
"sector_keywords":["3-6个中文板块或产业关键词，要具体如'固态电池'而非'新能源'"],
"protagonists":["新闻里点名的A股公司中文名（只写A股，没有就空数组）"],
"tradeability":0到100整数,
"why":"一句话排序理由"}}

impact_tier rubric（不许自由心证）：
重大=央行/国常会/中美级政策、行业级禁令或关税、万亿级订单；
中等=部委文件、指数级资金、百亿美元级订单或事故、十亿级龙头业绩；
轻微=行业协会、研报观点、公司常规公告、无金额无主体的概念蹭边。
priced_tier 锚点：未定价=刚发布、市场尚未发酵；初步定价=已发酵约半日到一日；
充分定价=已发酵多日或利好已明确兑现（此时不得再用「刚出」理由加分）。
direction=多空分化 用于「A类公司受益同时B类公司受损」的事件（如出口管制：海外链受损、国产替代受益），两个 why 都必须写。"""


# 纯行情反应行（结果，不是事件）——2026-12-22 实测：裁决会把"盘前期权异动/XX跌超5%"
# 当成事件原文回传，用户在推送里看到的是行情跳动而不是新闻本身。提示词管不住，代码兜。
_REACTIVE_RE = re.compile(
    r"期权异动|涨停|跌停|跌超|涨超|下跌|上涨|净流出|净流入|成交额|换手率|主力资金")


def _is_reactive(text: str) -> bool:
    return bool(_REACTIVE_RE.search(str(text or "")))


def _pick_news_items(news: List[dict], ids: List[int], summary: str) -> List[dict]:
    """挑事件原文：优先陈述事实的行；全是行情反应时用摘要关键词回捞一条。"""
    # 只按**标题**判行情行：标题是给用户看的那一行，也是模型选错的那一层。
    # 拿正文判会误杀"要闻一览"这类摘要新闻——它的正文里必然引用涨跌幅。
    chosen = [news[i - 1] for i in ids if 1 <= i <= len(news)]
    keep = [n for n in chosen if not _is_reactive(n.get("title", ""))]
    if keep:
        return keep[:3]
    # 全是行情反应 → 按与摘要的 2-gram 重合度在整条流里找"陈述事实"的那条
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", str(summary or ""))
    sb = {s[i:i + 2] for i in range(len(s) - 1)}
    best, best_score = None, 0.0
    for n in news[:150]:
        if _is_reactive(n.get("title", "")):
            continue
        text = f"{n.get('title','')} {n.get('content','')}"
        h = re.sub(r"[^\w\u4e00-\u9fff]+", "", text)
        hb = {h[i:i + 2] for i in range(len(h) - 1)}
        if not hb:
            continue
        score = len(sb & hb) / len(sb | hb) if sb else 0.0
        if score > best_score:
            best, best_score = n, score
    if best is not None and best_score >= 0.05:
        return [best]
    return chosen[:3]   # 兜底：宁可显示行情行，也不给空


def adjudicate(news: List[dict], rank: int = 1,
               excludes: Optional[List[str]] = None) -> dict:
    # 行首编号 [N] 供裁决回传 news_ids（事件→原文新闻的可追溯链，供推送展示）
    lines = [f"[{i}] [{n['time']}|{'/'.join(n['sources'])}] {n['title']}｜{n['content'][:150]}"
             for i, n in enumerate(news[:120], 1)]
    excludes_block = ""
    if excludes:
        excludes_block = ("\n以下事件已选过，必须避开："
                          + "；".join(excludes)
                          + "\n硬要求：返回的事件与已选事件不同（不同主体或不同事实）。")
    out = chat_json(ADJUDICATE_PROMPT.format(
        news_lines="\n".join(lines), rank=rank, excludes_block=excludes_block),
        max_tokens=800)
    for k in ("sector_keywords", "protagonists"):
        if not isinstance(out.get(k), list):
            out[k] = []
    # buy_side 缺失 ≠ 没有可买一侧：老模型/超时截断都会没这个键。
    # 缺失按"未知"处理（照常跑映射），只有模型明确写 none 才走无可买方向分支。
    # gate 字段归一化：impact_tier 只认三档，其它一律 ""（门会按 unknown 拦，
    # 不默认放行——"没测到"≠"没影响"，也不许让取不到变成放行后门）。
    if out.get("impact_tier") not in ("重大", "中等", "轻微"):
        out["impact_tier"] = ""
    out["is_sudden"] = bool(out.get("is_sudden"))
    out["gate_why"] = str(out.get("gate_why", "") or "")[:80]
    if not isinstance(out.get("buy_side"), str):
        out["buy_side"] = "" if out.get("buy_side") is None else str(out.get("buy_side"))
    if not out.get("event_summary"):
        raise EventLLMError("事件裁决缺 event_summary", raw=str(out)[:500])
    # 回溯源新闻（截到 3 条，越界丢弃）：推送展示的"新闻原文+来源+时间"来自这里
    ids = [i for i in out.get("news_ids", [])
           if isinstance(i, int) and 1 <= i <= len(news)][:3]
    picked = _pick_news_items(news, ids, str(out.get("event_summary", "")))
    out["news_items"] = [{k: n.get(k) for k in
                          ("time", "sources", "title", "content", "url", "links")}
                         for n in picked]
    return out


def discover(hours: int = 6, top_k: int = 1, warn: Callable[[str], None] = print) -> List[dict]:
    """按可交易性取前 top_k 个互不相同的事件（排除法采样，spike 验证过 rank 单独用不换样本）。"""
    news = fetch_news(hours, warn)
    events: List[dict] = []
    excludes: List[str] = []
    for rank in range(1, top_k + 1):
        try:
            ev = adjudicate(news, rank, excludes)
        except EventLLMError as e:
            warn(f"第 {rank} 个事件裁决失败: {e}")
            break
        events.append(ev)
        excludes.append(ev["event_summary"])
    return events
