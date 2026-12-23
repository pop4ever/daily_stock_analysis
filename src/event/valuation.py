"""事件驱动的估值/市值快照：通达信 TQ Local 主源 + 腾讯财经备源。

为什么两个源（都实测过，2026-12-22）：

- **TDX TQ Local**（AM02 通达信客户端 `127.0.0.1:17709`，本机 18709 ssh 隧道）：字段最全
  （`DynaPE`/`StaticPE_TTM`/`MorePE`/`PB_MRQ`/`DYRatio`/`Zsz` 总市值亿/`Ltsz` 流通亿/
  `MainBusiness`/`ReportDate`），本地取数 0.01s/只。代价：依赖 Windows 客户端在线；
  北交所 `832566.BJ` 实测返回 `null`。
- **腾讯财经 `qt.gtimg.cn`**：公网零鉴权、一次批量多只、北交所也有数。字段少但够门槛用。

**口径不通用**（同名不同值）：实测 600938 时 TDX `DynaPE=9.03` 等于腾讯 `PE静[52]=9.03`，
而 TDX `StaticPE_TTM=10.13` 对腾讯 `PE_TTM[39]=10.30`（报告期基准不同）。
所以每个数都带 `src` 与数据日期，跨源不混算。

判据纪律：**取不到数 ≠ 没问题**。缺失只标 ⚠️，绝不因缺数据剔除股票（见
技能 verify-your-own-fix 的「读不到必须非零/不可判定」条）。
"""
from __future__ import annotations

import json
import os
import re
import statistics
import urllib.request
from typing import Callable, Dict, List, Optional

# ── 通达信 TQ Local（本地端口由 launchd com.homelab.tdx-tunnel 常驻映射）──
# 端口默认值与 src/event/tdx_client.py 同源（环境变量 TDX_LOCAL_PORT）
TDX_LOCAL_PORT = int(os.environ.get("TDX_LOCAL_PORT", "18709"))
TDX_URL = f"http://127.0.0.1:{TDX_LOCAL_PORT}/"
# get_more_info 的字段清单（写死要的，别拉全 92 个字段）
TDX_FIELDS = ["DynaPE", "StaticPE_TTM", "PB_MRQ", "DYRatio", "Zsz", "Ltsz",
              "MainBusiness", "HqDate", "ReportDate"]

# ── 腾讯财经字段索引（实测校准，2026-12-22：44=流通市值、45=总市值，
#    网上多数教程标反；43 是振幅不是 PB）──
TX_NAME, TX_PRICE, TX_TIME = 1, 3, 30
TX_PE_TTM, TX_PE_STATIC, TX_PB = 39, 52, 46
TX_FLOAT_MCAP, TX_TOTAL_MCAP = 44, 45   # 单位：亿元
TX_TIMEOUT = float(os.environ.get("EVENT_VALUATION_TIMEOUT", "15"))
# 单只 TQ 请求的超时。正常 RTT 是 0.01s 量级，原先的 20s 是 2000 倍余量：
# 隧道死洞时 8 只 × 20s = 160s 全花在等一个不会来的回包上。
TDX_TIMEOUT = float(os.environ.get("EVENT_TDX_TIMEOUT", "5"))


def to_tdx_code(code: str) -> Optional[str]:
    """600938 → 600938.SH；非 A 股返回 None。"""
    c = str(code or "").strip().upper().replace(".SH", "").replace(".SZ", "").replace(".BJ", "")
    if c.startswith("HK") or c.startswith("US") or "." in c:
        return None
    if not c.isdigit() or len(c) != 6:
        return None
    if c[0] in "569":
        return f"{c}.SH"
    if c[0] in "03":
        return f"{c}.SZ"
    if c[0] in "48":
        return f"{c}.BJ"
    return None


def to_tx_code(code: str, market: Optional[str] = None) -> Optional[str]:
    """代码 → 腾讯行情代码。market 省略时读 `DSA_EVENT_MARKET`（默认 cn，行为不变）。

    港/美股**不走 to_tdx_code**：那条路是 A 股专用（对 HK/US 返回 None），
    而港股必须保持 5 位（hk00700）—— 一旦 zfill(6) 就和 A 股 000700 撞码。
    """
    from . import markets
    m = markets.normalize(market or os.environ.get("DSA_EVENT_MARKET") or "cn")
    if m != "cn":
        return markets.tx_symbol(code, m)
    tc = to_tdx_code(code)
    if not tc:
        return None
    return {"SH": "sh", "SZ": "sz", "BJ": "bj"}[tc.split(".")[1]] + tc.split(".")[0]


def _f(v) -> Optional[float]:
    try:
        x = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def _num_key(p: Dict[str, Optional[float]], *keys) -> Optional[float]:
    for k in keys:
        if p.get(k) is not None:
            return p[k]
    return None


# ── 主源：通达信 TQ Local ──
def _tunnel_up() -> bool:
    """只探测本地端口（隧道由 launchd com.homelab.tdx-tunnel 常驻维护）。

    原先这里自己 `ssh -M` 起 master 且**从不关闭**：win11 睡眠后留一个 TCP 半开僵尸
    占住 18709，次日 17:00 的板块同步 `ssh -M` 撞僵尸直接失败——而它没有杀僵尸的逻辑。
    起/杀/关都不该在消费端里（见 src/event/tdx_client.py 顶部）。
    """
    from . import tdx_client
    return tdx_client.wait_ready(seconds=6, probe_timeout=3)


def fetch_tdx(codes: List[str], warn: Callable[[str], None] = lambda m: None) -> Dict[str, dict]:
    """返回 {原代码: {pe_ttm, pe_dyn, pb, dy_ratio, mcap_yi, float_mcap_yi, mainbiz, asof}}。"""
    out: Dict[str, dict] = {}
    if os.environ.get("EVENT_TDX_ENABLED", "true").lower() in ("0", "false", "no"):
        return out
    pairs = [(c, to_tdx_code(c)) for c in codes]
    pairs = [(c, t) for c, t in pairs if t]
    if not pairs or not _tunnel_up():
        warn("TQ Local 不可达（客户端未在线/隧道失败），估值改用腾讯备源")
        return out
    for code, tcode in pairs:
        try:
            body = json.dumps({"id": 1, "method": "get_more_info",
                               "params": {"stock_code": tcode, "field_list": TDX_FIELDS}}).encode()
            req = urllib.request.Request(TDX_URL, data=body,
                                         headers={"Content-Type": "application/json; charset=utf-8"})
            with urllib.request.urlopen(req, timeout=TDX_TIMEOUT) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
            res = d.get("result") or {}
            v = res.get("Value") or (res if res.get("DynaPE") else None)
            if not isinstance(v, dict) or not v:
                continue      # 北交所/未下载数据的标的：TQ 回 null，静默跳过由备源补
            out[code] = {
                "pe_ttm": _f(v.get("StaticPE_TTM")),
                "pe_dyn": _f(v.get("DynaPE")),
                "pb": _f(v.get("PB_MRQ")),
                "dy_ratio": _f(v.get("DYRatio")),
                "mcap_yi": _f(v.get("Zsz")),
                "float_mcap_yi": _f(v.get("Ltsz")),
                "mainbiz": str(v.get("MainBusiness") or "")[:40] or None,
                "asof": str(v.get("HqDate") or ""),
                "src": "TQ Local",
            }
        except Exception as e:  # noqa: BLE001
            warn(f"TQ Local {code} 取数失败 {type(e).__name__}: {str(e)[:60]}")
            # 首败即放弃剩余：失败几乎总是整条通道的问题（隧道/客户端），不是单只的；
            # 剩下每只再等一个超时要白等 TDX_TIMEOUT × 剩余只数
            warn(f"TQ Local 通道异常，跳过剩余标的，估值改由备源补")
            break
    return out


def _asof(raw: str) -> str:
    """腾讯时间戳 → YYYYMMDD。

    实测两套口径：A 股 `20261223161455`、港/美 `2026-12-23 10:33:40`。
    直接切前 8 位会把 `20261223` 和 `2026-12-` 两种东西一起塞进台账。
    """
    s = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return s[:8] if len(s) >= 8 else ""


def parse_tx_line(tx: str, fields: List[str]) -> Optional[dict]:
    """一行腾讯行情 → 估值 dict。**字段下标按市场取**。

    提到模块层只为可测：埋在 HTTP 之后时测试只能验 `markets.tx_fields()` 这个**声明**，
    把这里改回 A 股下标仍全绿 —— 假哨兵（"声明了"和"被用了"是两件事）。
    """
    from . import markets
    mk = "hk" if tx.lower().startswith("hk") else ("us" if tx.lower().startswith("us") else "cn")
    F = markets.tx_fields(mk)
    if len(fields) <= F["total_mcap"] or not fields[F["price"]]:
        return None
    pb_idx = F["pb"]
    return {
        "pe_ttm": _f(fields[F["pe_ttm"]]),
        "pe_dyn": None,
        # 港/美股没有可靠 PB（那个位置是英文名）→ None。
        # 不是 0、不是猜：pb_idx 为 None 时**连看都不看那个下标**。
        "pb": _f(fields[pb_idx]) if pb_idx is not None else None,
        "market": mk,
        "dy_ratio": None,
        "mcap_yi": _f(fields[F["total_mcap"]]),
        "float_mcap_yi": _f(fields[F["float_mcap"]]),
        "mainbiz": None,
        # 选股当时的现价：落台账后不可变，是后验收益唯一稳定的基准锚
        # （当日日 K 是 save_daily_data 的 UPSERT，盘中跑写进去的是未收盘半根）
        "px": _f(fields[F["price"]]),
        "asof": _asof(fields[F["time"]] if len(fields) > F["time"] else ""),
        "src": "腾讯",
    }


# ── 备源：腾讯财经 ──
def fetch_tencent(codes: List[str], warn: Callable[[str], None] = lambda m: None) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    pairs = [(c, to_tx_code(c)) for c in codes]
    pairs = [(c, t) for c, t in pairs if t]
    if not pairs:
        return out
    try:
        url = "https://qt.gtimg.cn/q=" + ",".join(t for _, t in pairs)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=TX_TIMEOUT) as r:
            text = r.read().decode("gbk", "replace")
    except Exception as e:  # noqa: BLE001
        warn(f"腾讯估值源失败 {type(e).__name__}: {str(e)[:80]}")
        return out
    by_tx = {t: c for c, t in pairs}
    for line in text.split(";"):
        if "=" not in line or '"' not in line:
            continue
        head, payload = line.split("=", 1)
        tx = head.strip().split("_")[-1]
        f = payload.strip().strip('"').split("~")
        row = parse_tx_line(tx, f)
        if row is None:
            continue
        out[by_tx.get(tx, tx)] = row
    return out


def fetch_valuation(codes: List[str], warn: Callable[[str], None] = print) -> Dict[str, dict]:
    """主源打底，备源**逐字段补洞**（不整只覆盖，避免把 TQ 的股息率弄丢）。

    每个字段单独记来源与数据日期（`rec["prov"][field] = {"src","asof"}`）。
    两源的同名口径并不相同（实测同一只：TQ `StaticPE_TTM 10.13` 对腾讯 `PE_TTM 10.30`，
    报告期基准不同；TQ `DynaPE` 干脆等于腾讯的**静**PE）。整条记录只标一个 src 的话，
    TQ 回 null 的标的会静默换口径，几周后台账里的 PE 分桶就是两种口径的混合平均——
    正是这套台账本来要防的"拍脑袋"。所以：来源记到字段级，台账落 pe_src/mcap_src。
    """
    merged: Dict[str, dict] = {}
    prov: Dict[str, dict] = {}
    for src_name, src_map in (("TQ Local", fetch_tdx(codes, warn=warn)),
                              ("腾讯", fetch_tencent(codes, warn=warn))):
        for c, v in src_map.items():
            cur = merged.setdefault(c, {})
            pr = prov.setdefault(c, {})
            for k, val in v.items():
                if k in ("src", "asof") or val in (None, ""):
                    continue
                if cur.get(k) not in (None, ""):
                    continue          # 主源优先，已填的字段不被备源改写
                cur[k] = val
                pr[k] = {"src": src_name, "asof": str(v.get("asof") or "")}
        for c in list(merged):
            used = {p["src"] for p in prov.get(c, {}).values()}
            # src 只列真的贡献了字段的源：原先无条件拼 "TQ Local+腾讯"，
            # 腾讯一个字段都没补上也标双源，卡片与台账都在说假话
            merged[c]["src"] = "+".join(sorted(used))
            merged[c]["prov"] = prov.get(c, {})
            a = (prov.get(c, {}).get("mcap_yi") or prov.get(c, {}).get("pe_ttm") or {})
            merged[c]["asof"] = a.get("asof", "")
    got = [c for c, v in merged.items() if _num_key(v, "pe_ttm", "mcap_yi")]
    if not got:
        warn("估值数据全部不可用——本轮卡片将标注「估值不可用」，不做任何剔除")
    return merged


# ST / 退市风险警示的名字形状。A 股这类标记都在**词首**（ST/*ST/SST/S*ST/退市），
# 退市整理期股票名以「退」结尾（海润退）。用**前缀 + 后缀**而不是「名字里含 ST」——
# 后者会误伤任何含拉丁字母 ST 的名称。
_ST_PREFIXES = ("S*ST", "SST", "*ST", "ST", "N*ST", "NST", "退市")


def is_st_name(name: object) -> bool:
    """股票名是否属于 ST / 退市风险警示一类（事件选股不参与）。"""
    u = re.sub(r"\s+", "", str(name or "")).upper()
    if not u:
        return False
    return u.startswith(_ST_PREFIXES) or u.endswith("退")


def apply_to_picks(picks: List[dict], val: Dict[str, dict], warn=print) -> List[dict]:
    """挂估值到 picks，并按门槛剔除。

    - **ST / 退市风险警示一律剔**（不依赖估值，名字就能判）。退市整理期股票没有
      流动性可言，事件驱动买它等于接刀。
    - 市值门槛 `EVENT_MIN_MCAP_YI`（默认 30 亿，来自方案「不买 30 亿以下」）：
      **只在市值真的取到**时才剔。取不到不剔——缺数据不是小盘证据。
    - 组内分位线 `EVENT_MCAP_QUANTILE`（默认 0=关）：取 (0,1) 时线 = 本组市值的该分位，
      **实际用的门槛 = max(绝对地板, 分位线)**。
      注意这是**相对量**：它永远砍掉约一半，砍的是"比同组小"而不是"有风险"。实测过一轮
      半导体事件，组内中位 1587 亿，会把 1140 亿的盛美上海当"太小"剔掉，还会优先剔掉
      本组受益分最高的那只——所以默认不开，别拿它替掉绝对地板。
    - PE 上限 `EVENT_PE_MAX`（默认 0 = 关闭）：事件语境下「多少倍算贵」没有客观线，
      亏损股 PE 为负也不该用 PE 杀；给了正数才生效。
    被剔的记进 `pick['dropped_reason']` 并由调用方渲染，不静默消失。
    """
    try:
        min_mcap = float(os.environ.get("EVENT_MIN_MCAP_YI", "30"))
    except ValueError:
        min_mcap = 30.0
    try:
        q = float(os.environ.get("EVENT_MCAP_QUANTILE", "0") or 0)
    except ValueError:
        q = 0.0
    try:
        pe_max = float(os.environ.get("EVENT_PE_MAX", "0"))
    except ValueError:
        pe_max = 0.0

    kept: List[dict] = []
    dropped: List[dict] = []
    for p in picks:
        v = val.get(str(p.get("code"))) or {}
        p["val"] = v
        if not v:
            p["val_missing"] = True

    # 分位线要用**整组**算，不能边剔边算（边剔边算会让线随剔除顺序漂）
    q_line = None
    if 0 < q < 1:
        pool = [m for m in (_num_key(val.get(str(p.get("code"))) or {}, "mcap_yi") for p in picks)
                if m is not None and m > 0]
        if len(pool) >= 4:   # 组太小分位数只是噪声，明说不装
            q_line = statistics.quantiles(pool, n=100)[max(0, int(round(q * 100)) - 1)]
        else:
            warn(f"组内只有 {len(pool)} 只取到市值，分位线不可用（需 ≥4），本轮只按绝对地板")
    floor = max(min_mcap, q_line or 0.0)
    floor_note = (f"（组内 P{int(round(q * 100))} = {q_line:g} 亿）" if q_line else "")

    for p in picks:
        v = p["val"]
        mcap = _num_key(v, "mcap_yi")
        pe = _num_key(v, "pe_ttm")
        reason = None
        if is_st_name(p.get("name")) or is_st_name(v.get("name")):
            reason = "ST/退市风险警示，事件选股不参与"
        elif mcap is not None and mcap < floor:
            reason = f"总市值 {mcap:g} 亿 < 门槛 {floor:g} 亿{floor_note}"
        elif pe_max > 0 and pe is not None and pe > 0 and pe > pe_max:
            reason = f"PE-TTM {pe:g} > 上限 {pe_max:g}"
        (dropped if reason else kept).append(p)
        if reason:
            p["dropped_reason"] = reason
    if dropped:
        warn("估值/市值门槛剔除 " + "；".join(
            f"{p.get('name')}({p.get('code')}) {p['dropped_reason']}" for p in dropped))
    return kept
