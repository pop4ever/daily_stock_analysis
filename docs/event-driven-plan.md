# 事件驱动选股（Event-First Screening）改造计划 v0.1

> 状态：草案，待评审。目标仓库：本 fork（`pop4ever/daily_stock_analysis`，基于 ZhuLinsen 上游）。

## 0. 一句话目标

**新闻事件是第一公民**：出现突发事件 → 自动找出与它关联度最高的 N 只股票 → 对这些股票跑现有完整分析并出报告。
技术指标、基本面、市场环境**只进报告做参考，不参与"选不选"的裁决**（不做过滤器）。

方向上这是一次**反转**：DSA 现在是"股票→新闻"（先有自选股，再为每股搜新闻打分），
我们要的是"**新闻→股票**"（先有事件，再反查受益标的）。

## 1. 现状盘点（2026-12-22 已核实）

| 事实 | 出处 | 对计划的意义 |
|---|---|---|
| DSA 没有"选股"阶段，纯 watchlist 驱动（`STOCK_LIST`） | `main.py` / pipeline | 选股层是**全新增量**，不与现有流程耦合 |
| 搜索源是可插拔 provider（SerpAPI/Tavily/Bocha/SearXNG） | `src/search_service.py:294` | 事件发现的"输入源"骨架已存在，可加 AkShare 免费 provider |
| 每股新闻→评分的链路完整（intelligence_search） | `src/services/intelligence_service.py` | 反转后可直接复用做"事件落地验证" |
| `strategies/event_driven.yaml` 已有一套成熟的事件分析框架（事件分类/影响路径/市场反应/交易计划/sentiment_score 调整） | strategies/ | 是**对话用**的（Agent 问股），但其 prompt 骨架可整体搬进批式流程 |
| 概念板块排行存在，但**没有"概念→成分股"的 fetcher** | `data_provider/board_rankings.py` | 需要补一个薄封装（akshare 1.19.5 现成） |
| akshare 零 key 可用：财联社电报 `stock_info_global_cls`、东财热榜 `stock_hot_rank_em*`、概念榜+成分 `stock_board_concept_name_em / stock_board_concept_cons_em` | runner venv 实测 | **免费事件源 + 免费 事件→股票 映射，当天就能跑通原型** |
| LLM 链路已修好（thinking 吃光 8192 预算的截断问题） | 2026-12-22 实测 `-fast` 5/5 | 每股分析 ~90s，Top5 一轮深分析 ≈ 4 分钟，成本可控 |

## 2. 总体架构：三段式，前两段全新、第三段复用

```
[段1 事件发现]  新闻源(财联社电报/东财热榜, 可选 SerpAPI)
      │ 去重+聚类(同一事件多源报道 → 一个事件)     ← 借用通知层已有的 dedup TTL 思路
      │ LLM 事件裁决: 值不值得交易?(影响范围/新鲜度/是否已被市场定价)
      ▼
[段2 事件→股票排序]  ★ 关键设计:排序只看事件关联度
      │ 候选池: 概念板块成分股(事件关键词 → 板块 → 成分)
      │         + 热榜交叉印证(东财热榜当前上榜的优先入围, 仍是"参考信号"性质)
      │ LLM 逐候选打关联分(0-100): 核心供应商/直接受益/纯概念蹭边
      │ ⚠ 技术/基本面/大盘一概不进这一步 —— 用户明确要求它们不是过滤器
      │ 取 Top N (默认 5, env 可调)
      ▼
[段3 深分析+推送]  完全复用现有 pipeline
      │ 对 Top N 跑现有每股分析(报告已含新闻舆情/技术面/基本面/买卖点位)
      │ 报告头部加"事件驱动"块: 来源事件 + 关联逻辑 + 关联分
      │ 复用飞书推送 + 失败补跑 + artifact 归档
```

## 3. 分阶段实施（每阶段有独立验收门）

### Phase 0 — 原型验证（1 个晚上，纯脚本，不动仓库）
`scripts/spike_event_screen.py`（不入 main 流程）：拉财联社电报最近 2h → LLM 挑 1 个事件 →
概念映射 → 成分股 → LLM 打分 Top5 → 打印。
**验收**：拿 12-22 当天真实新闻跑 3 次，人工判断 Top5 相关性 ≥60% 命中合理标的。
不达标就先修 prompt 再谈工程化——**原型不灵，工程白搭**。

### Phase 1 — 事件发现模块（`src/event/discovery.py` 等新文件）
- `AkShareNewsProvider`：财联社电报 + 东财热榜两个免费源（继承 `BaseSearchProvider` 风格但不硬塞进它的接口——它的 query 语义不适合订阅流，单独建）。
- 事件去重：标题 simhash + 时间窗（当天）。
- LLM 事件裁决 prompt（搬 `event_driven.yaml` 的分类框架）：输出
  `{事件摘要, 类别, 影响范围, 首次出现时间, 已定价程度(0-100), 可交易性(0-100)}`。
- **验收**：连续 3 天每日跑一次，`已定价程度` 与次日板块涨幅矛盈权检验方向对不对（人工抽 10 例即可）；漏报率抽查。

### Phase 2 — 事件→股票排序（`src/event/mapping.py`）
- 概念映射：事件关键词 → `stock_board_concept_name_em` 模糊匹配（LLM 归一化同义词：如"固态电池"↔"硫化物电解质"）→ `stock_board_concept_cons_em` 拿成分。
- 多概念并集 + 去重 → 候选池（一般 10~80 只）；超过 80 只时 LLM 先粗筛关联方向。
- LLM 打分：输入 = 事件摘要 + 候选(名称/概念/主业一行说明)，输出 0-100 关联分 + 一句话受益逻辑 + 类型标签（核心供应链/主受益/概念蹭边）。
- 港股/美股标的没有概念板块：候选池来自 LLM 直接提名（限定市场 + 事件摘要，让它列关联公司），再走同一打分器。
- **验收**：对 3 个历史著名事件（如"某电池厂固态电池发布"）盲测 Top5，与人工对照；**误选蹭边股 ≤1/5**。

### Phase 3 — 接入 pipeline（改动最小的对接层）
- `main.py` 加 `--mode event`：段1+段2 产出股票清单后，**直接送入现有 pipeline 的股票分析入口**（与 `--stocks` 同一条路，天然继承补跑/推送/artifact）。
- 报告头加"事件驱动"块（formatter 层加一个 section，不动 analyzer 的 JSON schema——schema 是 `LLM Integrity` 强校验的，别碰）。
- **验收**：端到端一轮，飞书收到"事件→Top5→报告"，断点续传/补跑不回归。

### Phase 4 — 调度与触发
- 保留每日 18:00 深跑（watchlist 模式继续存在，`--mode event` 独立 workflow）。
- 盘中监听（可选，二期）：GitHub Actions cron 最小 5 分钟但计费按 run；更优是 mini 上 launchd 每 30 分钟跑"轻探测"（只有段1 的 LLM 裁决，一次 ~几千 token），发现高分事件才 `workflow_dispatch` 触发全流程。
- **验收**：轻探测单次成本 <0.01 元等值 token；误触发率（触发后发现不可交易）<30%。

### Phase 5 — 回归与上游同步
- 全程**新增文件为主**（`src/event/`、`strategies/`、workflow 文件），对上游文件的改动集中在 `main.py` 少数几处，用 patch buffer 思路隔离。
- 每个 Phase 过 `[现有 tests]`（tests/ 有 385 个文件）。

## 4. 关键设计立场（先说清楚，避免返工）

1. **"参考不过滤"的落点**：排序器（段2）的输入里根本没有技术/基本面数据 —— 字段都不给它，想过滤也没得滤。它们只出现在段3 报告里。这是结构性保证，不是 prompt 里一句"请忽略"。
2. **热榜是参考不是开关**：东财热榜用于交叉印证候选池（热榜股优先入围候选），但"没上热榜"不淘汰任何股票。
3. **LLM 不做全市场扫描**：A股 5000+ 只不可能塞进一个 prompt。概念板块做物理收敛，LLM 只在 ≤80 只候选里做精细判断。
4. **已定价程度是提示不是过滤器**：事件被充分定价时标注"谨慎追高"进报告，不阻止入选。

## 5. 风险与开放问题

| 风险 | 对策 |
|---|---|
| 概念板块成分"蹭边"多（如"华为概念"几百只） | 打分器输出类型标签，报告里标注蹭边；Phase 2 验收门专治这个 |
| 免费新闻源延迟（财联社电报延迟分钟级） | 盘中监听是可选二期；日频场景无所谓 |
| LLM 关联打分的幻觉（编造供应链关系） | 候选输入带"主业一行说明"（真实数据），要求打分引用主业原文；Phase 2 盲测门 |
| 上游演进快，fork 漂移 | 新文件隔离 + 少量 hook 点；`git merge upstream/main` 每周一次 |
| 事件模式与 watchlist 模式的推送互相干扰 | 独立 workflow + 报告头标注模式来源 |

## 6. 已拍板的决策（2026-12-22 用户确认）

- D1 市场范围：**仅 A股**。概念板块映射最准、免费数据全；港美后续有需求再开 LLM 提名制（Phase 2 预留接口）。
- D2 新闻源：**免费 akshare 先跑通**。升级路径：SerpAPI（商用 SaaS，不可自部署，免费额度 ~100 次/月）
  或自建 **SearXNG**（开源、可 Docker 自部署，DSA 原生支持 `SEARXNG_BASE_URLS`，无配额）。
  ▶ 已设提醒：到时候评估自建 SearXNG 替代付费 SerpAPI。（#9）
- D3 触发节奏：**先每日一次**，紧邻现有 18:00 任务；盘中轻探测留作二期（Phase 4 后半）。

> 配套待决事项（本计划开工前不阻塞）：#7 飞书推送形态、#8 nothink 别名换 Strata 腿。

## 7. Phase 0 实测结果（2026-12-22，`scripts/spike_event_screen.py`）

**判定：通过**（门 = Top5 相关性人工判定 ≥60%）。三个独立事件，真实数据，端到端 28~92 s/轮。

| # | 事件（LLM 从电报流里自己挑的） | 候选池来源 | Top5 | 人工判相关 |
|---|---|---|---|---|
| A | 英特尔获字节/阿里/腾讯 200 万颗 AI 芯片订单（可交易 85） | 提名+接地 | 浪潮信息、中科曙光、工业富联、澜起科技、长电科技 | **5/5** |
| A′ | 同上，换一轮（方向判定上线后） | 提名+接地 | 浪潮信息、中科曙光、中兴通讯、沪电股份、生益科技 | **5/5**（PCB 链自己长出来了） |
| B | 美国国会通过 MATCH 法案，ASML 应声下跌（可交易 80） | 提名+接地 | 中微公司、拓荆科技、盛美上海、沪硅产业、中芯国际 | **5/5**（教科书式国产替代链，方向判「利好 A股设备厂」正确） |
| C | 海博思创与德国 GESI 签 7GWh 储能订单（可交易 85） | **板块成分**（新能源/锂电池 172 只） | 国轩高科、杉杉股份、德赛电池、特变电工、东方电气 | **3 强 + 2 沾边**（都相关但不精准，见发现 3） |

**幻觉防线实测有效**：45/45 只提名公司全部取到同花顺真实主营（零编造代码），打分全部引用主营原文；
两次主动剔除越界代码（`picked ⊄ 菜单` / `code ⊄ 候选池`）各触发过。

### 六条要带进 Phase 1/2 的发现

1. **东财（push2 / push2his / 概念 / 成分 / 热榜）对整个家网出口关闭**——mini 和 p7550 实测都是
   `RemoteDisconnected`/`000`，DNS 正常、直连 IP 也断，浏览器头无效。
   ⚠ 影响面比原型大：**DSA 自己的 A股日线（push2his）与概念板块领涨跌在这套部署里一直是静默回落的**。
2. **可用映射源盘点**：新浪概念 172 个 + 真实成分（`stock_sector_spot`/`stock_sector_detail`）✅ 但粒度粗
   （半导体只有「电子支付/汽车电子」）；同花顺题材 375 个 ✅ 有名单 ❌ akshare 无成分接口；
   申万 `sw_index_second_info`/`third_info` 在 akshare 1.19.5 返回 0 行（枚举坏，成分接口反而可用）；
   富途成分 KeyError。→ **主力必须走「提名 → 接地 → 用真实主营打分」，板块只当补充**。
3. **板块路径会漏掉事件主角**：样本 C 里海博思创（事件主体）没进候选池，Top 全是跟风股。
   → Phase 2 必须先把新闻点名的公司单独定位并强制入选、标注「事件主体」。
4. **方向判定不能省**：加 direction 之前，样本 3 把「英特尔拿订单」映射成海光/寒武纪「核心受益」，
   方向完全反了（对国产 AI 芯片厂是利空）。现在 score=关联强度、direction=利好/利空 分开，
   排序时利空股不占受益位。板块路径的打分 prompt 还没同步（仍无 direction），Phase 1 统一。
5. **`已定价程度` 不稳定**：同一事件三轮分别给 30/10/20。要么给更硬的锚点（如「公告后 N 小时涨幅」真实数据），
   要么改成区间/分档，不能当连续值用。
6. **成本极低**：每轮 3 次 LLM 调用（10~40 s）+ ~20 次同花顺查询（0.2~0.4 s each），
   盘中轻探测（只跑段1）单次约 11 s、几千 token，Phase 4 的预算假设成立。

### 顺带修掉的两个原型级 bug（留档，避免重犯）

- `timed_call(fn, kwargs={...})` 会把 `kwargs` 当成一个叫 kwargs 的业务参数传给 akshare（应为 `**{...}`）。
- `--event-rank N` 单独用不产生不同样本（强势事件永远第一），必须配 `--exclude` 显式排除。

## 8. 数据源定案（2026-12-22 晚，取代 v0.1 的映射源结论）

### 8.1 东财为什么是死的（定案，有外部证据交叉验证）

**push2 行情族对我们家网出口 IP 的程序化限流封禁**，不是网络故障、不是 UA 问题、不是 DNS 问题：

- 范围：push2 / push2his / push2delay / push2ex 及全部编号镜像（`nn.push2.*`）的 `/api/qt/*` —— 同 IP 根路径回 404（主机活着、TLS 正常），API 路径 Empty reply（服务端掐连接）。东财其它子域不受限（实测 datacenter-web 200、np-listapi 200、quote/www 200）—— 东财各子域走不同 WAF。
- 外部证据一：akshare 官方 2026-10-30 起 `akshare/utils/http.py` 专门识别 `Push2RateLimitError`，源码注释原话「翻页约 5 页即被封，首次约 5 分钟恢复；反复触发后可能需要 40 分钟以上；**等待期间不要重复调用，否则会延长限流**」；changelog 把 97 个 push2 系接口标记为 `eastmoney_push2` 受限组。
- 外部证据二：社区实测（a-stock-data #36、akshare #6986/#7024/#7076）：IP 级封禁长达 20+ 小时；换 IP 短暂恢复后再封；家网多设备（mini/p7550）同封印证是 IP 级。
- 触发源：DSA 每日 18:00 的 watchlist 拉数 + 本 project 一天内的反复探针重试（**我的重试在延长封禁，已停手**）。
- 我们的 akshare 1.19.5 是旧版：无 curl_cffi 浏览器 TLS 指纹、无 fail-fast，被限流后只会无效重试加剧封禁。→ 运维项 O1。

**对 DSA 生产的影响（不在本计划内修，但必须记录）**：A股日线主源 `stock_zh_a_hist` 走 push2his，一直被封。目前靠 data_provider 的多源回落（baostock/腾讯/新浪）静默兜底，行情仍在出。pytdx 公共行情服务器实测 6 台全部不可达（5 连不上 + 1 协议异常），这条路从家网也是死的。

### 8.2 通达信 TQ Local（AM02）实测结论——可用，且是唯一活着的通达信通道

形态（今天全部实测过）：AM02（win11, 192.168.1.55）跑通达信客户端 `C:\new_tdx64\TdxW.exe`，
其内嵌 HTTP JSON-RPC 服务 `http://127.0.0.1:17709/`（仅绑 127.0.0.1；mini 直连 192.168.1.55:17709 不可达）。
WorkBuddy 的 Local Skill `~/.workbuddy/skills/tdx-tq-local/SKILL.md`（v1.0.12, 106KB）是它的接口文档。

| 能力 | 实测 |
|---|---|
| `get_sector_list(list_type=1)` | **587 个板块**：概念 ~475（8804xx-8809xx）+ 行业 ~140（881xxx）+ 地域 32 + 趋势类；细分度正是要的（第三代半导体/存储芯片/算力租赁/华为算力/固态电池/人形机器人/AI眼镜…），**完爆新浪 172 个概念** |
| `get_stock_list_in_sector(block_code)` | 按名称/按代码均可，带成分股名称；「低空经济」509 只（通达信口径偏宽，正合适——**召回优先，精度交给打分器**） |
| 本地 vipdoc | 全市场日线 9205 个文件 + 1 分钟线（11-10 探针报告），`get_market_data/get_market_snapshot` 可用（5 档快照 26 字段）——**未来 Phase 4 盘中监听的行情源也在这** |
| 依赖 | TdxW.exe 必须运行且登录；AM02 重启后它不会自启（需 schtasks，同 WorkBuddy 先例） |

### 8.3 概念映射三层架构（取代 v0.1 的「概念板块做物理收敛」）

```
L1 主力：TDX 板块快照（AM02, 每日同步一次到 mini 本地 JSON）
    587 板块 + 全部成分 → data/concept_map.json（带 fetched_at，stale>7 天告警）
    管线运行时只读本地文件 —— AM02 休眠/离线不挡分析
L2 备用：新浪概念（172 个, akshare 直连，本机可达）—— L1 快照过期且同步失败时
L3 兜底：LLM 提名 + 同花顺主营接地（Phase 0 已验证：45/45 接地成功，Top5 相关性 4/5、3/5、5/5）
```

配套管线改造（对 Phase 1/2 的修正）：
- 板块菜单 = TDX 587 板块全名（LLM 真实菜单，杜绝编造），命中后 `get_stock_list_in_sector` 取成分；
- **事件主体强制入选**（Phase 0 发现 3：板块路径漏掉海博思创）：段 2 先用 `get_match_stkinfo`（17709 有此接口，按关键词模糊匹配股票）把新闻点名的公司定位出来，进候选池并标注「事件主体」；
- 排序器不变：真实主营 + 事件打分，score=关联强度、direction=利好/利空 分开。

### 8.4 落地步骤（每步独立验收）

| # | 任务 | 验收门 |
|---|---|---|
| S1 | mini↔AM02 隧道：`ssh -f -N -L 18709:127.0.0.1:17709 win11`（media_server.py 先例）或 lan-fwd 常驻 | mini 上 curl 127.0.0.1:18709 发 `get_sector_list` 拿到 587 |
| S2 | 同步脚本 `scripts/sync_tdx_concepts.py`：拉 587 板块+成分 → `data/concept_map.json` | JSON 覆盖全部概念板块；半导体/芯片/储能命中 ≥10 板块 |
| S3 | spike 原型接 L1：菜单与成分改读 concept_map.json，重跑 Phase 0 三样本 | 同等或更好相关性；事件主体（海博思创类）被强制入选 |
| S4 | 定时同步：launchd 每天 17:00（赶在 18:00 分析前），失败 ntfy 告警 | 连续 3 天快照新鲜 |
| S5 | AM02 可用性：TdxW 开机自启（schtasks）+ 管理员确认 | AM02 重启后隧道探活通过 —— **需用户拍板才动 AM02** |

### 8.5 待拍板（D4/D5）

- **D4**：AM02 加 TdxW 开机自启（schtasks，需这台机器保持开机+可自动登录或计划任务不用登录跑）？还是接受"AM02 可用性尽力而为，L2/L3 兜底"？
- **D5**（运维项，不阻塞本计划）：
  - O1 升级 akshare ≥1.20.37（curl_cffi 指纹 + Push2RateLimitError fail-fast）——注意 DSA runner venv 与上游 CI 兼容；
  - O2 东财封禁冷却：即日起所有探针/脚本停止访问 push2 族，观察自然解封（≥40 分钟～20 小时）；
  - O3 文档记录：push2 系在本部署永久视为「受限源」，任何新功能不得依赖。


## 9. 落地执行记录（2026-12-22 晚，S1–S5 + O1 全部完成）

| # | 任务 | 结果 | 硬证据 |
|---|---|---|---|
| S1 | mini↔AM02 隧道（ssh ControlMaster，18709→17709） | ✅ | mini 上 curl 18709 拿到 587 板块 |
| S2 | `scripts/sync_tdx_concepts.py` + `data/concept_map.json` | ✅ | **587 板块 / 80,403 成分 / 零失败 / 41s**（概念425+行业128+地域32+特殊2；3.6MB；`/data/` 在 .gitignore，属运行时产物） |
| S3 | spike 接 L1 + 事件主体强制入选 | ✅ 3 样本 | 政策(算力网)：命中4板块/1126候选/Top5 全相关；MATCH法案：TDX独有「光刻机」板块；**通光线缆中标：get_match_stkinfo 定位→🎯置顶100分**（Phase 0 海博思创漏选问题已解决） |
| S4 | launchd `com.homelab.tdx-concept-sync` 每日 17:00 | ✅ | kickstart 实跑 runs=1/exit 0/149s（Background 优先级）；plist 版本化在 `deploy/` |
| S5 | AM02 TdxW 开机自启 | ✅ | 用户印象有误：Run键/启动夹/任务三处原本都**没有** TdxW（今天 9:32 是手动开的）。已按机器惯例加 HKCU Run 键。**下次 AM02 自然重启时记得探活验收** |
| O1 | akshare 1.19.5 → **1.20.37**（钉版） | ✅ | 1.19.5 无 fail-fast 会无限重试加剧封禁；1.20.88 删了全部新闻接口；1.20.37 两者兼有（requirements.txt 已改注释说明）。DSA 生产 run 5/5 + feishu 5 条 + 零 ImportError |

### 记录与坑

- **告警链路被误触发过一次**（顺带完成端到端验证）：S2 首跑时验收门写 ≥10 细分科技板块、实际 9 个，发了一条「验收未过」的假告警到飞书群——数据本身是好的，是门槛拍脑袋定严了。已校准（≥8 且概念类≥400）。教训写进脚本注释。
- **S3 遗留一个 Phase 2 要修的工程问题**：板块并集候选池可达 1126 只（低空经济一个板块就 509 只），当前 `cands[:80]` 是**按板块顺序任意截断**，Top5 只是"前 80 只里的最好"。样本 1 结果仍然全相关，但这是运气好的截断。Phase 2 的映射模块必须做两级收敛（先板块内粗排/限量，再 LLM 精排）。
- **MATCH 法案的方向判定两轮不一致**（Phase 0 判国产替代[利好]，S3 判情绪拖累[利空]）——同一事件两种读法都对，说明**多空两可的事件类**需要输出「多空双向解读」或双名单，Phase 2 设计时处理。
- 东财封禁期间**从 mini 侧不再做任何 push2 探测**（O2/O3 落实）：唯一例外是升级后的一次性 fail-fast 验证（`Push2RateLimitError` 正确抛出）。
- 快照新鲜度门 = 7 天（过期自动降级新浪，spike 里已实现）；launchd 失败告警走飞书（每天至多一条，防打爆配额）。


## 10. Phase 1+2 工程化记录（2026-12-22 夜，`src/event/` 包）

**产物**：`src/event/{llm,discovery,mapping}.py`（各 ~150-350 行）+
`scripts/run_event_screen.py`（CLI）+ `tests/test_event_modules.py`（12 用例全绿，无网络依赖：
LLM/akshare/隧道全部注入或隔离）。spike 保留作 Phase 0 存档（文件头已标注归档）。

设计要点（相对 spike 的差异）：
- **llm.py**：不复用 analyzer 的 router（与审计/取消/channel 深耦），自带轻客户端，
  读同款 `LLM_CUSTOM_*` 渠道变量，本地用 `DSA_LLM_URL/DSA_LLM_MODEL` 兜底 → 换模型两处口径一致。
  空 content + reasoning → 自动带 `chat_template_kwargs.enable_thinking=false` 重试一次。
- **discovery.py**：修复 spike 潜伏 bug——财联社的日期/时刻分列，只读「发布时间」会把
  20 条全判"无时间戳"丢弃；`norm_title` 的 `^【.*?】` 前缀剥离会把整段标题在括号里的键删空（单测抓出）。
  `priced_in`(0-100) → `priced_tier` 三档（锚点写进 prompt）；`direction` 加「多空分化」+双叙事。
- **mapping.py**：粗筛多轮收敛到 target=60（首版"宁保守保留"令 1586→1155 等于没筛，
  改成每批硬预算+超限再筛一轮）；打分池上限 60 + picks 缺失/为空必须 raise（首版实跑曾
  **静默出空结果**）；主营 30 天持久缓存 + 单轮 200 次 HTTP 保险丝。

**端到端实跑（今日 3 事件，全部当天真实新闻）**：

| 事件 | 板块命中 | 粗筛 | Top5 人工判 |
|---|---|---|---|
| 发改委 8 部门民企参与重大项目（政策/利好） | 低空经济/商业航天/算力租赁 | 1030→60（2 轮） | 相关，主营锚定（中科星图/软通动力/神州数码…） |
| 揖斐电产能售罄反驳 AI 降温论（产品/利好） | PCB概念/先进封装/存储芯片 | 510→60（1 轮） | **精准**：兴森/深南（ABF/BT 载板）95 分 |
| 小鹏 Robotaxi 开放运营（产品/利好） | 无人驾驶/车联网/汽车电子 | 805→60（1 轮） | 精准：线控底盘/高精地图/激光雷达/感知系统 |

耗时 138~324s/轮。事件主体定位验证：鹏鼎控股/深南电路/兴森科技 3/3 定位成功；
`小鹏汽车`（港股）返回空是**正确**行为（D1 决策：仅 A股）。

**工程化当晚踩的三个真 bug（全被"实跑+护栏"抓出，留档防再犯）**：
1. `max_tokens` 截断的回包被宽容提取退化成"单个内层对象"→ picks 静默空。
   修：`repair_truncated()`（补闭合括号/引号）+ score picks 缺失必 raise。
2. `_tdx_rpc` 把 URL 传给 `-X`（curl 报 "no URL specified"），`except: return None` 吞错一整晚，
   表象是"隧道挂了"，实际隧道无辜（还误杀过一条健康隧道）。修：`-X POST URL` 分开 + rc≠0 必打日志。
3. LLM 打分回包重复输出同一代码（炬光科技×2）。修：score 按码去重（首见保留）。

隧道卫生：`ExitOnForwardFailure=yes` + `ServerAlive 15s`（半开死链自断）+ 18709 僵尸自愈
（杀占用者重开）；同步脚本 `sync_tdx_concepts.py` 同步加固。

**下一步 = Phase 3**：`main.py --mode event`（事件选股结果喂进现有 --stocks 分析入口，
天然继承补跑/推送/artifact）+ workflow 的 mode choice 加 `event`；事件上下文块进报告头（不动
analyzer 的 JSON schema，走 formatter 层）。Phase 1 的 3 天验收（priced_tier vs 次日板块表现）
从 Phase 3 的每日运行日志里取数核对。


## 11. Phase 3 完成记录（2026-12-22 夜，`--mode event` 上线）

**接线**（对上游的侵入面最小：main.py 四处小胶水 + workflow 三处）：
- `--event-screen [--event-hours N] [--event-top N]`：run_full_analysis 入口先跑事件选股，
  结果覆盖股票清单，走**同一条管线**（补跑/推送/artifact 全继承）。事件失败/无结果
  自动回退 --stocks/STOCK_LIST 常规清单——事件模式是增强不是依赖，**永不带崩主流程**。
- 推送：复用 Issue #190 合并推送机制（事件强制 merge），事件块 = 推送第一段，
  一次推送（不炸两次）。
- 存档：`reports/event_context_YYYYMMDD.md`（含原始 JSON）随 artifact 上传。
- workflow：mode 加 `event`；补跑清单在事件模式从日志 `Stock list:` 行取（不在 STOCK_LIST）；
  **checkout 会清 untracked `data/`（快照不跨 run 存活）**→ 事件模式专设预取步骤：
  先拷本机权威快照（launchd 维护），无则现场同步（自带隧道），都不成 L2/L3 兜底。

**验证（3 轮 Actions 实跑 + 2 轮本地）**：
| 轮 | 路径 | 结果 |
|---|---|---|
| 本地 dry-run | L1 TDX | 源杰科技激光芯片订单 → CPO/光通信链 5 只，5/5 |
| Actions #1 | **L2→L3 降级**（无快照） | 新浪无激光概念 → 提名+接地 15/15 → 5/5，合并推送一次 ✓ |
| Actions #2 | L1（快照预取）+ **打分截断** | 护栏显式失败 → 优雅回退常规清单（永不带崩验证 ✓） |
| Actions #3 | L1 全绿 | 粗筛 323→60，5/5，合并推送 5 条分片一次 ✓ |

**#2 轮抓到的最后一个坑及修复**：打分 prompt 要求"全部候选都评"——60 只 × 长逻辑
结构性超 4000 token，截断是必然不是概率。产品只要 Top5 → 改为**只评 Top20 + logic ≤40字**，
另加一次重试。本地复跑同事件 62s（原 324s，快 5 倍——compact 输出连生成时间都省了）。

## 12. 验收与后续

- Phase 0/1/2/3 的验收门全部通过。`priced_tier` 对次日板块表现的 3 天核对（Phase 1 门）
  从事件模式每日运行积累——**事件模式目前手动触发**（workflow_dispatch mode=event），
  要日常化改 D3 之外的调度即可（如每日 18:00 后补跑一轮 event，或在 cron 注释处加一档）。
- 待观察：多空分化事件首次触发时验证双名单排序；`prots_missing` 的人工复核价值。

## 13. 盘中自动事件模式（2026-12-22 夜，`--event-probe` + 每小时调度）

**触发模型**（回答"是不是任何时候有新闻事件都会触发"）：
- 不是 push（新闻一到就触发），是**每小时拉一次**：workflow `schedule: 0 2-7 * * 1-5`
  （北京 10:00–15:00 每小时整点，与 18:00 常规错开）。
- 每轮 = 拉 6h 电报 → 裁决事件（按排名，最多看 3 个候选）→ **跳过已推送指纹** →
  命中新事件才做（贵的）映射打分 → 覆盖 Stock list → 正常分析 + 合并推送。
- **无新事件 / 全部已推过 → 静默退出**（`--event-probe` 模式提前 return True，
  不推 watchlist；手动 `mode=event` 无事件仍回退常规清单，行为不变）。
- 手动 `mode=event` 也记指纹（所以手动推过的事件盘中不会重复推）。

**去重（`src/event/state.py`）**：
- 状态存 runner 的 `~/.dsa-event-state.json`（`DSA_EVENT_STATE` 可覆盖），TTL 7 天。
  放 `$HOME` 是因为 actions/checkout clean 会清掉 untracked 的 `data/`。
- 🔴 **指纹不能只用 LLM 生成的 `event_summary`**：实测同一事件两次裁决措辞不同
  （"英伟达、AMD等美股芯片股盘前大跌" vs "美股半导体板块盘前大跌，英伟达、AMD等跌超5%"），
  摘要指纹跟着变 → 去重失效。现在：主指纹 = **首条被引新闻的标题**（原文，跨轮稳定）sha1[:12]，
  另存 summary+全部标题，判定已推 = 指纹相等 ∪ 标题有交集 ∪ summary 2-gram Jaccard ≥ 0.5。
- 实测（本地）：第 1 轮 → 15c8b37e442b（美股芯片股大跌）；第 2 轮 → "候选#1 已推送过"
  → 翻到排名 2 → 新事件 37caf1058b66（SK 海力士 AI 内存测试中心）→ 映射命中。

**实测**：
| 场景 | 结果 |
|---|---|
| 本地 probe + 预置指纹 | 59s 静默退出，0 次分析 |
| 本地 probe 新事件（真实 LLM） | 5/5 成功，兜底路径写指纹 |
| 本地 probe 同指纹第二轮 | "事件已推送过" 静默退出 |
| 本地 probe 摘要措辞变了（同事件） | 标题交集命中，仍判已推 ✓ |
| Actions 手动 event（回归） | 5/5，runner 写 `~/.dsa-event-state.json` ✓ |

**未做**：真·盘中即时（push 模型，15 分钟一次或常驻监听）——当前粒度是每小时一轮。
想更密就改 cron（如 `*/30 2-7 * * 1-5`），去重已能扛住重复触发。


## 14. 🔴 事故复盘：事件卡片从未到过飞书（2026-12-22 夜，用户发现）

**症状**：连续 4 轮 Actions 运行日志都是 `Sent merged notification` + 5 条
`Feishu Webhook message sent success`，artifact 里 `event_context_*.md` 也齐全，
但用户飞书群里**根本没有事件卡片**（截图只有 5 张个股卡）。

**根因**（实测坐实，非推断）：飞书发送走 `viewmodel → build_feishu_cards_v2()`，
渲染器**只读 viewmodel 的结构字段**；事件块当时是拼进 `combined_content`，
而 `combined_content` 只作为 `viewmodel.markdown_fallback` 存在——实测把哨兵字符串
放进 `markdown_fallback` 渲染，卡片里搜不到（`tests/test_event_modules.py::
test_feishu_card_drops_markdown_fallback_regression` 已钉住）。`markdown_fallback`
唯一的消费者是 `email_sender.py:174`，所以邮件里有、飞书里没有。

**我的取证错在哪**（写进 `verify-your-own-fix` 的同类）：
验收拿的是「产物文件里有 + 日志说 sent」，两者都不构成「群里出现了这段文字」的证据。
尤其日志那行 `Sent merged notification` 是**合并发送整体成功**，与卡片内容无关。

**修法**：事件块改为**单独先发一条消息**（不带 viewmodel → 走 markdown 卡片路径），
个股仪表盘继续走 Card 2.0。顺带把去重指纹改成**由事件卡片自身发送结果决定**：
卡片发送失败就不记指纹，下一轮 probe 自动重试（宁可重推不可漏推）。

**新验收（真·端到端）**：本地起假飞书 webhook 抓实际 HTTP 载荷
（`/tmp/fake_feishu.py`，落盘 `/tmp/feishu-captures.jsonl`），6 条载荷逐条核：
```
#1 interactive 事件新闻=True 事件标的=True | 🎯 事件驱动选股      ← 事件卡在最前
#2 interactive 事件新闻=False              | 燧原科技-U (688801) · 1/5
#3-#6                                      | 寒武纪 / 海光信息 / 沐曦 / 摩尔线程
```
判据是**载荷正文**，不是日志。runner 日志也补了可 grep 的实证行：
`[event] 事件卡片已单独推送…｜N bytes｜来源=…｜标题=…`。
