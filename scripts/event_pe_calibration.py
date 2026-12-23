#!/usr/bin/env python3
"""PE / 市值门槛的后验校准：拿事件台账对后验收益，看「高 PE 的那批后来怎么走」。

台账由 `src/event/telemetry.py` 逐笔追加（含被门槛剔掉的，否则只有幸存者偏差）。
后验收盘价默认读本地 `DATABASE_PATH` 的 `stock_daily`（`--fetch` 才走网络补，
CI/离线不要加）。

🔴 判据纪律（这份脚本存在的意义就是别让它自己编结论）：
  1. 每格样本 < `--min-n`（默认 10）只出数字，**不参与定线**，并明写「样本不足」。
  2. 总样本 < `--min-total`（默认 30）直接输出「PE 阈值保持关闭」，不给候选值。
  3. 后验窗口不全的样本按缺失剔除并计数——**不把「没测到」写成「没出问题」**。

用法：
    ~/dsa-venv/bin/python scripts/event_pe_calibration.py                 # 离线
    ~/dsa-venv/bin/python scripts/event_pe_calibration.py --horizon 10    # 看 10 日
    EVENT_TELEMETRY_PATH=~/dsa-data/event_picks.jsonl DATABASE_PATH=~/dsa-data/stock_analysis.db \\
        ~/dsa-venv/bin/python scripts/event_pe_calibration.py
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
from collections import defaultdict
from typing import Dict, List, Optional

PE_BUCKETS = [(None, 0.0, "PE≤0(亏损)"), (0.0, 20.0, "PE 0-20"), (20.0, 40.0, "PE 20-40"),
              (40.0, 80.0, "PE 40-80"), (80.0, None, "PE 80+")]


def pe_bucket(pe: Optional[float]) -> str:
    if pe is None:
        return "PE缺失"
    for lo, hi, label in PE_BUCKETS:
        if (lo is None or pe > lo) and (hi is None or pe <= hi):
            return label
    return "PE缺失"


def load_rows(path: str) -> tuple[List[dict], int]:
    """返回 (记录, 坏行数)。坏行必须计数并打出来——静默跳过等于丢样本当没事。"""
    rows, bad = [], 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                bad += 1      # 半行（写入被中断/磁盘满）
    return rows, bad


def load_bars(db: str, codes: List[str]) -> Dict[str, List[tuple]]:
    """{code: [(date, close), ...]} 升序。库不存在返回空。"""
    if not os.path.exists(db):
        return {}
    out: Dict[str, List[tuple]] = defaultdict(list)
    con = sqlite3.connect(db)
    try:
        for code in codes:
            cur = con.execute(
                "select date, close from stock_daily where code = ? and close is not null "
                "order by date", (code,))
            out[code] = [(str(d)[:10], float(c)) for d, c in cur.fetchall()]
    finally:
        con.close()
    return dict(out)


def suspect_bars(db: str, codes: List[str]) -> set:
    """疑似「盘中半根」的 bar：写入时点(`created_at`/`updated_at`)的小时落在 09–15
    且日期就等于该 bar 自己的日期 —— 也就是这根日线在收盘前就被写进去了。

    为什么能用这个判据：`save_daily_data` 是 (code,date) 的 UPSERT，盘中跑（事件模式的
    probe 每轮都拉行情）会把**未收盘**的当日 bar 写进去，同日之后再抓才会覆盖成真收盘价。
    从没被重抓过的代码就永远留着盘中价 → 拿它当基准会让后验收益系统性偏高
    （事件股当日多为冲高，盘中价 < 收盘价）。

    返回 `None` 表示**判据不可用**（老库没有这两列）——不能返回空集冒充「查过、干净」，
    那是把「没测到」写成「没问题」。
    """
    if not os.path.exists(db):
        return None
    out = set()
    con = sqlite3.connect(db)
    try:
        cur = con.execute(
            "select code, date, created_at, updated_at from stock_daily "
            "where (substr(created_at,1,10)=substr(date,1,10) "
            "       and substr(created_at,12,2) between '09' and '15') "
            "   or (substr(updated_at,1,10)=substr(date,1,10) "
            "       and substr(updated_at,12,2) between '09' and '15')")
        for code, d, _c, _u in cur.fetchall():
            out.add((str(code), str(d)[:10]))
    except sqlite3.OperationalError:
        return None           # 老库无 created_at/updated_at：判据不可用 ≠ 干净
    finally:
        con.close()
    return out


def fwd_ret(bars: List[tuple], run_date: str, horizon: int,
            px: Optional[float] = None,
            detail: Optional[dict] = None) -> Optional[float]:
    """后验收益。基准的取法决定结论能不能看，所以只允许两种、且分开计数：

    1. **首选 `px`**（选股当时抓到的现价，落台账后不可变）。盘后跑和盘中跑都可比。
    2. 没有 `px` 才退回 K 线基准：取 run_date **之后**第一根 bar 的 close。
       不能用当日 bar：`save_daily_data` 是 (code,date) 的 UPSERT，盘中跑写进去的是
       未收盘半根、同日之后再抓还会被改写 —— 基准价可变，同一份台账跑两次结果不同；
       而且事件股当日多冲高，盘中价当基准会让后验收益**系统性偏高**。

    窗口不足返回 None（调用方计入剔除，绝不当 0 收益）。
    """
    if not bars:
        return None
    base = next((i for i, (d, _) in enumerate(bars) if d > run_date), None)
    if base is None:
        return None
    if px and px > 0:
        j = base + horizon - 1
        if j >= len(bars):
            return None
        if detail is not None:
            detail["dates"] = [bars[j][0]]      # 锚定价模式下只有目标 bar 可能被污染
        return (bars[j][1] / px - 1.0) * 100.0
    if base + horizon >= len(bars):
        return None
    p0, p1 = bars[base][1], bars[base + horizon][1]
    if detail is not None:
        detail["dates"] = [bars[base][0], bars[base + horizon][0]]
    return (p1 / p0 - 1.0) * 100.0 if p0 else None


def cluster_picks_by_topic(rows: List[dict], window_days: int = 5,
                           min_overlap: int = 2):
    """同一题材被反复跑出来的样本，每簇只留**最早那轮**当独立样本。

    为什么需要（2026-12-23 实测台账）：17:07 与 18:07 两轮都在讲存储芯片长协，
    LLM 换了措辞 → 指纹/标题交集/摘要相似度三层去重**全都挡不住**（不同 event_fp），
    但两轮 TOP5 有 4/5 是同一批票（长鑫科技、兆易创新、江波龙、佰维存储）。
    同题材的 picks 后验收益完全相关，算进 n 就是把样本量灌水——
    而 n 是「PE 阈值能不能开」唯一的依据。

    判据（确定性，不靠模型）：两轮的入选代码重叠 ≥ min_overlap 且日期相差 ≤ window_days
    就并到一个簇（并查集传递闭包）。簇内按出现顺序留第一轮，其余整轮剔除、单独计数。
    返回 (kept, n_dropped, n_clusters)。
    """
    from datetime import date

    def _d(x):
        try:
            return date.fromisoformat(str(x.get("run_date", ""))[:10])
        except Exception:
            return None

    runs: Dict[str, dict] = {}
    for i, r in enumerate(rows):
        k = (str(r.get("run_id") or "") or
             f'{r.get("run_date", "")}|{r.get("event_fp", "")}')
        s = runs.setdefault(k, {"codes": set(), "date": _d(r), "first": i})
        c = str(r.get("code", "") or "")
        if c and not r.get("dropped"):
            s["codes"].add(c)
    keys = list(runs)
    parent = {k: k for k in keys}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(keys):
        ra = runs[a]
        for b in keys[i + 1:]:
            rb = runs[b]
            if ra["date"] is None or rb["date"] is None:
                continue
            if abs((ra["date"] - rb["date"]).days) > window_days:
                continue
            if len(ra["codes"] & rb["codes"]) < min_overlap:
                continue
            pa, pb = find(a), find(b)
            if pa != pb:
                parent[max(pa, pb, key=lambda x: runs[x]["first"])] = min(
                    pa, pb, key=lambda x: runs[x]["first"])

    leaders = {}
    for k in keys:
        c = find(k)
        if c not in leaders or runs[k]["first"] < runs[leaders[c]]["first"]:
            leaders[c] = k
    keep = set(leaders.values())
    kept, n_drop = [], 0
    for r in rows:
        k = (str(r.get("run_id") or "") or
             f'{r.get("run_date", "")}|{r.get("event_fp", "")}')
        if k in keep:
            kept.append(r)
        else:
            n_drop += 1
    return kept, n_drop, len(leaders)


def summarize(rows: List[dict], bars: Dict[str, List[tuple]], horizon: int,
              key: str, min_n: int, min_total: int, title: str,
              suspect: Optional[set] = None) -> bool:
    """按 key 分桶出后验收益表；返回「是否够定线」。"""
    cells: Dict[str, List[float]] = defaultdict(list)
    lack = 0
    n_anchor = n_bar = n_suspect = 0
    for r in rows:
        k = str(r.get(key) or "（无）")
        px = r.get("px_at_screen")
        code = str(r.get("code", ""))
        detail = {}
        v = fwd_ret(bars.get(code) or [], str(r.get("run_date", "")), horizon,
                    px=px if isinstance(px, (int, float)) else None, detail=detail)
        if v is None:
            lack += 1
        else:
            if suspect and any((code, d) in suspect for d in detail.get("dates", [])):
                n_suspect += 1
            cells[k].append(v)
            if isinstance(px, (int, float)) and px > 0:
                n_anchor += 1
            else:
                n_bar += 1
    total = sum(len(v) for v in cells.values())
    print(f"\n## {title}｜{horizon} 交易日后验收益")
    print(f"\n| {key} | n | 中位% | 均值% | 胜率% |")
    print("|---|---|---|---|---|")
    enough = total >= min_total
    for k in sorted(cells, key=lambda x: -len(cells[x])):
        vs = cells[k]
        win = 100.0 * len([x for x in vs if x > 0]) / len(vs)
        flag = "" if len(vs) >= min_n else f" ⚠️样本不足(<{min_n})"
        print(f"| {k} | {len(vs)}{flag} | {statistics.median(vs):+.2f} "
              f"| {statistics.mean(vs):+.2f} | {win:.0f} |")
    if not cells:
        print(f"| （无可判定样本） | 0 | - | - | - |")
    print(f"\n可判定 {total} 条；后验窗口不足/无行情 {lack} 条（已剔除，不计入任何一桶）。"
          f"\n基准口径：现价锚 {n_anchor} 条 / 次根K线 {n_bar} 条"
          f"（两种口径混合时**不要**跨行比大小，先看能不能把 K线基准那批补上现价）")
    if suspect is None:
        print("ℹ️ 盘中半根判据不可用：库里缺 created_at/updated_at 列"
              "（**这不是「查过、干净」**，是没法查）")
    else:
        mark = "⚠️ " if n_suspect else "✅ "
        print(f"{mark}盘中半根判据：{n_suspect} 条样本用到的 K 线写入时点落在 09–15 且与 bar 同日"
              + ("——这批收益不可信，定线请先只看有现价锚的样本"
                 if n_suspect else "（这批 K 线都是收盘后写入的）"))
    return enough


def main() -> int:
    try:
        from src.event.telemetry import telemetry_path
    except ImportError:          # 从 scripts/ 直接跑时仓库根不在 sys.path
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from src.event.telemetry import telemetry_path

    ap = argparse.ArgumentParser(description="事件选股 PE/市值门槛后验校准")
    ap.add_argument("--jsonl", default="", help="台账路径（默认取 EVENT_TELEMETRY_PATH/库同目录）")
    ap.add_argument("--db", default="", help="SQLite 路径（默认取 DATABASE_PATH）")
    ap.add_argument("--horizon", type=int, default=5, help="后验交易日数（默认 5）")
    ap.add_argument("--min-n", type=int, default=10, help="每格最小样本，不足不参与定线")
    ap.add_argument("--min-total", type=int, default=30, help="总样本门槛，不足不给候选阈值")
    a = ap.parse_args()

    jl = os.path.expanduser(a.jsonl or telemetry_path())
    db = os.path.expanduser(a.db or os.environ.get("DATABASE_PATH", "./data/stock_analysis.db"))
    if not os.path.exists(jl):
        print(f"❌ 没有台账文件：{jl}\n   （事件模式跑过之后才会生成；"
              f"Actions 上要确认 DATABASE_PATH 指向工作区外，否则每轮被清）")
        return 1
    rows, bad = load_rows(jl)
    # 同一事件同一标的只算一条：盘中 probe 每小时跑、推送失败会重试、手动可重跑，
    # 重复行不是独立样本（同一天的后验收益完全相关），留着就是把 n 灌水
    seen, uniq = set(), []
    for r in rows:
        fp = str(r.get("event_fp") or "") or (str(r.get("run_date", "")) + "|"
                                             + str(r.get("event_summary", ""))[:40])
        k = (fp, str(r.get("code", "")))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)
    dup = len(rows) - len(uniq)
    rows = uniq
    rows, n_topic_drop, n_topic_clusters = cluster_picks_by_topic(rows)
    picked = [r for r in rows if not r.get("dropped")]
    dropped = [r for r in rows if r.get("dropped")]
    print(f"台账 {jl}\n共 {len(rows)} 条（重复事件标的已去重 {dup} 条；"
          f"同题材簇去重 {n_topic_drop} 条，剩 {n_topic_clusters} 个题材簇，"
          f"簇内只留最早那轮当独立样本）："
          f"入选 {len(picked)}、门槛剔除 {len(dropped)}"
          + (f"、**坏行 {bad} 条已跳过**（台账可能被中断写入截断，查一下）" if bad else ""))
    for r in picked:
        r["pe_bucket"] = pe_bucket(r.get("pe_ttm"))

    codes = sorted({str(r.get("code", "")) for r in rows})
    bars = load_bars(db, codes)
    suspect = suspect_bars(db, codes)
    if not bars:
        print(f"⚠️ {db} 里读不到行情（stock_daily 为空或库不存在）——"
              f"后验收益无法计算；等库攒出历史再跑，或先手动补数据")
        return 1

    ok1 = summarize(picked, bars, a.horizon, "pe_bucket", a.min_n, a.min_total,
                    "按 PE 分桶（入选股）", suspect=suspect)
    summarize(picked, bars, a.horizon, "chain", a.min_n, a.min_total,
              "按产业链环节（入选股）", suspect=suspect)
    summarize(picked, bars, a.horizon, "stage_role", a.min_n, a.min_total,
              "按矿/铲子定位（入选股）", suspect=suspect)
    if dropped:
        summarize(dropped, bars, a.horizon, "name", a.min_n, a.min_total,
                  "被市值门槛剔掉的（验证门槛本身）", suspect=suspect)

    print("\n## 结论")
    if not ok1:
        print(f"样本不足（可判定 < {a.min_total}）→ **PE 阈值保持关闭**（`EVENT_PE_MAX` 不设值）。"
              f"\n继续攒：每次事件模式跑完自动追加台账，攒够再看这张表。")
        return 0
    print("样本量已达门槛，可以讨论分环节的 PE 线——但**先人工核这三件事再改代码**：\n"
          "  1. 每格 n 是否都 ≥ min-n（表里带 ⚠️ 的格不算数）；\n"
          "  2. 后验窗口是否覆盖不同市场环境（只在一段单边行情里攒的样本会骗人）；\n"
          "  3. 「高 PE 后来差」是否在同环节内部成立（环节间的差异不能当 PE 结论用）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
