# 事件模式定时：为什么必须外部发起（fork 不跑 schedule）

## 一句话

`on.schedule` 在这个 fork 上**从来没有触发过一次**。不是没新闻，是 GitHub 不给 fork 排班。
定时改由 mini 的 launchd 每整点发起 `gh workflow run -f mode=event`。

## 证据（2026-12-23 实测，全部可复跑）

```bash
gh run list -R pop4ever/daily_stock_analysis --event schedule --limit 100   # → 0 条
gh run list -R ZhuLinsen/daily_stock_analysis --event schedule --limit 3    # → 有，最近 2026-12-23T02:05:15Z
gh repo view pop4ever/daily_stock_analysis --json isFork                    # → isFork=true
gh api repos/pop4ever/daily_stock_analysis/actions/permissions              # → enabled=true, allowed_actions=all
gh workflow list -R pop4ever/daily_stock_analysis --all --json name,state   # → 每日股票分析 state=active
```

GitHub 官方口径：*"When a public repository is forked, scheduled workflows are disabled by default."*

**关键认知**：`state=active` 只代表"没被手动禁用"，**不代表调度器给它排了班**。
所以 `gh workflow enable` 不是解法（我一开始就差点把 active 当成"配置正确"，
只核了 YAML 和 dispatch，没核 `--event schedule` 历史——"配置里写了"不等于"会触发"）。

## 现在的机制

| 件 | 位置 | 说明 |
|---|---|---|
| 发起脚本 | `deploy/dsa-event-dispatch.sh` | 每小时：有 run 在跑就跳过；否则 `gh workflow run -f mode=event -f force_run=true` |
| 定时器 | `deploy/com.homelab.dsa-event-dispatch.plist` → `~/Library/LaunchAgents/`，launchd `com.homelab.dsa-event-dispatch` | **每小时第 7 分钟**（GitHub 明确说整点是 schedule 排队高峰，可能延迟甚至丢，故用非整点） |
| 看门狗 | 同一脚本 | 最近一条 run 超过 `DSA_STALE_MIN`（默认 95 分钟）→ P1；按状态跃迁去重，恢复推 OK |
| 报警 | `~/.local/lib/ntfy-alert/alertlib.sh` 的 `ntfy_alert` | sequence=`dsa-event-dispatch`，一条告警一条恢复，不刷屏 |

三个设计决定（都不是随手选的）：

1. **`on.schedule` 保留不删**。cron 的意图是真的，假的是 GitHub 对 fork 的行为；删掉会把
   「fork 转正 / 上游同步后自动恢复」这条路一起删掉。文件里写明实测证据即可。
2. **`force_run=true`**。7×24 含周末与节假日，交易日检查会把它们全跳过；
   同一事件的重复推送由 runner 上的指纹去重挡住（`~/.dsa-event-state.json`，TTL 7 天）。
3. **报警投递成功才标「已报警」**。`ntfy_alert` 只在 HTTP 2xx 返回 0；
   若 429 时照样置位，看门狗会在第一次投递失败后**永久闭嘴**——这正是本项目反复踩的
   "把没送到当成没问题"。日志里会留 `报警投递失败 → 不标已报警`。
4. **「查不到状态」不等于「没故障」**：`gh run list` 失败要连续 2 轮才报警
   （一次网络抖动不误报，但绝不静默吞掉）。

## ⚠️ 当前阻塞（需要人工处理，API 层修不了）

`gh workflow run` 现在回：

```
could not create workflow dispatch event: HTTP 422: Actions has been disabled for this repository.
```

已排除的可能（都有实测）：

| 怀疑 | 实测 |
|---|---|
| runner 掉了 | `gh api .../actions/runners` → `weis-mac-mini-dsa status=online busy=false` |
| workflow 被禁用 | 全部 `state=active`（只有上游带过来的 Network Smoke / Stale 是 `disabled_fork`） |
| 仓库 Actions 关了 | `GET actions/permissions` → `enabled=true, allowed_actions=all`；幂等 `PUT` 同样无效 |
| 只针对某条 workflow | 对 `ci.yml` 发 dispatch 同样 422 |

→ 结论：**GitHub 侧（账号或仓库级）把 Actions 停了**，而 permissions API 仍自称 enabled。
要看的地方：`https://github.com/settings/billing`（付款失败/消费上限会停 Actions，
UI 有横幅但 API 不反映），以及仓库 Actions 页顶部的横幅。
恢复后**不需要再做任何操作**——launchd 每 :07 会自动恢复发起，看门狗会自动推「恢复」。

## 另一条正在发生的沉默故障：报警配额

`~/.local/share/ntfy-alert/push.log`：

```
11:53:15 429 限流/配额，停止重试 | ratelimit: "messages";r=0;t=2413 | retry-after=2413
11:53:15 prio=4 http=429 | [P1][macmini·dsa-event] DSA 事件轮 … 分钟没有新 run
```

`messages r=0` = 该 topic 的消息桶已空，约 40 分钟才回。`hl-macmini-*` 是**共享 topic**，
多个监控挤同一个桶。缓解顺序：① 报警状态机不置位（已做）；② 真需要可靠性的监控项
换**独立 topic**；③ 别用会周期性刷屏的检查去占配额。

## 验收

```bash
# 1) 定时器在位、排班对
launchctl print "gui/$(id -u)/com.homelab.dsa-event-dispatch" | grep -E "state|Minute"

# 2) 手动跑一轮，看决策（会真发 dispatch；Actions 恢复前会看到 422）
bash ~/projects/dsa-fork/deploy/dsa-event-dispatch.sh
tail -5 ~/.local/state/dsa-event-dispatch/dispatch.log

# 3) 恢复判据（这才是"跑起来了"的证据，不是 cron 文件存在）
gh run list -R pop4ever/daily_stock_analysis --workflow 00-daily-analysis.yml \
  --limit 3 --json createdAt,event,status --jq '.[]|"\(.createdAt) \(.event) \(.status)"'
#    期望：每轮一条 event 模式的 run，相邻间隔 ≤ ~1 小时

# 4) 事件卡片真的落到群里（终判据）
tail -200 ~/.dsa-data/../logs/...   # runner 侧日志：[event] 事件卡片已单独推送
```

## 回滚

```bash
launchctl bootout "gui/$(id -u)/com.homelab.dsa-event-dispatch"
rm ~/Library/LaunchAgents/com.homelab.dsa-event-dispatch.plist
# 脚本与 plist 都在仓里（deploy/），git revert 对应 commit 即可
```
