# -*- coding: utf-8 -*-
"""Google News RSS 发现层：判据都在"取不到"与"没有新闻"的分界上。"""
import email.utils
import time
import pytest
from src.event import gnews


def _xml(titles, ago_min=None, src="WSJ"):
    def blk(t, m):
        d = email.utils.formatdate(time.time() - m * 60, usegmt=True)
        return (f"<item><title><![CDATA[{t}]]></title>"
                f"<link>https://news.google.com/rss/articles/{t[:6]}</link>"
                f"<pubDate>{d}</pubDate><source>{src}</source></item>")
    return ('<?xml version="1.0"?><rss><channel>' +
            "".join(blk(t, (ago_min or [1] * len(titles))[i]) for i, t in enumerate(titles)) +
            "</channel></rss>")


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    gnews._CACHE.clear()
    monkeypatch.setenv("GNEWS_SITES_US", "wsj.com,bloomberg.com")
    monkeypatch.setenv("GNEWS_SITES_HK", "scmp.com")
    monkeypatch.delenv("GNEWS_ALLOW_STALE", raising=False)


def test_parse_feed_extracts_title_link_time_source():
    its = gnews.parse_feed(_xml(["Nvidia says China chip orders resumed"]))
    assert len(its) == 1 and its[0]["title"] == "Nvidia says China chip orders resumed"
    assert its[0]["src"] == "WSJ" and its[0]["ts"] and "news.google.com/rss/articles" in its[0]["link"]


def test_site_failure_is_recorded_not_reported_as_no_news(monkeypatch):
    """核心判据：整层取不到必须 usable=False，**不许**输出"本轮无事件"。"""
    def boom(url, timeout):
        raise OSError("connect failed")
    monkeypatch.setattr(gnews, "_fetch", boom)
    r = gnews.fetch("us", warn=lambda m: None)
    assert r["site_errors"] and r["usable"] is False and r["items"] == []
    assert r["per_site"]["wsj.com"] == -1        # -1 = 没测到，不是 0 条


def test_partial_failure_still_usable_but_says_so(monkeypatch):
    def half(url, timeout):
        if "bloomberg" in url:
            raise OSError("reset")
        return _xml(["Fed minutes show split on cuts"])
    monkeypatch.setattr(gnews, "_fetch", half)
    r = gnews.fetch("us", warn=lambda m: None)
    assert r["usable"] is True and r["site_errors"].get("bloomberg.com") and len(r["items"]) == 1


def test_stale_items_are_dropped_and_counted(monkeypatch):
    def old(url, timeout):
        return _xml(["昨天的新闻"], ago_min=[400])
    monkeypatch.setattr(gnews, "_fetch", old)
    r = gnews.fetch("us", warn=lambda m: None)
    assert r["items"] == [] and r["stale_n"] == 1 and r["stale"] is True and r["usable"] is False


def test_fresh_and_stale_mixed_keeps_fresh_only(monkeypatch):
    def mixed(url, timeout):
        return _xml(["新的", "旧的"], ago_min=[5, 400])
    monkeypatch.setattr(gnews, "_fetch", mixed)
    r = gnews.fetch("us", warn=lambda m: None)
    assert [i["title"] for i in r["items"]] == ["新的"] and r["stale_n"] == 1
    # 两个站点各索引了同样的两条 → 去重掉 2 条，再丢掉 1 条陈旧，只剩 1 条新的。
    # 计数分开记：dup_n 是"重复"，stale_n 是"过期"，混在一起就查不出是哪一层在漏。
    assert r["dup_n"] == 2 and r["per_site"] == {"wsj.com": 2, "bloomberg.com": 2}


def test_link_unresolved_is_marked_not_guessed(monkeypatch):
    def noredir(link, timeout=8.0):
        raise OSError("no redirect")
    it = {"link": "https://news.google.com/rss/articles/abc"}
    gnews.link_status(it, timeout=0.1)
    assert it.get("link_unresolved") is True and "link_resolved" not in it


def test_subject_hits_counts_market_relevance():
    its = [{"title": "Hang Seng rebounds on tech gains"}, {"title": "Some European bond story"},
           {"title": "Nasdaq closes higher as chip stocks rally"}]
    assert gnews.subject_hits(its, "hk") == 1
    assert gnews.subject_hits(its, "us") == 1


def test_feed_url_pins_locale_and_window():
    u = gnews.feed_url("wsj.com", "us", hours=12)
    assert "hl=en-US" in u and "ceid=US:en" in u and "when%3A12h" in u
    assert "site%3Awsj.com" in u          # 站点限定不能被转义掉


def test_same_story_from_two_sites_counted_once(monkeypatch):
    """Google News 会把同一事件在 wsj/bloomberg 各索引一条。

    不去重就会一路灌到校准的 n —— 本仓已因"同题材换措辞"灌过一次水。
    """
    def same(url, timeout):
        return _xml(["Nvidia says China chip orders resumed"])
    monkeypatch.setattr(gnews, "_fetch", same)
    r = gnews.fetch("us", warn=lambda m: None)
    assert len(r["items"]) == 1 and r["dup_n"] == 1
    assert r["per_site"] == {"wsj.com": 1, "bloomberg.com": 1}   # 两站都活着，只是同一条


@pytest.mark.network
def test_live_google_news_returns_items():
    """联网漂移探针（非阻塞门）：Google 改 RSS 结构时要能发现。"""
    r = gnews.fetch("us", warn=lambda m: None, timeout=25)
    assert r["usable"], f"取数失败：{r['site_errors']}"
    assert r["items"], "usable 但没有条目——判据漏了"


# ---------- 去重键（#16：截断会静默删真新闻） ----------

def test_same_prefix_different_stories_are_not_merged(monkeypatch):
    """真实形状：信報每条标题都以「- 《信報》數碼平台」结尾，Google 还把副标题拼在前面。

    上一版键取归一化后前 80 字符 → 这类条目全被并成一条，HK 200 条吃掉 99 条。
    丢数据的一方永远不会抱怨，所以这条必须钉死。
    """
    tails = "- 《信報》數碼平台"
    titles = [f"港股三日回升 科技股領漲 成交縮減 {tails}",
              f"特首談施政報告 聚焦房屋與人才 {tails}",
              f"人民銀行下调MLF利率 市場意外 {tails}"]

    def same(url, timeout):
        return _xml(titles)
    monkeypatch.setenv("GNEWS_SITES_US", "hkej.com")
    monkeypatch.setattr(gnews, "_fetch", same)
    r = gnews.fetch("us", warn=lambda m: None)
    assert len(r["items"]) == 3, f"同前缀不同新闻被误合并，只剩 {len(r['items'])} 条"
    assert r["dup_n"] == 0 and r["dup_suspicious"] is False


def test_real_duplicate_still_merged(monkeypatch):
    def same(url, timeout):
        return _xml(["Fed splits on rate path"])
    monkeypatch.setattr(gnews, "_fetch", same)
    r = gnews.fetch("us", warn=lambda m: None)
    assert len(r["items"]) == 1 and r["dup_n"] == 1 and r["dup_rate"] == 0.5


def test_high_dup_rate_raises_suspicion_not_silence(monkeypatch):
    """去重率超阈值 = 去重逻辑在误伤，必须喊出来（静默丢新闻不可接受）。

    用**单站**构造，不依赖跨站行为：同一站返回 6 条、其中 5 条同名 → 去重率 5/6。
    """
    def feed(url, timeout):
        return _xml(["事件甲 被重复索引", "事件甲 被重复索引", "事件甲 被重复索引",
                     "事件甲 被重复索引", "事件甲 被重复索引", "事件乙 独有"])
    msgs = []
    monkeypatch.setenv("GNEWS_SITES_US", "wsj.com")
    monkeypatch.setattr(gnews, "_fetch", feed)
    r = gnews.fetch("us", warn=msgs.append)
    # 6 条里 5 条同名：第一条算"保留"，所以 dup=4、rate=4/6
    assert r["dup_n"] == 4 and r["dup_rate"] == round(4 / 6, 4), \
        f"实际 dup={r['dup_n']} rate={r['dup_rate']}"
    assert r["dup_suspicious"] is True, f"超阈值没置位：rate={r['dup_rate']}"
    assert any("去重率" in m for m in msgs), f"超阈值没 warn：{msgs}"
    assert len(r["items"]) == 2 and r["per_site"] == {"wsj.com": 6}


def test_dup_rate_below_threshold_stays_quiet(monkeypatch):
    """阈值内不许乱报警，否则这条告警很快被当噪音忽略（又是一种假哨兵）。"""
    def feed(url, timeout):
        return _xml(["事件甲", "事件甲", "事件乙", "事件丙", "事件丁", "事件戊"])
    msgs = []
    monkeypatch.setenv("GNEWS_SITES_US", "wsj.com")
    monkeypatch.setattr(gnews, "_fetch", feed)
    r = gnews.fetch("us", warn=msgs.append)
    assert r["dup_n"] == 1 and r["dup_rate"] == round(1 / 6, 4)
    assert r["dup_suspicious"] is False and not any("去重率" in m for m in msgs)
