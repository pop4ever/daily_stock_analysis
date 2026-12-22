"""事件驱动选股（Event-First Screening）。

模块划分（计划 docs/event-driven-plan.md）：
- llm.py       轻量 LLM 客户端（读 DSA 同款 LLM_CUSTOM_* 环境变量，无新依赖）
- discovery.py 段1：多源电报抓取 → 去重 → 时间窗 → LLM 事件裁决
- mapping.py   段2：TDX 板块快照(L1)/新浪(L2) → 事件主体定位 → 粗筛 → 主营接地 → 打分
"""
