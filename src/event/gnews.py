# -*- coding: utf-8 -*-
"""Google News RSS —— 港/美股的**发现层**（只要标题 + 时间 + 出处）。

为什么是它：本机实测 `site:wsj.com when:1d` 101 条、`site:bloomberg.com` 101 条，
无需 key。事件裁决真正吃的是"标题 + 时间戳 + 涉及哪家/哪个标的"，
**正文一律不参与判据**（判据是披露易/EDGAR 与主营逐字验真），所以标题级够用。

刻意**不碰付费墙**：这里只读 Google 自己发布的 RSS，不取正文、不绕任何访问控制。

三道闸（少了就是假绿）：
1. **取不到 ≠ 没有新闻**：某个站点抓取失败会记进 `site_errors`；
   全失败时 `usable=False`，调用方必须报"数据源不可用"，不许输出"本轮无事件"。
2. **陈旧要显式**：`pubDate` 超过 `GNEWS_MAX_AGE_MIN`（默认 180 分）的条目丢掉并计数；
   最新一条也超阈值 → `stale=True`（Google 有索引滞后，这不是"新闻少"）。
3. **跳转链没解开要标**：Google News 的 link 是跳转地址，解重定向失败就
   `link_unresolved=True`，不当作"已取到原文"。
"""
from __future__ import annotations

import datetime as dt
import email.utils
import os
import re
import time
import urllib.parse as P
import urllib.request as U
from typing import Dict, List, Optional, Tuple

# 站点清单按市场分开（env 可覆盖，逗号分隔）。
# 只放**标题就够读**的财经媒体；付费墙媒体在此层只取标题，不取正文。
DEFAULT_SITES = {
    "us": "wsj.com,bloomberg.com,barrons.com,ft.com",
    "hk": "scmp.com,hkej.com,hongkongfp.com,ejinsight.com",
}
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
_CACHE: Dict[str, Tuple[float, List[dict]]] = {}
_ITEM_RE = re.compile(r"<item>(.*?)</item>", re.S)
_TAG_RE = {"title": re.compile(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", re.S),
           "link": re.compile(r"<link>(.*?)</link>", re.S),
           "pubDate": re.compile(r"<pubDate>(.*?)</pubDate>", re.S),
           "source": re.compile(r"<source[^>]*>(.*?)</source>", re.S)}


def _norm_title(title: str) -> str:
    """去重键：归一化**完整**标题，绝不截断。

    截断会把「同格式不同新闻」并成一条（实测信報每条标题都带「- 《信報》數碼平台」后缀，
    取前 80 字符 → HK 200 条被吃掉 99 条）。长度在这里不是成本问题：一轮最多几百条。
    """
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", str(title or "").lower())


def sites(market: str) -> List[str]:
    raw = os.environ.get(f"GNEWS_SITES_{market.upper()}", "").strip() or DEFAULT_SITES.get(market, "")
    return [s.strip().lower() for s in raw.split(",") if s.strip()]


def _hours() -> int:
    return max(1, int(os.environ.get("GNEWS_WINDOW_HOURS", "24") or 24))


def _max_age_min() -> int:
    return int(os.environ.get("GNEWS_MAX_AGE_MIN", "180") or 180)


def _proxy() -> Optional[str]:
    p = os.environ.get("GNEWS_PROXY", "").strip()
    return p or None


def feed_url(site: str, market: str, hours: Optional[int] = None) -> str:
    """`hl/gl/ceid` 必须钉死：不固定会让条数忽多忽少（实测同一查询差过 2 倍）。"""
    h = hours or _hours()
    q = f"site:{site} when:{h}h"
    return ("https://news.google.com/rss/search?q=" + P.quote(q) + "&hl=en-US&gl=US&ceid=US:en")


def parse_feed(xml: str) -> List[dict]:
    out = []
    for blk in _ITEM_RE.findall(xml or ""):
        d = {k: (r.search(blk).group(1).strip() if r.search(blk) else "") for k, r in _TAG_RE.items()}
        ts = email.utils.parsedate_to_datetime(d["pubDate"]) if d["pubDate"] else None
        out.append({"title": d["title"], "link": d["link"],
                    "ts": ts.timestamp() if ts else None,
                    "src": d["source"] or "google-news"})
    return out


def _fetch(url: str, timeout: float) -> str:
    req = U.Request(url, headers={"User-Agent": _UA, "Accept": "application/rss+xml,*/*"})
    handlers: List[object] = []
    p = _proxy()
    if p:
        handlers.append(U.ProxyHandler({"http": p, "https": p}))
    return U.build_opener(*handlers).open(req, timeout=timeout).read().decode("utf-8", "replace")


def fetch(market: str, warn=print, timeout: float = 20.0,
          now: Optional[float] = None) -> dict:
    """返回 {"items","per_site","site_errors","stale_n","stale","usable"}。

    `usable=False` 时调用方**必须**报"数据源不可用"，不许当成"本轮无事件"。
    """
    now = now or time.time()
    ttl = max(60, int(os.environ.get("GNEWS_CACHE_TTL", "300") or 300))
    items: List[dict] = []
    per_site: Dict[str, int] = {}
    errs: Dict[str, str] = {}
    for site in sites(market):
        url = feed_url(site, market)
        cached = _CACHE.get(url)
        try:
            if cached and now - cached[0] < ttl:
                got = cached[1]
            else:
                got = parse_feed(_fetch(url, timeout))
                _CACHE[url] = (now, got)
            per_site[site] = len(got)
            for g in got:
                g["site"] = site
            items.extend(got)
        except Exception as e:  # noqa: BLE001 - 一个站点挂不许带崩整层
            errs[site] = f"{type(e).__name__}: {str(e)[:60]}"
            per_site[site] = -1
            warn(f"[gnews] {site} 取数失败 → 记入 site_errors（不算「无新闻」）：{errs[site]}")

    # 跨站点去重：Google News 同一事件常被 wsj/bloomberg/ft 各索引一条，
    # 不去重会让"同题材灌水"从台账一路灌到校准的 n（本仓同类错误已犯过一次）。
    #
    # 🔴 键**不能截断**。上一版取归一化后前 80 字符，实跑 HK（scmp+hkej）
    # 200 条里报了 99 条重复——SCMP 英文与信報中文之间不可能有 99 条真重复。
    # 真相是信報每条标题都以「… - 《信報》數碼平台」结尾、Google 又把副标题拼在前面，
    # 前 80 字符高度相同 → **看着像去重在工作，实际在静默删真新闻**，
    # 而这正是最坏的一类 bug：丢数据的那一方永远不会抱怨。
    seen, deduped, dup_n = set(), [], 0
    for it in items:
        key = _norm_title(it.get("title") or "")
        if key and key in seen:
            dup_n += 1
            continue
        seen.add(key)
        deduped.append(it)
    raw_total = len(items)
    items = deduped
    dup_rate = (dup_n / raw_total) if raw_total else 0.0
    # 去重率闸：超过阈值不是"效果好"，而是**去重逻辑本身在误伤**。
    # 静默丢新闻比留几条重复严重得多——重复只是多看一遍，丢了就永远不知道少过。
    thr = float(os.environ.get("GNEWS_DUP_RATE_MAX", "0.3") or 0.3)
    dup_suspicious = dup_rate > thr
    if dup_suspicious:
        warn(f"[gnews] 去重率 {dup_rate:.0%}（{dup_n}/{raw_total}）超阈值 {thr:.0%} → "
             f"疑似误伤不同新闻，请核对站点标题格式（不是「新闻少」）")

    maxage = _max_age_min() * 60
    fresh, stale_n = [], 0
    for it in items:
        if it["ts"] is None:
            it["ts_missing"] = True
            fresh.append(it)          # 没时间戳的保留但打标，不静默丢
            continue
        if now - it["ts"] <= maxage:
            fresh.append(it)
        else:
            stale_n += 1
    newest = max([i["ts"] for i in fresh if i.get("ts")], default=None)
    stale = bool(newest is None) or (newest is not None and now - newest > maxage)
    usable = len(errs) < max(1, len(per_site)) and (not stale or os.environ.get("GNEWS_ALLOW_STALE") == "1")
    return {"items": fresh, "per_site": per_site, "site_errors": errs,
            "stale_n": stale_n, "dup_n": dup_n, "dup_rate": round(dup_rate, 4),
            "dup_suspicious": dup_suspicious, "stale": stale, "usable": usable,
            "market": market}


def link_status(item: dict, timeout: float = 8.0) -> dict:
    """解一次 Google News 跳转链。解不开标 link_unresolved，不当"已取到原文"。"""
    link = item.get("link") or ""
    if "news.google.com" not in link:
        item["link_resolved"] = link
        return item
    try:
        req = U.Request(link, headers={"User-Agent": _UA})
        handlers: List[object] = []
        p = _proxy()
        if p:
            handlers.append(U.ProxyHandler({"http": p, "https": p}))

        class _NoRedir(U.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):  # noqa: ANN002, ANN003
                return None
        handlers.append(_NoRedir())
        try:
            U.build_opener(*handlers).open(req, timeout=timeout)
        except U.HTTPError as e:      # 3xx 走到这里
            tgt = e.headers.get("Location", "") if e.headers else ""
            if tgt:
                item["link_resolved"] = tgt
                return item
        item["link_unresolved"] = True
    except Exception:  # noqa: BLE001
        item["link_unresolved"] = True
    return item


def subject_hits(items: List[dict], market: str) -> int:
    """含该市场主体的条数——**够不够是"数据源是否工作"的判据，不是"有没有事件"**。"""
    pat = (r"Hong Kong|HKEX|Hang Seng|恒指|恒生|港股|\.HK\b" if market == "hk"
           else r"NYSE|Nasdaq|S&P 500|Dow|Wall Street|SEC|Federal Reserve|美股")
    rx = re.compile(pat, re.I)
    return sum(1 for i in items if rx.search(i.get("title", "")))
