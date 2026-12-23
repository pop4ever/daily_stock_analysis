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


def test_no_condition_pins_a_cron_literal_that_is_not_scheduled() -> None:
    """`github.event.schedule == '...'` 里的字面量必须真的出现在 on.schedule 里。

    这类耦合是我自己造出来的：cron 从 '0 2-7 * * 1-5' 改成 '0 * * * *' 时没同步
    步骤条件，于是那一步的条件永远为假——而 YAML 解析、dispatch 冒烟全都发现不了
    （dispatch 走的是另一个分支）。通用规则比逐条人肉核对可靠。
    """
    import re

    data = yaml.safe_load(WF.read_text(encoding='utf-8'))
    scheduled = {
        entry.get("cron")
        for entry in (data.get(True) or data.get("on") or {}).get("schedule", [])
        if isinstance(entry, dict)
    }
    # 只看真正的条件行：YAML 注释里也会提到这个写法（本文件就是这么解释历史的），
    # 不剔除注释的话测试会被自己的说明文本绊倒（我第一版就红在这）。
    code_lines = [ln.split("#", 1)[0] for ln in WF.read_text(encoding="utf-8").splitlines()]
    pinned = set(re.findall(r"github\.event\.schedule\s*==\s*'([^']+)'", "\n".join(code_lines)))
    assert pinned <= scheduled, (
        f"条件里钉了未排班的 cron：{sorted(pinned - scheduled)}；on.schedule 实有 {sorted(scheduled)}。"
        "要么删掉这个耦合，要么把 cron 加回 on.schedule。"
    )


def test_external_dispatch_can_take_the_event_path() -> None:
    """fork 上 GitHub 不跑 schedule（实测 0 条），定时靠外部 `gh workflow run -f mode=event`
    发起 —— 所以 event 相关步骤**必须**能被 workflow_dispatch 命中，否则外部触发是空转。
    """
    text = WF.read_text(encoding="utf-8")
    assert "github.event.inputs.mode == 'event'" in text
    assert "github.event_name == 'workflow_dispatch'" in text
