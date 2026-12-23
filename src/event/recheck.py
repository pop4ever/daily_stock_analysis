# -*- coding: utf-8 -*-
"""方向独立复核：给最终 Top-N 再判一次「这事件是利好还是利空」。

为什么需要（2026-12-23 实测）：方向标签来自打分那**一次**模型判断，没有任何校验，
却被 G1 硬闸当成交与否的判据。当天 15:10 那轮 5/5 被判利空（含三家电力），
而"能耗双控/高耗能监管趋严"对电力运营商未必是利空（电价市场化、绿电溢价、
供给收缩都可能让它受益）。标签错了，硬闸就会把该买的剔掉、把不该推的留下。

所以这里做**第二次独立判断**：不给它看原标签（避免锚定），只给事件 + 主营，
逐只重判方向。它不是权威——**两个模型一致也只是相关性更高一点**，
真正的作用是：①不一致时在卡片与台账上明写分歧，让人（和将来的复盘）看见；
②攒够样本后能统计"打分方向 vs 复核方向 vs 后验收益"三者关系，
再决定要不要让复核反过来覆盖打分。

整段 fail-open：任何异常都不许影响选股（宁可少一个信号，不能少一轮）。
"""

from __future__ import annotations

from typing import Callable, List

VALID = ("利好", "利空", "中性")

PROMPT = """事件：{summary}

下面每只 A 股公司的主营业务如下。只判断一件事：**这个事件对这家公司是利好、利空还是中性**
（钱会因为它多赚/少赚，还是基本无关）。

{rows}

要求：
- 只看事件与主营的经济关系，不要看股价、不要看概念热度
- 不确定就答「中性」，不要为了有个答案而编因果
- 理由一句话，必须引用主营里的词

只输出 JSON：{{"calls":[{{"code":"600519","direction":"利好|利空|中性","why":"理由"}}]}}"""


def _rows(picks: List[dict]) -> str:
    out = []
    for p in picks:
        biz = str(p.get("main_business", "") or p.get("mainbiz", "") or "")[:180]
        out.append(f"- {p.get('code', '')} {p.get('name', '')}｜主营：{biz or '（未取到）'}")
    return "\n".join(out)


def enabled() -> bool:
    return str(__import__("os").environ.get("EVENT_DIR_RECHECK", "1")).strip() not in ("0", "false", "off")


def recheck_directions(event: dict, picks: List[dict],
                       warn: Callable[[str], None] = print) -> int:
    """就地给每只 pick 打上 `dir_recheck` / `dir_recheck_why`，返回不一致的只数。

    永不抛异常；取不到就标 unknown（**不是**"和原判断一致"）。
    """
    for p in picks:
        p.setdefault("dir_recheck", "unknown")
        p.setdefault("dir_recheck_why", "")
    if not picks or not enabled():
        return 0
    try:
        from .discovery import chat_json
        out = chat_json(PROMPT.format(summary=str(event.get("event_summary", ""))[:400],
                                      rows=_rows(picks)), max_tokens=700)
        got = {}
        for c in (out.get("calls") or []):
            if isinstance(c, dict) and c.get("code"):
                d = str(c.get("direction", "")).strip()
                got[str(c["code"])] = (d if d in VALID else "unknown",
                                       str(c.get("why", "") or "")[:200])
        n_bad = 0
        for p in picks:
            d, why = got.get(str(p.get("code", "")), ("unknown", ""))
            p["dir_recheck"] = d
            p["dir_recheck_why"] = why
            orig = str(p.get("direction", "") or "")
            if d != "unknown" and orig and orig != "多空分化" and d != orig:
                n_bad += 1
                warn(f"方向复核不一致 {p.get('name')}({p.get('code')}): "
                     f"打分判 {orig}，复核判 {d}｜{why}")
        missing = [p.get("code") for p in picks if p.get("dir_recheck") == "unknown"]
        if missing:
            warn(f"方向复核未回传 {len(missing)} 只（按 unknown 处理，不等于一致）: {missing}")
        return n_bad
    except Exception as exc:  # noqa: BLE001 - 复核是增强不是依赖
        warn(f"方向复核不可用，本轮不复核（不影响选股）: {type(exc).__name__}: {exc}")
        for p in picks:
            p["dir_recheck"] = "unknown"
        return 0
