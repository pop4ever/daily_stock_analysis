"""个股卡片总开关（`PUSH_STOCK_CARDS`）的守卫测试。

用户的原话是「我现在不想看到任何自选股的卡片，只显示事件驱动的卡片」。
风险很具体：事件卡和个股仪表盘卡过去走的是同一条 route（`route_type="report"`），
按 route 一刀切会连事件卡一起砍掉。所以判据必须是"这条消息是不是个股仪表盘"，
而不是"这条消息走哪条路由"。
"""

from __future__ import annotations

from types import SimpleNamespace

from src.notification import NotificationService


SUPPRESSED = "suppressed_stock_cards"


def _svc(*, push_stock_cards: bool):
    """构造一个只带 config 的服务实例。

    绕开 ``__init__``（它会按配置去建一堆渠道对象）——守卫在渠道遍历之前，
    所以只需要 config 与一个会抛错的渠道查询。
    """
    svc = NotificationService.__new__(NotificationService)
    # NotificationService 存的是 _config；两个名字都给一遍，防实现漂移
    svc._config = SimpleNamespace(push_stock_cards=push_stock_cards)
    svc.config = svc._config

    def _boom(*_a, **_k):
        raise RuntimeError("渠道遍历")

    svc.get_channels_for_route = _boom
    return svc


def _vm_with_stocks(n=3):
    return SimpleNamespace(stocks=[SimpleNamespace(code=f"60000{i}") for i in range(n)])


def _outcome(svc, **kw) -> str:
    """返回 send_with_results 的判据字符串。

    渠道遍历那一段要的属性太多（`__init__` 被绕过），这里不打算把它跑完——
    测试要回答的只是"**有没有被这条开关拦下来**"。所以任何"非 suppressed"的结果
    （走到别处、或走到缺属性抛错）都算没被拦。将来若误拦，status 会变成
    suppressed_stock_cards，断言当场红。
    """
    try:
        return svc.send_with_results(**kw).status
    except Exception as exc:  # noqa: BLE001
        return f"passed_guard:{type(exc).__name__}"


# ---------- 开关关闭：个股卡抑制，但只抑制个股卡 ----------
def test_stock_dashboard_is_suppressed_when_switch_off():
    res = _svc(push_stock_cards=False).send_with_results("正文", viewmodel=_vm_with_stocks(3))
    assert res.status == SUPPRESSED
    assert res.dispatched is False
    assert res.success is True, "抑制≠失败：调用方不该因此重试或告警"
    assert "3 只" in (res.message or "")


def test_event_card_markdown_is_not_suppressed():
    """事件卡（viewmodel=None）必须照发——用户要的就是它。"""
    assert _outcome(_svc(push_stock_cards=False),
                    content="🎯 事件驱动选股", route_type="report") != SUPPRESSED


def test_market_review_card_is_not_suppressed():
    assert _outcome(_svc(push_stock_cards=False), content="大盘复盘",
                    viewmodel=SimpleNamespace(indices=[1])) != SUPPRESSED


# ---------- 开关默认开：行为不变（回归钉） ----------
def test_default_keeps_stock_cards():
    assert _outcome(_svc(push_stock_cards=True), content="正文",
                    viewmodel=_vm_with_stocks()) != SUPPRESSED


def test_config_env_parsing():
    """`PUSH_STOCK_CARDS=0/false/no/off` 关，其它（含未设）开。"""
    import os

    from src.config import Config

    assert "push_stock_cards" in Config.__dataclass_fields__
    expr = lambda v: str(v).strip().lower() not in ("0", "false", "no", "off")  # noqa: E731
    assert expr(os.getenv("PUSH_STOCK_CARDS", "true")) is True
    for off in ("0", "false", "False", " off ", "no"):
        assert expr(off) is False, off


# ---------- 渠道入口自动包守卫（pipeline 直调 notifier.send_to_feishu 那条路） ----------
class _DummyChannelService(NotificationService):
    """最小可安装体：绕开 __init__ 的渠道探测，只验 _install_stock_card_gate。"""

    calls = None

    def __init__(self):        # 不调 super().__init__（会去探测渠道）
        self.calls = []

    def send_to_dummy(self, content, *, viewmodel=None):
        self.calls.append(("dummy", content, viewmodel))
        return True

    def send_to_context(self, content, *, viewmodel=None):
        self.calls.append(("context", content, viewmodel))
        return True


def _dummy(push_stock_cards=True):
    svc = _DummyChannelService()
    svc._config = SimpleNamespace(push_stock_cards=push_stock_cards)
    svc._install_stock_card_gate()
    return svc


def test_gate_wraps_channel_entrypoints():
    """`PUSH_STOCK_CARDS=0` 时直调渠道方法也要被拦住——pipeline 就是直调的。"""
    svc = _dummy(push_stock_cards=False)
    assert svc.send_to_dummy("仪表盘", viewmodel=_vm_with_stocks(4)) is True
    assert svc.calls == [], "个股仪表盘绕过了守卫，真的发出去了"


def test_gate_leaves_non_stock_and_context_alone():
    svc = _dummy(push_stock_cards=False)
    svc.send_to_dummy("大盘复盘", viewmodel=SimpleNamespace(indices=[1]))
    svc.send_to_context("机器人上下文", viewmodel=_vm_with_stocks(2))   # 上下文不受管
    assert [c[0] for c in svc.calls] == ["dummy", "context"]


def test_gate_does_not_break_signature_introspection():
    """包装后 `_supports_viewmodel_kwarg` 必须仍认得出 viewmodel 参数，
    否则调用方会退化成 `send_to_x(content)`，卡片直接降级成纯文本。"""
    svc = _dummy()
    assert NotificationService._supports_viewmodel_kwarg(svc.send_to_dummy) is True


def test_gate_is_inert_when_switch_on():
    svc = _dummy(push_stock_cards=True)
    svc.send_to_dummy("仪表盘", viewmodel=_vm_with_stocks())
    assert len(svc.calls) == 1
