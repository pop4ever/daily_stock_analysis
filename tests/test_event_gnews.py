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
