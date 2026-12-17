#!/bin/sh
# ============================================================
#  tunc v2.1.0 — Cloudflare Tunnel 一键安装 + 管理
#  二进制: 官方 cloudflared
#  进程名: tunc
#  服务后端: systemd / OpenRC / supervisord / 手动
#  下载源: https://github.com/cloudflare/cloudflared/releases/latest/download
#
#  用法:
#    sh tunc.sh                      交互式安装 (自动下载+注册自启)
#    sh tunc.sh --token <TOKEN>      免交互安装
#    sh tunc.sh --no-start           安装但暂不启动
#    sh tunc.sh --init <后端>        指定服务后端
#                                    systemd | openrc | supervisord | none
#    sh tunc.sh --quick <URL>        装好即以快速隧道模式运行
#    sh tunc.sh --uninstall          卸载
#    sh tunc.sh --base <URL>         自定义下载前缀
#
#  安装完成后: tunc  (进入交互式管理菜单)
# ============================================================
set -u

SCRIPT_VER="2.1.0"
BASE_URL="${TUNC_DOWNLOAD_BASE:-https://github.com/cloudflare/cloudflared/releases/latest/download}"
R="${TUNC_INSTALL_ROOT:-}"             # 测试用根前缀(真实安装留空)
LIB_DIR="$R/usr/local/lib/tunc"
BIN_LINK="$R/usr/local/bin/tunc"
ETC="$R/etc/tunc"
TOKEN_FILE="$ETC/token"
UNIT_FILE="$R/etc/systemd/system/tunc.service"
RC_FILE="$R/etc/init.d/tunc"
LOG_FILE="$R/var/log/tunc.log"
VERSION_FILE="$LIB_DIR/VERSION"
SVC="tunc"

ESC=$(printf '\033')
if [ -t 1 ]; then
  RED="${ESC}[31m"; GRN="${ESC}[32m"; YLW="${ESC}[33m"; NC="${ESC}[0m"
else
  RED=""; GRN=""; YLW=""; NC=""
fi
ok()   { printf '%s[ OK ]%s %s\n' "$GRN" "$NC" "$*"; }
warn() { printf '%s[ !! ]%s %s\n' "$YLW" "$NC" "$*"; }
die()  { printf '%s[FAIL]%s %s\n' "$RED" "$NC" "$*"; exit 1; }

usage() {
  cat <<USAGE
tunc 安装脚本 v$SCRIPT_VER

用法: sh $0 [选项]
  --token <TOKEN>   安装时直接写入 Tunnel Token (免交互)
  --no-start        安装但暂不启动服务
  --init <后端>     服务后端: systemd | openrc | supervisord | none
  --quick <URL>     装好即以快速隧道模式运行 (如 http://localhost:8080)
  --base <URL>      二进制下载地址前缀 (默认 $BASE_URL)
  --uninstall       卸载 tunc
示例:
  sh $0
  sh $0 --token eyJhbGciOi...
  sh $0 --init supervisord --token eyJ...
USAGE
}

TOKEN=""
NO_START=0
DO_UNINSTALL=0
WANT_INIT=""
QUICK_URL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --token)
      [ $# -ge 2 ] || die "--token 需要一个参数"
      TOKEN="$2"; shift; shift ;;
    --token=*)
      TOKEN="${1#--token=}"; shift ;;
    --no-start)
      NO_START=1; shift ;;
    --uninstall)
      DO_UNINSTALL=1; shift ;;
    --init)
      [ $# -ge 2 ] || die "--init 需要一个参数"
      WANT_INIT="$2"; shift; shift ;;
    --init=*)
      WANT_INIT="${1#--init=}"; shift ;;
    --quick)
      [ $# -ge 2 ] || die "--quick 需要一个参数"
      QUICK_URL="$2"; shift; shift ;;
    --quick=*)
      QUICK_URL="${1#--quick=}"; shift ;;
    --base)
      [ $# -ge 2 ] || die "--base 需要一个参数"
      BASE_URL="$2"; shift; shift ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      die "未知参数: $1 (查看帮助: sh $0 --help)" ;;
  esac
done

# ---------- 检测 ----------
arch_detect() {
  m=$(uname -m)
  case "$m" in
    x86_64|amd64)  echo "amd64" ;;
    aarch64|arm64) echo "arm64" ;;
    armv7*|armv8*) echo "armv7" ;;
    armv6*)        echo "armv6" ;;
    *)             die "不支持的架构: $m" ;;
  esac
}

cf_arch_map() { # $1=内部架构名 -> 二进制发布架构名
  case "$1" in
    amd64) echo "amd64" ;;
    arm64) echo "arm64" ;;
    armv7) echo "arm" ;;
    armv6) echo "arm" ;;
    *)     die "不支持的架构: $1" ;;
  esac
}

init_detect() {
  if [ -n "$R" ]; then
    INIT_MODE="${TUNC_INIT:-none}"
  elif [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
    INIT_MODE=systemd
  elif command -v rc-service >/dev/null 2>&1 && command -v openrc-run >/dev/null 2>&1; then
    INIT_MODE=openrc
  elif command -v supervisorctl >/dev/null 2>&1 && \
       { [ -f /etc/supervisor/supervisord.conf ] || [ -f /etc/supervisord.conf ]; }; then
    INIT_MODE=supervisord
  else
    INIT_MODE=none
  fi
}

fetch() { # $1=url $2=out
  if command -v curl >/dev/null 2>&1; then
    curl -fSL --retry 3 --retry-delay 2 --connect-timeout 15 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    i=0
    while [ $i -lt 3 ]; do
      wget -q -O "$2" "$1" && return 0
      i=$((i + 1)); sleep 2
    done
    return 1
  else
    die "系统缺少 curl / wget, 请先安装 (apk add curl / apt install curl)"
  fi
}

elf_check() {
  magic=$(dd if="$1" bs=1 count=4 2>/dev/null | od -An -tx1 | tr -d ' \n')
  [ "$magic" = "7f454c46" ]
}

# ---------- 管理器(嵌入,独立运行) ----------
write_manager() {
  mkdir -p "$(dirname "$BIN_LINK")"
  cat > "$BIN_LINK" <<'__TUNC_MANAGER_EMBED__'
#!/bin/sh
# ============================================================
#  tunc v2.1.0 — Cloudflare Tunnel 服务管理器(交互式菜单 + 命令行)
#  二进制: 官方 cloudflared
#  后端: systemd / OpenRC / supervisord / 手动
#  由安装脚本自动安装到 /usr/local/bin/tunc
# ============================================================
set -u

MGR_VER="2.1.0"

# ---- 路径(可用环境变量覆盖,便于测试/自定义)----
ROOT="${TUNC_ROOT:-}"
BINARY="${TUNC_BINARY:-$ROOT/usr/local/lib/tunc/tunc}"
ETC_DIR="${TUNC_ETC:-$ROOT/etc/tunc}"
TOKEN_FILE="${TUNC_TOKEN_FILE:-$ETC_DIR/token}"
CFG="${TUNC_CONFIG:-$ETC_DIR/config.yml}"
MODE_FILE="$ETC_DIR/mode"
BACKEND_FILE="$ETC_DIR/backend"
QUICK_TARGET_FILE="$ETC_DIR/quick-target"
QUICK_URL_FILE="$ETC_DIR/quick-url"
CRED_DIR="$ETC_DIR/credentials"
LOG_FILE="${TUNC_LOG_FILE:-$ROOT/var/log/tunc.log}"
VERSION_FILE="${TUNC_VERSION_FILE:-$ROOT/usr/local/lib/tunc/VERSION}"
PID_FILE="${TUNC_PID_FILE:-$ROOT/run/tunc.pid}"
UNIT_FILE="$ROOT/etc/systemd/system/tunc.service"
RC_FILE="$ROOT/etc/init.d/tunc"
BASE_URL="${TUNC_DOWNLOAD_BASE:-https://github.com/cloudflare/cloudflared/releases/latest/download}"
SVC="tunc"
INIT="${TUNC_INIT:-}"

# ---- 颜色(非 tty 自动关闭)----
ESC=$(printf '\033')
if [ -t 1 ]; then
  R="${ESC}[31m"; G="${ESC}[32m"; Y="${ESC}[33m"; B="${ESC}[36m"; DIM="${ESC}[2m"; N="${ESC}[0m"
else
  R=""; G=""; Y=""; B=""; DIM=""; N=""
fi

ok()   { printf '%s[ OK ]%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s[ !! ]%s %s\n' "$Y" "$N" "$*"; }
die()  { printf '%s[FAIL]%s %s\n' "$R" "$N" "$*"; exit 1; }
hr()   { printf '%s\n' "----------------------------------------------------------------"; }

need_root() {
  [ -n "$ROOT" ] && return 0
  [ "$(id -u)" = "0" ] || die "此操作需要 root 权限 (sudo tunc ${1:-})"
}

# ---- supervisord 探测 ----
sup_main_conf() {
  for c in "${TUNC_SUPERVISOR_CONF:-}" \
           "$ROOT/etc/supervisor/supervisord.conf" \
           "$ROOT/etc/supervisord.conf" \
           "$ROOT/etc/supervisor/conf.d/supervisord.conf"; do
    [ -n "$c" ] && [ -f "$c" ] && { printf '%s\n' "$c"; return 0; }
  done
  return 1
}

sup_glob() { # 主配置里 [include] files 的 glob
  c=$(sup_main_conf) || return 1
  awk -F'=' '
    /^[[:space:]]*files[[:space:]]*=/ {
      v=$2; sub(/#.*/,"",v); gsub(/^[ \t]+|[ \t]+$/,"",v);
      if (v != "") { print v; exit }
    }' "$c"
}

sup_conf_file() { # tunc 的 program 配置文件路径
  g=$(sup_glob 2>/dev/null) || g=""
  case "$g" in
    *.ini)  printf '%s\n' "$(dirname "$g")/tunc.ini" ;;
    *.conf) printf '%s\n' "$(dirname "$g")/tunc.conf" ;;
    *)      printf '%s\n' "$ROOT/etc/supervisor/conf.d/tunc.conf" ;;
  esac
}

# 确保主配置的 [include] 覆盖了我们要写的目录。
# Debian 的 supervisor 包会把 files= 注释掉, 直接写 conf.d 不会生效。
sup_ensure_include() {
  c=$(sup_main_conf 2>/dev/null) || return 0
  g=$(sup_glob 2>/dev/null) || g=""
  [ -n "$g" ] && return 0
  dir="$ROOT/etc/supervisor/conf.d"
  mkdir -p "$dir"
  if grep -qE '^[[:space:]]*\[include\][[:space:]]*$' "$c" 2>/dev/null; then
    awk -v d="$dir" '
      { print }
      /^[[:space:]]*\[include\][[:space:]]*$/ { print "files = " d "/*.conf" }
    ' "$c" > "$c.tmp.$$" && mv -f "$c.tmp.$$" "$c"
  else
    { echo; echo "[include]"; echo "files = $dir/*.conf"; } >> "$c"
  fi
}

sup_ctl() { # 调 supervisorctl
  c=$(sup_main_conf 2>/dev/null) || c=""
  if [ -n "$c" ]; then supervisorctl -c "$c" "$@"; else supervisorctl "$@"; fi
}

sup_daemon_up() {
  # 注意: supervisorctl status 在有进程 STOPPED 时也返回非零,
  # 不能用来判断守护进程是否存活; 用 pid 子命令
  _p=$(sup_ctl pid 2>/dev/null | tr -d '[:space:]')
  case "$_p" in ''|*[!0-9]*) return 1 ;; esac
  [ "$_p" -gt 0 ]
}

sup_ensure_daemon() {
  sup_daemon_up && return 0
  if [ -n "$ROOT" ]; then
    printf '  [test] supervisord start\n'
    return 0
  fi
  cfg=$(sup_main_conf 2>/dev/null) || cfg=""

  # init 脚本在 crashed 状态下会误报 "already started" 而不真正拉起,
  # 先清掉残留的 pid/socket 再试。
  if [ -n "$cfg" ]; then
    sock=$(awk -F= '/^[[:space:]]*file[[:space:]]*=/{gsub(/[ \t]/,"",$2);print $2;exit}' "$cfg" 2>/dev/null)
    sock="${sock:-/run/supervisord.sock}"
    # 只有 socket 不存在(说明守护进程确实没起来)时才清残留 pid
    if [ ! -S "$sock" ]; then
      rm -f "$sock" /run/supervisord.pid /var/run/supervisord.pid 2>/dev/null
    fi
  fi

  if command -v rc-service >/dev/null 2>&1 && [ -x /etc/init.d/supervisord ]; then
    # crashed 状态下 start 会误报 "already started" 而空转, 先 stop 复位
    case "$(rc-service supervisord status 2>&1)" in
      *crashed*|*stopped*) rc-service supervisord stop >/dev/null 2>&1 ;;
    esac
    rc-service supervisord start >/dev/null 2>&1
  elif command -v systemctl >/dev/null 2>&1 && \
       systemctl list-unit-files 2>/dev/null | grep -q '^supervisor\.service'; then
    systemctl reset-failed supervisor >/dev/null 2>&1
    systemctl start supervisor >/dev/null 2>&1
  fi

  # 给 init 脚本足够时间拉起(Alpine 上 supervise-daemon 是异步的)
  i=0
  while [ $i -lt 10 ]; do
    sup_daemon_up && return 0
    i=$((i + 1)); sleep 1
  done

  # init 启动失败时直接兜底拉起守护进程
  if [ -n "$cfg" ]; then
    supervisord -c "$cfg" >/dev/null 2>&1
    i=0
    while [ $i -lt 10 ]; do
      sup_daemon_up && return 0
      i=$((i + 1)); sleep 1
    done
  fi
  die "supervisord 启动失败, 请检查 ${cfg:-supervisor 配置}"
}

# ---- 架构检测 ----
arch_detect() {
  m=$(uname -m)
  case "$m" in
    x86_64|amd64)  echo "amd64" ;;
    aarch64|arm64) echo "arm64" ;;
    armv7*|armv8*) echo "armv7" ;;
    armv6*)        echo "armv6" ;;
    *)             die "不支持的架构: $m" ;;
  esac
}

cf_arch_map() {
  case "$1" in
    amd64) echo "amd64" ;;
    arm64) echo "arm64" ;;
    armv7) echo "arm" ;;
    armv6) echo "arm" ;;
    *)     die "不支持的架构: $1" ;;
  esac
}

# ---- init 系统检测 ----
init_detect() {
  [ -n "$INIT" ] && return 0
  if [ -s "$BACKEND_FILE" ]; then
    b=$(cat "$BACKEND_FILE" 2>/dev/null)
    case "$b" in
      systemd)
        if [ -n "$ROOT" ] || { [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; }; then
          INIT=systemd; return 0
        fi ;;
      openrc)
        if [ -n "$ROOT" ] || command -v rc-service >/dev/null 2>&1; then
          INIT=openrc; return 0
        fi ;;
      supervisord)
        if sup_main_conf >/dev/null 2>&1; then INIT=supervisord; return 0; fi ;;
      none)
        INIT=none; return 0 ;;
    esac
  fi
  if [ -n "$ROOT" ]; then
    INIT=none
  elif [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
    INIT=systemd
  elif command -v rc-service >/dev/null 2>&1 && command -v openrc-run >/dev/null 2>&1; then
    INIT=openrc
  elif sup_main_conf >/dev/null 2>&1 && command -v supervisorctl >/dev/null 2>&1; then
    INIT=supervisord
  else
    INIT=none
  fi
}

init_name() {
  init_detect
  case "$INIT" in
    systemd)     echo "systemd" ;;
    openrc)      echo "OpenRC" ;;
    supervisord) echo "supervisord" ;;
    *)           echo "手动模式" ;;
  esac
}

# 测试模式下不真正调用 systemd/openrc
run_svc() {
  if [ -n "$ROOT" ] && { [ "$INIT" = "systemd" ] || [ "$INIT" = "openrc" ]; }; then
    printf '  [test] %s\n' "$*"
    return 0
  fi
  "$@"
}

# ============================================================
#  config.yml 读写
#
#  设计: config.yml 是唯一事实来源。所有运行时参数(协议、HA、
#  edge-ip-version、retries、grace-period、metrics、pidfile、
#  logfile、originRequest、warp-routing、ingress)都写在里面,
#  启动命令只带 --config, 不再拼一堆命令行参数。
#
#  约定:
#   - 被"停用"的键写成 "#tunc# key: value", 可原样恢复
#   - ingress 块按"规则原文"保存, 修改时只重排/增删, 不动注释
# ============================================================

CFG_ERR=""
CFG_WARN=""

cfg_init() {
  [ -f "$CFG" ] && return 0
  mkdir -p "$ETC_DIR"
  cat > "$CFG" <<'CFG_EOF'
# ============================================================
#  Cloudflare Tunnel 配置 (cloudflared config.yml)
#  改完执行: tunc restart    校验: tunc config check
#  字段说明见 https://developers.cloudflare.com/cloudflare-one/
# ============================================================

# ---- 连接参数 ----
protocol: quic            # auto | quic | http2 (菜单显示为 h2)
ha-connections: 4
loglevel: info

# 连接边缘网络的 IP 版本: auto | "4" | "6" (带数字要加引号)
edge-ip-version: auto

# 建立连接失败后的重试次数 (默认 5)
retries: 5

# 优雅关闭: 收到 SIGTERM 后等待在途请求的最长时间
grace-period: 30s

# ---- 可观测性 ----
# 日志文件 (留空则只写 stdout, 由服务后端收集)
# logfile: /var/log/tunc/cloudflared.log
# log-directory: /var/log/tunc

# Prometheus 指标端点; 打开后可用 /ready 探活 (端口不能冲突)
# metrics: 127.0.0.1:20241

# 进程 PID 文件 (首次连上边缘后写入)
# pidfile: /run/tunc.pid

# 禁用自动更新检查
no-autoupdate: true

# ---- 源站默认参数 (可选) ----
# originRequest:
#   connectTimeout: 30s
#   tlsTimeout: 10s
#   tcpKeepAlive: 30s
#   keepAliveTimeout: 90s
#   keepAliveConnections: 100
#   noTLSVerify: false
#   httpHostHeader: app.internal
#   originServerName: app.internal
#   caPool: /etc/ssl/certs/ca-certificates.crt
#   http2Origin: false
#   disableChunkedEncoding: false
#   matchSNItoHost: false

# ---- 私有网络 (可选) ----
# warp-routing:
#   connectTimeout: 5s
#   tcpKeepAlive: 30s
#   maxActiveFlows: 100

# ---- 入口规则 (仅命名隧道 + credentials 模式生效) ----
# 用 Token 的隧道由 Cloudflare 面板下发路由, 这里不生效。
# 最后一条必须是兜底规则 (没有 hostname/path)。
# ingress:
#   - hostname: app.example.com
#     service: http://localhost:8080
#   - service: http_status:404
CFG_EOF
  chmod 600 "$CFG"
}

# 顶层/嵌套键取值; $1=键名 [$2=区块名]
cfg_get() {
  [ -f "$CFG" ] || return 1
  awk -v k="$1" -v sec="${2:-}" '
    function trim(s) { gsub(/^[ \t]+|[ \t]+$/,"",s); return s }
    {
      line=$0
      sub(/[ \t]+#.*$/,"",line)
      if (sec != "") {
        if (match(line, "^"sec"[ \t]*:")) { insec=1; next }
        if (insec && match(line, "^[^ \t]")) { insec=0 }
        if (!insec) next
      }
      if (line ~ "^[ \t]*"k"[ \t]*:") {
        v=line; sub(/^[^:]*:[ \t]*/,"",v); v=trim(v)
        gsub(/^["\x27]|["\x27]$/,"",v)
        print v; found=1; exit
      }
    }
    END { if (!found) exit 1 }' "$CFG"
}

# 顶层/嵌套键写值; $1=键 $2=值 [$3=区块名]
cfg_set() {
  k="$1"; v="$2"; sec="${3:-}"
  mkdir -p "$ETC_DIR"; cfg_init
  tmp="$CFG.tmp.$$"

  if [ -n "$sec" ]; then
    if ! blk_bounds "$sec" >/dev/null 2>&1; then
      cfg_block_new "$sec" "$k: $v"   # 区块不存在: 新建
      return 0
    fi
    b=$(blk_bounds "$sec"); s=${b% *}; e=${b#* }
    # 区块已存在: 键存在就改, 不存在就插到区块末尾
    awk -v s="$s" -v e="$e" -v k="$k" -v v="$v" '
      NR>s && NR<=e {
        line=$0
        if (line ~ "^[ \t]+(#tunc#[ \t]*)?"k"[ \t]*:") {
          match(line, "^[ \t]+"); ind=substr(line, 1, RLENGTH)
          print ind k ": " v; done=1; next
        }
        print
        if (NR==e && !done) { print "  " k ": " v; done=1 }
        next
      }
      { print }
    ' "$CFG" > "$tmp"
    mv -f "$tmp" "$CFG"
    return 0
  fi

  awk -v k="$k" -v v="$v" '
    {
      line=$0
      if (!done && line ~ "^[ \t]*(#tunc#[ \t]*)?"k"[ \t]*:") {
        print k ": " v; done=1; next
      }
      if (!done && line ~ "^ingress[ \t]*:") {
        print k ": " v; done=1
      }
      print
    }
    END { if (!done) print k ": " v }' "$CFG" > "$tmp"
  mv -f "$tmp" "$CFG"
}

# 停用某个键(整行加 #tunc# 前缀), 保留原值便于恢复
cfg_unset() {
  [ -f "$CFG" ] || return 0
  tmp="$CFG.tmp.$$"
  awk -v k="$1" '
    $0 ~ "^[ \t]*"k"[ \t]*:" { print "#tunc# " $0; next }
    { print }' "$CFG" > "$tmp"
  mv -f "$tmp" "$CFG"
}

cfg_enable() {
  [ -f "$CFG" ] || return 0
  tmp="$CFG.tmp.$$"
  awk -v k="$1" '
    $0 ~ "^[ \t]*#tunc#[ \t]*"k"[ \t]*:" { sub(/#tunc#[ \t]*/,""); print; next }
    { print }' "$CFG" > "$tmp"
  mv -f "$tmp" "$CFG"
}

# 区块(如 originRequest/warp-routing/ingress)的行号范围, 输出 "s e"
blk_bounds() {
  [ -f "$CFG" ] || return 1
  awk -v sec="$1" '
    BEGIN { s=0; e=0; last=0 }
    {
      if (s == 0) {
        if ($0 ~ "^"sec"[ \t]*:") { s=NR }
        next
      }
      last=NR
      if ($0 ~ /^[^ \t]/) { e=NR-1; exit }
    }
    END {
      if (s == 0) exit 1
      if (e == 0) e = last
      # 回退掉尾部的空行, 让后续插入位置稳定
      if (e < s) e = s
      print s, e
    }' "$CFG"
}

# 新建区块; $1=区块名 $2=首行内容(可多行)
cfg_block_new() {
  sec="$1"; body="$2"
  cfg_init
  tmp="$CFG.tmp.$$"
  if grep -qE "^[[:space:]]*ingress[[:space:]]*:" "$CFG" 2>/dev/null; then
    awk -v sec="$sec" -v body="$body" '
      !done && /^[[:space:]]*ingress[[:space:]]*:/ {
        print sec ":"
        n=split(body, a, "\n")
        for (i=1;i<=n;i++) if (a[i] != "") print "  " a[i]
        done=1
      }
      { print }' "$CFG" > "$tmp"
  else
    { cat "$CFG"; printf '%s:\n' "$sec"
      printf '%s\n' "$body" | while IFS= read -r l; do
        [ -n "$l" ] && printf '  %s\n' "$l"
      done
    } > "$tmp"
  fi
  mv -f "$tmp" "$CFG"
}

# 删除整个区块
cfg_block_del() {
  b=$(blk_bounds "$1" 2>/dev/null) || return 0
  s=${b% *}; e=${b#* }
  tmp="$CFG.tmp.$$"
  awk -v s="$s" -v e="$e" 'NR<s || NR>e' "$CFG" > "$tmp"
  mv -f "$tmp" "$CFG"
}

# 区块里某个键是否存在
cfg_has() {
  [ -f "$CFG" ] || return 1
  cfg_get "$1" "${2:-}" >/dev/null 2>&1
}

# 用二进制做真实校验: YAML 语法 + 字段名 + ingress 规则
cfg_validate() {
  CFG_ERR=""; CFG_WARN=""
  [ -f "$CFG" ] || { CFG_ERR="配置文件不存在: $CFG"; return 1; }
  [ -x "$BINARY" ] || { CFG_ERR="二进制不存在: $BINARY"; return 1; }
  out=$("$BINARY" tunnel --config "$CFG" ingress validate 2>&1)
  rc=$?
  if [ "$rc" -ne 0 ]; then
    case "$out" in
      # token 模式没有 ingress 属于正常
      *"doesn't contain any ingress rules"*) : ;;
      *) CFG_ERR="$out"; return 1 ;;
    esac
  fi
  case "$out" in
    *"unused keys"*) CFG_WARN="$out" ;;
  esac
  return 0
}

# ---- 取值规范化 ----
proto_show() { # 内部值 -> 显示值
  case "${1:-auto}" in
    http2) echo "h2" ;;
    *)     echo "${1:-auto}" ;;
  esac
}

proto_norm() { # 用户输入 -> 内部值
  case "$1" in
    auto|"")  echo "auto" ;;
    quic)     echo "quic" ;;
    h2|http2) echo "http2" ;;
    *)        return 1 ;;
  esac
}

edgeip_show() { # 内部值 -> 显示值
  case "${1:-auto}" in
    4|ipv4) echo "4" ;;
    6|ipv6) echo "6" ;;
    *)      echo "auto" ;;
  esac
}

edgeip_norm() { # 用户输入 -> 写进 YAML 的值(数字必须加引号)
  case "$1" in
    auto|"")  echo "auto" ;;
    4|ipv4)   echo '"4"' ;;
    6|ipv6)   echo '"6"' ;;
    *)        return 1 ;;
  esac
}

# 时长规范化: 30 / 30s / 1m -> 30s / 1m ; 非法返回 1
dur_norm() {
  case "$1" in
    "") return 1 ;;
    *[!0-9smhd.]*) return 1 ;;
  esac
  case "$1" in
    *s|*m|*h|*d) echo "$1" ;;
    *)           echo "${1}s" ;;
  esac
}

# 端口/地址校验: IP:PORT
addr_valid() {
  case "$1" in
    *:*[0-9]*) : ;;
    *) return 1 ;;
  esac
  p=${1##*:}
  case "$p" in ''|*[!0-9]*) return 1 ;; esac
  [ "$p" -ge 1 ] && [ "$p" -le 65535 ]
}

# ---- 模式 ----
get_mode() {
  if [ -s "$MODE_FILE" ]; then cat "$MODE_FILE"; else echo "named"; fi
}

set_mode() {
  mkdir -p "$ETC_DIR"
  printf '%s' "$1" > "$MODE_FILE"
}

cred_ready() {
  t=$(cfg_get tunnel 2>/dev/null) || return 1
  c=$(cfg_get credentials-file 2>/dev/null) || return 1
  [ -n "$t" ] && [ -n "$c" ] && [ -s "$c" ]
}

# ---- 启动参数 ----
# 只带 --config: 其余参数全部来自 config.yml, 避免两处配置打架
build_run_args() {
  cfg_init
  if [ "$(get_mode)" = "quick" ]; then
    # 快速隧道不能用 `tunnel run`(它要求隧道 ID/名称),
    # 用 `tunnel --config ...` 直接跑, url 由 config.yml 提供
    printf 'tunnel --config %s' "$CFG"
  else
    printf 'tunnel --config %s run' "$CFG"
  fi
}

# ---- 服务定义写入 ----
unit_write() {
  init_detect
  args=$(build_run_args)
  case "$INIT" in
    systemd)
      mkdir -p "$(dirname "$UNIT_FILE")"
      cat > "$UNIT_FILE" <<UNIT_EOF
[Unit]
Description=tunc - Cloudflare Tunnel (官方 cloudflared)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=$BINARY $args
Restart=always
RestartSec=5
TimeoutStopSec=35
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
UNIT_EOF
      run_svc systemctl daemon-reload
      ;;
    openrc)
      mkdir -p "$(dirname "$RC_FILE")"
      cargs="$args"
      if command -v supervise-daemon >/dev/null 2>&1; then
        cat > "$RC_FILE" <<RC_EOF
#!/sbin/openrc-run

description="tunc - Cloudflare Tunnel (官方 cloudflared)"

supervisor=supervise-daemon
command="$BINARY"
command_args="$cargs"
output_log="$LOG_FILE"
error_log="$LOG_FILE"
respawn_delay=5
respawn_max=0
umask=077

depend() {
	need net
	use dns
}
RC_EOF
      else
        cat > "$RC_FILE" <<RC_EOF
#!/sbin/openrc-run

description="tunc - Cloudflare Tunnel (官方 cloudflared)"

command="$BINARY"
command_args="$cargs"
command_background="yes"
pidfile="$PID_FILE"
output_log="$LOG_FILE"
error_log="$LOG_FILE"
umask=077

depend() {
	need net
	use dns
}
RC_EOF
      fi
      chmod 755 "$RC_FILE"
      ;;
    supervisord)
      sup_ensure_include   # Debian 包默认把 files= 注释掉, 先补上
      f=$(sup_conf_file)
      mkdir -p "$(dirname "$f")"
      # 快速隧道首次创建可能遇到 429 限流, 需要更多重试
      if [ "$(get_mode)" = "quick" ]; then sretry=30; else sretry=10; fi
      cat > "$f" <<SUP_EOF
[program:tunc]
command=$BINARY $args
autostart=true
autorestart=true
startsecs=5
startretries=$sretry
stopsignal=TERM
stopwaitsecs=35
stdout_logfile=$LOG_FILE
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=3
redirect_stderr=true
SUP_EOF
      chmod 644 "$f"
      if sup_daemon_up; then
        sup_ctl reread >/dev/null 2>&1
        sup_ctl update >/dev/null 2>&1
      fi
      ;;
    *)
      :
      ;;
  esac
}

remove_unit() { # 删掉某一后端的服务定义(切换/卸载用)
  t="$1"
  [ -f "$UNIT_FILE" ] && [ "$t" != "systemd" ] && {
    run_svc systemctl stop "$SVC" >/dev/null 2>&1
    run_svc systemctl disable "$SVC" >/dev/null 2>&1
    rm -f "$UNIT_FILE"
    run_svc systemctl daemon-reload >/dev/null 2>&1
  }
  [ -f "$RC_FILE" ] && [ "$t" != "openrc" ] && {
    run_svc rc-service "$SVC" stop >/dev/null 2>&1
    run_svc rc-update del "$SVC" default >/dev/null 2>&1
    rm -f "$RC_FILE"
  }
  if [ "$t" != "supervisord" ]; then
    f=$(sup_conf_file 2>/dev/null) || f=""
    if [ -n "$f" ] && [ -f "$f" ]; then
      sup_daemon_up && sup_ctl stop "$SVC" >/dev/null 2>&1
      rm -f "$f"
      sup_daemon_up && { sup_ctl reread >/dev/null 2>&1; sup_ctl update >/dev/null 2>&1; }
    fi
  fi
}

# ---- 服务状态 ----
is_running() {
  init_detect
  case "$INIT" in
    systemd) systemctl is-active --quiet "$SVC" 2>/dev/null ;;
    openrc)  rc-service "$SVC" status >/dev/null 2>&1 ;;
    supervisord) sup_ctl status "$SVC" 2>/dev/null | grep -q 'RUNNING' ;;
    *)       [ -s "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE" 2>/dev/null)" 2>/dev/null ;;
  esac
}

is_enabled() {
  init_detect
  case "$INIT" in
    systemd) systemctl is-enabled --quiet "$SVC" 2>/dev/null ;;
    openrc)  rc-update show default 2>/dev/null | grep -qE "(^|[[:space:]])$SVC([[:space:]]|$)" ;;
    supervisord)
      f=$(sup_conf_file 2>/dev/null) || return 1
      [ -f "$f" ] && grep -qE '^[[:space:]]*autostart[[:space:]]*=[[:space:]]*true' "$f" ;;
    *)       return 1 ;;
  esac
}

svc_pid() {
  init_detect
  case "$INIT" in
    systemd)     systemctl show "$SVC" -p MainPID 2>/dev/null | cut -d= -f2 ;;
    openrc)
      if [ -s "$PID_FILE" ]; then cat "$PID_FILE"; return; fi
      # supervise-daemon 不写 pidfile 时，从 supervise-daemon 的命令行找子进程
      ps -eo pid,args 2>/dev/null | awk -v b="$BINARY" '$0 ~ b && $0 !~ /supervise-daemon/ {print $1; exit}' ;;
    none) [ -s "$PID_FILE" ] && cat "$PID_FILE" ;;
    supervisord) sup_ctl status "$SVC" 2>/dev/null | sed -n 's/.*pid \([0-9]*\).*/\1/p' ;;
  esac
}

svc_start() {
  init_detect
  case "$INIT" in
    systemd) run_svc systemctl start "$SVC" ;;
    openrc)  run_svc rc-service "$SVC" start ;;
    supervisord)
      sup_ensure_daemon
      out=$(sup_ctl start "$SVC" 2>&1)
      case "$out" in
        *"already started"*) return 0 ;;
        *ERROR*) printf '%s\n' "$out"; return 1 ;;
      esac
      return 0 ;;
    *)
      is_running && { warn "已在运行"; return 0; }
      mkdir -p "$(dirname "$LOG_FILE")" "$(dirname "$PID_FILE")"
      if [ "$(get_mode)" != "quick" ]; then
        [ -s "$TOKEN_FILE" ] || cred_ready || die "未设置 Token, 请先运行: tunc token"
      fi
      # shellcheck disable=SC2086
      nohup "$BINARY" $(build_run_args) >>"$LOG_FILE" 2>&1 &
      echo $! > "$PID_FILE"
      ok "已启动 (pid $(cat "$PID_FILE"))"
      # 快速隧道: 起来后抓一次公网地址, 方便 status 直接看到
      if [ "$(get_mode)" = "quick" ]; then
        sleep 8
        quick_capture
      fi
      ;;
  esac
}

svc_stop() {
  init_detect
  case "$INIT" in
    systemd) run_svc systemctl stop "$SVC" ;;
    openrc)  run_svc rc-service "$SVC" stop ;;
    supervisord) sup_daemon_up && sup_ctl stop "$SVC" ;;
    *)
      if [ -s "$PID_FILE" ]; then
        kill "$(cat "$PID_FILE")" 2>/dev/null
        rm -f "$PID_FILE"
        ok "已停止"
      else
        warn "未在运行"
      fi
      ;;
  esac
}

svc_restart() {
  init_detect
  case "$INIT" in
    systemd) run_svc systemctl restart "$SVC" ;;
    openrc)  run_svc rc-service "$SVC" restart ;;
    supervisord)
      sup_ensure_daemon
      # 刚 reread/update 过时进程可能还在 SPAWN/BACKOFF, 直接 restart 会报错。
      # 先等状态落定, 失败再兜底 start。
      i=0
      while [ $i -lt 6 ]; do
        st=$(sup_ctl status "$SVC" 2>/dev/null)
        case "$st" in
          *SPAWN*|*BACKOFF*|*STARTING*) i=$((i + 1)); sleep 2; continue ;;
        esac
        break
      done
      out=$(sup_ctl restart "$SVC" 2>&1)
      case "$out" in
        *ERROR*)
          # restart 失败时按 stop+start 再试一次
          sup_ctl stop "$SVC" >/dev/null 2>&1
          sleep 2
          out=$(sup_ctl start "$SVC" 2>&1)
          case "$out" in
            *ERROR*) printf '%s\n' "$out"; return 1 ;;
          esac ;;
      esac
      return 0 ;;
    *) svc_stop; sleep 1; svc_start ;;
  esac
}

# 改了配置后调用: 按需重启
apply_restart() {
  init_detect
  unit_write >/dev/null 2>&1
  if is_running; then
    svc_restart >/dev/null 2>&1
    ok "服务已重启以生效"
  fi
}

# ---- Token ----
token_masked() {
  if [ -s "$TOKEN_FILE" ]; then
    t=$(cat "$TOKEN_FILE")
    if [ ${#t} -gt 12 ]; then
      echo "$(printf '%s' "$t" | cut -c1-8)****"
    else
      echo "已设置"
    fi
  else
    echo "未设置"
  fi
}

# Token 基础校验: 必须是 base64(JSON), 且含 a/t/s
token_check() {
  body=$(printf '%s' "$1" | tr -d '\n' | base64 -d 2>/dev/null)
  [ -n "$body" ] || return 1
  case "$body" in
    *'"a"'*'"t"'*'"s"'*) return 0 ;;
  esac
  return 1
}

token_set() {
  need_root token
  tok="${1:-}"
  if [ -z "$tok" ]; then
    printf '请输入 Tunnel Token: '
    read -r tok
    [ -n "$tok" ] || die "Token 不能为空"
    printf '再次输入确认      : '
    read -r tok2
    [ "$tok" = "$tok2" ] || die "两次输入不一致"
  fi
  [ -n "$tok" ] || die "Token 不能为空"
  token_check "$tok" || warn "Token 格式看起来不对(应为 base64 的 JSON), 仍按原样保存"

  mkdir -p "$ETC_DIR"
  printf '%s' "$tok" > "$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
  # Token 模式下 credentials/tunnel 必须让位, 否则会走本地隧道分支
  set_mode named
  cfg_unset tunnel
  cfg_unset credentials-file
  # 用 token-file 引用独立文件, 比把 token 明文写进 config.yml 安全
  cfg_set token-file "$TOKEN_FILE"
  cfg_enable token-file
  apply_restart
  ok "Token 已保存 ($TOKEN_FILE)"
}

# ---- 自启 ----
autostart() {
  need_root autostart
  init_detect
  cur=off; is_enabled && cur=on
  want="${1:-}"
  if [ -z "$want" ]; then
    printf '当前自启: %s, 切换为? [on/off]: ' "$cur"
    read -r want
  fi
  case "$want" in
    on|enable)
      case "$INIT" in
        systemd) run_svc systemctl enable "$SVC" >/dev/null 2>&1 && ok "开机自启: 已开启" ;;
        openrc)  run_svc rc-update add "$SVC" default && ok "开机自启: 已开启" ;;
        supervisord)
          f=$(sup_conf_file)
          if [ -f "$f" ]; then
            tmp="$f.tmp.$$"
            if grep -qE '^[[:space:]]*autostart[[:space:]]*=' "$f"; then
              awk '/^[[:space:]]*autostart[[:space:]]*=/{print "autostart=true";next}{print}' "$f" > "$tmp"
            else
              { cat "$f"; echo "autostart=true"; } > "$tmp"
            fi
            mv -f "$tmp" "$f"
            # supervisord 本身也要开机启动, 否则 autostart 无意义
            if [ -x "$ROOT/etc/init.d/supervisord" ] && command -v rc-update >/dev/null 2>&1; then
              run_svc rc-update add supervisord default >/dev/null 2>&1
            elif command -v systemctl >/dev/null 2>&1 && \
                 systemctl list-unit-files 2>/dev/null | grep -q '^supervisor\.service'; then
              run_svc systemctl enable supervisor >/dev/null 2>&1
            fi
            sup_daemon_up && { sup_ctl reread >/dev/null 2>&1; sup_ctl update >/dev/null 2>&1; }
            ok "开机自启: 已开启 (supervisord autostart)"
          else
            warn "supervisord 配置不存在, 请先运行: tunc init supervisord"
          fi ;;
        *) warn "无 init 系统, 无法注册自启" ;;
      esac ;;
    off|disable)
      case "$INIT" in
        systemd) run_svc systemctl disable "$SVC" >/dev/null 2>&1 && ok "开机自启: 已关闭" ;;
        openrc)  run_svc rc-update del "$SVC" default 2>/dev/null; ok "开机自启: 已关闭" ;;
        supervisord)
          f=$(sup_conf_file)
          if [ -f "$f" ]; then
            tmp="$f.tmp.$$"
            awk '/^[[:space:]]*autostart[[:space:]]*=/{print "autostart=false";next}{print}' "$f" > "$tmp"
            mv -f "$tmp" "$f"
            sup_daemon_up && { sup_ctl reread >/dev/null 2>&1; sup_ctl update >/dev/null 2>&1; }
            ok "开机自启: 已关闭 (supervisord autostart)"
          else
            warn "supervisord 配置不存在"
          fi ;;
        *) warn "无 init 系统" ;;
      esac ;;
    *) die "用法: tunc autostart on|off" ;;
  esac
}

# ---- 日志 ----
log_tail() {
  n="${1:-50}"
  init_detect
  case "$INIT" in
    systemd) journalctl -u "$SVC" -n "$n" --no-pager 2>/dev/null ;;
    *) [ -f "$LOG_FILE" ] || { warn "日志文件不存在: $LOG_FILE"; return 0; }
       tail -n "$n" "$LOG_FILE" ;;
  esac
}

log_follow() {
  init_detect
  echo "实时日志 (Ctrl+C 退出)"
  hr
  case "$INIT" in
    systemd) journalctl -u "$SVC" -n 30 -f ;;
    *) [ -f "$LOG_FILE" ] || { warn "日志文件不存在: $LOG_FILE"; return 0; }
       tail -n 30 -f "$LOG_FILE" ;;
  esac
}

# ---- 更新 ----
fetch() {
  if command -v curl >/dev/null 2>&1; then
    curl -fSL --retry 3 --retry-delay 2 --connect-timeout 15 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    i=0
    while [ $i -lt 3 ]; do
      wget -q -O "$2" "$1" && return 0
      i=$((i + 1)); sleep 2
    done
    return 1
  else
    die "系统缺少 curl / wget, 无法下载"
  fi
}

elf_check() {
  magic=$(dd if="$1" bs=1 count=4 2>/dev/null | od -An -tx1 | tr -d ' \n')
  [ "$magic" = "7f454c46" ]
}

do_update() {
  need_root update
  a=$(arch_detect)
  cf_arch=$(cf_arch_map "$a")
  was=0; is_running && was=1
  tmp="$BINARY.download.$$"
  echo "正在下载 $BASE_URL/cloudflared-linux-${cf_arch} ..."
  fetch "$BASE_URL/cloudflared-linux-${cf_arch}" "$tmp" || { rm -f "$tmp"; die "下载失败, 请检查网络"; }
  elf_check "$tmp" || { rm -f "$tmp"; die "下载内容不是有效的 ELF 二进制, 放弃安装"; }
  [ "$was" = "1" ] && svc_stop
  chmod 755 "$tmp"
  mv -f "$tmp" "$BINARY"
  date -u "+%Y%m%d-%H%M build $a" > "$VERSION_FILE" 2>/dev/null || true
  [ "$was" = "1" ] && svc_restart
  ok "更新完成 ($("$BINARY" --version 2>/dev/null | head -1))"
}

# ---- 模式切换 ----
# 快速隧道: url 写进 config.yml, 并停用隧道身份相关的键
mode_quick() {
  need_root "mode quick"
  u="${1:-}"
  if [ -z "$u" ]; then
    printf '请输入本地服务地址 [http://localhost:8080]: '
    read -r u
    [ -n "$u" ] || u="http://localhost:8080"
  fi
  case "$u" in
    http://*|https://*|tcp://*|unix:*) ;;
    *) warn "地址不像 URL, 仍按原样使用: $u" ;;
  esac
  cfg_init
  mkdir -p "$ETC_DIR"
  printf '%s' "$u" > "$QUICK_TARGET_FILE"
  set_mode quick

  # 快速隧道不能带隧道身份, 也不能带 ingress (会与 url 冲突)
  cfg_unset tunnel
  cfg_unset credentials-file
  cfg_unset token
  cfg_unset token-file
  cfg_block_del ingress
  cfg_set url "$u"
  cfg_enable url
  rm -f "$QUICK_URL_FILE"

  if ! cfg_validate; then
    warn "配置校验失败: $CFG_ERR"
  fi
  # 先记下原状态, 再写服务定义(unit_write 在 supervisord 下会顺带重启)
  was_run=0; is_running && was_run=1
  unit_write
  ok "已切换: 快速隧道 -> $u"

  if [ "$was_run" = "1" ] || [ -t 0 ]; then
    if [ "$was_run" = "1" ]; then
      case "$INIT" in
        supervisord)
          # unit_write 里的 reread+update 会重建进程; 等它稳定再判断,
          # 否则会和 update 抢着 start, 报 spawn error
          sleep 5
          is_running || svc_restart ;;
        *) svc_restart ;;
      esac
    else
      printf '立即启动服务? [Y/n]: '
      read -r yn
      case "$yn" in n*|N*) return 0 ;; *) svc_start ;; esac
    fi
    sleep 8
    quick_capture
  fi
}

# 命名隧道: 停用 url, 恢复隧道身份
mode_named() {
  need_root "mode named"
  cfg_init
  set_mode named
  cfg_unset url
  rm -f "$QUICK_URL_FILE"
  if cred_ready; then
    cfg_enable tunnel
    cfg_enable credentials-file
    cfg_unset token
    cfg_unset token-file
    ok "已切换: 命名隧道 (credentials: $(cfg_get tunnel))"
  elif [ -s "$TOKEN_FILE" ]; then
    cfg_unset tunnel
    cfg_unset credentials-file
    cfg_set token-file "$TOKEN_FILE"
    cfg_enable token-file
    ok "已切换: 命名隧道 (Token)"
  else
    warn "已切换: 命名隧道, 但还没有 Token / credentials"
  fi
  if ! cfg_validate; then warn "配置校验失败: $CFG_ERR"; fi
  was_run=0; is_running && was_run=1
  unit_write
  if [ "$was_run" = "1" ]; then
    case "$INIT" in
      supervisord) sleep 3; is_running || svc_restart ;;
      *) svc_restart ;;
    esac
  elif [ -t 0 ]; then
    printf '立即启动服务? [Y/n]: '
    read -r yn
    case "$yn" in n*|N*) ;; *) svc_start ;; esac
  fi
}

quick_capture() { # 从日志抓 trycloudflare 地址(带重试)
  init_detect
  i=0
  url=""
  while [ $i -lt 12 ]; do
    case "$INIT" in
      systemd) url=$(journalctl -u "$SVC" -n 400 --no-pager 2>/dev/null | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1) ;;
      *) [ -f "$LOG_FILE" ] && url=$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$LOG_FILE" 2>/dev/null | tail -1) ;;
    esac
    [ -n "$url" ] && break
    i=$((i + 1)); sleep 3
  done
  if [ -n "$url" ]; then
    printf '%s' "$url" > "$QUICK_URL_FILE"
    ok "快速隧道地址: $url"
  else
    warn "暂未抓到 trycloudflare 地址, 稍后用 'tunc status' 查看"
  fi
}

quick_public_url() {
  [ -s "$QUICK_URL_FILE" ] && cat "$QUICK_URL_FILE"
}

# ---- 通用参数设置 ----
# $1=键 $2=值 $3=显示名 $4=校验函数
set_kv() {
  k="$1"; v="$2"; label="$3"
  cfg_set "$k" "$v"
  ok "$label 已设为: $v"
  if is_running; then
    unit_write >/dev/null 2>&1
    svc_restart >/dev/null 2>&1
    ok "服务已重启"
  fi
}

set_protocol() {
  need_root protocol
  p="${1:-}"
  if [ -z "$p" ]; then
    printf '当前协议: %s\n' "$(proto_show "$(cfg_get protocol 2>/dev/null || echo auto)")"
    printf '选择协议 [auto/quic/h2]: '
    read -r p
  fi
  v=$(proto_norm "$p") || die "协议只能是 auto / quic / h2"
  set_kv protocol "$v" "协议"
  printf '  显示为: %s\n' "$(proto_show "$v")"
}

set_ha() {
  need_root ha
  n="${1:-}"
  if [ -z "$n" ]; then
    printf '当前 HA 连接数: %s\n' "$(cfg_get ha-connections 2>/dev/null || echo 4)"
    printf '输入连接数 (1-16): '
    read -r n
  fi
  case "$n" in ''|*[!0-9]*) die "HA 连接数必须是数字" ;; esac
  [ "$n" -ge 1 ] && [ "$n" -le 16 ] || die "HA 连接数范围 1-16"
  set_kv ha-connections "$n" "HA 连接数"
}

set_loglevel() {
  need_root loglevel
  l="${1:-}"
  if [ -z "$l" ]; then
    printf '当前日志级别: %s\n' "$(cfg_get loglevel 2>/dev/null || echo info)"
    printf '选择级别 [debug/info/warn/error/fatal]: '
    read -r l
  fi
  case "$l" in
    debug|info|warn|error|fatal) ;;
    *) die "日志级别只能是 debug / info / warn / error / fatal" ;;
  esac
  set_kv loglevel "$l" "日志级别"
}

set_edgeip() {
  need_root edge-ip-version
  v="${1:-}"
  if [ -z "$v" ]; then
    printf '当前 edge-ip-version: %s\n' "$(edgeip_show "$(cfg_get edge-ip-version 2>/dev/null || echo auto)")"
    printf '选择 [auto/4/6]: '
    read -r v
  fi
  nv=$(edgeip_norm "$v") || die "只能是 auto / 4 / 6"
  set_kv edge-ip-version "$nv" "边缘 IP 版本"
}

set_retries() {
  need_root retries
  n="${1:-}"
  if [ -z "$n" ]; then
    printf '当前 retries: %s\n' "$(cfg_get retries 2>/dev/null || echo 5)"
    printf '输入重试次数 (1-20): '
    read -r n
  fi
  case "$n" in ''|*[!0-9]*) die "retries 必须是数字" ;; esac
  [ "$n" -ge 1 ] && [ "$n" -le 20 ] || die "retries 范围 1-20"
  set_kv retries "$n" "重试次数"
}

set_grace() {
  need_root grace-period
  v="${1:-}"
  if [ -z "$v" ]; then
    printf '当前 grace-period: %s\n' "$(cfg_get grace-period 2>/dev/null || echo 30s)"
    printf '输入优雅关闭等待时间 (如 30s / 1m): '
    read -r v
  fi
  nv=$(dur_norm "$v") || die "时长格式不对, 例: 30s / 1m"
  set_kv grace-period "$nv" "优雅关闭等待"
}

set_metrics() {
  need_root metrics
  v="${1:-}"
  if [ -z "$v" ]; then
    printf '当前 metrics: %s\n' "$(cfg_get metrics 2>/dev/null || echo 未启用)"
    printf '输入监听地址 [127.0.0.1:20241], 输入 off 关闭: '
    read -r v
  fi
  case "$v" in
    off|none|"") cfg_unset metrics; ok "metrics 已关闭"; apply_restart; return 0 ;;
  esac
  addr_valid "$v" || die "地址格式应为 IP:PORT, 如 127.0.0.1:20241"
  set_kv metrics "$v" "metrics 监听地址"
}

set_pidfile() {
  need_root pidfile
  v="${1:-}"
  if [ -z "$v" ]; then
    printf '当前 pidfile: %s\n' "$(cfg_get pidfile 2>/dev/null || echo 未启用)"
    printf '输入 PID 文件路径 [%s], 输入 off 关闭: ' "$ROOT/run/tunc.pid"
    read -r v
  fi
  case "$v" in
    off|none|"") cfg_unset pidfile; ok "pidfile 已关闭"; apply_restart; return 0 ;;
  esac
  cfg_set pidfile "$v"
  ok "pidfile 已设为: $v"
  apply_restart
}

set_logfile() {
  need_root logfile
  v="${1:-}"
  if [ -z "$v" ]; then
    printf '当前 logfile: %s\n' "$(cfg_get logfile 2>/dev/null || echo 未设置)"
    printf '输入日志文件路径 [%s], 输入 off 关闭: ' "$ROOT/var/log/tunc/cloudflared.log"
    read -r v
  fi
  case "$v" in
    off|none|"") cfg_unset logfile; ok "logfile 已关闭"; apply_restart; return 0 ;;
  esac
  d=$(dirname "$v")
  mkdir -p "$d" 2>/dev/null
  cfg_set logfile "$v"
  ok "logfile 已设为: $v"
  apply_restart
}

set_noautoupdate() {
  need_root no-autoupdate
  v="${1:-}"
  if [ -z "$v" ]; then
    printf '当前 no-autoupdate: %s\n' "$(cfg_get no-autoupdate 2>/dev/null || echo 未设置)"
    printf '禁用自动更新检查? [on/off]: '
    read -r v
  fi
  case "$v" in
    on|true|yes|1) cfg_set no-autoupdate true; ok "已禁用自动更新检查" ;;
    off|false|no|0) cfg_unset no-autoupdate; ok "已恢复自动更新检查" ;;
    *) die "用法: tunc no-autoupdate on|off" ;;
  esac
  apply_restart
}

# ---- originRequest ----
set_origin() { # $1=子键 $2=值(空=交互)
  k="$1"; v="${2:-}"
  if [ -z "$v" ]; then
    printf '当前 originRequest.%s: %s\n' "$k" "$(cfg_get "$k" originRequest 2>/dev/null || echo 未设置)"
    printf '输入新值 (留空取消): '
    read -r v
    [ -n "$v" ] || { echo "已取消"; return 0; }
  fi
  case "$k" in
    connectTimeout|tlsTimeout|tcpKeepAlive|keepAliveTimeout)
      nv=$(dur_norm "$v") || die "时长格式不对, 例: 30s" ; v="$nv" ;;
    keepAliveConnections)
      case "$v" in ''|*[!0-9]*) die "必须是数字" ;; esac ;;
  esac
  cfg_set "$k" "$v" originRequest
  ok "originRequest.$k = $v"
  apply_restart
}

# ---- warp-routing ----
set_warp() { # $1=on|off
  need_root warp-routing
  v="${1:-}"
  if [ -z "$v" ]; then
    if blk_bounds warp-routing >/dev/null 2>&1; then cur=on; else cur=off; fi
    printf '当前 warp-routing: %s, 切换为? [on/off]: ' "$cur"
    read -r v
  fi
  case "$v" in
    on|enable)
      cfg_block_new warp-routing "connectTimeout: 5s
tcpKeepAlive: 30s"
      ok "warp-routing 已启用 (私有网络)" ;;
    off|disable)
      cfg_block_del warp-routing
      ok "warp-routing 已关闭" ;;
    *) die "用法: tunc warp on|off" ;;
  esac
  apply_restart
}

# ---- ingress 规则管理 ----
# ingress 以"规则块"为单位保存, 每条规则一组以 "  - " 开头的行。
# 这样增删规则不会破坏用户自己写的注释和缩进风格。

# 取出 ingress 块内的规则条数
ingress_count() {
  b=$(blk_bounds ingress 2>/dev/null) || { echo 0; return 0; }
  s=${b% *}; e=${b#* }
  awk -v s="$s" -v e="$e" 'NR>s && NR<=e && /^[ \t]*-[ \t]/ {n++} END {print n+0}' "$CFG"
}

# 列出规则(带序号), 只输出摘要
ingress_list() {
  b=$(blk_bounds ingress 2>/dev/null) || { echo "  (未配置 ingress)"; return 0; }
  s=${b% *}; e=${b#* }
  awk -v s="$s" -v e="$e" '
    function trim(x) { gsub(/^[ \t]+|[ \t]+$/,"",x); return x }
    NR>s && NR<=e {
      line=$0
      sub(/[ \t]+#.*$/,"",line)
      if (line ~ /^[ \t]*-[ \t]*/) {
        idx++; host=""; path=""; svc=""; printed=0
        # 列表项本身可能就是 key: value
        sub(/^[ \t]*-[ \t]*/,"",line)
      } else {
        sub(/^[ \t]+/,"",line)
      }
      if (line ~ /^(hostname|path|service)[ \t]*:/) {
        key=line; sub(/[ \t]*:.*/,"",key)
        val=line; sub(/^[^:]*:[ \t]*/,"",val); val=trim(val)
        gsub(/^["\x27]|["\x27]$/,"",val)
        if (key=="hostname") host=val
        else if (key=="path") path=val
        else if (key=="service") svc=val
      }
      if (svc != "" && !printed) {
        printf "  %2d) %-30s %-22s -> %s\n", idx, (host==""?"*":host), (path==""?"":path), svc
        printed=1
      }
    }
    END { if (idx==0) print "  (未配置 ingress)" }' "$CFG"
}

# 从末尾读回第 N 条规则的原文(1-based)
ingress_rule_text() {
  b=$(blk_bounds ingress 2>/dev/null) || return 1
  s=${b% *}; e=${b#* }
  awk -v s="$s" -v e="$e" -v want="$1" '
    NR>s && NR<=e {
      line=$0
      if (line ~ /^[ \t]*-[ \t]*/) { idx++ }
      if (idx == want) print line
    }' "$CFG"
}

# 删除第 N 条规则
ingress_del() {
  n="$1"
  case "$n" in ''|*[!0-9]*) die "规则序号必须是数字" ;; esac
  cnt=$(ingress_count)
  [ "$n" -ge 1 ] && [ "$n" -le "$cnt" ] || die "序号超出范围 (共 $cnt 条)"
  # 最后一条通常是兜底规则, 删掉后 cloudflared 会拒绝启动
  if [ "$n" = "$cnt" ]; then
    warn "第 $n 条是最后一条(通常是兜底规则), 删除后会自动补一条 http_status:404"
  fi
  b=$(blk_bounds ingress); s=${b% *}; e=${b#* }
  tmp="$CFG.tmp.$$"
  awk -v s="$s" -v e="$e" -v want="$n" '
    NR<=s || NR>e { print; next }
    {
      line=$0
      if (line ~ /^[ \t]*-[ \t]*/) {
        idx++
        if (idx == want) { skip=1; next }
        skip=0
      }
      if (skip) next
      print
    }' "$CFG" > "$tmp"
  mv -f "$tmp" "$CFG"
  ok "已删除第 $n 条规则"
  ingress_ensure_catchall
}

# 确保最后一条是兜底规则(无 hostname/path), 否则补一条
ingress_ensure_catchall() {
  b=$(blk_bounds ingress 2>/dev/null) || return 0
  s=${b% *}; e=${b#* }
  last=$(awk -v s="$s" -v e="$e" '
    NR>s && NR<=e {
      line=$0; sub(/[ \t]+#.*$/,"",line)
      if (line ~ /^[ \t]*-[ \t]/) { cur=1; host=0; path=0 }
      if (line ~ /hostname[ \t]*:/) host=1
      if (line ~ /^[ \t]*path[ \t]*:/) path=1
    }
    END { print (cur && !host && !path) ? "yes" : "no" }' "$CFG")
  [ "$last" = "yes" ] && return 0
  # 在区块末尾补兜底规则
  tmp="$CFG.tmp.$$"
  awk -v e="$e" '
    { print }
    NR==e { print "  - service: http_status:404" }
  ' "$CFG" > "$tmp"
  mv -f "$tmp" "$CFG"
  ok "已自动补充兜底规则 (http_status:404)"
}

# 添加规则: $1=hostname(可空) $2=path(可空) $3=service
ingress_add() {
  host="$1"; path="$2"; svc="$3"
  [ -n "$svc" ] || die "service 不能为空"
  # YAML 里以 * 开头或含特殊字符的值必须加引号, 否则解析失败。
  # 用单引号: 反斜杠是正则常用字符, 双引号里还要再转义一层。
  # 注意: busybox 的 case 方括号模式对反斜杠不可靠, 这里用 grep -F 逐字符判断。
  yq() {
    [ -n "$1" ] || { printf ''; return 0; }
    _s="$1"; _i=0; _n=${#_s}
    while [ "$_i" -lt "$_n" ]; do
      _c=$(printf '%s' "$_s" | cut -c$((_i + 1)))
      case "$_c" in
        '*'|'?'|'&'|'|'|'>'|'<'|'='|'!'|'@'|'`'|'{'|'}'|'['|']'|','|'('|')'|'\'|'#'|':'|'%')
          printf "'%s'" "$_s"; return 0 ;;
      esac
      _i=$((_i + 1))
    done
    printf '%s' "$_s"
  }
  hostq=$(yq "$host")
  pathq=$(yq "$path")
  if ! blk_bounds ingress >/dev/null 2>&1; then
    # 没有 ingress 块: 直接追加一个带兜底规则的完整块
    cfg_init
    tmp="$CFG.tmp.$$"
    { cat "$CFG"
      echo "ingress:"
      [ -n "$host" ] && echo "  - hostname: $hostq"
      [ -z "$host" ] && [ -n "$path" ] && echo "  - path: $pathq"
      [ -n "$host" ] && [ -n "$path" ] && echo "    path: $pathq"
      echo "    service: $svc"
      echo "  - service: http_status:404"
    } > "$tmp"
    mv -f "$tmp" "$CFG"
    ok "已添加规则 (并创建 ingress 块)"
    return 0
  fi
  b=$(blk_bounds ingress); s=${b% *}; e=${b#* }
  tmp="$CFG.tmp.$$"
  # 插到兜底规则之前; 没有兜底规则就插在块末尾
  awk -v s="$s" -v e="$e" -v host="$hostq" -v path="$pathq" -v svc="$svc" '
    BEGIN { done=0 }
    NR<=s || NR>e { if (NR<=s) print; next }
    {
      line=$0
      t=line; sub(/^[ \t]+/,"",t)
      # 兜底规则: "- service:" 开头, 且没有 hostname/path 过滤
      if (!done && t ~ /^- service[ \t]*:/) {
        if (host != "") print "  - hostname: " host
        else if (path != "") print "  - path: " path
        if (host != "" && path != "") print "    path: " path
        print "    service: " svc
        done=1
      }
      print
    }
    END {
      if (!done) {
        if (host != "") print "  - hostname: " host
        else if (path != "") print "  - path: " path
        if (host != "" && path != "") print "    path: " path
        print "    service: " svc
      }
    }' "$CFG" > "$tmp"
  mv -f "$tmp" "$CFG"
  ok "已添加规则"
}

# 交互式添加
ingress_add_menu() {
  hr
  echo "  添加 ingress 规则"
  hr
  printf 'hostname (如 app.example.com, 留空表示不限): '
  read -r host
  printf 'path 正则 (如 /\\.(jpg|png)$, 留空表示不限): '
  read -r path
  printf 'service (如 http://localhost:8080): '
  read -r svc
  [ -n "$svc" ] || { warn "service 不能为空, 已取消"; return 0; }
  if [ -z "$host" ] && [ -z "$path" ]; then
    warn "hostname 和 path 不能同时为空(那是兜底规则)"
    printf '仍要添加为兜底规则? [y/N]: '
    read -r yn
    case "$yn" in y*|Y*) ;; *) return 0 ;; esac
  fi
  ingress_add "$host" "$path" "$svc"
  ingress_validate
}

# 校验 ingress
ingress_validate() {
  if ! cfg_validate; then
    warn "校验失败:"
    printf '%s\n' "$CFG_ERR" | sed 's/^/  /'
    return 1
  fi
  if [ -n "$CFG_WARN" ]; then warn "有未识别的字段:"; printf '%s\n' "$CFG_WARN" | sed 's/^/  /'; fi
  ok "ingress 校验通过"
  return 0
}

# 测试某个 URL 命中哪条规则
ingress_test() {
  u="${1:-}"
  if [ -z "$u" ]; then
    printf '输入要测试的 URL (如 https://app.example.com/api/x): '
    read -r u
  fi
  [ -n "$u" ] || return 0
  [ -x "$BINARY" ] || die "二进制不存在: $BINARY"
  "$BINARY" tunnel --config "$CFG" ingress rule "$u" 2>&1 | sed 's/^/  /'
}

ingress_menu() {
  while :; do
    hr
    echo "  ingress 规则管理"
    hr
    ingress_list
    hr
    cat <<'IM'
   1. 添加规则
   2. 删除规则
   3. 校验规则
   4. 测试 URL 命中
   5. 查看原始配置
   0. 返回
IM
    hr
    printf '请选择 [0-5]: '
    read -r c || return 0
    case "$c" in
      1) ingress_add_menu ;;
      2) printf '删除第几条? '; read -r n; ingress_del "$n"; ingress_validate ;;
      3) ingress_validate ;;
      4) ingress_test "" ;;
      5) config_show ;;
      0|q|Q) return 0 ;;
      *) warn "无效选择" ;;
    esac
    printf '\n按回车继续...'
    read -r _ || return 0
  done
}

# ---- credentials ----
cred_install_file() {
  need_root credentials
  p="${1:-}"
  if [ -z "$p" ]; then
    printf '请输入 credentials JSON 路径: '
    read -r p
  fi
  [ -f "$p" ] || die "文件不存在: $p"
  tid=$(sed -n 's/.*"TunnelID"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$p" | head -1)
  [ -n "$tid" ] || die "不是有效的 credentials 文件 (缺少 TunnelID)"
  mkdir -p "$CRED_DIR"
  chmod 700 "$CRED_DIR"
  cp -f "$p" "$CRED_DIR/$tid.json"
  chmod 600 "$CRED_DIR/$tid.json"
  set_mode named
  cfg_unset url
  cfg_unset token
  cfg_unset token-file
  cfg_set tunnel "$tid"
  cfg_set credentials-file "$CRED_DIR/$tid.json"
  cfg_enable tunnel
  cfg_enable credentials-file
  if ! cfg_validate; then warn "配置校验失败: $CFG_ERR"; fi
  unit_write
  ok "credentials 已安装: $CRED_DIR/$tid.json"
  ok "Tunnel ID: $tid"
  if is_running; then
    svc_restart; ok "服务已重启"
  elif [ -t 0 ]; then
    printf '立即启动服务? [Y/n]: '
    read -r yn
    case "$yn" in n*|N*) ;; *) svc_start ;; esac
  fi
}

cred_login() {
  need_root credentials
  mkdir -p "$ETC_DIR/.cloudflared"
  echo "即将打开授权流程: 复制终端里给出的网址到浏览器完成登录"
  hr
  HOME="$ETC_DIR" "$BINARY" tunnel login || die "登录失败 (需要能访问浏览器的环境)"
  cert="$ETC_DIR/.cloudflared/cert.pem"
  [ -f "$cert" ] || die "未找到 $cert"
  ok "cert.pem 已保存: $cert"
  printf '输入要创建的隧道名 (回车跳过): '
  read -r name
  if [ -n "$name" ]; then
    HOME="$ETC_DIR" "$BINARY" tunnel create "$name" || die "创建隧道失败"
    f=$(ls -t "$ETC_DIR"/.cloudflared/*.json 2>/dev/null | head -1)
    [ -n "$f" ] || die "未找到新生成的 credentials 文件"
    cred_install_file "$f"
  fi
}

cred_show() {
  hr
  echo "  credentials 目录: $CRED_DIR"
  if [ -d "$CRED_DIR" ]; then
    if [ -n "$(ls -1 "$CRED_DIR" 2>/dev/null)" ]; then
      ls -1 "$CRED_DIR" 2>/dev/null | sed 's/^/    /'
    else
      echo "    (空)"
    fi
  else
    echo "    (未安装)"
  fi
  echo "  当前 tunnel     : $(cfg_get tunnel 2>/dev/null || echo 未设置)"
  echo "  当前 cred-file  : $(cfg_get credentials-file 2>/dev/null || echo 未设置)"
  echo "  cert.pem        : $([ -f "$ETC_DIR/.cloudflared/cert.pem" ] && echo 已安装 || echo 未安装)"
  hr
}

credentials_menu() {
  while :; do
    hr
    echo "  credentials 管理"
    hr
    cat <<'CM'
   1. 从 JSON 文件安装
   2. cloudflared tunnel login 授权并创建隧道
   3. 查看已安装
   0. 返回
CM
    hr
    printf '请选择 [0-3]: '
    read -r c || return 0
    case "$c" in
      1) cred_install_file "" ;;
      2) cred_login ;;
      3) cred_show ;;
      0|q|Q) return 0 ;;
      *) warn "无效选择" ;;
    esac
    printf '\n按回车继续...'
    read -r _ || return 0
  done
}

# ---- 配置查看/编辑 ----
config_show() {
  cfg_init
  hr
  echo "  配置文件: $CFG"
  hr
  cat "$CFG"
  hr
  printf '  模式: %s   协议: %s   HA: %s   edge-ip: %s   日志: %s\n' \
    "$(get_mode)" \
    "$(proto_show "$(cfg_get protocol 2>/dev/null || echo auto)")" \
    "$(cfg_get ha-connections 2>/dev/null || echo -)" \
    "$(edgeip_show "$(cfg_get edge-ip-version 2>/dev/null || echo auto)")" \
    "$(cfg_get loglevel 2>/dev/null || echo -)"
  hr
}

config_edit() {
  need_root "config edit"
  cfg_init
  ed="${EDITOR:-}"
  if [ -z "$ed" ]; then
    for c in nano vi vim; do
      command -v "$c" >/dev/null 2>&1 && { ed="$c"; break; }
    done
  fi
  [ -n "$ed" ] || die "找不到编辑器 (nano/vi/vim), 请设置 \$EDITOR"
  "$ed" "$CFG"
  if cfg_validate; then
    ok "配置校验通过"
    if [ -n "$CFG_WARN" ]; then warn "有未识别的字段:"; printf '%s\n' "$CFG_WARN" | sed 's/^/  /'; fi
    unit_write >/dev/null 2>&1
    if is_running; then
      printf '重启服务使配置生效? [Y/n]: '
      read -r yn
      case "$yn" in n*|N*) ;; *) svc_restart; ok "服务已重启" ;; esac
    fi
  else
    warn "配置有问题:"
    printf '%s\n' "$CFG_ERR" | sed 's/^/  /'
  fi
}

# ---- 自检 ----
check() {
  init_detect
  cfg_init
  pass=0; fail=0; warns=0
  pad() {
    _s="$1"
    _b=$(printf '%s' "$_s" | wc -c | tr -d ' ')
    _c=$(printf '%s' "$_s" | wc -m | tr -d ' ')
    # 中文按 2 列估算: 显示宽度 = 字符数 + 多字节字符数
    _w=$(( _c + (_b - _c) / 2 ))
    _n=$(( 14 - _w ))
    printf '%s' "$_s"
    while [ "$_n" -gt 0 ]; do printf ' '; _n=$(( _n - 1 )); done
  }
  good() { pass=$((pass+1));  printf '  %s%s%s%s\n' "$(pad "$1")" "$G" "$2" "$N"; }
  bad()  { fail=$((fail+1));  printf '  %s%s%s%s\n' "$(pad "$1")" "$R" "$2" "$N"; }
  soft() { warns=$((warns+1)); printf '  %s%s%s%s\n' "$(pad "$1")" "$Y" "$2" "$N"; }

  hr
  echo "  tunc 自检"
  hr

  # 1 二进制
  if [ -f "$BINARY" ]; then
    if elf_check "$BINARY"; then
      good "二进制" "$BINARY"
      printf '  %-12s %s\n' "" "$("$BINARY" --version 2>/dev/null | head -1)"
    else
      bad "二进制" "$BINARY 不是有效的 ELF"
    fi
  else
    bad "二进制" "缺失: $BINARY"
  fi

  # 2 后端
  printf '  %-12s %s\n' "服务后端" "$(init_name)"

  # 3 服务状态
  if is_running; then
    pid=$(svc_pid)
    good "服务状态" "运行中${pid:+ (pid $pid)}"
  else
    bad "服务状态" "已停止"
  fi

  # 4 自启
  if is_enabled; then good "开机自启" "已启用"; else soft "开机自启" "未启用"; fi

  # 5 配置校验(真实调用二进制)
  if cfg_validate; then
    good "配置文件" "protocol=$(proto_show "$(cfg_get protocol 2>/dev/null || echo auto)") ha=$(cfg_get ha-connections 2>/dev/null || echo -) loglevel=$(cfg_get loglevel 2>/dev/null || echo -)"
    if [ -n "$CFG_WARN" ]; then
      soft "字段检查" "有未识别字段"
      printf '%s\n' "$CFG_WARN" | sed 's/^/               /'
    else
      good "字段检查" "全部被识别"
    fi
  else
    bad "配置文件" "校验失败"
    printf '%s\n' "$CFG_ERR" | sed 's/^/               /'
  fi

  # 6 模式 / 凭据
  if [ "$(get_mode)" = "quick" ]; then
    q=$(quick_public_url)
    if [ -n "$q" ]; then good "模式" "快速隧道 -> $q"; else soft "模式" "快速隧道 (未抓到地址)"; fi
  else
    if cred_ready; then
      good "模式" "命名隧道 (credentials: $(cfg_get tunnel))"
    elif [ -s "$TOKEN_FILE" ]; then
      good "模式" "命名隧道 (Token)"
      if token_check "$(cat "$TOKEN_FILE")"; then
        good "Token 格式" "可解析 (a/t/s 齐全)"
      else
        soft "Token 格式" "无法解析为 JSON, 请确认粘贴完整"
      fi
    else
      bad "模式" "命名隧道, 但缺少 Token / credentials"
    fi
  fi

  # 7 ingress
  cnt=$(ingress_count)
  if [ "$cnt" -gt 0 ]; then
    good "ingress" "$cnt 条规则"
  else
    soft "ingress" "无本地规则 (Token 模式正常)"
  fi

  # 8 DNS
  if command -v nslookup >/dev/null 2>&1; then
    nslookup region1.v2.argotunnel.com >/dev/null 2>&1 && good "DNS" "region1.v2.argotunnel.com 可解析" || bad "DNS" "region1.v2.argotunnel.com 解析失败"
  elif command -v getent >/dev/null 2>&1; then
    getent hosts region1.v2.argotunnel.com >/dev/null 2>&1 && good "DNS" "region1.v2.argotunnel.com 可解析" || bad "DNS" "解析失败"
  else
    soft "DNS" "缺少 nslookup/getent, 跳过"
  fi

  # 9 出网
  if command -v curl >/dev/null 2>&1; then
    if curl -fsS --max-time 8 -o /dev/null https://api.cloudflare.com/client/v4/ips 2>/dev/null; then
      good "出网" "api.cloudflare.com:443 可达"
    else
      bad "出网" "api.cloudflare.com:443 不可达"
    fi
  fi

  # 10 边缘连接
  reg=""
  case "$INIT" in
    systemd) reg=$(journalctl -u "$SVC" -n 300 --no-pager 2>/dev/null | grep -c 'Registered tunnel connection') ;;
    *) [ -f "$LOG_FILE" ] && reg=$(tail -n 300 "$LOG_FILE" 2>/dev/null | grep -c 'Registered tunnel connection') ;;
  esac
  case "$reg" in ''|*[!0-9]*) reg=0 ;; esac
  if [ "$reg" -gt 0 ]; then
    good "边缘连接" "最近日志已注册 $reg 条连接"
  else
    soft "边缘连接" "最近日志未发现注册记录 (可能刚启动)"
  fi

  # 11 最近错误 (只算 ERR 级别, WRN 里的 error= 不算)
  err=""
  case "$INIT" in
    systemd) err=$(journalctl -u "$SVC" -n 200 --no-pager 2>/dev/null | grep -E ' ERR ' | tail -3) ;;
    *) [ -f "$LOG_FILE" ] && err=$(tail -n 200 "$LOG_FILE" 2>/dev/null | grep -E ' ERR ' | tail -3) ;;
  esac
  if [ -z "$err" ]; then
    good "最近错误" "无"
  else
    soft "最近错误" "$(printf '%s\n' "$err" | grep -c .) 条"
    printf '%s\n' "$err" | sed 's/^/               /'
  fi

  hr
  printf '  通过 %s%d%s   警告 %s%d%s   失败 %s%d%s\n' "$G" "$pass" "$N" "$Y" "$warns" "$N" "$R" "$fail" "$N"
  hr
  return 0
}

# ---- 卸载 ----
do_uninstall() {
  need_root uninstall
  if [ -t 0 ]; then
    printf '确认卸载 tunc (二进制+服务, 配置默认保留)? [y/N]: '
    read -r yn
    case "$yn" in y*|Y*) ;; *) echo "已取消"; return 0 ;; esac
  fi

  init_detect
  is_running && svc_stop
  case "$INIT" in
    systemd)
      run_svc systemctl disable "$SVC" >/dev/null 2>&1
      rm -f "$UNIT_FILE"
      run_svc systemctl daemon-reload 2>/dev/null ;;
    openrc)
      run_svc rc-service "$SVC" stop >/dev/null 2>&1
      run_svc rc-update del "$SVC" default 2>/dev/null
      rm -f "$RC_FILE" ;;
    supervisord)
      sup_daemon_up && { sup_ctl stop "$SVC" >/dev/null 2>&1; sup_ctl remove "$SVC" >/dev/null 2>&1; }
      f=$(sup_conf_file 2>/dev/null) || f=""
      [ -n "$f" ] && rm -f "$f"
      sup_daemon_up && { sup_ctl reread >/dev/null 2>&1; sup_ctl update >/dev/null 2>&1; } ;;
  esac
  # 清掉其它后端残留
  rm -f "$UNIT_FILE" "$RC_FILE"
  f=$(sup_conf_file 2>/dev/null) || f=""
  [ -n "$f" ] && rm -f "$f"
  rm -f "$BINARY" "$VERSION_FILE" "$PID_FILE"
  rmdir "$(dirname "$BINARY")" 2>/dev/null
  rm -f "$ROOT/usr/local/bin/tunc"
  if [ -t 0 ]; then
    printf '同时删除配置和 Token (%s)? [y/N]: ' "$ETC_DIR"
    read -r yn2
    case "$yn2" in y*|Y*) rm -rf "$ETC_DIR"; ok "已删除 $ETC_DIR" ;; *) echo "配置已保留: $ETC_DIR" ;; esac
  else
    echo "配置已保留: $ETC_DIR"
  fi
  ok "tunc 已卸载"
}

# ---- 状态 ----
show_status() {
  init_detect
  cfg_init
  echo "init 系统 : $(init_name)"
  if is_running; then
    pid=$(svc_pid)
    printf '%s服务状态 : 运行中%s%s\n' "$G" "${pid:+ (pid $pid)}" "$N"
  else
    printf '%s服务状态 : 已停止%s\n' "$R" "$N"
  fi
  if is_enabled; then
    printf '开机自启 : %s已启用%s\n' "$G" "$N"
  else
    printf '开机自启 : %s未启用%s\n' "$Y" "$N"
  fi
  if [ "$(get_mode)" = "quick" ]; then
    echo "模式     : quick (快速隧道)"
    q=$(quick_public_url 2>/dev/null || true)
    echo "隧道地址 : ${q:-(未抓到, 见日志)}"
    echo "目标服务 : $(cat "$QUICK_TARGET_FILE" 2>/dev/null || echo -)"
  else
    if cred_ready; then
      echo "模式     : named (credentials)"
      echo "Tunnel   : $(cfg_get tunnel)"
      echo "凭据文件 : $(cfg_get credentials-file)"
    else
      echo "模式     : named (token)"
    fi
  fi
  echo "协议     : $(proto_show "$(cfg_get protocol 2>/dev/null || echo auto)")"
  echo "HA 连接  : $(cfg_get ha-connections 2>/dev/null || echo -)"
  echo "edge IP  : $(edgeip_show "$(cfg_get edge-ip-version 2>/dev/null || echo auto)")"
  echo "重试     : $(cfg_get retries 2>/dev/null || echo -)"
  echo "优雅关闭 : $(cfg_get grace-period 2>/dev/null || echo -)"
  echo "日志级别 : $(cfg_get loglevel 2>/dev/null || echo -)"
  echo "ingress  : $(ingress_count) 条规则"
  echo "metrics  : $(cfg_get metrics 2>/dev/null || echo 未启用)"
  echo "pidfile  : $(cfg_get pidfile 2>/dev/null || echo 未启用)"
  echo "Token    : $(token_masked)"
  echo "配置文件 : $CFG"
  case "$INIT" in
    systemd) echo "日志     : journalctl -u tunc" ;;
    *)       echo "日志     : $LOG_FILE" ;;
  esac
  if [ -f "$BINARY" ]; then
    size=$(du -k "$BINARY" 2>/dev/null | cut -f1)
    echo "二进制   : $BINARY (${size}KB)"
  else
    printf '%s二进制   : 缺失!%s\n' "$R" "$N"
  fi
  [ -f "$VERSION_FILE" ] && echo "构建     : $(cat "$VERSION_FILE")"
  return 0
}

# ---- 切换后端 ----
init_switch() {
  need_root init
  want="${1:-}"
  if [ -z "$want" ]; then
    echo "当前后端: $(init_name)"
    echo "可用后端:"
    [ -n "$ROOT" ] || { [ -d /run/systemd/system ] && echo "  systemd"; }
    [ -n "$ROOT" ] || { command -v rc-service >/dev/null 2>&1 && echo "  openrc"; }
    sup_main_conf >/dev/null 2>&1 && echo "  supervisord"
    echo "  none"
    printf '切换到 [systemd/openrc/supervisord/none]: '
    read -r want
  fi
  case "$want" in
    systemd|openrc|supervisord|none) ;;
    *) die "后端只能是 systemd / openrc / supervisord / none" ;;
  esac
  case "$want" in
    systemd)
      [ -n "$ROOT" ] || { [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; } || die "本机没有 systemd" ;;
    openrc)
      [ -n "$ROOT" ] || command -v rc-service >/dev/null 2>&1 || die "本机没有 OpenRC" ;;
    supervisord)
      sup_main_conf >/dev/null 2>&1 || die "本机没有 supervisord (apk add supervisor / apt install supervisor)" ;;
  esac

  was_run=0; is_running && was_run=1
  was_en=0;  is_enabled && was_en=1
  [ "$was_run" = "1" ] && svc_stop

  old="$INIT"
  remove_unit "$want"

  mkdir -p "$ETC_DIR"
  printf '%s' "$want" > "$BACKEND_FILE"
  INIT="$want"
  unit_write
  ok "服务后端: $(init_name)  (原: $old)"

  [ "$was_en" = "1" ] && autostart on >/dev/null 2>&1 && ok "已恢复开机自启"
  [ "$was_run" = "1" ] && { svc_start && ok "服务已启动"; }
  return 0
}

# ---- 菜单 ----
menu() {
  while :; do
    init_detect
    cfg_init
    if is_running; then st="${G}● 运行中${N}"; else st="${R}○ 已停止${N}"; fi
    if is_enabled; then en="${G}开${N}"; else en="${Y}关${N}"; fi
    if [ "$(get_mode)" = "quick" ]; then md="${B}quick${N}"; else md="named"; fi
    hr
    printf "  Cloudflare Tunnel 管理菜单  ${DIM}[%s]${N}\n" "$(init_name)"
    printf "  服务: %b   自启: %b   模式: %b   协议: %s   HA: %s\n" \
      "$st" "$en" "$md" \
      "$(proto_show "$(cfg_get protocol 2>/dev/null || echo auto)")" \
      "$(cfg_get ha-connections 2>/dev/null || echo -)"
    printf "  edge-ip: %s   ingress: %s 条   Token: %s\n" \
      "$(edgeip_show "$(cfg_get edge-ip-version 2>/dev/null || echo auto)")" \
      "$(ingress_count)" "$(token_masked)"
    hr
    cat <<'MENU'
   1. 启动服务          2. 停止服务          3. 重启服务
   4. 运行状态          5. 实时日志          6. 最近日志(50 行)
   7. 设置 Token        8. 安装 credentials  9. 快速隧道模式
  10. 切回命名隧道     11. 协议 auto/quic/h2 12. HA 连接数
  13. 日志级别         14. 开机自启 开/关    15. 查看配置
  16. 编辑配置         17. 自检              18. 更新二进制
  19. 卸载            20. ingress 规则管理  21. 高级参数
   0. 退出
MENU
    hr
    printf '请选择 [0-21]: '
    read -r c || { echo; exit 0; }
    case "$c" in
      1)  svc_start ;;
      2)  svc_stop ;;
      3)  svc_restart ;;
      4)  show_status ;;
      5)  log_follow ;;
      6)  log_tail 50 ;;
      7)  token_set "" ;;
      8)  credentials_menu ;;
      9)  mode_quick "" ;;
      10) mode_named ;;
      11) set_protocol "" ;;
      12) set_ha "" ;;
      13) set_loglevel "" ;;
      14) if is_enabled; then autostart off; else autostart on; fi ;;
      15) config_show ;;
      16) config_edit ;;
      17) check ;;
      18) do_update ;;
      19) do_uninstall && exit 0 ;;
      20) ingress_menu ;;
      21) advanced_menu ;;
      0|q|Q) exit 0 ;;
      *) warn "无效选择" ;;
    esac
    printf '\n按回车返回菜单...'
    read -r _ || exit 0
    printf '%s[2J%s[H' "$ESC" "$ESC"
  done
}

# 高级参数二级菜单
advanced_menu() {
  while :; do
    hr
    echo "  高级参数 (全部写入 config.yml)"
    hr
    printf '  edge-ip-version : %s\n' "$(edgeip_show "$(cfg_get edge-ip-version 2>/dev/null || echo auto)")"
    printf '  retries         : %s\n' "$(cfg_get retries 2>/dev/null || echo -)"
    printf '  grace-period    : %s\n' "$(cfg_get grace-period 2>/dev/null || echo -)"
    printf '  metrics         : %s\n' "$(cfg_get metrics 2>/dev/null || echo 未启用)"
    printf '  pidfile         : %s\n' "$(cfg_get pidfile 2>/dev/null || echo 未启用)"
    printf '  logfile         : %s\n' "$(cfg_get logfile 2>/dev/null || echo 未启用)"
    printf '  no-autoupdate   : %s\n' "$(cfg_get no-autoupdate 2>/dev/null || echo 未设置)"
    printf '  originRequest   : %s\n' "$([ -n "$(cfg_get connectTimeout originRequest 2>/dev/null)" ] && echo 已配置 || echo 未配置)"
    printf '  warp-routing    : %s\n' "$(blk_bounds warp-routing >/dev/null 2>&1 && echo 已启用 || echo 未启用)"
    hr
    cat <<'ADV'
   1. edge-ip-version (auto/4/6)   2. retries
   3. grace-period                 4. metrics 监听地址
   5. pidfile                      6. logfile
   7. no-autoupdate 开/关          8. originRequest 参数
   9. warp-routing 开/关          10. ingress 规则管理
   0. 返回
ADV
    hr
    printf '请选择 [0-10]: '
    read -r c || return 0
    case "$c" in
      1) set_edgeip "" ;;
      2) set_retries "" ;;
      3) set_grace "" ;;
      4) set_metrics "" ;;
      5) set_pidfile "" ;;
      6) set_logfile "" ;;
      7) if [ "$(cfg_get no-autoupdate 2>/dev/null)" = "true" ]; then set_noautoupdate off; else set_noautoupdate on; fi ;;
      8) origin_menu ;;
      9) if blk_bounds warp-routing >/dev/null 2>&1; then set_warp off; else set_warp on; fi ;;
      10) ingress_menu ;;
      0|q|Q) return 0 ;;
      *) warn "无效选择" ;;
    esac
    printf '\n按回车继续...'
    read -r _ || return 0
  done
}

origin_menu() {
  while :; do
    hr
    echo "  originRequest (源站默认参数)"
    hr
    for k in connectTimeout tlsTimeout tcpKeepAlive keepAliveTimeout keepAliveConnections noTLSVerify httpHostHeader originServerName http2Origin disableChunkedEncoding matchSNItoHost; do
      v=$(cfg_get "$k" originRequest 2>/dev/null)
      printf '  %-24s %s\n' "$k" "${v:--}"
    done
    hr
    cat <<'OR'
   1. connectTimeout          2. tlsTimeout
   3. tcpKeepAlive            4. keepAliveTimeout
   5. keepAliveConnections    6. noTLSVerify
   7. httpHostHeader          8. originServerName
   9. http2Origin            10. disableChunkedEncoding
  11. matchSNItoHost         12. 清空全部 originRequest
   0. 返回
OR
    hr
    printf '请选择 [0-12]: '
    read -r c || return 0
    case "$c" in
      1) set_origin connectTimeout "" ;;
      2) set_origin tlsTimeout "" ;;
      3) set_origin tcpKeepAlive "" ;;
      4) set_origin keepAliveTimeout "" ;;
      5) set_origin keepAliveConnections "" ;;
      6) set_origin noTLSVerify "" ;;
      7) set_origin httpHostHeader "" ;;
      8) set_origin originServerName "" ;;
      9) set_origin http2Origin "" ;;
      10) set_origin disableChunkedEncoding "" ;;
      11) set_origin matchSNItoHost "" ;;
      12) cfg_block_del originRequest; ok "originRequest 已清空"; apply_restart ;;
      0|q|Q) return 0 ;;
      *) warn "无效选择" ;;
    esac
    printf '\n按回车继续...'
    read -r _ || return 0
  done
}

# ---- 帮助 ----
usage() {
  cat <<USAGE
tunc — Cloudflare Tunnel 管理器 (v$MGR_VER)

用法:
  tunc                  进入交互式管理菜单
  tunc start|stop|restart|status   服务控制
  tunc log [N]          查看最近 N 行日志 (默认 50)
  tunc logf             实时滚动日志
  tunc token [TOKEN]    设置/修改 Tunnel Token
  tunc autostart on|off 开机自启 开/关
  tunc mode named|quick [URL]      切换命名隧道 / 快速隧道
  tunc credentials [JSON]          安装 credentials 文件
  tunc ingress                     ingress 规则管理菜单
  tunc ingress list|add|del|check|test
                        list           列出规则
                        add H [P] SVC  添加规则 (H=hostname, P=path 可省)
                        del N          删除第 N 条
                        check          校验
                        test URL       测试 URL 命中哪条
  tunc protocol [auto|quic|h2]     设置协议
  tunc ha [N]           设置 HA 连接数 (1-16)
  tunc loglevel [LEVEL] 设置日志级别
  tunc edge-ip [auto|4|6]          设置边缘 IP 版本
  tunc retries [N]      设置重试次数
  tunc grace [DUR]      设置优雅关闭等待 (如 30s)
  tunc metrics [ADDR|off]          设置 metrics 监听地址
  tunc pidfile [PATH|off]          设置 PID 文件
  tunc logfile [PATH|off]          设置日志文件
  tunc origin [K [V]]   originRequest 参数 (无参进入菜单)
  tunc warp on|off      warp-routing 私有网络
  tunc config [show|edit|check]    查看 / 编辑 / 校验配置
  tunc get KEY [SECTION]           读取配置值
  tunc set KEY VALUE [SECTION]     写入配置值
  tunc check            自检
  tunc init [BACKEND]   切换服务后端 (systemd/openrc/supervisord/none)
  tunc update           重新下载二进制
  tunc run [args...]    直接运行二进制 (透传参数)
  tunc tunnel <子命令>  原生 tunnel 子命令
  tunc version          显示版本信息
  tunc uninstall        卸载
  tunc help             本帮助

所有运行时参数都写在 $CFG
改完后用 tunc config check 校验, tunc restart 生效。
USAGE
}

version() {
  echo "管理器   : tunc v$MGR_VER"
  echo "后端     : $(init_name)"
  echo "架构     : $(uname -m)"
  [ -f "$VERSION_FILE" ] && echo "二进制   : $(cat "$VERSION_FILE")"
  [ -f "$BINARY" ] && echo "路径     : $BINARY"
  command -v sha256sum >/dev/null 2>&1 && [ -f "$BINARY" ] && \
    echo "SHA256   : $(sha256sum "$BINARY" | cut -c1-16)..."
}

# ---- 入口分发 ----
cmd="${1:-menu}"

case "$cmd" in
  start|stop|restart|token|autostart|update|uninstall|init|mode|protocol|ha|loglevel|credentials|edge-ip|retries|grace|metrics|pidfile|logfile|origin|warp|set|ingress)
    if [ -z "$ROOT" ] && [ "$(id -u)" != "0" ] && command -v sudo >/dev/null 2>&1; then
      exec sudo sh "$0" "$@"
    fi
    ;;
esac

case "$cmd" in
  menu)      menu ;;
  start)     need_root start; svc_start ;;
  stop)      need_root stop; svc_stop ;;
  restart)   need_root restart; svc_restart ;;
  status)    show_status ;;
  log)       shift; log_tail "${1:-50}" ;;
  logf)      log_follow ;;
  token)     shift; token_set "${1:-}" ;;
  autostart) shift; autostart "${1:-}" ;;
  mode)      shift
             case "${1:-}" in
               quick) shift; mode_quick "${1:-}" ;;
               named) mode_named ;;
               *) echo "当前模式: $(get_mode)"; echo "用法: tunc mode named|quick [URL]" ;;
             esac ;;
  credentials) shift
             if [ $# -gt 0 ]; then cred_install_file "$1"; else credentials_menu; fi ;;
  ingress)   shift
             case "${1:-menu}" in
               list)   cfg_init; ingress_list ;;
               add)    shift; ingress_add "${1:-}" "${2:-}" "${3:-}"; ingress_validate ;;
               del)    shift; ingress_del "${1:-}"; ingress_validate ;;
               check)  cfg_init; ingress_validate ;;
               test)   shift; cfg_init; ingress_test "${1:-}" ;;
               menu|"") cfg_init; ingress_menu ;;
               *)      die "用法: tunc ingress [list|add|del|check|test]" ;;
             esac ;;
  protocol)  shift; set_protocol "${1:-}" ;;
  ha)        shift; set_ha "${1:-}" ;;
  loglevel)  shift; set_loglevel "${1:-}" ;;
  edge-ip)   shift; set_edgeip "${1:-}" ;;
  retries)   shift; set_retries "${1:-}" ;;
  grace)     shift; set_grace "${1:-}" ;;
  metrics)   shift; set_metrics "${1:-}" ;;
  pidfile)   shift; set_pidfile "${1:-}" ;;
  logfile)   shift; set_logfile "${1:-}" ;;
  origin)    shift
             if [ $# -eq 0 ]; then origin_menu
             elif [ $# -eq 1 ]; then set_origin "$1" ""
             else set_origin "$1" "$2"; fi ;;
  warp)      shift; set_warp "${1:-}" ;;
  get)       shift; cfg_init; cfg_get "${1:-}" "${2:-}" || die "未找到键: ${1:-}" ;;
  set)       shift; cfg_init
             [ $# -ge 2 ] || die "用法: tunc set KEY VALUE [SECTION]"
             cfg_set "$1" "$2" "${3:-}"; ok "$1 = $2"; apply_restart ;;
  config)    shift
             case "${1:-show}" in
               edit)  config_edit ;;
               check) cfg_init
                      if cfg_validate; then
                        ok "配置校验通过"
                        if [ -n "$CFG_WARN" ]; then
                          warn "有未识别的字段:"
                          printf '%s\n' "$CFG_WARN" | sed 's/^/  /'
                        fi
                      else
                        warn "配置有问题:"; printf '%s\n' "$CFG_ERR" | sed 's/^/  /'; exit 1
                      fi
                      exit 0 ;;
               *)     config_show ;;
             esac ;;
  check)     check ;;
  init)      shift; init_switch "${1:-}" ;;
  update)    need_root update; do_update ;;
  run)       shift; exec "$BINARY" tunnel --no-autoupdate run "$@" ;;
  # 把原生子命令透传给二进制
  tunnel|login|create|route|vnet|list|ready|info|delete|cleanup|diag|proxy-dns)
             exec "$BINARY" "$@" ;;
  version|-v|--version) version ;;
  uninstall) do_uninstall ;;
  help|-h|--help) usage ;;
  *)         usage; echo; die "未知命令: $cmd" ;;
esac

__TUNC_MANAGER_EMBED__
  chmod 755 "$BIN_LINK"
}


# ---------- 主流程 ----------
if [ "$DO_UNINSTALL" = "1" ]; then
  if [ -x "$BIN_LINK" ]; then
    TUNC_ROOT="$R" "$BIN_LINK" uninstall
  else
    printf '未找到 %s, 无需卸载\n' "$BIN_LINK"
  fi
  exit 0
fi

if [ -z "$R" ] && [ "$(id -u)" != "0" ]; then
  if command -v sudo >/dev/null 2>&1; then
    exec sudo sh "$0" "$@"
  fi
  die "安装需要 root 权限"
fi

init_detect
ARCH=$(arch_detect)
CF_ARCH=$(cf_arch_map "$ARCH")

# 保留已安装的后端选择, 除非显式 --init 覆盖
if [ -z "$WANT_INIT" ] && [ -s "$ETC/backend" ]; then
  _prev=$(cat "$ETC/backend" 2>/dev/null)
  case "$_prev" in
    systemd|openrc|supervisord|none) INIT_MODE="$_prev" ;;
  esac
fi
[ -n "$WANT_INIT" ] && INIT_MODE="$WANT_INIT"

cat <<BANNER

  ┌─────────────────────────────────────────────┐
  │   tunc v$SCRIPT_VER · Cloudflare Tunnel 安装 │
  │   官方 cloudflared
  └─────────────────────────────────────────────┘
  架构: $ARCH ($CF_ARCH)    后端: $INIT_MODE    下载源: $BASE_URL

BANNER

# 已在运行则先停
if [ "$INIT_MODE" = "systemd" ] && systemctl is-active --quiet "$SVC" 2>/dev/null; then
  warn "检测到旧版本服务正在运行, 先停止..."
  run_svc systemctl stop "$SVC" 2>/dev/null
elif [ "$INIT_MODE" = "openrc" ] && rc-service "$SVC" status >/dev/null 2>&1; then
  warn "检测到旧版本服务正在运行, 先停止..."
  run_svc rc-service "$SVC" stop 2>/dev/null
fi

# 1. 目录
mkdir -p "$LIB_DIR" "$ETC" "$(dirname "$BIN_LINK")" "$(dirname "$LOG_FILE")"

# 2. 下载二进制
echo "下载二进制: $BASE_URL/cloudflared-linux-${CF_ARCH} ..."
TMP_DL="$LIB_DIR/.tunc.download.$$"
fetch "$BASE_URL/cloudflared-linux-${CF_ARCH}" "$TMP_DL" || { rm -f "$TMP_DL"; die "下载失败: $BASE_URL/cloudflared-linux-${CF_ARCH}"; }
elf_check "$TMP_DL" || { rm -f "$TMP_DL"; die "下载内容不是有效的 ELF 二进制"; }
chmod 755 "$TMP_DL"
mv -f "$TMP_DL" "$LIB_DIR/tunc"
date -u "+%Y%m%d-%H%M build $ARCH" > "$VERSION_FILE" 2>/dev/null || true
ok "二进制已安装: $LIB_DIR/tunc ($("$LIB_DIR/tunc" --version 2>/dev/null | head -1))"

# 3. Token
if [ -n "$TOKEN" ]; then
  printf '%s' "$TOKEN" > "$TOKEN_FILE"; chmod 600 "$TOKEN_FILE"
  ok "Token 已写入 (来自 --token 参数)"
elif [ -s "$TOKEN_FILE" ]; then
  ok "沿用已有 Token: $TOKEN_FILE"
elif [ -t 0 ]; then
  printf '请输入 Tunnel Token (留空跳过, 之后可用 tunc token 设置): '
  read -r TOKEN
  if [ -n "$TOKEN" ]; then
    printf '%s' "$TOKEN" > "$TOKEN_FILE"; chmod 600 "$TOKEN_FILE"
    ok "Token 已写入"
  fi
else
  warn "未提供 Token (非交互模式)。安装后运行: sudo tunc token"
fi

# 4. 管理器
write_manager
[ -x "$BIN_LINK" ] || die "管理器写入失败 ($BIN_LINK) —— 安装中止"
ok "管理命令已注册: $BIN_LINK"

# 5. 初始化(写配置 + 服务定义)
TUNC_ROOT="$R" "$BIN_LINK" init "$INIT_MODE" >/dev/null || die "服务后端初始化失败: $INIT_MODE"
ok "服务定义已写入 (后端: $INIT_MODE)"

# 6. Token 落到 config.yml (token-file), 保证配置与文件一致
if [ -s "$TOKEN_FILE" ]; then
  TUNC_ROOT="$R" "$BIN_LINK" token "$(cat "$TOKEN_FILE")" >/dev/null 2>&1 || true
fi

# 7. 快速隧道模式
if [ -n "$QUICK_URL" ]; then
  TUNC_ROOT="$R" "$BIN_LINK" mode quick "$QUICK_URL" >/dev/null 2>&1 && ok "快速隧道目标: $QUICK_URL"
fi

# 8. 自启
if [ "$INIT_MODE" != "none" ]; then
  TUNC_ROOT="$R" "$BIN_LINK" autostart on >/dev/null 2>&1 && ok "开机自启: 已启用"
fi

# 9. 启动
START_OK=0
if [ "$NO_START" = "1" ]; then
  warn "按 --no-start 要求, 暂不启动。之后运行: sudo tunc start"
else
  if [ -s "$TOKEN_FILE" ] || [ -n "$QUICK_URL" ]; then
    if TUNC_ROOT="$R" "$BIN_LINK" start >/dev/null 2>&1; then
      ok "服务已启动"
      START_OK=1
    else
      warn "服务启动失败, 请运行 tunc status / tunc log 查看"
    fi
  else
    warn "缺少 Token, 服务暂不启动。运行 sudo tunc token 设置后自动重启"
  fi
fi

if [ "$START_OK" = "1" ] && [ -n "$QUICK_URL" ]; then
  sleep 8
  TUNC_ROOT="$R" "$BIN_LINK" status 2>/dev/null | grep -E '隧道地址' || true
fi

# 10. 摘要
case "$INIT_MODE" in
  systemd) LOG_HINT="journalctl -u tunc -f" ;;
  *)       LOG_HINT="$LOG_FILE" ;;
esac
cat <<SUMMARY

  安装完成 ✔
  ----------------------------------------
  管理入口 : tunc          (直接回车进交互菜单)
  服务后端 : $INIT_MODE
  配置文件 : $ETC/config.yml   ← 所有参数都在这里
  手动控制 : tunc start | stop | restart | status
  日志     : tunc log | tunc logf     [$LOG_HINT]
  Token    : tunc token <TOKEN>
  模式     : tunc mode named | tunc mode quick <URL>
  参数     : tunc protocol | ha | loglevel | edge-ip | retries | grace
  高级     : tunc metrics | pidfile | logfile | origin | warp
  ingress  : tunc ingress [list|add|del|check|test]
  配置     : tunc config [show|edit|check]
  自启开关 : tunc autostart on | off
  自检     : tunc check
  切换后端 : tunc init supervisord
  更新     : tunc update
  卸载     : tunc uninstall
  ----------------------------------------
SUMMARY
