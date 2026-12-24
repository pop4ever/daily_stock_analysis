"""事件选股台账：每次事件模式把「选了谁、当时什么估值、模型自评的环节定位」逐笔追加落盘。

为什么要它：PE 上限这类阈值不能拍脑袋定（事件语境下设备/材料/模块的合理倍数差好几倍）。
唯一诚实的做法是先攒样本，再回头看「高 PE 的那批后来怎么走」。没有台账就攒不出证据。

落在哪：`EVENT_TELEMETRY_PATH`，默认与 `DATABASE_PATH` 同目录的 `event_picks.jsonl`
（Actions 上 DATABASE_PATH 指到工作区外，否则每轮 checkout 会把 data/ 清掉，
台账永远攒不起来）。

纪律：写台账是**旁路**，任何异常都吞掉转 warn——它绝不能把分析主流程带崩。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Callable, List

FIELDS = ("pe_ttm", "pe_dyn", "pb", "dy_ratio", "mcap_yi", "float_mcap_yi")


def telemetry_path() -> str:
    p = os.environ.get("EVENT_TELEMETRY_PATH", "").strip()
    if p:
        return os.path.expanduser(p)
    db = os.environ.get("DATABASE_PATH", "./data/stock_analysis.db").strip() or "./data/stock_analysis.db"
    return os.path.join(os.path.dirname(os.path.expanduser(db)) or ".", "event_picks.jsonl")


def _run_id() -> str:
    """同日多轮要分得开：CI 用 GITHUB_RUN_ID，本地退化到时间戳+pid。"""
    rid = (os.environ.get("GITHUB_RUN_ID") or "").strip()
    if rid:
        return f"gh-{rid}"
    return f"local-{datetime.now().strftime('%Y%m%d%H%M%S')}-{os.getpid()}"


def _event_fp(event: dict) -> str:
    """事件指纹做去重键：盘中 probe 每小时跑，同一事件可能重记（推送失败重试、
    手动重跑），校准按 (event_fp, code) 取首条才不会把 n 灌水。"""
    try:
        from src.event.state import event_fingerprint
        return event_fingerprint(event or {})[:12]
    except Exception:  # noqa: BLE001  旁路：退化到校准侧用 日期+摘要 兜底
        return ""


def _market() -> str:
    from . import markets
    return markets.current_market()


def build_records(event: dict, screen: dict, run_date: str = "") -> List[dict]:
    """picks + 被门槛剔掉的都记（后者 dropped=True），不然只剩幸存者偏差。"""
    run_date = run_date or datetime.now().strftime("%Y-%m-%d")
    run_id, event_fp = _run_id(), _event_fp(event)
    recorded_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    tags = ((screen.get("deep_dive") or {}).get("tags") or {})
    ev = event or {}
    rows: List[dict] = []
    # avoid = 受损方（避开清单）：以前根本不在这里 → 台账只看得见买入的，看不见"当时叫你别买的"
    for key, dropped in (("picks", False), ("dropped_valuation", True), ("avoid", True)):
        for p in screen.get(key) or []:
            code = str(p.get("code", ""))
            v = p.get("val") or {}
            prov = v.get("prov") or {}
            comp = p.get("comp") or {}
            tg = tags.get(code) or {}
            rows.append({
                # 移植 P0：市场归属。历史 63 行没有这个键（当时只有 A 股，可回填 cn）；
                # 等港股台账写起来再补就只能靠猜——与「同题材灌水」同类样本 n 独立性错误。
                "market": _market(),
                "run_date": run_date,
                # 同日多轮/重复探测的溯源与去重键（校准按 (event_fp, code) 取首条）
                "run_id": run_id,
                "event_fp": event_fp,
                "recorded_at": recorded_at,
                "code": code,
                "name": p.get("name", ""),
                "dropped": dropped,
                "drop_reason": p.get("dropped_reason") or (
                    "受损方：不进买入清单（A 股个股做空不可执行，仅作风险提示）"
                    if key == "avoid" else ""),
                # 事件属性（同一事件的多只共享，便于按事件聚类）
                "event_summary": str(ev.get("event_summary", ""))[:120],
                "category": ev.get("category", ""),
                # 事件级方向（整条事件的定性）
                "direction": ev.get("direction", ""),
                "impact_tier": ev.get("impact_tier", ""),
                "gate_why": ev.get("gate_why", ""),
                # 每只票自己的方向：G1 硬闸判的是这个。以前只有事件级 → 台账答不了
                # 「这只当时被判利空吗」
                "p_direction": p.get("direction", ""),
                # 卡片上那个「直接受损」；以前没落库（41/41 全 None）→ 台账才能按方向复盘
                "link_type": p.get("link_type", ""),
                # 独立复核的方向：攒「打分方向 vs 复核方向 vs 后验收益」三者关系
                "dir_recheck": p.get("dir_recheck", ""),
                "dir_recheck_why": p.get("dir_recheck_why", ""),
                "priced_tier": ev.get("priced_tier", ""),
                # 排序依据（复盘「模型自评环节 vs 后来走势」时要能拆开各项）
                "comp_total": comp.get("total"),
                "comp_parts": comp.get("parts") or {},
                "benefit_median": p.get("benefit_median"),
                "benefit_spread": p.get("benefit_spread"),
                "n_samples": p.get("n_samples"),
                "n_runs": p.get("n_runs"),
                "unstable": bool(comp.get("unstable")),
                "no_evidence": bool(comp.get("no_evidence")),
                "chain": tg.get("chain", ""),
                "stage_role": tg.get("stage_role", ""),
                # 当日估值快照（校准就是拿这些数分桶对后验收益）
                **{k: v.get(k) for k in FIELDS},
                "val_src": v.get("src", ""),
                # 字段级来源：两源 PE 口径不同，混桶等于两种估计量取平均
                "pe_src": (prov.get("pe_ttm") or {}).get("src", ""),
                "mcap_src": (prov.get("mcap_yi") or {}).get("src", ""),
                # 选股当时的现价：后验收益的不可变基准锚（当日 K 线会被 UPSERT 改写）
                "px_at_screen": v.get("px"),
                "val_missing": bool(p.get("val_missing")),
            })
    return rows


def record(event: dict, screen: dict, warn: Callable[[str], None] = print) -> str:
    """追加写；返回落盘路径（空串表示没写）。失败只 warn。"""
    rows = build_records(event, screen)
    if not rows:
        return ""
    path = telemetry_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        warn(f"事件台账追加 {len(rows)} 条 → {path}")
        return path
    except Exception as e:  # noqa: BLE001
        warn(f"事件台账写入失败 {type(e).__name__}: {str(e)[:80]}（不影响本轮分析）")
        return ""
