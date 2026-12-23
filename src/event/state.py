"""已推送事件的去重状态（盘中自动探测用）。

盘中每小时跑一轮 `--event-screen --event-probe`，拉的是"最近 N 小时"的电报 →
没有去重就会把同一事件（如 18:35 发出的订单公告）在 10:00/11:00/... 每轮重复推送。

状态文件故意放在 runner 的 ``$HOME`` 下（默认 ``~/.dsa-event-state.json``，
可用 ``DSA_EVENT_STATE`` 覆盖），因为 actions/checkout clean 会把 workspace 里
untracked 的 ``data/`` 一并清掉，快照/状态都不跨 run 存活。

🔴 指纹不能只用 LLM 生成的 event_summary：实测同一事件两次裁决措辞不同
（"英伟达、AMD等美股芯片股盘前大跌" vs "美股半导体板块盘前大跌，英伟达、AMD等跌超5%"），
摘要指纹跟着变 → 去重失效。所以：
  - 主指纹 = 首条被引新闻的**标题**（原文，跨轮稳定）归一化后 sha1[:12]；
    无 news_items 时才退回 summary。
  - 另存 summary + 全部被引标题，判定「已推过」时再比：
    标题有交集（归一化、长度≥6）或 summary 2-gram Jaccard ≥ 0.5 → 同样算已推过。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Optional, Union

TTL_SECONDS = 7 * 24 * 3600
SUMMARY_SIM_THRESHOLD = 0.5
KEYWORD_OVERLAP_MIN = 2   # 共享 ≥2 个板块关键词 = 同一题材（2026-12-23 存储长协那对）
CODE_OVERLAP_MIN = 2      # 入选代码重合 ≥2 = 同题材重复（三层去重全挡不住时兜底）


def state_path() -> str:
    """按市场分文件（cn 保持老路径，历史去重记录一条不丢）。

    不分文件会跨市场误杀：第四层「板块关键词共享≥2」让美股遇到 A 股推过的
    「美联储/降息/黄金」就判已推过；第五层更险——zfill(6) 把港股 00700 变成
    A 股 000700（模塑科技），两边互相判重。
    """
    from . import markets
    return markets.state_path_for(markets.current_market())


def _norm(s) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", str(s or ""))


def _titles(event: dict) -> list:
    out = []
    for n in (event or {}).get("news_items") or []:
        t = _norm(n.get("title"))
        if t:
            out.append(t)
    return out


def event_fingerprint(event: Union[dict, str]) -> str:
    """主指纹 = 首条被引新闻标题（原文）归一化后 sha1[:12]；无标题退回摘要。"""
    if isinstance(event, str):
        basis = event
    else:
        titles = _titles(event)
        basis = titles[0] if titles else str((event or {}).get("event_summary", "") or "")
    return hashlib.sha1(_norm(basis).encode("utf-8")).hexdigest()[:12]


def load_pushed(path: Optional[str] = None) -> dict:
    """读状态；兼容旧格式（值直接是时间戳）→ 统一成 {fp: {...}}。"""
    p = path or state_path()
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {}
    if not isinstance(d, dict):
        return {}
    out = {}
    for k, v in d.items():
        if isinstance(v, (int, float)):
            out[k] = {"ts": float(v), "summary": "", "titles": [],
                      "keywords": [], "codes": []}
        elif isinstance(v, dict):
            out[k] = {"ts": float(v.get("ts", 0) or 0),
                      "summary": str(v.get("summary", "") or ""),
                      "titles": list(v.get("titles", []) or []),
                      "keywords": list(v.get("keywords", []) or []),
                      "codes": [str(c) for c in (v.get("codes", []) or [])]}
    return out


def _bigrams(s: str) -> set:
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}


def _summary_sim(a: str, b: str) -> float:
    ba, bb = _bigrams(_norm(a)), _bigrams(_norm(b))
    if not ba or not bb:
        return 0.0
    return len(ba & bb) / len(ba | bb)


def is_pushed(event_or_fp: Union[dict, str], path: Optional[str] = None,
              now: Optional[float] = None) -> bool:
    """该事件是否在 TTL 内已推送过。

    传 dict（推荐）时做三层判：指纹精确相等 / 被引标题有交集 / 摘要相似度 ≥ 0.5；
    传 str 时只做指纹精确比较（兼容旧调用）。
    """
    p = path or state_path()
    t = now if now is not None else time.time()
    pushed = {k: v for k, v in load_pushed(p).items()
              if t - float(v.get("ts", 0) or 0) < TTL_SECONDS}
    if isinstance(event_or_fp, str):
        return event_or_fp in pushed

    ev = event_or_fp or {}
    fp = event_fingerprint(ev)
    if fp in pushed:
        return True
    titles = set(_titles(ev))
    summary = str(ev.get("event_summary", "") or "")
    for entry in pushed.values():
        et = set(entry.get("titles", []) or [])
        if titles and et and any(len(x) >= 6 for x in (titles & et)):
            return True
        if summary and entry.get("summary") and _summary_sim(summary, entry["summary"]) >= SUMMARY_SIM_THRESHOLD:
            return True
        # 第四层：板块关键词重合 ≥2。前三层按"事件文本"判，措辞一换就全漏
        # （17:07「存储芯片长期供应协议」与 18:07「内存芯片长期供货协议」指纹不同、
        #  标题零交集、摘要相似度也低，但讲的是同一件事、TOP5 重合 4/5）
        kws = _keywords(ev)
        ek = set(entry.get("keywords", []) or [])
        if kws and ek and len(kws & ek) >= KEYWORD_OVERLAP_MIN:
            return True
    return False


def _keywords(event: dict) -> set:
    return {str(x).strip() for x in ((event or {}).get("sector_keywords") or [])
            if str(x).strip()}


def codes_repeat(codes, path: Optional[str] = None, now: Optional[float] = None,
                 min_overlap: int = CODE_OVERLAP_MIN) -> Optional[str]:
    """已推送过的某轮与本次入选代码重合 ≥ min_overlap → 返回那轮的指纹（否则 None）。

    兜底第五层：关键词也可能措辞不同（「存储」vs「内存」），但**票**是同一个。
    在 probe 里映射打分之后、返回之前查；命中就换下一个排名，不重复推。
    """
    cs = {str(c) for c in (codes or []) if str(c)}
    if len(cs) < min_overlap:
        return None
    p = path or state_path()
    t = now if now is not None else time.time()
    for fp, v in load_pushed(p).items():
        if t - float(v.get("ts", 0) or 0) >= TTL_SECONDS:
            continue
        if len(cs & set(v.get("codes", []) or [])) >= min_overlap:
            return fp
    return None


def mark_pushed(event_or_fp: Union[dict, str], path: Optional[str] = None,
                now: Optional[float] = None, codes=None) -> None:
    """记录已推送并顺手清理过期条目。

    `codes` = 这轮入选的股票代码：第五层去重要靠它（措辞换了但票是同一批）。
    """
    p = path or state_path()
    t = now if now is not None else time.time()
    pushed = {k: v for k, v in load_pushed(p).items()
              if isinstance(v.get("ts"), (int, float)) and t - float(v["ts"]) < TTL_SECONDS}
    if isinstance(event_or_fp, str):
        fp = event_or_fp
        entry = {"ts": t, "summary": "", "titles": [], "keywords": [], "codes": []}
    else:
        ev = event_or_fp or {}
        fp = event_fingerprint(ev)
        entry = {"ts": t,
                 "summary": str(ev.get("event_summary", "") or ""),
                 "titles": _titles(ev),
                 "keywords": sorted(_keywords(ev)),
                 "codes": [str(c) for c in (codes or []) if str(c)]}
    pushed[fp] = entry
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        tmp = f"{p}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(pushed, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except Exception:
        pass  # 状态写失败不能影响主流程（最坏情况：下次可能重复推一次）
