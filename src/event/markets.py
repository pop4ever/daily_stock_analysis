# -*- coding: utf-8 -*-
"""市场档案：代码形状、腾讯字段口径、按市场隔离的状态路径与门槛。

**移植的第一块砖。** 云端审核（DeepSeek 家族，对抗）把移植规划判 REFUTED，
三条理由都是实测，全部落在这个文件里，不写就等着重犯：

1. **腾讯同一批下标在不同市场含义不同**（同接口实测）：
   A 股 88 字段里 `[46]=1.73`（PB）；港股 78 字段里 `[46]=TENCENT`（英文名）；
   美股 73 字段里 `[46]=Apple Inc.`。沿用 A 股字段表给港股用，
   会把「腾讯控股」当 PB —— `_f()` 之后是 None，**不报错、口径静默丢**。
2. **五层去重是全市场共用的**：`zfill(6)` 会把港股 `00700` 变成 `000700`，
   那是 A 股模塑科技的代码 → 两个市场互相判重；第四层板块关键词同理
   （A 股推过「美联储/降息/黄金」，两小时后美股同一事件会被判「已推过」直接跳过）。
   所以 state **必须按市场分文件**。
3. **台账以前没有 `market` 键**（63 行实测全无），若先写港股台账再补字段，
   跨市场统计只能靠猜 —— 与「同题材换措辞灌水」是同一类 **样本 n 独立性**错误。

门槛这里刻意**不给港股/美股定市值线**：A 股那道 30 亿本身就只是方案里的一句话、
没有数据依据（用户已质疑过一次）。换个币种再拍一个数是同一个错误重犯，
所以非 A 市场默认**只记市值不设闸**。
"""
from __future__ import annotations

import os
from typing import Optional

CN, HK, US = "cn", "hk", "us"
MARKETS = (CN, HK, US)
DEFAULT_MARKET = CN

# 腾讯字段下标按市场分开（实测字段总数：cn 88 / hk 78 / us 73）
TX_FIELDS = {
    CN: {"name": 1, "price": 3, "time": 30, "pe_ttm": 39, "pb": 46,
         "float_mcap": 44, "total_mcap": 45},
    # 港/美：46 是英文名不是 PB。没有可靠 PB 就返回 None，
    # 绝不让「名字」以「数字」的身份进到估值里。
    HK: {"name": 1, "price": 3, "time": 30, "pe_ttm": 39, "pb": None,
         "float_mcap": 44, "total_mcap": 45},
    US: {"name": 1, "price": 3, "time": 30, "pe_ttm": 39, "pb": None,
         "float_mcap": 44, "total_mcap": 45},
}
TX_MIN_FIELDS = {CN: 88, HK: 78, US: 73}      # 字段数哨兵（口径漂移探针用）
CURRENCY = {CN: "CNY", HK: "HKD", US: "USD"}


def normalize(market: Optional[str]) -> str:
    """cn/hk/us（大小写、中文别名、a 股/美股/港股都认）；认不出一律 cn。"""
    m = str(market or "").strip().lower()
    if m in MARKETS:
        return m
    if m in ("ashare", "a", "china", "cn-a"):
        return CN
    if "港" in m or m in ("hkex", "h"):
        return HK
    if "美" in m or m in ("usstock", "usa", "u"):
        return US
    return DEFAULT_MARKET


def current_market() -> str:
    """本轮跑的是哪个市场。默认 cn —— 现有 A 股链路一个字节都不用改。"""
    return normalize(os.environ.get("DSA_EVENT_MARKET") or DEFAULT_MARKET)


def tx_symbol(code: str, market: Optional[str] = None) -> Optional[str]:
    """代码 → 腾讯行情代码。

    A 股 600938 → sh600938；**港股保留 5 位零填充（hk00700），绝不 zfill(6)**；
    美股 usAAPL / usAAPL.OQ（交易所后缀由腾讯自带，实测 usAAPL 返回段里是 AAPL.OQ）。
    """
    m = normalize(market)
    c = str(code or "").strip().upper()
    if not c:
        return None
    if m == HK:
        d = c.split(".")[0]
        return "hk" + d.zfill(5) if d.isdigit() else None
    if m == US:
        return c if c.startswith("US") else "us" + c
    if c.startswith(("SH", "SZ", "BJ")):
        return c.lower()
    digits = c.split(".")[0]
    if not digits.isdigit() or len(digits) != 6:
        return None
    pfx = "sh" if digits[0] in "569" else ("bj" if digits[0] in "48" else "sz")
    return pfx + digits


def tx_fields(market: Optional[str] = None) -> dict:
    return TX_FIELDS[normalize(market)]


def state_path_for(market: Optional[str] = None) -> str:
    """去重状态按市场分文件。

    cn 保持老路径 `~/.dsa-event-state.json`：**不迁移、不丢历史去重记录**。
    港股/美股另起文件，否则第四层（关键词≥2）与第五层（入选代码重合≥2）会跨市场误杀。
    """
    env = os.environ.get("DSA_EVENT_STATE", "").strip()
    if env:
        return os.path.expanduser(env)
    m = normalize(market)
    base = os.path.expanduser("~/.dsa-event-state.json")
    return base if m == CN else base.replace(".json", f"-{m}.json")


def mcap_floor_yi(market: Optional[str] = None) -> float:
    """市值门槛（亿元/亿港币/亿美元）。**非 A 市场默认 0 = 只记不剔。**

    A 股沿用 `EVENT_MIN_MCAP_YI`（默认 30）保持行为不变。港股/美股的线要等
    台账按 market 分桶、分市场 n 达标之后再定 —— 现在拍一个数就是换个币种
    重犯「30 亿没有依据」。要临时开：EVENT_MIN_MCAP_YI_HK / _US。
    """
    m = normalize(market)
    if m == CN:
        return float(os.environ.get("EVENT_MIN_MCAP_YI", "30") or 0)
    return float(os.environ.get(f"EVENT_MIN_MCAP_YI_{m.upper()}", "0") or 0)


def liquidity_floor_note(market: Optional[str] = None) -> str:
    """给卡片的老实话：这个市场现在靠什么挡小盘，缺什么。"""
    m = normalize(market)
    if m == CN:
        return "A 股沿用总市值门槛（默认 30 亿），线本身尚无实证，台账在攒样本"
    return (f"{m} 市值线未定（样本不足），当前只记市值不设闸；"
            f"流动性地板（日均成交额）待接数据源")
