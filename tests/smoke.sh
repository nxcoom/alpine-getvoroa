#!/bin/sh
# ============================================================================
#  smoke.sh — alpine-getvoroa 镜像冒烟测试（容器内执行）
#  用法: docker exec <容器> sh /tests/smoke.sh
#  环境变量:
#    TEST_PANEL_PORT   面板端口（默认 3000）
#    TEST_SSH_PORT     sshd 端口（默认 2222）
#    TEST_PANEL_PW     面板密码（默认读 /root/.panel/panel-password）
# ============================================================================
set -u
PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); printf '[PASS] %s\n' "$*"; }
bad()  { FAIL=$((FAIL+1)); printf '[FAIL] %s\n' "$*"; }
check() { # check <描述> <命令...>
  desc="$1"; shift
  if "$@" >/dev/null 2>&1; then ok "$desc"; else bad "$desc"; fi
}

PORT="${TEST_PANEL_PORT:-3000}"
SSHP="${TEST_SSH_PORT:-2222}"
PW="${TEST_PANEL_PW:-$(cat /root/.panel/panel-password 2>/dev/null || true)}"
B64=$(printf ':%s' "$PW" | base64)
HDR="Authorization: Basic $B64"

get() { wget -q -O - --header="$HDR" "http://127.0.0.1:$PORT$1"; }

echo "== 1. OpenRC 服务 =="
for s in net-container panel sshd; do
  check "OpenRC 服务 $s 运行中" rc-service "$s" status
done
check "OpenRC 是当前服务管理器" sh -c 'rc-status default | grep -q panel'

echo "== 2. 面板 =="
check "健康检查 /health 返回 200" sh -c "wget -q -O /dev/null http://127.0.0.1:$PORT/health"
check "面板首页需要鉴权（401）" sh -c "! wget -q -O /dev/null http://127.0.0.1:$PORT/ 2>/dev/null"
check "带密码访问首页 200" sh -c "wget -q -O /dev/null --header='$HDR' http://127.0.0.1:$PORT/"
check "/api/status 返回 ssh+tunnel+apps" sh -c "wget -q -O - --header='$HDR' http://127.0.0.1:$PORT/api/status | grep -q '\"ssh\"'"
check "文件管理列出根目录" sh -c "wget -q -O - --header='$HDR' 'http://127.0.0.1:$PORT/api/files?path=/' | grep -q '\"entries\"'"
check "端口发现能看到面板端口" sh -c "wget -q -O - --header='$HDR' http://127.0.0.1:$PORT/api/ports | grep -qE '\"port\": ?$PORT'"
check "应用保活接口可用" sh -c "wget -q -O - --header='$HDR' http://127.0.0.1:$PORT/api/apps | grep -q '\"apps\"'"

echo "== 3. 终端 =="
check "签发终端门票" sh -c "wget -q -O - --header='$HDR' --post-data='' http://127.0.0.1:$PORT/api/term | grep -q '\"ticket\"'"

echo "== 4. SSH =="
check "sshd 监听 $SSHP" sh -c "ss -lnt 2>/dev/null | grep -q ':$SSHP ' || netstat -lnt 2>/dev/null | grep -q ':$SSHP '"
check "authorized_keys 已写入" sh -c '[ -s /root/.ssh/authorized_keys ]'
check "sshd_config 含 Port $SSHP" sh -c "grep -q '^Port $SSHP' /etc/ssh/sshd_config"

echo "== 5. 集成脚本 =="
check "guan version" sh -c 'guan version | grep -q guan'
check "tunc version" sh -c 'tunc version | grep -q "tunc v"'
check "sshx --help" sh -c 'sshx --help >/dev/null'
check "acc version" sh -c 'acc version | grep -q acc'
check "cloudflared 二进制存在" sh -c '[ -x /usr/local/lib/tunc/tunc ] && /usr/local/lib/tunc/tunc --version >/dev/null'
check "tunc config 可校验" sh -c 'tunc config check'

echo "== 6. 隧道（仅当提供了 Token）=="
if [ -s /etc/tunc/token ]; then
  check "tunc 服务运行中" rc-service tunc status
else
  echo "[SKIP] 未提供 Tunnel Token，tunc 未启用"
fi

echo ""
echo "==== 结果: PASS=$PASS FAIL=$FAIL ===="
[ "$FAIL" = "0" ]
