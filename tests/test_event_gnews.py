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


# ---------- 云端审核（REFUTED）给的判据：逐条钉住 ----------

def test_degenerate_headline_dropped():
    """审核写的那条（对旧实现是红的）：塌成站点名的标题不是新闻。"""
    titles = [" - 《信報》數碼平台"] * 5 + [" - 信報網站"] * 3
    srcs = ["《信報》數碼平台"] * 5 + ["信報網站"] * 3
    xml = ("<?xml?><rss><channel>" + "".join(
        f"<item><title><![CDATA[{t}]]></title>"
        f"<link>https://news.google.com/rss/articles/x{i}</link>"
        f"<pubDate>{email.utils.formatdate(time.time()-600, usegmt=True)}</pubDate>"
        f"<source>{s}</source></item>" for i, (t, s) in enumerate(zip(titles, srcs)))
        + "</channel></rss>")
    its = gnews.parse_feed(xml)
    assert sum(1 for i in its if i["degenerate"]) == 8
    assert all(i["title"] == "" for i in its if i["degenerate"])


def test_degenerate_site_is_marked_unavailable_not_as_duplicates(monkeypatch):
    """hkej 那种整站塌成站点名：要报「该源不可用」，不是报「重复很多」。"""
    def feed(url, timeout):
        xml = ("<?xml?><rss><channel>" + "".join(
            f"<item><title><![CDATA[ - 信報網站]]></title>"
            f"<link>https://news.google.com/rss/articles/x{i}</link>"
            f"<pubDate>{email.utils.formatdate(time.time()-600, usegmt=True)}</pubDate>"
            f"<source>信報網站</source></item>" for i in range(10)) + "</channel></rss>")
        return xml
    msgs = []
    monkeypatch.setenv("GNEWS_SITES_HK", "hkej.com")
    monkeypatch.setattr(gnews, "_fetch", feed)
    r = gnews.fetch("hk", warn=msgs.append)
    assert r["items"] == [] and r["dup_n"] == 0
    assert r["empty_title_n"] == 10
    assert r["reason"] == "degenerate_titles" and r["usable"] is False
    assert "退化" in r["site_errors"].get("hkej.com", "")


def test_titles_are_unescaped(monkeypatch):
    """不 unescape 会把字面 `S&amp;P` 喂给模型（实测 wsj 抓到过 6 条）。"""
    def feed(url, timeout):
        return _xml(["S&amp;P 500 closes higher as &quot;chip&quot; stocks rally"])
    monkeypatch.setattr(gnews, "_fetch", feed)
    r = gnews.fetch("us", warn=lambda m: None)
    assert r["items"][0]["title"] == 'S&P 500 closes higher as "chip" stocks rally'


def test_real_shape_cross_site_titles_are_not_force_merged(monkeypatch):
    """真实 feed 的标题各自带「 - WSJ」/「 - Bloomberg.com」后缀，措辞本就不同。

    审核指出：原来那条跨站测试用"无后缀同标题"，现实中不存在 → 假哨兵。
    """
    def feed(url, timeout):
        if "wsj" in url:
            return _xml(["Nvidia says China chip orders resumed"])
        return _xml(["Nvidia tells investors China chip orders have resumed"])
    msgs = []
    monkeypatch.setattr(gnews, "_fetch", feed)
    r = gnews.fetch("us", warn=msgs.append)
    assert len(r["items"]) == 2 and r["dup_n"] == 0


def test_dup_keeps_freshest_and_records_also_seen(monkeypatch):
    """去重必须留最新那条，被丢的留痕（丢数据的一方不会抱怨）。"""
    def feed(url, timeout):
        return _xml(["Fed splits on rate path", "Fed splits on rate path"], ago_min=[240, 5])
    monkeypatch.setenv("GNEWS_SITES_US", "wsj.com")
    monkeypatch.setattr(gnews, "_fetch", feed)
    r = gnews.fetch("us", warn=lambda m: None)
    assert len(r["items"]) == 1 and r["dup_n"] == 1
    kept = r["items"][0]
    assert (time.time() - kept["ts"]) < 60 * 60, "留下的不是最新那条（旧条吞了新鲜条）"
    assert kept.get("also_seen"), "被合并的那条没留痕"


def test_reason_distinguishes_all_failed_all_stale_zero_items(monkeypatch):
    """调用方要能分辨该报哪句人话：不能全塞进一个 usable 布尔。"""
    def boom(url, timeout):
        raise OSError("down")
    monkeypatch.setattr(gnews, "_fetch", boom)
    assert gnews.fetch("us", warn=lambda m: None)["reason"] == "all_failed"

    # 注意：feed 按 URL 缓存（默认 TTL 60~300s），所以换 mock 之前必须清 _CACHE，
    # 否则拿到的是上一阶段的缓存（我第一版就在这条上红过一次——不是实现的错，
    # 但说明 TTL 这层必须写进注释，否则每个新测试都会踩）。
    gnews._CACHE.clear()

    def old(url, timeout):
        return _xml(["昨天的事"], ago_min=[400])
    monkeypatch.setattr(gnews, "_fetch", old)
    assert gnews.fetch("us", warn=lambda m: None)["reason"] == "all_stale"

    gnews._CACHE.clear()

    def empty(url, timeout):
        return "<?xml?><rss><channel></channel></rss>"
    monkeypatch.setattr(gnews, "_fetch", empty)
    r = gnews.fetch("us", warn=lambda m: None)
    assert r["reason"] == "zero_items" and r["usable"] is False


def test_link_to_google_itself_is_not_resolved(monkeypatch):
    """实测：Google 第一跳回自己域名（只多 hl/en）。旧实现当 resolved → 语义假。"""
    import urllib.error as UE
    import urllib.request as UR

    class _H:
        def __init__(self, loc):
            self._l = loc

        def get(self, k, default=None):
            return self._l if k == "Location" else default

    def fake_open(req, timeout=None):
        raise UE.HTTPError(req.full_url, 302, "Found", _H(
            "https://news.google.com/rss/articles/CBMi?hl=en-US&gl=US&ceid=US:en"), None)
    monkeypatch.setattr(UR, "build_opener",
                        lambda *a, **k: type("O", (), {"open": staticmethod(fake_open)}))
    it = {"link": "https://news.google.com/rss/articles/CBMi"}
    gnews.link_status(it, timeout=1)
    assert it.get("link_unresolved") is True and "link_resolved" not in it
    assert "news.google.com" in it.get("link_hops_to", "")


def test_link_to_publisher_is_resolved(monkeypatch):
    import urllib.error as UE
    import urllib.request as UR

    class _H:
        def __init__(self, loc):
            self._l = loc

        def get(self, k, default=None):
            return self._l if k == "Location" else default

    def fake_open(req, timeout=None):
        raise UE.HTTPError(req.full_url, 302, "Found",
                           _H("https://www.wsj.com/markets/xyz"), None)
    monkeypatch.setattr(UR, "build_opener",
                        lambda *a, **k: type("O", (), {"open": staticmethod(fake_open)}))
    it = {"link": "https://news.google.com/rss/articles/CBMi"}
    gnews.link_status(it, timeout=1)
    assert it.get("link_resolved") == "https://www.wsj.com/markets/xyz"


def test_default_sites_exclude_domains_measured_as_unusable(monkeypatch):
    """站点清单是按实测定的，别让后人凭印象加回来（加错不会报错，只会静默少数据）。

    2026-12-24 实测：hkej.com 100 条里 97 条标题塌成站点名（整站不可用）；
    thestandard.com / hkcd.com / ejinsight.com 在 Google News 索引 0 条
    ——写进清单只会造出「配了 5 个源、实际只有 3 个」的假象。
    """
    # 走 sites() 这个**真入口**：DEFAULT_SITES 存的是逗号字符串，
    # 对它直接 set() 会拆成字符集合，断言就变成必然为真的假哨兵（我自己就踩过）。
    # 必须显式清掉 env：sites() 优先读 GNEWS_SITES_*，而本文件的 autouse fixture
    # 每次都设了它 → 不清就等于测的是 env 覆盖路径，**默认清单写错也不会红**
    # （第一版就是这么绿的，是我加回 hkej.com 做变异才暴露）。
    monkeypatch.delenv("GNEWS_SITES_HK", raising=False)
    monkeypatch.delenv("GNEWS_SITES_US", raising=False)
    hk, us = gnews.sites("hk"), gnews.sites("us")
    assert hk and us, "清掉 env 后取不到默认清单 = 测的还是别的东西"
    for bad in ("hkej.com", "thestandard.com", "hkcd.com", "ejinsight.com", "seekingalpha.com"):
        assert bad not in hk, bad
        assert bad not in us, bad
    assert "scmp.com" in hk and {"wsj.com", "bloomberg.com"} <= set(us)
    assert all("." in s and " " not in s for s in hk + us)   # 清单形状：纯域名、无空格
