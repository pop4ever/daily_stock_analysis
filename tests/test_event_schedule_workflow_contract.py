"""事件模式调度与推送范围的 workflow 契约。

为什么值得钉死：这些值只存在于 YAML 里，改错了不会有任何 Python 测试变红，
而它的表现是"该推的没推 / 不该推的一直推"——只有等下一次定时跑才发现。
2026-12-23 用户要求：7×24 每小时抓新闻；不推自选股卡（`PUSH_STOCK_CARDS=0`）。
"""

from __future__ import annotations

from pathlib import Path

import yaml

WF = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "00-daily-analysis.yml"


def _doc():
    # YAML 1.1 会把裸 `on` 解析成布尔 True，两种键名都要兜
    d = yaml.safe_load(WF.read_text(encoding="utf-8"))
    return d.get("on", d.get(True))


def _analysis_step_envs():
    doc = yaml.safe_load(WF.read_text(encoding="utf-8"))
    jobs = doc["jobs"]
    steps = [s for job in jobs.values() for s in (job.get("steps") or [])]
    return [s.get("env") or {} for s in steps if s.get("env")]


def test_event_probe_is_24x7_hourly():
    crons = [s["cron"] for s in _doc().get("schedule", [])]
    assert crons == ["0 * * * *"], f"事件探测应为每整点、7×24，实际 {crons}"


def test_weekday_only_and_intraday_windows_are_gone():
    """旧口径的两条（工作日盘中 / 工作日 18:00）不许悄悄活回来。"""
    crons = [s["cron"] for s in _doc().get("schedule", [])]
    dead = {"0 2-7 * * 1-5", "0 10 * * 1-5"}
    assert not (set(crons) & dead), f"已废弃的 cron 又出现了: {set(crons) & dead}"


def test_daily_stock_report_cron_is_disabled_but_documented():
    """停用的方式是注释（保留恢复路径），不是删除——注释里必须还说清为什么停。"""
    raw = WF.read_text(encoding="utf-8")
    assert "# - cron: '0 10 * * 1-5'" in raw, "18:00 自选股日报应当是注释停用，便于恢复"
    assert "PUSH_STOCK_CARDS" in raw.split("# - cron: '0 10 * * 1-5'")[0][-600:], \
        "停用的原因要写在同一处，否则下次没人敢恢复"


def test_push_stock_cards_defaults_off_in_workflow():
    """workflow 侧默认就是 0（只看事件卡）。

    写成 `${{ vars.PUSH_STOCK_CARDS || '0' }}`：留一个 GitHub Variables 的口子，
    用户想恢复个股卡不用改代码，加一个变量即可。
    """
    hits = [env["PUSH_STOCK_CARDS"] for env in _analysis_step_envs() if "PUSH_STOCK_CARDS" in env]
    assert hits, "workflow 里没有 PUSH_STOCK_CARDS —— 用户要的『不推自选股卡』没有生效路径"
    assert all("'0'" in str(v) for v in hits), hits


def test_concurrency_group_still_prevents_overlap():
    """每整点一轮，单轮可能跑到 1 小时以上；同组并发必须排队而不是并行写状态文件。"""
    doc = yaml.safe_load(WF.read_text(encoding="utf-8"))
    c = doc.get("concurrency") or {}
    assert c.get("group"), "没有 concurrency group，两轮回同时会抢事件状态文件"
    assert c.get("cancel-in-progress") in (False, "false"), \
        "cancel-in-progress=true 会杀掉正在跑的分析，台账与 marker 都写不上"
