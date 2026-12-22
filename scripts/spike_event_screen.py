#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""已归档（2026-12-22）：本脚本为 Phase 0 一次性验证原型，逻辑已工程化进
src/event/ 包 + scripts/run_event_screen.py（带单测与粗筛收敛），新工作勿改这里。

Phase 0 原型：新闻事件 → 关联度最高的 A股标的（一次性验证脚本，不入主流程）。

目的（计划 docs/event-driven-plan.md Phase 0）：用真实数据回答一个问题——
「突发事件 + 概念板块真实菜单 + LLM 打分」这套组合，Top5 的相关性够不够 60%？
不够就只修 prompt，不进工程化。

设计立场：
- 板块名不给 LLM 编造机会：把 akshare 拉到的**真实**东财概念板块全表当菜单，让它选。
- 技术面/基本面/大盘不进排序器：本脚本的打分器输入里根本没有这些字段（结构性保证）。
  东财热榜只做「是否同时在榜」的参考标注，不做淘汰。
- LLM 输出解析失败时打印原始回包，不静默降级（本仓血的教训）。

用法:
  ~/dsa-venv/bin/python scripts/spike_event_screen.py --hours 3 --top 5 --event-rank 1
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
import urllib.request

LLM_URL = os.environ.get("DSA_LLM_URL", "http://192.168.1.41:4001/v1")
LLM_MODEL = os.environ.get("DSA_LLM_MODEL", "qwen3.8-flash-next-fast")  # 服务端已关思考（实测 reasoning=0）
LLM_TIMEOUT = 240


class Timeout(Exception):
    pass


def _alarm(signum, frame):
    raise Timeout("akshare 调用超时")


def timed_call(label: str, fn, *args, seconds: int = 90, retries: int = 2, **kwargs):
    """akshare 会静默挂死（所以包超时），也会隔新连接（所以重试）；两者都打日得不吞。"""
    last = None
    for attempt in range(1, retries + 1):
        signal.signal(signal.SIGALRM, _alarm)
        signal.alarm(seconds)
        t0 = time.time()
        try:
            out = fn(*args, **kwargs)
            note = "" if attempt == 1 else f"（第 {attempt} 次才成）"
            print(f"  [{label}] ok {time.time()-t0:.1f}s{note}")
            return out
        except Exception as e:
            last = e
            print(f"  [{label}] 第 {attempt}/{retries} 次失败 {type(e).__name__}: {str(e)[:140]}")
            time.sleep(1.5 * attempt)
        finally:
            signal.alarm(0)
    print(f"  [{label}] 最终失败: {type(last).__name__}")
    return None


def llm(prompt: str, max_tokens: int = 1600, want_json: bool = True):
    body = {
        "model": LLM_MODEL,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": "你是严谨的 A股事件驱动研究员。只输出用户要求的 JSON，不要解释、不要代码块围栏。"},
            {"role": "user", "content": prompt},
        ],
    }
    req = urllib.request.Request(
        LLM_URL + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    d = json.load(urllib.request.urlopen(req, timeout=LLM_TIMEOUT))
    txt = (d["choices"][0]["message"].get("content") or "").strip()
    finish = d["choices"][0].get("finish_reason")
    print(f"  [LLM] {time.time()-t0:.0f}s finish={finish} chars={len(txt)}")
    if finish == "length":
        print("  ⚠ 回包被截断（finish=length），下游解析大概率失败——这本身就是要观测的指标")
    return txt


def _match_bracket(s: str, start: int):
    """从 s[start]（'{'} 或 '['）往右找配平闭合（考虑字符串与转义），返回子串或 None。"""
    open_ch = s[start]
    close_ch = "}" if open_ch == "{" else "]"
    depth = 0
    in_str = esc = False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
    return None


def extract_json(raw: str):
    """宽容提取：裸 JSON / ```围栏 / 前后夹杂文字。失败返回 None 并由调用方打印原文。"""
    s = raw.strip()
    fence = re.findall(r"```(?:json)?\s*(.+?)```", s, re.S)
    for cand in [s] + [f.strip() for f in fence]:
        try:
            return json.loads(cand)
        except Exception:
            pass
        for start in [i for i, ch in enumerate(cand) if ch in "{["]:
            frag = _match_bracket(cand, start)
            if frag:
                try:
                    return json.loads(frag)
                except Exception:
                    continue
    return None


def _norm_title(t: str) -> str:
    """去重键：剔掉【】前缀与标点空白，取前 30 字。多源同一事件会归一。"""
    t = re.sub(r"^【.*?】", "", str(t or "").strip())
    t = re.sub(r"[\s\W]+", "", t)
    return t[:30]


def step_fetch_news(hours: int):
    print(f"\n── 段1 事件发现：多源免费电报合并去重（近 {hours}h）──")
    import akshare as ak

    sources = [
        ("财联社", "stock_info_global_cls", {"symbol": "全部"}),
        ("东财", "stock_info_global_em", {}),
        ("同花顺", "stock_info_global_ths", {}),
        ("富途", "stock_info_global_futu", {}),
    ]
    merged, seen = [], {}
    for label, fn_name, kw in sources:
        fn = getattr(ak, fn_name, None)
        if fn is None:
            print(f"  [{label}] akshare 无此接口，跳过")
            continue
        df = timed_call(label, fn, seconds=60, **kw)
        if df is None or len(df) == 0:
            continue
        kept = 0
        for _, r in df.iterrows():
            title = str(r.get("标题", "") or "").strip()
            content = str(r.get("内容", "") or r.get("摘要", "") or "").strip()
            ts = str(r.get("发布时间", "") or "").strip()
            if not title and not content:
                continue
            key = _norm_title(title) or _norm_title(content)
            if not key:
                continue
            if key in seen:
                seen[key]["sources"].append(label)
                continue
            seen[key] = {"time": ts, "title": (title or content[:40]).strip(),
                         "content": content[:400], "sources": [label]}
            merged.append(seen[key])
            kept += 1
        print(f"  [{label}] 收到 {len(df)} 条 → 新增 {kept} 条（余下是跨源重复）")

    def _parse(ts):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return time.mktime(time.strptime(ts, fmt))
            except Exception:
                pass
        return None

    cutoff = time.time() - hours * 3600
    fresh, undated = [], 0
    for n in merged:
        tsv = _parse(n["time"])
        if tsv is None:
            undated += 1
            continue
        if tsv >= cutoff:
            n["epoch"] = tsv
            fresh.append(n)
    fresh.sort(key=lambda x: x["epoch"], reverse=True)
    span = ""
    if fresh:
        span = (f"，覆盖 {time.strftime('%H:%M', time.localtime(fresh[-1]['epoch']))}"
                f"~{time.strftime('%H:%M', time.localtime(fresh[0]['epoch']))}")
    multi = sum(1 for n in fresh if len(n["sources"]) > 1)
    print(f"  合并 {len(merged)} 条事件 → 近 {hours}h 内 {len(fresh)} 条{span}"
          f"（多源同时报道 {multi} 条；无时间戳丢弃 {undated} 条）")
    if not fresh:
        sys.exit("合并后无可用新闻，原型无法继续")
    return fresh


def step_fetch_hotlist(enabled: bool):
    print("\n── 参考信号：东财人气热榜（只标注，不淘汰）──")
    if not enabled:
        print("  跳过：东财 push2 对本机出口 IP 关闭（mini 与 p7550 实测都 000）；热榜只是参考项")
        return {}
    import akshare as ak

    df = timed_call("东财热榜", ak.stock_hot_rank_em, seconds=30, retries=1)
    hot = {}
    if df is not None and len(df):
        code_col = next((c for c in df.columns if "代码" in c), None)
        name_col = next((c for c in df.columns if "名称" in c), None)
        for _, r in df.iterrows():
            if code_col and name_col:
                hot[str(r[code_col]).strip()[-6:]] = str(r[name_col]).strip()
    print(f"  在榜 {len(hot)} 只")
    return hot


def step_fetch_concepts(source: str):
    """返回 (板块名列表, 名字→取成分参数)。菜单与成分同源，杜绝编造板块名。"""
    import akshare as ak

    if source == "em":
        print("\n── 段2 原料：东财概念板块全表（本机出口通常被封，仅供其它环境）──")
        df = timed_call("东财概念全表", ak.stock_board_concept_name_em, seconds=45, retries=1)
        if df is None or len(df) == 0:
            sys.exit("东财概念全表拉不到")
        names = [str(n).strip() for n in df[df.columns[0]].tolist() if str(n).strip()]
        return names, {n: n for n in names}

    print("\n── 段2 原料：新浪真实概念板块全表（给 LLM 当菜单，杜绝编造板块名）──")
    df = timed_call("新浪概念全表", ak.stock_sector_spot, **{"indicator": "概念"}, seconds=60)
    if df is None or len(df) == 0:
        sys.exit("新浪概念全表拉不到，无法做事件→股票映射")
    name_col = "板块" if "板块" in df.columns else df.columns[1]
    names, key_map = [], {}
    for _, r in df.iterrows():
        nm, lb = str(r[name_col]).strip(), str(r["label"]).strip()
        if nm and lb and nm not in key_map:
            names.append(nm)
            key_map[nm] = lb
    print(f"  真实板块 {len(names)} 个，例: {names[:8]}")
    return names, key_map


def step_adjudicate(news: list, rank: int, excludes: list = None):
    print(f"\n── 段1 LLM 事件裁决（取第 {rank} 顺位可交易事件）──")
    lines = [f"[{n['time']}|{'/'.join(n['sources'])}] {n['title']}｜{n['content'][:150]}" for n in news[:120]]
    prompt = f"""以下是多源（财联社/东财/同花顺/富途）合并去重后的电报快讯，每行一条，`/` 分隔表示多家同时报道。

{chr(10).join(lines)}

从中挑出**第 {rank} 个**最值得做「事件驱动选股」的突发事件。判据：
- 有明确产业影响方向（利好谁/利空谁可推导）
- 足够新鲜（当天/近几小时），不是陈旧宏观口号
- 影响范围可界定（能落到具体细分板块）
排除：纯行情快讯、无信息量一句话、已被市场充分定价超过 2 天的旧闻。
{("以下事件已选过，本次必须避开：" + "；".join(excludes)) if excludes else ""}
硬要求：返回的事件必须与上面已选过的不同（不同主体或不同事实）。

只输出 JSON：
{{"event_summary":"事件一句话摘要","category":"业绩|政策|订单|产品|资本运作|监管|其他",
"affected_direction":"利好/利空/中性","sector_keywords":["3-6个中文板块或产业关键词，要具体如'固态电池'而非'新能源'"],
"priced_in":0到100整数,"tradeability":0到100整数,
"protagonists":["新闻里点名受益/受损的公司中文名(只写A股的,没有就空数组)"],
"why":"一句话理由"}}"""
    raw = llm(prompt)
    out = extract_json(raw)
    if not isinstance(out, dict):
        print("  ✗ 解析失败，原始回包如下：\n" + raw[:2000])
        sys.exit(1)
    print(f"  事件: {out.get('event_summary')}")
    print(f"  类别={out.get('category')} 方向={out.get('affected_direction')} "
          f"已定价={out.get('priced_in')} 可交易={out.get('tradeability')}")
    print(f"  板块关键词: {out.get('sector_keywords')}")
    print(f"  理由: {out.get('why')}")
    return out


def step_pick_boards(event: dict, concepts: list, key_map: dict):
    print("\n── 段2a LLM 从真实板块菜单里挑板块 ──")
    menu = "、".join(concepts)
    prompt = f"""真实可用的概念板块全表：
{menu}

事件：{event['event_summary']}（{event['affected_direction']}）
关键词：{event['sector_keywords']}

从**上面这张表里**选出与事件关联最直接的 1-5 个板块名。硬要求：
- 必须是表里逐字存在的名字，一个字都不能改；表里没有匹配的就不硬凑，返回空数组
- 优先细分板块（'固态电池'优于'新能源汽车'）
- 与事件只有极弱联想的（'华为概念'这类万金油）不要选

只输出 JSON：{{"boards":["板块名1","板块名2"],"note":"一句话说明为何是这几个"}}"""
    raw = llm(prompt)
    out = extract_json(raw)
    if not isinstance(out, dict):
        print("  ✗ 解析失败，原始回包如下：\n" + raw[:2000])
        sys.exit(1)
    picked = [b for b in (out.get("boards") or []) if b in key_map]
    rejected = [b for b in (out.get("boards") or []) if b not in key_map]
    if rejected:
        print(f"  ⚠ 剔除了菜单外的板块名（LLM 编造或改字）: {rejected}")
    print(f"  命中板块: {picked}")
    if out.get("note"):
        print(f"  说明: {out['note']}")
    return picked


def step_candidates(boards: list, key_map: dict, hot: dict) -> list:
    print("\n── 段2b 取板块成分股并集（真实成分，非 LLM 提名）──")
    import akshare as ak

    seen = {}
    for b in boards:
        df = timed_call("成分:" + b, ak.stock_sector_detail,
                        **{"sector": key_map[b]}, seconds=60)
        if df is None or len(df) == 0:
            continue
        for _, r in df.iterrows():
            code = str(r.get("code", "")).strip().zfill(6)
            name = str(r.get("name", "")).strip()
            if not code or not name:
                continue
            if code not in seen:
                seen[code] = {"code": code, "name": name, "boards": [b]}
            elif b not in seen[code]["boards"]:
                seen[code]["boards"].append(b)
    for c in seen.values():
        c["on_hotlist"] = c["code"] in hot
    cands = list(seen.values())
    n_hot = sum(1 for c in cands if c["on_hotlist"])
    print(f"  候选池 {len(cands)} 只（热榜在榜 {n_hot} 只，仅标注不淘汰）")
    return cands


def step_score(event: dict, cands: list, top: int):
    print(f"\n── 段2c LLM 关联分打分 → Top {top} ──")
    if not cands:
        sys.exit("候选池为空，无法打分")
    lines = [f"- {c['code']} {c['name']}｜板块:{'/'.join(c['boards'])}"
             + ("｜**事件主体**" if "事件主体" in c["boards"] else "｜热榜:" + ("是" if c["on_hotlist"] else "否"))
             for c in cands[:80]]
    prompt = f"""事件：{event['event_summary']}（{event['affected_direction']}，{event['category']}）
理由：{event['why']}

候选股票（来自这些事件相关板块的**真实成分股**）：
{chr(10).join(lines)}

给每只股票打**事件关联分**（0-100），只允许依据「股票名称 + 所属板块 + 事件」三者推理，
不要引入任何技术面/基本面/涨跌幅信息（本阶段它们不是判据）。

输入里标注「事件主体」的公司是新闻点名的当事人，它天然是核心关联，但**方向**仍要单独判（受益还是受损）。
评分锚点：
- 85-100 核心受益：公司主营与该事件直接对应（事件的产品/订单/客户就是它）
- 60-84  直接受益或重要供应商：能讲出具体传导路径
- 30-59  细分沾边：板块成分但主营关联偏弱
- 0-29   概念蹭边：只因被归进该板块才出现在这里

⚠ 只知道股票名字、不知道主营时，宁保守：说不出具体传导路径的不得超过 59 分。

只输出 JSON：
{{"picks":[{{"code":"002460","name":"赣锋锂业","score":72,"direction":"利好|利空|中性","link_type":"核心受益|直接受益|细分沾边|概念蹭边",
"logic":"一句话受益传导路径（必须落到具体业务）"}}]}}
按 score 从高到低，最多输出 {top * 2} 条。"""
    raw = llm(prompt, max_tokens=2400)
    out = extract_json(raw)
    if not isinstance(out, dict) or not isinstance(out.get("picks"), list):
        print("  ✗ 解析失败，原始回包如下：\n" + raw[:3000])
        sys.exit(1)
    by_code = {c["code"]: c for c in cands}
    picks = []
    for p in out["picks"]:
        code = str(p.get("code", "")).strip().zfill(6)
        if code not in by_code:
            print(f"  ⚠ 剔除候选池外的代码（LLM 编造）: {code} {p.get('name')}")
            continue
        p["code"] = code
        p["name"] = by_code[code]["name"]
        p["boards"] = by_code[code]["boards"]
        p["on_hotlist"] = by_code[code]["on_hotlist"]
        picks.append(p)
    return picks[:top]


def step_enrich(picks: list):
    """给最终 Top 名单补真实主营（同花顺），作为幻觉检查的独立证据。"""
    print("\n── 独立校验：Top 名单补同花顺主营简介（真实数据，供人工核对幻觉）──")
    import akshare as ak

    for p in picks:
        df = timed_call("主营:" + p["code"], ak.stock_zyjs_ths,
                        **{"symbol": p["code"]}, seconds=45, retries=1)
        biz = ""
        if df is not None and len(df):
            row = df.iloc[0]
            biz = str(row.get("主营业务", "") or "").strip() or str(row.get("产品类型", "") or "").strip()
        p["main_business"] = (biz[:80] + "…") if len(biz) > 80 else (biz or "（未取到）")
        print("  " + p["code"] + " " + p["name"] + " → 主营: " + p["main_business"])
    return picks


def step_nominate(event: dict, ths_themes: list) -> list:
    """兜底候选池：板块菜单接不住这个事件时，让 LLM 提名，再逐只接地核实。"""
    print("\n── 段2' 兜底路径：LLM 提名（板块菜单覆盖不足）──")
    menu = "、".join(ths_themes[:400])
    prompt = f"""事件：{event['event_summary']}（{event['affected_direction']}，{event['category']}）
题材参考表（同花顺真实题材名，可用于对齐口径，不要求必须出自此表）：
{menu}

请提名 15 只**沪深两市**与该事件关联最直接的正股（A股 6 位代码）。硬要求：
- 代码必须是真实存在的 A股代码；不确定就别写，宁少不编
- 优先主营直接对应的公司，其次关键供应商，最后才是同板块跟风股
- 每只写出你预期它靠哪块业务受益（expected_business，用业务词，不要用概念名糊）

只输出 JSON：
{{"nominations":[{{"code":"600519","name":"贵州茅台","expected_business":"预期受益的业务环节"}}]}}"""
    raw = llm(prompt, max_tokens=1600)
    out = extract_json(raw)
    if not isinstance(out, dict) or not isinstance(out.get("nominations"), list):
        print("  ✗ 提名解析失败，原始回包：\n" + raw[:1500])
        return []
    return [n for n in out["nominations"] if str(n.get("code", "")).strip()]


def step_ground(noms: list) -> list:
    """用同花顺主营简介接地：取不到主营=代码不存在；主营=后续打分的唯一事实依据。"""
    import akshare as ak

    print(f"\n── 段2'' 接地核实（{len(noms)} 只，逐只取同花顺真实主营）──")
    grounded = []
    for n in noms:
        code = str(n.get("code", "")).strip().zfill(6)
        df = timed_call("主营:" + code, ak.stock_zyjs_ths,
                        **{"symbol": code}, seconds=40, retries=1)
        biz = ""
        name = ""
        if df is not None and len(df):
            row = df.iloc[0]
            biz = str(row.get("主营业务", "") or "").strip() or str(row.get("产品类型", "") or "").strip()
            name = str(row.get("股票代码", "") or "").strip()
        if not biz:
            print(f"  ✗ {code} {n.get('name','')} 取不到主营 → 剔除（代码不存在或无资料）")
            continue
        grounded.append({
            "code": code,
            "name": str(n.get("name", "")).strip() or code,
            "main_business": biz[:120],
            "expected_business": str(n.get("expected_business", "")).strip(),
            "boards": ["LLM提名(已接地)"],
            "on_hotlist": False,
        })
    print(f"  接地成功 {len(grounded)}/{len(noms)} 只")
    return grounded


def step_score_grounded(event: dict, cands: list, top: int):
    """打分器的唯一事实依据 = 真实主营文本；不引入技术面/基本面字段。"""
    print(f"\n── 段2c' 基于真实主营打关联分 → Top {top} ──")
    lines = [f"- {c['code']} {c['name']}｜真实主营: {c['main_business']}｜提名理由: {c['expected_business']}"
             for c in cands]
    prompt = f"""事件：{event['event_summary']}（{event['affected_direction']}，{event['category']}）

候选公司及其**真实主营简介**（这是唯一可用事实，不要凭印象补充公司业务）：
{chr(10).join(lines)}

对每只打事件关联分（0-100）。判据只能是「真实主营 与 事件」的对应关系：
- 85-100 主营就是事件涉及的产品/服务本身，且事件对它经济上是**利好**
- 60-84  主营是事件的关键供应商或渠道，能从主营文本里指出具体环节
- 30-59  主营沾边但不是主要收入来源
- 0-29   主营与事件无关（哪怕市场把它归进相关题材）

硬要求：logic 必须引用主营简介里的词；引用不出来的，分数不得高于 29。
⚠ 必须单独判 direction：事件对这家公司是利好还是利空？竞争受损、份额被抢、替代逻辑被破坏都是**利空**，即使它与事件高度相关——例如「A 厂商拿到巨额订单」对 A 的竞争对手是利空，不得记作受益。
score = 关联强度（利空股也可高分，它同样值得被关注）；direction 单独写清。
不要使用涨跌幅、估值、技术指标（本阶段它们不是判据）。

只输出 JSON：
{{"picks":[{{"code":"600519","score":72,"link_type":"核心受益|直接受益|细分沾边|概念蹭边",
"direction":"利好|利空|中性","logic":"引用主营原文说清传导路径"}}]}}
按 score 降序，全部候选都要评。"""
    raw = llm(prompt, max_tokens=2600)
    out = extract_json(raw)
    if not isinstance(out, dict) or not isinstance(out.get("picks"), list):
        print("  ✗ 解析失败，原始回包：\n" + raw[:3000])
        return []
    by_code = {c["code"]: c for c in cands}
    picks = []
    for p in out["picks"]:
        code = str(p.get("code", "")).strip().zfill(6)
        if code not in by_code:
            print(f"  ⚠ 剔除候选外的代码（LLM 编造）: {code}")
            continue
        p.update(by_code[code])
        picks.append(p)
    picks.sort(key=lambda x: (x.get("direction") == "利空", -x.get("score", 0)))
    return picks[:top]


def step_ths_themes() -> list:
    """同花顺题材全名，只当『对齐口径的词表』，不用于取成分股。"""
    import akshare as ak

    print("\n── 词表：同花顺题材全名（仅对齐口径，本机取不到成分股）──")
    df = timed_call("THS题材全表", ak.stock_board_concept_name_ths, seconds=90)
    if df is None or len(df) == 0:
        return []
    names = [str(n).strip() for n in df["name"].tolist() if str(n).strip()]
    print(f"  题材 {len(names)} 个")
    return names


def load_concept_map():
    """L1：读 data/concept_map.json（sync_tdx_concepts.py 产）。返回 (菜单名, 全量map) 或 None。"""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "concept_map.json")
    if not os.path.exists(path):
        return None
    try:
        import json as _json
        d = _json.load(open(path, encoding="utf-8"))
        ts = time.mktime(time.strptime(d["fetched_at"][:19], "%Y-%m-%dT%H:%M:%S"))
        if time.time() - ts > 7 * 86400:
            print(f"  ⚠ 快照已过期（{d['fetched_at']}），降级备用源")
            return None
        menu = [n for n, v in d["boards"].items() if v["kind"] in ("concept", "industry")]
        print(f"\n── 段2 原料：TDX 本地快照 {d['n_boards']} 板块 / {d['n_constituents']} 成分"
              f"（{d['fetched_at'][:16]}，菜单={len(menu)}: 概念+行业）──")
        return menu, d["boards"]
    except Exception as e:
        print(f"  ⚠ 快照读取失败（{type(e).__name__}），降级备用源")
        return None


def candidates_from_map(boards: list, boards_map: dict, hot: dict) -> list:
    print("\n── 段2b 从 TDX 快照取板块成分并集 ──")
    seen = {}
    for b in boards:
        for s in boards_map.get(b, {}).get("stocks", []):
            code = s["code"].split(".")[0].zfill(6)
            if code not in seen:
                seen[code] = {"code": code, "name": s["name"], "boards": [b],
                              "on_hotlist": code in hot}
            elif b not in seen[code]["boards"]:
                seen[code]["boards"].append(b)
    cands = list(seen.values())
    print(f"  候选池 {len(cands)} 只（热榜在榜 {sum(1 for c in cands if c['on_hotlist'])} 只，仅标注不淘汰）")
    return cands


def step_protagonists(event: dict, hot: dict):
    """事件主体强制入选（计划 §8.3）：新闻点名公司 → TDX get_match_stkinfo 定位。"""
    names = [n for n in (event.get("protagonists") or []) if str(n).strip()]
    if not names:
        return []
    print(f"\n── 段2p 事件主体定位：{names} ──")
    import subprocess as sp

    def tunnel_ok():
        probe = ('curl -s --connect-timeout 3 -X POST http://127.0.0.1:18709/ '
                 "-H 'Content-Type: application/json; charset=utf-8' "
                 """-d '{"id":0,"method":"get_sector_list","params":{"list_type":0}}' """
                 "| head -c 20")
        return bool(sp.run(["bash", "-c", probe], capture_output=True, timeout=8).stdout.strip())

    fresh = False
    if not tunnel_ok():
        r = sp.run(["ssh", "-M", "-S", "/tmp/spike_tdx_ctl", "-f", "-N",
                    "-L18709:127.0.0.1:17709", "win11"], capture_output=True, timeout=30)
        if r.returncode != 0 or not tunnel_ok():
            print("  ⚠ TDX 隧道不可用，事件主体定位跳过（不阻塞）")
            return []
        fresh = True
    try:
        found = []
        for kw in names:
            body = json.dumps({"id": 1, "method": "get_match_stkinfo",
                               "params": {"key_word": kw}}).encode()
            req = urllib.request.Request(
                "http://127.0.0.1:18709/", data=body,
                headers={"Content-Type": "application/json; charset=utf-8"})
            try:
                d = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace"))
                rows = (d.get("result") or {}).get("Value") or []
            except Exception as e:
                print(f"  ⚠ {kw} 定位失败: {type(e).__name__}")
                continue
            hit = None
            for row in rows:
                nm = str(row.get("Name", ""))
                if nm and kw in nm:  # 只接受名字里真含关键词的，防错配
                    hit = row
                    break
            if hit:
                code = str(hit.get("Code", "")).split(".")[0].zfill(6)
                if code:
                    found.append({"code": code, "name": str(hit.get("Name", "")),
                                  "boards": ["事件主体"], "on_hotlist": code in hot})
                    print(f"  ✅ {kw} → {code} {hit.get('Name')}")
            else:
                print(f"  ⚠ {kw} 无名字含关键词的匹配（候选: {[str(r.get('Name')) for r in rows[:3]]}）")
        return found
    finally:
        if fresh:
            sp.run(["ssh", "-S", "/tmp/spike_tdx_ctl", "-O", "exit", "win11"],
                   capture_output=True, timeout=10)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=6, help="电报流取最近几小时")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--source", choices=["auto", "tdx", "sina"], default="auto",
                    help="映射来源：auto=TDX快照优先,降级sina; tdx=只用快照; sina=直接新浪")
    ap.add_argument("--hot", action="store_true", help="尝试拉东财热榜（本机出口通常被拒）")
    ap.add_argument("--min-cands", type=int, default=8, help="板块成分池少于这个数就走兜底路径")
    ap.add_argument("--event-rank", type=int, default=1, help="取第几顺位事件（跑多次换样本用）")
    ap.add_argument("--exclude", default="", help="已选事件摘要，用；分隔，裁决时避开")
    args = ap.parse_args()

    t0 = time.time()
    print(f"Phase 0 原型 | LLM={LLM_MODEL} @ {LLM_URL} | {time.strftime('%F %T')}")
    news = step_fetch_news(args.hours)
    hot = step_fetch_hotlist(args.hot)
    excludes = [e.strip() for e in args.exclude.split("；") if e.strip()]
    event = step_adjudicate(news, args.event_rank, excludes)

    prots = step_protagonists(event, hot)
    l1 = load_concept_map() if args.source in ("auto", "tdx") else None
    if l1:
        concepts, boards_map = l1
        boards = step_pick_boards(event, concepts, {n: n for n in concepts})
        cands = candidates_from_map(boards, boards_map, hot) if boards else []
    else:
        concepts, key_map = step_fetch_concepts("sina")
        boards = step_pick_boards(event, concepts, key_map)
        cands = step_candidates(boards, key_map, hot) if boards else []

    by_code = {p["code"]: p for p in prots}
    for c in cands:
        by_code.setdefault(c["code"], c)
    cands = list(by_code.values())  # 事件主体已在池里（板块重复的保留事件主体标签）
    print(f"  板块路径候选 {len(cands)} 只（含事件主体 {len(prots)} 只，门槛 {args.min_cands}）")

    if len(cands) >= args.min_cands:
        picks = step_score(event, cands, args.top)
        picks = step_enrich(picks) if picks else []
    else:
        print("  → 覆盖不足，改走提名+接地兜底路径")
        noms = step_nominate(event, step_ths_themes())
        grounded = step_ground(noms)
        picks = step_score_grounded(event, grounded, args.top)

    print(f"\n{'='*72}")
    print(f"事件: {event['event_summary']}  [可交易 {event['tradeability']} / 已定价 {event['priced_in']}]")
    src_label = "板块成分" if boards else "LLM提名+同花顺主营接地"
    print("板块: " + (str(boards) if boards else "（未命中，走提名+接地）") + " | 候选池来源: " + src_label)
    print(f"{'-'*72}")
    for i, p in enumerate(picks, 1):
        flag = ("🎯" if "事件主体" in p.get("boards", []) else "🔥" if p["on_hotlist"] else "  ")
        print(f"{i}. {flag} {p['code']} {p['name']:<10} 关联 {p.get('score')}  {p.get('link_type')}  [{p.get('direction','?')}]")
        print(f"      路径: {p.get('logic')}")
        print(f"      板块: {'/'.join(p['boards'])} | 主营: {p.get('main_business','')}")
    prot_codes = {p["code"] for p in prots}
    missing = prot_codes - {p["code"] for p in picks}
    if missing:
        names = [f"{p['code']} {p['name']}" for p in prots if p["code"] in missing]
        print(f"⛔ 事件主体未进 Top：{'、'.join(names)}（打分器给分不足，人工复核）")
    print(f"{'='*72}\n总耗时 {time.time()-t0:.0f}s")
    print("验收（计划 Phase 0 门）：人工判 Top5 相关性命中 ≥60% → 达标；否则只修 prompt。")


if __name__ == "__main__":
    main()
