#!/bin/sh
# ============================================================================
#  entrypoint.sh — alpine-getvoroa 容器入口
#
#  职责（幂等，每次开机跑一遍）：
#    1) 目录 / OpenRC 运行状态准备
#    2) SSH：主机密钥、sshd_config（端口/公钥/密码）、authorized_keys
#    3) Tunnel：把平台注入的 Token 写到 /etc/tunc/token，按需启停 tunc 服务
#    4) 按开关启用 sshd / panel / tunc（rc-update）
#    5) openrc default 拉起全部受监督服务（supervise-daemon）
#    6) SHOW_LOG=true 时把 panel / sshd / tunc 日志接到容器 stdout
#    7) 转发 SIGTERM/SIGINT 给 OpenRC 做干净退出
#
#  平台环境变量（全部可选）：
#    PORT / SSH_ENABLED / SSH_PORT / SSH_LISTEN_ADDR / SSH_PUBLIC_KEY / SSH_PASSWORD
#    TUNNEL_TOKEN | CLOUDFLARED_TOKEN | CF_TOKEN | CLFL_TOKEN
#    TUNC_ENABLED / SHOW_LOG / PANEL_PASSWORD / PANEL_HOME / FM_ROOT
#    ENABLE_TERMINAL / ENABLE_FILES / ENABLE_WEB / ENABLE_SSH / ENABLE_TUNNEL
# ============================================================================
set -u

DEFAULT_SSH_PUBLIC_KEY='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBbOngF8zJjVVvAlDWjZnGE83jXrt3aDviPCqIIE5Ju6'

GREEN='\033[0;32m'; YELLOW='\033[0;33m'; RED='\033[0;31m'; NC='\033[0m'
log()  { printf '%b[alpine-getvoroa]%b %s\n' "$GREEN" "$NC" "$*"; }
warn() { printf '%b[alpine-getvoroa]%b %s\n' "$YELLOW" "$NC" "$*"; }
err()  { printf '%b[alpine-getvoroa]%b %s\n' "$RED" "$NC" "$*"; }

to_bool() {
  case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|y|on) echo true ;;
    *) echo false ;;
  esac
}

SSH_ENABLED="${SSH_ENABLED:-true}"
SHOW_LOG="${SHOW_LOG:-true}"
TUNC_ENABLED="${TUNC_ENABLED:-true}"
SSH_PORT="${SSH_PORT:-2222}"
SSH_LISTEN_ADDR="${SSH_LISTEN_ADDR:-127.0.0.1}"
SSH_PUBLIC_KEY="${SSH_PUBLIC_KEY:-$DEFAULT_SSH_PUBLIC_KEY}"
SSH_PASSWORD="${SSH_PASSWORD:-}"
PANEL_HOME="${PANEL_HOME:-/root}"
FM_ROOT="${FM_ROOT:-/}"
PORT="${PORT:-3000}"
export PORT PANEL_HOME FM_ROOT

case "$SSH_PORT" in ''|*[!0-9]*) warn "SSH_PORT 非法 ($SSH_PORT)，回退 2222"; SSH_PORT=2222 ;; esac

# ---------- 1. 运行目录 ----------
mkdir -p /run/openrc /run/sshd /var/log /root/.ssh /etc/tunc /etc/conf.d /home/container 2>/dev/null || true
chmod 755 /run/sshd 2>/dev/null || true
chmod 700 /root/.ssh 2>/dev/null || true
echo default > /run/openrc/softlevel

# ---------- 2. SSH ----------
if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
  log "生成 SSH 主机密钥"
  ssh-keygen -A >/dev/null 2>&1 || true
fi

# 公钥：逗号 / 换行 / 空白分隔都认
: > /root/.ssh/authorized_keys
if [ -n "$SSH_PUBLIC_KEY" ]; then
  printf '%s\n' "$SSH_PUBLIC_KEY" | tr ',' '\n' | while IFS= read -r k; do
    k=$(printf '%s' "$k" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
    [ -n "$k" ] && printf '%s\n' "$k" >> /root/.ssh/authorized_keys
  done
fi
chmod 600 /root/.ssh/authorized_keys 2>/dev/null || true
log "authorized_keys: $(grep -c . /root/.ssh/authorized_keys 2>/dev/null || echo 0) 个公钥"

PASSWORD_AUTH="no"
if [ -n "$SSH_PASSWORD" ]; then
  if printf 'root:%s\n' "$SSH_PASSWORD" | chpasswd 2>/dev/null; then
    PASSWORD_AUTH="yes"
    log "SSH 密码登录已启用（SSH_PASSWORD）"
  else
    warn "设置 SSH_PASSWORD 失败（chpasswd）"
  fi
fi

{
  echo "# 由 entrypoint.sh 生成（终端里运行 sshx 可交互修改）"
  echo "Port $SSH_PORT"
  echo "ListenAddress $SSH_LISTEN_ADDR"
  echo "PermitRootLogin yes"
  echo "PubkeyAuthentication yes"
  echo "PasswordAuthentication $PASSWORD_AUTH"
  echo "KbdInteractiveAuthentication no"
  echo "UseDNS no"
  echo "AllowTcpForwarding yes"
  echo "X11Forwarding no"
  echo "ClientAliveInterval 30"
  echo "ClientAliveCountMax 6"
  echo "PidFile /run/sshd.pid"
  echo "Subsystem sftp internal-sftp"
  echo "AcceptEnv LANG LC_*"
  echo "PrintMotd no"
} > /etc/ssh/sshd_config
chmod 600 /etc/ssh/sshd_config
log "sshd: $SSH_LISTEN_ADDR:$SSH_PORT 密码登录=$PASSWORD_AUTH"

# ---------- 3. Cloudflare Tunnel Token ----------
TOKEN=""
TOKEN_SRC=""
for v in TUNNEL_TOKEN CLOUDFLARED_TOKEN CF_TOKEN CLFL_TOKEN; do
  eval "val=\${$v:-}"
  if [ -n "$val" ]; then TOKEN="$val"; TOKEN_SRC="$v"; break; fi
done
if [ -n "$TOKEN" ]; then
  printf '%s' "$TOKEN" > /etc/tunc/token
  chmod 600 /etc/tunc/token
  log "Tunnel Token 已写入 /etc/tunc/token（来源 $TOKEN_SRC）"
elif [ -s /etc/tunc/token ]; then
  log "沿用已有 /etc/tunc/token"
else
  warn "未提供 Tunnel Token（TUNNEL_TOKEN/CLOUDFLARED_TOKEN/CF_TOKEN）— tunc 不启动"
fi

# ---------- 4. 服务开关 ----------
if [ "$(to_bool "$SSH_ENABLED")" = "true" ]; then
  rc-update add sshd default >/dev/null 2>&1 || true
else
  rc-update del sshd default >/dev/null 2>&1 || true
  log "SSH_ENABLED=false：sshd 不随开机启动"
fi
rc-update add net-container default >/dev/null 2>&1 || true
rc-update add panel default >/dev/null 2>&1 || true

if [ "$(to_bool "$TUNC_ENABLED")" = "true" ] && [ -s /etc/tunc/token ]; then
  rc-update add tunc default >/dev/null 2>&1 || true
else
  rc-update del tunc default >/dev/null 2>&1 || true
  if [ "$(to_bool "$TUNC_ENABLED")" = "true" ]; then
    warn "没有 Token，tunc 暂不启用（之后可用 tunc token 设置并 rc-update add tunc default）"
  fi
fi

# ---------- 4.5 把平台环境变量传给 panel 服务（OpenRC 不透传调用方环境，经 /etc/conf.d 注入）----------
shq() {
  # 单引号安全转义，给 /etc/conf.d/panel 用
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\''/g")"
}
{
  echo "# 由 entrypoint.sh 生成：平台环境变量注入 panel 服务"
  for k in PORT PANEL_HOME FM_ROOT PANEL_PASSWORD SSH_PUBLIC_KEY SSH_PORT \
           CLOUDFLARED_TOKEN TUNNEL_TOKEN CF_TOKEN CLFL_TOKEN \
           ENABLE_WEB ENABLE_SSH ENABLE_TUNNEL ENABLE_TERMINAL ENABLE_FILES \
           ENABLE_PORT_AUTODETECT WEB_PORT WEB_ASSETS_BASE TZ; do
    eval "v=\${$k:-}"
    [ -n "$v" ] && printf 'export %s=%s\n' "$k" "$(shq "$v")"
  done
  echo "export PYTHONUNBUFFERED=1"
} > /etc/conf.d/panel
chmod 600 /etc/conf.d/panel

# ---------- 5. 启动 OpenRC 服务 ----------
log "启动 OpenRC 服务: $(rc-update show default 2>/dev/null | awk '{print $1}' | tr '\n' ' ')"
openrc default 2>&1 | sed 's/^/[openrc] /' || true

# 等面板端口起来（最多 15 秒），把就绪信息打到日志
i=0
while [ $i -lt 30 ]; do
  if wget -q -O /dev/null "http://127.0.0.1:${PORT}/health" 2>/dev/null; then
    break
  fi
  i=$((i + 1)); sleep 0.5
done
if [ -f /root/.panel/panel-password ]; then
  log "面板已就绪: http://0.0.0.0:${PORT}  登录密码: $(cat /root/.panel/panel-password)"
else
  log "面板已就绪: http://0.0.0.0:${PORT}"
fi

# ---------- 6. 日志转发到容器 stdout ----------
if [ "$(to_bool "$SHOW_LOG")" = "true" ]; then
  touch /var/log/panel.log /var/log/sshd.log /var/log/tunc.log 2>/dev/null || true
  tail -n 0 -F /var/log/panel.log /var/log/sshd.log /var/log/tunc.log 2>/dev/null &
fi

# ---------- 7. 信号处理 ----------
cleanup() {
  log "收到停止信号，正在停止服务..."
  for s in panel tunc sshd; do
    rc-service "$s" stop >/dev/null 2>&1 || true
  done
  exit 0
}
trap cleanup TERM INT

log "容器就绪（PID $$）"
while :; do
  sleep 3600 &
  wait $! 2>/dev/null || true
done
