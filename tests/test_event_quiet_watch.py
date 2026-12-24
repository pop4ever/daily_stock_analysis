import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from datetime import datetime
import event_quiet_watch as w


def _rec(tier, at, n=3):
    return {"recorded_at": at, "impact_tier": tier,
            "event_summary": "事件" + at[-2:], "cands": [{"code": str(i)} for i in range(n)]}


def test_digest_counts_and_top3():
    day = "2026-12-24"
    rows = [_rec("轻微", f"{day}T01:00:00"), _rec("中等", f"{day}T02:00:00", n=9),
            _rec("中等", "2026-12-23T02:00:00")]   # 昨天，不该进
    s = w.digest(rows, day)
    assert "被挡 2 条" in s and "中等×1 轻微×1" in s and "(9只)" in s
    assert "12-23" not in s


def test_all_block_needs_both_conditions():
    now = datetime(2026, 12, 24, 12, 0)
    rows = [_rec("轻微", (now - __import__("datetime").timedelta(hours=h)).isoformat())
            for h in range(10)]
    assert "全拦" in w.all_block_alert(rows, now, pushed_24h=0)
    assert w.all_block_alert(rows, now, pushed_24h=1) == ""    # 有放行就不报
    assert w.all_block_alert(rows[:2], now, pushed_24h=0) == ""  # 拦太少不报（小样本）
    old = [_rec("轻微", "2026-12-01T00:00:00")]
    assert w.all_block_alert(old, now, pushed_24h=0) == ""      # 24h 窗外不算


def test_broken_line_does_not_break_decision():
    p = __import__("tempfile").mktemp()
    open(p, "w", encoding="utf-8").write('{"recorded_at":"x"\n' +
                                         __import__("json").dumps(_rec("轻微", "2026-12-24T01:00:00"), ensure_ascii=False) + "\n")
    assert len(w.load_quiet(p)) == 1
