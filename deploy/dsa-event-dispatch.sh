#!/bin/bash
# 外部定时器 + 看门狗：把 DSA 事件模式按小时跑起来。
#
# 为什么需要它（2026-12-23 实测，不是推测）：
#   本仓是 fork（isFork=true）。GitHub 官方口径：「When a public repository is forked,
#   scheduled workflows are disabled by default」。实测证据：
#     gh run list -R pop4ever/daily_stock_analysis --event schedule --limit 100 → 0 条
#     上游 ZhuLinsen/daily_stock_analysis 同名 workflow 同一天有 schedule 运行
#     本仓 workflow state=active、Actions enabled=true —— **active 只代表没被手动禁用，
#     不代表调度器给它排了班**，所以 `gh workflow enable` 不是解法。
#   结论：定时必须由外部发起。cron 留在 YAML 里不删（意图是真的，假的是 GitHub 对 fork
#   的行为；删了会把「fork 转正/上游同步后自动恢复」这条路也一起删掉）。
#
# 每轮两件事：
#   1) 发起一轮 event 模式（有 run 在跑就跳过，别把 concurrency 队列堆起来）
#   2) 看门狗：超过 STALE_MIN 没有任何新 run → P1（按 sequence 去重，恢复推 OK）
#      判据是「有没有新 run」，不是「cron 文件在不在」——后者正是这次骗了我的东西。
#      「查不到」不等于「没在跑」：连续 2 轮查不到才报警（网络抖动不误报，但绝不静默）。
#
# 安装：同目录 com.homelab.dsa-event-dispatch.plist（launchd 每小时的第 7 分钟；
# 用非整点是 GitHub 官方建议——整点是 schedule 排队高峰，可能延迟甚至丢）。
set -uo pipefail

# launchd 的 PATH 很窄，gh 在 brew 下
export PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

REPO="${DSA_REPO:-pop4ever/daily_stock_analysis}"
WORKFLOW="${DSA_WORKFLOW:-00-daily-analysis.yml}"
# 7×24 含周末/节假日，所以默认 force_run=true 跳过交易日检查；
# 同一事件由 runner 上的指纹去重（~/.dsa-event-state.json，TTL 7 天）挡住重复推送。
FORCE_RUN="${DSA_FORCE_RUN:-true}"
MODE="${DSA_EVENT_MODE:-event}"
export STALE_MIN="${DSA_STALE_MIN:-95}"
STATE_DIR="${DSA_DISPATCH_STATE:-$HOME/.local/state/dsa-event-dispatch}"
LOG="$STATE_DIR/dispatch.log"
ALERT_CONF="${ALERT_CONF:-$HOME/.config/ntfy-alert/conf}"
ALERTLIB="${ALERTLIB:-$HOME/.local/lib/ntfy-alert/alertlib.sh}"
SEQ="dsa-event-dispatch"

mkdir -p "$STATE_DIR"
log() { printf '%s %s\n' "$(date '+%F %T')" "$*" >>"$LOG"; }

alert() {  # alert <SEV> <subject> <body>
  local sev="$1" subject="$2" body="$3"
  if [ ! -r "$ALERT_CONF" ] || [ ! -r "$ALERTLIB" ]; then
    log "报警不可用（缺 $ALERT_CONF 或 $ALERTLIB），本轮只记日志：[$sev] $subject — $body"
    return 0
  fi
  # shellcheck disable=SC1090
  . "$ALERT_CONF"
  export NTFY_ALERT_HOST NTFY_URL_MACMINI
  # shellcheck disable=SC1090
  . "$ALERTLIB"
  ntfy_alert "$sev" dsa-event "$subject" "$body" "$SEQ"
}

was_alerted() { [ -f "$STATE_DIR/alerted" ]; }
set_alerted() { printf '1\n' >"$STATE_DIR/alerted"; }
clear_alerted() { rm -f "$STATE_DIR/alerted"; }

bump_fail() {  # 连续查询失败计数；返回当前值
  local n=0
  [ -f "$STATE_DIR/fetch_fail" ] && n=$(cat "$STATE_DIR/fetch_fail" 2>/dev/null || echo 0)
  n=$((n + 1)); printf '%s\n' "$n" >"$STATE_DIR/fetch_fail"; printf '%s' "$n"
}
clear_fail() { rm -f "$STATE_DIR/fetch_fail"; }

# ---------- 1) 取最近 run 状态 ----------
runs_json="$(gh run list -R "$REPO" --workflow "$WORKFLOW" --limit 8 \
              --json databaseId,status,conclusion,createdAt,event 2>>"$LOG")"
gh_rc=$?
if [ $gh_rc -ne 0 ] || [ -z "$runs_json" ]; then
  fails=$(bump_fail)
  log "gh run list 失败 rc=$gh_rc（连续第 $fails 次）"
  if [ "$fails" -ge 2 ] && ! was_alerted; then
    if alert P1 "DSA 事件轮：连续 ${fails} 轮查不到运行状态" \
      "gh run list 非零/空。可能是网络、GH 认证失效或仓库被禁；**不可判定不等于没故障**。"; then
      set_alerted
    else
      log "报警投递失败（见 ~/.local/share/ntfy-alert/push.log），**不标已报警**，下轮重试"
    fi
  fi
  exit 0
fi
clear_fail

# python 只做解析，输出 shell 变量（值都用单引号安全化）
# 注意：不能用 `printf | python3 -` + heredoc —— heredoc 会占掉 stdin 当程序源，
# 管道里那份 JSON 就被顶掉了（实测 json.load 读到空）。数据走环境变量。
parsed="$(RUNS_JSON="$runs_json" /usr/bin/python3 - <<'PY'
import datetime as dt
import json
import os

runs = json.loads(os.environ["RUNS_JSON"])
now = dt.datetime.now(dt.timezone.utc)


def age_min(r):
    t = dt.datetime.strptime(r["createdAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    return (now - t).total_seconds() / 60.0


active = [r for r in runs if r["status"] in ("queued", "in_progress")]
desc = ", ".join(f"{r['status']}/{r.get('conclusion') or '-'}" for r in active)[:120]
newest = min((age_min(r) for r in runs), default=None)
stale_min = float(os.environ["STALE_MIN"])
print(f"ACTIVE={'1' if active else '0'}")
print(f"ACTIVE_DESC='{desc.replace(chr(39), '')}'")
if newest is None:
    print("NEWEST_MIN=''")
    print("STALE=0")          # 没有任何 run：走下面的不可判定分支
    print("NO_RUNS=1")
else:
    print(f"NEWEST_MIN={round(newest, 1)}")
    print(f"STALE={'1' if newest > stale_min else '0'}")
    print("NO_RUNS=0")
PY
)"
if [ -z "$parsed" ]; then
  fails=$(bump_fail)
  log "解析 run 列表失败（连续第 $fails 次）"
  exit 0
fi
eval "$parsed"

# ---------- 2) 发起（有在跑的就跳过）----------
if [ "${ACTIVE:-0}" = "1" ]; then
  log "跳过发起：已有 run 在跑（${ACTIVE_DESC:-unknown}）"
else
  if gh workflow run "$WORKFLOW" -R "$REPO" -f mode="$MODE" -f force_run="$FORCE_RUN" 2>>"$LOG"; then
    log "已发起 $WORKFLOW mode=$MODE force_run=$FORCE_RUN"
  else
    log "发起失败（gh workflow run 非零）——不重复报警，看门狗会因『无新 run』兜住"
  fi
fi

# ---------- 3) 看门狗 ----------
if [ "${NO_RUNS:-0}" = "1" ]; then
  if ! was_alerted; then
    if alert P1 "DSA 事件轮没有任何运行记录" \
      "仓库 $REPO 的 $WORKFLOW 查不到 run；定时链路可能是断的。"; then
      set_alerted
    else
      log "报警投递失败，不标已报警（429/配额时最常见）"
    fi
  fi
elif [ "${STALE:-0}" = "1" ]; then
  if was_alerted; then
    log "仍然超窗（最近 run ${NEWEST_MIN} 分钟前 > ${STALE_MIN}）——已报过，不刷屏"
  else
    if alert P1 "DSA 事件轮 ${NEWEST_MIN} 分钟没有新 run" \
      "阈值 ${STALE_MIN} 分钟；runner 离线 / gh 认证失效 / workflow 被禁都会长这样。"; then
      set_alerted
    else
      log "报警投递失败 → 不标已报警：429 时若照样置位，看门狗就永久闭嘴了"
    fi
  fi
else
  if was_alerted; then
    if alert OK "DSA 事件轮恢复" "最近 run ${NEWEST_MIN} 分钟前，回到阈值 ${STALE_MIN} 分钟内。"; then
      clear_alerted
      log "恢复，已推 OK 并清报警状态"
    else
      log "恢复通知投递失败，保留 alerted，下轮重推 OK"
    fi
  else
    log "正常：最近 run ${NEWEST_MIN} 分钟前"
  fi
fi
