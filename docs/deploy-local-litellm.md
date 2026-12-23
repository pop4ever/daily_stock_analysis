# 本地部署记录：Mac mini self-hosted runner + 局域网 LiteLLM 聚合入口

本 fork 的上游是 <https://github.com/ZhuLinsen/daily_stock_analysis>。
每日分析跑在**家里 Mac mini 的 self-hosted runner** 上，大模型走局域网内的
LiteLLM 聚合入口，零公网 API 成本、数据不出户。

## 为什么不用 GitHub 托管 runner

`LLM_CUSTOM_BASE_URL` 指向 `http://192.168.1.41:4001/v1`（RFC1918 地址）。
GitHub 托管的 `ubuntu-latest` 在公网，访问不到；要让云端 runner 用本地模型，
只能把推理端点经隧道暴露到公网——多一个攻击面，且延迟更差。所以选自建 runner。

## 拓扑

```
GitHub (schedule 工作日 18:00 CST / workflow_dispatch)
   │  只下发 job 定义
   ▼
Mac mini 192.168.1.41
 ├─ actions-runner（LaunchAgent: actions.runner.pop4ever-daily_stock_analysis.weis-mac-mini-dsa）
 │    标签: self-hosted, macOS, ARM64, dsa      工作目录: ~/actions-runner/_work/...
 ├─ ~/dsa-venv            Python 3.11 (Homebrew) 常驻 venv，跨次复用
 └─ Caddy :4001 → LiteLLM Proxy（聚合入口）
        model_name: qwen3.8-flash-next  → Strata : halogen : AI VM = 4 : 2 : 1（simple-shuffle）
```

## 配置在哪（GitHub 侧）

Repository **Variables**：

| 名称 | 值 | 说明 |
|---|---|---|
| `LLM_CHANNELS` | `custom` | 渠道模式；启用后顶层单厂商 Key 被忽略 |
| `LLM_CUSTOM_PROTOCOL` | `openai` | OpenAI Chat Completions |
| `LLM_CUSTOM_BASE_URL` | `http://192.168.1.41:4001/v1` | 聚合入口（LAN IP，容器/主机都可达） |
| `LLM_CUSTOM_MODELS` | `qwen3.8-flash-next` | 聚合别名；DSA 内部会带 `openai/` 前缀，出网前会剥掉 |
| `LLM_CUSTOM_ENABLED` | `true` | |
| `STOCK_LIST` | `600519,hk00700,AAPL,TSLA,NVDA` | 自选股 |
| `REPORT_LANGUAGE` / `MARKET_REVIEW_REGION` | `zh_CN` / `cn` | |
| `ANALYSIS_TIMEOUT_MINUTES` | `60` | 首次实跑 5 只股串行跑了 20 分钟，30 分钟默认值不够 |
| `MAX_WORKERS` | `3` | 并发分析，对齐 Strata 的 `--parallel 3` |
| `PER_STOCK_TIMEOUT_SECONDS` | `900` | **默认 300 不够**：单股单次 LLM 调用就 110~120 s，首跑有 2/5 只股被 `Stock analysis cancelled` 掉 |

Repository **Secrets**：

| 名称 | 说明 |
|---|---|
| `LLM_CUSTOM_API_KEY` | 占位用；LiteLLM 未设 master_key，DSA 的渠道就绪判定要求非空 |

另外仓库里建了一个名为 `STOCK_LIST` 的 **Environment**——上游 job 写了
`environment: STOCK_LIST`（兼容把变量放 Environment 的老用法）。

## 对上游 workflow 的改动（`.github/workflows/00-daily-analysis.yml`）

1. `runs-on: ubuntu-latest` → `runs-on: [self-hosted, dsa]`
2. 删掉 `actions/setup-python@v6`，改用 `$HOME/dsa-venv`。
   setup-python 要从 `github.com/actions/python-versions` 下载 darwin-arm64 发行版，
   本机直连下载失败 → 步骤直接红。自建 venv 还能跨次复用依赖。
   注意 launchd 起的 runner `PATH` 很窄，python3.11 要显式探 Homebrew 路径。
3. `${SEARXNG_PUBLIC_INSTANCES_ENABLED,,}` → `tr` 小写：macOS 自带 `/bin/bash` 是 3.2，
   不支持 bash 4 的参数展开（这一步原本会 `bad substitution`）。
4. `import futu` 检查改成非致命：装不上只影响 `--portfolio` 的富途持仓导入。

## 运维

```bash
# runner 状态 / 重启
cd ~/actions-runner && ./svc.sh status
launchctl kickstart -k gui/$(id -u)/actions.runner.pop4ever-daily_stock_analysis.weis-mac-mini-dsa

# 手动触发（跳过交易日检查）
gh workflow run "每日股票分析" -R pop4ever/daily_stock_analysis -f mode=full -f force_run=true

# 看最近一次运行与日志
gh run list -R pop4ever/daily_stock_analysis --workflow "每日股票分析" --limit 5
gh run view <id> -R pop4ever/daily_stock_analysis --log-failed

# 依赖变化后更新常驻 venv（runner 每次也会 pip install -r 对齐）
~/dsa-venv/bin/pip install -r requirements.txt

# 换模型：只改 Variable，不用改代码
gh variable set LLM_CUSTOM_MODELS -R pop4ever/daily_stock_analysis --body qwen3.8-flash-next-think
```

报告落在 Actions 的 artifact（`analysis-reports-<run>`，含 `reports/` 与 `logs/`），
本地跑则在 `reports/report_YYYYMMDD.md`。当前**没配任何通知渠道**，
日志里 `No notification channels configured, skipping push` 属正常；
要推送就把 `NTFY_URL`/`TELEGRAM_BOT_TOKEN` 之类 Secret 加上即可。

## 验收（都实测过）

- **确实走本地**：把 `LLM_CUSTOM_BASE_URL` 指到死端口，分析立刻
  `NativeConnectionError: [Errno 61] Connection refused`，且报
  `All LLM models failed (tried 1 model(s))`——没有偷偷回落云端。
- **模型身份**：日志 `[LLM Response] qwen3.8-flash-next (configured: openai/qwen3.8-flash-next) succeeded`；
  带 `openai/` 前缀直接打网关会 400 `Invalid model name`，说明出网前确实剥了前缀。
- **单股耗时**：约 140 s（含行情抓取）；单次 LLM 调用 110~120 s。
- **首次 Actions 实跑**（run 50845092552，stocks-only）：✅ success，报告含 3/5 只股。
  失败的 hk00700 / AAPL 是 `PER_STOCK_TIMEOUT_SECONDS` 默认 300 s 被取消，不是 LLM 挂了；
  已把并发提到 3、单股上限放到 900 s。
- **JSON 解析**：偶发 `invalid_json at validation for backend litellm` → 重试后成功。
  聚合里某些后端会把推理文本混进正文，属于模型侧抖，不是部署问题；
  持续发生就把 `LLM_CUSTOM_MODELS` 换成 `qwen3.8-flash-next-think` 或 `-fast` 对比。

## 回滚

```bash
gh variable set LLM_CUSTOM_BASE_URL -R pop4ever/daily_stock_analysis --body <公网渠道 URL>
gh variable delete LLM_CHANNELS -R pop4ever/daily_stock_analysis   # 回到单厂商 Key 模式
# workflow 改回云端
git revert <部署提交>   # 或把 runs-on 改回 ubuntu-latest
# 卸掉 runner
cd ~/actions-runner && ./svc.sh stop && ./svc.sh uninstall
```

## 已知边界

- 计划任务只在**默认分支**上生效，且要求 mini 当时开着（runner 是 LaunchAgent，
  开机自启但要已登录过 GUI 会话；关机期间不会补跑）。
- self-hosted runner 会执行仓库里的工作流代码。当前 Actions 权限设为
  `allowed_actions: all`（`local_only` 会导致 `actions/checkout` 这类市场 Action 直接
  startup_failure，实测）；请在 **Settings → Actions → General → Fork secret
  restrictions / Require approval for first-time contributors** 确认需要审批，
  别让陌生 PR 直接在这台 mini 上跑代码。
- 行情源默认走 AkShare/Baostock/YFinance 免费接口，无限流保证；
  需要稳定行情再配 `TUSHARE_TOKEN`。

## 失败补跑（工作流内置）

症状：一次跑完报告只覆盖 3~4 只股票，日志里是
`[NVDA] Analysis unsuccessful: LLM response is not valid JSON` 或 `Stock analysis cancelled`。
模型在 JSON 外面加了说明文字或多段代码块时，`src/analyzer.py:6244` 直接判 `ambiguous_json` 丢股，
重试次数不可配。

工作流因此在「执行股票分析」末尾加了一段补跑：**只补本轮失败的股票**，
`--no-market-review --no-notify` 再跑一轮，两份报告都留在 artifact。
补跑结果不改变 job 颜色（失败细节看日志与 `reports_retry/`）。

### 定下这段实现的三条实测约束（别再改回去）

1. **第二次成功运行会整份覆盖 `reports/report_YYYYMMDD.md`**（实测：先跑 600519 出报告，
   再单跑 TSLA 成功后报告只剩 TSLA）→ 首轮报告先 `cp` 到 `reports_retry/round1_*`，
   补跑结果存 `round2_*`，然后把 `reports/` 恢复成首轮（覆盖面最大那份）。
2. **断点续传只复用行情数据，不复用 LLM 分析**（日志 `data already exists, skipping fetch (resume)`，
   但每只仍打 `[LLM Call]`）→ 重跑全表等于再花一遍全量调用，所以只补失败清单。
3. **补跑必须 `--no-notify`**，否则一份仪表盘被推两次。

补跑用「步骤开始前的字节偏移」切出本轮日志再 grep，不能整份文件当本轮证据。
**但追加的原因不是「跳 run」，而是同一 run 内的第二次 `main.py`。**实测（2026-12-22）：
14:47:12 首轮写 `Succeeded: 3, failed: 2`，14:54:59 补跑**追写到同一个文件**
`Succeeded: 1, failed: 1`；整份 grep 会把补跑轮的失败当成本轮失败，有第三轮就滚着抱回去。
而**跳 run 不追加**：11:36 那轮的日志在 14:31 那轮里已不存在（`actions/checkout` 默认 `clean: true`
会把 untracked 的 `logs/`、`reports/` 清掉，靠「创建必要目录」步骤重建）。
——曾写过「同一天的 log 是追加写的（workspace 不整份清）」，那句是错的：做法（偏移切日志）保留，
理由以本段为准。这段逻辑在 bash 3.2（macOS 自带）下测过四种场景：
有失败、零失败（不调补跑）、失败代码不在 STOCK_LIST、以及失败行写在步骤起点之前。

端到端实跑（2026-12-22 14:31 CST 那轮，含飞书推送）：

| 时刻 | 事件 |
|---|---|
| 14:47:12 | 首轮 `Succeeded: 3, failed: 2`（TSLA、NVDA 挂） |
| 14:47:13/15/16 | 飞书 3 条全 `sent successfully`（22.6 KB 报告分 3 片） |
| 14:47:19 | 首轮报告备份为 `reports_retry/round1_*` |
| 14:54:59 | 补跑 `Succeeded: 1, failed: 1` → `round2_*` 写出 |
| — | 14:47:16 之后直到 14:55 作业结束再无一节 `Feishu Webhook` 日志 → `--no-notify` 实测不重复推送 |

## 飞书（自定义机器人 webhook）

接线：Secret `FEISHU_WEBHOOK_URL` + `FEISHU_WEBHOOK_SECRET`（已开签名校验）。
签名 = `base64(HMAC-SHA256(key="{timestamp}\n{secret}", msg=""))`，`timestamp` 单位秒且距发送 ≤ 1h
（→ runner 系统时间飘了会报 `19021`）。

- 飞书硬限制：**单个请求体 ≤ 20 KB**；自定义机器人频率 100 次/分钟、5 次/秒，官方建议避开整点/半点。
- 日报全文实测 22,636 字节 → 上游 `FEISHU_MAX_BYTES` 默认 20000 贴着 20480 天花板，
  workflow 已把默认值改成 **18000**（实测分 3 条，均成功）。
- 想少收几条：`REPORT_SUMMARY_ONLY=true`（只推摘要，全文仍在 artifact）。
  注：`FEISHU_SEND_AS_FILE` 在 webhook 路径上是**死变量**（`_feishu_send_as_file` 在
  `feishu_sender.py` 里只赋值不引用），配了也没用。
- 添加入口只在**飞书桌面客户端**：群设置 → 群机器人 → 添加机器人 → 自定义机器人；
  网页版与手机端无此选项。

## 丢股实测记录（2026-12-22）

| 配置 | 成功/总数 | 5 股耗时 |
|---|---|---|
| 聚合别名（4 次） | 3/5、4/5、3/5、3/5 → 13/20 | ~1042 s |
| 聚合 + `LLM_TEMPERATURE=0.2` | 3/5（无效，已回滚） | 1042 s |
| 钉 `strata-qwen3.8-flash-next`（现用） | 4/5 | **658 s** |

### 根因（2026-12-22 定案）：思考把输出预算吃光了，JSON 被截断

先更正本文前面两条错的结论：
- 「钉到无上限的 Strata 仍失败 → **不是截断**」——错。确实是截断，只是截在**思考预算**里，
  不是 `max_tokens` 配小了。
- 「输出形态不合解析规则 / 多段代码块」——错。实测 NVDA 的回复以 json 代码围栏开头、TSLA 的以裸
  左花括号开头，**两者报的错完全一样**（ambiguous_json），围栏不是变量。

取证（都是同一轮里的真实日志，非推测）：

1. 失败响应长度挤在一起：`length 4836 / 4867 / 4898 chars`——撞天花板的形状，不是随机长文字。
2. 紧接着一行 `[LLM Integrity] Missing required fields ['dashboard.core_conclusion.one_sentence',
   'dashboard.intelligence.risk_alerts', …]`——JSON 不完整，不是“多写了废话”。
3. 同一分钟 **NVDA 也报同一条 ambiguous_json**（它靠补跑才过）→ 不是「TSLA 特有」，
   是**跟输出长度赛跑**的普遍故障：思考短的股票过，长的挂。

直接量后端（同 alias、`max_tokens=8192`）：

| 请求 | finish | completion_tokens | 正文字符 | reasoning 字符 |
|---|---|---|---|---|
| 基线（现状） | `length` | 8192 | 2,030 | **16,783** |
| `reasoning_effort: none` | — | — | — | **400 Bad Request**（此后端不收） |
| `chat_template_kwargs.enable_thinking=false` | 仍 `length`（探针要 6000 个数，本来写不完） | 8192 | **8,192** | **0** |

即：8192 token 额度里几乎全给了 `reasoning_content`，留给 JSON 的只够写半份报告。
DSA 侧的两个事实配合成了这个结果：

- `src/analyzer.py:4318` — `max_tokens` 默认 **8192**，且 `max_output_tokens` 从未被任何 env 写入
  `generation_config`（grep 无引用）→ 不可配。
- `src/agent/llm_adapter.py:356 get_thinking_extra_body()` — 思考开关是**按模型名硬编码的白名单**
  （deepseek-reasoner / deepseek-chat / MiniMax-M3.1-Flash），`strata-qwen3.8-flash-next` 不在表里
  → 不发任何思考控制参数。上游注释自己就写了这个坑：“hidden reasoning cannot consume the
  whole completion budget and leave an empty answer”。

可用药方：`chat_template_kwargs.enable_thinking=false`（实测 reasoning 直接归 0，还快 ~20%）。
`reasoning_effort` 这条走不通（400）。

另外保留那条取证教训：各后端「4/4 合规」的微测**无效**，探针输出太短既没触到 token 上限、
也没进入长报告才会出现的截断区间。这类合规率必须用真实量级的输出测。

## 本地跑事件模式（`--event-screen`）要 export 的东西

仓库里**没有 `.env`**（key 不进仓），所以本地直接跑会出现一个很误导的现象：
事件选股整段跑通、台账落盘、卡片生成，但 `Succeeded: 0, failed: 5`，
日志里是 `LLM API Key 未配置`（`src/analyzer.py`）。

那不是事件代码坏了——**事件链和个股链读的是两套 LLM 配置**：

| 链路 | 配置来源 |
|---|---|
| 事件链（选板/粗筛/打分/深挖）`src/event/llm.py` | `LITELLM_BASE_URL` / `LITELLM_API_KEY`（默认 `http://192.168.1.41:4001/v1`） |
| 个股链 `src/analyzer.py` | `GEMINI/ANTHROPIC/OPENAI_API_KEY`，或自定义渠道 `LLM_CHANNELS=custom` + `LLM_CUSTOM_*`（Actions 那边是 GitHub Variables + Secret `LLM_CUSTOM_API_KEY`） |

本地复刻 Actions 的配置：

```bash
cd ~/projects/dsa-fork
LLM_CHANNELS=custom LLM_CUSTOM_ENABLED=true LLM_CUSTOM_PROTOCOL=openai \
LLM_CUSTOM_BASE_URL=http://192.168.1.41:4001/v1 LLM_CUSTOM_MODELS=qwen3.8-flash-next-fast \
LLM_CUSTOM_API_KEY="$LITELLM_API_KEY" \
~/dsa-venv/bin/python main.py --event-screen --no-market-review --force-run --no-notify
```

`--no-notify` 别省：不加会真推飞书（个股报告 + 事件卡片各一次）。
`--force-run` 也要：否则启动去重门会跳过当日已跑过的清单。

判据别看 `Succeeded` 一行就完事，事件链要单独核这几行（都在 stdout）：
`打分采样 N/N 次`、`Top5 合成排序: 代码:分数(出现x/x次) …`、`事件台账追加 N 条`、
估值降级时是 `TQ Local 不可达…改用腾讯备源`（**降级不是失败**，5/5 仍能拿到 px）。

## 飞书卡片折叠（`FEISHU_CARD_FOLD_TECH`，默认开）

**先说清飞书的能力边界**（实测算过）：单张卡上限 18.5KB，单只股票的完整分析卡 ≈8.3KB，
所以一轮事件模式的 5 只 = **5 条独立消息**。飞书**没有"折叠一条消息"的能力**，
能折的只有卡片内部的 `collapsible_panel`。想少收到几条消息只能改推送内容（见下）。

默认折叠后每张个股卡的第一眼从 25 行压到 8 行：

```
一句话结论（加粗）
时间敏感度
⚠ 风险警报（红字，永远在折叠线以上）
▸ 技术面与作战计划（点位 · 仓位 · 清单 · 归因）｜2项通过 · 1项注意 · 1项缺失   ← 点开
▸ 展开完整详情（通过项 · 行情技术 · 财务 · 情报与来源）                        ← 点开
生成时间与模型
```

三条设计约束（都有测试钉住）：

1. **风险警报不折**——折叠不许把风险提示折没。
2. **有紧急风险的股票，技术面面板默认展开**——止损位/仓位纪律就在这些细节里。
3. **折叠只挪位置不丢内容**：`test_feishu_v2_fold_loses_no_text` 直接比较折叠与不折叠
   两种渲染的全部文字，集合必须相同。

关掉：`FEISHU_CARD_FOLD_TECH=0`（GitHub Variables 加同名变量即可）。
注意卡片超字节会走 `_flatten_card_elements` 摊平分页——数据不丢但折叠会没，
只有超 18.5KB 才触发，单只卡 ~8.3KB 正常情况下碰不到。

## 「只看事件卡」的三处配置（2026-12-23）

用户要的是：**不收到任何自选股卡片，只收事件卡；新闻 7×24 每小时抓一次。**

| 改什么 | 值 | 说明 |
|---|---|---|
| `PUSH_STOCK_CARDS` | `0`（workflow 里默认已是 `0`） | 个股卡片整类抑制 |
| 事件探测 cron | `0 * * * *` | 7×24 每小时，168 轮/周 |
| 自选股 18:00 日报 cron | **已注释停掉** | 卡片被抑制后这条已无推送产出，只会烧 runner/LLM |

判据是「这条消息的 viewmodel 带 `stocks` 字段」，不是路由——事件卡和个股仪表盘过去
走的是同一条 `route_type="report"`，按路由一刀切会连事件卡一起砍掉。
**事件卡（纯 markdown，无 viewmodel）与大盘复盘卡（无 `stocks` 字段）都不受影响。**

### 守卫装在哪（这里踩过两次，别再看错）

1. `NotificationService` 存配置的名字是 **`self._config`**，不是 `self.config`——
   写成后者会永远取到默认值 `True`，开关静默失效。
2. 漏斗不止一个：pipeline 既走 `send_with_results`，也**直接调** `notifier.send_to_feishu(...)`。
   只堵 `send_with_results` 时实测 `Card 2.0 chunk 1/5` 照样发出去。
   所以 `_install_stock_card_gate()` 在 `__init__` 里按签名**自动包住所有接受
   `viewmodel=` 的渠道入口**（12 个 sender mixin 没有共同基类，逐个改必漏）；
   以后新增渠道只要接受 viewmodel 就自动受管。
   排除 `send_to_context`——那是交互式机器人的上下文，不是推送，抑制它等于让机器人答不上来。
3. 抑制返回 `success=True`（`send_with_results`）/ `True`（渠道入口）：
   **抑制 ≠ 失败**，否则调用方会当成推送失败去重试或告警。

### 三个后果，接受前先看

- **自选股历史与回测不再积累**（那条 18:00 定时是它的数据来源）。事件选股的标的仍会写
  `stock_daily` 与事件台账，所以 PE 校准的样本继续攒，但自选股那批断了。要恢复：取消 cron 注释。
- **夜里也会推事件卡**。用户明确要 7×24，所以没做静默时段；要安静就在 cron 里排除小时，
  例如 `0 1-8 * * *` 之外（或反过来只保留 `0 9-23 * * *`）。
- **个股分析仍然在跑**（5 只约 4-8 分钟、会烧 LLM），只是不推送——`reports/` 与
  数据库照常写。想连跑都省掉，需要再加一个「事件模式跳过个股分析」的开关，目前没做。
