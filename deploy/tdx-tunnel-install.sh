#!/bin/bash
# 安装/更新通达信 TQ Local 的单点 ssh 隧道（launchd com.homelab.tdx-tunnel）。
# 幂等。跑法：bash deploy/tdx-tunnel-install.sh
#
# 为什么要有这个脚本：隧道原先由三个消费端「谁用谁起」，互相拆线 + 僵尸占端口
# 已实测打死过次日的板块同步（详见 src/event/tdx_client.py 顶部与
# docs/event-driven-plan.md「已知风险」一节）。
set -u
LABEL=com.homelab.tdx-tunnel
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PLIST_SRC="$REPO/deploy/tdx-tunnel.plist"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"
LEGACY_CTLS=("/tmp/tdx_concept_tunnel_ctl" "/tmp/event_tdx_ctl")

echo "== 1) 停掉旧实例（没装过就跳过）=="
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null && echo "已 bootout" || echo "无旧实例"

echo "== 2) 优雅关掉遗留 master（消费端自己起的那些）=="
for ctl in "${LEGACY_CTLS[@]}"; do
  [ -S "$ctl" ] || continue
  echo "  关 $ctl"
  ssh -S "$ctl" -O exit win11 2>/dev/null || true
  rm -f "$ctl"
done

echo "== 3) 清掉还占着 18709 的散 ssh（此刻 launchd 实例已停，剩下的都是野进程）=="
STRAYS=$(lsof -ti tcp:18709 2>/dev/null || true)
if [ -n "$STRAYS" ]; then
  for pid in $STRAYS; do
    echo "  kill $pid: $(ps -o command= -p "$pid" 2>/dev/null | cut -c1-90)"
    kill "$pid" 2>/dev/null || true
  done
  sleep 1
else
  echo "  无占用"
fi

echo "== 4) 安装 plist 并加载 =="
[ -f "$PLIST_SRC" ] || { echo "❌ 找不到 $PLIST_SRC"; exit 1; }
plutil -lint "$PLIST_SRC" >/dev/null || { echo "❌ plist 语法不过"; exit 1; }
mkdir -p "$HOME/Library/LaunchAgents"
cp "$PLIST_SRC" "$PLIST_DST"
launchctl bootstrap "gui/$(id -u)" "$PLIST_DST" 2>/dev/null || true
launchctl kickstart -k "gui/$(id -u)/$LABEL" 2>/dev/null || true

echo "== 5) 验收（launchd 状态 + 真发一次 RPC）=="
sleep 3
launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null \
  | grep -E "state =|pid =|last exit" | sed 's/^/  /' || echo "  ❌ launchd 里看不到服务"
python3 - "$REPO" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location(
    "tdx_client", sys.argv[1] + "/src/event/tdx_client.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
if m.ok(timeout=6):
    print("  ✓ TQ Local 经隧道应答（%s）" % m.URL)
else:
    print("  ⚠️ 隧道起了但 TQ 不应答：%s" % m.hint())
    print("     （最常见：win11 上的通达信客户端 TdxW.exe 没登录；这与隧道无关）")
    sys.exit(2)
PY
rc=$?
echo "== 完成（RPC 验收 rc=${rc}）=="
echo "日志：${HOME}/Library/Logs/${LABEL}.log"
echo "停用：launchctl bootout gui/\$(id -u)/$LABEL"
exit $rc
