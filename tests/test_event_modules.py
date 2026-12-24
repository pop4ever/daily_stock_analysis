# -*- coding: utf-8 -*-
"""src/event 的单元测试（无网络：LLM/akshare/隧道全部注入或隔离）。"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_live_llm(monkeypatch):
    monkeypatch.setenv("EVENT_GATE_OFF", "1")  # 门默认关：旧测试测链路，门由专门测试测
    """离线测试一律关掉方向复核的外呼。

    不是图快（虽然确实从 41.9s 回到 1s）：开着的话 screen 测试会真打 LiteLLM，
    返回值不可控 → 断言随机飘，而且把外网依赖混进了阻塞门。
    需要测接线的那条自己显式打开。
    """
    monkeypatch.setenv("EVENT_DIR_RECHECK", "0")


@pytest.fixture(autouse=True)
def _isolate_telemetry(monkeypatch, tmp_path):
    """单元测试一律不许往仓库 data/event_picks.jsonl 写——那是真实证据台账，
    混进假样本后验校准就会被污染。"""
    monkeypatch.setenv("EVENT_TELEMETRY_PATH", str(tmp_path / "telemetry.jsonl"))

from src.event.discovery import merge_news_items, norm_title, parse_ts
from src.event.llm import extract_json
from src.event.mapping import (
    candidates_from_map,
    classify_board_code,
    coarse_filter,
    sort_picks,
)


# ---------- discovery ----------
def test_norm_title_strips_punct_and_prefix():
    assert norm_title("【23家企业获认证】财联社12月22日电") == "23家企业获认证财联社12月22日电"[:30]
    assert norm_title("  A股 大涨！ ") == "A股大涨"
    assert norm_title("") == ""
    assert norm_title(None) == ""


def test_parse_ts_formats():
    assert parse_ts("2026-12-22 16:02:31") is not None
    assert parse_ts("2026-12-22 16:02") is not None
    assert parse_ts("16:02:31") is None  # 只有时刻（无日期）应判不可解析
    assert parse_ts("") is None
    assert parse_ts("garbage") is None


def test_merge_news_items_dedups_across_sources():
    items = [
        {"title": "工信部发布X政策", "content": "abc", "time": "t", "sources": ["财联社"]},
        {"title": "【工信部发布X政策】！", "content": "def", "time": "t", "sources": ["东财"]},
        {"title": "工信部发布X政策？", "content": "def2", "time": "t", "sources": ["富途"]},
        {"title": "完全另一条", "content": "x", "time": "t", "sources": ["同花顺"]},
    ]
    merged = merge_news_items(items)
    assert len(merged) == 2
    by_title = {m["title"]: m for m in merged}
    # 同键不同源 → 并入第一条的 sources
    assert by_title["工信部发布X政策"]["sources"] == ["财联社", "东财", "富途"]
    assert by_title["完全另一条"]["sources"] == ["同花顺"]


# ---------- llm.extract_json ----------
def test_extract_json_variants():
    assert extract_json('{"a":1}') == {"a": 1}
    assert extract_json('```json\n{"a":1}\n```') == {"a": 1}
    assert extract_json('结果如下：\n{"a":1}\n以上') == {"a": 1}
    # 括号在字符串里也要配平（spike 踩过的边界）
    assert extract_json('{"a":"x}{y","b":[1,2]}尾字') == {"a": "x}{y", "b": [1, 2]}
    # 首字符不是括号（前缀是文字）也要能找到
    assert extract_json('好的 {"k":"v"}') == {"k": "v"}
    assert extract_json("我拒绝输出 JSON") is None
    assert extract_json("") is None


# ---------- mapping ----------
def test_classify_board_code():
    assert classify_board_code("880522.SH") == "concept"
    assert classify_board_code("880952.SH") == "concept"
    assert classify_board_code("881319.SH") == "industry"
    assert classify_board_code("880207.SH") == "region"
    assert classify_board_code("880081.SH") == "special"
    assert classify_board_code("bad") == "other"


def test_candidates_from_map_union_and_dedup():
    boards_map = {
        "低空经济": {"code": "880522.SH", "kind": "concept", "stocks": [
            {"code": "000030.SZ", "name": "富奥股份"},
            {"code": "000063.SZ", "name": "中兴通讯"},
        ]},
        "特高压": {"code": "880454.SH", "kind": "concept", "stocks": [
            {"code": "000063.SZ", "name": "中兴通讯"},  # 跨板块重复
        ]},
    }
    cands = candidates_from_map(["低空经济", "特高压"], boards_map)
    assert {c["code"] for c in cands} == {"000030", "000063"}
    zte = next(c for c in cands if c["code"] == "000063")
    assert zte["boards"] == ["低空经济", "特高压"]


def test_coarse_filter_batches_and_protagonist_exempt():
    cands = [{"code": f"{600000 + i:06d}", "name": f"股{i}", "boards": ["X概念"]}
             for i in range(250)]
    prot = {"code": "300265", "name": "通光线缆", "boards": ["事件主体"]}
    cands.append(prot)
    calls = []

    def fake_llm(prompt, max_tokens):
        calls.append(prompt)
        import re
        codes = re.findall(r"- (\d{6}) ", prompt)
        return {"keep": codes[:1]}  # 每批只保留第一只

    kept = coarse_filter({"event_summary": "e", "direction": "利好"}, cands,
                         batch=120, target=60, llm_json=fake_llm)
    assert len(calls) == 3  # 251 只 / 120 = 3 批
    assert len(kept) == 4   # 3 批各留 1 + 事件主体豁免
    assert any(c["code"] == "300265" for c in kept)


def test_coarse_filter_multi_round_convergence():
    # 460 只、target=8：第 1 轮 4 批×每批预算2=8 只，收敛即停
    cands = [{"code": f"{600000 + i:06d}", "name": f"股{i}", "boards": ["X"]}
             for i in range(460)]
    rounds = []

    def fake_llm(prompt, max_tokens):
        import re
        codes = re.findall(r"- (\d{6}) ", prompt)
        rounds.append(len(codes))
        return {"keep": codes[:2]}
    kept = coarse_filter({"event_summary": "e"}, cands, batch=120, target=8,
                         llm_json=fake_llm)
    assert len(rounds) == 4 and len(kept) == 8


from src.event.llm import repair_truncated  # noqa: E402


def test_repair_truncated_json():
    # 打分回包在 picks 中途被截断：补闭合后应可解析
    cut = '{"picks":[{"code":"000030","score":88,"direction":"利好"},{"code":"000063","score":8'
    fixed = repair_truncated(cut)
    import json
    d = json.loads(fixed)
    assert d["picks"][0]["code"] == "000030"
    assert d["picks"][1]["score"] == 8
    # 截断在字符串中间 → 补引号
    assert json.loads(repair_truncated('{"a":"ab')) == {"a": "ab"}


def test_coarse_filter_small_pool_passthrough():
    cands = [{"code": "000001", "name": "a", "boards": ["X"]}]
    assert coarse_filter({"event_summary": "e"}, cands, llm_json=lambda p, m: {}) == cands


def test_sort_picks_victims_last():
    picks = [
        {"code": "A", "score": 60, "direction": "利空"},
        {"code": "B", "score": 90, "direction": "利好"},
        {"code": "C", "score": 95, "direction": "利空"},
        {"code": "D", "score": 70, "direction": "中性"},
    ]
    order = [p["code"] for p in sort_picks(picks)]
    assert order[0] == "B"      # 受益侧最高分
    assert order[1] == "D"
    assert set(order[2:]) == {"A", "C"}  # 受损侧垫底，按分排


def test_sort_picks_dedup_is_caller_duty():
    # 去重发生在 score()（按码见一次留一次），sort_picks 本身不去重——这里只钉语义
    picks = [{"code": "A", "score": 1, "direction": "利好"}]
    assert len(sort_picks(picks)) == 1


# ---------- api（Phase 3） ----------
from src.event.api import event_context_markdown, save_event_context  # noqa: E402


def _fake_ctx():
    return {
        "event": {"event_summary": "揖斐电产能售罄", "category": "产品", "direction": "利好",
                  "news_items": [
                      {"time": "2026-12-22 16:45:10", "sources": ["财联社", "东财"],
                       "title": "揖斐电：2035年产能接近售罄",
                       "content": "英伟达核心基板供应商揖斐电表示AI基板产能已被预订至2035年。"},
                  ],
                  "priced_tier": "未定价", "tradeability": 85,
                  "why_beneficiary": "载板需求验证", "why_victim": ""},
        "screen": {"source": "TDX快照", "boards": ["PCB概念"],
                   "n_cands": 60,
                   "picks": [
                       {"code": "002938", "name": "鹏鼎控股", "score": 95,
                        "direction": "利好", "link_type": "核心受益",
                        "logic": "主营含'IC封装基板'", "boards": ["PCB概念"],
                        "event_role": "事件主体",
                        "comp": {"total": 78.0, "parts": {"证据": 20, "主营核心度": 13,
                                                          "环节受益": 22, "直接性": 16},
                                 "unstable": True, "no_evidence": False},
                        "anchor_verified": {"verified": True, "anchor": "IC封装基板",
                                            "core_tier": "主营首位"},
                        "benefit_raw": [85, 72, 74], "benefit_median": 74.0,
                        "benefit_spread": 13, "n_samples": 3, "n_runs": 3,
                        "rank_note": "基板收入占比最高"},
                       {"code": "002916", "name": "深南电路", "score": 90,
                        "direction": "利好", "link_type": "核心受益",
                        "logic": "主营含'封装基板'", "boards": ["PCB概念"]},
                   ],
                   "prots_missing": [{"code": "300265", "name": "通光线缆"}]},
    }


def test_event_context_markdown_structure():
    md = event_context_markdown(_fake_ctx())
    assert md.startswith("# 🎯 事件驱动选股")
    # 顺序：新闻(带来源+时间) → 分析 → 标的（用户 2026-12-22 版式要求）
    i_news = md.index("## 📰 事件新闻")
    i_ana = md.index("## 🧭 新闻分析")
    i_pick = md.index("## 🎯 事件标的")
    assert i_news < i_ana < i_pick
    assert "【财联社/东财｜12-22 16:45】" in md      # 来源+时间展示
    assert "产能已被预订至2035年" in md               # 新闻原文引用
    assert "**事件**：揖斐电产能售罄" in md            # 规范化摘要进分析节
    assert "🎯事件主体" in md
    assert "鹏鼎控股（002938）" in md
    assert "关联 78" in md                            # 显示合成分，不是模型单次分
    # 2026-12-23 版式：5 只要开门见山（一眼版在新闻之前），详讲每只带四级标题
    assert "## 🎯 本轮标的（一眼版）" in md
    assert md.index("本轮标的（一眼版）") < md.index("## 📰 事件新闻")
    assert "#### ① 鹏鼎控股（002938）" in md
    assert "构成：证据 20 + 主营核心度 13 + 环节受益 22 + 直接性 16" in md
    assert '证据："IC封装基板" 逐字命中主营首位' in md
    assert "受益分中位 74.0（3 次 85/72/74，极差 13，⚠️位次不稳）" in md
    # 只在部分采样里出现的股票必须显式标覆盖率（榜单进出比极差更危险）
    ctx2 = _fake_ctx()
    ctx2["screen"]["picks"][0].update({"n_samples": 1, "n_runs": 3,
                                       "benefit_raw": [85], "benefit_spread": 0})
    md2 = event_context_markdown(ctx2)
    assert "1/3 次采样出现" in md2 and "⚠️位次不稳" in md2
    assert "## 📐 分数口径" in md and "EVENT_MIN_MCAP_YI" in md  # 口径与门槛写进卡片
    assert "未进 Top" in md          # prots_missing 警示
    assert "受益逻辑" in md and "受损逻辑" not in md


def test_event_context_markdown_no_news_fallback():
    ctx = _fake_ctx()
    ctx["event"]["news_items"] = []
    md = event_context_markdown(ctx)
    assert "裁决未回传原文行" in md      # 降级说明而非空缺
    assert "新闻分析" in md              # 后续结构完整


def test_save_event_context(tmp_path):
    import json, os
    path = save_event_context(_fake_ctx(), str(tmp_path))
    assert os.path.exists(path) and "event_context_" in path
    body = open(path, encoding="utf-8").read()
    assert "事件驱动选股" in body and "原始 JSON" in body
    j = body.split("```json")[1].split("```")[0]
    d = json.loads(j)
    assert d["event"]["event_summary"] == "揖斐电产能售罄"
    assert d["picks"][0]["code"] == "002938"


# ---------- state（盘中自动探测去重） ----------
from src.event.state import (  # noqa: E402
    TTL_SECONDS, event_fingerprint, is_pushed, mark_pushed,
)


def test_event_fingerprint_normalization():
    a = event_fingerprint({"event_summary": "源杰科技：收到约24.6亿元大功率激光器芯片订单"})
    b = event_fingerprint({"event_summary": "源杰科技 收到约24.6亿元 大功率激光器芯片订单！"})
    c = event_fingerprint({"event_summary": "完全不同的事件"})
    assert a == b, "标点/空白不同应同指纹"
    assert a != c
    assert len(a) == 12


def test_state_mark_and_ttl(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    fp = "abc123def456"
    assert is_pushed(fp, str(p)) is False
    mark_pushed(fp, str(p), now=1000.0)
    assert is_pushed(fp, str(p), now=1001.0) is True
    assert is_pushed(fp, str(p), now=1000.0 + TTL_SECONDS + 1) is False
    # mark 时顺手清理过期
    mark_pushed("zzz", str(p), now=1000.0 + TTL_SECONDS + 2)
    import json
    d = json.loads(p.read_text())
    assert fp not in d and "zzz" in d


def test_state_missing_file_is_empty(tmp_path):
    assert is_pushed("nope", str(tmp_path / "missing.json")) is False


def test_run_event_probe_skips_pushed_rank(monkeypatch):
    """排名 1 已推送过 → 翻到排名 2；映射只对未推过的事件做。"""
    import src.event.api as api
    from src.event.state import event_fingerprint

    calls = {"adjudicate": [], "screen": []}

    def fake_fetch(hours, warn):
        return [{"time": "2026-12-22 10:00", "sources": ["财联社"],
                 "title": "x", "content": "y"}]

    def fake_adjudicate(news, rank=1, excludes=None):
        calls["adjudicate"].append((rank, list(excludes or [])))
        return {"event_summary": f"事件{rank}", "news_items": []}

    def fake_screen(event, top=5, min_cands=8, warn=print):
        calls["screen"].append(event["event_summary"])
        return {"picks": [{"code": "000001", "name": "平安银行", "score": 80,
                           "logic": "x", "direction": "利好", "link_type": "直接受益"}],
                "source": "TDX", "boards": [], "n_cands": 10}

    monkeypatch.setattr(api, "fetch_news", fake_fetch)
    monkeypatch.setattr(api, "adjudicate", fake_adjudicate)
    monkeypatch.setattr(api, "mapping_screen", fake_screen)

    pushed_summaries = {"事件1"}
    ctx = api.run_event_probe(
        hours=6, top=5,
        is_pushed=lambda ev: ev.get("event_summary") in pushed_summaries,
        warn=lambda m: None)
    assert ctx is not None and ctx["event"]["event_summary"] == "事件2"
    assert calls["adjudicate"][0] == (1, [])
    assert calls["adjudicate"][1][0] == 2
    assert "事件1" in calls["adjudicate"][1][1]      # 已排名 1 进排除列表
    assert calls["screen"] == ["事件2"]             # 已推过的没做映射打分


def test_run_event_probe_all_pushed_returns_none(monkeypatch):
    import src.event.api as api
    from src.event.state import event_fingerprint

    def fake_fetch(hours, warn):
        return [{"time": "t", "sources": ["s"], "title": "t", "content": "c"}]

    monkeypatch.setattr(api, "fetch_news", fake_fetch)
    monkeypatch.setattr(api, "adjudicate",
                        lambda news, rank=1, excludes=None: {"event_summary": f"事件{rank}"})
    monkeypatch.setattr(api, "mapping_screen", lambda *a, **k: {"picks": [{"code": "1"}]})
    ctx = api.run_event_probe(hours=6, top=5, max_ranks=2,
                              is_pushed=lambda ev: True, warn=lambda m: None)
    assert ctx is None


def test_state_fuzzy_dedup_title_and_summary(tmp_path):
    """同一事件两次裁决措辞不同 → 仍判已推送（靠标题交集 / 摘要相似度）。"""
    p = tmp_path / "state.json"
    ev1 = {"event_summary": "美国国会通过收紧对华AI芯片出口管制法案，导致英伟达、AMD等美股芯片股盘前大跌",
           "news_items": [{"title": "盘前期权异动：英伟达盘前下跌5.2%，现最高成交额的看跌期权涨跌幅为+860%"},
                          {"title": "盘前期权异动：闪迪盘前下跌5.8%"}]}
    ev2 = {"event_summary": "美国国会通过收紧对华AI芯片出口管制法案，导致美股半导体板块盘前大跌，英伟达、AMD等跌超5%",
           "news_items": [{"title": "盘前期权异动：英伟达盘前下跌5.2%，现最高成交额的看跌期权涨跌幅为+860%"},
                          {"title": "阿斯麦美股盘前跌超5%"}]}
    # 同一事件但被引的首条新闻换了 → 指纹不同，靠摘要相似度(0.66)兜底
    ev2b = {"event_summary": "美国国会通过收紧对华AI芯片出口管制法案，导致美股半导体板块盘前大跌，英伟达、AMD等跌超5%",
            "news_items": [{"title": "阿斯麦美股盘前跌超5%"}]}
    ev3 = {"event_summary": "源杰科技收到约24.6亿元大功率激光器芯片订单",
           "news_items": [{"title": "源杰科技：收到约24.6亿元大功率激光器芯片订单"}]}
    assert event_fingerprint(ev1) != event_fingerprint(ev2b)  # 首条标题不同 → 指纹不同
    assert is_pushed(ev1, str(p)) is False
    mark_pushed(ev1, str(p))
    assert is_pushed(ev1, str(p)) is True
    assert is_pushed(ev2, str(p)) is True     # 首条标题相同 → 指纹命中
    assert is_pushed(ev2b, str(p)) is True    # 标题换了 → 摘要相似度 0.66 兜底
    assert is_pushed(ev3, str(p)) is False    # 别的事件不受影响


def test_feishu_card_drops_markdown_fallback_regression():
    """回归锁：飞书 Card 2.0 只渲染 viewmodel 结构字段，markdown_fallback 会被丢弃。

    2026-12-22 事故：事件块被塞进 combined_content（=viewmodel.markdown_fallback），
    日志报 "Sent merged notification"、artifact 里事件 markdown 也齐全，但飞书群里
    根本没有事件卡片——本测试钉住这个坑，事件块必须独立发一条消息。
    """
    from src.services.feishu_card_builder import build_feishu_cards_v2
    from src.services.report_viewmodel import DashboardReportViewModel

    vm = DashboardReportViewModel(
        report_date="2026-12-22", generated_at="20:54", report_language="zh",
        title="个股决策仪表盘", single_stock=False, summary_only=False,
        total=1, buy_count=0, hold_count=1, sell_count=0, alert_count=0,
        stocks=(), market_status_line="", models_used=(), disclaimer="测试",
        markdown_fallback="SENTINEL_事件新闻_绝不该出现在卡片里",
    )
    cards = build_feishu_cards_v2(
        vm, web_url="https://open.feishu.cn/hook/x", keyword="股票", max_card_bytes=30000)
    assert cards and "SENTINEL_事件新闻" not in str(cards)


def test_pick_news_items_prefers_fact_over_price_reaction():
    """裁决回传的全是行情反应行 → 用摘要关键词回捞陈述事实的那条。

    2026-12-22 实测：模型把"盘前期权异动：英伟达盘前下跌5.2%"当事件原文，
    而真新闻（财联社"美出口管制新规拖累AI硬件股"）就在同一条流里。
    """
    from src.event.discovery import _pick_news_items

    news = [
        {"title": "盘前期权异动：英伟达盘前下跌5.2%", "content": "成交量159张",
         "sources": ["富途"], "time": "t"},
        {"title": "盘前期权异动：闪迪盘前下跌5.8%", "content": "x",
         "sources": ["富途"], "time": "t"},
        {"title": "美股盘前要闻一览：美出口管制新规拖累AI硬件股", "content": "出口管制",
         "sources": ["财联社"], "time": "t"},
    ]
    got = _pick_news_items(news, [1, 2], "美国出口管制新规拖累AI硬件股盘前大跌")
    assert len(got) == 1 and got[0]["sources"] == ["财联社"]


def test_pick_news_items_keeps_non_reactive_choices():
    from src.event.discovery import _pick_news_items
    news = [
        {"title": "源杰科技：收到约24.6亿元订单", "content": "公告", "sources": ["东财"], "time": "t"},
        {"title": "某股涨停", "content": "y", "sources": ["富途"], "time": "t"},
    ]
    got = _pick_news_items(news, [1, 2], "源杰科技收到大额订单")
    assert [n["sources"][0] for n in got] == ["东财"]   # 丢掉行情行，保留事实行


def test_pick_news_items_falls_back_when_nothing_better():
    from src.event.discovery import _pick_news_items
    news = [{"title": "A股涨停", "content": "x", "sources": ["富途"], "time": "t"}]
    got = _pick_news_items(news, [1], "毫不相关的摘要文字")
    assert got and got[0]["title"] == "A股涨停"          # 宁可不完美也不给空


def test_pick_news_items_digest_line_is_not_reactive():
    """"要闻一览"标题是事实、正文必然引用涨跌幅 → 不能按正文误判成行情行。"""
    from src.event.discovery import _pick_news_items
    news = [
        {"title": "美股盘前要闻一览：美出口管制新规拖累AI硬件股",
         "content": "英伟达跌超5%，闪迪下跌5.8%，主力资金净流出", "sources": ["财联社"], "time": "t"},
        {"title": "盘前期权异动：英伟达盘前下跌5.2%", "content": "x", "sources": ["富途"], "time": "t"},
    ]
    got = _pick_news_items(news, [1, 2], "美出口管制新规拖累AI硬件股")
    assert [n["sources"][0] for n in got] == ["财联社"]


def test_news_link_line_multi_source_and_search_fallback():
    """多源各一条原文链接；财联社这类无链接字段的源给检索兜底并标明是搜索。"""
    from src.event.api import _news_link_line

    md = _news_link_line({"sources": ["东财", "同花顺"], "title": "T",
                          "links": [{"source": "东财", "url": "https://em.com/a.html"},
                                    {"source": "同花顺", "url": "https://ths.com/b.shtml"}]})
    assert "[东财](https://em.com/a.html)" in md and "[同花顺](https://ths.com/b.shtml)" in md

    fb = _news_link_line({"sources": ["财联社"], "title": "美出口管制新规拖累AI硬件股", "links": []})
    assert "在财联社搜索原文" in fb and "cls.cn/searchPage" in fb
    assert "https" in fb

    assert _news_link_line({"sources": ["未知源"], "title": "T", "links": []}) == ""


def test_merge_news_items_accumulates_links():
    from src.event.discovery import merge_news_items
    got = merge_news_items([
        {"time": "t", "title": "同一条新闻", "content": "c", "sources": ["财联社"], "url": ""},
        {"time": "t", "title": "同一条新闻", "content": "c", "sources": ["东财"],
         "url": "https://em.com/x.html"},
    ])
    assert len(got) == 1
    assert got[0]["sources"] == ["财联社", "东财"]
    assert got[0]["links"] == [{"source": "东财", "url": "https://em.com/x.html"}]
    assert got[0]["url"] == "https://em.com/x.html"


def test_markdown_includes_why_section_and_rank_note():
    ctx = _fake_ctx()
    ctx["screen"]["why_these_stocks"] = "①事件→载板→谁收钱；②这几只主营均含封装基板；③纯 PCB 无基板的落选（如某纯板厂）。"
    ctx["screen"]["picks"][0]["rank_note"] = "主营直接含 IC 封装基板，比第二名更贴事件产品"
    md = event_context_markdown(ctx)
    assert "## 🧲 为什么是这 2 只" in md
    assert md.index("## 🧭 新闻分析") < md.index("## 🧲 为什么是这 2 只") < md.index("## 🎯 事件标的")
    assert "③纯 PCB 无基板的落选" in md
    assert "排位：主营直接含 IC 封装基板" in md


def test_markdown_omits_optional_sections_when_absent():
    """可选节（为什么/失效条件/构成/排位）缺字段就整节不出现，不留空标题。"""
    ctx = _fake_ctx()
    ctx["event"]["news_items"] = []                    # 无新闻 → 走降级摘要
    for p in ctx["screen"]["picks"]:
        for k in ("comp", "anchor_verified", "benefit_raw", "benefit_median",
                  "benefit_spread", "n_samples", "rank_note"):
            p.pop(k, None)
    md = event_context_markdown(ctx)
    assert "裁决未回传原文行" in md
    assert "🧲" not in md and "🚩" not in md
    assert "构成：" not in md and "排位：" not in md
    assert "## 📐 分数口径" in md        # 口径解释显示的分，恒定出现


# ---------- 打分可复核化（证据验真 / 采样中位 / 合成） ----------
def test_verify_anchor_verbatim_and_position():
    from src.event.mapping import verify_anchor
    mb = "IC封装基板、高端HDI印制电路板的研发、生产和销售"
    ok = verify_anchor("IC封装基板", mb)          # 开头 → 主营首位
    assert ok["verified"] and ok["core_tier"] == "主营首位" and ok["core_score"] == 1.0
    tail = verify_anchor("印制电路板", mb)
    assert tail["verified"] and tail["core_score"] < ok["core_score"]   # 越靠后越不核心
    bad = verify_anchor("光模块", mb)          # 板块名/编造词 → 不通过
    assert bad["verified"] is False and bad["core_score"] == 0.0
    assert verify_anchor("", mb)["verified"] is False


def test_median_of_抗单次跑偏():
    from src.event.mapping import median_of
    assert median_of([85, 72, 74]) == 74
    assert median_of([95, 20, 90]) == 90      # 均值会被 20 拉到 68
    assert median_of([70]) == 70 and median_of([]) == 0.0


def test_composite_no_evidence_zeroes_evidence_parts():
    from src.event.mapping import composite_pick
    p = {"anchor_verified": {"verified": False, "core_score": 0.0},
         "benefit_median": 95.0, "benefit_spread": 0,
         "boards": ["PCB概念"], "event_role": "事件主体"}
    c = composite_pick(p)
    assert c["no_evidence"] and c["parts"]["证据"] == 0 and c["parts"]["主营核心度"] == 0
    assert c["parts"]["环节受益"] == 28.5
    assert c["parts"]["直接性"] == 16.0      # 点名 12 + 命中 1 个板块 4
    assert c["total"] == 44.5        # 模型给 95 也带不动没证据的票


def test_deep_dive_failure_returns_empty(monkeypatch):
    """环节定位失败必须返回空、不得抛出去带崩事件模式。"""
    from src.event import mapping as M
    def boom(*a, **k):
        raise RuntimeError("llm down")
    monkeypatch.setattr(M, "chat_json", boom)
    out = M.deep_dive({"event_summary": "e"}, [{"code": "002938", "name": "x",
                                                "main_business": "y", "boards": []}],
                      warn=lambda m: None)
    assert out == {}


def test_deep_dive_parses_and_keeps_only_known_codes(monkeypatch):
    from src.event import mapping as M
    def fake(prompt, **kw):
        return {"money_flow": "钱先到载板环节",
                "picks": [{"code": "002938", "chain": "上游零部件",
                           "chain_why": "主营含封装基板", "stage_role": "吃铲子"},
                          {"code": "999999", "chain": "编的", "chain_why": "x",
                           "stage_role": "吃矿"}],
                "falsify": ["若基板涨价传导中断则失效", "", "   "]}
    monkeypatch.setattr(M, "chat_json", fake)
    out = M.deep_dive({"event_summary": "e"}, [{"code": "002938", "name": "x",
                                                "main_business": "y", "boards": []}],
                      warn=lambda m: None)
    assert out["money_flow"] == "钱先到载板环节"
    assert set(out["tags"]) == {"002938"}          # 编造代码不进卡
    assert out["falsify"] == ["若基板涨价传导中断则失效"]


def test_markdown_renders_deepdive_sections():
    ctx = _fake_ctx()
    ctx["screen"]["deep_dive"] = {
        "money_flow": "订单先落到具备量产载板产能的环节",
        "tags": {"002938": {"chain": "上游零部件", "chain_why": "主营含封装基板",
                            "stage_role": "吃铲子"}},
        "falsify": ["若英伟达改自研载板则失效", "若基板报价环比转跌则失效"]}
    md = event_context_markdown(ctx)
    assert "💰 钱先到哪个环节" in md and "上游零部件·吃铲子" in md
    assert "## 🚩 什么会让我们错" in md and "英伟达改自研载板" in md
    assert "卡位：主营含封装基板" in md


# ---------- 估值/市值双源（valuation） ----------
import json  # noqa: E402
import os  # noqa: E402
import pathlib  # noqa: E402
import sys  # noqa: E402
from src.event import valuation as V  # noqa: E402


def test_code_mapping_marks_non_a_share_and_bj():
    assert V.to_tdx_code("600938") == "600938.SH"
    assert V.to_tdx_code("002938") == "002938.SZ"
    assert V.to_tdx_code("832566") == "832566.BJ"
    assert V.to_tdx_code("hk00700") is None and V.to_tdx_code("AAPL") is None
    assert V.to_tdx_code("2330.TW") is None
    assert V.to_tx_code("688498") == "sh688498"


def _tx_payload(entries):
    """按实测索引造腾讯报文（44=流通市值亿、45=总市值亿，别和网上教程的标反版混）。"""
    lines = []
    for tx, name, price, pe_ttm, pe_static, pb, fmc, tmc, ts in entries:
        f = [""] * 60
        f[V.TX_NAME], f[V.TX_PRICE], f[V.TX_TIME] = name, price, ts
        f[V.TX_PE_TTM], f[V.TX_PE_STATIC], f[V.TX_PB] = pe_ttm, pe_static, pb
        f[V.TX_FLOAT_MCAP], f[V.TX_TOTAL_MCAP] = fmc, tmc
        lines.append(f'v_{tx}="' + "~".join(f) + '"')
    return ";".join(lines).encode("gbk")


class _Resp:
    def __init__(self, body):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fetch_tencent_parses_measured_indexes(monkeypatch):
    body = _tx_payload([("sh600938", "中国海油", "30.18", "10.30", "9.03", "1.69",
                         "902.38", "14344.54", "20261222161452"),
                        ("bj832566", "梓橦宫", "17.37", "30.53", "34.33", "2.90",
                         "19.51", "25.27", "20261222090000")
                        ]) + b';v_sz000001="a~b~c"'   # 字段不足的残缺行：必须丢弃，不能当 0 用
    monkeypatch.setattr(V.urllib.request, "urlopen", lambda req, timeout=0: _Resp(body))
    got = V.fetch_tencent(["600938", "832566", "000001"])
    assert set(got) == {"600938", "832566"}      # 短报文丢弃而不是当 0 处理
    cno = got["600938"]
    assert cno["pe_ttm"] == 10.30 and cno["pb"] == 1.69
    assert cno["float_mcap_yi"] == 902.38 and cno["mcap_yi"] == 14344.54
    assert cno["asof"] == "20261222" and cno["src"] == "腾讯"


def test_fetch_valuation_merges_per_field(monkeypatch):
    """TQ 有股息率/北交所缺数 → 逐字段补洞，不整只覆盖。"""
    monkeypatch.setattr(V, "fetch_tdx", lambda codes, warn=None: {
        "600938": {"pe_ttm": 10.13, "pe_dyn": 9.03, "pb": 1.69, "dy_ratio": 4.35,
                   "mcap_yi": 14344.54, "float_mcap_yi": 902.38,
                   "mainbiz": "油气销售", "asof": "20261222", "src": "TQ Local"}})
    monkeypatch.setattr(V, "fetch_tencent", lambda codes, warn=None: {
        "600938": {"pe_ttm": 10.30, "pb": 1.69, "mcap_yi": 14344.54,
                   "float_mcap_yi": 902.38, "asof": "20261222", "src": "腾讯"},
        "832566": {"pe_ttm": 30.53, "pb": 2.90, "mcap_yi": 25.27,
                   "float_mcap_yi": 19.51, "asof": "20261222", "src": "腾讯"}})
    m = V.fetch_valuation(["600938", "832566"], warn=lambda m: None)
    assert m["600938"]["pe_ttm"] == 10.13          # 主源优先，不被备源覆盖
    assert m["600938"]["dy_ratio"] == 4.35          # 备源没有的字段保留
    assert m["600938"]["mainbiz"] == "油气销售"
    # 腾讯一个字段都没补上 → src 不许写 "TQ Local+腾讯"（原先无条件拼双源，卡片在说假话）
    assert m["600938"]["src"] == "TQ Local"
    assert m["832566"]["src"] == "腾讯"             # 北交所只有备源有数
    # 字段级来源：两源 PE 口径不同，混进同一个桶就是两种估计量取平均
    assert m["600938"]["prov"]["pe_ttm"] == {"src": "TQ Local", "asof": "20261222"}
    assert m["832566"]["prov"]["pe_ttm"]["src"] == "腾讯"


def test_valuation_unavailable_does_not_drop(monkeypatch):
    monkeypatch.setattr(V, "fetch_tdx", lambda codes, warn=None: {})
    monkeypatch.setattr(V, "fetch_tencent", lambda codes, warn=None: {})
    warns = []
    m = V.fetch_valuation(["600938"], warn=warns.append)
    assert m == {} and any("不可用" in w for w in warns)
    picks = [{"code": "600938", "name": "x"}]
    assert V.apply_to_picks(picks, m, warn=lambda m: None) == picks
    assert picks[0]["val_missing"] is True          # 缺失要标出来，不能当通过


def test_mcap_gate_drops_only_on_real_number(monkeypatch):
    monkeypatch.setenv("EVENT_MIN_MCAP_YI", "30")
    monkeypatch.delenv("EVENT_PE_MAX", raising=False)
    picks = [{"code": "832566", "name": "小盘"}, {"code": "600938", "name": "大盘"},
             {"code": "688498", "name": "亏损"}]
    val = {"832566": {"mcap_yi": 25.27, "pe_ttm": 30.53},
           "600938": {"mcap_yi": 14344.54, "pe_ttm": 10.13}}   # 688498 无数据
    kept = V.apply_to_picks(picks, val, warn=lambda m: None)
    assert [p["code"] for p in kept] == ["600938", "688498"]
    d = [p for p in picks if p.get("dropped_reason")][0]
    assert "25.27" in d["dropped_reason"] and d["code"] == "832566"


def test_pe_gate_off_by_default_and_ignores_negative_pe(monkeypatch):
    monkeypatch.delenv("EVENT_PE_MAX", raising=False)
    monkeypatch.setenv("EVENT_MIN_MCAP_YI", "0")
    picks = [{"code": "1", "name": "高PE"}, {"code": "2", "name": "亏损"}]
    val = {"1": {"pe_ttm": 515.0, "mcap_yi": 900.0}, "2": {"pe_ttm": -12.0, "mcap_yi": 800.0}}
    assert len(V.apply_to_picks(picks, val, warn=lambda m: None)) == 2   # 默认不启用 PE 闸
    monkeypatch.setenv("EVENT_PE_MAX", "100")
    kept = V.apply_to_picks(picks, val, warn=lambda m: None)
    assert [p["code"] for p in kept] == ["2"]      # 负 PE（亏损）不用 PE 杀


def test_markdown_valuation_line_and_gate_note():
    ctx = _fake_ctx()
    ctx["screen"]["valuation"] = {"002938": {"pe_ttm": 28.0, "pe_dyn": 29.91, "pb": 2.79,
                                             "dy_ratio": 2.19, "mcap_yi": 976.15,
                                             "float_mcap_yi": 974.42, "asof": "20261222",
                                             "src": "TQ Local+腾讯"}}
    ctx["screen"]["picks"][0]["val"] = ctx["screen"]["valuation"]["002938"]
    ctx["screen"]["dropped_valuation"] = [
        {"code": "832566", "name": "梓橦宫", "reason": "总市值 25.27 亿 < 门槛 30 亿"}]
    md = event_context_markdown(ctx)
    assert "估值：28(TTM)｜29.91(动)｜2.79PB｜2.19%股息" in md   # 标签写法固定，防回归
    assert "28(TTM)" in md and "29.91(动)" in md and "2.79PB" in md
    assert "2.19%股息" in md and "总市值 976亿" in md and "流通 974亿" in md
    assert "TQ Local+腾讯，2026-12-22" in md
    assert "门槛剔除 梓橦宫（832566）：总市值 25.27 亿" in md
    assert "估值不可用" in md                        # 没取到的那只必须自己承认


def test_yi_unit_scaling():
    from src.event.api import _yi
    assert _yi(14344.54) == "1.43万亿" and _yi(976.15) == "976亿"
    assert _yi(25.27) == "25.3亿" and _yi(None) is None


def test_valuation_line_labels_loss_and_no_dividend():
    ctx = _fake_ctx()
    ctx["screen"]["picks"][0].update({"val": {"pe_ttm": -7.6, "pe_dyn": -18.31,
                                              "pb": 2.46, "dy_ratio": 0.0,
                                              "mcap_yi": 78.7, "asof": "20261222",
                                              "src": "TQ Local+腾讯"},
                                      "val_missing": False})
    md = event_context_markdown(ctx)
    assert "PE不适用(亏损)" in md and "-7.6" not in md      # 负 PE 不是「便宜」，要说明
    assert "无分红" in md and "0%股息" not in md


# ---------- 事件台账 + PE 门槛后验校准 ----------
def test_telemetry_records_picks_and_dropped(tmp_path, monkeypatch):
    """被门槛剔掉的也要记——否则攒出来的只有幸存者，校准结论必错。"""
    from src.event.telemetry import record, telemetry_path, build_records
    monkeypatch.setenv("EVENT_TELEMETRY_PATH", str(tmp_path / "picks.jsonl"))
    assert telemetry_path() == str(tmp_path / "picks.jsonl")
    screen = {"picks": [{"code": "600938", "name": "中国海油",
                         "comp": {"total": 72.5, "parts": {"证据": 20}, "unstable": False},
                         "benefit_median": 95.0, "benefit_spread": 0,
                         "n_samples": 3, "n_runs": 3,
                         "val": {"pe_ttm": 10.13, "pe_dyn": 9.03, "pb": 1.69,
                                 "dy_ratio": 4.35, "mcap_yi": 14344.54,
                                 "src": "TQ Local+腾讯", "asof": "20261222"}}],
              "deep_dive": {"tags": {"600938": {"chain": "上游材料设备",
                                                "stage_role": "吃矿"}}},
              "dropped_valuation": [{"code": "832566", "name": "梓橦宫",
                                     "dropped_reason": "总市值 25.27 亿 < 门槛 30 亿"}]}
    record({"event_summary": "油价上行", "category": "宏观"}, screen, warn=lambda m: None)
    import json as _json
    rows = [_json.loads(l) for l in
            open(str(tmp_path / "picks.jsonl"), encoding="utf-8").read().splitlines()]
    assert len(rows) == 2
    keep, drop = rows[0], rows[1]
    assert keep["dropped"] is False and drop["dropped"] is True
    assert drop["drop_reason"].startswith("总市值 25.27")
    assert keep["pe_ttm"] == 10.13 and keep["chain"] == "上游材料设备"
    assert keep["stage_role"] == "吃矿" and keep["comp_total"] == 72.5
    assert keep["event_summary"] == "油价上行" and keep["run_date"]

    # 再跑一轮要追加而不是覆盖（台账的价值就在跨轮累积）
    record({"event_summary": "另一事件"}, screen, warn=lambda m: None)
    assert len(open(str(tmp_path / "picks.jsonl"), encoding="utf-8").readlines()) == 4


def test_telemetry_failure_does_not_break_run(tmp_path, monkeypatch):
    from src.event.telemetry import record
    monkeypatch.setenv("EVENT_TELEMETRY_PATH", str(tmp_path / "no" / "such" / "dir" / "x.jsonl"))
    (tmp_path / "no").mkdir()
    os.chmod(str(tmp_path / "no"), 0o500)          # 只读目录 → 写入必失败
    try:
        warns = []
        assert record({"event_summary": "e"}, {"picks": [{"code": "1"}]},
                      warn=warns.append) == ""
        assert any("失败" in w for w in warns)
    finally:
        os.chmod(str(tmp_path / "no"), 0o700)


def test_pe_bucket_edges_and_fwd_window_guard(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "epc", str(pathlib.Path(__file__).resolve().parents[1] / "scripts" / "event_pe_calibration.py"))
    epc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(epc)
    assert epc.pe_bucket(-7.6) == "PE≤0(亏损)"
    assert epc.pe_bucket(0.0) == "PE≤0(亏损)"      # PE=0 同样是「PE 不适用」
    assert epc.pe_bucket(20.0) == "PE 0-20" and epc.pe_bucket(20.1) == "PE 20-40"
    assert epc.pe_bucket(200.0) == "PE 80+" and epc.pe_bucket(None) == "PE缺失"
    bars = [("2026-12-01", 10.0), ("2026-12-02", 11.0), ("2026-12-03", 12.0)]
    # K线基准：取 run_date **之后**第一根为基准；当日 bar 是 UPSERT 的可变半根，不能用
    assert epc.fwd_ret(bars, "2026-12-01", 1) == pytest.approx(100.0 / 11.0)
    # 现价锚：选股当时 10 元、次根收 11 → +10%（盘中/盘后同口径）
    assert epc.fwd_ret(bars, "2026-12-01", 1, px=10.0) == pytest.approx(10.0)
    assert epc.fwd_ret(bars, "2026-12-02", 1, px=11.0) == pytest.approx(100.0 / 11.0)
    assert epc.fwd_ret(bars, "2026-12-01", 5) is None        # 窗口不足 → None（不是 0）
    assert epc.fwd_ret(bars, "2026-12-03", 1) is None        # 之后再无 bar → 不可判定
    assert epc.fwd_ret(bars, "2026-12-02", 3, px=11.0) is None   # 锚定价同样要够窗口
    assert epc.fwd_ret([], "2026-12-01", 1) is None


def test_calibration_refuses_conclusion_on_small_sample(tmp_path, capsys):
    """样本不足时必须输出「保持关闭」而不是给候选阈值——这是脚本存在的理由。"""
    import subprocess
    import sqlite3
    root = pathlib.Path(__file__).resolve().parents[1]
    jl = tmp_path / "picks.jsonl"
    rows = [{"run_date": "2026-12-01", "code": f"60000{i}", "name": f"股{i}", "dropped": False,
             "pe_ttm": 90.0 + i, "chain": "中游制造"} for i in range(4)]   # 只有 4 条
    jl.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    db = tmp_path / "db.sqlite"
    con = sqlite3.connect(db)
    con.execute("create table stock_daily (code text, date text, close real)")
    for i in range(4):
        for d in range(1, 12):
            con.execute("insert into stock_daily values (?,?,?)",
                        (f"60000{i}", f"2026-12-{d:02d}", 10.0 + d))
    con.commit(); con.close()
    out = subprocess.run([sys.executable, str(root / "scripts" / "event_pe_calibration.py"),
                          "--jsonl", str(jl), "--db", str(db), "--horizon", "5"],
                         capture_output=True, text=True, cwd=str(root))
    assert out.returncode == 0, out.stderr[-600:]
    assert "样本不足" in out.stdout and "PE 阈值保持关闭" in out.stdout
    assert "候选" not in out.stdout.split("## 结论")[1].split("样本不足")[0]


# ════════════════════════════════════════════════════════════════════
# 追加用例（2026-12-22 夜）：每条对应一个「我这里可能已经犯的错」
# ════════════════════════════════════════════════════════════════════

# ---------- 估值源解析的失败形状 ----------
def test_fetch_tdx_skips_null_and_parses_flat_result(monkeypatch):
    """北交所回 null、字段平铺在 result 顶层、ErrorId≠0 —— 三种真实形状都不能炸。"""
    calls = []

    class R:
        def __init__(self, body):
            self._b = body

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data.decode())
        code = body["params"]["stock_code"]
        calls.append(code)
        if code.endswith(".BJ"):
            out = {"result": {"ErrorId": "0", "Value": None}}          # 实测北交所
        elif code.endswith(".SZ"):
            out = {"result": {"ErrorId": "0", "DynaPE": "29.91", "Zsz": "976.15",
                              "PB_MRQ": "2.79"}}                        # 实测平铺
        else:
            out = {"result": {"ErrorId": "10", "Msg": "need download data"}}
        return R(json.dumps(out).encode())

    monkeypatch.setattr(V, "_tunnel_up", lambda: True)
    monkeypatch.setattr(V.urllib.request, "urlopen", fake_urlopen)
    got = V.fetch_tdx(["600938", "002938", "832566"], warn=lambda m: None)
    assert set(got) == {"002938"}                       # null 与 ErrorId 都不算有数
    assert got["002938"]["pe_dyn"] == 29.91 and got["002938"]["pb"] == 2.79
    assert got["002938"]["mcap_yi"] == 976.15
    assert got["002938"]["pe_ttm"] is None              # 缺字段 → None，不是 0
    assert calls == ["600938.SH", "002938.SZ", "832566.BJ"]


def test_tunnel_down_warns_then_uses_tencent(monkeypatch):
    """主源不可达必须说清楚（否则用户以为数字来自通达信）。"""
    monkeypatch.setattr(V, "_tunnel_up", lambda: False)
    warns = []
    assert V.fetch_tdx(["600938"], warn=warns.append) == {}
    assert any("TQ Local 不可达" in w for w in warns)
    monkeypatch.setattr(V, "fetch_tdx", lambda codes, warn=None: {})
    monkeypatch.setattr(V, "fetch_tencent", lambda codes, warn=None: {
        "600938": {"pe_ttm": 10.3, "mcap_yi": 14344.54, "src": "腾讯"}})
    m = V.fetch_valuation(["600938"], warn=lambda m: None)
    assert m["600938"]["src"] == "腾讯"


def test_tencent_network_error_is_not_treated_as_zero(monkeypatch):
    """公网失败 → 空 + warn；绝不能变成「估值 0」把股票全杀掉。"""
    def boom(req, timeout=0):
        raise OSError("connect timeout")
    monkeypatch.setattr(V.urllib.request, "urlopen", boom)
    warns = []
    assert V.fetch_tencent(["600938"], warn=warns.append) == {}
    assert any("腾讯估值源失败" in w for w in warns)
    picks = [{"code": "600938"}, {"code": "832566"}]
    assert len(V.apply_to_picks(picks, {}, warn=lambda m: None)) == 2


def test_gate_keeps_order_and_ignores_unknown_pe(monkeypatch):
    monkeypatch.setenv("EVENT_MIN_MCAP_YI", "30")
    monkeypatch.setenv("EVENT_PE_MAX", "50")
    picks = [{"code": "A", "name": "甲"}, {"code": "B", "name": "乙"},
             {"code": "C", "name": "丙"}]
    val = {"A": {"mcap_yi": 500.0},                      # pe_ttm 未知 → 不碰 PE 闸
           "B": {"mcap_yi": 400.0, "pe_ttm": 90.0},      # 超上限 → 剔
           "C": {"mcap_yi": 200.0}}
    kept = V.apply_to_picks(picks, val, warn=lambda m: None)
    assert [p["code"] for p in kept] == ["A", "C"]       # 顺序不变、只剔 B


# ---------- 门槛后补位（screen 级，验证「5 只不会变 3 只」）----------
def test_screen_fills_top_n_after_gate(monkeypatch):
    from src.event import mapping as Mp
    from src.event import valuation as Val

    codes = [f"6000{i:02d}" for i in range(8)]
    cands = [{"code": c, "name": f"股{c}", "main_business": "主营", "boards": ["PCB概念"]}
             for c in codes]
    ranked = [dict(c, comp={"total": 80.0 - i, "parts": {}, "unstable": False},
                   n_samples=3, n_runs=3, benefit_median=70.0, benefit_spread=0)
              for i, c in enumerate(cands)]

    monkeypatch.setattr(Mp, "locate_protagonists", lambda prot, warn=None: [])
    monkeypatch.setattr(Mp, "load_concept_map", lambda warn=None: (["PCB概念"], {}))
    monkeypatch.setattr(Mp, "pick_boards", lambda ev, menu, warn=None: ["PCB概念"])
    monkeypatch.setattr(Mp, "candidates_from_map", lambda boards, m: [dict(c) for c in cands])
    monkeypatch.setattr(Mp, "coarse_filter", lambda ev, cs, warn=None, **kw: cs)
    monkeypatch.setattr(Mp, "ground", lambda cs, warn=None: (cs, 0))
    def fake_score(ev, cs, top=5, warn=None, **kw):
        # 生产里 screen 传 top+extra 与 budget；必须回带 comp 的 ranked（真实返回形状）
        return ranked[:top], "理由"
    monkeypatch.setattr(Mp, "score", fake_score)
    monkeypatch.setattr(Mp, "deep_dive", lambda ev, ps, warn=None: {})
    # 市值门槛：前 5 名里杀掉 1 只，第 6/7 名必须补进来
    monkeypatch.setattr(Val, "fetch_valuation", lambda codes, warn=None: {
        c: {"mcap_yi": 20.0 if c in ("600002", "600006") else 500.0} for c in codes})
    monkeypatch.setenv("EVENT_MIN_MCAP_YI", "30")
    monkeypatch.delenv("EVENT_PE_MAX", raising=False)

    res = Mp.screen({"event_summary": "e", "direction": "利好"}, top=5, min_cands=2,
                    warn=lambda m: None)
    assert [p["code"] for p in res["picks"]] == ["600000", "600001", "600003", "600004", "600005"]
    assert len(res["picks"]) == 5, "门槛杀掉后必须补位，不能缩水成 4 只"
    # 只报「本来会进 Top5」的被剔者；第 7 名那种本来也进不了，不该占卡片一行
    assert [d["code"] for d in res["dropped_valuation"]] == ["600002"]
    assert res["valuation"].keys() == {p["code"] for p in res["picks"]}


# ---------- 台账 ----------
def test_telemetry_path_follows_database_path(monkeypatch, tmp_path):
    from src.event.telemetry import telemetry_path
    monkeypatch.delenv("EVENT_TELEMETRY_PATH", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "sub" / "stock_analysis.db"))
    assert telemetry_path() == str(tmp_path / "sub" / "event_picks.jsonl")
    monkeypatch.setenv("EVENT_TELEMETRY_PATH", str(tmp_path / "explicit.jsonl"))
    assert telemetry_path() == str(tmp_path / "explicit.jsonl")   # 显式优先


def test_build_records_survives_thin_picks():
    """老数据/异常路径缺 comp、val、采样字段：不许 KeyError（台账是旁路）。"""
    from src.event.telemetry import build_records
    rows = build_records({}, {"picks": [{"code": "600000", "name": "薄记录"}],
                              "dropped_valuation": [{"code": "1", "name": "x",
                                                     "dropped_reason": "r"}]})
    assert len(rows) == 2
    assert rows[0]["comp_total"] is None and rows[0]["pe_ttm"] is None
    assert rows[0]["chain"] == "" and rows[1]["drop_reason"] == "r"


def test_telemetry_appends_are_all_valid_jsonl(tmp_path, monkeypatch):
    """半行会让校准静默丢样本——落盘必须保证每行可解析。"""
    from src.event.telemetry import record
    monkeypatch.setenv("EVENT_TELEMETRY_PATH", str(tmp_path / "p.jsonl"))
    for i in range(3):
        record({"event_summary": f"e{i}"}, {"picks": [{"code": f"60000{i}"}]},
               warn=lambda m: None)
    lines = (tmp_path / "p.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    for l in lines:
        json.loads(l)


# ---------- 校准脚本 ----------
def _run_calibration(tmp_path, args=()):
    import subprocess
    root = pathlib.Path(__file__).resolve().parents[1]
    return subprocess.run([sys.executable, str(root / "scripts" / "event_pe_calibration.py")]
                          + list(args), capture_output=True, text=True, cwd=str(root))


def _mk_ledger(tmp_path, n=4, bars_days=12, horizon=5, extra_bad=0):
    import sqlite3
    jl = tmp_path / "picks.jsonl"
    rows = [{"run_date": "2026-12-01", "code": f"60000{i}", "name": f"股{i}",
             "dropped": False, "pe_ttm": 90.0 + i, "chain": "中游制造",
             "stage_role": "吃矿"} for i in range(n)]
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    lines += ['{"run_date": "2026-12-01", "code": "trunc'][:extra_bad]     # 半行
    jl.write_text("\n".join(lines) + "\n", encoding="utf-8")
    db = tmp_path / "db.sqlite"
    con = sqlite3.connect(db)
    con.execute("create table stock_daily (code text, date text, close real)")
    for i in range(n):
        for d in range(1, bars_days + 1):
            con.execute("insert into stock_daily values (?,?,?)",
                        (f"60000{i}", f"2026-12-{d:02d}", 10.0 + d * 0.5))
    con.commit(); con.close()
    return jl, db


def test_calibration_counts_bad_lines_instead_of_losing_silently(tmp_path):
    jl, db = _mk_ledger(tmp_path, n=4, extra_bad=1)
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "5"])
    assert out.returncode == 0, out.stderr[-500:]
    assert "坏行 1 条已跳过" in out.stdout        # 丢样本必须说出来


def test_calibration_missing_db_exits_nonzero(tmp_path):
    """库不存在 → 非零退出；不许 exit 0 假装「跑过了、没问题」。"""
    jl, _ = _mk_ledger(tmp_path, n=4)
    out = _run_calibration(tmp_path, ["--jsonl", str(jl),
                                      "--db", str(tmp_path / "nope.db"), "--horizon", "5"])
    assert out.returncode == 1
    assert "读不到行情" in out.stdout


def test_calibration_missing_ledger_exits_nonzero(tmp_path):
    out = _run_calibration(tmp_path, ["--jsonl", str(tmp_path / "none.jsonl")])
    assert out.returncode == 1 and "没有台账" in out.stdout


def test_calibration_gate_is_a_real_parameter(tmp_path):
    """同一批样本：--min-n 3 应判「够」，默认 10 应判「样本不足」——闸门不是硬编码。"""
    jl, db = _mk_ledger(tmp_path, n=4)
    strict = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db),
                                         "--horizon", "5", "--min-total", "3"])
    loose = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "5"])
    assert "PE 阈值保持关闭" in loose.stdout and "样本不足" in loose.stdout
    assert "PE 阈值保持关闭" not in strict.stdout
    assert "人工核" in strict.stdout


def test_calibration_window_shortage_is_not_zero_return(tmp_path):
    """只有 6 根K线却要 20 日窗口 → 必须算「窗口不足」，不能报 0% 收益。"""
    jl, db = _mk_ledger(tmp_path, n=4, bars_days=6)
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "20"])
    assert out.returncode == 0
    assert "窗口不足/无行情 4 条" in out.stdout
    assert "无可判定样本" in out.stdout
    assert "| 0.00 |" not in out.stdout        # 没有把缺失伪造成 0 收益


# ---------- 渲染的缺值形状 ----------
def test_val_line_without_asof_or_partial_fields():
    from src.event.api import _val_line
    only_mcap = _val_line({"val": {"mcap_yi": 78.7, "src": "腾讯"}})
    assert "总市值 78.7亿" in only_mcap and "None" not in only_mcap
    no_asof = _val_line({"val": {"pe_ttm": 12.0, "src": "TQ Local"}})
    assert "12(TTM)" in no_asof and "None-None-None" not in no_asof


# ---------- 评审回来的缺陷闭合（云端 critic/architect 各独立命中第一条）----------
def _mock_screen(monkeypatch, mcap_low=("600002", "600006"), val_raises=None,
                 n_cands=8, top=5, victims=()):
    """搭一条可控的 screen：8 只候补、合成分递减、指定代码市值低于门槛。"""
    from src.event import mapping as Mp
    from src.event import valuation as Val

    codes = [f"6000{i:02d}" for i in range(n_cands)]
    cands = [{"code": c, "name": f"股{c}", "main_business": "主营", "boards": ["PCB概念"]}
             for c in codes]
    ranked = [dict(c, comp={"total": 80.0 - i, "parts": {"evidence": 20}, "unstable": False},
                   n_samples=3, n_runs=3, benefit_median=70.0, benefit_spread=0)
              for i, c in enumerate(cands)]

    monkeypatch.setattr(Mp, "locate_protagonists", lambda prot, warn=None: [])
    monkeypatch.setattr(Mp, "load_concept_map", lambda warn=None: (["PCB概念"], {}))
    monkeypatch.setattr(Mp, "pick_boards", lambda ev, menu, warn=None: ["PCB概念"])
    monkeypatch.setattr(Mp, "candidates_from_map",
                        lambda boards, m: [dict(c) for c in cands])
    monkeypatch.setattr(Mp, "coarse_filter", lambda ev, cs, warn=None, **kw: cs)
    monkeypatch.setattr(Mp, "ground", lambda cs, warn=None: (cs, 0))

    calls = {"deep_dive": [], "top": []}

    def fake_score(ev, cs, top=5, warn=None, **kw):
        # 必须回带 comp/采样字段的 ranked：生产 screen() 传 top+extra 与 budget，
        # 回薄对象会让断言通过、缺陷溜过（这个形状我在一轮里写错过两次）
        calls["top"].append(top)
        # 假 score 只「标出受害者」，**不剔除**——剔除是被测行为，必须由生产的
        # split_buy_avoid 完成；测试自己剔就等于替生产答题（M1 就是这么假绿的）
        # 受害者要**带利空标记**混进返回值：这才是「受害者漏进清单」的真实形态，
        # 第二道闸靠 is_victim 认它们。以前只塞 avoid_out、返回行无标记 →
        # 生产闸认不出来，测试在干净树上就红（假阴性方向的错，同样是假测试）
        marked = [dict(r, direction="利空", link_type="直接受损") if r["code"] in victims else r
                  for r in ranked]
        if kw.get("avoid_out") is not None:
            kw["avoid_out"].extend([r for r in marked if r["code"] in victims])
        return marked[:top], "理由"
    monkeypatch.setattr(Mp, "score", fake_score)

    def fake_deep(ev, ps, warn=None):
        calls["deep_dive"].append(1)
        return {}
    monkeypatch.setattr(Mp, "deep_dive", fake_deep)
    _mock_screen.calls = calls          # 供断言：增强型步骤到底有没有被调用

    def fake_val(codes, warn=None):
        if val_raises:
            raise val_raises
        return {c: {"mcap_yi": 20.0 if c in mcap_low else 500.0,
                    "pe_ttm": 12.0, "px": 8.0,
                    "prov": {"mcap_yi": {"src": "TQ Local", "asof": "20261222"}},
                    "src": "TQ Local"} for c in codes}
    monkeypatch.setattr(Val, "fetch_valuation", fake_val)
    monkeypatch.setenv("EVENT_MIN_MCAP_YI", "30")
    monkeypatch.delenv("EVENT_PE_MAX", raising=False)
    return Mp.screen({"event_summary": "e", "direction": "利好"}, top=top,
                     min_cands=2, warn=lambda m: None)


def test_screen_dropped_rows_carry_reason_and_valuation(monkeypatch):
    """被剔那行必须带 dropped_reason + val 快照。

    真出过的事故：screen() 把它投影成 {code,name,reason}，而 telemetry 读
    dropped_reason 与 val → 台账里 000504 那行变成 drop_reason=''、mcap=None、
    val_src=''，「为什么剔、当时多大」全丢，将来复盘「门槛放 20 亿会漏谁」答不上来。
    """
    res = _mock_screen(monkeypatch)
    assert [d["code"] for d in res["dropped_valuation"]] == ["600002"]
    d = res["dropped_valuation"][0]
    assert d["dropped_reason"] and "30" in d["dropped_reason"]
    assert d["val"]["mcap_yi"] == 20.0                     # 当时的市值快照在
    assert d["val"]["prov"]["mcap_yi"]["src"] == "TQ Local"
    assert d["comp"]["total"] == 78.0                      # 当时打分也在
    from src.event.telemetry import build_records
    rows = build_records({"event_summary": "e"}, res)
    dr = [r for r in rows if r["dropped"]][0]
    assert dr["drop_reason"] and dr["mcap_yi"] == 20.0 and dr["mcap_src"] == "TQ Local"


def test_gate_blows_up_but_screen_still_returns_picks(monkeypatch):
    """估值/门槛是增强不是依赖：整段炸了要出票，不能放弃整轮事件模式。"""
    res = _mock_screen(monkeypatch, val_raises=RuntimeError("tunnel exploded"))
    assert len(res["picks"]) == 5
    assert res["dropped_valuation"] == []
    assert "RuntimeError" in res["valuation_error"]
    md = event_context_markdown({"event": {"event_summary": "e"}, "screen": res})
    assert "估值/市值门槛不可用" in md


def test_protagonist_dropped_by_gate_is_not_double_flagged():
    """主角被门槛剔：只出一行，且不许再写「见个股报告复核」（那报告不存在）。"""
    scr = {"picks": [{"code": "600000", "name": "甲"}],
           "dropped_valuation": [{"code": "000504", "name": "南华生物",
                                  "dropped_reason": "总市值 23 亿 < 门槛 30 亿"}],
           "prots_missing": [], "prots_dropped": [{"code": "000504", "name": "南华生物"}],
           "protagonists": [{"code": "000504", "name": "南华生物"}],
           "valuation_error": "", "boards": [], "deep_dive": {}}
    md = event_context_markdown({"event": {"event_summary": "e"}, "screen": scr})
    warns = [l for l in md.splitlines() if l.startswith("⚠️")]
    assert len(warns) == 1, warns
    assert "🎯事件主体" in warns[0] and "000504" in warns[0]
    assert "见个股报告复核" not in md
    assert "未进 Top" not in md


def test_protagonist_outscored_is_told_truthfully():
    """打分落选的主角：原先写「见个股报告复核」是假话（stock_codes 只取 picks）。"""
    scr = {"picks": [{"code": "600000", "name": "甲"}],
           "dropped_valuation": [], "prots_missing": [{"code": "600009", "name": "乙"}],
           "prots_dropped": [], "protagonists": [{"code": "600009", "name": "乙"}],
           "valuation_error": "", "boards": [], "deep_dive": {}}
    md = event_context_markdown({"event": {"event_summary": "e"}, "screen": scr})
    assert "见个股报告复核" not in md
    assert "未进 Top-1，本轮不做个股分析" in md


def test_ledger_carries_run_id_and_px_anchor(tmp_path, monkeypatch):
    """重复探测灌水的出口：run_id/事件指纹/现价锚必须在行里。"""
    from src.event.telemetry import record
    monkeypatch.setenv("EVENT_TELEMETRY_PATH", str(tmp_path / "p.jsonl"))
    monkeypatch.setenv("GITHUB_RUN_ID", "51101049458")
    scr = {"picks": [{"code": "600938", "name": "中国海油",
                      "val": {"pe_ttm": 10.13, "mcap_yi": 14344.54, "px": 27.4,
                              "prov": {"pe_ttm": {"src": "TQ Local", "asof": "20261222"},
                                       "mcap_yi": {"src": "腾讯", "asof": "20261222"}},
                              "src": "TQ Local+腾讯"}}],
           "deep_dive": {"tags": {"600938": {"chain": "上游材料设备", "stage_role": "吃矿"}}}}
    record({"event_summary": "油价", "news": [{"title": "T1"}]}, scr, warn=lambda m: None)
    r = json.loads((tmp_path / "p.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert r["run_id"] == "gh-51101049458"
    assert len(r["event_fp"]) == 12 and r["recorded_at"].startswith("20")
    assert r["px_at_screen"] == 27.4
    assert r["pe_src"] == "TQ Local" and r["mcap_src"] == "腾讯"   # 字段级来源分开记


def _mk_ledger_lines(rows):
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"


def _mk_db(tmp_path, code, bars):
    import sqlite3
    db = tmp_path / "db.sqlite"
    con = sqlite3.connect(db)
    con.execute("create table stock_daily (code text, date text, close real)")
    for d, c in bars:
        con.execute("insert into stock_daily values (?,?,?)", (code, d, c))
    con.commit(); con.close()
    return db


def test_calibration_dedupes_repeated_same_event_same_code(tmp_path):
    """同一事件同一标的被记两次（probe 重试/手动重跑）→ 只算一条，并说出来。"""
    base = {"run_date": "2026-12-01", "code": "600000", "name": "甲", "dropped": False,
            "pe_ttm": 15.0, "chain": "中游制造", "event_fp": "abc123def456"}
    jl = tmp_path / "picks.jsonl"
    jl.write_text(_mk_ledger_lines([dict(base), dict(base), dict(base)]), encoding="utf-8")
    db = _mk_db(tmp_path, "600000", [("2026-12-02", 11.0), ("2026-12-03", 12.0),
                                     ("2026-12-04", 13.0)])
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db),
                                      "--horizon", "1", "--min-total", "1", "--min-n", "1"])
    assert "已去重 2 条" in out.stdout, out.stdout
    assert "| 中游制造 | 1 |" in out.stdout      # 灌水被挤掉，n 不是 3


def test_calibration_uses_immutable_px_anchor(tmp_path):
    """现价锚优先：当日 K 线是可变半根，拿它当基准会让事件股后验收益系统性偏高。"""
    rows = [{"run_date": "2026-12-01", "code": "600000", "name": "甲", "dropped": False,
             "pe_ttm": 15.0, "chain": "桶A", "event_fp": "fp1", "px_at_screen": 10.0},
            {"run_date": "2026-12-01", "code": "600001", "name": "乙", "dropped": False,
             "pe_ttm": 15.0, "chain": "桶B", "event_fp": "fp2"}]
    jl = tmp_path / "picks.jsonl"
    jl.write_text(_mk_ledger_lines(rows), encoding="utf-8")
    bars = [("2026-12-01", 10.5), ("2026-12-02", 11.0), ("2026-12-03", 12.0)]
    db = tmp_path / "db.sqlite"
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("create table stock_daily (code text, date text, close real)")
    for code in ("600000", "600001"):               # 两只都要有行情
        for d, c in bars:
            con.execute("insert into stock_daily values (?,?,?)", (code, d, c))
    con.commit(); con.close()
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "1",
                                      "--min-total", "1", "--min-n", "1"])
    assert "现价锚 1 条 / 次根K线 1 条" in out.stdout, out.stdout
    # 甲（现价锚 10 → 次根收 11）= +10.00%；乙（K线基准 11 → 再根 12）= +9.09%
    # 同一批行情、两种口径差一个百分点——这就是必须分开计数的原因
    assert "+10.00" in out.stdout and "+9.09" in out.stdout


def test_val_line_cites_only_displayed_fields():
    """腾讯只贡献 px（现价，卡片不显示）时，卡片那一行不许标双源。"""
    from src.event.api import _val_line
    line = _val_line({"val": {
        "pe_ttm": 10.13, "pb": 1.69, "mcap_yi": 574.69, "float_mcap_yi": 574.69,
        "px": 48.6, "src": "TQ Local+腾讯", "asof": "20261222",
        "prov": {"pe_ttm": {"src": "TQ Local", "asof": "20261222"},
                 "pb": {"src": "TQ Local", "asof": "20261222"},
                 "mcap_yi": {"src": "TQ Local", "asof": "20261222"},
                 "px": {"src": "腾讯", "asof": "20261222"}}}})
    assert "TQ Local" in line and "腾讯" not in line
    assert "2026-12-22" in line
    # 混源时要如实标出两个源与各自数据日期
    mixed = _val_line({"val": {
        "pe_ttm": 10.30, "mcap_yi": 574.69, "src": "TQ Local+腾讯",
        "prov": {"pe_ttm": {"src": "腾讯", "asof": "20261222"},
                 "mcap_yi": {"src": "TQ Local", "asof": "20261219"}}}})
    assert "TQ Local+腾讯" in mixed and "2026-12-19" in mixed and "2026-12-22" in mixed


def test_duplicate_code_within_one_sample_does_not_inflate_n(monkeypatch):
    """同一次采样里同一只出现两次 → 采样内先取中位，再跨采样聚合。

    真出过的现象：日志打 `600498:72.3(4/3次)`——出现次数比采样次数还多。
    它污染的是「榜单进出型不稳」判据（n_samples < n_runs 才算进出），
    以及公示给用户的采样次数可信度。
    """
    from src.event import mapping as Mp
    monkeypatch.setattr(Mp.time, "sleep", lambda s: None)
    seq = iter([
        {"picks": [{"code": "600000", "score": 90, "anchor": "主营A"},
                   {"code": "600000", "score": 60, "anchor": "主营A"},
                   {"code": "600001", "score": 50, "anchor": "主营B"}]},
        {"picks": [{"code": "600000", "score": 80, "anchor": "主营A"}]},
        {"picks": [{"code": "600000", "score": 70, "anchor": "主营A"}]},
    ])
    monkeypatch.setattr(Mp, "chat_json", lambda prompt, max_tokens=0: next(seq))
    cands = [{"code": "600000", "name": "甲", "main_business": "主营A", "boards": ["x"]},
             {"code": "600001", "name": "乙", "main_business": "主营B", "boards": ["x"]}]
    picks, _ = Mp.score({"event_summary": "e", "direction": "利好"}, cands,
                        top=2, warn=lambda m: None)
    a = [p for p in picks if p["code"] == "600000"][0]
    assert a["n_samples"] == 3 and a["n_runs"] == 3      # 不再是 4/3
    assert a["benefit_raw"] == [75.0, 80.0, 70.0]        # 第一次的 90/60 先取中位 75


# ════════════════════════════════════════════════════════════════════
# 隧道单点化（launchd com.homelab.tdx-tunnel）：消费端不起、不杀、不关
# ════════════════════════════════════════════════════════════════════
from src.event import tdx_client as TC  # noqa: E402


def _forbid_subprocess(monkeypatch, mods):
    """把 subprocess.run 换成记录器，返回调用列表——用于证明「压根没碰 ssh/kill」。"""
    calls = []

    def fake_run(argv, *a, **kw):
        calls.append([str(x) for x in argv])

        class R:
            returncode = 1
            stdout = b""
            stderr = b""

        return R()
    for m in mods:
        if hasattr(m, "subprocess"):
            monkeypatch.setattr(m.subprocess, "run", fake_run)
    return calls


def test_no_consumer_spawns_or_kills_tunnels(monkeypatch):
    import importlib.util
    import src.event.mapping as Mp
    import src.event.valuation as Val
    from src.event import mapping as _m, valuation as _v
    root = pathlib.Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "sync_tdx_probe", str(root / "scripts" / "sync_tdx_concepts.py"))
    sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync)

    calls = _forbid_subprocess(monkeypatch, [Mp, Val, sync, TC])
    monkeypatch.setenv("TDX_WAIT_SEC", "0")          # 探针直接失败，别在测试里等
    monkeypatch.setattr(TC.urllib.request, "urlopen",
                        lambda req, timeout=0: (_ for _ in ()).throw(OSError("down")))
    warns = []
    assert Mp._tunnel_ready(warns.append) is False
    assert Val._tunnel_up() is False
    assert sync.tunnel_open() is False
    sync.tunnel_close()
    flat = " ".join(" ".join(c) for c in calls)
    for bad in ("ssh", "lsof", "kill"):
        assert bad not in flat, f"消费端又去碰 {bad} 了：{calls}"


def test_wait_ready_names_the_launchd_service(monkeypatch):
    """降级时必须说出去哪儿修（launchd label），而不是只说「隧道挂了」。"""
    monkeypatch.setenv("TDX_WAIT_SEC", "0")
    monkeypatch.setattr(TC.urllib.request, "urlopen",
                        lambda req, timeout=0: (_ for _ in ()).throw(OSError("down")))
    msgs = []
    assert TC.wait_ready(warn=msgs.append) is False
    assert any("com.homelab.tdx-tunnel" in m for m in msgs), msgs


def test_rpc_distinguishes_channel_failure_from_errorid(monkeypatch, capsys):
    """「连不上」和「连上了但 TQ 报错」必须分开——混起来就会把参数 bug 当隧道故障查一整晚。"""
    class R:
        def __init__(self, body):
            self._b = body

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(TC.urllib.request, "urlopen",
                        lambda req, timeout=0: R(json.dumps(
                            {"result": {"ErrorId": "10", "Msg": "need download data"}}).encode()))
    assert TC.rpc("get_more_info", {}) is None
    out = capsys.readouterr().out
    assert "ErrorId=10" in out and "need download data" in out

    def boom(req, timeout=0):
        raise OSError("Connection refused")
    monkeypatch.setattr(TC.urllib.request, "urlopen", boom)
    assert TC.rpc("get_more_info", {}) is None
    assert "通道失败" in capsys.readouterr().out


def test_launchd_plist_is_valid_and_owned():
    """安装物也要有判据：plist 语法、label 一致、端口与消费端同源。"""
    root = pathlib.Path(__file__).resolve().parents[1]
    pl = (root / "deploy" / "tdx-tunnel.plist").read_text(encoding="utf-8")
    assert "<string>com.homelab.tdx-tunnel</string>" in pl
    assert TC.LABEL in pl
    assert f"18709:127.0.0.1:{TC.REMOTE_PORT}" in pl      # 端口与客户端一致
    assert "<key>ServerAliveInterval</key>" not in pl      # 走 -o 参数，不是 plist key
    assert "-o</string><string>ServerAliveInterval=15" in pl
    assert "<key>KeepAlive</key>" in pl and "<key>ThrottleInterval</key>" in pl


# ════════════════════════════════════════════════════════════════════
# 时长预算 / 补位深度
# ════════════════════════════════════════════════════════════════════
def test_budget_zero_skips_enrichment_but_still_returns_picks(monkeypatch):
    """预算=0：增强型步骤（深挖、估值门槛）必须跳，但**票要照常出**、台账要能落。

    job 被 timeout 杀掉 = 台账不落、marker 不写、这一轮 LLM 全白烧；
    带保守结果返回比被杀好得多。
    """
    monkeypatch.setenv("EVENT_SCREEN_BUDGET_SEC", "0")
    res = _mock_screen(monkeypatch)
    assert len(res["picks"]) == 5
    assert _mock_screen.calls["deep_dive"] == []          # 深挖被跳过
    assert res["deep_dive"] == {}
    assert res["budget_exceeded"]                          # 卡在哪个阶段要能查
    md = event_context_markdown({"event": {"event_summary": "e"}, "screen": res})
    assert "超出时长预算" in md
    # 估值门槛也被跳 → 不该有被剔者，也不该假装成"门槛故障"
    assert res["dropped_valuation"] == []
    assert "估值/市值门槛不可用" not in md


def test_ample_budget_runs_enrichment(monkeypatch):
    monkeypatch.setenv("EVENT_SCREEN_BUDGET_SEC", "600")
    res = _mock_screen(monkeypatch)
    assert _mock_screen.calls["deep_dive"] == [1]
    assert res["budget_exceeded"] == ""


def test_gate_extra_is_configurable(monkeypatch):
    """补位深度：score 要拿到 top+extra；默认 5，可配小到 3 省钱。"""
    monkeypatch.setenv("EVENT_GATE_EXTRA", "3")
    monkeypatch.setenv("EVENT_SCREEN_BUDGET_SEC", "600")
    _mock_screen(monkeypatch)
    assert _mock_screen.calls["top"] == [5 + 3]
    monkeypatch.setenv("EVENT_GATE_EXTRA", "5")
    _mock_screen(monkeypatch)
    assert _mock_screen.calls["top"] == [5 + 5]


def test_gate_shortfall_is_said_out_loud(monkeypatch):
    """候补深度不够时不许静默缩水成 4 只——卡片要明说缺几只。"""
    monkeypatch.setenv("EVENT_GATE_EXTRA", "3")
    monkeypatch.setenv("EVENT_SCREEN_BUDGET_SEC", "600")
    res = _mock_screen(monkeypatch, mcap_low=("600002", "600003", "600006", "600007"))
    assert len(res["picks"]) == 4 and res["gate_shortfall"] == 1
    md = event_context_markdown({"event": {"event_summary": "e"}, "screen": res})
    assert "只凑到 4 只" in md and "EVENT_GATE_EXTRA" in md


def test_coarse_filter_stops_batching_and_truncates_on_budget():
    """粗筛是最能吃时间的阶段（3 轮 × 11 批）。预算过了：不再发 LLM，
    按「命中板块数」截断，而不是把上千只丢给打分。"""
    from src.event import mapping as Mp
    cands = [{"code": f"6000{i:03d}", "name": f"股{i}",
              "boards": ["A"] * (3 if i % 3 else 1)} for i in range(500)]
    n_calls = []

    def boom(p, m):
        n_calls.append(1)
        raise AssertionError("预算用完后不该再发 LLM")
    b = Mp.Budget(0, warn=lambda m: None)
    out = Mp.coarse_filter({"event_summary": "e"}, cands, target=60, llm_json=boom,
                           warn=lambda m: None, budget=b)
    assert n_calls == []
    assert len(out) == 180                                   # target * 3
    assert all(len(c["boards"]) == 3 for c in out[:60])      # 命中多的排前面


def test_score_keeps_at_least_one_sample_under_budget(monkeypatch):
    """省采样不能省到 0 次——一次都没有就只能抛错，等于白跑整轮。"""
    from src.event import mapping as Mp
    monkeypatch.setattr(Mp.time, "sleep", lambda s: None)
    n = []

    def fake(prompt, max_tokens=0):
        n.append(1)
        return {"picks": [{"code": "600000", "score": 80, "anchor": "主营A"}],
                "why_these_stocks": "理由"}
    monkeypatch.setattr(Mp, "chat_json", fake)
    b = Mp.Budget(0, warn=lambda m: None)
    cands = [{"code": "600000", "name": "甲", "main_business": "主营A", "boards": ["x"]}]
    picks, _ = Mp.score({"event_summary": "e", "direction": "利好"}, cands, top=1,
                        warn=lambda m: None, budget=b)
    assert len(n) == 1                       # 打完第 1 次就不再打
    assert picks and picks[0]["n_samples"] == 1


def test_calibration_flags_intraday_partial_base_bar(tmp_path):
    """基准/目标 K 线若是收盘前写进去的（UPSERT 的盘中半根），收益不可信，必须点名。

    判据是可检测的不变量：created_at 的小时落在 09–15 且日期 == bar 自己的日期。
    （真正抓现行要等盘中跑，但不用等也能把已污染的样本区分出来。）
    """
    rows = [{"run_date": "2026-12-01", "code": "600000", "name": "甲", "dropped": False,
             "pe_ttm": 15.0, "chain": "桶A", "event_fp": "fp1"}]
    jl = tmp_path / "picks.jsonl"
    jl.write_text(_mk_ledger_lines(rows), encoding="utf-8")
    db = tmp_path / "db.sqlite"
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("create table stock_daily (code text, date text, close real, "
                "created_at text, updated_at text)")
    # 12-02 这根是当天上午 10:30 写的（未收盘），12-03 是收盘后写的
    con.execute("insert into stock_daily values ('600000','2026-12-02',11.0,"
                "'2026-12-02 10:30:00','2026-12-02 10:30:00')")
    con.execute("insert into stock_daily values ('600000','2026-12-03',12.0,"
                "'2026-12-03 18:00:00','2026-12-03 18:00:00')")
    con.commit(); con.close()
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "1",
                                      "--min-total", "1", "--min-n", "1"])
    assert "盘中半根判据：1 条" in out.stdout and "这批收益不可信" in out.stdout
    assert "| 桶A | 1 |" in out.stdout       # 仍然参与统计，但要带着警示看


def test_calibration_clean_bars_do_not_get_flagged(tmp_path):
    """判据不能一有 created_at 就报警——盘后写入是正常的，别把噪音当缺陷。"""
    rows = [{"run_date": "2026-12-01", "code": "600000", "name": "甲", "dropped": False,
             "pe_ttm": 15.0, "chain": "桶A", "event_fp": "fp1"}]
    jl = tmp_path / "picks.jsonl"
    jl.write_text(_mk_ledger_lines(rows), encoding="utf-8")
    db = tmp_path / "db.sqlite"
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("create table stock_daily (code text, date text, close real, "
                "created_at text, updated_at text)")
    for d, c in [("2026-12-02", 11.0), ("2026-12-03", 12.0)]:
        con.execute("insert into stock_daily values ('600000',?,?,"
                    "'2026-12-05 18:00:00','2026-12-05 18:00:00')", (d, c))
    con.commit(); con.close()
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "1",
                                      "--min-total", "1", "--min-n", "1"])
    assert "盘中半根判据：0 条" in out.stdout and "收盘后写入" in out.stdout
    assert "判据不可用" not in out.stdout      # 有列却没查到 ≠ 没法查


def test_calibration_each_row_counted_once(tmp_path):
    """回归钉：一条样本只许进桶一次（写过重复 append，n 直接翻倍而表看起来正常）。"""
    rows = [{"run_date": "2026-12-01", "code": f"60000{i}", "name": f"股{i}",
             "dropped": False, "pe_ttm": 15.0, "chain": "桶A", "event_fp": f"fp{i}"}
            for i in range(4)]
    jl = tmp_path / "picks.jsonl"
    jl.write_text(_mk_ledger_lines(rows), encoding="utf-8")
    db = tmp_path / "db.sqlite"
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("create table stock_daily (code text, date text, close real)")
    for i in range(4):
        for d, c in [("2026-12-02", 11.0), ("2026-12-03", 12.0)]:
            con.execute("insert into stock_daily values (?,?,?)", (f"60000{i}", d, c))
    con.commit(); con.close()
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "1",
                                      "--min-total", "1", "--min-n", "4"])
    assert "| 桶A | 4 |" in out.stdout, out.stdout
    assert "可判定 4 条" in out.stdout


def test_calibration_says_when_judge_is_unavailable(tmp_path):
    """老库没有 created_at 列 → 必须说「判据不可用」，不许用 0 条冒充干净。"""
    rows = [{"run_date": "2026-12-01", "code": "600000", "name": "甲", "dropped": False,
             "pe_ttm": 15.0, "chain": "桶A", "event_fp": "fp1"}]
    jl = tmp_path / "picks.jsonl"
    jl.write_text(_mk_ledger_lines(rows), encoding="utf-8")
    db = _mk_db(tmp_path, "600000", [("2026-12-02", 11.0), ("2026-12-03", 12.0)])
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "1",
                                      "--min-total", "1", "--min-n", "1"])
    assert "盘中半根判据不可用" in out.stdout and "这不是「查过、干净」" in out.stdout


# ---------- ST / 退市风险警示 与 市值门槛的两种口径 ----------
def test_is_st_name_only_matches_real_markers():
    """ST 判定必须认前缀/后缀，不能"名字里含 ST 就算"——那会误伤含拉丁字母的名称。"""
    from src.event.valuation import is_st_name
    for n in ["ST天山", "ST 天山", "*ST海润", "S*ST华源", "SST前锋", "退市海润", "海润退", "N*ST某"]:
        assert is_st_name(n), f"漏判 {n}"
    for n in ["天山生物", "常山北明", "宁德时代", "百利天恒", "诺诚健华", "科陆电子", "", None, 123]:
        assert not is_st_name(n), f"误伤 {n}"


def test_screen_drops_st_before_the_llm(monkeypatch):
    """ST 必须在 coarse_filter（进模型）之前就出池，且明说剔了谁。"""
    from src.event import mapping as Mp
    from src.event import valuation as Val
    codes = [f"6000{i:02d}" for i in range(5)] + ["600099"]
    cands = [{"code": c, "name": ("*ST海润" if c == "600099" else f"股{c}"),
              "main_business": "主营", "boards": ["PCB概念"]} for c in codes]
    ranked = [dict(c, comp={"total": 80.0 - i, "parts": {}, "unstable": False},
                   n_samples=3, n_runs=3, benefit_median=70.0, benefit_spread=0)
              for i, c in enumerate(cands) if c["code"] != "600099"]
    pool_seen, msgs = {}, []

    monkeypatch.setattr(Mp, "locate_protagonists", lambda prot, warn=None: [])
    monkeypatch.setattr(Mp, "load_concept_map", lambda warn=None: (["PCB概念"], {}))
    monkeypatch.setattr(Mp, "pick_boards", lambda ev, menu, warn=None: ["PCB概念"])
    monkeypatch.setattr(Mp, "candidates_from_map", lambda boards, m: [dict(c) for c in cands])
    monkeypatch.setattr(Mp, "coarse_filter",
                        lambda ev, cs, warn=None, **kw: (pool_seen.setdefault("pool", [c["code"] for c in cs]), cs)[1])
    monkeypatch.setattr(Mp, "ground", lambda cs, warn=None: (cs, 0))
    monkeypatch.setattr(Mp, "score",
                        lambda ev, cs, top=5, warn=None, **kw: (ranked[:top], "理由"))
    monkeypatch.setattr(Mp, "deep_dive", lambda ev, ps, warn=None: {})
    monkeypatch.setattr(Val, "fetch_valuation",
                        lambda codes, warn=None: {c: {"mcap_yi": 500.0} for c in codes})
    monkeypatch.delenv("EVENT_MIN_MCAP_YI", raising=False)
    monkeypatch.delenv("EVENT_MCAP_QUANTILE", raising=False)

    res = Mp.screen({"event_summary": "e", "direction": "利好"}, top=5, min_cands=2,
                    warn=msgs.append)
    assert "600099" not in pool_seen["pool"], "ST 还留在候选池 = 白烧打分预算"
    assert all("600099" != p["code"] for p in res["picks"])
    assert any("ST" in m for m in msgs), "悄悄剔除不报名"


def test_st_is_dropped_even_when_valuation_is_missing():
    """ST 靠名字判，缺估值也必须剔；同组正常股不受影响。"""
    from src.event.valuation import apply_to_picks
    picks = [{"code": "1", "name": "*ST海润"}, {"code": "2", "name": "好股"}]
    kept = apply_to_picks(picks, {"2": {"mcap_yi": 50.0}}, warn=lambda m: None)
    assert [p["code"] for p in kept] == ["2"]
    assert "ST" in picks[0]["dropped_reason"]


def test_mcap_quantile_line_uses_median_and_never_below_absolute_floor():
    """分位线开了 → 实际门槛 = max(绝对地板, 组内分位)。这里 8 只 10~80 亿，P50=45 → 门槛 45。"""
    from src.event.valuation import apply_to_picks
    codes = [f"6000{i}" for i in range(8)]
    picks = [{"code": c, "name": f"股{c}"} for c in codes]
    val = {c: {"mcap_yi": 10.0 + 10.0 * i} for i, c in enumerate(codes)}
    kept = apply_to_picks(picks, val, warn=lambda m: None)   # 默认关（地板 30）
    # 默认只按绝对地板：10/20 亿被剔，30/40 亿留——中位数没参与（P50 会把 30/40 也杀了）
    assert [p["code"] for p in kept] == ["60002", "60003", "60004", "60005", "60006", "60007"]

    import os
    os.environ["EVENT_MCAP_QUANTILE"] = "0.5"
    os.environ["EVENT_MIN_MCAP_YI"] = "30"
    try:
        picks2 = [{"code": c, "name": f"股{c}"} for c in codes]
        kept2 = apply_to_picks(picks2, {c: dict(v) for c, v in val.items()}, warn=lambda m: None)
        assert [p["code"] for p in kept2] == ["60004", "60005", "60006", "60007"], \
            "P50=45 → 45 亿以下都该剔（含 10/20/30/40）"
        assert "45" in picks2[0]["dropped_reason"] and "P50" in picks2[0]["dropped_reason"]
        # 绝对地板更高的时候，不能被分位线拉低
        os.environ["EVENT_MIN_MCAP_YI"] = "60"
        picks3 = [{"code": c, "name": f"股{c}"} for c in codes]
        kept3 = apply_to_picks(picks3, {c: dict(v) for c, v in val.items()}, warn=lambda m: None)
        assert [p["code"] for p in kept3] == ["60005", "60006", "60007"], "floor 取 max(60,45)；60 亿不 < 60 故留"
    finally:
        os.environ.pop("EVENT_MCAP_QUANTILE", None)
        os.environ["EVENT_MIN_MCAP_YI"] = "30"


def test_quantile_on_tiny_group_says_so_instead_of_faking_a_line():
    """组内取到市值的不足 4 只 → 明说分位线不可用，绝不拿 3 个数的中位数装判定。"""
    from src.event.valuation import apply_to_picks
    import os
    os.environ["EVENT_MCAP_QUANTILE"] = "0.5"
    msgs = []
    try:
        picks = [{"code": "1", "name": "甲", "val": {}}, {"code": "2", "name": "乙"},
                 {"code": "3", "name": "丙"}]
        val = {"1": {"mcap_yi": 100.0}, "2": {"mcap_yi": 5.0}, "3": {}}  # 只有 2 只取到
        kept = apply_to_picks(picks, val, warn=msgs.append)
        assert any("分位线不可用" in m for m in msgs), "分位数不可用必须说出来"
        assert [p["code"] for p in kept] == ["1", "3"], "退化成绝对地板（5 亿 < 30 亿仍剔）"
    finally:
        os.environ.pop("EVENT_MCAP_QUANTILE", None)


# ---------- 受损方不得占买入位（G1 硬闸）：用户抓到的设计缺陷 ----------

def test_is_victim_edges():
    """方向边界的每一条都对应一个真实误判，不是凑覆盖率。"""
    from src.event.mapping import is_victim
    assert is_victim({"direction": "利空"})                      # 卡片上那种
    assert is_victim({"direction": "利好", "link_type": "直接受损"})   # 模型自相矛盾时从严
    assert not is_victim({"direction": "多空分化"})                # 有分歧不算受损，剔了会误杀
    assert not is_victim({"direction": "利好", "link_type": "核心受益"})
    assert not is_victim({})                                      # 缺字段不等于受损


def test_split_buy_avoid_keeps_order_and_total():
    from src.event.mapping import split_buy_avoid
    picks = [{"code": "a", "direction": "利好"}, {"code": "b", "direction": "利空"},
             {"code": "c", "direction": "多空分化"}, {"code": "d", "link_type": "直接受损"}]
    buy, avoid = split_buy_avoid(picks)
    assert [p["code"] for p in buy] == ["a", "c"]
    assert [p["code"] for p in avoid] == ["b", "d"]
    assert len(buy) + len(avoid) == len(picks)                    # 不丢票
    assert split_buy_avoid([]) == ([], [])


def test_screen_wires_avoid_out_to_result_and_excludes_from_deep_dive(monkeypatch):
    """接线测试：score 的 out 参数 → screen 返回值 → 且不进 deep_dive。

    这条最容易坏：avoid 变量初始化位置错会 NameError（我今天就插错进 score() 一次），
    而 fake_score 若忽略 out 参数，返回值永远是空清单，缺陷照样溜过。
    """
    # 受害者必须选**不受市值门槛影响**的代码：默认 mcap_low 含 600006，
    # 拿它当受害者时「不在 picks」是市值门槛的功劳，必然真 → 方向闸拆掉测试照样绿（实测过）
    res = _mock_screen(monkeypatch, victims=("600005",))
    assert "600005" not in [p["code"] for p in res["picks"]], "受损方占了买入位"
    assert "600005" in [a["code"] for a in res["avoid"]]
    assert not any("600005" in str(c) for c in res.get("_deep_calls", [])), res.get("_deep_calls")


def test_card_renders_no_side_and_avoid_list():
    """事件只有受损侧：卡片必须明说「无可买方向」并把受损方放进避开清单。"""
    ctx = _fake_ctx()
    ctx["screen"] = dict(ctx["screen"], picks=[], avoid=[
        {"name": "润泽科技", "code": "300442", "link_type": "直接受损",
         "direction": "利空", "comp": {"total": 64.0}}])
    md = event_context_markdown(ctx)
    assert "## ⚠️ 本轮无可买方向" in md
    assert "## ⛔ 同事件受损" in md
    assert "不是买入建议" in md and "300442" in md and "64" in md
    assert "本轮标的（一眼版）" not in md                            # 没票就别摆空名单
    assert md.index("## ⚠️ 本轮无可买方向") < md.index("## ⛔ 同事件受损")
    assert md.index("## ⛔ 同事件受损") < md.index("## 📐 分数口径")
    assert "#### ① " not in md                                    # 空 picks 不该还有详讲


def test_telemetry_records_link_type(tmp_path, monkeypatch):
    """台账以前 link_type 全是 None（41/41）→ 答不了「当时推的是受益还是受损」。"""
    from src.event.telemetry import build_records
    screen = {"picks": [{"code": "300442", "name": "润泽科技", "direction": "利空",
                         "link_type": "直接受损", "comp": {"total": 64},
                         "benefit_median": 65, "benefit_spread": 1}],
              "dropped_valuation": [], "boards": [], "source": "TDX快照"}
    # 事件级=多空分化、这只票=利空：两个字段各归各，混成一个就没法复盘
    rows = build_records({"event_summary": "e", "direction": "多空分化"}, screen)
    assert rows and rows[0]["link_type"] == "直接受损"
    assert rows[0]["p_direction"] == "利空"        # 每只票自己的方向
    assert rows[0]["direction"] == "多空分化"       # 事件级方向不被覆盖


# ---------- Bug#1：无可买方向的卡片必须真能到用户面前（可达性，不是只测渲染函数） ----------

def _fake_probe_env(monkeypatch, screen_ret):
    import src.event.api as api
    def fake_fetch(hours, warn):
        return [{"time": "2026-12-23 10:00", "sources": ["财联社"],
                 "title": "耗能监管", "content": "y"}]
    monkeypatch.setattr(api, "fetch_news", fake_fetch)
    monkeypatch.setattr(api, "adjudicate",
                        lambda news, rank=1, excludes=None: {"event_summary": "事件1",
                                                             "news_items": []})
    monkeypatch.setattr(api, "mapping_screen",
                        lambda event, top=5, min_cands=8, warn=print: dict(screen_ret))
    return api


_AVOID = [{"code": "300442", "name": "润泽科技", "direction": "利空",
           "link_type": "直接受损", "score": 64, "comp": {"total": 64.0},
           "benefit_median": 65, "benefit_spread": 1}]


def test_run_event_screen_returns_ctx_when_only_avoid(monkeypatch):
    """端到端可达性：picks 空 + avoid 非空 → 必须返回 ctx（以前这里 return None）。

    Bug#1 就是这么死的：event_context_markdown 里那段「无可买方向 + 避开清单」写得再对，
    上游 api 一句 return None 就永远渲染不到，而且避开清单连台账都没进
    （return 在 _record_picks 之前）。只测渲染函数是测不出这个的。
    """
    api = _fake_probe_env(monkeypatch, {"picks": [], "avoid": list(_AVOID),
                                        "source": "TDX", "boards": []})
    ctx = api.run_event_screen(hours=6, warn=lambda m: None)
    assert ctx is not None, "无可买方向时又被丢了 → 卡片永远不会推出去"
    md = api.event_context_markdown(ctx)
    assert "## ⚠️ 本轮无可买方向" in md and "润泽科技" in md and "不是买入建议" in md
    # 避开清单进台账，且原因写明为什么不能买
    rows = [__import__("json").loads(l) for l in
            open(__import__("os").environ["EVENT_TELEMETRY_PATH"]) if l.strip()]
    av = [r for r in rows if r["code"] == "300442"]
    assert av and av[0]["dropped"] and "做空" in av[0]["drop_reason"]


def test_run_event_probe_returns_ctx_when_only_avoid(monkeypatch):
    """本地每小时跑的是 probe 路径，它也得能推出这张卡。"""
    api = _fake_probe_env(monkeypatch, {"picks": [], "avoid": list(_AVOID),
                                        "source": "TDX", "boards": []})
    ctx = api.run_event_probe(hours=6, max_ranks=1, is_pushed=lambda ev: False,
                              warn=lambda m: None)
    assert ctx is not None and ctx["screen"]["avoid"][0]["code"] == "300442"


def test_run_event_screen_still_gives_up_when_truly_empty(monkeypatch):
    """既没可买也没受损 → 维持原行为（放弃事件模式），别把这条也放宽成假绿。"""
    api = _fake_probe_env(monkeypatch, {"picks": [], "avoid": [],
                                        "source": "TDX", "boards": []})
    assert api.run_event_screen(hours=6, warn=lambda m: None) is None


# ---------- G3：利空事件也必须翻出「可买一侧」 ----------

def test_adjudicate_schema_requires_buy_side():
    """schema 里没有这个字段，模型永远不会回答；这条钉住提示词与兜底归一化。"""
    import src.event.discovery as D
    assert '"buy_side"' in D.ADJUDICATE_PROMPT
    assert "none" in D.ADJUDICATE_PROMPT           # 明确给了"没有就填 none"的出口
    seen = {}
    def fake_chat(prompt, max_tokens=800):
        return {"event_summary": "e", "buy_side": None, "sector_keywords": "不是列表"}
    D.chat_json = fake_chat
    out = D.adjudicate([{"time": "t", "sources": ["s"], "title": "x", "content": "y"}])
    assert out["buy_side"] == ""                     # None 归一成空串，不是抛错
    assert isinstance(out["sector_keywords"], list)  # 顺带确认没把别的校验带坏


def test_screen_uses_buy_side_in_board_choice(monkeypatch):
    """可买一侧必须真的进选板块提示词——只加 schema 不接线等于没做。"""
    from src.event import mapping as Mp
    cap = {}
    monkeypatch.setattr(Mp, "chat_json",
                        lambda prompt, max_tokens=400: cap.setdefault("p", prompt)
                        and {"boards": [], "note": ""})
    Mp.pick_boards({"event_summary": "耗能监管", "direction": "利空",
                    "why_victim": "IDC 受损", "buy_side": "液冷温控：受损方必须改造，订单流向温控厂",
                    "sector_keywords": ["数据中心"]},
                   ["液冷服务", "数据中心"], warn=lambda m: None)
    assert "液冷温控" in cap["p"] and "只做多" in cap["p"]


def test_finish_event_pushes_card_when_model_says_no_side(monkeypatch):
    """模型明确 none 且一个标的都没抓到：仍要推「无可买方向」，不能静默放弃。"""
    import src.event.api as api
    ctx = api._finish_event({"event_summary": "e", "buy_side": "none"},
                            {"picks": [], "avoid": []}, warn=lambda m: None)
    assert ctx is not None, "判了'没法买'却什么都不说，用户以为系统没跑"
    assert "## ⚠️ 本轮无可买方向" in api.event_context_markdown(ctx)


# ---------- 方向标签可复核（LLM 一次判断，没有校验就只能让它自己暴露矛盾） ----------

def test_card_flags_direction_conflict():
    ctx = _fake_ctx()
    ctx["event"] = dict(ctx["event"], direction="利空")
    ctx["screen"] = dict(ctx["screen"], picks=[dict(
        ctx["screen"]["picks"][0], direction="利好", link_type="直接受益")])
    md = event_context_markdown(ctx)
    assert "方向与事件相反" in md
    assert "别当利空股" in md


def test_card_no_conflict_flag_when_directions_agree():
    ctx = _fake_ctx()
    ctx["event"] = dict(ctx["event"], direction="利好")
    ctx["screen"] = dict(ctx["screen"], picks=[dict(
        ctx["screen"]["picks"][0], direction="利好", link_type="直接受益")])
    md = event_context_markdown(ctx)
    assert "方向分歧" not in md and "方向与事件相反" not in md


def test_push_log_carries_fingerprint():
    """推送日志不带指纹 → 事后无法判断"这轮是不是老事件重推"（我 grep 6 轮全无指纹）。"""
    import pathlib
    src = pathlib.Path("main.py").read_text()
    assert "事件卡片已单独推送" in src and "指纹=%s" in src


# ---------- 同题材重复跑：样本独立性（台账里已实际发生的那对存储芯片长协） ----------

def _cal_cluster_fn():
    import importlib.util
    root = pathlib.Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "calmod", str(root / "scripts" / "event_pe_calibration.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m.cluster_picks_by_topic


def test_topic_cluster_merges_same_topic_runs():
    """17:07 与 18:07 两轮讲同一件事、4/5 相同 → 只留最早那轮当独立样本。"""
    fn = _cal_cluster_fn()
    rows = ([{"run_id": "r1", "run_date": "2026-12-23", "code": c, "dropped": False}
             for c in ("688825", "603986", "301308", "688525", "688110")] +
            [{"run_id": "r2", "run_date": "2026-12-23", "code": c, "dropped": False}
             for c in ("688825", "603986", "301308", "688525", "688449")])
    kept, n_drop, n_clusters = fn(rows)
    assert n_drop == 5 and n_clusters == 1
    assert {r["run_id"] for r in kept} == {"r1"}       # 留最早那轮


def test_topic_cluster_keeps_unrelated_runs_apart():
    """不同题材/不相邻日期/重叠不足 → 不许并簇（并错就是白丢样本）。"""
    fn = _cal_cluster_fn()
    def run(rid, d, codes):
        return [{"run_id": rid, "run_date": d, "code": c, "dropped": False} for c in codes]
    rows = (run("a", "2026-12-23", ["1", "2", "3", "4", "5"]) +
            run("b", "2026-12-23", ["6", "7", "8", "9", "10"]) +          # 完全不同
            run("c", "2026-12-23", ["1", "21", "22", "23", "24"]) +      # 只与 a 重 1 只 → 不并
            run("d", "2026-12-15", ["1", "2", "3", "4", "5"]))            # 同票但 8 天前 → 不并
    kept, n_drop, n_clusters = fn(rows)
    assert n_drop == 0 and n_clusters == 4


def test_topic_cluster_is_transitive():
    """A~B、B~C → 三跑一簇（传递闭包），否则会按比较顺序漏掉。"""
    fn = _cal_cluster_fn()
    def run(rid, d, codes):
        return [{"run_id": rid, "run_date": d, "code": c, "dropped": False} for c in codes]
    rows = (run("a", "2026-12-21", ["1", "2", "3", "4", "5"]) +
            run("b", "2026-12-22", ["1", "2", "8", "9", "10"]) +
            run("c", "2026-12-23", ["8", "9", "10", "11", "12"]))
    kept, n_drop, n_clusters = fn(rows)
    assert n_clusters == 1 and n_drop == 10 and {r["run_id"] for r in kept} == {"a"}


def test_calibration_reports_topic_cluster_dedup_in_output(tmp_path):
    """去重必须**出声**（计数+簇数），不能静默丢样本。"""
    rows = ([{"run_id": "r1", "run_date": "2026-12-01", "code": c, "name": f"股{c}",
              "dropped": False, "pe_ttm": 15.0, "chain": "桶A", "event_fp": "fpA"}
             for c in ("600000", "600001")] +
            [{"run_id": "r2", "run_date": "2026-12-01", "code": c, "name": f"股{c}",
              "dropped": False, "pe_ttm": 15.0, "chain": "桶A", "event_fp": "fpB"}
             for c in ("600000", "600001")])
    jl = tmp_path / "picks.jsonl"
    jl.write_text(_mk_ledger_lines(rows), encoding="utf-8")
    import sqlite3
    db = tmp_path / "db.sqlite"
    con = sqlite3.connect(db)
    con.execute("create table stock_daily (code text, date text, close real)")
    for c in ("600000", "600001"):
        for d, px in [("2026-12-02", 11.0), ("2026-12-03", 12.0)]:
            con.execute("insert into stock_daily values (?,?,?)", (c, d, px))
    con.commit(); con.close()
    out = _run_calibration(tmp_path, ["--jsonl", str(jl), "--db", str(db), "--horizon", "1",
                                      "--min-total", "1", "--min-n", "1"])
    assert "同题材簇去重 2 条" in out.stdout
    assert "1 个题材簇" in out.stdout


def test_run_event_probe_gives_up_when_truly_empty(monkeypatch):
    """probe 路径真空时必须返回 None（不抛 NameError、不硬返回一个空 ctx）。

    上一轮修 Bug#1 时我在 probe 里留了两行残留：_finish_event 判"放弃"之后
    又调了作用域里没导入的 _record_picks 并 return ctx —— 走到这条分支就 NameError。
    screen 路径有测试，probe 路径漏了，这次补上。
    """
    api = _fake_probe_env(monkeypatch, {"picks": [], "avoid": [],
                                        "source": "TDX", "boards": []})
    assert api.run_event_probe(hours=6, max_ranks=1, is_pushed=lambda ev: False,
                               warn=lambda m: None) is None


# ---------- 推送侧同题材去重（第四层 关键词 / 第五层 入选代码） ----------

def _state_tmp(monkeypatch, tmp_path):
    import src.event.state as st
    monkeypatch.setenv("DSA_EVENT_STATE", str(tmp_path / "state.json"))
    return st


def test_is_pushed_detects_same_topic_by_keywords(monkeypatch, tmp_path):
    """17:07 与 18:07 存储长协：指纹不同、标题零交集、摘要相似度低 —— 关键词重合能抓。"""
    st = _state_tmp(monkeypatch, tmp_path)
    ev1 = {"event_summary": "三星电子和SK海力士将存储芯片长期供应协议最长期限从5年延长至7年",
           "sector_keywords": ["存储芯片", "内存", "HBM"]}
    ev2 = {"event_summary": "三星、SK海力士将内存芯片长期供货协议期限延长至7年，客户锁定供应",
           "sector_keywords": ["内存芯片", "存储", "DRAM"]}
    st.mark_pushed(ev1)
    assert st.event_fingerprint(ev1) != st.event_fingerprint(ev2)
    assert st.is_pushed(ev1)
    # ev2 的关键词与 ev1 只有 0 个逐字相同（存储芯片≠存储、内存≠内存芯片）→ 第四层抓不到，
    # 这就是必须再加第五层（入选代码重合）的原因
    assert not st.is_pushed(ev2)


def test_is_pushed_keyword_overlap_two_triggers():
    """关键词重合 ≥2 才是同一题材：只共 1 个泛词（如"人工智能"）不许当重复。"""
    st_f = _cal_state()
    ev1 = {"event_summary": "A", "sector_keywords": ["固态电池", "锂电材料", "储能"]}
    ev2 = {"event_summary": "B", "sector_keywords": ["固态电池", "人工智能", "算力"]}
    ev3 = {"event_summary": "C", "sector_keywords": ["固态电池", "锂电材料", "储能"]}
    assert not st_f(ev1, ev2), "只重合 1 个词就判重复 → 会静默漏掉真事件"
    assert st_f(ev1, ev3)


def _cal_state():
    """(ev1, ev2) → 第二条事件是否被判已推送；每次用独立临时 state。"""
    import os, tempfile
    import src.event.state as st
    def run(a, b):
        p = os.path.join(tempfile.mkdtemp(), "s.json")
        st.mark_pushed(a, path=p)
        return st.is_pushed(b, path=p)
    return run


def test_codes_repeat_catches_same_picks_with_new_wording(monkeypatch, tmp_path):
    """措辞与关键词都换掉、但入选 4/5 是同一批票 → 必须判同题材重复。"""
    st = _state_tmp(monkeypatch, tmp_path)
    st.mark_pushed({"event_summary": "存储长协 5→7 年"}, codes=["688825", "603986", "301308", "688525", "688110"])
    assert st.codes_repeat(["688825", "603986", "301308", "688525", "688449"])  # 重 4 只
    assert st.codes_repeat(["688825", "000001"]) is None                       # 只重 1 只不够


def test_probe_skips_rank_when_picks_overlap_pushed(monkeypatch, tmp_path):
    """probe 抽到同题材重复（入选重合 ≥2）→ 翻下一个排名，不重复推卡。"""
    st = _state_tmp(monkeypatch, tmp_path)
    st.mark_pushed({"event_summary": "存储长协 5→7 年"},
                   codes=["688825", "603986", "301308", "688525", "688110"])
    import src.event.api as api
    calls = {"rank": []}
    def fake_adjudicate(news, rank=1, excludes=None):
        calls["rank"].append(rank)
        return {"event_summary": f"事件{rank}", "news_items": [],
                "sector_keywords": ["存储芯片" if rank == 1 else "稀土", "x"]}
    monkeypatch.setattr(api, "fetch_news", lambda h, w: [{"time": "t", "sources": ["s"],
                                                          "title": "t", "content": "c"}])
    monkeypatch.setattr(api, "adjudicate", fake_adjudicate)
    monkeypatch.setattr(api, "mapping_screen", lambda ev, **kw: {
        "picks": [{"code": "688825", "name": "a", "direction": "利好"},
                  {"code": "603986", "name": "b", "direction": "利好"}],
        "source": "TDX", "boards": []})
    ctx = api.run_event_probe(hours=6, max_ranks=2, is_pushed=lambda ev: False,
                              warn=lambda m: None)
    assert calls["rank"] == [1, 2]         # 第 1 个被第五层挡掉，翻了第 2 个


# ---------- 方向独立复核（方向标签决定成交，却不能只有"一次判断"） ----------

def test_recheck_marks_disagreement_and_never_raises(monkeypatch):
    import src.event.recheck as R
    import src.event.discovery as D
    def fake(prompt, max_tokens=800):
        return {"calls": [{"code": "600000", "direction": "利空", "why": "主营是受损方"}]}
    monkeypatch.setattr(D, "chat_json", fake)
    monkeypatch.setenv("EVENT_DIR_RECHECK", "1")
    picks = [{"code": "600000", "name": "甲", "direction": "利好", "main_business": "火电"},
             {"code": "600001", "name": "乙", "direction": "利好", "main_business": "软件"}]
    assert R.recheck_directions({"event_summary": "e"}, picks, warn=lambda m: None) == 1
    assert picks[0]["dir_recheck"] == "利空"
    # 没回传的那只必须标 unknown，不能默认"一致"（把没测到写成通过是同一种假话）
    assert picks[1]["dir_recheck"] == "unknown"


def test_recheck_failure_is_fail_open(monkeypatch):
    """复核挂了不许影响选股：picks 不变、不抛异常、标 unknown。"""
    import src.event.recheck as R
    import src.event.discovery as D
    def boom(prompt, max_tokens=800):
        raise RuntimeError("llm down")
    monkeypatch.setattr(D, "chat_json", boom)
    monkeypatch.setenv("EVENT_DIR_RECHECK", "1")   # 开着时挂了也必须 fail-open
    picks = [{"code": "1", "name": "甲", "direction": "利好"}]
    assert R.recheck_directions({"event_summary": "e"}, picks, warn=lambda m: None) == 0
    assert picks[0]["dir_recheck"] == "unknown"
    assert picks[0]["direction"] == "利好"        # 不覆盖原判断


def test_recheck_disabled_by_env(monkeypatch):
    import src.event.recheck as R
    import src.event.discovery as D
    calls = []
    monkeypatch.setattr(D, "chat_json", lambda p, max_tokens=800: calls.append(1) or {})
    monkeypatch.setenv("EVENT_DIR_RECHECK", "0")
    R.recheck_directions({"event_summary": "e"}, [{"code": "1", "direction": "利好"}],
                         warn=lambda m: None)
    assert calls == []


def test_screen_wires_recheck_into_final_picks(monkeypatch):
    """接线：复核必须真被 screen 调到、且打在最终 picks 上（只测函数测不到这条）。"""
    import src.event.mapping as Mp
    seen = {}
    def fake_recheck(event, picks, warn=print):
        seen["codes"] = [p["code"] for p in picks]
        for p in picks:
            p["dir_recheck"] = "利空" if p["code"] == "600005" else "利好"
        return 1
    monkeypatch.setattr("src.event.recheck.recheck_directions", fake_recheck)
    monkeypatch.setenv("EVENT_DIR_RECHECK", "1")   # 这条就是要验接线，显式开
    res = _mock_screen(monkeypatch)
    assert seen.get("codes"), "screen 根本没调复核"
    assert any(p.get("dir_recheck") for p in res["picks"])


def test_card_flags_recheck_disagreement():
    ctx = _fake_ctx()
    ctx["screen"] = dict(ctx["screen"], picks=[dict(
        ctx["screen"]["picks"][0], direction="利好", dir_recheck="利空",
        dir_recheck_why="主营是受损方")])
    md = event_context_markdown(ctx)
    assert "方向复核不一致" in md and "主营是受损方" in md


def test_recheck_unknown_is_not_reported_as_pass():
    ctx = _fake_ctx()
    ctx["screen"] = dict(ctx["screen"], picks=[dict(
        ctx["screen"]["picks"][0], direction="利好", dir_recheck="unknown")])
    md = event_context_markdown(ctx)
    assert "复核未取到" in md and "复核通过" in md   # 没测到 ≠ 通过


def test_telemetry_carries_dir_recheck():
    from src.event.telemetry import build_records
    screen = {"picks": [{"code": "1", "name": "甲", "direction": "利好",
                         "dir_recheck": "利空", "dir_recheck_why": "主营受损",
                         "comp": {"total": 70}, "benefit_median": 70, "benefit_spread": 0}],
              "dropped_valuation": [], "avoid": [], "boards": [], "source": "TDX"}
    rows = build_records({"event_summary": "e"}, screen)
    assert rows[0]["dir_recheck"] == "利空" and rows[0]["dir_recheck_why"] == "主营受损"


# ---------- 市场档案（移植 P0：market 必须第一个落，不是 P3） ----------

def test_tx_symbol_shape_per_market():
    """港股保持 5 位、美股带前缀、A 股仍是 sh/sz/bj。"""
    from src.event import markets as M
    assert M.tx_symbol("00700", "hk") == "hk00700"
    assert M.tx_symbol("700", "hk") == "hk00700"
    assert M.tx_symbol("AAPL", "us") == "usAAPL"
    assert M.tx_symbol("AAPL.OQ", "us") == "usAAPL.OQ"
    assert M.tx_symbol("600938", "cn") == "sh600938"
    assert M.tx_symbol("000001", "cn") == "sz000001"
    # 关键反例：港股代码绝不能被 zfill(6) —— 00700 → 000700 就是 A 股模塑科技
    assert M.tx_symbol("00700", "hk") != "hk000700"


def test_tx_fields_pb_is_not_the_name_field():
    """实测：A 股 [46]=PB，港/美 [46]=英文名。给港股用会静默把名字当 PB。"""
    from src.event import markets as M
    assert M.tx_fields("cn")["pb"] == 46
    assert M.tx_fields("hk")["pb"] is None
    assert M.tx_fields("us")["pb"] is None


def test_state_isolated_per_market(monkeypatch, tmp_path):
    """跨市场不互相判重；同市场照常判重（两个方向都要钉）。

    第四层「板块关键词共享≥2」与第五层「入选代码重合≥2」原来是全市场共用的：
    A 股推过「美联储/降息/黄金」，美股同一事件会被判已推过直接跳过；
    第五层更险——zfill(6) 把港股 00700 变成 A 股 000700，两边互相判重。
    """
    from src.event import state as S
    monkeypatch.delenv("DSA_EVENT_STATE", raising=False)
    # 隔离只在没显式指定 DSA_EVENT_STATE 时生效（那是人工指定单文件的逃生口），
    # 所以这里改 HOME 让它落到临时目录，而不是用 env 把两个市场强行指到同一个文件。
    monkeypatch.setenv("HOME", str(tmp_path))
    from src.event import markets as M
    monkeypatch.setenv("DSA_EVENT_MARKET", "cn")
    p_cn = M.state_path_for("cn")
    assert p_cn.endswith(".dsa-event-state.json")        # cn 保持老路径，历史一条不丢
    assert M.state_path_for("hk").endswith("-hk.json")   # 非 A 市场另起文件
    assert M.state_path_for("us").endswith("-us.json")

    ev_cn = {"event_summary": "美联储宣布降息 25bp", "headline_quotes": ["美联储降息"],
             "sector_keywords": ["美联储", "降息", "黄金"]}
    ev_hk = {"event_summary": "降息利好港股黄金股", "headline_quotes": ["港股黄金股走强"],
             "sector_keywords": ["美联储", "降息", "黄金"]}

    monkeypatch.setenv("DSA_EVENT_MARKET", "cn")
    S.mark_pushed(ev_cn, codes=["600000"])
    monkeypatch.setenv("DSA_EVENT_MARKET", "hk")
    assert S.is_pushed(ev_hk) is False, "港股被 A 股的关键词判重了（没分文件）"
    # 同市场必须照常判重，否则"隔离"可能只是两边都没记到（假绿）
    monkeypatch.setenv("DSA_EVENT_MARKET", "cn")
    S.mark_pushed(ev_cn, codes=["600000"])
    assert S.is_pushed(ev_cn), "同市场判重失效"
    assert S.is_pushed({"event_summary": "美联储宣布降息 25bp", "headline_quotes": ["美联储降息"],
                        "sector_keywords": ["美联储"]}), "同市场判重失效"


def test_mcap_floor_not_invented_for_new_markets(monkeypatch):
    """非 A 市场默认只记市值不设闸——换币种再拍一个数就是重犯「30 亿没依据」。"""
    from src.event import markets as M
    monkeypatch.delenv("EVENT_MIN_MCAP_YI_HK", raising=False)
    monkeypatch.delenv("EVENT_MIN_MCAP_YI_US", raising=False)
    assert M.mcap_floor_yi("cn") == 30.0
    assert M.mcap_floor_yi("hk") == 0.0 and M.mcap_floor_yi("us") == 0.0


def test_telemetry_records_market(monkeypatch, tmp_path):
    from src.event import telemetry as T
    monkeypatch.setenv("DSA_EVENT_MARKET", "hk")
    rows = T.build_records({"event_summary": "e"},
                           {"picks": [{"code": "00700", "name": "腾讯控股",
                                       "comp": {"total": 70}, "benefit_median": 70}],
                            "dropped_valuation": [], "avoid": [], "boards": [], "source": "TDX"})
    assert rows[0]["market"] == "hk"


def test_to_tx_code_market_aware(monkeypatch):
    """接线：valuation.to_tx_code 必须真走市场分支（只测 markets 测不到这条）。"""
    from src.event import valuation as V
    monkeypatch.setenv("DSA_EVENT_MARKET", "hk")
    assert V.to_tx_code("00700") == "hk00700"
    monkeypatch.setenv("DSA_EVENT_MARKET", "cn")
    assert V.to_tx_code("600938") == "sh600938"
    assert V.to_tx_code("00700") is None      # A 股轮收到港股码：不给拼出去


def _tx_line(tx, n, at):
    """造一行腾讯 payload：n 个字段，at={下标: 值}。"""
    f = [""] * n
    for k, v in at.items():
        f[k] = str(v)
    return f


def test_parse_tx_line_uses_market_field_map_end_to_end():
    """真吃 payload：港股 [46] 是英文名，绝不能变成 pb。

    这条测试存在的理由：之前只断言 `markets.tx_fields("hk")["pb"] is None`，
    把 valuation 改回 A 股下标 `TX_PB=46` 仍然全绿 —— 假哨兵。
    """
    from src.event.valuation import parse_tx_line
    hk = parse_tx_line("hk00700", _tx_line(
        "hk00700", 78, {1: "腾讯控股", 3: "360.600", 30: "2026/12/23 16:08:14",
                        39: "13.17", 44: "32780.5526", 45: "32780.5526", 46: "TENCENT"}))
    assert hk["pb"] is None, "把英文名当 PB 了（字段表没被用上）"
    assert hk["mcap_yi"] == 32780.5526 and hk["pe_ttm"] == 13.17
    assert hk["market"] == "hk" and hk["px"] == 360.6

    cn = parse_tx_line("sh600938", _tx_line(
        "sh600938", 88, {1: "中国海油", 3: "30.83", 30: "20261223161455",
                         39: "10.52", 44: "921.82", 45: "14653.48", 46: "1.73"}))
    assert cn["pb"] == 1.73 and cn["market"] == "cn"

    us = parse_tx_line("usAAPL", _tx_line(
        "usAAPL", 73, {1: "苹果", 3: "341.72", 30: "2026-12-23 10:33:40",
                       39: "38.05", 44: "49627.66", 45: "49658.66", 46: "Apple Inc."}))
    assert us["pb"] is None and us["mcap_yi"] == 49658.66 and us["market"] == "us"

    # 关键一条：46 位**恰好是数字**时也不能当 PB。
    # 少了这条，把字段表改回 A 股 `TX_PB=46` 仍全绿——因为 "TENCENT" 经 _f() 也是 None，
    # 断言分不出「故意 None」和「垃圾转 None」。真实 payload 哪天在 46 位放个数字
    # （字段口径漂移），错的就是这条断言拦住的。
    drift = parse_tx_line("hk00700", _tx_line(
        "hk00700", 78, {1: "腾讯控股", 3: "360.6", 30: "2026-12-23 16:08:14",
                        39: "13.17", 44: "32780.55", 45: "32780.55", 46: "1.73"}))
    assert drift["pb"] is None, "港/美没有 PB 字段，46 位出数字也不能当 PB 用"
    assert us["asof"] == "20261223", "港/美时间戳要归一成 YYYYMMDD"
    assert cn["asof"] == "20261223", "A 股口径不变"
    assert hk["asof"] == "20261223"


# ---------- 一眼版：方向优先 + 是否需人工（2026-12-24 版式要求） ----------

def _pick(**kw):
    base = {"name": "甲", "code": "600000", "direction": "利好", "link_type": "核心受益",
            "comp": {"total": 80, "parts": {}, "no_evidence": False},
            "n_samples": 3, "benefit_spread": 2.0, "dir_recheck": "利好"}
    base.update(kw)
    # dir_recheck 默认跟着 direction 走：否则改了 direction 就自动变成"复核不一致"，
    # 各条规则测的就不是自己那一条了（我第一版就栽在这，"多空分歧"那条永远撞车）。
    if "dir_recheck" not in kw:
        base["dir_recheck"] = base["direction"] or "unknown"
    return base


def test_at_a_glance_puts_direction_before_relevance():
    from src.event.api import event_context_markdown
    ctx = _fake_ctx()
    ctx["screen"] = dict(ctx["screen"], picks=[_pick(name="乙", code="000001")])
    md = event_context_markdown(ctx)
    head = md.split("## 📰")[0]                     # 只看一眼版那几行
    i_dir, i_rel = head.index("✅利好"), head.index("关联")
    assert i_dir < i_rel, "关联度还排在方向前面（用户 2026-12-24 要求方向优先）"
    assert "关联 80" in head


def test_human_review_rules_are_per_condition():
    from src.event.api import human_review
    assert human_review(_pick()) == ""                                    # 全干净
    assert "复核不一致" in human_review(_pick(dir_recheck="利空"))
    assert "未复核" in human_review(_pick(dir_recheck="unknown"))
    assert "多空分歧" in human_review(_pick(direction="多空分化"))
    assert "主营未验真" in human_review(_pick(comp={"total": 80, "no_evidence": True}))
    assert "单次采样" in human_review(_pick(n_samples=1))
    assert "位次不稳" in human_review(_pick(benefit_spread=30))


def test_missing_direction_is_not_reported_as_neutral():
    """方向缺失必须显式标出来，不能伪装成"中性"（把没判出来写成判过）。"""
    from src.event.api import direction_label, human_review
    assert direction_label({}) == "❓方向未判"
    assert "方向缺失" in human_review(_pick(direction=""))
    assert direction_label({"direction": "中性"}) == "⚪中性"


def test_at_a_glance_shows_review_flag_only_when_needed():
    from src.event.api import event_context_markdown
    ctx = _fake_ctx()
    ok = _pick(name="干净", code="600001")
    bad = _pick(name="要人看", code="600002", dir_recheck="利空")
    ctx["screen"] = dict(ctx["screen"], picks=[ok, bad])
    head = event_context_markdown(ctx).split("## 📰")[0]
    assert head.count("👤") == 1, f"需人工标记数不对：{head}"
    assert "👤方向复核不一致" in head and "干净" in head


def test_card_uses_the_same_unstable_threshold_as_scoring():
    """"位次不稳"只能有一个阈值。卡片曾自带 15.0、打分层是 10 →
    同一只票会出现"详讲说稳、一眼版说要人工"。改任一处都必须红。"""
    from src.event import api as ev_api
    from src.event import mapping
    assert ev_api.UNSTABLE_SPREAD is mapping.UNSTABLE_SPREAD, "卡片自带了第二个阈值"
    # 边界：极差 == 阈值时**不算**不稳（代码用 >，不是 >=）
    assert ev_api.human_review(_pick(benefit_spread=mapping.UNSTABLE_SPREAD)) == ""
    assert "位次不稳" in ev_api.human_review(_pick(benefit_spread=mapping.UNSTABLE_SPREAD + 0.1))


# ---------- 事件门（精简版：只有重大/突发才推，2026-12-24） ----------
# autouse 把 EVENT_GATE_OFF=1（旧测试测链路），门测试必须显式开门——
# 这正是"开关要制造反例"的纪律：测"读到了"要跑开和关两种。

def _gate_on(monkeypatch):
    monkeypatch.delenv("EVENT_GATE_OFF", raising=False)


def test_gate_passes_major_and_blocks_minor(monkeypatch):
    from src.event.mapping import gate_decide
    _gate_on(monkeypatch)
    sig = {"authority": "公司/媒体级", "money_yi": 3, "src_n": 1, "flash_n": 2, "board_n": 1}
    assert gate_decide({"impact_tier": "重大", "buy_side": "某环节"}, sig)[0] is True
    assert gate_decide({"impact_tier": "轻微", "buy_side": "x"}, sig)[0] is False
    # 中等：非政策级+无钱 → 拦；政策级 → 放；≥100亿 → 放
    assert gate_decide({"impact_tier": "中等", "buy_side": "x"}, sig)[0] is False
    assert gate_decide({"impact_tier": "中等", "buy_side": "x"},
                       dict(sig, authority="政策级"))[0] is True
    assert gate_decide({"impact_tier": "中等", "buy_side": "x"},
                       dict(sig, money_yi=150))[0] is True


def test_gate_missing_tier_blocks_not_defaults_open(monkeypatch):
    """"取不到档位"必须拦。默认放行=把 LLM 故障变成放行后门。"""
    from src.event.mapping import gate_decide
    _gate_on(monkeypatch)
    ok, why = gate_decide({"impact_tier": ""}, {"authority": "x", "money_yi": 0})
    assert ok is False and "unknown" in why


def test_gate_blocks_victim_only_events(monkeypatch):
    """无可买一侧的事件不该推买入卡（哪怕档位是重大）。"""
    from src.event.mapping import gate_decide
    _gate_on(monkeypatch)
    ok, why = gate_decide({"impact_tier": "重大", "buy_side": "none"},
                          {"authority": "政策级", "money_yi": 0})
    assert ok is False and "buy_side" in why


def test_gate_off_env_restores_old_behavior(monkeypatch):
    """回退路必须真实存在：EVENT_GATE_OFF=1 时一律放行。"""
    from src.event.mapping import gate_decide
    monkeypatch.setenv("EVENT_GATE_OFF", "1")
    assert gate_decide({"impact_tier": "轻微"}, {})[0] is True


def test_money_signal_scale_and_currency():
    from src.event.mapping import event_signals
    s = event_signals({"event_summary": "某部下发文件"}, [{"content": "规模 1.2万亿美元"}], [])
    assert s["money_yi"] >= 80000        # 万亿×美元×7
    s2 = event_signals({"event_summary": "公司签框架协议"}, [{"content": "金额 8亿元"}], [])
    assert 0 < s2["money_yi"] < 100
    s3 = event_signals({"event_summary": "国务院部署"}, [], [])
    assert s3["authority"] == "政策级"


def test_screen_quiet_chain_skips_scoring_and_carries_price_anchor(monkeypatch):
    """被挡事件的裁剪链：打分必须没跑（省钱），但 code+px 锚必须在（闭环）。"""
    from src.event import mapping
    _gate_on(monkeypatch)
    calls = {"score": 0}

    def fake_score(*a, **k):
        calls["score"] += 1
        return [], ""
    monkeypatch.setattr(mapping, "score", fake_score)
    monkeypatch.setattr(mapping, "ground", lambda c, warn=None: (c, 0))
    monkeypatch.setattr(mapping, "coarse_filter", lambda e, c, warn=None, budget=None: c[:5])
    monkeypatch.setattr(mapping, "locate_protagonists", lambda x, warn=None: [])
    monkeypatch.setattr(mapping, "nominate",
                        lambda e: [{"code": f"60000{i}", "name": f"甲{i}"} for i in range(5)])
    monkeypatch.setattr(mapping, "ground_nominees",
                        lambda n, warn=None: n)
    monkeypatch.setattr(mapping, "load_concept_map", lambda warn=None: None)
    monkeypatch.setattr(mapping, "_sina_fallback", lambda warn=None: None)
    import src.event.valuation as val
    # mock 用**真实字段名**（实测 fetch_valuation 返回 px/pe_ttm/mcap_yi，没有 "price"）。
    # 上一版 mock 自造了 "price" 键 → 生产读 .get("price") 全空也测不出（mock 替生产答题）。
    monkeypatch.setattr(val, "fetch_valuation",
                        lambda codes, warn=None: {"600001": {"px": 10.5, "mcap_yi": 800, "pe_ttm": 12.3}})
    ev = {"event_summary": "行业协会开座谈会", "impact_tier": "轻微", "buy_side": "x",
          "news_items": [{"source": "财联社", "title": "协会座谈", "content": "无金额"}]}
    res = mapping.screen(ev, top=5, min_cands=8, warn=lambda m: None)  # 0 会绕过提名兜底→池空
    assert res.get("gate") == "quiet"
    assert calls["score"] == 0, "被挡事件仍跑了打分——C1 的省钱结论就是假的"
    assert res["quiet_cands"], "观察队列为空"
    assert any(c["px"] is not None for c in res["quiet_cands"]), "观察队列缺价格锚（blocked 臂会是空的）"


def test_probe_quiet_flips_to_next_rank(monkeypatch, tmp_path):
    """门拦下 → 翻下一个候选，不推卡也不整轮放弃。"""
    from src.event import api
    _gate_on(monkeypatch)
    news = [{"source": "s", "title": "t", "content": "c"}]
    monkeypatch.setattr(api, "fetch_news", lambda h, w: news)
    ev = {"event_summary": "轻微事件", "impact_tier": "轻微", "buy_side": "x",
          "news_items": news}
    monkeypatch.setattr(api, "adjudicate", lambda n, r, x=None: dict(ev))
    seen = []
    monkeypatch.setattr(api, "mapping_screen",
                        lambda e, top, min_cands, warn: seen.append(1) or
                        {"gate": "quiet", "gate_why": "轻微影响", "signals": {},
                         "quiet_cands": [], "picks": []})
    qf = tmp_path / "event_quiet.jsonl"   # 真名（_quiet_path 固定 event_quiet.jsonl）
    monkeypatch.setenv("EVENT_TELEMETRY_PATH", str(tmp_path / "picks.jsonl"))
    out = api.run_event_probe(hours=6, top=5, max_ranks=2, warn=lambda m: None,
                              is_pushed=lambda e: False)
    assert out is None and len(seen) == 2, "quiet 没有翻下一个排名"
    assert qf.exists() and "轻微" in qf.read_text(), "观察队列没落盘"


def test_main_quiet_does_not_fall_back_to_watchlist():
    """接线守卫：main.py 必须显式处理 gate==quiet 并静默退出（source 级断言）。
    回退常规清单 = 把事件卡过载换成清单过载，用户痛点没解决（审核必改#3）。"""
    import pathlib as _pl
    src = (_pl.Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "event_ctx.get('gate') == 'quiet'" in src
