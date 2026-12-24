#!/bin/bash
# 事件模式：在 mini 本机直跑（2026-12-23 起的主链路）。
#
# 为什么不再走 GitHub Actions：
#   1) fork 的 on.schedule 从来没触发过（实测 0 条，见 docs/scheduling-external-dispatch.md）；
#   2) 账号 Actions 免费额度打满后 dispatch 回 422，整条链路黑；
#   3) 那个 "runner" 本来就是这台 mini —— GitHub 只提供了定时/checkout/存 secrets 三件事，
#      本地化后三件都归位，顺带消掉「checkout 每轮清 untracked」这个老毛病。
#
# 与 Actions 版的对应关系（复刻的是同一份配置，值来自 ~/.config/dsa/env）：
#   Variables → 该文件里的 export；Secrets → 同文件（600 权限）；
#   DATABASE_PATH → ~/.dsa-data/stock_analysis.db，**和 runner 用的是同一个库**，
#   所以 K 线累积与事件台账（event_picks.jsonl）不会因为换执行器而断档。
#
# 判据（不是"退出码为 0 就万事大吉"）：
#   - 非零退出 → P1（按状态跃迁去重，投递失败不置位）
#   - 距上一次成功 > STALE_MIN → P1（这条才是"链路还在跑"的判据）
#   - 「本轮没有新事件」是正常静默，不报警（去重状态 ~/.dsa-event-state.json）
set -uo pipefail
export PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8

ENV_FILE="${DSA_ENV_FILE:-$HOME/.config/dsa/env}"

# 先读配置文件，再算其余变量。顺序反了会静默失效：上一版 DSA_LOCAL_LOGS 写在
# ~/.config/dsa/env 里，但 LOG_DIR 在前面就定型了（env 到 67 行才 source），
# 于是日志一直往默认目录写 —— 典型的「看着配了其实没生效」。
# shellcheck disable=SC1090
[ -r "$ENV_FILE" ] && . "$ENV_FILE"

REPO_DIR="${DSA_REPO_DIR:-$HOME/projects/dsa-fork}"
VENV_PY="${DSA_VENV_PY:-$HOME/dsa-venv/bin/python}"
STATE_DIR="${DSA_LOCAL_STATE:-$HOME/.local/state/dsa-event-local}"
LOG_DIR="${DSA_LOCAL_LOGS:-$HOME/dsa-data/logs-local}"
STALE_MIN="${DSA_STALE_MIN:-95}"
PULL="${DSA_GIT_PULL:-1}"
ALERT_CONF="${ALERT_CONF:-$HOME/.config/ntfy-alert/conf}"
ALERTLIB="${ALERTLIB:-$HOME/.local/lib/ntfy-alert/alertlib.sh}"
SEQ="dsa-event-local"

mkdir -p "$STATE_DIR" "$LOG_DIR"
RUN_LOG="$LOG_DIR/$(date +%Y%m%d-%H%M%S).log"
log() { printf '%s %s\n' "$(date '+%F %T')" "$*" >>"$STATE_DIR/dispatch.log"; }

alert() {  # alert <SEV> <subject> <body>；投递成功返回 0
  local sev="$1" subject="$2" body="$3"
  if [ ! -r "$ALERT_CONF" ] || [ ! -r "$ALERTLIB" ]; then
    log "报警不可用（缺 $ALERT_CONF 或 ${ALERTLIB}）：[$sev] $subject"; return 1
  fi
  # shellcheck disable=SC1090
  . "$ALERT_CONF"; export NTFY_ALERT_HOST NTFY_URL_MACMINI
  # shellcheck disable=SC1090
  . "$ALERTLIB"
  ntfy_alert "$sev" dsa-event "$subject" "$body" "$SEQ"
}
was_alerted() { [ -f "$STATE_DIR/alerted" ]; }
set_alerted() { printf '1\n' >"$STATE_DIR/alerted"; }
clear_alerted() { rm -f "$STATE_DIR/alerted"; }
alert_or_log() {  # 报警失败不置位：429 时若照样置位，看门狗会永久闭嘴
  if alert "$1" "$2" "$3"; then set_alerted; else log "报警投递失败 → 不标已报警，下轮重试"; fi
}

# ---------- 前置检查：缺什么就明说，别静默退出 ----------
missing=()
[ -r "$ENV_FILE" ] || missing+=("缺少 $ENV_FILE")
[ -x "$VENV_PY" ] || missing+=("venv python 不可执行: $VENV_PY")
[ -d "$REPO_DIR/.git" ] || missing+=("仓库不存在: $REPO_DIR")
if [ ${#missing[@]} -gt 0 ]; then
  log "前置检查失败：${missing[*]}"
  alert_or_log P1 "DSA 本地事件轮无法启动" "${missing[*]}"
  exit 1
fi
if [ -z "${FEISHU_WEBHOOK_URL:-}" ]; then
  log "FEISHU_WEBHOOK_URL 未配置 —— 跑也不推，等于白烧 LLM，直接失败"
  alert_or_log P1 "DSA 本地事件轮缺飞书配置" "$ENV_FILE 里没有 FEISHU_WEBHOOK_URL"
  exit 1
fi
if [ -z "${FEISHU_WEBHOOK_SECRET:-}" ]; then
  log "⚠️ FEISHU_WEBHOOK_SECRET 未配置：机器人开了签名校验时推送会 19021 被拒"
fi

cd "$REPO_DIR" || exit 1

# ---------- 代码更新（脏工作区不硬拉，避免把在改的东西弄丢）----------
if [ "$PULL" = "1" ]; then
  if [ -n "$(git status --porcelain 2>/dev/null)" ]; then
    log "工作区有未提交改动 → 跳过 git pull（用当前代码跑）"
  elif ! git pull --ff-only --quiet origin main 2>>"$STATE_DIR/dispatch.log"; then
    log "git pull 失败（离线/冲突）→ 用当前代码继续跑，不报警"
  fi
fi

# ---------- 跑 ----------
# 与 workflow 的 event 分支一致：--event-screen --event-probe --no-market-review --force-run
# force_run：7×24 含周末与节假日；重复事件由 ~/.dsa-event-state.json 指纹去重挡住。
# macOS 不自带 timeout（brew 有 timeout/gtimeout）；都没有就直接跑（宁可没有硬超时，
# 也不要因为命令不存在而整轮没跑——那正是"看着配了其实没生效"）。
# 命令只写一次（数组），两个分支共用：上一版我在 if 分支里漏掉了参数与重定向，
# 结果"冒烟测试"实际跑成了完整轮（main.py 无参）——这类分叉必须靠"只写一份"消除。
CMD=("$VENV_PY" main.py --event-screen --event-probe --no-market-review --force-run)
TIMEOUT_BIN="$(command -v timeout || command -v gtimeout || true)"
RUN_TIMEOUT="${DSA_RUN_TIMEOUT:-3600}"
if [ -n "$TIMEOUT_BIN" ]; then
  "$TIMEOUT_BIN" "$RUN_TIMEOUT" "${CMD[@]}" >>"$RUN_LOG" 2>&1
else
  log "无 timeout 命令 → 不加硬超时直接跑"
  "${CMD[@]}" >>"$RUN_LOG" 2>&1
fi
rc=$?
log "本轮 rc=$rc 日志=$RUN_LOG"

# 本轮有没有真的推送？（只在"有新事件"时才会出现这行——没有就是正常静默）
pushed=0
grep -q "事件卡片已单独推送" "$RUN_LOG" 2>/dev/null && pushed=1
if [ "$pushed" = "1" ]; then log "已推送事件卡片"; fi

# ── 观察队列看门狗（判定逻辑在 scripts/event_quiet_watch.py，全部有单测）──
QW="$REPO_DIR/scripts/event_quiet_watch.py"
if [ -f "$QW" ]; then
  # 08 点轮：昨日被挡摘要（一天最多一条——本脚本每轮跑，按小时闸住）
  if [ "$(date +%H)" = "08" ] && [ ! -f "$STATE_DIR/digest-$(date +%F).done" ]; then
    DIGEST="$("$VENV_PY" "$QW" digest 2>/dev/null || true)"
    if [ -n "$DIGEST" ]; then alert_or_log P2 "DSA 观察队列日报" "$DIGEST" && touch "$STATE_DIR/digest-$(date +%F).done"; fi
  fi
  # 近24h 全拦（拦≥8 且放 0）→ 门/rubric 坏了，给回退路
  PUSHED24="$({ grep -h "门控=放行" "$LOG_DIR"/*.log 2>/dev/null || true; } | awk -v d="$(date -v-24H +%F 2>/dev/null || date -d '24 hours ago' +%F)" 'index($0,d)' | wc -l | tr -d ' ')"
  AB="$("$VENV_PY" "$QW" allblock 2>/dev/null || true)"
  if [ -n "$AB" ] && [ "$PUSHED24" = "0" ]; then
    if [ "$(cat "$STATE_DIR/allblock.seq" 2>/dev/null)" != "$(date +%F-%H)" ]; then
      alert_or_log P1 "DSA 事件门 24h 全拦" "$AB" && echo "$(date +%F-%H)" > "$STATE_DIR/allblock.seq"
    fi
  fi
fi
# 飞书签名失败是很典型的静默故障，单独抓出来
if grep -q "19021\|sign match fail" "$RUN_LOG" 2>/dev/null; then
  log "⚠️ 飞书签名失败(19021)：FEISHU_WEBHOOK_SECRET 不对或缺少"
  alert_or_log P1 "DSA 事件卡片推送被飞书拒绝" "19021 sign match fail —— 检查 $ENV_FILE 里的 FEISHU_WEBHOOK_SECRET"
fi

# ---------- 成功/失败状态机 ----------
if [ $rc -eq 0 ]; then
  printf '%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$STATE_DIR/last_ok"
  if was_alerted; then
    if alert OK "DSA 本地事件轮恢复" "本轮成功（日志 ${RUN_LOG}）"; then
      clear_alerted; log "恢复，已推 OK"
    else
      log "恢复通知投递失败，保留 alerted"
    fi
  fi
else
  # 124 = timeout 命令的超时码
  [ "$rc" = "124" ] && log "本轮超时被杀（> ${RUN_TIMEOUT}s）"
  alert_or_log P1 "DSA 本地事件轮失败 rc=$rc" "日志 ${RUN_LOG}；$(tail -3 "$RUN_LOG" 2>/dev/null | tr '\n' ' ' | cut -c1-200)"
fi

# ---------- 看门狗：距上一次成功是否超窗 ----------
last_ok_file="$STATE_DIR/last_ok"
if [ -r "$last_ok_file" ]; then
  age_min=$(/usr/bin/python3 -c "
import datetime as dt, pathlib, sys
t = dt.datetime.strptime(pathlib.Path('$last_ok_file').read_text().strip(), '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc)
print(round((dt.datetime.now(dt.timezone.utc) - t).total_seconds()/60, 1))
" 2>/dev/null)
  if [ -n "${age_min:-}" ] && /usr/bin/python3 -c "import sys; sys.exit(0 if float('$age_min') > $STALE_MIN else 1)"; then
    if ! was_alerted; then
      alert_or_log P1 "DSA 本地事件轮 ${age_min} 分钟没成功过" "阈值 ${STALE_MIN} 分钟；查 $STATE_DIR/dispatch.log"
    fi
  fi
else
  if ! was_alerted; then
    alert_or_log P1 "DSA 本地事件轮还没有成功记录" "首次运行失败或从未成功；查 $RUN_LOG"
  fi
fi
exit $rc
