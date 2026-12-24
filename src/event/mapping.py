# -*- coding: utf-8 -*-
"""段2 事件→股票：板块候选 → 事件主体 → 粗筛 → 主营接地 → 关联打分。

三层映射（计划 §8.3）：
  L1 TDX 快照（data/concept_map.json，sync_tdx_concepts.py 每日 17:00 更新）
  L2 新浪概念（akshare，本机可达；L1 过期/缺失时兜底）
  L3 LLM 提名 + 主营接地（板�块接不住时；同时是存在性校验）

打分纪律（结构性保证，不是 prompt 恳求）：打分器的输入字段里没有技术面/基本面/行情数据，
它们只在段3（DSA 每股分析）里出现。主营文本是唯一事实锚（防幻觉关联）。
"""
from __future__ import annotations

import json
import os
import re
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

from .discovery import call_with_timeout
from . import tdx_client
from .llm import EventLLMError, chat_json

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONCEPT_MAP = os.path.join(REPO, "data", "concept_map.json")
BIZ_CACHE = os.path.join(REPO, "data", "main_business_cache.json")
BIZ_TTL_DAYS = 30
# 本地端口单一真源在 tdx_client（隧道由 launchd com.homelab.tdx-tunnel 常驻维护）；
# 本模块不起、不杀、不关隧道——原先自己起 master + lsof kill 的写法会造成互相拆线
TDX_LOCAL_PORT = tdx_client.LOCAL_PORT


class BudgetSkip(Exception):
    """内部哨兵：预算用完时跳出「增强型」阶段（不当作故障）。"""


class Budget:
    """`screen()` 的总时长预算：超了不再做「增强型」工作，带着已有结果降级返回。

    为什么必须有（2026-12-23 架构评审）：能超穿 CI `timeout-minutes` 的是 LLM 段，
    不是估值段——粗筛最坏 3 轮 × 11 批、单批单次 480s（含重试）。而 job 被 kill 的代价
    比「结果保守」大得多：台账不落、marker 不写、这一轮 LLM 调用全白烧。

    只闸**增强型**工作（粗筛多出来的轮/批、多出来的采样、深挖、估值门槛）；
    收敛型工作（粗筛本身、打分本身）跳过会让后面根本没法跑，不闸。
    """

    def __init__(self, seconds: float, warn: Callable[[str], None] = print):
        self.deadline = time.monotonic() + max(0.0, seconds)
        self.warn = warn
        self.exceeded = ""

    def over(self, stage: str) -> bool:
        if not self.exceeded and time.monotonic() > self.deadline:
            self.exceeded = stage
            self.warn(f"⏱ 超出事件模式时长预算（EVENT_SCREEN_BUDGET_SEC），"
                      f"从「{stage}」起降级：跳过增强型步骤，用已有结果出卡")
        return bool(self.exceeded)

    @classmethod
    def from_env(cls, warn: Callable[[str], None] = print) -> "Budget":
        try:
            sec = float(os.environ.get("EVENT_SCREEN_BUDGET_SEC", "1200"))
        except ValueError:
            sec = 1200.0
        return cls(sec, warn=warn)


# ---------- L1 快照 / L2 新浪 ----------
def classify_board_code(code: str) -> str:
    try:
        n = int(str(code).split(".")[0])
    except (ValueError, TypeError):
        return "other"
    if n >= 881000:
        return "industry"
    if 880201 <= n <= 880399:
        return "region"
    if 880400 <= n <= 880999:
        return "concept"
    return "special"


def load_concept_map(path: str = CONCEPT_MAP, stale_days: int = 7,
                     warn: Callable[[str], None] = print):
    """返回 (板块名列表, {名: {"code","kind","stocks":[{code,name}]}}) 或 None。"""
    if not os.path.exists(path):
        warn("无 TDX 快照（先跑 scripts/sync_tdx_concepts.py）→ 降级新浪")
        return None
    try:
        d = json.load(open(path, encoding="utf-8"))
        ts = time.mktime(time.strptime(d["fetched_at"][:19], "%Y-%m-%dT%H:%M:%S"))
        if time.time() - ts > stale_days * 86400:
            warn(f"TDX 快照已过期（{d['fetched_at'][:10]}）→ 降级新浪")
            return None
        menu = [n for n, v in d["boards"].items() if v.get("kind") in ("concept", "industry")]
        warn(f"TDX 快照 {d['n_boards']} 板块 / {d['n_constituents']} 成分"
             f"（{d['fetched_at'][:16]}，菜单 {len(menu)}）")
        return menu, d["boards"]
    except Exception as e:
        warn(f"快照读取失败 {type(e).__name__} → 降级新浪")
        return None


def _sina_fallback(warn: Callable[[str], None] = print):
    import akshare as ak

    df = call_with_timeout(ak.stock_sector_spot, kwargs={"indicator": "概念"}, seconds=60)
    if df is None or len(df) == 0:
        return None
    names, label_map = [], {}
    name_col = "板块" if "板块" in df.columns else df.columns[1]
    for _, r in df.iterrows():
        nm, lb = str(r[name_col]).strip(), str(r["label"]).strip()
        if nm and lb and nm not in label_map:
            names.append(nm)
            label_map[nm] = lb
    warn(f"新浪概念 {len(names)} 个（L2）")
    return names, label_map


def _sina_constituents(label: str) -> List[dict]:
    import akshare as ak

    df = call_with_timeout(ak.stock_sector_detail, kwargs={"sector": label}, seconds=60)
    if df is None or len(df) == 0:
        return []
    out = []
    for _, r in df.iterrows():
        out.append({"code": str(r.get("code", "")).strip().zfill(6),
                    "name": str(r.get("name", "")).strip()})
    return [x for x in out if x["code"] and x["name"]]


# ---------- 事件主体 ----------


def _tdx_rpc(method: str, params: dict, timeout: int = 15) -> Optional[list]:
    """转发给共用客户端。不吞错误由 `tdx_client.rpc` 保证
    （2026-12-22 教训：curl `-X` 后漏 POST 被静默吞掉，一整晚看起来都像「隧道挂了」）。"""
    return tdx_client.rpc(method, params, timeout=timeout)


def _tunnel_ok() -> bool:
    return tdx_client.ok(timeout=6)


def _tunnel_ready(warn) -> bool:
    """只**等** launchd 维护的隧道就绪，等不到就降级。

    这里刻意没有「起隧道」和「探测超时就 lsof kill 占端口进程」两件事：
    探测超时不等于进程死亡（上位机被同步脚本打满时会慢过探针超时），
    上一版据此杀进程，杀掉的可能是每日同步脚本**正在用的健康 master**。
    """
    return tdx_client.wait_ready(warn=warn)


def locate_protagonists(names: List[str],
                        warn: Callable[[str], None] = print) -> List[dict]:
    """新闻点名公司 → TDX get_match_stkinfo 模糊匹配（只接受名字含关键词的命中）。"""
    names = [n for n in (names or []) if str(n).strip()]
    if not names:
        return []
    if not _tunnel_ready(warn):
        return []
    try:
        found = []
        for kw in names:
            rows = _tdx_rpc("get_match_stkinfo", {"key_word": kw}) or []
            hit = next((r for r in rows if kw in str(r.get("Name", ""))), None)
            if hit:
                code = str(hit.get("Code", "")).split(".")[0].zfill(6)
                if code:
                    found.append({"code": code, "name": str(hit.get("Name", "")),
                                  "boards": ["事件主体"], "on_hotlist": False})
                    warn(f"事件主体: {kw} → {code} {hit.get('Name')}")
            else:
                warn(f"事件主体 {kw} 无名字含关键词的匹配"
                     f"（候选: {[str(r.get('Name')) for r in rows[:3]]}）")
        return found
    except Exception as exc:  # noqa: BLE001  主角定位是增强，失败不阻塞整轮
        warn(f"事件主体定位失败，跳过（不阻塞）: {type(exc).__name__}: {str(exc)[:80]}")
        return []


# ---------- 板块挑选 ----------
def pick_boards(event: dict, menu: List[str],
                warn: Callable[[str], None] = print) -> List[str]:
    prompt = f"""真实可用的概念板块全表：
{"、".join(menu)}

事件：{event['event_summary']}（{event.get('direction', '')}）
关键词：{event.get('sector_keywords')}
{("受益逻辑：" + event['why_beneficiary']) if event.get('why_beneficiary') else ""}
{("受损逻辑：" + event['why_victim']) if event.get('why_victim') else ""}
{("可买一侧：" + event['buy_side']) if event.get('buy_side') else ""}

从**上面这张表里**选出与事件关联最直接的 1-5 个板块名。硬要求：
- **只做多**：优先选「可买一侧」所在板块。受损方板块只有在能顺带指出
  「谁的对手被压制 / 谁转单受益」时才选；纯受损板块选进来等于推一份不能买的名单
- 必须是表里逐字存在的名字，一个字都不能改；表里没有就不硬凑，返回空数组
- 优先细分板块（'固态电池'优于'新能源汽车'）
- 万金油板块（'华为概念'这类）不选

只输出 JSON：{{"boards":["板块名"],"note":"一句话理由"}}"""
    out = chat_json(prompt, max_tokens=400)
    menu_set = set(menu)
    picked = [b for b in (out.get("boards") or []) if b in menu_set]
    rejected = [b for b in (out.get("boards") or []) if b not in menu_set]
    if rejected:
        warn(f"剔除菜单外板块名（LLM 编造/改字）: {rejected}")
    if picked and out.get("note"):
        warn(f"选板理由: {out['note']}")
    return picked


# ---------- 候选池 ----------
def candidates_from_map(boards: List[str], boards_map: dict) -> List[dict]:
    seen: Dict[str, dict] = {}
    for b in boards:
        for s in (boards_map.get(b, {}) or {}).get("stocks", []):
            code = str(s.get("code", "")).split(".")[0].zfill(6)
            if not code:
                continue
            if code not in seen:
                seen[code] = {"code": code, "name": s.get("name", ""),
                              "boards": [b], "on_hotlist": False}
            elif b not in seen[code]["boards"]:
                seen[code]["boards"].append(b)
    return list(seen.values())


def candidates_from_sina(boards: List[str], label_map: dict) -> List[dict]:
    seen: Dict[str, dict] = {}
    for b in boards:
        for s in _sina_constituents(label_map[b]):
            if s["code"] not in seen:
                seen[s["code"]] = {"code": s["code"], "name": s["name"],
                                   "boards": [b], "on_hotlist": False}
            elif b not in seen[s["code"]]["boards"]:
                seen[s["code"]]["boards"].append(b)
    return list(seen.values())


# ---------- 粗筛（§9 必修问题：大板块把候选池撑到 1586 只，任意截断是运气） ----------
def coarse_filter(event: dict, cands: List[dict], batch: int = 150, target: int = 60,
                  max_rounds: int = 3,
                  llm_json: Optional[Callable] = None,
                  warn: Callable[[str], None] = print,
                  budget: Optional[Budget] = None) -> List[dict]:
    """多轮批量 LLM 粗筛，把候选收敛到 ≤ target。事件主体豁免；批失败 fail-open 整批保留。

    首版教训（2026-12-22 实跑 1586→1155，等于没筛）：指令写“宁保守保留”模型就真保守。
    改成给每批**硬预算**（per_batch），超了再跑一轮，最多 max_rounds 轮。
    """
    if len(cands) <= target:
        return cands
    llm_json = llm_json or (lambda p, m: chat_json(p, max_tokens=m))
    prot_codes = {c["code"] for c in cands if "事件主体" in c.get("boards", [])}
    theses = _event_narrative(event)
    kept = cands
    rnd = 0
    while len(kept) > target and rnd < max_rounds:
        rnd += 1
        n_batches = (len(kept) + batch - 1) // batch
        per_batch = max(3, -(-target // n_batches))
        new_kept: List[dict] = []
        for i in range(0, len(kept), batch):
            if budget and budget.over(f"粗筛 r{rnd}"):
                new_kept.extend(kept[i:])     # fail-open：没处理的批整批保留，别凭空丢股票
                break
            chunk = kept[i:i + batch]
            lines = [f"- {c['code']} {c['name']}｜板块:{'/'.join(c['boards'])}" for c in chunk]
            prompt = f"""事件：{event['event_summary']}（{event.get('direction', '')}）{theses}

候选股票（真实板块成分，第 {rnd} 轮粗筛，本批 {len(chunk)} 只）：
{chr(10).join(lines)}

粗筛：剔除与事件**业务上没有对应关系**的候选。本批**最多保留 {per_batch} 只**
与事件传导路径最直接的（纯板块蹭边、主营无关的一律剔除；宁可少不可滥）。

只输出 JSON：{{"keep":["代码",...]}}（本批要保留的代码，最多 {per_batch} 个）"""
            try:
                out = llm_json(prompt, 1500)
            except EventLLMError as e:
                warn(f"粗筛 r{rnd} 批失败（整批保留）: {e}")
                new_kept.extend(chunk)
                continue
            keep = {x for x in (out.get("keep") or []) if isinstance(x, str)}
            new_kept.extend(c for c in chunk
                            if c["code"] in keep or c["code"] in prot_codes)
        if new_kept:
            kept = new_kept
        else:
            warn("粗筛一轮后为空（fail-safe 保留上一轮）")
        if budget and budget.exceeded:
            break
    if budget and budget.exceeded and len(kept) > target * 3:
        # 超预算且没收敛：不能把上千只丢给打分（那是几十批 LLM）。
        # 截断按**命中相关板块的数量**降序——代码算得出的相关性信号，不靠模型再判一次
        kept.sort(key=lambda c: -len(c.get("boards") or []))
        warn(f"粗筛被时长预算截断 {len(kept)} → {target * 3}（按命中板块数排序保留）")
        kept = kept[:target * 3]
    warn(f"粗筛 {len(cands)} → {len(kept)}（{rnd} 轮，目标 ≤{target}）")
    return kept


# ---------- 主营接地（THS，带持久缓存） ----------
def _biz_cache_load() -> dict:
    try:
        return json.load(open(BIZ_CACHE, encoding="utf-8"))
    except Exception:
        return {}


def _biz_cache_save(cache: dict):
    os.makedirs(os.path.dirname(BIZ_CACHE), exist_ok=True)
    tmp = BIZ_CACHE + ".tmp"
    json.dump(cache, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, BIZ_CACHE)


def fetch_main_business(code: str, name: str = "") -> Optional[str]:
    import akshare as ak

    df = call_with_timeout(ak.stock_zyjs_ths, kwargs={"symbol": code}, seconds=30)
    if df is None or len(df) == 0:
        return None
    row = df.iloc[0]
    return (str(row.get("主营业务", "") or "").strip()
            or str(row.get("产品类型", "") or "").strip()
            or None)


def ground(cands: List[dict], ttl_days: int = BIZ_TTL_DAYS,
           warn: Callable[[str], None] = print) -> Tuple[List[dict], int]:
    """给候选补同花顺真实主营（30 天持久缓存）。取不到 → 用旧缓存或空串，不编造。"""
    cache = _biz_cache_load()
    now = time.time()
    misses = 0
    fetched = 0
    max_fetch = 200  # 粗筛失效的保险丝：单轮最多 200 次 HTTP，其余留空（打分会保守处理）
    for c in cands:
        if fetched >= max_fetch:
            c["main_business"] = (cache.get(c["code"], {}) or {}).get("business") or ""
            continue
        ent = cache.get(c["code"])
        if ent and now - ent.get("epoch", 0) < ttl_days * 86400:
            c["main_business"] = ent.get("business") or ""
            continue
        if fetched >= max_fetch:
            continue
        fetched += 1
        try:
            biz = fetch_main_business(c["code"])
        except Exception as e:
            warn(f"主营 {c['code']} 失败 {type(e).__name__}")
            biz = None
        misses += 1
        if biz:
            cache[c["code"]] = {"business": biz[:200], "epoch": now,
                                "name": c.get("name", "")}
            c["main_business"] = biz[:200]
        elif ent:  # 拉失败但有旧缓存：宁旧勿无，不刷新时间戳
            c["main_business"] = ent.get("business") or ""
        else:
            c["main_business"] = ""
    if misses:
        _biz_cache_save(cache)
    return cands, misses


# ---------- 提名兜底（L3，spike 验证 45/45 接地成功） ----------
def nominate(event: dict, ths_themes: Optional[List[str]] = None) -> List[dict]:
    prompt = f"""事件：{event['event_summary']}（{event.get('direction', '')}，
关键词：{event.get('sector_keywords')}）
{_event_narrative(event)}

请提名 15 只**沪深两市**与该事件关联最直接的正股（A股 6 位代码）。硬要求：
- 代码必须真实存在；不确定就不写，宁少不编
- 优先主营直接对应的公司，其次关键供应商，最后同板块跟风股
- 每只写出预期受益/受损的业务环节（expected_business，用业务词不用概念名）

只输出 JSON：
{{"nominations":[{{"code":"600519","name":"贵州茅台","expected_business":"业务环节"}}]}}"""
    out = chat_json(prompt, max_tokens=1600)
    noms = []
    for n in (out.get("nominations") or []):
        code = str(n.get("code", "")).strip().zfill(6)
        if code:
            noms.append({"code": code, "name": str(n.get("name", "")).strip(),
                         "expected_business": str(n.get("expected_business", "")).strip(),
                         "boards": ["LLM提名"], "on_hotlist": False})
    return noms


def ground_nominees(noms: List[dict],
                    warn: Callable[[str], None] = print) -> List[dict]:
    """提名路径的接地=存在性校验：取不到主营的直接剔除（防编造代码）。"""
    grounded = []
    for n in noms:
        biz = None
        try:
            biz = fetch_main_business(n["code"])
        except Exception:
            pass
        if not biz:
            warn(f"剔除（取不到主营，代码可疑）: {n['code']} {n.get('name')}")
            continue
        n["main_business"] = biz[:200]
        grounded.append(n)
    warn(f"提名接地 {len(grounded)}/{len(noms)} 通过")
    return grounded


# ---------- 打分 ----------
def _event_narrative(event: dict) -> str:
    parts = []
    if event.get("why_beneficiary"):
        parts.append(f"受益叙事：{event['why_beneficiary']}")
    if event.get("why_victim"):
        parts.append(f"受损叙事：{event['why_victim']}")
    if event.get("why"):
        parts.append(f"裁决理由：{event['why']}")
    return "；".join(parts)


SCORE_PROMPT = """事件：{event_summary}（{direction}，{category}，priced_tier={priced_tier}）
{narrative}

候选公司（**真实主营简介**是唯一可用事实，不要凭印象补充公司业务）：
{cand_lines}

对每只打事件关联分（0-100）。判据只能是「真实主营 与 事件」的对应关系：
- 85-100 主营就是事件涉及的产品/服务本身（且对该司是利好方向）
- 60-84  主营是事件关键供应商/渠道，能从主营文本指出具体环节
- 30-59  主营沾边但非主要收入来源
- 0-29   主营与事件无关（哪怕市场把它归进相关题材）

标注「事件主体」的公司是新闻点名的当事人，天然核心关联，但方向仍要单独判。
{direction_note}
硬要求：logic 必须引用主营原文里的词（≤40字，别展开长文）；引用不出来，分数不得高于 29。
不用涨跌幅/估值/技术指标（本阶段它们不是判据）。

只输出 JSON（**只输出你判断关联分最高的前 20 只**，其余不要输出——宁精勿全，
输出过长会被截断导致整包作废）：
{{"why_these_stocks":"为什么是这几只（≤180字，三段：①事件→哪个环节→谁收钱/谁受损的
传导链；②这几只的共同主营特征（引用主营原文用词）；③同板块里主营不沾边因而落选的
是哪类公司，点名 1-2 个代表）",
"picks":[{{"code":"600519","score":72,"direction":"利好|利空|中性",
"link_type":"核心受益|直接受益|细分沾边|概念蹭边|直接受损",
"logic":"引用主营原文的传导路径（≤40字）",
"rank_note":"凭什么都比下一只高（≤24字，说差异点，别重复 logic）",
"anchor":"从该行主营文本里**逐字摘录**的证据词（2-8字，必须是原文连续片段；"
"摘不出来就留空字符串，不许改写、不许用板块名代替）"}}]}}
按 score 降序。"""


# ── 证据验真与主营核心度（代码算，不信任模型的自我声明）──
# 2026-12-22 实测：同一个打分 prompt 重复打 3 次，同一只股票分数极差中位数 7 分、
# 最坏 22 分，第 4 名能跳到第 10 名甚至落榜——所以 ①分数必须多次采样 ②"引用了
# 主营原文"这种话必须由代码逐字核验，不能听模型说。
def verify_anchor(anchor: str, mainbiz: str) -> dict:
    """逐字核验模型摘录的证据词，并给出它在主营文本里的位置分档。

    主营简介惯例是按收入贡献排序，所以"命中位置越靠前"≈"该业务越核心"。
    这是近似不是铁证，卡片口径里写清楚。
    """
    a = str(anchor or "").strip()
    mb = str(mainbiz or "")
    if not a or a not in mb:
        return {"verified": False, "anchor": a, "pos": None, "core_score": 0.0}
    idx = mb.index(a)
    rel = idx / max(1, len(mb))
    if rel <= 0.15:
        core, tier = 1.0, "主营首位"
    elif rel <= 0.45:
        core, tier = 0.65, "主营中段"
    else:
        core, tier = 0.3, "主营尾部"
    return {"verified": True, "anchor": a, "pos": idx,
            "core_score": core, "core_tier": tier}


def median_of(values):
    """3 次采样的中位数（丢极值取中间，比均值抗单次跑偏）。"""
    vs = sorted(float(v) for v in values if v is not None)
    if not vs:
        return 0.0
    n = len(vs)
    return float(vs[n // 2]) if n % 2 else (vs[n // 2 - 1] + vs[n // 2]) / 2.0


# 合成分权重（写死并进卡片口径，改权重要同步改测试与文档）
WEIGHTS = {"evidence": 20, "core": 20, "benefit": 30, "directness": 20}
UNSTABLE_SPREAD = 10   # 3 次采样极差超过它就标「位次不稳」


def composite_pick(pick: dict) -> dict:
    """把四段可核对的分合成一个数，并返回逐段构成（卡片要展示，不留黑箱）。"""
    ev = pick.get("anchor_verified") or {}
    n_boards = len(pick.get("boards", []) or [])
    named = pick.get("event_role") == "事件主体"
    benefit = float(pick.get("benefit_median", 0.0) or 0.0)   # 0-100，模型 3 次中位

    s_evidence = WEIGHTS["evidence"] if ev.get("verified") else 0.0
    s_core = round(WEIGHTS["core"] * float(ev.get("core_score", 0.0) or 0.0), 1)
    s_benefit = round(WEIGHTS["benefit"] * max(0.0, min(100.0, benefit)) / 100.0, 1)
    s_direct = (WEIGHTS["directness"] * 0.6 if named else 0.0) + min(8.0, n_boards * 4.0)
    total = round(s_evidence + s_core + s_benefit + s_direct, 1)
    spread = pick.get("benefit_spread", 0) or 0
    n_runs = pick.get("n_runs") or pick.get("n_samples") or 1
    # 只出现在部分采样里 = 榜单进出型不稳（实测 ST洲际 3 次里只出现 1 次，
    # 极差 0 却最不可信，所以不能只看极差）
    unstable = bool(spread > UNSTABLE_SPREAD or (pick.get("n_samples") or 0) < n_runs)
    return {
        "total": total,
        "parts": {"证据": s_evidence, "主营核心度": s_core,
                  "环节受益": s_benefit, "直接性": round(s_direct, 1)},
        "unstable": unstable,
        "no_evidence": not ev.get("verified"),
    }


def score(event: dict, cands: List[dict], top: int = 5,
          avoid_out: Optional[List[dict]] = None,
          pool_cap: int = 60, warn: Callable[[str], None] = print,
          budget: Optional[Budget] = None) -> List[dict]:
    if len(cands) > pool_cap:
        warn(f"打分池 {len(cands)} > {pool_cap}（粗筛没收敛？）按池序截断")
    lines = []
    for c in cands[:pool_cap]:
        seg = f"- {c['code']} {c['name']}"
        if "事件主体" in c.get("boards", []):
            seg += "｜**事件主体**"
        seg += f"｜板块:{'/'.join(c['boards'])}"
        if c.get("main_business"):
            seg += f"｜主营:{c['main_business'][:120]}"
        elif c.get("expected_business"):
            seg += f"｜预期环节:{c['expected_business']}"
        else:
            seg += "｜主营:（未取到，只按名称与板块保守判断，分数上限 59）"
        lines.append(seg)

    if event.get("direction") == "多空分化":
        direction_note = ("本事件多空分化：必须逐司判 direction——"
                          "「" + event.get("why_beneficiary", "受益叙事") + "」一侧判利好，"
                          "「" + event.get("why_victim", "受损叙事") + "」一侧判利空。")
    else:
        direction_note = ("必须判 direction：事件对这家公司收入/利润是利好还是利空？"
                          "竞争受损、份额被抢、替代逻辑被破坏都是利空，即使高度相关——"
                          "「A 厂商拿到巨额订单」对 A 的竞争对手是利空，不得记作受益。")

    prompt = SCORE_PROMPT.format(
        event_summary=event["event_summary"], direction=event.get("direction", ""),
        category=event.get("category", ""), priced_tier=event.get("priced_tier", ""),
        narrative=_event_narrative(event), cand_lines="\n".join(lines),
        direction_note=direction_note)
    # 失败重试一次（2026-12-22 runner 实跑：60 候选全量评曾把回包顶爆；
    # 改 Top20+compact 后仍保留一次重试，截断/格式漂移有随机性）
    # 同一 prompt 打 3 次（实测单次回包位次不稳），逐只取中位数并记下原始 3 次
    SAMPLES = 3
    runs, why_list = [], []
    for attempt in range(1, SAMPLES + 1):
        if budget and runs and budget.over(f"第 {attempt} 次打分采样"):
            break     # 至少有一次结果才敢省采样；一次都没有时必须打完
        try:
            out = chat_json(prompt, max_tokens=4000)
            if isinstance(out.get("picks"), list) and out["picks"]:
                runs.append(out)
                why_list.append(str(out.get("why_these_stocks", "") or ""))
            else:
                warn(f"打分第 {attempt} 次回包缺 picks，忽略这一次")
        except Exception as e:  # noqa: BLE001 - 单次失败不废整轮
            warn(f"打分第 {attempt} 次失败 {type(e).__name__}: {str(e)[:80]}")
        if attempt < SAMPLES:
            time.sleep(1)
    if not runs:
        raise EventLLMError("打分 3 次均无有效回包")
    warn(f"打分采样 {len(runs)}/{SAMPLES} 次，逐只取中位数")
    out = runs[0]
    by_code = {c["code"]: c for c in cands}
    # 跨采样归并：同一只股票的分数/证据按出现过的采样聚合
    per_code: dict = {}
    for ri, r in enumerate(runs):
        for p in (r.get("picks") or []):
            code = str(p.get("code", "")).strip().zfill(6)
            if code not in by_code:
                continue  # 编造代码剔除（spike 实测触发过，保留此防线）
            slot = per_code.setdefault(code, {"scores": {}, "anchors": [], "meta": None})
            try:
                # 按采样编号分桶：同一次回包里同一只可能重复出现（实测 600498 出现 4/3 次），
                # 平铺 append 会让 n_samples > n_runs，把「榜单进出型不稳」的判据污染掉
                slot["scores"].setdefault(ri, []).append(int(p.get("score", 0) or 0))
            except Exception:
                pass
            slot["anchors"].append(str(p.get("anchor", "") or ""))
            if slot["meta"] is None:
                slot["meta"] = {"direction": p.get("direction", "中性"),
                                "link_type": p.get("link_type", ""),
                                "logic": p.get("logic", ""),
                                "rank_note": str(p.get("rank_note", "") or "")[:80]}

    picks = []
    for code, slot in per_code.items():
        merged = dict(by_code[code])
        # 先采样内取中位（同一次重复行只算一票），再跨采样聚合
        scores = [median_of(v) for v in slot["scores"].values()] or [0]
        merged.update(slot["meta"])
        merged["benefit_raw"] = scores
        merged["benefit_median"] = median_of(scores)
        merged["benefit_spread"] = (max(scores) - min(scores)) if len(scores) > 1 else 0
        merged["n_samples"] = len(scores)
        merged["n_runs"] = len(runs)
        # 证据词：任一样本摘出的词经代码验真通过即可（取验真结果最好的一次）
        mainbiz = str(merged.get("mainbiz", "") or merged.get("main_business", "") or "")
        cand_ev = [verify_anchor(a, mainbiz) for a in slot["anchors"] if a]
        verified = [e for e in cand_ev if e["verified"]]
        merged["anchor_verified"] = (max(verified, key=lambda e: e["core_score"])
                                     if verified else (cand_ev[0] if cand_ev else
                                                       {"verified": False, "core_score": 0.0}))
        merged["anchor_verified"]["mainbiz_len"] = len(mainbiz)
        if "事件主体" in merged["boards"]:
            merged["event_role"] = "事件主体"
        merged["comp"] = composite_pick(merged)
        picks.append(merged)

    # 排序：受损不占受益位（沿用 sort_picks 语义）→ 有证据优先 → 合成分降序
    # → 分相同再看稳定性（3 次采样极差小者优先）
    picks.sort(key=lambda p: (0 if p.get("direction") == "利空" else 1,
                              0 if p["comp"]["no_evidence"] else 1,
                              p["comp"]["total"],
                              -(p.get("benefit_spread", 0) or 0)), reverse=True)
    # G1 硬闸：受损方**不得**占买入位。以前只排序不剔除（"利空股值得被关注，但不占受益位"），
    # 结果事件只有受损侧时 top-5 全是利空股（2026-12-23 15:10 那轮 5/5 全利空，实测台账）。
    # A 股个股做空不可执行（转融券暂停、券源枯竭），推利空股没有任何变现路径 → 劈成避开清单。
    buy, victims = split_buy_avoid(picks)   # G1 硬闸
    if avoid_out is not None:
        avoid_out.extend(victims)
    why = next((w for w in why_list if w.strip()), "")[:600]
    return buy[:top], why


def is_victim(p: dict) -> bool:
    """受损方判定：利空方向 或 模型明说「直接受损」。

    「多空分化」不算受损：方向本身有分歧，剔了会误杀；卡片另有标注。
    """
    return p.get("direction") == "利空" or p.get("link_type") == "直接受损"


def split_buy_avoid(picks: List[dict]):
    """(可买, 避开)，各自保持原排序。G1 硬闸的本体，单独成函数才测得动。"""
    buy, avoid = [], []
    for p in picks:
        (avoid if is_victim(p) else buy).append(p)
    return buy, avoid


def sort_picks(picks: List[dict]) -> List[dict]:
    """受益在前、受损在后，各自按分降序（利空股值得被关注，但不占受益位）。"""
    return sorted(picks, key=lambda x: (x.get("direction") == "利空", -x.get("score", 0)))


# ---------- 总编排 ----------
# ── 环节定位与失效条件（借 WorkBuddy stock-partner-team 产业策略师的框架）──
# 只对最终 Top-N 做一次小调用：候选少、输入短，不撑爆打分那次大包。
DEEPDIVE_PROMPT = """事件：{event_summary}（{direction}，{category}）
{money_hint}
最终入选的公司（主营与已验真的证据词都由代码给出，不要另编事实）：
{pick_lines}

按"先定环节、再定个股"的顺序判断，只输出 JSON：
{{"money_flow":"本轮事件的钱/订单最先流到链条哪个环节（≤50字，说清为什么是这个环节
而不是别的环节）",
"picks":[{{"code":"600519",
"chain":"上游材料设备|上游零部件|中游制造|下游应用|其他",
"chain_why":"它凭什么卡在这个环节（≤20字，引用主营里的词）",
"stage_role":"吃矿|吃铲子|都不吃|说不准"}}],
"falsify":["会让这套判断失效的条件，3 条，每条带可核对的阈值或可观察事件
（≤34字，写"什么会让我们错"，别写正确的废话）"]}}"""


def deep_dive(event: dict, picks: List[dict], warn: Callable[[str], None] = print) -> dict:
    """环节定位 + 矿/铲子 + 失效条件。失败返回空 dict——不得带崩主流程。"""
    if not picks:
        return {}
    lines = []
    for p in picks:
        ev = p.get("anchor_verified") or {}
        anchor = ev.get("anchor", "") if ev.get("verified") else "（无验真证据）"
        lines.append(f"- {p['code']} {p.get('name','')}｜主营:{str(p.get('main_business',''))[:90]}"
                     f"｜验真证据:{anchor}｜命中板块:{'/'.join(p.get('boards', [])[:4])}")
    try:
        out = chat_json(DEEPDIVE_PROMPT.format(
            event_summary=event.get("event_summary", ""),
            direction=event.get("direction", ""), category=event.get("category", ""),
            money_hint=(f"上一轮结论：{event['_prev_flow']}" if event.get("_prev_flow") else ""),
            pick_lines="\n".join(lines)), max_tokens=1200)
    except Exception as e:  # noqa: BLE001
        warn(f"环节定位失败 {type(e).__name__}: {str(e)[:70]}（跳过该节）")
        return {}
    by_code = {str(p.get("code", "")).zfill(6): p for p in (out.get("picks") or [])}
    tags = {}
    for p in picks:
        d = by_code.get(str(p["code"]).zfill(6)) or {}
        tags[str(p["code"])] = {"chain": str(d.get("chain", "") or "")[:20],
                                "chain_why": str(d.get("chain_why", "") or "")[:60],
                                "stage_role": str(d.get("stage_role", "") or "")[:10]}
    falsify = [str(x)[:80] for x in (out.get("falsify") or []) if str(x).strip()][:3]
    return {"money_flow": str(out.get("money_flow", "") or "")[:200],
            "tags": tags, "falsify": falsify}


IMPACT_TIERS = ("重大", "中等", "轻微")
_POLICY_RE = re.compile(
    "国务院|国常会|央行|人民银行|证监会|交易所|发改委|工信部|商务部|财政部|"
    "科技部|市场监管|医保局|金融监管|国资委")
_MONEY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(万亿|亿)(元|美元|usd|yuan)?", re.I)


def event_signals(event: dict, news_items: List[dict],
                  boards: List[str]) -> dict:
    """门的可算信号（纯函数、零 LLM）。

    src_n/flash_n **只供升级复查与复盘**，不进推送判据——审核判定它们是半循环指标：
    媒体多源跟进多发生在股价已动之后，且源只有 4 个，"翻倍"多半是噪声。
    """
    txt = (event.get("event_summary") or "") + " " + str(event.get("keywords") or "")
    body = " ".join((n.get("title") or "") + " " + (n.get("content") or "")[:400]
                    for n in news_items[:40])
    money_yi = 0.0
    for num, unit, cur in _MONEY_RE.findall(txt + " " + body):
        v = float(num) * (1e4 if unit == "万亿" else 1.0)
        if cur and ("美" in cur or cur.lower() == "usd"):   # 美元粗换算（汇率 7，只为分档）
            v *= 7.0
        money_yi = max(money_yi, v)
    return {
        "authority": "政策级" if _POLICY_RE.search(txt + " " + body) else "公司/媒体级",
        "money_yi": round(money_yi, 1),
        "src_n": len({(n.get("source") or "").strip() for n in news_items if n.get("source")}),
        "flash_n": len(news_items),
        "board_n": len(boards),
    }


def gate_decide(event: dict, sig: dict) -> tuple:
    """事件门（精简版核心）。返回 (放行?, 一句话理由)。判据（计划 §7.2），全部 AND：

      重大 → 放；中等 且（政策级 或 金额≥100亿）→ 放；
      轻微 / 档位缺失 → 拦（缺失按 unknown 拦，**不默认放行**——"没测到"≠"没影响"）；
      无可买一侧（buy_side=none）→ 拦（该走避开清单，不是买入卡）。

    不用连续分：实测同一事件 0-100 三轮给 30/10/20，连续分配阈值必然跨轮抖动（§7.1⑤）。
    is_sudden 只记录不作硬条件（§7.2 收敛后的判据里没有它）。
    回退路：EVENT_GATE_OFF=1 恢复"每个新事件都推"的旧行为（必须保留这条）。
    """
    if os.environ.get("EVENT_GATE_OFF", "") == "1":
        return True, "门关闭（EVENT_GATE_OFF=1，旧行为）"
    tier = str(event.get("impact_tier") or "")
    buy = str(event.get("buy_side") or "").strip().lower()
    if buy in ("none", "无", "没有", "无可买", "no buyable"):
        return False, "无可买一侧（buy_side=none）→ 应走避开清单而非买入卡"
    if tier == "重大":
        return True, "重大影响"
    if tier == "中等":
        if sig.get("authority") == "政策级":
            return True, "中等影响＋政策级主体"
        if float(sig.get("money_yi") or 0) >= 100:
            return True, "中等影响＋金额 %.0f 亿" % float(sig["money_yi"])
        return False, "中等但非政策级、金额不足 100 亿"
    if not tier:
        return False, "影响档位未取到（unknown → 拦截，不默认放行）"
    return False, "轻微影响"


def screen(event: dict, top: int = 5, min_cands: int = 8,
           warn: Callable[[str], None] = print) -> dict:
    """对单个事件跑完段2。返回 {source, boards, picks, prots_missing, ...}。"""
    budget = Budget.from_env(warn=warn)   # 时长预算：超了只砍增强型步骤，见 Budget 类
    prots = locate_protagonists(event.get("protagonists") or [], warn)

    l1 = load_concept_map(warn=warn)
    src_label, boards, cands = "无", [], []
    if l1:
        menu, boards_map = l1
        boards = pick_boards(event, menu, warn)
        cands = candidates_from_map(boards, boards_map) if boards else []
        src_label = "TDX快照"
    if not cands:
        sina = _sina_fallback(warn)
        if sina:
            names, label_map = sina
            boards = pick_boards(event, names, warn)
            cands = candidates_from_sina(boards, label_map) if boards else []
            src_label = "新浪"

    if len(cands) < min_cands:
        warn(f"板块路径候选 {len(cands)} 只 < {min_cands} → L3 提名兜底")
        noms = nominate(event)
        cands = ground_nominees(noms, warn)
        boards, src_label = [], "LLM提名+主营接地"

    # 事件主体并池（去重：板块池已有的保留事件主体标签）
    by_code = {p["code"]: p for p in prots}
    for c in cands:
        by_code.setdefault(c["code"], c)
    cands = list(by_code.values())

    # ST / 退市风险警示：在进 LLM 之前就走。别把批次预算花在**根本不能买**的票上，
    # 也别等打分打完才发现第一名是 ST（打分是最贵的一段）。
    from .valuation import is_st_name
    st_out = [c for c in cands if is_st_name(c.get("name"))]
    if st_out:
        cands = [c for c in cands if not is_st_name(c.get("name"))]
        warn(f"候选池剔除 ST/退市风险警示 {len(st_out)} 只："
             + "、".join(str(c.get("name") or c.get("code")) for c in st_out[:5])
             + ("…" if len(st_out) > 5 else ""))

    cands = coarse_filter(event, cands, warn=warn, budget=budget)
    cands, misses = ground(cands, warn=warn)
    # ── 事件门（精简版）：非重大/突发不进打分。打分（3×采样）+复核+深挖是最贵的一段，
    #    门必须在这里——放在 Top-N 之后只是"不推"，钱一分不省（审核必改#1/C1）。
    #    被挡事件走**裁剪链**（上面的接地+下面的估值锚就是全部），落观察队列。
    #    没有 code+px 锚，"被挡的后来涨没涨"这个反馈闭环就永远是空的。
    sig = event_signals(event, (event.get("news_items") or []), boards)
    go, gate_why = gate_decide(event, sig)
    if not go:
        warn(f"[event] 门控=拦截 {gate_why}｜tier={event.get('impact_tier') or 'unknown'}"
             f"｜{sig['authority']}｜金额≈{sig['money_yi']}亿｜源{sig['src_n']}｜板{sig['board_n']}")
        vq = {}
        try:
            from src.event.valuation import fetch_valuation as _fv
            vq = _fv([c["code"] for c in cands[:15]], warn=warn) or {}
        except Exception as exc:  # noqa: BLE001 观察队列缺估值锚只算降级，不算失败
            warn(f"观察队列估值锚取不到（该批后验校准将不可用）: {type(exc).__name__}")
        return {"gate": "quiet", "gate_why": gate_why, "signals": sig,
                "source": src_label, "boards": boards, "picks": [], "avoid": [],
                "dropped_valuation": [], "prots_missing": 0,
                "quiet_cands": [{"code": c.get("code"), "name": c.get("name"),
                                 "px": (vq.get(c.get("code")) or {}).get("px"),  # 真字段名是 px（不是 price）
                                 "mcap_yi": (vq.get(c.get("code")) or {}).get("mcap_yi"),
                                 "pe_ttm": (vq.get(c.get("code")) or {}).get("pe_ttm")}
                                for c in cands[:15]]}
    warn(f"[event] 门控=放行 tier={event.get('impact_tier')}｜{gate_why}")
    if misses > 15:
        warn(f"主营补拉 {misses} 次（THS 逐只 HTTP，正常范围）")

    # 多打几只候补：门槛剔掉的由后位补上，避免 5 只变 4 只。深度可配（EVENT_GATE_EXTRA，
    # 默认 5）；前 top+extra 里剔掉超过 extra 只就凑不满，凑不满时卡片明说不静默缩水
    extra = max(3, int(os.environ.get("EVENT_GATE_EXTRA", "5") or 5))
    avoid: List[dict] = []
    ranked, why_these = score(event, cands, top=top + extra, warn=warn, budget=budget,
                              avoid_out=avoid)
    if not ranked and cands:
        raise EventLLMError("事件候选非空但打分结果为空")

    # 估值/市值闸（方案借自 WorkBuddy「不买 30 亿以下」+ 估值硬约束）
    # 整块包 try：这段是增强不是依赖。api 层对 screen() 的 except 会放弃**整轮**事件模式，
    # 而 probe 每小时重试且指纹只在推送成功后记 —— 一个非关键增强段的意外会被放大成
    # 全天事件链路反复重跑（每轮还要重烧 score 的 3 次采样）。
    val, gate_err = {}, ""
    try:
        if budget.over("估值/市值门槛"):
            raise BudgetSkip()
        from src.event.valuation import fetch_valuation, apply_to_picks
        val = fetch_valuation([p["code"] for p in ranked], warn=warn) or {}
        would_in = {p["code"] for p in ranked[:top]}
        picks = apply_to_picks(ranked, val, warn=warn)[:top]
        # 透传完整 pick 对象（只投影 {code,name,reason} 会把 val/dropped_reason 的键名
        # 与估值快照一起丢掉：台账里被剔那行变成「不知道为什么剔、当时市值多少也不知道」，
        # 将来复盘「门槛放到 20 亿会漏掉谁」这条台账就答不上来）
        dropped_val = [dict(p) for p in ranked
                       if p.get("dropped_reason") and p["code"] in would_in]
    except BudgetSkip:
        val, picks, dropped_val = {}, ranked[:top], []
    except Exception as exc:  # noqa: BLE001
        gate_err = f"{type(exc).__name__}: {str(exc)[:120]}"
        warn(f"估值/市值门槛不可用，本轮不做剔除（标的全部保留）: {gate_err}")
        val, picks, dropped_val = {}, ranked[:top], []
    # 这行是给跨轮复盘用的实证日志，缺字段也不能带崩整条 screen（旁路一律 .get）
    warn("Top%d 合成排序: %s" % (
        len(picks),
        " ".join(f"{p.get('code')}:{(p.get('comp') or {}).get('total', '?')}"
                 f"({p.get('n_samples', '?')}/{p.get('n_runs', '?')}次)"
                 for p in picks)))
    picks_by_code = {p["code"] for p in picks}
    # 主角没进 Top 要分两种说法：被门槛剔的 ≠ 打分落选的，且两者都不会有个股报告
    dropped_codes = {p.get("code") for p in dropped_val}
    prots_missing = [p for p in prots
                     if p["code"] not in picks_by_code and p["code"] not in dropped_codes]
    prots_dropped = [p for p in prots if p["code"] in dropped_codes]
    # 第二道闸（纵深防御，且只有放这里才测得动）：以前只在 score 内有方向闸，
    # 测试必须整体替换 score，于是「剔除」由假 score 代劳 → 生产闸失效测试照样绿
    # （2026-12-23 变异 M1 实测：把 split 换成 picks,[] 仍然 96 passed 全绿）。
    picks, extra_avoid = split_buy_avoid(picks)
    have = {id(x) for x in avoid}
    avoid.extend(x for x in extra_avoid if id(x) not in have)

    # 方向复核：方向标签是打分那一次模型判断、没校验，却被 G1 硬闸当成交判据
    # （15:10 那轮 5/5 利空里有三家电力，方向很可能判错）。这里独立再判一次，
    # 不一致只标出来不覆盖——两个模型一致也只是相关性高一点，不是真相。
    if not budget.over("方向复核"):
        from .recheck import recheck_directions
        recheck_directions(event, picks, warn=warn)

    if avoid:
        warn(f"受损方不占买入位，转避开清单 {len(avoid)} 只："
             + "、".join(f"{a.get('name')}({a.get('code')})" for a in avoid[:6]))
    return {"source": src_label, "boards": boards, "picks": picks, "avoid": avoid,
            "prots_missing": prots_missing, "prots_dropped": prots_dropped,
            "protagonists": [{"code": p.get("code"), "name": p.get("name")} for p in prots],
            "valuation_error": gate_err,
            "n_cands": len(cands),
            "why_these_stocks": why_these,
            "deep_dive": ({} if budget.over("深挖(环节/失效条件)")
                          else deep_dive(event, picks, warn=warn)),
            "budget_exceeded": budget.exceeded,
            "gate_shortfall": max(0, top - len(picks)),
            "valuation": {k: v for k, v in val.items()
                          if k in {p["code"] for p in picks}},
            "dropped_valuation": dropped_val}
