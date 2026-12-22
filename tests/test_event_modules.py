# -*- coding: utf-8 -*-
"""src/event 的单元测试（无网络：LLM/akshare/隧道全部注入或隔离）。"""
from __future__ import annotations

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
                        "event_role": "事件主体"},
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
    assert "关联 95" in md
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
