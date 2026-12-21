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
