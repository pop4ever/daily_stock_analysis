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
import html as _html
import urllib.request as U
from typing import Dict, List, Optional, Tuple

# 站点清单按市场分开（env 可覆盖，逗号分隔）。
# 只放**标题就够读**的财经媒体；付费墙媒体在此层只取标题，不取正文。
# 站点清单**逐个实测过标题质量**（2026-12-24，`parse_feed` 后统计退化率）：
#   美股：wsj 0%/100 条 · bloomberg 0%/100 · ft 2%/100 · barrons 0%/100 ·
#         marketwatch 0%/100 · cnbc 0%/100 · reuters 0%/100
#   港股：scmp 1%/100 · hongkongfp 0%/7 · caixinglobal 0%/12 · yicaiglobal 0%/29
# 已剔除并**别再顺手加回来**的：
#   hkej.com（信報）——100 条里 97 条标题只有「 - 站点名」，整站不可用；
#   thestandard.com / hkcd.com / ejinsight.com —— Google News 索引 0 条，
#     写进清单只会造出「配了 5 个源、实际只有 3 个」这种假象。
# seekingalpha 实测 100 条但多为观点/收益文，会污染事件裁决，故意不收。
# 港股这一层仍偏薄（且 Caixin/Yicai 是中国宏观向）：真正的港股专属中文正文
# 等 NAS 上的 RSSHub（智通财经等路由）补，本层只做发现。
DEFAULT_SITES = {
    "us": "wsj.com,bloomberg.com,ft.com,barrons.com,marketwatch.com,cnbc.com,reuters.com",
    "hk": "scmp.com,hongkongfp.com,caixinglobal.com,yicaiglobal.com",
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


def clean_title(title: str, source: str) -> Tuple[str, bool]:
    """返回 (干净标题, 是否退化)。

    Google News 的 `<title>` 是拼接的「标题 - 站点名」。实测 hkej 整站 100 条里
    **97 条只有「 - 站点名」**（`- 信報網站`×57、`- 《信報》數碼平台`×36、`- 信健康`×7）：
    去尾后为空 → 那是**站点名不是新闻**。以前这类条目照进候选池、还被跨站去重悄悄吃掉，
    于是 200 条报 99 条"重复"——**去重把一个解析层缺陷盖住了**。
    """
    tt = _html.unescape(str(title or "")).strip()      # 不 unescape 会把 "S&amp;P" 喂给模型
    s = _html.unescape(str(source or "")).strip()
    if s:
        for suf in (f" - {s}", f"-{s}", f" – {s}", f" — {s}", f" {s}"):
            if tt.endswith(suf):
                tt = tt[: -len(suf)].strip(" -–—")
                break
    degenerate = (not tt) or tt.strip(" -–—·").lower() == s.strip(" -–—·").lower()
    return tt, degenerate


def parse_feed(xml: str) -> List[dict]:
    out = []
    for blk in _ITEM_RE.findall(xml or ""):
        d = {k: (r.search(blk).group(1).strip() if r.search(blk) else "") for k, r in _TAG_RE.items()}
        ts = email.utils.parsedate_to_datetime(d["pubDate"]) if d["pubDate"] else None
        src = d["source"] or "google-news"
        title, degen = clean_title(d["title"], src)
        out.append({"title": title, "link": d["link"], "src": src,
                    "ts": ts.timestamp() if ts else None, "degenerate": degen})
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

    # 退化标题（塌成站点名）单独计数：**不能**算进 dup_n，否则"解析层坏了"
    # 会被读成"重复真多"，而真相是这条源当前不可用。
    real, empty_title_n, per_site_empty = [], 0, {}
    for it in items:
        if it.get("degenerate"):
            empty_title_n += 1
            per_site_empty[it.get("site", "?")] = per_site_empty.get(it.get("site", "?"), 0) + 1
        else:
            real.append(it)
    items = real
    for site, n in per_site_empty.items():
        tot = per_site.get(site, 0)
        if tot and n / tot >= float(os.environ.get("GNEWS_DEGENERATE_MAX", "0.5") or 0.5):
            errs[site] = f"标题退化 {n}/{tot}（几乎全是站点名）→ 该源当前不可用，需换源"
            warn(f"[gnews] {site} {errs[site]}")

    # 跨站点去重：Google 会把同一事件在多站各索引一条，不去重会一路灌到校准的 n。
    # 键用**清洗后的完整标题**（绝不截断）；同键保留**最新**那条，被丢的记进 also_seen
    # ——丢数据的一方永远不会抱怨，所以要留痕。
    seen, dup_n = {}, 0
    for it in sorted(items, key=lambda x: x.get("ts") or 0, reverse=True):
        key = _norm_title(it.get("title") or "")
        if key and key in seen:
            dup_n += 1
            seen[key].setdefault("also_seen", []).append(
                {"site": it.get("site"), "link": it.get("link")})
            continue
        seen[key] = it
    raw_total = len(items)
    items = list(seen.values())
    dup_rate = (dup_n / raw_total) if raw_total else 0.0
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
    had_any = bool(raw_total or empty_title_n)
    stale = bool(had_any and newest is None and (stale_n or empty_title_n))

    # 显式 reason：调用方要能分辨「该报哪句人话」。把 全部站点失败 / 全部过期 /
    # 真的没新闻 / 源退化 混成一个 usable 布尔，就一定会被读成"没事件"。
    # 优先级：先判"整层没取到"，再判"取到了但没有可用条目"（过期/退化/真空），
    # 最后才是"部分站点挂了但仍可用"。上一版把 errs 排在前面，
    # 于是 hkej 整站标题退化被判成 partial → usable=True，等于把坏源当好源用。
    if per_site and all(v == -1 for v in per_site.values()):
        reason = "all_failed"
    elif not fresh and empty_title_n:
        reason = "degenerate_titles"
    elif not fresh and stale_n:
        reason = "all_stale"
    elif not fresh:
        reason = "zero_items"
    elif errs:
        reason = "partial"
    else:
        reason = "ok"
    usable = reason in ("ok", "partial") and not (
        stale and os.environ.get("GNEWS_ALLOW_STALE") != "1")
    return {"items": fresh, "per_site": per_site, "site_errors": errs,
            "stale_n": stale_n, "dup_n": dup_n, "dup_rate": round(dup_rate, 4),
            "empty_title_n": empty_title_n, "per_site_empty": per_site_empty,
            "dup_suspicious": dup_suspicious, "stale": stale, "usable": usable,
            "reason": reason, "market": market}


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
            # 实测：Google 那层会先跳回**自己**的 URL（只多 hl/en 参数）。
            # 以前直接当 resolved 返回，语义是假的——等于卡片上写"已取到原文"。
            if tgt and "news.google.com" not in P.urlsplit(tgt).netloc:
                item["link_resolved"] = tgt
                return item
            item["link_unresolved"] = True
            item["link_hops_to"] = tgt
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
