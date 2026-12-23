# 13 条既有失败：根因与修复方案（待审，未实施）

基线：`92fcf3c`（本次改动之前）同样 13 failed —— 与本轮事件/推送改动无关，已在临时 worktree
上跑同四个文件复现同一份名单证明。全量：11510 passed / 13 failed / 24 skipped。

每条都给了**实测报错**，不是推测。四类根因不同，修法与风险也不同。

---

## A 组（1 条）—— 我自己的错

`tests/test_check_env_encoding.py::test_requirements_file_is_ascii_decodable`

```
UnicodeDecodeError: 'ascii' codec can't decode byte 0xe9 in position 663
```

- **根因**：`requirements.txt` 里我写的中文注释（字节 663 起）：
  `akshare==1.20.37           # 钉版(2026-12-22 实测验证)：唯一…`
  提交 `284bed5`（昨天 17:40）。测试要求 requirements.txt 纯 ASCII。
- **该契约为什么存在**（不是随意加的）：pip 在某些 Windows/受限 locale 下按
  cp1252 读 requirements，非 ASCII 注释会让安装整条失败；仓库里另有
  `check_env.py` 对 cp1252/ascii 的显式处理，说明这条线是刻意维护的。
- **修法**：把那一行注释改成英文（**保留钉版与实测日期信息**），不动测试。
- **风险**：无。改注释不改依赖。
- **验证**：`pytest tests/test_check_env_encoding.py -q` → 3 passed；
  并 `python -c "open('requirements.txt','rb').read().decode('ascii')"`。

---

## B 组（2 条）—— workflow 步骤的可移植性真缺陷（值得修，不只是让测试变绿）

文件：`.github/workflows/ci.yml` 的 `docs-contract-tests` job（步骤在 145-160 行附近）。
测试把该步骤的内联 bash 抠出来，用 `shutil.which("bash")` 跑 —— 在 macOS 上是
**/bin/bash 3.2**（Apple 因 GPLv3 停在 3.2），CI 上是 ubuntu bash 5。

### B1 `test_docs_contract_tests_step_discovers_nested_fixture_tests`
```
/bin/bash: line 11: mapfile: command not found   (rc=127)
```
- **根因**：步骤里 `mapfile -t files < <(...)`，`mapfile` 是 bash 4+ 才有的。
- **修法**：换成 bash 3.2 也支持的等价写法：
  ```bash
  files=()
  while IFS= read -r f; do [ -n "$f" ] && files+=("$f"); done < <(printf '%s\n' "$matched" | LC_ALL=C sort)
  ```
- **行为等价性要点**：保留 `LC_ALL=C sort` 顺序、保留空元素过滤；
  `${#files[@]}` 与 `"${files[@]}"` 在 3.2 下均可用。

### B2 `test_docs_contract_tests_step_skips_cleanly_when_no_files_match`
```
assert 0 >= 2   # 期望「真错误」返回码 ≥2，实际 0
stdout='No docs/fixture contract test files matched; skipping pytest.'
```
- **根因**：步骤用 **grep 退出码方言**区分「没匹配到」和「真出错」：
  ```bash
  if [ "$grep_rc" -eq 1 ]; then echo "No ... matched; skipping"; exit 0
  elif [ "$grep_rc" -ne 0 ]; then echo "Failed to discover ..." >&2; exit "$grep_rc"; fi
  ```
  测试构造的是「`tests/` 目录不存在」应当算**真错误**。GNU grep（ubuntu）对此退 **2**；
  **BSD grep（macOS）退 1** —— 于是 macOS 上被判成"没匹配到、正常跳过"，退 0。
  同一个 workflow 在两个平台上语义不一致：真实场景是「tests 目录被误删/路径写错」，
  在 macOS 上会被**静默跳过**而不是报错。
- **修法**：不依赖 grep 的退出码方言，先显式判断前置条件：
  ```bash
  if [ ! -d "tests" ]; then
    echo "Failed to discover docs/fixture contract tests (tests/ directory missing)" >&2
    exit 2
  fi
  ```
  保留原 grep_rc 分支（`-eq 1` 才算"没匹配"）。这样 GNU/BSD 行为一致，
  且「目录被误删」在任何平台都红。
- **风险**：CI 上若哪天 tests/ 真不存在会由"静默跳过"变成"红" —— 这正是期望行为；
  需确认 ubuntu 上 `tests/` 恒存在（是仓库目录，checkout 后必在）。
- **验证**：两条测试转绿；再把 `tests` 临时改名跑一次，确认红且 stderr 有那句。

---

## C 组（5 条）—— 真联网集成测试，本机网络到东财不通/被限流

`tests/test_fundamental_adapter_contracts.py` 里 5 条 `*_real_akshare_*`：

```
AssertionError: assert [] == ['0.000001']        # 东财返回空列表
http.client.RemoteDisconnected: Remote end closed connection without response
requests.exceptions.ConnectionError: ('Connection aborted.', RemoteDisconnected(...))
  akshare/stock/flow/stock_fund_em.py:498 stock_sector_fund_flow_rank
```

- **根因**：这些用例**故意打真 akshare**（名字里就写 real），依赖东财 push2 接口。
  本机直连不稳定（本项目另处已记录 push2 会把本机 IP 打到 `Push2RateLimitError`，
  首次约 5 分钟、反复触发 40 分钟以上）。它们没有被标 `network`，所以
  `pytest -m "not network"`（CI 里就是这么跑的）**不会**排除它们 —— 也就是说
  **CI 也一直在依赖外网可达性**。
- **方案（两件一起做，别只做第一件）**：
  1. 给这 5 条加 `@pytest.mark.network`，并加 opt-in 门：
     `@pytest.mark.skipif(not os.getenv("DSA_ALLOW_NETWORK"), reason="打真东财接口，需显式开启")`。
     这样本地/CI 默认绿，需要验真接口时 `DSA_ALLOW_NETWORK=1 pytest -m network`。
  2. **同时补离线替身用例**：用 `requests_mock`/monkeypatch 喂一份东财响应夹具，
     覆盖同样的契约（"资金流字段必须带 `000001`/深市证券代码"、"缺板块金额时要冒泡到
     manager 与 agent"）。**只加 skip 不补替身 = 覆盖率净减**，是本方案我最担心的点，
     请重点审这条：夹具该钉哪些字段、够不够挡住回归。
- **风险**：真接口回归不再被日常跑到 → 靠 (2) 的替身 + 定时（可选）手动开 `DSA_ALLOW_NETWORK`
  在 runner 上跑一次补。
- **验证**：默认 `pytest -q` 这 5 条 skip；`DSA_ALLOW_NETWORK=1` 时仍会跑（本机可能红，
  但至少是"真网络问题"而不是"环境噪音"）；新增替身用例在断言上必须**能咬**
  （把适配器改坏一次看红不红）。

---

## D 组（5 条）—— 上游测试假设 Linux 路径/工具语义（最需要你拍板的一组）

`tests/test_web_auth_smoke_isolation.py`，来自**上游** commit `07f4cdb`（作者 GitPupil），
不是我们写的。三条可辨识的症状：

1. `assert False = Path('/private/var/folders/…/tmp.X').is_relative_to(Path('/var/folders/…/dsa smoke (space & tmp)'))`
   —— macOS 的 `/var` 是 `/private/var` 的 symlink，测试两边一边 resolve 一边不 resolve。
2. `assert '中文 冒烟 & 路径' in '/…/tmp.Y77Oq9ucNZ/run_isolated.py'`
   —— 隔离 runner 落到了系统临时目录，没落在用例要求的非 ASCII 工作目录下，
   所以路径里当然不含那段中文（同一条 `is_relative_to` 的另一种表现）。
3. `assert 'unsafe SQLite workspace path' in ''`，`returncode=99`，**stdout/stderr 全空**
   —— `scripts/web_auth_smoke.sh` 在到达那句校验之前就静默退 99。
   「静默非零退出」本身是真缺陷（用户看不到任何提示），但**我还没定位到是哪一步**
   （我的复现尝试因为脚本无执行位/环境不对而失败，没有证据就不写结论）。

- **候选修法（请审者明确指出该选哪个，或都不对）**：
  - **D-A（最小、诚实）**：这 5 条加平台门
    `@pytest.mark.skipif(sys.platform != "linux", reason="上游用例假设 GNU 工具与 /var 非 symlink 语义")`。
    CI（ubuntu）继续全量保护，macOS 开发机不再被环境噪音挡路；不动上游文件。
    缺点：macOS 上这 5 条等于不保护，"没测到"的风险由 CI 承担。
  - **D-B（真修）**：(1) 测试两侧统一 `resolve()`；(2) 定位 rc=99 的静默退出点，
    给它加一行明确报错（这条独立有价值，不依赖其余）；(3) 若确认是脚本对
    TMPDIR/工作目录的 canonicalize 与调用方不一致，改脚本保持"用调用方给的目录、
    只在比较时 canonicalize"。风险：动上游代码，未来 rebase 上游会冲突。
  - **D-C（只做无争议的一半）**：只修 rc=99 的静默退出（加错误消息），
    其余 4 条走 D-A 平台门。
- 我倾向 **D-C**：不吞上游、不给 macOS 假绿、把真缺陷（静默退出）修掉。
  但"定位 rc=99"要额外时间，若审者认为不值，就 D-A。

---

## 明确不在本方案里做的事

- 不为了让数字好看而放宽任何断言。
- 不删用例。加 skip 的每条都要写 reason 与"何时该跑"。
- C 组不"顺手"改成 mock 就完事（那会把真接口回归保护清零）。
- 不改 `requirements.txt` 的依赖版本本身。

## 请审者重点推翻的问题

1. B2 用 `[ ! -d tests ]` 代替 grep_rc 判断，是否漏掉其它"真错误"类别（权限、非法正则、
   路径里有空格/换行）？GNU/BSD 还差哪些退出码？
2. B1 的 while-read 写法在 `set -euo pipefail` 下有无边界问题（空 `matched`、
   含空格文件名、`files=()` 在 `set -u` 下展开 `"${files[@]}"` 的旧 bash 陷阱）？
3. C 组只加 skip 是否等于自我欺骗？替身用例要钉到什么程度才算保住契约？
4. D 组三个选项，哪个不会变成"macOS 上假绿"？"上游文件不动"和"真修"该怎么权衡？
5. A 组把注释改英文之外，是否应该顺手加一条 CI 检查防止再混入非 ASCII
   （我这次就是随手加中文注释造成的）？
6. 方案里有没有"把测试改成迁就实现"的地方？如果有，指出来。
