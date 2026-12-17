#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
app-panel.py — 低内存容器一体化面板（由 app-low-mem.py 扩展而来）

功能：
  1. 自动安装并启动 SSH 服务（sshd → dropbear 回退）+ cloudflared 隧道（原脚本全部能力）
  2. Web 管理面板：应用保活管理 / 端口自动发现 / SSH 公钥与 Cloudflare Token 配置
  3. 网页终端（WebSocket + 登录 shell，参照 ttyd 的协议设计）+ 文件管理（浏览/编辑/上传/下载/压缩解压）
  4. 纯标准库实现（零第三方依赖），单文件自包含，低内存友好；终端前端 xterm.js 从静态资源端点或公共 CDN 懒加载

环境变量：
  PORT / SERVER_PORT   Web 面板端口（默认 3000，被占用自动 +1，最多尝试 10 次）
  ENABLE_WEB           是否启用 Web 面板（默认 true）
  ENABLE_SSH           是否启用 SSH/隧道安装（默认 true；仅调试时可关）
  ENABLE_TUNNEL        是否自动映射外网端口（cloudflared 隧道，默认 true；false/0/no/off 关闭）
  ENABLE_PORT_AUTODETECT 端口来源开关（默认 true；true=优先平台 PORT/SERVER_PORT、被占用自动 +1；
                           false=忽略平台 PORT，固定用 WEB_PORT_VALUE 设定端口，供 CF 隧道访问不暴露公网）
  PANEL_PASSWORD       Web 面板访问密码（设置后启用 Basic Auth，建议公网部署时配置）
  SSH_PUBLIC_KEY       SSH 公钥（优先级最高）
  CLOUDFLARED_TOKEN    cloudflared 隧道 Token（优先级最高）
  SSH_PORT             SSH 监听端口（默认 2022）
                       登录用哪个用户名以启动日志为准：dropbear 只认系统真实的用户表，/etc/passwd 只读的
                       平台以 root 运行时能登录的就是 root（公钥会同时写进它的家目录）
  APPS_CONFIG_FILE     应用列表持久化路径（默认 <主目录>/.panel/apps.json）
  PANEL_HOME           容器主目录覆盖（默认 /home/container）
  ENABLE_TERMINAL      是否启用网页终端（默认 true；终端就是登录 shell，公网部署务必设 PANEL_PASSWORD）
  ENABLE_FILES         是否启用文件管理（默认 true）
  FM_ROOT              文件管理可访问的根目录（默认容器主目录，界面里显示为 /；"/" = 整个文件系统）
  WEB_ASSETS_BASE      前端静态资源（xterm.js）的自有端点，布局 <base>/xterm/<版本>/…（留空 = 只用公共 CDN）

API 一览（详见 Web 面板）：
  GET    /api/status                     系统信息 + 服务状态 + 端口 + 应用列表
  POST   /api/term                       签发终端一次性门票 {ticket}
  GET    /api/ws?ticket=…                网页终端（WebSocket；也可直接带 Basic 头握手）
  GET    /api/term/http?ticket=&cols=&rows=[&cwd=]  网页终端的 HTTP 流通道（网关不认 WebSocket 时网页会自动改走它：
                                                   响应是一段不结束的字节流，帧格式同 WebSocket；配合下面几个 POST）
  POST   /api/term/http/{in|resize|ctrl|close}?sid=…  HTTP 流通道下发按键 / 改窗口 / 暂停恢复·心跳 / 关闭
  GET    /api/files?path=                列目录（含磁盘用量）
  GET    /api/files/raw?path=[&download=1][&token=…]  读取/下载文件（目录和多项选中走 token，边压边发成 zip）
  PUT    /api/files/raw?path=            保存文件内容（不存在则创建；请求体即文件内容）
  POST   /api/files/upload?path=&name=   上传文件（请求体即文件内容，流式落盘）
  POST   /api/files/token {path} 或 {paths}  签发下载一次性门票，返回可直接打开的 {url} 和文件名
  POST   /api/files/{mkdir|rename|copy|delete|chmod|compress|extract|pull}  见各自实现处的注释
        （文件接口里的 path 一律是文件管理里的路径：以 / 开头、相对 FM_ROOT，/x = 根目录下的 x，出不了根目录；
          终端首帧的 cwd 也按这个规则，此外也认容器里真实存在的绝对路径）
  GET    /api/ports                      对外监听的 TCP 端口（解析 /proc/net/tcp*）
  GET    /api/apps                       应用列表
  POST   /api/apps                       添加应用 {name, command, cwd?, enabled?, autostart?, max_retries?}
  PUT    /api/apps/{id}                  更新应用属性
  DELETE /api/apps/{id}                  删除应用（终止进程）
  POST   /api/apps/{id}/start|stop|restart
  GET    /api/apps/{id}/logs?tail=200    应用日志（尾部 N 行）
  GET    /api/config                     当前公钥 / Token 配置
  POST   /api/config/ssh-key             {value} 保存公钥并写入 authorized_keys
  POST   /api/config/cloudflared-token   {value} 保存 Token 并重启隧道
"""
import base64
import collections
import errno
import glob
import gzip
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import platform
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote, unquote

try:
    import fcntl, select, termios      # 仅 POSIX 有：缺了只是没有网页终端，面板其余功能照常
except ImportError:
    fcntl = select = termios = None

# ══════════════ 硬编码默认值（可被环境变量 / Web 界面覆盖）══════════════
# 用法：想硬编码就直接改下面的值（占位符文本记得替换）；留占位符/空 = 只用环境变量或 Web 配置
# 优先级：环境变量 > Web 界面配置 > 这里的硬编码值
SSH_PUBLIC_KEY_VALUE    = "在这里粘贴你的SSH公钥"            # ← 环境变量 SSH_PUBLIC_KEY
CLOUDFLARED_TOKEN_VALUE = "在这里粘贴你的cloudflared_token"   # ← 环境变量 CLOUDFLARED_TOKEN
WEB_PORT_VALUE          = 3000        # ← Web 面板固定端口（ENABLE_PORT_AUTODETECT=False 时使用，改这里即可换端口）
ENABLE_WEB_VALUE        = True        # ← 环境变量 ENABLE_WEB（false/0/no 关闭）
ENABLE_SSH_VALUE        = True        # ← 环境变量 ENABLE_SSH（false/0/no 关闭）
ENABLE_TUNNEL_VALUE     = True        # ← 环境变量 ENABLE_TUNNEL（false/0/no 关闭自动外网端口映射）
ENABLE_PORT_AUTODETECT_VALUE = True    # ← 端口来源开关（True=优先平台注入的 PORT，缺省用 WEB_PORT_VALUE）
PANEL_PASSWORD_VALUE    = ""          # ← 环境变量 PANEL_PASSWORD（空 = 启动时随机生成并打印到日志）
SSH_PORT_VALUE          = 2022        # ← 环境变量 SSH_PORT
APPS_CONFIG_FILE_VALUE  = ""          # ← 环境变量 APPS_CONFIG_FILE（空 = <主目录>/.panel/apps.json）
PANEL_HOME_VALUE        = ""          # ← 环境变量 PANEL_HOME（空 = /home/container）
# ── 自有静态二进制下载端点（自编译的 musl/glibc 全静态 dropbear 全家桶）──
# 端点布局：<base>/<arch>/<文件>，arch ∈ amd64 | amd64-musl | arm64 | arm64-musl
# 留空 = 完全关闭这条快路，回到原来的 Debian .deb 拆包
STATIC_TOOLBOX_BASE_VALUE = "https://toolbox.msv.kdns.fr/bin"   # ← 环境变量 STATIC_TOOLBOX_BASE
# True  = 静态端点优先：拿到就直接用，跳过 Debian 拆包（快、不依赖任何动态库）
# False = 仍然先走 Debian 拆包（OpenSSH+SFTP），静态只当兜底
PREFER_STATIC_VALUE       = True                                # ← 环境变量 PREFER_STATIC
# ── 网页终端 / 文件管理 ──
# 终端就是本容器的登录 shell，等于把 shell 直接开在面板密码后面：公网部署务必把 PANEL_PASSWORD 设成强密码
ENABLE_TERMINAL_VALUE = True        # ← 环境变量 ENABLE_TERMINAL（网页终端；false/0/no/off 关闭）
ENABLE_FILES_VALUE    = True        # ← 环境变量 ENABLE_FILES（文件管理；false/0/no/off 关闭）
FM_ROOT_VALUE         = ""          # ← 环境变量 FM_ROOT（文件管理能访问的根目录；空 = 容器主目录，"/" = 整个文件系统）
# 终端前端 xterm.js 的自有静态端点（和 STATIC_TOOLBOX_BASE 同一套做法，面板因此不用内嵌 300KB 的 JS）：
# 布局 <base>/xterm/<版本>/{xterm.js,xterm.css,addon-fit.js,addon-web-links.js,addon-unicode11.js}
# 留空 = 只从公共 CDN（jsDelivr → unpkg）加载；自有端点打不开时也会自动顺着回退
WEB_ASSETS_BASE_VALUE = "https://toolbox.msv.kdns.fr/web"   # ← 环境变量 WEB_ASSETS_BASE

def _placeholder(v):
    """判断值是否为未填写的占位符"""
    return (not v) or ("在这里粘贴" in v)

# ══════════════ 路径与环境 ══════════════
HOME      = os.environ.get("PANEL_HOME") or PANEL_HOME_VALUE or "/home/container"
BIN       = os.path.join(HOME, "bin")
LIB       = os.path.join(HOME, "lib")
SSH_DIR   = os.path.join(HOME, ".ssh")
ETC_PASSWD = "/etc/passwd"   # 真实用户表（不走 nss_wrapper）：静态 dropbear 只认这张表
ETC_SHELLS = "/etc/shells"   # dropbear 只放行这里面列出的登录 shell
PROC_STATUS = "/proc/self/status"   # Linux 进程的能力集在这上面
PKG_DIR   = os.path.join(HOME, ".pkg")
PANEL_DIR = os.path.join(HOME, ".panel")
LOG_DIR   = os.path.join(PANEL_DIR, "logs")
APPS_FILE   = os.environ.get("APPS_CONFIG_FILE") or APPS_CONFIG_FILE_VALUE or os.path.join(PANEL_DIR, "apps.json")
CREDS_FILE  = os.path.join(PANEL_DIR, "creds.json")
SSHD      = os.path.join(BIN, "sshd")
KEYGEN    = os.path.join(BIN, "ssh-keygen")
DB_G      = os.path.join(BIN, "dropbear-glibc")
DB_KEY    = os.path.join(BIN, "dropbearkey")
SSHD_CFG  = os.path.join(SSH_DIR, "sshd_config")
CFD_BIN   = os.path.join(BIN, "cloudflared")

DEBIAN_MIRROR = "https://deb.debian.org/debian"
CFD_RELEASE   = "https://github.com/cloudflare/cloudflared/releases/latest/download"

DEB_SONAME_MAP = {
    "libz.so.1":           ["zlib1g"],
    "libwrap.so.0":        ["libwrap0"],
    "libtomcrypt.so.1":    ["libtomcrypt1"],
    "libtommath.so.1":     ["libtommath1"],
    "libcrypt.so.1":       ["libcrypt1"],
    "libpam.so.0":         ["libpam0g"],
    "libgcc_s.so.1":       ["libgcc-s1"],
    "libcrypto.so.3":      ["libssl3t64", "libssl3"],
    "libssl.so.3":         ["libssl3t64", "libssl3"],
    "libselinux.so.1":     ["libselinux1"],
    "libpcre2-8.so.0":     ["libpcre2-8-0"],
    "libffi.so.8":         ["libffi8"],
    "libaudit.so.1":       ["libaudit1"],
    "libcap-ng.so.0":      ["libcap-ng0"],
    "libgssapi_krb5.so.2": ["libgssapi-krb5-2"],
    "libkrb5.so.3":        ["libkrb5-3"],
    "libk5crypto.so.3":    ["libk5crypto3"],
    "libkrb5support.so.0": ["libkrb5support0"],
    "libcom_err.so.2":     ["libcom-err2"],
    "libkeyutils.so.1":    ["libkeyutils1"],
}

def _env_flag(name, default=True):
    v = os.environ.get(name)
    if v is None or not str(v).strip():
        return default
    return str(v).strip().lower() not in ("0", "false", "no", "off")

def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default

ENABLE_WEB       = _env_flag("ENABLE_WEB", ENABLE_WEB_VALUE)
ENABLE_SSH       = _env_flag("ENABLE_SSH", ENABLE_SSH_VALUE)
ENABLE_TUNNEL    = _env_flag("ENABLE_TUNNEL", ENABLE_TUNNEL_VALUE)   # 自动外网端口映射（cloudflared 隧道）开关
# 端口来源开关 ENABLE_PORT_AUTODETECT：
#   True（默认）→ 优先用平台注入的 PORT/SERVER_PORT（被占用自动 +1，适合容器平台把面板映射到公网）
#   False       → 忽略平台 PORT，固定使用 WEB_PORT_VALUE 设定的端口（面板不暴露平台公网映射，用 CF 隧道访问）
ENABLE_PORT_AUTODETECT = _env_flag("ENABLE_PORT_AUTODETECT", ENABLE_PORT_AUTODETECT_VALUE)
WEB_PORT_DEFAULT   = (_env_int("PORT", _env_int("SERVER_PORT", WEB_PORT_VALUE))
                      if ENABLE_PORT_AUTODETECT else WEB_PORT_VALUE)
SSH_PORT           = _env_int("SSH_PORT", SSH_PORT_VALUE)
PANEL_PASSWORD   = (os.environ.get("PANEL_PASSWORD") or PANEL_PASSWORD_VALUE or "").strip()
PANEL_PASSWORD_GENERATED = False
if not PANEL_PASSWORD and _env_flag("PANEL_PASSWORD_AUTO", True):
    # 公网部署必须鉴权：没给密码就每次启动随机生成一个，打到日志里（面板日志/平台日志可见）
    PANEL_PASSWORD = base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
    PANEL_PASSWORD_GENERATED = True
# 静态工具箱端点（自有 CDN）：拿到就跳过 Debian 拆包
STATIC_TOOLBOX_BASE = (os.environ.get("STATIC_TOOLBOX_BASE") or STATIC_TOOLBOX_BASE_VALUE or "").rstrip("/")
PREFER_STATIC       = _env_flag("PREFER_STATIC", PREFER_STATIC_VALUE)
ENABLE_TERMINAL     = _env_flag("ENABLE_TERMINAL", ENABLE_TERMINAL_VALUE) and termios is not None
ENABLE_FILES        = _env_flag("ENABLE_FILES", ENABLE_FILES_VALUE)
FM_ROOT             = os.path.realpath(os.environ.get("FM_ROOT") or FM_ROOT_VALUE or HOME).rstrip("/") or "/"
WEB_ASSETS_BASE     = (os.environ.get("WEB_ASSETS_BASE") or WEB_ASSETS_BASE_VALUE or "").rstrip("/")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("panel")

# 运行期全局状态
SSH_STATE    = {"proc": None, "mode": ""}
# 「重启 SSH」接口（Web 线程）和主循环的巡检互斥：拉起进程的那两秒里 SSH_STATE["proc"] 是空的，
# 不互斥的话巡检会跟着再拉一个（端口已被占，必然失败），还会把接口拉起的那个进程从记录里冲掉
SSH_RESTART_LOCK = threading.Lock()
TUNNEL_STATE = {"proc": None, "token": ""}
WEB_STATE    = {"port": None, "thread": None}
WEB_PORT_OVERRIDE = None     # 由 creds.json / 环境变量指定的固定端口（CF 隧道用）
APP_MANAGER  = None          # main() 中实例化
USING_STATIC = False         # 是否走了自有端点的静态二进制（决定要不要 nss_wrapper）
CONFIG       = None          # main() 中实例化
NSS_CONFIG   = None          # nss_wrapper 配置（供 sshd_config SetEnv 注入登录会话）
ARCH         = platform.machine().lower()
DEB_ARCH     = "amd64" if ("x86" in ARCH or "amd" in ARCH) else "arm64"
SUITE        = "trixie"
DB_S       = os.path.join(BIN, "dropbear-static")
DBK_S      = os.path.join(BIN, "dropbearkey-static")
SFTP_S     = os.path.join(BIN, "sftp-server")

def is_musl():
    """检测 musl (Alpine) 环境"""
    if glob.glob("/lib/ld-musl-*.so.*"):
        return True
    try:
        with open("/proc/self/maps") as f:
            return "musl" in f.read()
    except OSError:
        return False

START_TS     = time.time()
# ==================== Part 1: SSH 组件安装（原 app-low-mem.py 逻辑）====================
def is_elf(path):
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False

def run(cmd, check=True, quiet=False):
    log.info(f"[执行] {cmd}")
    try:
        r = subprocess.run(cmd, shell=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL if quiet else None,
                           stderr=subprocess.DEVNULL if quiet else None,
                           timeout=180)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"命令超时(180s): {cmd}")
    if check and r.returncode != 0:
        log.info(f"命令失败，返回码 {r.returncode}")
        raise RuntimeError(f"命令失败 rc={r.returncode}: {cmd}")
    return r

# ---------- 新增流式下载（替代原 http_get） ----------
def download_file(url, path):
    """流式下载文件到本地，不一次性读入内存"""
    log.info(f"[下载] {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "Wget/1.21"})
    with urllib.request.urlopen(req, timeout=120) as r, open(path, "wb") as f:
        shutil.copyfileobj(r, f)
    return path

def untar(src, dest):
    os.makedirs(dest, exist_ok=True)
    with tarfile.open(src, "r:*") as tf:
        try:
            tf.extractall(dest, filter="data")
        except TypeError:
            tf.extractall(dest)

# ---------------- 环境检测 ----------------
def detect_arch():
    m = platform.machine().lower()
    if m in ("aarch64", "arm64"):
        return "arm64", "arm64"
    if m in ("x86_64", "amd64"):
        return "x86_64", "amd64"
    raise RuntimeError(f"❌ 不支持的架构: {m}")

def debian_suite():
    try:
        with open("/etc/alpine-release") as f:
            return "Alpine " + f.read().strip()
    except OSError:
        pass
    if os.environ.get("DEBIAN_SUITE"):
        return os.environ["DEBIAN_SUITE"]
    try:
        for ln in open("/etc/os-release"):
            if ln.startswith("VERSION_CODENAME="):
                cn = ln.split("=", 1)[1].strip().strip('"')
                if cn:
                    return cn
    except OSError:
        pass
    return "trixie"

# ---------------- Debian .deb 索引流式解析 ----------------
def deb_index_stream(suite, arch):
    """流式获取 Packages.gz，逐包返回 block，避免全量缓存"""
    url = f"{DEBIAN_MIRROR}/dists/{suite}/main/binary-{arch}/Packages.gz"
    req = urllib.request.Request(url, headers={"User-Agent": "Wget/1.21"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        # 下载到临时文件，解压后逐行读取，删除临时文件
        temp_gz = os.path.join(PKG_DIR, "Packages.gz.tmp")
        try:
            with open(temp_gz, "wb") as f:
                shutil.copyfileobj(resp, f)
            with gzip.open(temp_gz, "rt", encoding="utf-8", errors="replace") as gz:
                block_lines = []
                for line in gz:
                    block_lines.append(line)
                    if line.strip() == "":
                        yield "".join(block_lines)
                        block_lines = []
                if block_lines:
                    yield "".join(block_lines)
        finally:
            # 调用方（deb_resolve）找到要的包就 return，本生成器在 yield 处被提前关闭：
            # 清理必须放在 finally 里，不然这十几 MB 会一直留在磁盘上
            if os.path.exists(temp_gz):
                os.remove(temp_gz)

def deb_resolve(suite, arch, pkg):
    for block in deb_index_stream(suite, arch):
        if f"Package: {pkg}" in block:
            for ln in block.splitlines():
                if ln.startswith("Filename: "):
                    return DEBIAN_MIRROR + "/" + ln[10:].strip()
    return None

# ---------------- 流式提取 .deb 中的 data.tar（避免内存爆炸） ----------------
def ar_extract_data(deb_path, dest):
    """从 ar 归档中提取 data.tar 并流式解压，不一次性读入内存"""
    os.makedirs(dest, exist_ok=True)
    with open(deb_path, "rb") as f:
        if f.read(8) != b"!<arch>\n":
            raise RuntimeError("❌ 不是合法的 .deb 文件")
        while True:
            hdr = f.read(60)
            if len(hdr) < 60:
                break
            name = hdr[:16].decode("ascii", "replace").strip()
            size = int(hdr[48:58].decode().strip())
            if name.rstrip("/").startswith("data.tar"):
                # 将 data.tar 部分流式写入临时文件，然后流式解压
                tmp_tar = os.path.join(dest, "data.tar.tmp")
                with open(tmp_tar, "wb") as out:
                    shutil.copyfileobj(f, out, length=1024*1024)  # 1MB buffer
                with tarfile.open(tmp_tar, "r:*") as tf:
                    try:
                        tf.extractall(dest, filter="data")
                    except TypeError:
                        tf.extractall(dest)
                os.remove(tmp_tar)
                return  # 只处理第一个 data.tar
            else:
                # 跳过其他成员（不读取到内存）
                f.seek(size, 1)   # 移动指针跳过 size 字节
                if size % 2:
                    f.read(1)     # 对齐
    raise RuntimeError("❌ .deb 中没有 data.tar 成员")

def deb_get(suite, arch, pkg, stage, optional=False):
    url = deb_resolve(suite, arch, pkg)
    if url is None:
        if optional:
            log.info(f" 仓库中找不到包 {pkg}，跳过")
            return False
        raise RuntimeError(f"❌ 仓库中找不到包: {pkg}")
    log.info(f"从 {url} 提取文件...")
    deb_path = os.path.join(PKG_DIR, f"{pkg}.deb")
    download_file(url, deb_path)                     # 流式下载
    if shutil.which("dpkg-deb"):
        run(f'dpkg-deb -x "{deb_path}" "{stage}"', quiet=True)
    else:
        ar_extract_data(deb_path, stage)
    os.remove(deb_path)                             # 提取后删除 deb
    return True

# ---------------- 库收集 / 依赖检查 ----------------
def harvest_libs(stage, dest):
    os.makedirs(dest, exist_ok=True)
    for pat in ("lib/*.so*", "lib64/*.so*", "usr/lib/*.so*",
                "usr/lib/*/*.so*", "usr/lib64/*.so*"):
        for src in glob.glob(os.path.join(stage, pat)):
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(dest, os.path.basename(src)))

def ldd_missing(binary, env):
    try:
        p = subprocess.run(["ldd", binary], capture_output=True, text=True, env=env)
    except FileNotFoundError:
        return []
    out = []
    for ln in (p.stdout + "\n" + p.stderr).splitlines():
        if "not found" in ln:
            tok = ln.split("=>")[0].strip().split()[0]
            if ".so" in tok:
                out.append(tok)
        elif "Error loading shared library" in ln:
            tok = ln.split("library", 1)[1].split(":")[0].strip()
            if tok and ".so" in tok:
                out.append(tok)
    return out

def glibc_ensure_deps(suite, arch, stage):
    env = dict(os.environ, LD_LIBRARY_PATH=LIB)
    # 静态 dropbear 专用环境：容器里 /etc/passwd 的 uid 常与运行时 uid 不一致，
    # 且非 root 进程 chown pty 必然 EPERM —— 这两个都由我们打的 dropbear 补丁兜住，
    # 靠这个变量显式打开（不设 = 完全上游行为）
    static_env = dict(env, DROPBEAR_UID_RELAX="1")
    for _ in range(10):
        missing = []
        for b in sorted(os.listdir(BIN)):
            p = os.path.join(BIN, b)
            if os.path.isfile(p) and is_elf(p):
                for so in ldd_missing(p, env):
                    if so not in missing:
                        missing.append(so)
        if not missing:
            log.info(" 动态库依赖齐全")
            return True
        fixed = False
        for so in missing:
            log.warning(f" 缺少 {so}，尝试自动补齐...")
            for pkg in DEB_SONAME_MAP.get(so, []):
                if deb_get(suite, arch, pkg, stage, optional=True):
                    harvest_libs(stage, LIB)
                    fixed = True
                    break
        if not fixed:
            log.warning(f" 无法补齐依赖库: {', '.join(missing)}")
            return False
    return True

def glibc_check(names):
    env = dict(os.environ, LD_LIBRARY_PATH=LIB)
    # 静态 dropbear 专用环境：容器里 /etc/passwd 的 uid 常与运行时 uid 不一致，
    # 且非 root 进程 chown pty 必然 EPERM —— 这两个都由我们打的 dropbear 补丁兜住，
    # 靠这个变量显式打开（不设 = 完全上游行为）
    static_env = dict(env, DROPBEAR_UID_RELAX="1")
    for n in names:
        p = os.path.join(BIN, n)
        if not (os.path.isfile(p) and is_elf(p)):
            return False
        if ldd_missing(p, env):
            return False
    return True

# ---------------- 组件安装 ----------------
def grab_file(stage, name, dst):
    for root, _d, files in os.walk(stage):
        if name in files:
            src = os.path.join(root, name)
            if is_elf(src):
                shutil.copy2(src, dst)
                os.chmod(dst, 0o755)
                return True
    return False

# ---------------- 自有端点的全静态二进制（优先路径）----------------
def _static_target(disp):
    """端点里的架构目录名：amd64 / amd64-musl / arm64 / arm64-musl"""
    return disp + ("-musl" if is_musl() else "")


def fetch_static_toolbox(disp):
    """从自有端点拉全静态二进制，装成本脚本认的文件名。

    装什么：
      bin/dropbear-static   ← 端点 dropbear      （SSH 服务端，纯公钥登录）
      bin/dropbearkey-static← 端点 dropbearkey   （生成主机密钥）
      bin/busybox           ← 端点 busybox       （wget/tar/nc 等，顺手薅一只）
      bin/sftp-server       ← 端点 sftp-server   （端点里**有**才拉；没有就跳过，SFTP 不可用而已）

    返回 True 表示拿到了可用的静态 dropbear。**任何一步失败都只是 warning**，
    交给上层回退到原来的 Debian .deb 那条路，绝不因为端点挂了就起不来。
    """
    if not STATIC_TOOLBOX_BASE:
        return False
    tk = _static_target(disp)
    url_base = f"{STATIC_TOOLBOX_BASE}/{tk}"
    log.info("[静态工具箱] %s (目标 %s)", STATIC_TOOLBOX_BASE, tk)

    def _get(url):
        req = urllib.request.Request(url, headers={"User-Agent": "Wget/1.21"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception:
            pass
        try:
            # 环境里挂了 socks 代理而 urllib 不支持时，直连再试一次
            with urllib.request.build_opener(
                    urllib.request.ProxyHandler({})).open(req, timeout=120) as r:
                return r.read()
        except Exception:
            pass
        # 最后退回 curl / wget（能走 socks 代理，环境兼容性最好）
        tmp = os.path.join(PKG_DIR, ".static-dl")
        for cmd in (["curl", "-fsSL", "--retry", "3", "--connect-timeout", "15", "-o", tmp, url],
                    ["wget", "-q", "-T", "30", "-t", "3", "-O", tmp, url]):
            if not shutil.which(cmd[0]):
                continue
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
            if r.returncode == 0 and os.path.isfile(tmp):
                with open(tmp, "rb") as f:
                    blob = f.read()
                os.remove(tmp)
                return blob
        raise RuntimeError("三条下载路径都失败了: %s" % url)

    sums = {}
    try:
        for ln in _get(url_base + "/SHA256SUMS").decode("utf-8", "replace").splitlines():
            p = ln.split()
            if len(p) == 2:
                sums[os.path.basename(p[1])] = p[0]
        log.info("  清单 OK（%d 项）", len(sums))
    except Exception as e:
        log.warning("  拿不到 SHA256SUMS（%s），继续但不校验", e)

    plan = [("dropbear", DB_S), ("dropbearkey", DBK_S),
            ("busybox", os.path.join(BIN, "busybox"))]
    if "sftp-server" in sums:                      # 端点补上 sftp-server 后自动生效
        plan.append(("sftp-server", SFTP_S))

    ok = True
    for name, dst in plan:
        try:
            blob = _get(f"{url_base}/{name}")
            if name in sums:
                got = hashlib.sha256(blob).hexdigest()
                if got != sums[name]:
                    log.warning("  ✗ %s sha256 不匹配（期望 %s，实得 %s）",
                                name, sums[name][:12], got[:12])
                    if name in ("dropbear", "dropbearkey"):
                        ok = False
                    continue
            tmp = dst + ".tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
            os.replace(tmp, dst)
            os.chmod(dst, 0o755)
            log.info("  ✓ %-11s %8d 字节", name, len(blob))
        except Exception as e:
            log.warning("  ✗ %s 拉取失败: %s", name, e)
            if name in ("dropbear", "dropbearkey"):
                ok = False
    if ok and os.path.isfile(DB_S):
        log.info("[静态工具箱] 就绪")
        return True
    log.warning("[静态工具箱] 不可用（缺 dropbear/dropbearkey），回退 Debian 拆包")
    return False


def install_components(suite, arch):
    stage = os.path.join(PKG_DIR, "core")
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)

    # sshd：主服务端，内置 SFTP
    if not deb_get(suite, arch, "openssh-server", stage):
        raise RuntimeError("❌ 找不到 openssh-server 包")
    if not grab_file(stage, "sshd", SSHD):
        raise RuntimeError("❌ 包里没找到 sshd 二进制")
    log.info(" sshd 提取完成")

    # ssh-keygen：生成 OpenSSH 格式主机密钥（sshd 用）
    if deb_get(suite, arch, "openssh-client", stage, optional=True):
        grab_file(stage, "ssh-keygen", KEYGEN)
        log.info(" ssh-keygen 提取完成" if os.path.isfile(KEYGEN) else "⚠️ 包里没找到 ssh-keygen")

    # dropbear：回退服务端 + dropbearkey 生成 dropbear 用密钥
    if not deb_get(suite, arch, "dropbear-bin", stage, optional=True):
        if not deb_get(suite, arch, "dropbear", stage, optional=True):
            raise RuntimeError("❌ 找不到 dropbear-bin 包")
    ok = grab_file(stage, "dropbearkey", DB_KEY)
    grab_file(stage, "dropbear", DB_G)
    if not ok:
        raise RuntimeError("❌ 包里没找到 dropbearkey")
    log.info(" dropbearkey / dropbear(回退) 提取完成")

    harvest_libs(stage, LIB)

def glibc_nss_path(suite, arch, stage):
    hits = glob.glob(os.path.join(LIB, "libnss_wrapper*"))
    if hits:
        return hits[0]
    if deb_get(suite, arch, "libnss-wrapper", stage, optional=True):
        harvest_libs(stage, LIB)
        hits = glob.glob(os.path.join(LIB, "libnss_wrapper*"))
        if hits:
            return hits[0]
    return None

# ---------------- 用户表 ----------------
def ensure_passwd():
    uid, gid = os.getuid(), os.getgid()
    user = os.environ.get("USER") or "container"
    shell = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
    entry = f"{user}:x:{uid}:{gid}:{user}:{HOME}:{shell}"
    try:
        with open("/etc/passwd", "a+") as f:
            f.seek(0)
            content = f.read()
            if f"\n{user}:" not in content and not content.startswith(f"{user}:"):
                if content and not content.endswith("\n"):
                    f.write("\n")
                f.write(entry + "\n")
        log.info(f" 用户 {user} (uid {uid}) 已写入 /etc/passwd")
        return None
    except OSError:
        log.info(" /etc/passwd 不可写，使用 nss_wrapper")
    fake_pw = os.path.join(SSH_DIR, "passwd")
    fake_gr = os.path.join(SSH_DIR, "group")
    fake_sh = os.path.join(SSH_DIR, "shadow")
    with open(fake_pw, "w") as f:
        f.write(f"root:x:0:0:root:/root:{shell}\n{entry}\n")
    with open(fake_gr, "w") as f:
        f.write(f"root:x:0:\n{user}:x:{gid}:\n")
    with open(fake_sh, "w") as f:
        f.write(f"root:*:19000:0:99999:7:::\n{user}:*:19000:0:99999:7:::\n")
    return fake_pw, fake_gr, fake_sh

def real_passwd(name=None, uid=None):
    """直接解析 /etc/passwd 里的一条账号记录（不经过 nss_wrapper）：
    {"name","uid","gid","dir","shell"}，查不到返回 None"""
    try:
        with open(ETC_PASSWD) as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    for ln in lines:
        p = ln.split(":")
        if len(p) < 7 or not p[0]:
            continue
        try:
            puid, pgid = int(p[2]), int(p[3])
        except ValueError:
            continue
        if (name is not None and p[0] == name) or (name is None and puid == uid):
            return {"name": p[0], "uid": puid, "gid": pgid, "dir": p[5], "shell": p[6]}
    return None

def ssh_login_account():
    """dropbear 实际认的登录账号：(用户名, 读 authorized_keys 的家目录, 登录 shell, 说明)
    dropbear 只认系统真实的用户表，而面板进程的 uid / HOME 常常和它对不上：
      · USER 指定的名字在表里 → 就用它。非 root 且 uid 对不上时 dropbear（DROPBEAR_UID_RELAX）
        按运行时的 uid 登录、家目录取进程的 HOME；root 不放宽，家目录按用户表
      · USER 不在表里（/etc/passwd 只读的平台就是这样）→ 只能用表里 uid 和当前进程相同的账号，
        以 root 运行时就是 root，公钥得放进它的家目录
      · 两者都没有 → None，这个环境没人能登录"""
    user = os.environ.get("USER") or "container"
    me = real_passwd(name=user)
    if me is not None:
        if os.getuid() != 0 and me["uid"] != os.getuid() and os.environ.get("HOME"):
            return user, os.environ["HOME"], me["shell"], ""
        return user, me["dir"], me["shell"], ""
    same = real_passwd(uid=os.getuid())
    if same is None:
        return None
    return (same["name"], same["dir"], same["shell"],
            f"用户表里没有 {user} 这个账号，只能用 uid {os.getuid()} 对应的 {same['name']}")

def authorized_key_dirs():
    """authorized_keys 该写在哪些 .ssh 目录：面板自己的，加上 dropbear 真正去读的那个家目录的
    （两者通常是同一个；以 root 运行而面板主目录不在 /root 时就不是）"""
    dirs = [SSH_DIR]
    try:
        acct = ssh_login_account()
    except (OSError, ValueError):
        acct = None
    if acct and acct[1]:
        d = os.path.join(acct[1], ".ssh")
        if os.path.realpath(d) != os.path.realpath(SSH_DIR):
            dirs.append(d)
    return dirs

def ensure_login_shell(shell):
    """dropbear 只放行 /etc/shells 里列出的 shell。有的平台整个文件都没有，/bin/bash 这种正常的
    登录 shell 也会被判成无效。尽量把登录 shell 补进去（文件不存在就新建）；补不了返回 False"""
    if not shell:
        return True
    try:
        with open(ETC_SHELLS) as f:
            listed = [ln.strip() for ln in f]
    except OSError:
        listed = None
    if listed is not None and shell in listed:
        return True
    try:
        with open(ETC_SHELLS, "a") as f:
            if not listed:
                f.write("/bin/sh\n")
            f.write(shell + "\n")
    except OSError as e:
        log.warning("%s 里没有登录 shell %s，而且写不进去：%s", ETC_SHELLS, shell, e)
        return False
    log.info("登录 shell %s 已补进 %s", shell, ETC_SHELLS)
    return True

def root_lacks_cap(cap):
    """Linux：当前进程是不是 root、且没有指定编号的能力（受限容器里常见 CapEff=0）"""
    if os.getuid() != 0:
        return False
    try:
        with open(PROC_STATUS) as f:
            for ln in f:
                if ln.startswith("CapEff:"):
                    return not (int(ln.split()[1], 16) >> cap) & 1
    except (OSError, ValueError, IndexError):
        pass
    return False

def dropbear_is_platform_build():
    """静态 dropbear 是不是面板专用版：没有 CAP_SETGID 的 root 也能登录（补丁见 dropbear-platform/）"""
    try:
        with open(DB_S, "rb") as f:
            return b"CAP_SETGID" in f.read()
    except OSError:
        return False

# ---------------- 主机密钥 ----------------
def clean_stale(path):
    for p in (path, path + ".tmp", path + ".tmp.pub", path + ".pub"):
        if os.path.exists(p):
            os.remove(p)

def _keygen_cmd():
    """选可用的密钥生成工具：ssh-keygen > 静态 dropbearkey > glibc dropbearkey"""
    if os.path.isfile(KEYGEN) and glibc_check(["ssh-keygen"]):
        return KEYGEN
    for k in (DBK_S, DB_KEY):
        if os.path.isfile(k):
            return k
    return None


def make_sshd_hostkeys():
    """sshd 用 OpenSSH 格式密钥，优先 ssh-keygen 生成"""
    ed  = os.path.join(SSH_DIR, "ssh_host_ed25519_key")
    rsa = os.path.join(SSH_DIR, "ssh_host_rsa_key")
    if not os.path.isfile(SSHD):
        # 静态 dropbear 模式没有 sshd，不需要 OpenSSH 格式主机密钥；
        # 这里直接返回，避免 _keygen_cmd() 落到 dropbearkey 上（它不认 -q/-N）而抛异常
        log.info("无 sshd（静态 dropbear 模式），跳过 OpenSSH 格式主机密钥")
        return ed, rsa
    kg = _keygen_cmd()
    for t, path in (("ed25519", ed), ("rsa", rsa)):
        if os.path.exists(path):
            os.chmod(path, 0o600)
            continue
        clean_stale(path)
        tmp = path + ".tmp"
        if kg:
            run('"%s" -t %s -q -N "" -f "%s"' % (kg, t, tmp))
        else:
            log.warning("无可用密钥生成工具，跳过 %s hostkey", t)
            continue
        shutil.move(tmp, path)
        pub = tmp + ".pub"
        if os.path.exists(pub):
            os.remove(pub)
        os.chmod(path, 0o600)
    return ed, rsa


def make_dropbear_hostkeys():
    """dropbear 主机密钥；OpenSSH 格式密钥 dropbear 2022.83+ 可直接读取"""
    out = []
    kg = _keygen_cmd()
    if not kg:
        raise RuntimeError("无可用密钥生成工具 (ssh-keygen / dropbearkey)")
    for t in ("ed25519", "rsa"):
        p = os.path.join(SSH_DIR, "db_host_%s_key" % t)
        if not os.path.exists(p):
            if kg == KEYGEN:
                run('"%s" -t %s -N "" -f "%s"' % (kg, t, p), quiet=True)
            else:
                run('"%s" -t %s -f "%s"' % (kg, t, p), quiet=True)
        os.chmod(p, 0o600)
        out.append(p)
    return out


# ---------------- cloudflared ----------------
def ensure_cloudflared(disp):
    cfd = os.path.join(BIN, "cloudflared")
    if os.path.isfile(cfd) and os.path.getsize(cfd) > 10 * 1024 * 1024:
        return cfd
    name = {"arm64": "cloudflared-linux-arm64",
            "x86_64": "cloudflared-linux-amd64"}[disp]
    url = f"{CFD_RELEASE}/{name}"
    log.info(f"[下载] {url} （约 35-50MB，请稍等）")
    req = urllib.request.Request(url, headers={"User-Agent": "Wget/1.21"})
    with urllib.request.urlopen(req, timeout=600) as r, open(cfd, "wb") as f:
        shutil.copyfileobj(r, f)
    os.chmod(cfd, 0o755)
    log.info(f" cloudflared 下载完成 ({os.path.getsize(cfd) // 1024 // 1024}MB)")
    return cfd


# ==================== Part 2: 配置管理 ====================
class Config:
    """SSH 公钥 / cloudflared Token 配置解析：环境变量 > creds.json(Web配置) > 脚本内置"""
    def __init__(self):
        self.lock = threading.Lock()
        self._data = {}
        try:
            with open(CREDS_FILE) as f:
                d = json.load(f)
                if isinstance(d, dict):
                    self._data = d
        except Exception:
            pass

    def _save(self):
        tmp = CREDS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CREDS_FILE)

    def _resolve(self, env_key, file_key, hardcoded):
        v = (os.environ.get(env_key) or "").strip()
        if v and not _placeholder(v):
            return v, "环境变量"
        v = str(self._data.get(file_key) or "").strip()
        if v and not _placeholder(v):
            return v, "Web 配置"
        if hardcoded and not _placeholder(hardcoded):
            return hardcoded, "脚本内置"
        return "", "未设置"

    def ssh_public_key(self):
        return self._resolve("SSH_PUBLIC_KEY", "ssh_public_key", SSH_PUBLIC_KEY_VALUE)

    def cloudflared_token(self):
        # 平台注入的变量名各不相同：CLOUDFLARED_TOKEN / TUNNEL_TOKEN / CF_TOKEN / CLFL_TOKEN
        for k in ("CLOUDFLARED_TOKEN", "TUNNEL_TOKEN", "CF_TOKEN", "CLFL_TOKEN"):
            v = (os.environ.get(k) or "").strip()
            if v and not _placeholder(v):
                return v, "环境变量(%s)" % k
        return self._resolve("CLOUDFLARED_TOKEN", "cloudflared_token", CLOUDFLARED_TOKEN_VALUE)

    def web_port(self):
        """面板监听端口：环境变量 WEB_PORT > creds.json 的 web_port > None（走原来的逻辑）"""
        v = (os.environ.get("WEB_PORT") or "").strip() or str(self._data.get("web_port") or "").strip()
        try:
            p = int(v)
            return p if 1 <= p <= 65535 else None
        except (TypeError, ValueError):
            return None

    def port_autodetect(self):
        """端口来源：环境变量 ENABLE_PORT_AUTODETECT > creds.json 的 port_autodetect > None"""
        v = (os.environ.get("ENABLE_PORT_AUTODETECT") or "").strip() \
            or str(self._data.get("port_autodetect") or "").strip()
        if not v:
            return None
        return v.lower() not in ("0", "false", "no", "off")

    def set(self, file_key, value):
        with self.lock:
            self._data[file_key] = (value or "").strip()
            self._save()


def write_authorized_keys(pubkey, mode="append"):
    """把公钥写入 authorized_keys。mode: append=追加去重 / replace=整体覆盖

    面板自己的 ~/.ssh 和 dropbear 真正去读的家目录各写一份（见 authorized_key_dirs），
    这样换公钥时两边始终一致。返回面板自己那份的路径。"""
    lines = [ln.strip() for ln in (pubkey or "").splitlines() if ln.strip()]
    ak = os.path.join(SSH_DIR, "authorized_keys")
    for d in authorized_key_dirs():
        mine = d == SSH_DIR
        try:
            os.makedirs(d, exist_ok=True)
            os.chmod(d, 0o700)
            path = os.path.join(d, "authorized_keys")
            if mode == "replace":
                with open(path, "w") as f:
                    f.write("\n".join(lines) + ("\n" if lines else ""))
            else:
                existing = ""
                if os.path.exists(path):
                    with open(path) as f:
                        existing = f.read()
                add = [ln for ln in lines if ln not in existing]
                if add:
                    with open(path, "a") as f:
                        f.write("\n".join(add) + "\n")
            os.chmod(path, 0o600)
        except OSError as e:
            if mine:
                raise
            log.warning("公钥写不进 %s：%s", d, e)
    return ak

# ==================== Part 3: 端口发现（解析 /proc/net/tcp*）====================
_SOCK_RE = re.compile(r"socket:\[(\d+)\]")

def _read_proc_listeners():
    """返回 {inode: (proto, port)}，仅 LISTEN 且监听 0.0.0.0 / :: 的 socket"""
    out = {}
    for path, proto in (("/proc/net/tcp", "tcp"), ("/proc/net/tcp6", "tcp6")):
        try:
            with open(path) as f:
                next(f)
                for line in f:
                    p = line.split()
                    if len(p) < 10 or p[3] != "0A":
                        continue
                    ip_hex, port_hex = p[1].rsplit(":", 1)
                    if proto == "tcp" and ip_hex != "00000000":
                        continue
                    if proto == "tcp6" and set(ip_hex.lower()) != {"0"}:
                        continue
                    out[p[9]] = (proto, int(port_hex, 16))
        except (OSError, StopIteration, ValueError):
            continue
    return out

def _proc_maps():
    """返回 (pid→(comm,cmdline), pid→ppid)"""
    procs, ppids = {}, {}
    for d in glob.glob("/proc/[0-9]*"):
        pid = os.path.basename(d)
        try:
            with open(os.path.join(d, "stat"), "rb") as f:
                st = f.read().decode("utf-8", "replace")
            rest = st.rsplit(")", 1)[1].split()
            ppids[pid] = rest[1]
        except (OSError, IndexError):
            pass
        try:
            with open(os.path.join(d, "comm")) as f:
                name = f.read().strip()
            try:
                with open(os.path.join(d, "cmdline"), "rb") as f:
                    cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            except OSError:
                cmd = name
            procs[pid] = (name, cmd)
        except OSError:
            continue
    return procs, ppids

def get_listening_ports():
    """对外监听的 TCP 端口 + 进程识别 + 类别标注"""
    listeners = _read_proc_listeners()
    if not listeners:
        return []
    procs, ppids = _proc_maps()
    inode_owner = {}
    for d in glob.glob("/proc/[0-9]*"):
        pid = os.path.basename(d)
        fdd = os.path.join(d, "fd")
        try:
            fds = os.listdir(fdd)
        except OSError:
            continue
        for fd in fds:
            try:
                tgt = os.readlink(os.path.join(fdd, fd))
            except OSError:
                continue
            m = _SOCK_RE.match(tgt)
            if m and m.group(1) in listeners:
                inode_owner.setdefault(m.group(1), pid)
    # 管理 app 的 pid → 名称（含子进程向上溯源）
    app_pids = {}
    if APP_MANAGER:
        for a in APP_MANAGER.list():
            if a.get("pid"):
                app_pids[str(a["pid"])] = a["name"]

    def label_of(pid, port):
        cur, depth = pid, 12
        while cur and depth:
            if cur == str(os.getpid()):
                return "Web 面板"
            if cur in app_pids:
                return "应用·" + app_pids[cur]
            nm = procs.get(cur, ("", ""))[0]
            if nm.startswith(("sshd", "dropbear")):
                return "SSH 服务"
            if nm.startswith("cloudflared"):
                return "cloudflared 隧道"
            cur = ppids.get(cur)
            depth -= 1
        if port == SSH_PORT:
            return "SSH 服务"
        return ""

    rows = {}
    for inode, (proto, port) in listeners.items():
        pid = inode_owner.get(inode)
        name, cmd = procs.get(pid, ("unknown", ""))
        rows[(port, proto)] = {
            "port": port, "proto": proto,
            "pid": int(pid) if pid else None,
            "process": name, "cmdline": cmd[:120],
            "label": label_of(pid, port),
        }
    return [rows[k] for k in sorted(rows, key=lambda x: (x[0], x[1]))]

# ==================== Part 4: 应用保活管理 ====================
class AppManager:
    """用户应用的生命周期管理：持久化 + 启停 + 崩溃自动重启（指数退避）"""
    PERSIST_KEYS = ("id", "name", "command", "cwd", "enabled",
                    "autostart", "max_retries", "restarts", "created_at")

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.apps = {}
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
            for item in (data if isinstance(data, list) else []):
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                a = self._defaults()
                a.update(item)
                self.apps[a["id"]] = a
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("读取应用配置失败: %s", e)

    def _save(self):
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        data = [{k: a.get(k) for k in self.PERSIST_KEYS} for a in self.apps.values()]
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    @staticmethod
    def _defaults():
        return {
            "id": str(uuid.uuid4()), "name": "", "command": "", "cwd": None,
            "enabled": True, "autostart": True, "max_retries": 0,
            "restarts": 0,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            # ---- 运行期字段（不持久化）----
            "proc": None, "_fails": 0, "_next_retry": 0.0,
            "_user_stopped": False, "_started_at": 0.0,
            "_status": "stopped", "last_exit": None,
        }

    # ---------- 查询 ----------
    def list(self):
        with self.lock:
            out = []
            for a in self.apps.values():
                p = a.get("proc")
                running = bool(p and p.poll() is None)
                out.append({
                    "id": a["id"], "name": a["name"], "command": a["command"],
                    "cwd": a.get("cwd") or HOME,
                    "enabled": bool(a["enabled"]), "autostart": bool(a["autostart"]),
                    "max_retries": int(a.get("max_retries") or 0),
                    "restarts": a.get("restarts", 0),
                    "created_at": a.get("created_at"),
                    "last_exit": a.get("last_exit"),
                    "running": running,
                    "pid": p.pid if running else None,
                    "status": a.get("_status", ""),
                })
            out.sort(key=lambda x: x["created_at"])
            return out

    def get(self, app_id):
        return self.apps.get(app_id)

    def running_pids(self):
        out = {}
        for a in self.apps.values():
            p = a.get("proc")
            if p and p.poll() is None:
                out[p.pid] = a["name"]
        return out

    # ---------- 增删改 ----------
    def add(self, name, command, cwd=None, enabled=True,
            autostart=True, max_retries=0):
        command = (command or "").strip()
        if not command:
            raise ValueError("command 不能为空")
        a = self._defaults()
        a["name"] = (name or "").strip() or "app-" + time.strftime("%H%M%S")
        a["command"] = command
        a["cwd"] = (cwd or "").strip() or None
        a["enabled"] = bool(enabled)
        a["autostart"] = bool(autostart)
        a["max_retries"] = max(0, int(max_retries or 0))
        with self.lock:
            self.apps[a["id"]] = a
            self._save()
        if a["enabled"]:
            self.start(a["id"])
        return a["id"]

    def update(self, app_id, fields):
        with self.lock:
            a = self.apps.get(app_id)
            if not a:
                raise KeyError("应用不存在")
            for k in ("name", "command", "cwd"):
                if k in fields:
                    v = fields[k]
                    v = (v or "").strip() if isinstance(v, str) else v
                    if k == "command" and not v:
                        raise ValueError("command 不能为空")
                    a[k] = v or (None if k == "cwd" else v)
            for k in ("enabled", "autostart"):
                if k in fields:
                    a[k] = bool(fields[k])
            if "max_retries" in fields:
                a["max_retries"] = max(0, int(fields["max_retries"] or 0))
            cmd_changed = ("command" in fields) or ("cwd" in fields)
            p = a.get("proc")
            running = bool(p and p.poll() is None)
            if not a["enabled"]:
                self._kill(a)
            elif cmd_changed and running:
                self._kill(a)
                self._spawn(a)
            elif a["enabled"] and not running and not a.get("_user_stopped"):
                self._spawn(a)
            self._save()

    def delete(self, app_id):
        with self.lock:
            a = self.apps.pop(app_id, None)
            if not a:
                raise KeyError("应用不存在")
            self._kill(a)
            self._save()

    # ---------- 进程启停 ----------
    def _log_path(self, app_id):
        return os.path.join(LOG_DIR, app_id + ".log")

    def _open_log(self, a):
        path = self._log_path(a["id"])
        try:
            if os.path.getsize(path) > 5 * 1024 * 1024:   # 超 5MB 截断保留尾部 1MB
                with open(path, "rb") as f:
                    f.seek(-1024 * 1024, 2)
                    tail = f.read()
                with open(path, "wb") as f:
                    f.write(b"[log truncated]\n" + tail)
        except OSError:
            pass
        try:
            return open(path, "ab")
        except OSError:
            return subprocess.DEVNULL

    def _spawn(self, a):
        """实际拉起进程（调用方需持有锁）"""
        p = a.get("proc")
        if p and p.poll() is None:
            return
        lf = self._open_log(a)
        try:
            a["proc"] = subprocess.Popen(
                a["command"], shell=True,
                cwd=a.get("cwd") or HOME,
                stdout=lf, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True)
            a["_user_stopped"] = False
            a["_started_at"] = time.time()
            a["_status"] = "running"
            a["last_exit"] = None
            log.info("[app:%s] 已启动 (pid %s)", a["name"], a["proc"].pid)
        except Exception as e:
            a["proc"] = None
            a["_status"] = "启动失败: %s" % e
            a["last_exit"] = -1
            log.error("[app:%s] 启动失败: %s", a["name"], e)
        finally:
            if lf is not subprocess.DEVNULL:
                lf.close()

    def _kill(self, a):
        """终止进程组（调用方需持有锁）"""
        p = a.get("proc")
        a["proc"] = None
        if not p or p.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                p.terminate()
            except OSError:
                pass
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    p.kill()
                except OSError:
                    pass
        a["_status"] = "stopped"

    def start(self, app_id):
        with self.lock:
            a = self.apps.get(app_id)
            if not a:
                raise KeyError("应用不存在")
            a["_user_stopped"] = False
            a["_fails"] = 0
            a["_next_retry"] = 0.0
            self._spawn(a)

    def stop(self, app_id):
        with self.lock:
            a = self.apps.get(app_id)
            if not a:
                raise KeyError("应用不存在")
            a["_user_stopped"] = True
            self._kill(a)

    def restart(self, app_id):
        self.stop(app_id)
        self.start(app_id)

    def stop_all(self):
        with self.lock:
            for a in self.apps.values():
                a["_user_stopped"] = True
                self._kill(a)

    def autostart_all(self):
        for a in self.list():
            if a["enabled"] and a["autostart"]:
                try:
                    self.start(a["id"])
                except Exception as e:
                    log.warning("[app:%s] 自启失败: %s", a["name"], e)

    # ---------- 保活监控 ----------
    def monitor_loop(self, stop_event, interval=5):
        while not stop_event.wait(interval):
            try:
                self._check_once()
            except Exception as e:
                log.warning("应用监控异常: %s", e)

    def _check_once(self):
        with self.lock:
            for a in self.apps.values():
                if not a["enabled"]:
                    continue
                p = a.get("proc")
                if p and p.poll() is None:
                    a["_status"] = "running"
                    continue
                if a.get("_user_stopped"):
                    continue
                if p is not None:                     # 刚刚退出
                    a["last_exit"] = p.returncode
                    a["proc"] = None
                    ran = time.time() - a.get("_started_at", 0)
                    if ran > 120:                     # 稳定跑过 2 分钟后崩溃 → 重新计数
                        a["_fails"] = 0
                    a["_fails"] = int(a.get("_fails", 0)) + 1
                    log.warning("[app:%s] 进程退出 (code=%s, 连续第 %s 次)",
                                a["name"], p.returncode, a["_fails"])
                max_r = int(a.get("max_retries") or 0)
                if max_r and a["_fails"] > max_r:
                    a["_status"] = "已达重试上限，等待手动启动"
                    continue
                now = time.time()
                if now < a.get("_next_retry", 0):
                    a["_status"] = "等待重启"
                    continue
                delay = min(300, 5 * (2 ** min(a["_fails"], 6)))   # 5s→300s 退避
                a["_next_retry"] = now + delay
                a["restarts"] = int(a.get("restarts", 0)) + 1
                log.info("[app:%s] 自动重启 (第 %s 次, 退避 %ss)",
                         a["name"], a["restarts"], delay)
                self._spawn(a)

    # ---------- 日志 ----------
    def logs(self, app_id, tail=200):
        a = self.apps.get(app_id)
        if not a:
            raise KeyError("应用不存在")
        path = self._log_path(app_id)
        try:
            with open(path, "rb") as f:
                data = f.read()[-256 * 1024:]
            lines = data.decode("utf-8", "replace").splitlines()
            return "\n".join(lines[-max(1, min(tail, 2000)):])
        except OSError:
            return ""

# ==================== Part 5: Web 服务与 API ====================
RE_APP      = re.compile(r"^/api/apps/([\w-]+)$")
RE_APP_ACT  = re.compile(r"^/api/apps/([\w-]+)/(start|stop|restart)$")
RE_APP_LOGS = re.compile(r"^/api/apps/([\w-]+)/logs$")
RE_SVC_RESTART = re.compile(r"^/api/services/(ssh|tunnel)/restart$")
RE_FS_ACT      = re.compile(r"^/api/files/(mkdir|rename|copy|delete|chmod|compress|extract|pull)$")
RE_TERM_HTTP   = re.compile(r"^/api/term/http/(in|resize|ctrl|close)$")

def _fs_on():
    """文件管理被 ENABLE_FILES=false 关掉时，相关接口一律 404"""
    if not ENABLE_FILES:
        raise KeyError("not found")

def _fm_guard_root(p):
    """文件管理的根目录本身不许移动/删除（里面随便动）。按 normpath 后的字面比较，防止尾斜杠之类的写法绕过。"""
    if os.path.normpath(p) == FM_ROOT:
        raise PermissionError("不能对文件管理根目录本身做这个操作")

def _mask(v):
    if not v:
        return ""
    if len(v) <= 12:
        return v[:2] + "****"
    return v[:6] + "…" + v[-4:] + "（长度 %d）" % len(v)

def _svc_alive(key):
    p = key.get("proc")
    return bool(p and p.poll() is None)


# ══════════════ OpenRC 托管（本镜像里 sshd / tunc 由 OpenRC supervise-daemon 监督）══════════════
OPENRC_MODE = os.path.isdir("/run/openrc") and bool(shutil.which("rc-service"))


def _rc(*args, timeout=20):
    """跑 rc-service / rc-update，返回 (rc, 输出文本)"""
    try:
        r = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return 1, str(e)


def rc_active(svc):
    if not OPENRC_MODE:
        return False
    rc, out = _rc("rc-service", svc, "status")
    if rc == 0:
        return True
    # supervise-daemon 托管时，进程活着但状态文件可能落后；用 pid 再确认一次
    try:
        r = subprocess.run(["rc-service", svc, "status"], capture_output=True, text=True, timeout=10)
        return "started" in (r.stdout + r.stderr)
    except Exception:
        return False


def rc_pid(svc):
    """supervise-daemon 的 pid（/run/supervise-<svc>.pid）；子进程是它的孩子"""
    for path in ("/run/supervise-%s.pid" % svc, "/run/%s.pid" % svc):
        try:
            with open(path) as f:
                pid = int(f.read().strip())
            os.kill(pid, 0)
            return pid
        except Exception:
            continue
    return None


def rc_ctl(svc, act):
    """act: start|stop|restart —— 等它稳定一下，返回是否在跑"""
    if not OPENRC_MODE:
        return False
    _rc("rc-service", svc, act, timeout=30)
    for _ in range(8):
        if rc_active(svc):
            return True
        time.sleep(0.5)
    return rc_active(svc)


def rc_log_path(svc):
    return "/var/log/%s.log" % svc


def _svc_running(key, svc=None):
    """OpenRC 托管看 rc-service；否则看我们自己的 Popen"""
    if OPENRC_MODE and svc:
        return rc_active(svc)
    return _svc_alive(key)

def build_status():
    try:
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = time.time() - START_TS
    try:
        mi = {}
        with open("/proc/meminfo") as f:
            for ln in f:
                k, _, v = ln.partition(":")
                mi[k] = int(v.strip().split()[0])
        mem = "%d/%d MB 可用" % (mi.get("MemAvailable", 0) // 1024,
                                 mi.get("MemTotal", 0) // 1024)
    except Exception:
        mem = "未知"
    key, key_src = CONFIG.ssh_public_key()
    tok, tok_src = CONFIG.cloudflared_token()
    distro = SUITE
    try:
        with open("/etc/alpine-release") as f:
            distro = "Alpine " + f.read().strip()
    except OSError:
        pass
    return {
        "arch": ARCH, "suite": distro,
        "hostname": socket.gethostname(),
        "python": platform.python_version(),
        "uptime": uptime, "mem": mem,
        "web_port": WEB_STATE.get("port"),
        "ssh": {"running": _svc_running(SSH_STATE, "sshd"), "mode": SSH_STATE.get("mode", ""),
                "port": SSH_PORT, "key_source": key_src},
        "tunnel": {"running": _svc_running(TUNNEL_STATE, "tunc"),
                   "token_set": bool(tok), "token_source": tok_src},
        "init": "openrc" if OPENRC_MODE else "internal",
        "ports": get_listening_ports(),
        "apps": APP_MANAGER.list(),
        "config": {"ssh_key": key, "token_masked": _mask(tok),
                   "key_source": key_src, "token_source": tok_src},
        "password_protected": bool(PANEL_PASSWORD),
        "password_generated": PANEL_PASSWORD_GENERATED,
        "features": {"terminal": ENABLE_TERMINAL, "files": ENABLE_FILES},
        "assets_base": WEB_ASSETS_BASE,
    }


# ==================== Part 5.5: 网页终端（WebSocket + PTY，纯标准库）====================
# 协议参照 ttyd，全部走二进制帧，首字节是命令：
#   浏览器 → 面板   0 输入 | 1 JSON {cols,rows,cwd?} 窗口尺寸（必须首发）| 2 暂停输出 | 3 恢复输出
#   面板 → 浏览器   0 输出 | 1 JSON 事件 {type:ready|exit|error,...}
# 握手鉴权：浏览器给 WebSocket 加不了 Authorization 头，所以先用 POST /api/term 换一张一次性门票，
# 带在 /api/ws?ticket= 里上来；curl 这类能加头的客户端直接带 Basic 头握手也行。
# 有些平台的网关不认 WebSocket（升级请求一律 403），所以另备一条 HTTP 流通道：GET /api/term/http 回一段不结束的
# 字节流，里面跑的是一模一样的帧；按键等走 POST /api/term/http/{in|resize|ctrl|close}?sid=…。网页连不上 WebSocket 就自动换它。
WS_GUID       = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_MAX_MSG    = 1024 * 1024      # 浏览器发来的单条消息上限（再大的粘贴也够）
WS_OUT_HI     = 256 * 1024       # 待发输出积压到这个量就先不读 PTY：浏览器渲染不过来时靠它背压
WS_PING       = 25               # 空闲多久发一次 ping（代理一般 100 秒左右就掐掉没流量的连接）
WS_DEAD       = 300              # 多久收不到浏览器任何帧就判定断线（标签页被冻结、网络断了）
TERM_MAX      = 8                # 同时存在的终端会话上限
TERM_LOCK     = threading.Lock()
TERM_SESSIONS = {}               # {shell pid: {"proc": Popen, "sock": 这条连接}}，面板退出时统一收摊
HTTP_STREAMS = {}                # HTTP 流通道的终端 {sid: TermSession}：按键等 POST 靠 sid 找回会话
_MSG_DONTWAIT = getattr(socket, "MSG_DONTWAIT", 0)

OT_LOCK   = threading.Lock()
OT_TOKENS = {}                   # 一次性门票 {token: (用途, 载荷, 过期时间戳)}


def ot_new(kind, payload, ttl):
    """签发一次性门票（终端握手 / 文件下载用）：只能用一次，过期作废"""
    with OT_LOCK:
        now = time.time()
        for k in [k for k, v in OT_TOKENS.items() if v[2] < now]:
            del OT_TOKENS[k]
        if len(OT_TOKENS) >= 256:
            raise ValueError("门票签发太频繁，稍后再试")
        tok = base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
        OT_TOKENS[tok] = (kind, payload, now + ttl)
        return tok


def ot_take(kind, tok):
    """核销门票：用途对得上、没过期才算数；核销即作废"""
    with OT_LOCK:
        item = OT_TOKENS.pop(str(tok or ""), None)
    return item if (item and item[0] == kind and item[2] >= time.time()) else None


def ws_frame(op, payload=b""):
    """打包一个服务端 WebSocket 帧（不分片、不带掩码）"""
    n = len(payload)
    if n < 126:
        head = bytes((0x80 | op, n))
    elif n < 65536:
        head = bytes((0x80 | op, 126)) + n.to_bytes(2, "big")
    else:
        head = bytes((0x80 | op, 127)) + n.to_bytes(8, "big")
    return head + payload


def ws_unmask(payload, mask):
    n = len(payload)
    if not n:
        return payload
    key = (mask * ((n + 3) // 4))[:n]     # 整块异或，比逐字节循环快两个数量级
    return (int.from_bytes(payload, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")


def _shell_argv():
    """网页终端用的登录 shell：$SHELL > bash > zsh > sh > 自带 busybox 的 sh（-l：和 SSH 登录一样读 profile）"""
    cands = [os.environ.get("SHELL"), "/bin/bash", "/usr/bin/bash", "/bin/zsh", "/usr/bin/zsh",
             "/bin/sh", "/usr/bin/sh"]
    for s in cands:
        if s and os.path.basename(s) not in ("nologin", "false") \
                and os.path.isfile(s) and os.access(s, os.X_OK):
            return [s, "-l"]
    bb = os.path.join(BIN, "busybox")
    return [bb, "sh", "-l"] if os.path.isfile(bb) else None


def term_env(shell):
    user = os.environ.get("USER") or "container"
    env = dict(os.environ)
    path = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.update({
        "TERM": "xterm-256color", "COLORTERM": "truecolor", "TERM_PROGRAM": "container-panel",
        "HOME": HOME, "USER": user, "LOGNAME": user, "SHELL": shell,
        "PATH": path if BIN in path.split(os.pathsep) else BIN + os.pathsep + path,
    })
    return env


def pty_spawn(argv, env, cwd, rows, cols):
    """在伪终端里拉起一个进程，返回 (Popen, master_fd)。
    窗口尺寸在拉起之前就设好，shell 一启动拿到的就是正确大小；
    start_new_session + TIOCSCTTY 让 shell 成为会话首进程并占有这个终端，job control（Ctrl+Z / fg）才正常。
    不用 os.fork()：多线程进程里 fork 会告警，而且子进程里的信号还原、关闭多余 fd 这些 Popen 在 C 层都做好了。"""
    master, slave = os.openpty()
    try:
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.set_blocking(master, False)            # 写满时不阻塞，留给 pump 等可写时再补
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True, close_fds=True,
            preexec_fn=lambda: fcntl.ioctl(slave, termios.TIOCSCTTY, 0))
    finally:
        os.close(slave)
    return proc, master


def term_parse_init(data):
    """解析浏览器首帧：{"cols":120,"rows":40,"cwd":"/x"}。
    cwd 先按文件管理的虚拟路径算（/x = 主目录/x，网页上「在终端中打开」传的就是这种）；
    那里没有这个目录、但容器里真有这个绝对路径（比如 /tmp）时按真实路径来；都没有就从主目录开始"""
    d, cols, rows = {}, 80, 24
    raw = ""
    try:
        d = json.loads(data.decode("utf-8", "replace"))
        if not isinstance(d, dict):
            raise ValueError
        cols, rows = int(d.get("cols") or 80), int(d.get("rows") or 24)
        raw = str(d.get("cwd") or "").strip()
    except (ValueError, TypeError):
        cols, rows = 80, 24
    cwd = HOME
    try:
        c = fm_resolve(raw or "/")
        if not os.path.isdir(c) and raw.startswith("/"):
            c = raw
        if os.path.isdir(c):
            cwd = c
    except ValueError:
        pass
    return max(2, min(1000, cols)), max(1, min(1000, rows)), cwd


def term_reap():
    """回收不肯死的终端 shell（不理会挂断信号的那种），免得留僵尸"""
    with TERM_LOCK:
        live = list(TERM_SESSIONS.values())
    for s in live:
        if s["proc"].poll() is not None:
            with TERM_LOCK:
                TERM_SESSIONS.pop(s["proc"].pid, None)


def term_shutdown_all():
    """面板退出：断开所有终端连接，各会话线程随即自己关 PTY、收尾"""
    with TERM_LOCK:
        socks = [s["sock"] for s in TERM_SESSIONS.values()]
    for sock in socks:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class TermSession:
    """一个终端会话。handler 线程收 WebSocket 帧写进 PTY，pump 线程把 PTY 输出推回浏览器。
    两个方向各归一个线程：socket 只由 pump 写、只由 handler 读，PTY 的排队回写只由 pump 做，所以不用加锁。"""

    def __init__(self, sock, rfile, proc, master):
        self.sock, self.rfile, self.proc, self.master = sock, rfile, proc, master
        self.stop = threading.Event()       # handler 线程通知 pump 收工
        self.out = collections.deque()      # 待发帧（已打包）
        self.sending = b""                  # 发了一半的那一帧的剩余部分
        self.out_bytes = 0                  # out 里 PTY 输出的字节数（背压用，不含心跳这类小帧）
        self.backlog = collections.deque()  # 子进程不读 stdin 时，还没写进 PTY 的按键
        self.in_lock = threading.Lock()     # backlog：WebSocket 模式只有 handler 线程碰，HTTP 流模式下是各 POST 线程
        self.paused = False                 # 浏览器说渲染不过来，先别读 PTY
        self.last_rx = self.last_tx = time.time()
        self.code = None                    # shell 退出码
        self.busy = False                   # 前台跑着别的程序（不是停在提示符上）

    # ---------- WebSocket → PTY（handler 线程）----------
    def write_input(self, data):
        """按键写进 PTY：tty 缓冲区满了就排队，等 pump 发现 PTY 可写再补"""
        with self.in_lock:
            if self.backlog:
                self.backlog.append(data)
                return
            try:
                n = os.write(self.master, data)
            except BlockingIOError:
                n = 0
            except OSError:
                return
            if n < len(data):
                self.backlog.append(data[n:])

    def resize(self, cols, rows):
        try:
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    # ---------- PTY → WebSocket（pump 线程）----------
    def emit(self, cmd, payload=b""):
        """排队一帧。命令字 0/1（输出/事件）是自定义的，要装进二进制帧里当首字节；8/9（close/ping）本身就是控制帧"""
        if cmd < 8:
            self.out.append(ws_frame(2, bytes((cmd,)) + payload))
        else:
            self.out.append(ws_frame(cmd, payload))

    def drop(self):
        """关掉这条连接的读写：handler 线程里阻塞着的 read 立刻返回，好让它去做清理"""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def pump(self):
        try:
            self._pump()
        except Exception:
            log.exception("[term] 输出泵异常退出")
            self.drop()
        finally:
            self.stop.set()

    def _pump(self):
        reason = "stop"
        while not self.stop.is_set():
            # 浏览器要求暂停、或积压太多时先不读 PTY：tty 缓冲区满了，子进程自己会阻塞在 write 上
            readable = [self.master] if (not self.paused and self.out_bytes < WS_OUT_HI) else []
            writable = ([self.master] if self.backlog else []) + \
                       ([self.sock] if (self.out or self.sending) else [])
            try:
                r, w, _ = select.select(readable, writable, [], 1.0)
            except (OSError, ValueError):
                return
            if r:
                try:
                    data = os.read(self.master, 65536)
                except OSError as e:
                    if e.errno != errno.EIO:
                        raise
                    data = b""                # 会话首进程退出了，终端被挂断
                if not data:
                    reason = "exit"
                    break
                self.out_bytes += len(data)
                self.emit(0, data)
            if w:
                if self.backlog and self.master in w:
                    self._drain_input()
                if (self.out or self.sending) and self.sock in w:
                    self._flush()
            reason = self._tick()
            if reason:
                break
        if reason == "exit":
            self._finish()
        elif reason == "dead":
            self.drop()

    def _tick(self):
        """每圈做一次的例行检查；返回 "dead" / "exit" / None"""
        now = time.time()
        if now - self.last_rx > WS_DEAD:          # 浏览器彻底没动静（标签页被冻结、网络断了）：收摊
            return "dead"
        if now - self.last_tx >= WS_PING:          # 空闲心跳
            self.emit(9)
            self.last_tx = now
        if self.proc.poll() is not None:            # shell 自己退出了
            return "exit"
        busy = self._fg_busy()
        if busy != self.busy:
            self.busy = busy
            self.emit(1, json.dumps({"type": "busy", "busy": busy}).encode())

    def _fg_busy(self):
        """终端前台是不是跑着别的程序（不是停在 shell 提示符上）。
        断开连接会连带结束它，浏览器靠这个信号决定关页面前要不要挽留一下。"""
        try:
            return struct.unpack("i", fcntl.ioctl(self.master, termios.TIOCGPGRP, struct.pack("i", 0)))[0] \
                != self.proc.pid
        except OSError:
            return False

    def _flush(self):
        """socket 可写就尽量发，发不完的留在 sending/out 里下圈再来；MSG_DONTWAIT 保证绝不阻塞"""
        try:
            while True:
                if not self.sending:
                    if not self.out:
                        self.out_bytes = 0
                        return
                    self.sending = self.out.popleft()
                n = self.sock.send(self.sending, _MSG_DONTWAIT)
                if not n:
                    raise BlockingIOError
                self.sending = self.sending[n:]
                self.last_tx = time.time()
        except BlockingIOError:
            pass
        except OSError:                             # 对端没了
            self.out.clear()
            self.sending = b""
            self.out_bytes = 0
            self.drop()

    def _drain_input(self):
        with self.in_lock:
            while self.backlog:
                buf = self.backlog[0]
                try:
                    n = os.write(self.master, buf)
                except BlockingIOError:
                    return
                except OSError:                     # shell 已退出
                    self.backlog.clear()
                    return
                if n < len(buf):
                    self.backlog[0] = buf[n:]
                    return
                self.backlog.popleft()

    def _finish(self):
        """shell 退出：把退出码告诉浏览器，留两秒把尾巴发完，然后收摊"""
        try:
            self.code = self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        self.emit(1, json.dumps({"type": "exit", "code": self.code}).encode())
        self.emit(8, struct.pack("!H", 1000))
        deadline = time.time() + 2
        while not self.stop.is_set() and (self.out or self.sending) and time.time() < deadline:
            try:
                _, w, _ = select.select([], [self.sock], [], 0.2)
            except (OSError, ValueError):
                break
            if w:
                self._flush()
        self.drop()

    def close(self):
        """关掉 PTY：内核随即给 shell 发挂断信号（等同 SSH 断线），前台任务跟着结束"""
        try:
            os.close(self.master)
        except OSError:
            pass
        try:
            self.code = self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass                     # shell 不理会挂断信号：留给主循环的 term_reap()
        if self.proc.poll() is not None:
            with TERM_LOCK:
                TERM_SESSIONS.pop(self.proc.pid, None)


# ==================== Part 5.6: 文件管理 ====================
ARCHIVE_RE = re.compile(r"\.(zip|tar|tar\.gz|tgz|tar\.bz2|tbz2|tar\.xz|txz)$", re.I)
FM_MAX_SAVE = 64 * 1024 * 1024      # PUT 保存的单文件上限（文本编辑器用；上传走流式落盘，不设上限）


def _fmt_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def fm_resolve(p, root=None):
    """把客户端给的路径解析成真实路径。
    客户端那边只有「虚拟绝对路径」：/a/b 永远指 <根目录>/a/b，界面上根目录就显示成 /，
    所以 FM_ROOT 设成什么前端都不用关心。归一化会先把 .. 折叠掉再拼到根目录后面，
    客户端无论怎么写都出不了根目录。符号链接不算：根目录里指向外部的链接是用户自己建的，
    终端里本来就访问得到。"""
    root = (root or FM_ROOT).rstrip("/") or "/"
    p = str(p or "")
    if "\x00" in p:
        raise ValueError("路径里不能有 NUL 字符")
    # 先 strip 再补单个 "/"：normpath("//a") 会按 POSIX 规矩保留开头的双斜杠，那样 "/" 就不等于根目录了
    p = os.path.normpath("/" + p.strip("/"))
    if p == "/":
        return root
    return p if root == "/" else (root + p)


def fm_vpath(real, root=None):
    """真实路径 → 客户端眼里的虚拟路径（回给前端用的都是这个）"""
    root = (root or FM_ROOT).rstrip("/") or "/"
    if root == "/":
        return os.path.normpath(real) if str(real).startswith("/") else "/" + str(real)
    rel = os.path.relpath(real, root)
    return "/" if rel == "." else "/" + rel


def fm_entry(path, name=None):
    """一个目录项：类型/大小/修改时间/权限；符号链接带上指向，坏了的标 broken"""
    st = os.lstat(path)
    link, broken = None, False
    if stat.S_ISLNK(st.st_mode):
        link = os.readlink(path)
        try:
            st = os.stat(path)              # 展示目标的大小/时间/权限（链接自己的没意义）
        except OSError:
            broken = True
    is_dir = not broken and stat.S_ISDIR(st.st_mode)
    return {
        "name": name if name is not None else (os.path.basename(path) or path),
        "dir": is_dir, "size": 0 if is_dir else st.st_size,
        "mtime": int(st.st_mtime), "mode": stat.filemode(st.st_mode),
        "octal": "%o" % stat.S_IMODE(st.st_mode),
        "symlink": link, "broken": broken,
        "archive": None if is_dir else fm_archive_kind(name or os.path.basename(path)),
    }


def fm_list(path):
    """列目录：条目按 目录优先、名称不分大小写 排序，附带磁盘用量"""
    if not os.path.isdir(path):
        if os.path.lexists(path):
            raise ValueError("不是目录: %s" % fm_vpath(path))
        raise FileNotFoundError("目录不存在: %s" % fm_vpath(path))
    entries = []
    for n in os.listdir(path):
        try:
            entries.append(fm_entry(os.path.join(path, n), n))
        except OSError:
            continue                         # 列到一半被删掉的，跳过
    entries.sort(key=lambda e: (not e["dir"], (e["name"].lower(), e["name"])))
    du = shutil.disk_usage(path)
    vpath = fm_vpath(path)
    return {
        "path": vpath, "root": "/", "entries": entries,
        # 根目录在容器里的真实位置：往已经连着的 shell 里敲 cd 要用真实路径（虚拟路径在文件系统里不存在）
        "real_root": FM_ROOT.rstrip("/") or "/",
        "parent": None if vpath == "/" else (os.path.dirname(vpath) or "/"),
        "writable": os.access(path, os.W_OK),
        "disk": {"total": du.total, "used": du.used, "free": du.free},
    }


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def fm_remove(path):
    """删除文件/目录（递归）；符号链接只删链接本身，不动它指向的东西"""
    if os.path.islink(path) or not os.path.isdir(path):
        os.remove(path)
    else:
        shutil.rmtree(path)


def fm_copy(src, to):
    """复制文件/目录（保留符号链接）；目标已存在就报错"""
    if os.path.lexists(to):
        raise FileExistsError("目标已存在: %s" % to)
    try:
        if os.path.islink(src):
            os.symlink(os.readlink(src), to)
        elif os.path.isdir(src):
            shutil.copytree(src, to, symlinks=True)
        else:
            shutil.copy2(src, to)
    except BaseException:                    # 中途失败（比如磁盘满）：别留半个副本
        if os.path.isdir(to) and not os.path.islink(to):
            shutil.rmtree(to, ignore_errors=True)
        else:
            _unlink_quiet(to)
        raise


def fm_move(src, to):
    """重命名 / 移动（可跨目录、跨文件系统）；目标已存在就报错"""
    if os.path.lexists(to):
        raise FileExistsError("目标已存在: %s" % to)
    if to.startswith(src.rstrip("/") + "/"):
        raise ValueError("不能把目录移动到它自己里面")
    if not os.path.isdir(os.path.dirname(to)):
        raise FileNotFoundError("目标目录不存在: %s" % os.path.dirname(to))
    try:
        os.rename(src, to)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        shutil.move(src, to)                # 跨文件系统：退化成复制 + 删除


def fm_chmod(path, mode, recursive=False):
    if os.path.islink(path):
        return                              # chmod 会跟着链接改到目标上去，不干这种事
    os.chmod(path, mode)
    if recursive and os.path.isdir(path):
        for root, dirs, files in os.walk(path):
            for n in dirs + files:
                p = os.path.join(root, n)
                if not os.path.islink(p):
                    os.chmod(p, mode)


def fm_archive_kind(name):
    m = ARCHIVE_RE.search(name)
    return m.group(1).lower() if m else None


def _zip_add(zf, path, arc):
    """往 zip 里加文件/目录；符号链接跳过（zip 存不了链接，跟着链接走还可能拖进一大棵外部目录）"""
    if os.path.islink(path):
        return
    zf.write(path, arc)                     # 目录会写成目录项
    if os.path.isdir(path):
        for n in sorted(os.listdir(path)):
            _zip_add(zf, os.path.join(path, n), arc + "/" + n)


def fm_compress(paths, to):
    """把若干文件/目录打包成 to（.zip / .tar / .tar.gz / .tgz / .tar.bz2 / .tbz2 / .tar.xz / .txz）"""
    kind = fm_archive_kind(to)
    if not kind:
        raise ValueError("目标文件名要以 .zip / .tar / .tar.gz / .tgz / .tar.bz2 / .tar.xz 结尾")
    if os.path.lexists(to):
        raise FileExistsError("目标已存在: %s" % os.path.basename(to))
    tmp = "%s.panel-tmp-%s" % (to, uuid.uuid4().hex[:8])
    try:
        if kind == "zip":
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in paths:
                    _zip_add(zf, p, os.path.basename(p.rstrip("/")) or "root")
        else:
            mode = "w:" + {"tgz": "gz", "tbz2": "bz2", "txz": "xz"}.get(kind, "")
            with tarfile.open(tmp, mode) as tf:
                for p in paths:
                    tf.add(p, os.path.basename(p.rstrip("/")) or "root")
        os.replace(tmp, to)                 # 先写临时文件再原子落位，中途失败不留半个压缩包
    except BaseException:
        _unlink_quiet(tmp)
        raise
    return fm_entry(to)


def fm_escapes(name, dest):
    """压缩包里的条目名会不会解到 dest 外面去（zip-slip / tar-slip）"""
    dest = dest.rstrip("/") + "/"
    return not (os.path.normpath(os.path.join(dest, name)) + "/").startswith(dest)


def fm_check_room(need, where):
    free = shutil.disk_usage(where).free
    if need > free:
        raise ValueError("解压后约需 %s，超出剩余磁盘空间（%s）" % (_fmt_size(need), _fmt_size(free)))


def fm_archive_tops(path):
    """压缩包里顶层条目的名字集合：整个包是不是装在同一个目录里，决定默认解到哪"""
    try:
        if path.lower().endswith(".zip"):
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
        else:
            with tarfile.open(path) as tf:
                names = [m.name for m in tf.getmembers()]
    except (OSError, EOFError, zipfile.BadZipFile, tarfile.TarError, ValueError):
        return set()
    return {t for t in (n.strip("/").split("/")[0] for n in names if n.strip("/")) if t not in (".", "..")}


def fm_extract(path, dest):
    """把 zip / tar[.gz|.bz2|.xz] 解压到 dest（不存在就建）；条目越出 dest 的一律拒解"""
    os.makedirs(dest, exist_ok=True)
    if path.lower().endswith(".zip"):
        with zipfile.ZipFile(path) as zf:
            fm_check_room(sum(i.file_size for i in zf.infolist()), dest)
            zf.extractall(dest)             # zipfile 自己会剥掉绝对路径和 ".."
        return
    if not tarfile.is_tarfile(path):
        raise ValueError("不支持的压缩格式（支持 zip / tar / tar.gz / tar.bz2 / tar.xz）")
    with tarfile.open(path) as tf:
        members = tf.getmembers()
        fm_check_room(sum(m.size for m in members), dest)
        try:
            try:
                tf.extractall(dest, members=members, filter="data")     # Python ≥ 3.12
            except TypeError:
                for m in members:            # 老版本：手工把关，不让条目越出 dest
                    if not (m.isfile() or m.isdir()) or fm_escapes(m.name, dest):
                        raise ValueError("压缩包里有不安全的条目: %s" % m.name)
                tf.extractall(dest, members=members)
        except tarfile.TarError as e:        # data 过滤器拒绝掉的东西都在这类异常里
            raise ValueError("解压失败: %s" % e)


def fm_pull(url, dest):
    """从 URL 拉一个文件到 dest 目录（文件名取 URL 末段，重名自动加序号）"""
    if not re.match(r"^https?://", url, re.I):
        raise ValueError("只支持 http:// / https:// 地址")
    name = os.path.basename(unquote(urlparse(url).path)) or "download"
    base, i = name, 1
    while os.path.lexists(os.path.join(dest, name)):
        i += 1
        name = "%s(%d)" % (base, i)
    target = os.path.join(dest, name)
    tmp = os.path.join(dest, ".panel-pull-%s" % uuid.uuid4().hex[:8])
    try:
        download_file(url, tmp)
        os.replace(tmp, target)
    except BaseException:
        _unlink_quiet(tmp)
        raise
    return target


class _Chunked:
    """HTTP chunked 写入器：把顺序写出来的字节打包成 chunk 发走（目录打包下载不落盘、不占内存）"""

    def __init__(self, wfile):
        self.wfile, self.buf = wfile, bytearray()

    def write(self, b):
        self.buf += b
        if len(self.buf) >= 64 * 1024:
            self.flush()
        return len(b)

    def flush(self):
        if self.buf:
            chunk = bytes(self.buf)
            del self.buf[:]
            self.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")

    def finish(self):
        self.flush()
        self.wfile.write(b"0\r\n\r\n")


def _fs_disposition(name, inline):
    """Content-Disposition：ASCII 兜底名 + RFC 5987 的 UTF-8 名，中文名在各浏览器都不会乱"""
    return "%s; filename=\"%s\"; filename*=UTF-8''%s" % (
        "inline" if inline else "attachment",
        re.sub(r"[^\x20-\x7e]|\"", "_", name), quote(name))


class PanelHandler(BaseHTTPRequestHandler):
    server_version = "ContainerPanel/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("%s " + fmt, self.address_string(), *args)

    # ---------- 基础 ----------
    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_html(self, code=200):
        body = INDEX_HTML.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authed(self):
        if not PANEL_PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            _, _, pwd = base64.b64decode(h[6:]).decode("utf-8").partition(":")
        except Exception:
            return False
        # 按 UTF-8 字节比较：compare_digest 不接受含非 ASCII 字符的 str，否则中文密码会让每个请求都 500
        return hmac.compare_digest(pwd.encode("utf-8"), PANEL_PASSWORD.encode("utf-8"))

    def _guard(self):
        if self._authed():
            return True
        body = b"401 Unauthorized"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="panel"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return False

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n > 1_000_000:
            raise ValueError("请求体过大")
        raw = self.rfile.read(n) if n else b""
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _handle(self, fn):
        try:
            fn()
        except KeyError as e:
            self._send_json(404, {"error": str(e).strip("'\"")})
        except FileNotFoundError as e:
            self._send_json(404, {"error": str(e)})
        except PermissionError as e:
            self._send_json(403, {"error": str(e)})
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except FileExistsError as e:
            self._send_json(409, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log.exception("请求处理失败")
            try:
                self._send_json(500, {"error": str(e)})
            except Exception:
                pass

    def _same_origin(self):
        """浏览器发出的写请求 / WebSocket 握手必须同源。浏览器会自动带上它缓存的面板密码，
        不拦的话别的网页就能借用户的浏览器加应用、开终端（CSRF / 跨站 WebSocket 劫持）。
        不带 Origin 的（curl 这类）直接放行；Sec-Fetch-Site 说是同源的也放行（反代会改写 Host）；
        否则 Origin 得对得上 Host 或 X-Forwarded-Host。"""
        if self.headers.get("Sec-Fetch-Site", "").lower() in ("same-origin", "none"):
            return True
        org = self.headers.get("Origin")
        if not org:
            return True
        try:
            o = urlparse(org).netloc.lower()
        except ValueError:
            return False
        fwd = self.headers.get("X-Forwarded-Host", "").split(",")[0].strip().lower()
        return bool(o) and o in (self.headers.get("Host", "").lower(), fwd)

    # ---------- GET ----------
    def do_GET(self):
        self._handle(self._route_get)

    def _route_get(self):
        u = urlparse(self.path)
        path = u.path
        if path == "/favicon.ico":                      # 浏览器每次都会来要：回个不带正文的 204 就行
            # 204 按协议不能带正文：带了那两个字节会被当成同一条长连接上下一条响应的开头（经 Cloudflare 时表现为 520）
            self.send_response(204)
            self.end_headers()
            return
        if path in ("/health", "/healthz", "/ready"):   # 平台/Docker 健康检查：不需要鉴权，只回 ok
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if not path.startswith("/api"):
            if path in ("/", "/index.html"):
                if not self._guard():
                    return
                return self._send_html()
            return self._send_json(404, {"error": "not found"})
        q = parse_qs(u.query)
        if path == "/api/ws":                          # 握手请求自带鉴权（门票或 Basic 头），不走下面的 _guard
            return self._terminal(u)
        if path == "/api/term/http":                   # HTTP 流通道，鉴权方式同上
            return self._term_http(u)
        if path == "/api/files/raw" and q.get("token", [""])[0]:
            # 一次性下载门票：<a download> / <img> 这类请求带不了 Authorization 头
            item = ot_take("file", q["token"][0])
            if not item:
                return self._send_json(403, {"error": "下载链接已失效，请刷新后重试"})
            _fs_on()
            paths, name = item[1]
            if len(paths) == 1 and not os.path.isdir(paths[0]):
                return self._fs_send_file(paths[0], True)
            return self._fs_send_zip(paths, name)
        if not self._guard():
            return
        if path == "/api/status":
            return self._send_json(200, build_status())
        if path == "/api/ports":
            return self._send_json(200, {"ports": get_listening_ports()})
        if path == "/api/apps":
            return self._send_json(200, {"apps": APP_MANAGER.list()})
        if path == "/api/files":
            _fs_on()
            return self._send_json(200, fm_list(fm_resolve(q.get("path", [""])[0])))
        if path == "/api/files/raw":
            _fs_on()
            vp = fm_vpath(fm_resolve("/" + q.get("path", [""])[0]))
            p = fm_resolve(vp)
            if os.path.isdir(p):
                raise ValueError("这是一个目录；下载整个目录请用打包下载（zip）")
            if not os.path.lexists(p):
                raise FileNotFoundError("文件不存在: %s" % vp)
            return self._fs_send_file(p, q.get("download", [""])[0] in ("1", "true"))
        m = RE_APP_LOGS.match(path)
        if m:
            tail = 200
            try:
                tail = int(q.get("tail", [tail])[0])
            except ValueError:
                pass
            return self._send_json(200, {"id": m.group(1),
                                         "log": APP_MANAGER.logs(m.group(1), tail)})
        return self._send_json(404, {"error": "not found"})

    # ---------- POST ----------
    def do_POST(self):
        self._handle(self._route_post)

    def _route_post(self):
        u = urlparse(self.path)
        path = u.path
        if not self._guard():
            return
        if not self._same_origin():
            return self._send_json(403, {"error": "拒绝跨站的写请求"})
        if path == "/api/term":
            if not ENABLE_TERMINAL:
                raise KeyError("not found")
            with TERM_LOCK:
                full = len(TERM_SESSIONS) >= TERM_MAX
            if full:
                raise ValueError("终端会话数已达上限（%d），先关掉几个再开" % TERM_MAX)
            return self._send_json(200, {"ticket": ot_new("term", None, 15)})
        m = RE_TERM_HTTP.match(path)
        if m:                                         # HTTP 流通道下的按键 / 改窗口 / 暂停恢复 / 关闭
            return self._term_http_post(u, m.group(1))
        if path == "/api/files/token":
            # 签发下载门票：单个文件原样下载，目录或多项选中则边压边发成一个 zip
            _fs_on()
            d = self._body()
            paths = [fm_resolve(p) for p in (d.get("paths") if isinstance(d.get("paths"), list) else [d.get("path")])]
            if not paths or any(not os.path.lexists(p) for p in paths):
                raise FileNotFoundError("文件不存在")
            if len(paths) == 1:
                name = os.path.basename(paths[0].rstrip("/")) or "root"
                if os.path.isdir(paths[0]):
                    name += ".zip"
            else:
                name = (os.path.basename(FM_ROOT) or "files") + ".zip"
            return self._send_json(200, {"name": name, "url": "/api/files/raw?token=" + ot_new("file", (paths, name), 60)})
        if path == "/api/files/upload":
            _fs_on()
            q = parse_qs(u.query)
            name = os.path.basename(q.get("name", [""])[0].replace("\\", "/"))
            p = fm_resolve("/" + q.get("path", [""])[0])
            vp = fm_vpath(p)
            if not name or name in (".", "..") or "\x00" in name:
                raise ValueError("缺少文件名（name）")
            if not os.path.isdir(p):
                raise FileNotFoundError("目录不存在: %s" % vp)
            if not os.access(p, os.W_OK):
                raise PermissionError("目录不可写: %s" % vp)
            target = os.path.join(p, name)
            self._fs_store(os.path.realpath(target), None)
            return self._send_json(200, {"ok": True, "entry": fm_entry(target)})
        m = RE_FS_ACT.match(path)
        if m:
            return self._fs_action(m.group(1), self._body())
        m = RE_SVC_RESTART.match(path)
        if m:
            ok = panel_restart_service(m.group(1))
            return self._send_json(200, {"ok": bool(ok)})
        m = RE_APP_ACT.match(path)
        if m:
            app_id, act = m.group(1), m.group(2)
            getattr(APP_MANAGER, act)(app_id)
            return self._send_json(200, {"ok": True, "action": act})
        if path == "/api/apps":
            d = self._body()
            app_id = APP_MANAGER.add(
                d.get("name"), d.get("command"), d.get("cwd"),
                d.get("enabled", True), d.get("autostart", True),
                d.get("max_retries", 0))
            return self._send_json(200, {"ok": True, "id": app_id})
        if path == "/api/config/ssh-key":
            d = self._body()
            val = (d.get("value") or "").strip()
            CONFIG.set("ssh_public_key", val)
            ak = write_authorized_keys(val, d.get("mode", "replace"))
            restarted = False
            if OPENRC_MODE:
                rc_ctl("sshd", "restart")
                restarted = True
            return self._send_json(200, {"ok": True, "authorized_keys": ak, "restarted": restarted})
        if path == "/api/config/cloudflared-token":
            d = self._body()
            val = (d.get("value") or "").strip()
            CONFIG.set("cloudflared_token", val)
            restarted = restart_tunnel()
            return self._send_json(200, {"ok": True, "restarted": restarted})
        return self._send_json(404, {"error": "not found"})

    # ---------- PUT / DELETE ----------
    def do_PUT(self):
        self._handle(self._route_put)

    def _route_put(self):
        u = urlparse(self.path)
        path = u.path
        if not self._guard():
            return
        if not self._same_origin():
            return self._send_json(403, {"error": "拒绝跨站的写请求"})
        if path == "/api/files/raw":
            _fs_on()
            p = fm_resolve(parse_qs(u.query).get("path", [""])[0])
            if os.path.isdir(p):
                raise ValueError("这是一个目录，不能当文件保存")
            # 顺着符号链接写到它指向的文件去（否则 atomic replace 会把链接本身换成普通文件）
            self._fs_store(os.path.realpath(p), FM_MAX_SAVE)
            return self._send_json(200, {"ok": True, "entry": fm_entry(p)})
        m = RE_APP.match(path)
        if m:
            APP_MANAGER.update(m.group(1), self._body())
            return self._send_json(200, {"ok": True})
        return self._send_json(404, {"error": "not found"})

    def do_DELETE(self):
        self._handle(self._route_delete)

    def _route_delete(self):
        path = urlparse(self.path).path
        if not self._guard():
            return
        if not self._same_origin():
            return self._send_json(403, {"error": "拒绝跨站的写请求"})
        m = RE_APP.match(path)
        if m:
            APP_MANAGER.delete(m.group(1))
            return self._send_json(200, {"ok": True})
        return self._send_json(404, {"error": "not found"})

    # ---------- 文件管理 ----------
    def _content_length(self, limit):
        """请求体长度；没给（chunked 上传）或超限直接拒绝"""
        try:
            n = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            n = -1
        if n < 0:
            raise ValueError("需要 Content-Length（不支持 chunked 上传）")
        if limit is not None and n > limit:
            raise ValueError("请求体过大（上限 %s）" % _fmt_size(limit))
        return n

    def _fs_store(self, target, limit):
        """把请求体流式写进 target：先写同目录的临时文件，写完再原子替换。
        上传中断、磁盘写满都不会留下半个文件；覆盖已有文件时保留它原来的权限位。"""
        n = self._content_length(limit)
        tmp = "%s.panel-tmp-%s" % (target, uuid.uuid4().hex[:8])
        try:
            try:
                mode = stat.S_IMODE(os.stat(target).st_mode)
            except OSError:
                mode = None
            with open(tmp, "wb") as f:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(256 * 1024, left))
                    if not chunk:
                        raise ConnectionResetError("上传中断")
                    f.write(chunk)
                    left -= len(chunk)
                f.flush()
                os.fsync(f.fileno())
            if mode is not None:
                os.chmod(tmp, mode)
            os.replace(tmp, target)
        except BaseException:
            _unlink_quiet(tmp)
            raise
        return n

    def _fs_send_file(self, path, download):
        """发一个文件。图片和纯文本允许内联（方便预览），其余一律按附件下载"""
        st = os.stat(path)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        inline = not download and (ctype.startswith("image/") or ctype in ("text/plain", "application/json"))
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Content-Length", str(st.st_size))
        self.send_header("Content-Disposition", _fs_disposition(os.path.basename(path), inline))
        # 用户上传的 html/svg 不许在面板的源下跑脚本：sandbox 把它彻底关进沙箱
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 256 * 1024)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:                      # 发了一半出错：长度对不上了，这条连接不能再复用
            self.close_connection = True
            raise

    def _fs_send_zip(self, paths, name):
        """若干文件/目录边压边发成 zip（chunked，zipfile 自己会补数据描述符）：容器里不落盘、内存只占一个压缩块"""
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", _fs_disposition(name, False))
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.close_connection = True            # 手写的 chunked 流，发完即关
        w = _Chunked(self.wfile)
        try:
            with zipfile.ZipFile(w, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                for p in paths:
                    _zip_add(zf, p, os.path.basename(p.rstrip("/")) or "root")
            w.finish()
        except Exception as e:                  # 响应头已经出去了，只能记日志、掐断连接
            log.warning("[files] 打包下载中断（%s）: %s", name, e)

    def _fs_action(self, act, d):
        """文件操作：客户端给的路径一律先过 fm_resolve()（虚拟路径 → 根目录内的真实路径）"""
        _fs_on()
        if act == "mkdir":
            p = fm_resolve(d.get("path"))
            if os.path.lexists(p):
                raise FileExistsError("已存在: %s" % os.path.basename(p))
            os.makedirs(p)
            return self._send_json(200, {"ok": True, "path": fm_vpath(p), "entry": fm_entry(p)})
        if act in ("rename", "copy"):
            src, to = fm_resolve(d.get("path")), fm_resolve(d.get("to"))
            if act == "rename":
                _fm_guard_root(src)
                fm_move(src, to)
            else:
                fm_copy(src, to)
            return self._send_json(200, {"ok": True, "path": fm_vpath(to)})
        paths = d.get("paths")
        if act == "delete":
            paths = [fm_resolve(p) for p in (paths if isinstance(paths, list) else [d.get("path")])]
            for p in paths:
                _fm_guard_root(p)
                fm_remove(p)
            return self._send_json(200, {"ok": True, "count": len(paths)})
        if act == "chmod":
            p = fm_resolve(d.get("path"))
            try:
                mode = int(str(d.get("mode")), 8)
            except ValueError:
                raise ValueError("权限要写成八进制，比如 755")
            if not 0 <= mode <= 0o7777:
                raise ValueError("权限超出范围")
            fm_chmod(p, mode, bool(d.get("recursive")))
            return self._send_json(200, {"ok": True, "entry": fm_entry(p)})
        if act == "compress":
            paths = [fm_resolve(p) for p in (paths if isinstance(paths, list) else [])]
            if not paths:
                raise ValueError("没有选中任何文件")
            return self._send_json(200, {"ok": True, "entry": fm_compress(paths, fm_resolve(d.get("to")))})
        if act == "extract":
            vp = "/" + str(d.get("path") or "").strip("/")
            p = fm_resolve(vp)
            if d.get("to"):
                dest = fm_resolve(d.get("to"))
            else:
                # 不指定目标目录：整个包只有一个小目录就直接解到上一级（不然会 a/a/… 套娃），
                # 散装文件或多个顶层条目则解进同名新目录（multi.zip → multi/）
                m = ARCHIVE_RE.search(vp)
                dest = fm_resolve(os.path.dirname(vp) if len(fm_archive_tops(p)) == 1
                                  else (vp[:m.start()] if m else vp + ".out"))
            fm_extract(p, dest)
            return self._send_json(200, {"ok": True, "path": fm_vpath(dest)})
        if act == "pull":
            dest = fm_resolve(d.get("path"))
            if not os.path.isdir(dest):
                raise FileNotFoundError("目录不存在: %s" % fm_vpath(dest))
            return self._send_json(200, {"ok": True, "path": fm_vpath(fm_pull(str(d.get("url") or ""), dest))})
        raise KeyError("not found")

    # ---------- 网页终端 ----------
    def _ws_read(self, n):
        """精确读 n 字节；连接断开返回 None"""
        buf = bytearray()
        while len(buf) < n:
            chunk = self.rfile.read(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def _ws_recv(self):
        """读一条完整的 WebSocket 消息（分片的会拼起来）；连接断开返回 (None, None)，协议不对抛 ValueError"""
        frags, first = [], 0
        while True:
            hdr = self._ws_read(2)
            if hdr is None:
                return None, None
            fin, op, ln, masked = hdr[0] & 0x80, hdr[0] & 0x0F, hdr[1] & 0x7F, hdr[1] & 0x80
            if hdr[0] & 0x70 or op in (3, 4, 5, 6, 7) or op > 10:
                raise ValueError("WebSocket 帧头非法")
            if op >= 8 and (not fin or ln > 125):
                raise ValueError("控制帧必须不分片、不超过 125 字节")
            if ln in (126, 127):
                ext = self._ws_read({126: 2, 127: 8}[ln])
                if ext is None:
                    return None, None
                ln = int.from_bytes(ext, "big")
            if not masked:
                raise ValueError("客户端发来的帧必须带掩码")
            if sum(map(len, frags)) + ln > WS_MAX_MSG:
                raise ValueError("消息过大")
            mask, payload = self._ws_read(4), (self._ws_read(ln) if ln else b"")
            if mask is None or payload is None:
                return None, None
            payload = ws_unmask(payload, mask)
            if op >= 8:                         # close / ping / pong
                return op, payload
            if op:                              # 首帧（文本 1 / 二进制 2）
                if first:
                    raise ValueError("上一条消息还没分片完，又来了新消息")
                first = op
            elif not first:                     # 续帧
                raise ValueError("续帧前面没有首帧")
            frags.append(payload)
            if fin:
                return first, b"".join(frags)

    def _ws_send(self, op, payload=b""):
        """会话建立之前（还没起 pump 线程）直接往连接里写一帧"""
        try:
            self.connection.sendall(ws_frame(op, payload))
        except OSError:
            pass

    def _ws_event(self, obj):
        """会话建立之前往连接里写一个事件（命令字 1 装进二进制帧）"""
        self._ws_send(2, b"\x01" + json.dumps(obj, ensure_ascii=False).encode())

    def _terminal(self, u):
        """GET /api/ws?ticket=…：校验 → 101 握手 → 等浏览器报初始窗口 → 拉起登录 shell → 桥接 PTY 与 WebSocket"""
        if not ENABLE_TERMINAL:
            raise KeyError("not found")
        h = self.headers
        if (h.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in h.get("Connection", "").lower()
                or not h.get("Sec-WebSocket-Key")):
            raise ValueError("这不是 WebSocket 握手请求")
        ticket = parse_qs(u.query).get("ticket", [""])[0]
        if not ((ticket and ot_take("term", ticket)) or self._authed()):
            return self._send_json(401, {"error": "unauthorized"})
        if not self._same_origin():
            return self._send_json(403, {"error": "拒绝跨站的 WebSocket 握手"})
        with TERM_LOCK:
            full = len(TERM_SESSIONS) >= TERM_MAX
        if full:
            return self._send_json(503, {"error": "终端会话数已达上限（%d），先关掉几个再开" % TERM_MAX})

        accept = base64.b64encode(hashlib.sha1((h["Sec-WebSocket-Key"] + WS_GUID).encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        if h.get("Sec-WebSocket-Protocol"):     # 客户端提了子协议就得回一个，否则浏览器会判握手失败
            self.send_header("Sec-WebSocket-Protocol", h["Sec-WebSocket-Protocol"].split(",")[0].strip())
        self.end_headers()
        self.close_connection = True            # 这条连接从此只跑 WebSocket，不会再有 HTTP 请求
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # 按键回显不等 Nagle
        except OSError:
            pass

        def bye(code, reason):
            self._ws_send(8, struct.pack("!H", code) + reason.encode("utf-8")[:100])

        op, payload = self._ws_recv()           # 首帧：窗口尺寸（可带起始目录）
        if op is None or op == 8:
            return
        if op != 2 or payload[:1] != b"\x01":
            return bye(1002, "首帧必须是窗口尺寸")
        cols, rows, cwd = term_parse_init(payload[1:])
        argv = _shell_argv()
        if not argv:
            self._ws_event({"type": "error", "message": "找不到可用的 shell（bash / zsh / sh）"})
            return bye(1011, "no shell")
        try:
            proc, master = pty_spawn(argv, term_env(argv[0]), cwd, rows, cols)
        except OSError as e:
            self._ws_event({"type": "error", "message": "shell 启动失败: %s" % e})
            return bye(1011, "spawn failed")
        s = TermSession(self.connection, self.rfile, proc, master)
        with TERM_LOCK:
            TERM_SESSIONS[proc.pid] = {"proc": proc, "sock": self.connection}
        pump = threading.Thread(target=s.pump, daemon=True, name="term-pump")
        pump.start()
        s.emit(1, json.dumps({"type": "ready", "pid": proc.pid}).encode())
        self._term_loop(s, pump)

    def _term_loop(self, s, pump):
        """WebSocket → PTY：一直读到浏览器断开。shell 退出时 pump 会 shutdown 这条连接，把这里叫醒去清理"""
        code, reason = 1000, ""
        try:
            while True:
                op, payload = self._ws_recv()
                if op is None:
                    return
                s.last_rx = time.time()
                if op == 8:                                   # close：记下对方的关闭码，回一个 close 收工
                    if len(payload) >= 2:
                        code = struct.unpack("!H", payload[:2])[0]
                    return
                if op == 9:                                   # ping → pong
                    s.out.append(ws_frame(10, payload))
                elif op == 10:                               # pong：只用来续命
                    continue
                elif payload[:1] == b"\x00":
                    s.write_input(payload[1:])
                elif payload[:1] == b"\x01":
                    s.resize(*term_parse_init(payload[1:])[:2])
                elif payload[:1] == b"\x02":
                    s.paused = True                   # 浏览器渲染不过来了：先不读 PTY
                elif payload[:1] == b"\x03":
                    s.paused = False
        except ValueError as e:                              # 协议不对
            code, reason = 1002, str(e)
        except OSError:
            code, reason = 1006, "连接出错"
        finally:
            s.stop.set()
            pump.join(3)
            self._ws_send(8, struct.pack("!H", code) + reason.encode("utf-8")[:100])
            s.close()

    def _term_http(self, u):
        """GET /api/term/http?ticket=…&cols=…&rows=…[&cwd=…]：WebSocket 被网关挡住时的备用通道。
        响应是一段不结束的 HTTP 字节流，里面跑的是和 WebSocket 一模一样的帧，所以 TermSession 原样复用：
        pump 照常把帧往一个 socketpair 里写，本线程从另一头读出来，按 HTTP 分块写进响应。
        首帧是事件 {"type":"open","sid":…}，之后按键等 POST 都带着这个 sid。"""
        if not ENABLE_TERMINAL:
            raise KeyError("not found")
        q = parse_qs(u.query)
        ticket = q.get("ticket", [""])[0]
        if not ((ticket and ot_take("term", ticket)) or self._authed()):
            return self._send_json(401, {"error": "unauthorized"})
        if not self._same_origin():
            return self._send_json(403, {"error": "拒绝跨站的终端请求"})
        with TERM_LOCK:
            full = len(TERM_SESSIONS) >= TERM_MAX
        if full:
            return self._send_json(503, {"error": "终端会话数已达上限（%d），先关掉几个再开" % TERM_MAX})
        cols, rows, cwd = term_parse_init(json.dumps({
            "cols": q.get("cols", [""])[0], "rows": q.get("rows", [""])[0],
            "cwd": q.get("cwd", [""])[0]}).encode())
        argv = _shell_argv()
        if not argv:
            return self._send_json(500, {"error": "找不到可用的 shell（bash / zsh / sh）"})
        try:
            proc, master = pty_spawn(argv, term_env(argv[0]), cwd, rows, cols)
        except OSError as e:
            return self._send_json(500, {"error": "shell 启动失败: %s" % e})
        a, b = socket.socketpair()                  # pump 往 a 写；本线程从 b 读出来写进响应
        s = TermSession(a, None, proc, master)
        sid = base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
        with TERM_LOCK:
            TERM_SESSIONS[proc.pid] = {"proc": proc, "sock": a}
            HTTP_STREAMS[sid] = s
        pump = threading.Thread(target=s.pump, daemon=True, name="term-pump")
        pump.start()
        s.emit(1, json.dumps({"type": "open", "sid": sid}).encode())
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")    # 分块是手写的，标准库不会替你声明
        self.send_header("Cache-Control", "no-store, no-transform")
        self.send_header("X-Accel-Buffering", "no")     # nginx / APISIX 这类反代：这条响应别缓冲，收到多少转多少
        self.end_headers()
        self.close_connection = True                    # 这条连接从此只跑这一段流
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # 按键回显不等 Nagle
        except OSError:
            pass
        try:
            while True:
                r, _, _ = select.select([b, self.connection], [], [], 1.0)
                if self.connection in r:                # 这条连接上本来不该再来数据：可读 = 对端关了（掐线、关标签页）
                    if self._peer_gone():
                        break
                    self.connection.recv(65536)         # 万一多带了几个字节：读掉，免得 select 空转
                if b in r:
                    data = b.recv(65536)
                    if not data:                        # pump 把 a 那头关了（shell 退出 / 会话收摊）
                        break
                    self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                elif s.stop.is_set():                   # pump 已经收工、这一圈也没数据可读：最后的几帧都转发完了
                    break                                # （先转发再判断，不然退出码那两帧会丢）
            if s.stop.is_set() or not self._peer_gone():
                self.wfile.write(b"0\r\n\r\n")      # 正常收尾
        except OSError:                                 # 浏览器 / 网关把这条流掐了
            pass
        finally:
            with TERM_LOCK:
                HTTP_STREAMS.pop(sid, None)
            s.drop()                                    # 通知 pump 收工
            s.stop.set()
            pump.join(3)
            s.close()

    def _peer_gone(self):
        """对端（浏览器 / 网关）是不是已经关了这条连接：可读但读不出字节 = 收到了 EOF"""
        try:
            return not self.connection.recv(1, socket.MSG_PEEK | _MSG_DONTWAIT)
        except BlockingIOError:
            return False
        except OSError:
            return True

    def _term_http_post(self, u, act):
        """POST /api/term/http/{in|resize|ctrl|close}?sid=…：HTTP 流通道的另一半（浏览器 → PTY）"""
        if not ENABLE_TERMINAL:
            raise KeyError("not found")
        with TERM_LOCK:
            s = HTTP_STREAMS.get(parse_qs(u.query).get("sid", [""])[0])
        if not s:
            raise FileNotFoundError("终端会话不存在或已结束")
        s.last_rx = time.time()
        if act == "close":
            s.drop()
        elif act == "in":
            n = self._content_length(WS_MAX_MSG)
            s.write_input(self.rfile.read(n) if n else b"")
        else:
            d = self._body()
            if act == "resize":
                s.resize(*term_parse_init(json.dumps(d).encode())[:2])
            elif act == "ctrl":
                cmd = str(d.get("cmd") or "")
                if cmd == "2":
                    s.paused = True                     # 浏览器渲染不过来了：先不读 PTY
                elif cmd == "3":
                    s.paused = False
            else:
                raise KeyError("not found")
        return self._send_json(200, {"ok": True})


class PanelServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """对端把连接直接掐掉不算面板出错：平台网关回收空闲的长连接、用户刷新页面中断上传都会这样
        （HTTP/1.1 下线程停在 readline() 等下一个请求，这时被掐就抛 ConnectionResetError）。
        标准库默认为它打一整屏 traceback，会把真正的错误淹掉，所以这里只记一行 debug；其它异常照旧打印"""
        e = sys.exc_info()[1]
        if isinstance(e, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)):
            log.debug("连接被对端断开 %s: %r", client_address, e)
            return
        super().handle_error(request, client_address)


def start_web():
    """启动 Web 面板：优先 PORT，被占用则 +1，最多尝试 10 次"""
    base = WEB_PORT_OVERRIDE or WEB_PORT_DEFAULT
    srv = None
    port = None
    for i in range(10):
        p = base + i
        try:
            srv = PanelServer(("0.0.0.0", p), PanelHandler)
            port = p
            break
        except OSError:
            log.warning("端口 %d 被占用，尝试 %d", p, p + 1)
    if srv is None:
        log.error("Web 面板启动失败：%d-%d 均被占用", base, base + 9)
        return False
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever,
                         kwargs={"poll_interval": 0.5},
                         daemon=True, name="panel-web")
    t.start()
    WEB_STATE["port"] = port
    WEB_STATE["thread"] = t
    WEB_STATE["server"] = srv
    if PANEL_PASSWORD_GENERATED:
        log.info("✅ Web 面板已启动: http://0.0.0.0:%d （已启用密码保护；随机密码: %s）",
                 port, PANEL_PASSWORD)
    else:
        log.info("✅ Web 面板已启动: http://0.0.0.0:%d %s", port,
                 "（已启用密码保护）" if PANEL_PASSWORD else "（未设 PANEL_PASSWORD，无鉴权）")
    return True

# ==================== Part 6: 前端页面 ====================
INDEX_HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>容器面板</title>
<style>
:root{--bg:#0f1420;--card:#171e2e;--line:#253048;--fg:#dfe7f5;--dim:#8b9bb8;--acc:#4f8cff;--ok:#2ecc71;--warn:#f39c12;--bad:#e74c3c}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,Segoe UI,Roboto,"PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:12px 20px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:10}
header h1{font-size:17px;margin:0}
.badge{font-size:12px;padding:2px 10px;border-radius:12px;border:1px solid var(--line);color:var(--dim)}
.badge.ok{color:var(--ok);border-color:var(--ok)}.badge.bad{color:var(--bad);border-color:var(--bad)}
main{max-width:1080px;margin:0 auto;padding:16px 20px 60px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:16px}
h2{margin:0 0 10px;font-size:15px;display:flex;align-items:center;gap:8px}
h2 .r{margin-left:auto;font-weight:400;display:flex;gap:6px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--dim);font-weight:500;white-space:nowrap}
tr:last-child td{border-bottom:none}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.dot.ok{background:var(--ok)}.dot.bad{background:var(--bad)}.dot.warn{background:var(--warn)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:10px}
.kv{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
.kv b{display:block;color:var(--dim);font-size:11px;font-weight:400;margin-bottom:2px}
button{background:var(--acc);color:#fff;border:none;border-radius:6px;padding:5px 12px;font-size:12.5px;cursor:pointer}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--fg)}
button.mini{padding:2px 8px;font-size:12px}
button.danger{background:var(--bad)}
input,textarea{width:100%;background:var(--bg);border:1px solid var(--line);border-radius:6px;color:var(--fg);padding:7px 9px;font:13px/1.4 inherit}
textarea{font-family:ui-monospace,Consolas,monospace;resize:vertical}
label.f{display:block;margin:8px 0 2px;color:var(--dim);font-size:12px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
pre{background:#0a0e18;border:1px solid var(--line);border-radius:8px;padding:10px;overflow:auto;max-height:420px;font-size:12px;white-space:pre-wrap;word-break:break-all}
dialog{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:10px;min-width:340px;max-width:580px;width:92vw;padding:16px}
dialog::backdrop{background:rgba(0,0,0,.55)}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:var(--dim)}
.cmd{max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:inline-block;vertical-align:middle}
/* ── 页签 / 视图 ── */
body{display:flex;flex-direction:column;min-height:100vh}
main{flex:1;display:flex;flex-direction:column;width:100%;min-height:0}
main.wide{max-width:none;padding-bottom:14px}
.view[hidden]{display:none!important}        /* #view-term 的 display:flex 优先级更高，不加 !important 藏不住 */
.tabs{display:flex;gap:2px;margin:0 6px}
.tabs button{background:transparent;border:1px solid transparent;color:var(--dim);padding:4px 13px;border-radius:6px;font-size:13px}
.tabs button.on{color:var(--fg);background:var(--card);border-color:var(--line)}
.tabs button[hidden]{display:none}
/* ── 网页终端 ── */
/* 终端页签下 body 必须是定高：flex 子项的高度才会按视口算，终端才能吃满剩余高度、页面自己不出滚动条 */
body.term-on{height:100vh;overflow:hidden}
#view-term{flex:1;display:flex;flex-direction:column;min-height:320px}
.term-bar{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:8px}
#term-box{flex:1;min-height:0;position:relative;background:#0a0e18;border:1px solid var(--line);border-radius:8px;padding:6px 2px 2px 8px;overflow:hidden}
.term-mask{position:absolute;inset:0;z-index:5;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;background:rgba(10,14,24,.9);color:var(--dim);font-size:13px;text-align:center;padding:20px;line-height:1.7;pointer-events:none}
.term-mask button{pointer-events:auto}     /* 遮罩本身不抢焦点：点它等于点终端，回车重连才管用 */
.term-mask[hidden]{display:none}
/* ── 文件管理 ── */
#view-files{min-height:62vh}
.bar{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:8px}
.bar[hidden]{display:none}
#fm-bulk{min-height:27px}                     /* 常驻且高度固定：选中时表格不能往下跳，否则双击的第二下会点到别的行 */
.crumbs{display:flex;align-items:center;flex-wrap:wrap;font-size:13px;flex:1;min-width:200px}
.crumbs a{color:var(--acc);text-decoration:none;padding:2px 6px;border-radius:4px;white-space:nowrap}
.crumbs a:hover{background:var(--bg)}
.crumbs i{color:var(--dim);font-style:normal}
table.fm{table-layout:fixed}
table.fm th:nth-child(1){width:30px}
table.fm th:nth-child(3){width:82px}
table.fm th:nth-child(4){width:138px}
table.fm th:nth-child(5){width:92px}
table.fm th:nth-child(6){width:96px}
table.fm th[data-k]{cursor:pointer;user-select:none}
table.fm td{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
table.fm td.ops{text-overflow:clip}
table.fm td.ops button{visibility:hidden;padding:1px 8px}
table.fm tr:hover td{background:rgba(79,140,255,.07)}
table.fm tr:hover td.ops button{visibility:visible}
table.fm tr.sel td{background:rgba(79,140,255,.16)}
table.fm tr.sel td.ops button{visibility:visible}
.dz{display:none;border:2px dashed var(--acc);border-radius:8px;padding:24px;text-align:center;color:var(--acc);margin-bottom:8px}
.dz.on{display:block}
#fm-menu{position:fixed;display:none;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:4px;z-index:60;min-width:160px;box-shadow:0 8px 24px rgba(0,0,0,.45)}
#fm-menu button{display:block;width:100%;text-align:left;background:transparent;color:var(--fg);border:none;border-radius:5px;padding:6px 10px;font-size:12.5px}
#fm-menu button:hover{background:var(--bg)}
#fm-menu button.danger{color:var(--bad)}
.ups{display:flex;flex-direction:column;gap:4px;margin-top:8px}
.up{display:grid;grid-template-columns:minmax(0,1fr) 120px 120px;gap:8px;align-items:center;font-size:12px}
.up .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.up .pb{background:var(--bg);border:1px solid var(--line);border-radius:5px;height:8px;overflow:hidden}
.up .pb i{display:block;height:100%;background:var(--acc);width:0}
#edit-body{height:56vh;font-size:12.5px;line-height:1.45;white-space:pre;tab-size:4;resize:vertical}
#edit-body:focus{outline:none;border-color:var(--acc)}   /* 光标本身就说明焦点在这，不要再画一圈白色默认轮廓 */
#dlgEdit{max-width:94vw;width:94vw}
#view-img{display:block;max-width:100%;max-height:72vh;margin:0 auto;border-radius:4px}
@media(max-width:680px){
  table.fm th:nth-child(4),table.fm td:nth-child(4),table.fm th:nth-child(5),table.fm td:nth-child(5){display:none}
  header{gap:6px;padding:8px 12px}
  main{padding:12px 12px 40px}
}
</style>
</head>
<body>
<header>
  <h1>🛰️ Alpine 容器面板</h1>
  <nav class="tabs">
    <button id="tab-home" onclick="showView('home')">概览</button>
    <button id="tab-term" onclick="showView('term')">终端</button>
    <button id="tab-files" onclick="showView('files')">文件</button>
  </nav>
  <span class="badge" id="b-ssh">SSH · --</span>
  <span class="badge" id="b-tun">隧道 · --</span>
  <span class="badge" id="b-web">面板 · --</span>
  <span style="flex:1"></span>
  <span class="mono" id="uptime"></span>
</header>
<main id="main">
<div class="view" id="view-home">
  <section>
    <h2>系统信息</h2>
    <div class="grid" id="sys"></div>
  </section>
  <section>
    <h2>监听端口<span class="r"><button class="ghost mini" onclick="loadAll()">刷新</button></span></h2>
    <table><thead><tr><th>端口</th><th>协议</th><th>进程</th><th>说明</th></tr></thead>
    <tbody id="ports"></tbody></table>
  </section>
  <section>
    <h2>应用保活<span class="r"><button onclick="openAdd()">＋ 添加应用</button></span></h2>
    <table><thead><tr><th>状态</th><th>名称</th><th>命令</th><th>重启</th><th>操作</th></tr></thead>
    <tbody id="apps"></tbody></table>
  </section>
  <section>
    <h2>配置</h2>
    <label class="f">SSH 公钥（每行一条；保存后写入 authorized_keys 立即生效）</label>
    <textarea id="cfg-key" rows="4" placeholder="ssh-ed25519 AAAA..."></textarea>
    <label class="f">Cloudflare Tunnel Token（留空 = 不修改；保存后自动重启隧道）</label>
    <input id="cfg-token" type="password" autocomplete="off">
    <div class="row" style="margin-top:10px">
      <button onclick="saveKey()">保存公钥</button>
      <button onclick="saveToken()">保存 Token</button>
      <span class="mono" id="cfg-msg"></span>
    </div>
  </section>
</div>
<div class="view" id="view-term" hidden>
  <div class="term-bar">
    <span class="mono" id="term-info"></span>
    <span class="mono" id="term-mode" hidden title="这个面板前面的网关不支持 WebSocket，终端改走 HTTP 流：功能相同，只是按键回显略慢一点"
      style="color:var(--dim);border:1px solid var(--line);border-radius:4px;padding:0 5px;font-size:11px">HTTP 流</span>
    <span style="flex:1"></span>
    <button class="ghost mini" onclick="termPaste()">粘贴</button>
    <button class="ghost mini" onclick="termClear()">清屏</button>
    <button class="ghost mini" onclick="termDisconnect()">断开</button>
  </div>
  <div id="term-box"><div class="term-mask" id="term-mask" hidden></div></div>
</div>
<div class="view" id="view-files" hidden>
  <div class="bar">
    <button class="ghost mini" id="fm-up" onclick="fmUp()" title="上级目录">↰</button>
    <nav class="crumbs" id="fm-crumbs"></nav>
    <input id="fm-search" placeholder="筛选当前目录…" style="width:170px" oninput="fmRender()">
  </div>
  <div class="bar">
    <button class="mini" onclick="fmPick()" title="也可以直接把文件拖进来">⤒ 上传</button>
    <button class="ghost mini" onclick="fmMkdir()">＋ 文件夹</button>
    <button class="ghost mini" onclick="fmNewFile()">＋ 文件</button>
    <button class="ghost mini" onclick="fmPull()">⇩ 从 URL 拉取</button>
    <label style="margin-left:6px;font-size:12px;color:var(--dim)"><input type="checkbox" id="fm-dot" checked onchange="fmRender()" style="width:auto"> 隐藏文件</label>
    <span style="flex:1"></span>
    <span class="mono" id="fm-disk"></span>
  </div>
  <div class="bar" id="fm-bulk">
    <span class="mono" id="fm-selinfo"></span>
    <button class="ghost mini" onclick="fmBulk('move')">移动</button>
    <button class="ghost mini" onclick="fmBulk('copy')">复制</button>
    <button class="ghost mini" onclick="fmBulk('compress')">压缩</button>
    <button class="ghost mini" onclick="fmBulk('download')">下载</button>
    <button class="danger mini" onclick="fmBulk('delete')">删除</button>
    <button class="ghost mini" onclick="fmSelectNone()">取消选择</button>
  </div>
  <div class="dz" id="fm-dz">松手就把文件上传到当前目录（文件夹会连同里面的东西一起传）</div>
  <section style="padding:0">
    <table class="fm"><thead><tr>
      <th><input type="checkbox" id="fm-all" onchange="fmAll(this.checked)" aria-label="全选"></th>
      <th data-k="name">名称</th><th data-k="size">大小</th><th data-k="mtime">修改时间</th><th>权限</th><th></th>
    </tr></thead><tbody id="fm-body"></tbody></table>
  </section>
  <div class="ups" id="fm-ups"></div>
  <span class="mono" id="fm-msg"></span>
  <input type="file" id="fm-file" multiple hidden>
</div>
</main>
<div id="fm-menu"></div>
<dialog id="dlgEdit">
  <h2 style="margin-top:0">编辑 <span class="mono" id="edit-path"></span>
    <span class="r"><span class="mono" id="edit-stat"></span>
    <button class="ghost mini" onclick="fmEditClose()">关闭</button>
    <button class="mini" onclick="fmSave()">保存（Ctrl+S）</button></span></h2>
  <textarea id="edit-body" spellcheck="false" wrap="off"></textarea>
</dialog>
<dialog id="dlgView">
  <h2 style="margin-top:0">预览 <span class="mono" id="view-name"></span>
    <span class="r"><button class="ghost mini" onclick="$('dlgView').close()">关闭</button></span></h2>
  <img id="view-img" alt="">
</dialog>
<dialog id="dlgApp">
  <h2 id="dlg-title" style="margin-top:0">添加应用</h2>
  <input type="hidden" id="f-id">
  <label class="f">名称</label><input id="f-name" placeholder="my-app">
  <label class="f">启动命令（shell）</label><textarea id="f-cmd" rows="2" placeholder="python3 /home/container/main.py"></textarea>
  <label class="f">工作目录（可选，默认容器主目录）</label><input id="f-cwd">
  <label class="f">连续失败重试上限（0 = 无限；指数退避 5s→300s）</label><input id="f-retry" type="number" value="0" min="0">
  <div class="row" style="margin-top:10px">
    <label><input type="checkbox" id="f-enabled" checked> 启用</label>
    <label><input type="checkbox" id="f-auto" checked> 随面板启动</label>
    <span style="flex:1"></span>
    <button class="ghost" onclick="dlgApp.close()">取消</button>
    <button onclick="saveApp()">保存</button>
  </div>
</dialog>
<dialog id="dlgLog">
  <h2 style="margin-top:0">日志 <span class="mono" id="log-name"></span>
    <span class="r"><button class="ghost mini" onclick="loadLog()">刷新</button>
    <button class="ghost mini" onclick="dlgLog.close()">关闭</button></span></h2>
  <pre id="log-body">(空)</pre>
</dialog>
'''
INDEX_HTML += r'''<script>
var $=function(id){return document.getElementById(id)};
var PIN=sessionStorage.getItem("panel_pin")||null, ST=null, LOGID=null;
var VIEW="home";
function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,function(c){
  return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c];});}
function b64(s){var u=new TextEncoder().encode(s),a="";for(var i=0;i<u.length;i++)a+=String.fromCharCode(u[i]);return btoa(a)}
function fmtUp(s){var d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);
  return (d?d+"天 ":"")+h+"小时"+m+"分";}
/* raw(): 拿原始 Response（文件读写要用）；401 时弹框要密码并记住，和原来一样 */
async function raw(path,opt){
  opt=opt||{};
  opt.headers=Object.assign({},opt.headers||{});
  if(PIN)opt.headers.Authorization="Basic "+b64(":"+PIN);
  var r=await fetch(path,opt);
  if(r.status===401){
    var p=prompt("面板已启用密码保护，请输入 PANEL_PASSWORD：");
    if(p===null)throw new Error("未授权");
    PIN=p;sessionStorage.setItem("panel_pin",p);
    opt.headers.Authorization="Basic "+b64(":"+p);
    r=await fetch(path,opt);
  }
  return r;
}
async function api(path,opt){
  opt=opt||{};
  opt.headers=Object.assign({"Content-Type":"application/json"},opt.headers||{});
  var r=await raw(path,opt);
  var j=await r.json().catch(function(){return{}});
  if(!r.ok)throw new Error(j.error||("HTTP "+r.status));
  return j;
}
async function loadAll(){
  try{ST=await api("/api/status")}catch(e){console.warn(e);return}
  var s=ST;
  $("b-ssh").textContent="SSH · "+(s.ssh.running?("运行("+s.ssh.mode+")"):"未运行");
  $("b-ssh").className="badge "+(s.ssh.running?"ok":"bad");
  $("b-tun").textContent="隧道 · "+(s.tunnel.running?"运行":(s.tunnel.token_set?"未运行":"未配置"));
  $("b-tun").className="badge "+(s.tunnel.running?"ok":"bad");
  $("b-web").textContent="面板 · :"+s.web_port;
  $("b-web").className="badge ok";
  $("uptime").textContent="已运行 "+fmtUp(s.uptime);
  $("sys").innerHTML=[["架构",s.arch],["系统",s.suite],["主机名",s.hostname],
    ["内存",s.mem],["Python",s.python],["SSH 端口",s.ssh.port]]
    .map(function(x){return '<div class="kv"><b>'+x[0]+"</b>"+esc(x[1])+"</div>"}).join("");
  $("ports").innerHTML=s.ports.map(function(p){
    return "<tr><td class='mono'>"+p.port+"</td><td>"+p.proto+"</td><td class='mono' title='"+
      esc(p.cmdline)+"'>"+esc(p.process)+"</td><td>"+esc(p.label)+"</td></tr>";}).join("")
    ||"<tr><td colspan=4 class='mono'>无对外监听端口</td></tr>";
  $("apps").innerHTML=s.apps.map(function(a){
    var dot=a.running?"ok":(a.enabled?"warn":"bad");
    var st=a.running?("运行中 pid:"+a.pid):(a.enabled?(esc(a.status||"已停止")):"已禁用");
    return "<tr><td><span class='dot "+dot+"'></span>"+st+"</td><td>"+esc(a.name)+
      "</td><td><span class='cmd mono' title=\""+esc(a.command)+"\">"+esc(a.command)+
      "</span></td><td>"+a.restarts+"</td><td>"+
      "<button class='mini' onclick=\"appAct('"+a.id+"','start')\">启动</button>"+
      "<button class='mini ghost' onclick=\"appAct('"+a.id+"','stop')\">停止</button>"+
      "<button class='mini ghost' onclick=\"showLog('"+a.id+"')\">日志</button>"+
      "<button class='mini ghost' onclick=\"openEdit('"+a.id+"')\">编辑</button>"+
      "<button class='mini danger' onclick=\"delApp('"+a.id+"')\">删除</button></td></tr>";
  }).join("")||"<tr><td colspan=5 class='mono'>暂无应用，点击右上角添加</td></tr>";
  if(document.activeElement!==$("cfg-key"))$("cfg-key").value=s.config.ssh_key||"";
  $("cfg-token").placeholder=s.config.token_masked||"尚未配置";
  showView(VIEW,false);                                      // 拿到功能开关了：同步页签的可见性
}
async function appAct(id,act){
  try{await api("/api/apps/"+id+"/"+act,{method:"POST"})}catch(e){alert(e.message)}
  loadAll();
}
async function delApp(id){
  if(!confirm("确定删除该应用？进程将被终止。"))return;
  try{await api("/api/apps/"+id,{method:"DELETE"})}catch(e){alert(e.message)}
  loadAll();
}
function openAdd(){
  $("dlg-title").textContent="添加应用";$("f-id").value="";$("f-name").value="";
  $("f-cmd").value="";$("f-cwd").value="";$("f-retry").value=0;
  $("f-enabled").checked=true;$("f-auto").checked=true;
  dlgApp.showModal();
}
function openEdit(id){
  var a=null;
  for(var i=0;i<ST.apps.length;i++)if(ST.apps[i].id===id)a=ST.apps[i];
  if(!a)return;
  $("dlg-title").textContent="编辑应用";$("f-id").value=a.id;
  $("f-name").value=a.name;$("f-cmd").value=a.command;$("f-cwd").value=a.cwd;
  $("f-retry").value=a.max_retries||0;
  $("f-enabled").checked=!!a.enabled;$("f-auto").checked=!!a.autostart;
  dlgApp.showModal();
}
async function saveApp(){
  var body={name:$("f-name").value.trim(),command:$("f-cmd").value.trim(),
    cwd:$("f-cwd").value.trim(),enabled:$("f-enabled").checked,
    autostart:$("f-auto").checked,max_retries:+$("f-retry").value||0};
  if(!body.command){alert("命令不能为空");return}
  var id=$("f-id").value;
  try{
    if(id)await api("/api/apps/"+id,{method:"PUT",body:JSON.stringify(body)});
    else await api("/api/apps",{method:"POST",body:JSON.stringify(body)});
  }catch(e){alert(e.message);return}
  dlgApp.close();loadAll();
}
function showLog(id){LOGID=id;dlgLog.showModal();loadLog()}
async function loadLog(){
  try{
    var j=await api("/api/apps/"+LOGID+"/logs?tail=400");
    $("log-body").textContent=j.log||"(空)";
  }catch(e){$("log-body").textContent="读取失败: "+e.message}
}
function msg(t){$("cfg-msg").textContent=t;setTimeout(function(){$("cfg-msg").textContent=""},5000)}
async function saveKey(){
  try{
    await api("/api/config/ssh-key",{method:"POST",
      body:JSON.stringify({value:$("cfg-key").value})});
    msg("✅ 公钥已保存并写入 authorized_keys");
  }catch(e){msg("❌ "+e.message)}
  loadAll();
}
async function saveToken(){
  var v=$("cfg-token").value.trim();
  if(!v){msg("Token 留空，未修改");return}
  try{
    var r=await api("/api/config/cloudflared-token",{method:"POST",
      body:JSON.stringify({value:v})});
    $("cfg-token").value="";
    msg("✅ Token 已保存"+(r.restarted?"，隧道已重启":"（隧道未重启，见日志）"));
  }catch(e){msg("❌ "+e.message)}
  loadAll();
}
/* ───────── 页签 ───────── */
function showView(v,push){
  var f=(ST&&ST.features)||{terminal:true,files:true};
  if(v==="term"&&!f.terminal)v="home";
  if(v==="files"&&!f.files)v="home";
  VIEW=v;
  $("tab-term").hidden=!f.terminal;
  $("tab-files").hidden=!f.files;
  ["home","term","files"].forEach(function(x){
    $("view-"+x).hidden=(x!==v);
    $("tab-"+x).className=(x===v?"on":"");
  });
  $("main").className=(v==="home"?"":"wide");
  document.body.className=(v==="term")?"term-on":"";
  if(push!==false&&("#"+v)!==location.hash){try{history.replaceState(null,"","#"+v)}catch(e){}}
  if(v==="term")termEnsure();
  if(v==="files"&&FM.path===null)fmLoad("/");
}

/* ───────── 网页终端（协议见 app.py 的 Part 5.5）───────── */
var TERM=null,WS=null,FIT=null,TERM_CWD=null,TERM_STATE="idle",TERM_EXIT=null,TERM_TITLE="",TERM_BUSY=false;
var W_PEND=0,W_PAUSE=false,XT_LOADING=false,FIT_T=0,XT_BAD=[];
var XT_VER={xterm:"5.5.0",fit:"0.10.0",weblinks:"0.11.0",unicode11:"0.8.0"};
var ENC=new TextEncoder(),DEC=new TextDecoder();

/* 终端组件的来源，按顺序试：面板配置的自有端点 → jsDelivr → unpkg */
function xtSources(){
  var out=[],b=(ST&&ST.assets_base)||"",V=XT_VER;
  var pk=[["@xterm/xterm",V.xterm,"xterm.js"],["@xterm/addon-fit",V.fit,"addon-fit.js"],
    ["@xterm/addon-web-links",V.weblinks,"addon-web-links.js"],["@xterm/addon-unicode11",V.unicode11,"addon-unicode11.js"]];
  if(b)out.push({css:b+"/xterm/"+V.xterm+"/xterm.css",
    js:pk.map(function(p){return b+"/xterm/"+V.xterm+"/"+p[2]})});
  ["https://cdn.jsdelivr.net/npm/","https://unpkg.com/"].forEach(function(cdn){
    out.push({css:cdn+"@xterm/xterm@"+V.xterm+"/css/xterm.css",
      js:pk.map(function(p){return cdn+p[0]+"@"+p[1]+"/lib/"+p[2]})});
  });
  return out;
}
function addNode(tag,attrs){
  return new Promise(function(res,rej){
    var e=document.createElement(tag),t=setTimeout(function(){rej(new Error("超时 "+(attrs.src||attrs.href)))},15000);
    for(var k in attrs)e[k]=attrs[k];
    e.onload=function(){clearTimeout(t);res(e)};
    e.onerror=function(){clearTimeout(t);rej(new Error("打不开 "+(attrs.src||attrs.href)))};
    document.head.appendChild(e);
  });
}
/* 一个来源的文件要么全部加载成功，要么全部撤掉、换下一个来源 */
/* addon 的 UMD 包把类挂在同名的命名空间对象下面（FitAddon.FitAddon）；主包是直接暴露 Terminal */
function xtAddon(name){
  return (window[name]&&typeof window[name][name]==="function")?window[name][name]:window[name];
}
function xtReady(){return typeof window.Terminal==="function"&&typeof xtAddon("FitAddon")==="function"}
async function xtLoad(){
  if(xtReady())return;
  var errs=[];
  for(var i=0;i<xtSources().length;i++){
    if(XT_BAD[i])continue;
    var src=xtSources()[i],nodes=[];
    try{
      nodes.push(await addNode("link",{rel:"stylesheet",href:src.css}));
      for(var j=0;j<src.js.length;j++)nodes.push(await addNode("script",{src:src.js[j]}));
      if(!xtReady())throw new Error("资源不完整");
      return;
    }catch(e){errs.push(String(e.message||e));XT_BAD[i]=true;nodes.forEach(function(n){n.remove()})}
  }
  throw new Error(errs.join("；")||"没有可用的来源");
}
function termMask(html,retry){
  var m=$("term-mask");
  if(html===null){m.hidden=true;return}
  m.hidden=false;
  m.innerHTML="<div>"+html+"</div><div class='row' style='justify-content:center'>"+
    (retry?"<button onclick='termReconnect()'>重新连接</button>":"")+
    "<button class='ghost' onclick='showView(\"home\")'>返回概览</button></div>";
}
function termInfo(){
  $("term-info").textContent=(TERM_BUSY?"● ":"")+(TERM_TITLE||"");
}
async function termEnsure(){
  if(TERM){termFit();return}
  if(XT_LOADING)return;
  XT_LOADING=true;                              // 一进来就占位：下面要 await，这期间再被调一次（状态刷新就会）不能让它也往下走
  if(!ST){try{ST=await api("/api/status")}catch(e){XT_LOADING=false;return termMask("连不上面板接口："+esc(e.message),true)}}
  if(!ST.features.terminal){XT_LOADING=false;return termMask("这个面板关闭了网页终端（ENABLE_TERMINAL=false）",false)}
  termMask("正在加载终端组件 xterm.js …",false);
  try{await xtLoad()}
  catch(e){XT_LOADING=false;return termMask("终端组件加载失败，请检查网络后重试：<br><span class='mono'>"+esc(e.message)+"</span>",true)}
  try{
    var t=TERM=new Terminal({
      cursorBlink:true,fontSize:13,scrollback:5000,macOptionIsMeta:true,allowProposedApi:true,
      fontFamily:'ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono","Noto Sans Mono CJK SC",monospace',
      theme:{background:"#0a0e18",foreground:"#dfe7f5",cursor:"#dfe7f5",selectionBackground:"#3d5a8a"}});
    try{t.loadAddon(new (xtAddon("Unicode11Addon"))());t.unicode.activeVersion="11"}catch(e){}   // 中文全角、emoji 的宽度按 Unicode 11 算，否则会错位
    try{t.loadAddon(new (xtAddon("WebLinksAddon"))())}catch(e){}
    t.loadAddon(FIT=new (xtAddon("FitAddon"))());
    t.onData(function(s){termCmd(0,ENC.encode(s))});
    t.onBinary(function(s){var u=new Uint8Array(s.length);for(var i=0;i<s.length;i++)u[i]=s.charCodeAt(i)&255;termCmd(0,u)});
    t.onResize(function(sz){termCmd(1,JSON.stringify({cols:sz.cols,rows:sz.rows}))});
    t.onTitleChange(function(ti){TERM_TITLE=ti||"";termInfo()});
    t.onSelectionChange(function(){if(t.getSelection()){try{document.execCommand("copy")}catch(e){}}});   // 选中即复制
    t.onKey(function(e){if(e.domEvent.key==="Enter"&&TERM_STATE==="closed")termReconnect()});
    t.open($("term-box"));
    termFit();
  }catch(e){                                                 // 组件加载了却初始化不了：把原因摆出来，别让人对着「加载中」干等
    TERM=null;FIT=null;XT_LOADING=false;
    return termMask("终端初始化失败："+esc(e.message),true);
  }
  XT_LOADING=false;
  termConnect();
}
function termFit(){if(TERM&&VIEW==="term"){try{FIT.fit()}catch(e){}}}
window.addEventListener("resize",function(){clearTimeout(FIT_T);FIT_T=setTimeout(termFit,150)});
function termFrame(c,body){
  var b=(typeof body==="string")?ENC.encode(body):body,u=new Uint8Array(b.length+1);
  u[0]=c;u.set(b,1);return u;
}
var TH=null,TH_PUMPING=false;      // HTTP 流模式的连接 TH = {sid, open, dead, closing, q:[], abort}
function termOnline(){return !!(WS&&WS.readyState===1)||!!(TH&&TH.open)}     // 终端此刻连着（WebSocket 或 HTTP 流）
function termMode(on){$("term-mode").hidden=!on}
function termCmd(c,body){
  if(TH)return thSend(c,(typeof body==="string")?ENC.encode(body):body);
  if(WS&&WS.readyState===1)WS.send(termFrame(c,body))
}
function termOut(u8){
  W_PEND++;
  TERM.write(u8,function(){
    W_PEND--;
    if(W_PAUSE&&W_PEND<=1){W_PAUSE=false;termCmd(3,"")}     // 渲染追上了：让面板继续读 PTY
  });
  if(!W_PAUSE&&W_PEND>16){W_PAUSE=true;termCmd(2,"")}       // 积压太多（比如 cat 大文件）：先让面板别往这边灌
}
function termOnFrame(p){                                    // 一条完整的数据帧，首字节是命令；WebSocket 和 HTTP 流的帧格式相同
  var c=p[0],m;
  if(c===0)return termOut(p.subarray(1));
  if(c!==1)return;
  try{m=JSON.parse(DEC.decode(p.subarray(1)))}catch(e){return}
  if(m.type==="open"){                                      // 只有 HTTP 流模式会收到：带着会话号，之后的 POST 都用它
    if(!TH||TH.sid)return;
    TH.sid=m.sid;TH.open=true;TERM_STATE="open";termMask(null);TERM.focus();thPump();   // 连接期间敲的键现在才发得出去
  }
  else if(m.type==="busy"){TERM_BUSY=!!m.busy;termInfo()}
  else if(m.type==="exit")TERM_EXIT=m.code;
  else if(m.type==="error")TERM.write("\r\n\x1b[31m[面板] "+m.message+"\x1b[0m\r\n");
}
function termConnecting(){TERM_STATE="connecting";TERM_EXIT=null;TERM_BUSY=false;termInfo();termMask("正在连接…",false)}
function termClosed(why){                                   // 连接没了（两种通道共用）：把界面摆好
  var userClosed=(TERM_STATE==="closing");
  TERM_STATE="closed";TERM_BUSY=false;termInfo();
  if(TERM_EXIT!==null)termMask("会话已结束（退出码 "+TERM_EXIT+"）",true);
  else if(userClosed)termMask("已断开",true);
  else termMask("连接断开了"+(why?"（"+esc(why)+"）":"")+
    "<br><span class='mono'>按回车或点按钮重新连接，会新开一个 shell</span>",true);
}

/* ── HTTP 流模式 ──
   有些平台的网关不认 WebSocket（升级请求一律 403）。这时输出改走一条不结束的 GET 响应，里面是和 WebSocket
   一样的帧；按键、改窗口等用 POST 发。对上面 termOnFrame / termOut 来说两种通道没有区别。 */
function termPost(act,body,json){
  if(!TH||!TH.sid)return Promise.reject(new Error("终端还没连上"));
  return raw("/api/term/http/"+act+"?sid="+encodeURIComponent(TH.sid),{method:"POST",
    headers:{"Content-Type":json?"application/json":"application/octet-stream"},body:body});
}
function thSend(c,u8){
  if(!TH||TH.dead)return;
  var p;
  if(c===0){TH.q.push(u8);return thPump()}                  // 按键：排队，由 thPump 按顺序发
  if(c===1){var sz;try{sz=JSON.parse(DEC.decode(u8))}catch(e){return}p=termPost("resize",JSON.stringify(sz),true)}
  else if(c===2||c===3)p=termPost("ctrl",JSON.stringify({cmd:c}),true)     // 暂停 / 恢复输出
  else if(c===10)p=termPost("ctrl",JSON.stringify({cmd:10}),true)         // 心跳应答：面板据此知道这边还活着
  else return;
  p.catch(function(){});                                    // 连接已经断了的话流那边会报，这里不用再报一次
}
async function thPump(){
  if(TH_PUMPING)return;
  TH_PUMPING=true;
  var h=TH;
  try{
    while(TH===h&&h.sid&&!h.dead&&h.q.length){               // 会话号到了才发；一次只发一个 POST：顺序有保证，手快时排队的按键合成一段
      var parts=h.q.splice(0),n=0,i;
      for(i=0;i<parts.length;i++)n+=parts[i].length;
      var body=new Uint8Array(n);
      for(i=n=0;i<parts.length;i++){body.set(parts[i],n);n+=parts[i].length}
      var r=await termPost("in",body,false);
      if(!r.ok)throw new Error((await r.json().catch(function(){return{}})).error||("HTTP "+r.status));
    }
  }catch(e){if(TH===h)termHttpEnd("按键没发出去："+e.message)}
  finally{TH_PUMPING=false;if(TH&&TH!==h&&TH.sid&&TH.q.length)thPump()}
}
function termFrames(on){                                    // 把收到的字节流切成帧（面板发的帧不带掩码）
  var buf=new Uint8Array(0);
  return function(u8){
    var n=new Uint8Array(buf.length+u8.length),i=0,op,ln,pos,k;
    n.set(buf);n.set(u8,buf.length);buf=n;
    while(buf.length-i>=2){
      op=buf[i]&15;ln=buf[i+1]&127;pos=i+2;
      if(ln===126){if(buf.length-pos<2)break;ln=buf[pos]<<8|buf[pos+1];pos+=2}
      else if(ln===127){if(buf.length-pos<8)break;ln=0;for(k=0;k<8;k++)ln=ln*256+buf[pos+k];pos+=8}
      if(buf.length-pos<ln)break;
      on(op,buf.subarray(pos,pos+ln));
      i=pos+ln;
    }
    buf=buf.subarray(i);
  };
}
function thOnFrame(op,p){
  if(!TH)return;
  if(op===9)return thSend(10,null);                         // 面板的心跳：回一个
  if(op===8){TH.closing=true;return}                        // 面板发的 close（shell 退出了）：流随后就结束
  if(op===2)termOnFrame(p);
}
function termHttpEnd(why){
  if(!TH)return;
  TH=null;termMode(false);
  termClosed(why);
}
async function termConnectHttp(){
  if(TH){var oh=TH;TH=null;termMode(false);try{oh.abort.abort()}catch(e){}}   // 上一个连接别留着占会话
  termConnecting();
  var t;
  try{t=await api("/api/term",{method:"POST"})}              // 密码不对会在这里弹框
  catch(e){TERM_STATE="closed";return termMask("建立不了终端会话："+esc(e.message),true)}
  var h=TH={sid:null,open:false,dead:false,closing:false,q:[],abort:new AbortController()},why="";
  termMode(true);
  var watch=setTimeout(function(){                          // 迟迟收不到第一帧：多半是中间有代理把流式响应整个缓冲了
    if(TH===h&&!h.open){h.why="20 秒没收到面板的任何数据（面板前面的代理可能不支持流式响应）";h.abort.abort()}
  },20000);
  try{
    var r=await raw("/api/term/http?ticket="+encodeURIComponent(t.ticket)+"&cols="+TERM.cols+"&rows="+TERM.rows+
      "&cwd="+encodeURIComponent(TERM_CWD||"/"),{headers:{"Accept":"application/octet-stream"},signal:h.abort.signal});
    if(!r.ok)throw new Error((await r.json().catch(function(){return{}})).error||("HTTP "+r.status));
    if(!r.body)throw new Error("这个浏览器不支持读取流式响应");
    var rd=r.body.getReader(),feed=termFrames(thOnFrame);
    for(;;){
      var ch=await rd.read();
      if(TH!==h)return;                                     // 被新的连接替换了
      if(ch.done)break;
      if(ch.value.length)feed(ch.value);
    }
    why=h.closing?"":"面板结束了这条连接";
  }catch(e){why=e.name==="AbortError"?(h.why||""):(h.why||("连接建立不了："+e.message))}
  clearTimeout(watch);
  if(TH===h)termHttpEnd(why);
}
async function termConnect(){
  if(WS){var old=WS;WS=null;old.onclose=null;try{old.close()}catch(e){}}
  if(TH){var oh=TH;TH=null;termMode(false);try{oh.abort.abort()}catch(e){}}
  termConnecting();
  var http=false;
  try{http=sessionStorage.getItem("term_http")==="1"}catch(e){}   // 这个页面已经确认过：网关不认 WebSocket，别再白试
  if(http)return termConnectHttp();
  var t;
  try{t=await api("/api/term",{method:"POST"})}              // 换一张一次性门票；密码不对会在这里弹框
  catch(e){TERM_STATE="closed";return termMask("建立不了终端会话："+esc(e.message),true)}
  var ws,url=(location.protocol==="https:"?"wss://":"ws://")+location.host+"/api/ws?ticket="+encodeURIComponent(t.ticket);
  try{ws=WS=new WebSocket(url)}
  catch(e){WS=null;return termConnectHttp()}                  // 浏览器连 WebSocket 都不让建（比如被当成混合内容拦了）
  ws.binaryType="arraybuffer";
  ws.onopen=function(){
    if(ws!==WS)return;
    TERM_STATE="open";termMask(null);
    ws.send(termFrame(1,JSON.stringify({cols:TERM.cols,rows:TERM.rows,cwd:TERM_CWD||"/"})));   // 首帧：窗口尺寸 + 起始目录
    TERM.focus();
  };
  ws.onmessage=function(ev){if(ws!==WS)return;termOnFrame(new Uint8Array(ev.data))};
  ws.onclose=function(ev){
    if(ws!==WS)return;                                       // 被替换掉的旧连接，别来动界面
    if(TERM_STATE==="connecting"){                           // 压根没连上（多半是网关不认 WebSocket，握手直接被拒）：换 HTTP 流，并记住
      WS=null;
      try{sessionStorage.setItem("term_http","1")}catch(e){}
      return termConnectHttp();
    }
    WS=null;
    termClosed(ev.code&&ev.code!==1006?("代码 "+ev.code):"");
  };
  ws.onerror=function(){};
}
function termReconnect(){
  if(!TERM)return termEnsure();
  if((WS&&WS.readyState<2)||TH)return;                       // 正在连，或者已经连上（两种通道都算）
  TERM.reset();
  termConnect();
}
function termDisconnect(){
  TERM_STATE="closing";
  if(TH){TH.dead=true;termPost("close","{}",true).catch(function(){});try{TH.abort.abort()}catch(e){}}
  else if(WS&&WS.readyState===1)WS.close(1000);
}
function termPaste(){
  if(!TERM)return;
  if(navigator.clipboard&&navigator.clipboard.readText)
    navigator.clipboard.readText().then(function(t){if(t){TERM.paste(t)}TERM.focus()}).catch(function(){TERM.focus()});
  else TERM.focus();
}
function termClear(){if(TERM)TERM.clear()}
$("term-box").addEventListener("contextmenu",function(e){e.preventDefault();termPaste()});   // 右键 = 粘贴，和常见终端一致
/* 前台有程序在跑的时候，关页面/刷新会连带把它结束掉：只有这种时候才挽留一下 */
window.addEventListener("beforeunload",function(e){
  if(termOnline()&&TERM_BUSY){e.preventDefault();e.returnValue=""}
});

/* ───────── 文件管理（接口见 app.py 的 Part 5.6）─────────
   路径都是面板里的「虚拟绝对路径」：根目录显示成 /，/a/b 指的就是 <根目录>/a/b */
var FM={path:null,parent:null,entries:[],writable:true,sort:"name",desc:false,sel:{},last:null,loading:null,realRoot:"/"};
var EDIT={path:null,orig:"",dirty:false},DZ=0;
var IMG=/\.(png|jpe?g|gif|webp|bmp|svg|avif|ico)$/i;
function fmtSize(n){
  if(n==null)return"";
  var u=["B","KB","MB","GB","TB"];
  for(var i=0;i<u.length;i++){if(n<1024||i===u.length-1)return (i?n.toFixed(1):n)+" "+u[i];n/=1024}
  return String(n);
}
function fmtTime(s){
  if(s==null)return"";
  var d=new Date(s*1000),p=function(x){return (x<10?"0":"")+x};
  return d.getFullYear()+"-"+p(d.getMonth()+1)+"-"+p(d.getDate())+" "+p(d.getHours())+":"+p(d.getMinutes());
}
function fmJoin(d,n){
  d=String(d==null?"/":d);n=String(n==null?"":n).replace(/^\/+|\/+$/g,"");
  return n?(d==="/"?"":d.replace(/\/+$/,""))+"/"+n:(d||"/");
}
function fmMsg(t){$("fm-msg").innerHTML=t}
function fmBad(e){fmMsg("<span style='color:var(--bad)'>✗ "+esc(e.message||e)+"</span>")}
function post(a,obj){return api("/api/files/"+a,{method:"POST",body:JSON.stringify(obj)})}
function fmLoad(path){
  if(FM.loading)return FM.loading;                           // 已经在加载了：共用同一次
  FM.loading=(async function(){
  try{
    var j=await api("/api/files?path="+encodeURIComponent(path||"/"));
    FM.path=j.path;FM.parent=j.parent;FM.entries=j.entries;FM.writable=j.writable;FM.realRoot=j.real_root||"/";FM.sel={};FM.last=null;
    $("fm-disk").textContent="磁盘 "+fmtSize(j.disk.used)+" / "+fmtSize(j.disk.total);
    fmMsg("");
  }catch(e){fmBad(e);if(FM.path===null){FM.entries=[];FM.parent=null}}
  fmRender();
  FM.loading=null;
  })();
  return FM.loading;
}
function fmUp(){if(FM.parent)fmLoad(FM.parent)}
function fmFind(n){for(var i=0;i<FM.entries.length;i++)if(FM.entries[i].name===n)return FM.entries[i];return null}
function fmVisible(){
  var q=$("fm-search").value.trim().toLowerCase(),dot=$("fm-dot").checked,k=FM.sort,d=FM.desc?-1:1;
  var list=FM.entries.filter(function(e){
    return (dot||e.name.charAt(0)!=="."||FM.sel[e.name])&&(!q||e.name.toLowerCase().indexOf(q)>=0)});
  list.sort(function(a,b){
    if(a.dir!==b.dir)return a.dir?-1:1;                       // 目录永远排在文件前面
    var na=a.name.toLowerCase(),nb=b.name.toLowerCase();
    var r=(k==="size")?a.size-b.size:(k==="mtime")?a.mtime-b.mtime:na.localeCompare(nb);
    return (r*d)||(na.localeCompare(nb));
  });
  return list;
}
var FM_BULK_BTN=[];
/* 选中与否只原地改行的高亮和勾选框，不重建表格：重建之后第二次点击落在新的 DOM 节点上，浏览器就不认双击了 */
function fmSelSync(){
  var rows=$("fm-body").querySelectorAll("tr[data-n]");
  for(var i=0;i<rows.length;i++){
    var on=!!FM.sel[rows[i].dataset.n];
    if(rows[i].classList.contains("sel")!==on)rows[i].classList.toggle("sel",on);
    var cb=rows[i].querySelector("input");
    if(cb&&cb.checked!==on)cb.checked=on;
  }
  var n=Object.keys(FM.sel).length;
  $("fm-selinfo").textContent=n?("已选 "+n+" 项"):"点一行选中 · Ctrl/⌘+点 多选 · Shift+点 连选 · 双击打开";
  $("fm-selinfo").style.color=n?"var(--fg)":"var(--dim)";
  for(var bi=0;bi<FM_BULK_BTN.length;bi++)FM_BULK_BTN[bi].hidden=!n;
  $("fm-all").checked=!!rows.length&&!$("fm-search").value&&Array.prototype.every.call(rows,function(r){return !!FM.sel[r.dataset.n]});
}
function fmCrumbs(){
  var html="<a href='javascript:void 0' data-p='/' title='根目录'>/</a>",acc="",segs=(FM.path||"/").split("/").filter(Boolean);
  segs.forEach(function(s){
    acc+="/"+s;
    html+="<a href='javascript:void 0' data-p='"+esc(acc)+"'>"+esc(s)+"</a>";
  });
  $("fm-crumbs").innerHTML=html;
}
function fmRender(){
  var list=fmVisible(),html="";
  for(var i=0;i<list.length;i++){
    var e=list[i];
    var ico=e.broken?"✗":e.dir?"📁":e.archive?"📦":IMG.test(e.name)?"🖼️":"📄";
    html+="<tr data-n='"+esc(e.name)+"'>"+
      "<td><input type=checkbox aria-label='选择 "+esc(e.name)+"'></td>"+
      "<td class='n' title='"+esc(e.name)+"'>"+ico+" "+esc(e.name)+(e.symlink?" <span class='mono'>→ "+esc(e.symlink)+"</span>":"")+"</td>"+
      "<td class='mono'>"+(e.dir?"—":fmtSize(e.size))+"</td>"+
      "<td class='mono'>"+fmtTime(e.mtime)+"</td>"+
      "<td class='mono'>"+esc(e.mode)+"</td>"+
      "<td class='ops'><button class='mini ghost' data-act='open'>"+(e.dir?"打开":"打开")+"</button> "+
      "<button class='mini ghost' data-act='menu' aria-label='更多操作'>⋯</button></td></tr>";
  }
  $("fm-body").innerHTML=html||"<tr><td colspan=6 class='mono'>"+(FM.entries.length?"没有匹配的条目":"空目录")+"</td></tr>";
  fmCrumbs();
  fmSelSync();
  $("fm-up").disabled=!FM.parent;
}
$("fm-crumbs").addEventListener("click",function(e){
  var a=e.target.closest("a");if(a&&a.dataset.p!==undefined&&a.dataset.p!==FM.path)fmLoad(a.dataset.p);
});
document.querySelectorAll("table.fm th[data-k]").forEach(function(th){
  th.onclick=function(){var k=th.dataset.k;if(FM.sort===k)FM.desc=!FM.desc;else{FM.sort=k;FM.desc=false}fmRender()};
});
$("fm-body").addEventListener("click",function(e){
  var tr=e.target.closest("tr");if(!tr||!tr.dataset.n)return;
  var n=tr.dataset.n,act=e.target.closest("[data-act]");
  if(act){e.preventDefault();if(act.dataset.act==="open")fmOpen(n);else fmMenu(n,e);return}
  if(e.target.tagName==="INPUT")return;                       // 勾选框的逻辑在 change 里
  if(e.shiftKey&&FM.last){fmRange(FM.last,n);FM.last=n}
  else if(e.ctrlKey||e.metaKey){if(FM.sel[n])delete FM.sel[n];else FM.sel[n]=1;FM.last=n}
  else{FM.sel={};FM.sel[n]=1;FM.last=n}
  fmSelSync();
});
$("fm-body").addEventListener("change",function(e){
  var tr=e.target.closest("tr");
  if(!tr||e.target.type!=="checkbox")return;
  if(e.target.checked)FM.sel[tr.dataset.n]=1;else delete FM.sel[tr.dataset.n];
  fmSelSync();
});
$("fm-body").addEventListener("dblclick",function(e){
  var tr=e.target.closest("tr");if(tr&&tr.dataset.n&&VIEW==="files")fmOpen(tr.dataset.n);
});
function fmRange(a,b){
  var list=fmVisible().map(function(e){return e.name}),i=list.indexOf(a),j=list.indexOf(b);
  if(i<0||j<0)return;
  for(var k=Math.min(i,j);k<=Math.max(i,j);k++)FM.sel[list[k]]=1;
}
function fmSelPaths(){return Object.keys(FM.sel).map(function(n){return fmJoin(FM.path,n)})}
function fmSelectNone(){FM.sel={};fmSelSync()}
function fmAll(on){fmVisible().forEach(function(e){if(on)FM.sel[e.name]=1;else delete FM.sel[e.name]});fmSelSync()}

/* 打开 = 目录就进去；压缩包问解压；图片预览；太大的或二进制的下载；其余进编辑器 */
function fmOpen(n){
  var e=fmFind(n),p=fmJoin(FM.path,n);
  if(!e)return;
  if(e.dir)return fmLoad(p);
  if(e.archive)return fmExtract(p);
  if(IMG.test(n))return fmView(p);
  if(e.size>4*1024*1024)return fmDownload([p]);
  fmEdit(p);
}
function fmMenu(n,ev){
  var e=fmFind(n),p=fmJoin(FM.path,n),items=[];
  items.push(["下载",function(){fmDownload([p])}]);
  if(!e.dir)items.push(["编辑",function(){fmEdit(p)}]);
  items.push(["重命名 / 移动…",function(){fmRename(p)}]);
  items.push(["复制到…",function(){fmCopyTo(p)}]);
  items.push(["权限…",function(){fmChmod(p,e)}]);
  items.push(["压缩…",function(){fmCompress([p],n)}]);
  if(e.archive)items.push(["解压…",function(){fmExtract(p)}]);
  if(e.dir&&ST&&ST.features.terminal)items.push(["在终端中打开",function(){fmTermHere(p)}]);
  items.push(["删除",function(){fmDelete([p])},1]);
  setTimeout(function(){                                      // 等这次点击冒泡完再显示，免得被下面的全局监听立刻关掉
    var m=$("fm-menu");
    m.innerHTML=items.map(function(it,i){
      return "<button data-i='"+i+"'"+(it[2]?" class='danger'":"")+">"+it[0]+"</button>"}).join("");
    m.style.display="block";
    var r=m.getBoundingClientRect();
    m.style.left=Math.max(8,Math.min(ev.clientX,innerWidth-r.width-8))+"px";
    m.style.top=Math.max(8,Math.min(ev.clientY,innerHeight-r.height-8))+"px";
    m.onclick=function(e2){
      var b=e2.target.closest("button");
      if(b){m.style.display="none";items[+b.dataset.i][1]()}
    };
  },0);
}
function fmHideMenu(){$("fm-menu").style.display="none"}
document.addEventListener("click",function(e){if(!e.target.closest("#fm-menu"))fmHideMenu()});
window.addEventListener("scroll",fmHideMenu,true);

function fmDone(promise){                                    // 成功就刷新列表，失败把原因写出来
  return promise.then(function(){fmLoad(FM.path)},function(e){fmBad(e)});
}
function fmRename(p){
  var to=prompt("重命名 / 移动到（以 / 开头的完整路径）：",p);
  if(to===null)return;
  to=to.trim();
  if(!to||to===p)return;
  fmDone(post("rename",{path:p,to:to}));
}
function fmCopyTo(p){
  var to=prompt("复制到（完整路径，含新名字）：",p+" (副本)");
  if(to===null||!to.trim())return;
  fmDone(post("copy",{path:p,to:to.trim()}));
}
function fmChmod(p,e){
  var m=prompt("权限（八进制，比如 755 或 644）：",e.octal);
  if(m===null)return;
  if(!/^[0-7]{3,4}$/.test(m.trim()))return fmBad(new Error("权限要写成 3 到 4 位八进制数字"));
  var rec=e.dir&&confirm("目录里的所有内容也一起改？");
  fmDone(post("chmod",{path:p,mode:m.trim(),recursive:!!rec}));
}
function fmCompress(paths,defName){
  var name=prompt("压缩成（文件名，放在当前目录）。支持 .zip / .tar / .tar.gz / .tgz / .tar.bz2 / .tar.xz：",(defName||"files")+".zip");
  if(name===null||!name.trim())return;
  fmMsg("⏳ 正在压缩…");
  fmDone(post("compress",{paths:paths,to:fmJoin(FM.path,name.trim())}));
}
function fmExtract(p){
  var n=p.slice(p.lastIndexOf("/")+1),base=n.replace(/\.(zip|tar|tgz|txz|tbz2)$/i,"").replace(/\.tar\.(gz|bz2|xz)$/i,"");
  var to=prompt("解压到哪个目录？\n留空 = 自动（整个包是同一个目录就直接解开，否则解进 "+(base||"out")+"/）\n也可以填以 / 开头的完整路径：","");
  if(to===null)return;
  fmMsg("⏳ 正在解压…");
  post("extract",{path:p,to:to.trim()}).then(function(r){return fmLoad(to.trim()?r.path:FM.path)},fmBad);   // 解到别处就跟着跳过去
}
function fmDelete(paths){
  if(!confirm("确定删除这 "+paths.length+" 项？\n目录会连同里面所有内容一起删除，无法恢复。"))return;
  fmDone(post("delete",{paths:paths}));
}
function fmDownload(paths){
  return api("/api/files/token",{method:"POST",body:JSON.stringify(paths.length===1?{path:paths[0]}:{paths:paths})}).then(function(j){
    var a=document.createElement("a");                       // 一次性下载链接：浏览器原生下载，大文件不占内存
    a.href=j.url;a.download=j.name;document.body.appendChild(a);a.click();a.remove();
  },function(e){fmBad(e)});
}
function fmBulk(act){
  var paths=fmSelPaths();
  if(!paths.length)return;
  var names=paths.map(function(p){return p.slice(p.lastIndexOf("/")+1)});
  if(act==="delete")return fmDelete(paths);
  if(act==="download")return fmDownload(paths);
  if(act==="compress")return fmCompress(paths,names.length===1?names[0]:"files");
  var to=prompt((act==="move"?"移动":"复制")+"这 "+paths.length+" 项到哪个目录？（以 / 开头的完整路径）",FM.path);
  if(to===null||!to.trim())return;
  fmMsg("⏳ 处理中…");
  var chain=Promise.resolve();
  paths.forEach(function(p,i){                                // 一项一项来，中途失败就停在那
    chain=chain.then(function(){return post(act==="move"?"rename":"copy",{path:p,to:fmJoin(to.trim(),names[i])})});
  });
  fmDone(chain);
}

/* ── 编辑器 ── */
async function fmEdit(path){
  var r;
  try{r=await raw("/api/files/raw?path="+encodeURIComponent(path))}
  catch(e){return fmBad(e)}
  if(!r.ok)return fmBad(new Error((await r.json().catch(function(){return{}})).error||("HTTP "+r.status)));
  var buf=new Uint8Array(await r.arrayBuffer()),text;
  for(var i=0;i<Math.min(buf.length,8192);i++)
    if(buf[i]===0)return fmBad(new Error("这是二进制文件，没法当文本编辑"));
  try{text=new TextDecoder("utf-8",{fatal:true}).decode(buf)}
  catch(e){return fmBad(new Error("这不是 UTF-8 文本，没法编辑（请下载后用本地编辑器）"))}
  if(buf.length>1024*1024&&!confirm("文件比较大（"+fmtSize(buf.length)+"），仍然要载入编辑器吗？"))return;
  EDIT.path=path;EDIT.orig=text;EDIT.dirty=false;
  $("edit-path").textContent=path;
  $("edit-body").value=text;
  fmEditStat("");
  $("dlgEdit").showModal();
}
function fmEditStat(t){
  $("edit-stat").textContent=t||"";
  $("edit-stat").style.color=(t&&t.indexOf("未保存")===0)?"var(--warn)":"var(--dim)";
}
async function fmSave(){
  if(!EDIT.path)return;
  var body=$("edit-body").value;
  try{
    var r=await raw("/api/files/raw?path="+encodeURIComponent(EDIT.path),{method:"PUT",body:body});
    if(!r.ok)throw new Error((await r.json().catch(function(){return{}})).error||("HTTP "+r.status));
    EDIT.orig=body;EDIT.dirty=false;
    fmEditStat("已保存 "+new Date().toLocaleTimeString());
    fmLoad(FM.path);
  }catch(e){fmEditStat("保存失败："+e.message)}
}
function fmEditClose(){
  if(EDIT.dirty&&!confirm("还有没保存的修改，确定关闭吗？"))return;
  $("dlgEdit").close();
}
$("edit-body").addEventListener("input",function(){
  EDIT.dirty=($("edit-body").value!==EDIT.orig);
  fmEditStat(EDIT.dirty?"未保存":"");
});
$("edit-body").addEventListener("keydown",function(e){
  var t=e.target;
  if((e.ctrlKey||e.metaKey)&&e.key==="s"){e.preventDefault();fmSave();return}
  if(e.key==="Tab"){                                         // Tab 缩进两个空格，而不是跳出编辑框
    e.preventDefault();
    var s=t.selectionEnd;
    t.value=t.value.slice(0,s)+"  "+t.value.slice(s);
    t.selectionStart=t.selectionEnd=s+2;
    EDIT.dirty=(t.value!==EDIT.orig);
    fmEditStat(EDIT.dirty?"未保存":"");
  }
});
$("dlgEdit").addEventListener("cancel",function(e){e.preventDefault();fmEditClose()});   // Esc 也走同一套「未保存」检查

/* ── 上传 ── */
function fmPick(){
  if(!FM.writable)return fmBad(new Error("当前目录不可写"));
  $("fm-file").value="";
  $("fm-file").click();
}
$("fm-file").addEventListener("change",function(){
  fmUpload([].map.call(this.files,function(f){return{file:f,rel:""}}));
});
function fmUpRow(name){
  var d=document.createElement("div");
  d.className="up";
  d.innerHTML="<span class='nm mono'></span><span class='pb'><i></i></span><span class='mono'></span>";
  d.firstChild.textContent=name;
  $("fm-ups").appendChild(d);
  var bar=d.querySelector("i"),st=d.lastChild;
  return {
    bar:function(r){bar.style.width=Math.round(r*100)+"%";st.textContent=Math.round(r*100)+"%"},
    done:function(msg){bar.style.width="100%";st.textContent=msg;setTimeout(function(){d.remove()},5000)}
  };
}
function fmMkdirs(dir){                                      // 拖整个文件夹进来时，先把子目录建好
  var acc="/",parts=dir.split("/").filter(Boolean),chain=Promise.resolve();
  parts.forEach(function(p){
    acc=fmJoin(acc,p);
    chain=chain.then(function(){return post("mkdir",{path:acc})}).catch(function(){});   // 已存在（409）无所谓
  });
  return chain;
}
function fmUpload(items){
  if(!items.length)return;
  var q=items.slice(),okN=0,badN=0;
  (function next(){
    var it=q.shift();
    if(!it){
      var msg=okN?"<span style='color:var(--ok)'>✓ 上传完成，"+okN+" 个"+(badN?"，失败 "+badN+" 个":"")+"</span>":"✗ 一个都没传上去";
      return fmLoad(FM.path).then(function(){fmMsg(msg)});       // 先刷新列表再写汇总：fmLoad 会把之前的提示清掉
    }
    var dir=fmJoin(FM.path,it.rel),row=fmUpRow((it.rel?it.rel+"/":"")+it.file.name);
    fmMkdirs(dir).then(function(){
      var x=new XMLHttpRequest();
      x.open("POST","/api/files/upload?path="+encodeURIComponent(dir)+"&name="+encodeURIComponent(it.file.name));
      if(PIN)x.setRequestHeader("Authorization","Basic "+b64(":"+PIN));
      x.upload.onprogress=function(e){if(e.lengthComputable)row.bar(e.loaded/e.total)};
      x.onload=function(){
        var why="";
        try{why=JSON.parse(x.responseText).error||""}catch(e){}
        if(x.status<300){okN++;row.done("✓")}else{badN++;row.done("✗ "+(why||("HTTP "+x.status)))}
        next();
      };
      x.onerror=function(){badN++;row.done("✗ 网络错误");next()};
      x.send(it.file);
    },function(e){badN++;row.done("✗ "+e.message);next()});
  })();
}
/* 拖放上传：支持整个文件夹（目录结构靠浏览器的 webkitGetAsEntry 读） */
document.addEventListener("dragover",function(e){if(VIEW==="files")e.preventDefault()});
document.addEventListener("drop",function(e){if(VIEW==="files")e.preventDefault()});
$("view-files").addEventListener("dragenter",function(e){
  if(VIEW!=="files"||!e.dataTransfer)return;
  if(Array.prototype.indexOf.call(e.dataTransfer.types||[],"Files")<0)return;
  DZ++;
  $("fm-dz").classList.add("on");
});
$("view-files").addEventListener("dragleave",function(){if(DZ>0)DZ--;if(!DZ)$("fm-dz").classList.remove("on")});
$("view-files").addEventListener("drop",function(e){
  DZ=0;
  $("fm-dz").classList.remove("on");
  if(e.dataTransfer)fmDrop(e.dataTransfer);
});
function fmDrop(dt){
  var out=[],jobs=[];
  function walk(entry,rel){
    return new Promise(function(res){
      if(entry.isFile)entry.file(function(f){out.push({file:f,rel:rel})},res);
      else if(entry.isDirectory){
        var rd=entry.createReader(),subs=[];
        (function read(){                                     // readEntries 每次最多给 100 条，要读到空为止
          rd.readEntries(function(es){
            if(!es.length){Promise.all(subs).then(res,res);return}
            es.forEach(function(en){subs.push(walk(en,rel?rel+"/"+en.name:en.name))});
            read();
          },res);
        })();
      }else res();
    });
  }
  if(dt.items&&dt.items.length&&dt.items[0].webkitGetAsEntry){
    for(var i=0;i<dt.items.length;i++){
      var en=dt.items[i].webkitGetAsEntry();
      if(en)jobs.push(walk(en,""));
    }
  }
  (jobs.length?Promise.all(jobs):Promise.resolve()).then(function(){
    if(out.length)fmUpload(out);
    else if(dt.files.length)fmUpload([].map.call(dt.files,function(f){return{file:f,rel:""}}));
  });
}

/* ── 其它工具条上的动作 ── */
function fmMkdir(){
  var n=prompt("新文件夹的名字：","新建文件夹");
  if(n===null||!n.trim())return;
  fmDone(post("mkdir",{path:fmJoin(FM.path,n.trim())}));
}
async function fmNewFile(){
  var n=prompt("新文件的名字：","");
  if(n===null||!n.trim())return;
  if(fmFind(n.trim()))return fmBad(new Error("已经有同名的东西了"));
  var p=fmJoin(FM.path,n.trim());
  try{
    var r=await raw("/api/files/raw?path="+encodeURIComponent(p),{method:"PUT",body:""});
    if(!r.ok)throw new Error((await r.json().catch(function(){return{}})).error||("HTTP "+r.status));
  }catch(e){return fmBad(e)}
  fmLoad(FM.path).then(function(){fmEdit(p)});
}
function fmPull(){
  var u=prompt("从哪个地址拉取文件？（http / https，保存到当前目录）","https://");
  if(u===null||!u.trim()||u.trim()==="https://")return;
  fmMsg("⏳ 正在下载，大文件会慢一些…");
  post("pull",{url:u.trim(),path:FM.path}).then(function(r){
    fmMsg("<span style='color:var(--ok)'>✓ 已保存到 "+esc(r.path)+"</span>");
    fmLoad(FM.path);
  },fmBad);
}
function fmView(path){
  api("/api/files/token",{method:"POST",body:JSON.stringify({path:path})}).then(function(j){
    $("view-name").textContent=path;
    $("view-img").src=j.url;
    $("dlgView").showModal();
  },fmBad);
}
function fmReal(p){return fmJoin(FM.realRoot||"/",p)}          // 文件管理里的虚拟路径 → 容器里的真实路径
function fmTermHere(p){
  TERM_CWD=p;
  showView("term");
  if(TERM&&termOnline()){                                   // 已经有终端了：直接让它 cd 过去
    if(TERM_BUSY){                                           // 前台有程序在跑（vim、安装脚本…）：敲进去会被它吃掉
      $("term-info").textContent="终端里有程序正在运行，没有自动切换目录（免得把输入打进它里面）";
      setTimeout(termInfo,5000);
    }else termCmd(0,"cd '"+fmReal(p).replace(/'/g,"'\\''")+"'\n");
    TERM.focus();
  }
}

for(var bi=0;bi<$("fm-bulk").querySelectorAll("button").length;bi++)FM_BULK_BTN.push($("fm-bulk").querySelectorAll("button")[bi]);
loadAll();setInterval(loadAll,5000);
showView(location.hash==="#term"?"term":location.hash==="#files"?"files":"home",false);
</script>
</body>
</html>'''

# ==================== Part 7: 启动与保活 ====================
def install_components_if_needed():
    """检测/安装 sshd、dropbear 等组件。

    顺序：① 自有端点拿全静态二进制（约 5 秒，零动态库）
          ② musl（Alpine）：静态 dropbear 就是唯一方案（原来要手工预放文件）
          ③ glibc：默认也走静态；想保留 OpenSSH+SFTP 就设 PREFER_STATIC=0
    """
    global USING_STATIC
    static_ok = fetch_static_toolbox(DEB_ARCH)
    USING_STATIC = bool(static_ok)

    if is_musl():
        ok = True
        for x in (DB_S, DBK_S, SFTP_S):
            if not os.path.isfile(x):
                if x == SFTP_S:
                    # dropbear 自带 ssh/scp 够用；SFTP 子系统缺了不影响登录
                    log.warning("缺少 sftp-server：SFTP 子系统不可用（SSH 本身不受影响）")
                    continue
                ok = False
                log.error("缺少 %s，SSH 不可用", x)
                continue
            try:
                os.chmod(x, 0o755)   # SFTP 上传可能没带执行位
            except OSError as e:
                log.warning("chmod %s 失败: %s", x, e)
        if ok:
            log.info("✅ 静态 dropbear (musl) 已就绪")
        return

    if static_ok and PREFER_STATIC:
        log.info("✅ 已在自有端点拿到静态二进制，跳过 Debian 拆包 "
                 "（要 OpenSSH/SFTP 就设 PREFER_STATIC=0）")
        return
    if not static_ok and PREFER_STATIC:
        log.warning("自有端点没拿到静态二进制，回退 Debian 拆包")

    if (glibc_check(["sshd", "dropbearkey", "dropbear-glibc"])
            and os.path.isfile(KEYGEN) and glibc_check(["ssh-keygen"])):
        log.info("检测到已安装且可运行的组件，跳过下载")
        return
    log.info("组件缺失或不可运行，安装中...")
    shutil.rmtree(BIN, ignore_errors=True)
    shutil.rmtree(LIB, ignore_errors=True)
    os.makedirs(BIN, exist_ok=True)
    os.makedirs(LIB, exist_ok=True)
    install_components(SUITE, DEB_ARCH)
    glibc_ensure_deps(SUITE, DEB_ARCH, os.path.join(PKG_DIR, "deps"))
    if not glibc_check(["sshd", "dropbearkey"]):
        raise RuntimeError("组件依赖检查失败")


def bootstrap_ssh():
    """用户表 / nss_wrapper / 主机密钥 / authorized_keys"""
    global NSS_CONFIG
    nss = ensure_passwd()
    if nss is not None:
        if is_musl():
            log.warning("musl 环境跳过 nss_wrapper；若 /etc/passwd 不可写，SSH 登录可能受限")
        else:
            nss_path = glibc_nss_path(SUITE, DEB_ARCH, os.path.join(PKG_DIR, "nss"))
            if not nss_path:
                if os.path.isfile(DB_S):
                    # 静态 dropbear 模式下，不因为拿不到 nss_wrapper 就把 SSH 整条放弃
                    log.warning("nss_wrapper 拿不到且 /etc/passwd 不可写：SSH 能起，"
                                "但 whoami / 用户名反查可能不正常")
                else:
                    raise RuntimeError("nss_wrapper 不可用且 /etc/passwd 不可写")
            fake_pw, fake_gr, fake_sh = nss
            os.environ["LD_PRELOAD"] = nss_path
            os.environ["NSS_WRAPPER_PASSWD"] = fake_pw
            os.environ["NSS_WRAPPER_GROUP"] = fake_gr
            os.environ["NSS_WRAPPER_SHADOW"] = fake_sh
            # sshd 登录会话会清空环境变量，需通过 sshd_config SetEnv 重新注入，
            # 否则 whoami / ls 无法反查用户名（UID 999）
            NSS_CONFIG = {"preload": nss_path, "passwd": fake_pw,
                          "group": fake_gr, "shadow": fake_sh}
    if is_musl() or USING_STATIC:
        # 静态 dropbear 不需要 nss_wrapper：/etc/passwd 的 uid 与运行时 uid 不一致这件事，
        # 由我们给 dropbear 打的 DROPBEAR_UID_RELAX 补丁处理（LD_PRELOAD 对静态二进制本来也无效）
        if nss is not None:
            log.info(" 静态 dropbear：跳过 nss_wrapper（uid 不一致由补丁处理）")
        if root_lacks_cap(6):                      # CAP_SETGID
            if dropbear_is_platform_build():
                log.info(" 以 root 运行但没有 CAP_SETGID：面板专用版 dropbear 可用，root 登录不受影响")
            else:
                log.error("以 root 运行但没有 CAP_SETGID：这个 dropbear 在这里登录会失败"
                          "（建会话时 initgroups 被拒），需要换成面板专用版 dropbear")
        make_dropbear_hostkeys()
        log.info("主机密钥就绪 (dropbear 静态版)")
    else:
        make_sshd_hostkeys()
        make_dropbear_hostkeys()
        log.info("主机密钥就绪 (sshd: OpenSSH 格式 / dropbear: 独立密钥)")
    login = None
    acct = ssh_login_account()
    if acct is None:
        log.error("用户表里既没有 %s、也没有 uid %d 对应的账号：这个环境没人能登录 SSH",
                  os.environ.get("USER") or "container", os.getuid())
    else:
        login, _, shell, note = acct
        if note:
            log.warning("SSH 登录用户名是 %s（%s）", login, note)
        ensure_login_shell(shell)
        log.info("authorized_keys 位置：%s",
                 "、".join(os.path.join(d, "authorized_keys") for d in authorized_key_dirs()))
    pubkey, src = CONFIG.ssh_public_key()
    if pubkey:
        write_authorized_keys(pubkey, "append")
        log.info("公钥已写入 authorized_keys（来源: %s）%s", src,
                 f"，登录：ssh -p {SSH_PORT} {login}@<主机>" if login else "")
    else:
        log.warning("未配置 SSH 公钥，将无法登录！")


def spawn_ssh_daemon():
    """启动链：sshd(+SFTP) → dropbear 回退。返回 (proc, mode) 或 (None, 错误)"""
    acct = ssh_login_account()
    user = acct[0] if acct else (os.environ.get("USER") or "container")   # 日志里写真正能登录的那个

    def write_cfg(pv):
        lines = [
            "Port %d" % SSH_PORT, "ListenAddress 0.0.0.0",
            "HostKey " + os.path.join(SSH_DIR, "ssh_host_ed25519_key"),
            "HostKey " + os.path.join(SSH_DIR, "ssh_host_rsa_key"),
            "PidFile " + os.path.join(SSH_DIR, "sshd.pid"),
            "AuthorizedKeysFile " + os.path.join(SSH_DIR, "authorized_keys"),
            "PasswordAuthentication no", "KbdInteractiveAuthentication no",
            "PubkeyAuthentication yes", "StrictModes no", "UsePAM no",
            "AllowTcpForwarding yes", "X11Forwarding no",
            "Subsystem sftp internal-sftp", "LogLevel ERROR",
        ]
        if NSS_CONFIG and NSS_CONFIG.get("preload"):
            lines.append("SetEnv LD_PRELOAD=%s NSS_WRAPPER_PASSWD=%s NSS_WRAPPER_GROUP=%s NSS_WRAPPER_SHADOW=%s"
                         % (NSS_CONFIG["preload"], NSS_CONFIG["passwd"],
                            NSS_CONFIG["group"], NSS_CONFIG["shadow"]))
        if pv:
            lines.insert(10, "UsePrivilegeSeparation no")
        with open(SSHD_CFG, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(SSHD_CFG, 0o600)

    env = dict(os.environ, LD_LIBRARY_PATH=LIB)
    # 静态 dropbear 专用环境：容器里 /etc/passwd 的 uid 常与运行时 uid 不一致，
    # 且非 root 进程 chown pty 必然 EPERM —— 这两个都由我们打的 dropbear 补丁兜住，
    # 靠这个变量显式打开（不设 = 完全上游行为）
    static_env = dict(env, DROPBEAR_UID_RELAX="1")
    attempts = []
    if os.path.isfile(SSHD):
        attempts.append(("sshd+SFTP", [SSHD, "-D", "-e", "-f", SSHD_CFG]))
    if os.path.isfile(DB_G):
        try:
            db_ed, db_rsa = make_dropbear_hostkeys()
        except (SystemExit, Exception) as e:
            log.warning("glibc dropbear hostkey 生成失败，跳过: %s", e)
        else:
            attempts.append(("dropbear回退(无SFTP)",
                             [DB_G, "-F", "-E", "-s", "-g", "-p", str(SSH_PORT),
                              "-r", db_ed, "-r", db_rsa,
                              "-P", os.path.join(SSH_DIR, "dropbear.pid")]))
    if os.path.isfile(DB_S):                      # 静态 dropbear：musl / glibc 都能用
        try:
            for x in (DB_S, SFTP_S):
                if os.path.isfile(x):
                    os.chmod(x, 0o755)
            db_ed, db_rsa = make_dropbear_hostkeys()
        except (SystemExit, Exception) as e:
            log.warning("静态 dropbear hostkey 生成失败，跳过: %s", e)
        else:
            attempts.append(("dropbear静态+SFTP",
                             [DB_S, "-F", "-E", "-p", str(SSH_PORT),     # -E：登录日志落进 ssh.log
                              "-r", db_ed, "-r", db_rsa,
                              "-P", os.path.join(SSH_DIR, "dropbear.pid")]))
    for name, cmd in attempts:
        use_env = static_env if cmd[0] == DB_S else env
        if cmd[0] == SSHD:
            write_cfg(pv=True)
            t = subprocess.run([SSHD, "-t", "-f", SSHD_CFG],
                               capture_output=True, text=True, env=env)
            if t.returncode != 0 and "UsePrivilegeSeparation" in (t.stdout + t.stderr):
                log.info("该版本 sshd 不认 UsePrivilegeSeparation，去掉后重试")
                write_cfg(pv=False)
                t = subprocess.run([SSHD, "-t", "-f", SSHD_CFG],
                                   capture_output=True, text=True, env=env)
            if t.returncode != 0:
                log.warning("sshd 配置自检失败:\n%s%s", t.stdout, t.stderr)
                continue
        else:
            pf = os.path.join(SSH_DIR, "dropbear.pid")
            if os.path.exists(pf):
                os.remove(pf)
        log.info("[启动尝试] %s", name)
        try:
            sshlog = open(os.path.join(PANEL_DIR, "logs", "ssh.log"), "ab")
        except OSError:
            sshlog = None
        if sshlog:
            proc = subprocess.Popen(cmd, env=use_env,
                                    stdout=sshlog, stderr=subprocess.STDOUT)
            sshlog.close()
        else:
            proc = subprocess.Popen(cmd, env=use_env)
        time.sleep(2)
        if proc.poll() is None:
            log.info("✅ SSH 已启动 [%s]: 用户 %s @ 0.0.0.0:%s (pid %s)",
                     name, user, SSH_PORT, proc.pid)
            return proc, name
        log.warning("[%s] 启动失败（退出码 %s）", name, proc.returncode)
    return None, "所有启动方案均失败"


def start_tunnel():
    token, _src = CONFIG.cloudflared_token()
    TUNNEL_STATE["token"] = token
    TUNNEL_STATE["proc"] = None
    if not token:
        log.warning("未设置 CLOUDFLARED_TOKEN，跳过隧道启动")
        return
    try:
        cfd = ensure_cloudflared(ARCH)
        proc = subprocess.Popen([cfd, "tunnel", "--no-autoupdate",
                                 "run", "--token", token])
        time.sleep(3)
        if proc.poll() is None:
            TUNNEL_STATE["proc"] = proc
            log.info("✅ cloudflared 隧道已启动 (pid %s)", proc.pid)
        else:
            log.warning("cloudflared 退出了 (code=%s)，请检查 token 是否有效",
                        proc.returncode)
    except (SystemExit, Exception) as e:
        log.error("cloudflared 环节失败: %s", e)


def restart_tunnel():
    if OPENRC_MODE:
        # OpenRC 托管：把最新的 token 写进 /etc/tunc/token，再重启服务
        token, _src = CONFIG.cloudflared_token()
        if token:
            try:
                os.makedirs("/etc/tunc", exist_ok=True)
                with open("/etc/tunc/token", "w") as f:
                    f.write(token)
                os.chmod("/etc/tunc/token", 0o600)
            except OSError as e:
                log.warning("写 /etc/tunc/token 失败: %s", e)
        ok = rc_ctl("tunc", "restart")
        TUNNEL_STATE["token"] = token
        return ok
    old = TUNNEL_STATE.get("proc")
    if old and old.poll() is None:
        try:
            old.terminate()
            old.wait(timeout=5)
        except Exception:
            try:
                old.kill()
            except Exception:
                pass
    TUNNEL_STATE["proc"] = None
    start_tunnel()
    return _svc_alive(TUNNEL_STATE)


def panel_restart_service(name):
    """供 Web API 调用：重启 ssh / tunnel"""
    if name == "tunnel":
        return restart_tunnel()
    if OPENRC_MODE:
        # OpenRC 托管：写公钥到 authorized_keys 后重启 sshd 服务
        pubkey, _src = CONFIG.ssh_public_key()
        if pubkey:
            write_authorized_keys(pubkey, "replace")
        ok = rc_ctl("sshd", "restart")
        SSH_STATE["mode"] = "openrc" if ok else ""
        return ok
    with SSH_RESTART_LOCK:
        old = SSH_STATE.get("proc")
        if old and old.poll() is None:
            try:
                old.terminate()
                old.wait(timeout=5)
            except Exception:
                try:
                    old.kill()
                except Exception:
                    pass
        SSH_STATE["proc"] = None
        try:
            proc, mode = spawn_ssh_daemon()
        except (SystemExit, Exception) as e:
            proc, mode = None, str(e)
        SSH_STATE["proc"] = proc
        SSH_STATE["mode"] = mode if proc else ""
    return proc is not None


def main():
    global CONFIG, APP_MANAGER, SUITE, ARCH, DEB_ARCH
    log.info("========== 容器面板启动 ==========")
    for d in (BIN, LIB, SSH_DIR, PKG_DIR, PANEL_DIR, LOG_DIR):
        os.makedirs(d, exist_ok=True)
    if PANEL_PASSWORD_GENERATED:
        try:
            pwfile = os.path.join(PANEL_DIR, "panel-password")
            with open(pwfile, "w") as f:
                f.write(PANEL_PASSWORD + "\n")
            os.chmod(pwfile, 0o600)
        except OSError as e:
            log.warning("写 panel-password 失败: %s", e)
    # 日志同时落一份文件：容器里没有控制台可看，只能靠读文件排障
    try:
        _fh = logging.FileHandler(os.path.join(LOG_DIR, "panel.log"), encoding="utf-8")
        _fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
        logging.getLogger().addHandler(_fh)
    except OSError as e:
        log.warning("panel.log 打不开: %s", e)
    os.environ["LD_LIBRARY_PATH"] = LIB

    try:
        ARCH, DEB_ARCH = detect_arch()
    except SystemExit:
        DEB_ARCH = "amd64" if "x86" in ARCH else "arm64"
        log.error("不支持的架构 %s，按 %s 继续（面板可用）", ARCH, DEB_ARCH)
    SUITE = debian_suite()
    log.info("架构: %s | 发行版: %s | 主目录: %s | OpenRC 托管: %s",
             ARCH, SUITE, HOME, "是" if OPENRC_MODE else "否")

    CONFIG = Config()
    APP_MANAGER = AppManager(APPS_FILE)

    global WEB_PORT_OVERRIDE
    _wp = CONFIG.web_port()
    _pa = CONFIG.port_autodetect()
    if _wp:
        WEB_PORT_OVERRIDE = _wp
        log.info("面板端口固定为 %d（来自 Web 配置/环境变量，供隧道用）", _wp)
    elif _pa is False:
        WEB_PORT_OVERRIDE = WEB_PORT_VALUE
        log.info("面板端口固定为 %d（WEB_PORT_VALUE，已关闭平台端口自动识别）", WEB_PORT_VALUE)

    stop_event = threading.Event()

    def _sig(num, _frm):
        stop_event.set()
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    # 1) Web 面板先启动（安装过程也能通过 API 观察状态）
    if ENABLE_WEB:
        start_web()
        log.info("网页终端: %s%s | 文件管理: %s（根目录 %s）",
                 "启用" if ENABLE_TERMINAL else "关闭",
                 "" if ENABLE_TERMINAL or termios is not None else "（此平台没有 POSIX 终端接口）",
                 "启用" if ENABLE_FILES else "关闭", FM_ROOT)
    else:
        log.info("ENABLE_WEB=false，Web 面板未启动")

    if OPENRC_MODE:
        # OpenRC 模式：sshd / tunc 由 OpenRC supervise-daemon 监督（见 /etc/init.d/sshd 与 /etc/init.d/tunc），
        # 面板只负责配置（公钥/Token）与状态展示，不再自己 fork 守护进程。
        SSH_STATE["mode"] = "openrc"
        pubkey, src = CONFIG.ssh_public_key()
        if pubkey:
            try:
                write_authorized_keys(pubkey, "append")
            except OSError as e:
                log.warning("写 authorized_keys 失败: %s", e)
        token, tsrc = CONFIG.cloudflared_token()
        if token:
            try:
                os.makedirs("/etc/tunc", exist_ok=True)
                with open("/etc/tunc/token", "w") as f:
                    f.write(token)
                os.chmod("/etc/tunc/token", 0o600)
            except OSError as e:
                log.warning("写 /etc/tunc/token 失败: %s", e)
        log.info("SSH: 公钥来源 %s | 隧道: Token 来源 %s", src, tsrc)
        APP_MANAGER.autostart_all()
        threading.Thread(target=APP_MANAGER.monitor_loop, args=(stop_event,),
                         daemon=True, name="app-monitor").start()
        while not stop_event.wait(5):
            wt = WEB_STATE.get("thread")
            if ENABLE_WEB and (wt is None or not wt.is_alive()):
                log.warning("Web 服务线程退出，重启...")
                start_web()
            term_reap()
        log.info("收到停止信号，正在清理...")
        term_shutdown_all()
        try:
            APP_MANAGER.stop_all()
        except Exception:
            pass
        srv = WEB_STATE.get("server")
        if srv:
            try:
                srv.shutdown()
            except Exception:
                pass
        log.info("已退出")
        return

    # 2) SSH 组件安装 + 启动（失败不阻塞面板）
    if ENABLE_SSH:
        try:
            with SSH_RESTART_LOCK:          # 面板刚起、SSH 还没拉起时有人点了重启：排队，别和这里抢
                install_components_if_needed()
                bootstrap_ssh()
                proc, mode = spawn_ssh_daemon()
                SSH_STATE["proc"] = proc
                SSH_STATE["mode"] = mode if proc else ""
                if proc is None:
                    log.error("SSH 启动失败: %s（主循环中将自动重试）", mode)
        except SystemExit as e:
            log.error("SSH 组件安装失败: %s（面板继续运行）", e)
        except (SystemExit, Exception) as e:
            log.error("SSH 初始化异常: %s（面板继续运行）", e)
    else:
        log.info("ENABLE_SSH=false，跳过 SSH 组件")

    # 3) cloudflared 隧道
    start_tunnel()

    # 4) 用户应用自启 + 保活监控线程
    APP_MANAGER.autostart_all()
    threading.Thread(target=APP_MANAGER.monitor_loop, args=(stop_event,),
                     daemon=True, name="app-monitor").start()

    # 5) 主保活循环：监控 Web 线程 / SSH / 隧道
    ssh_retry_at = 0.0
    tun_retry_at = 0.0
    while not stop_event.wait(5):
        wt = WEB_STATE.get("thread")
        if ENABLE_WEB and (wt is None or not wt.is_alive()):
            log.warning("Web 服务线程退出，重启...")
            start_web()

        term_reap()                           # 不理会挂断信号、赖着不死的终端 shell 在这里回收
        if ENABLE_SSH and time.time() >= ssh_retry_at:
            with SSH_RESTART_LOCK:
                sp = SSH_STATE.get("proc")     # 拿到锁再看一次：等锁期间可能已经被重启接口拉起来了
                if sp is None or sp.poll() is not None:
                    if sp is not None:
                        log.warning("SSH 服务退出 (code=%s)，尝试重启", sp.returncode)
                    try:
                        if not any(os.path.isfile(x) for x in (SSHD, DB_G, DB_S)):
                            install_components_if_needed()
                        bootstrap_ssh()
                        proc, mode = spawn_ssh_daemon()
                    except (SystemExit, Exception) as e:
                        proc, mode = None, str(e)
                    SSH_STATE["proc"] = proc
                    SSH_STATE["mode"] = mode if proc else ""
                    if proc is None:
                        log.error("SSH 重启失败: %s（60s 后再试）", mode)
                        ssh_retry_at = time.time() + 60

        if TUNNEL_STATE.get("token") and time.time() >= tun_retry_at:
            tp = TUNNEL_STATE.get("proc")
            if tp is None or tp.poll() is not None:
                if tp is not None:
                    log.warning("cloudflared 退出 (code=%s)，尝试重启", tp.returncode)
                start_tunnel()
                if not _svc_alive(TUNNEL_STATE):
                    tun_retry_at = time.time() + 60

    # 6) 退出清理
    log.info("收到停止信号，正在清理...")
    term_shutdown_all()                       # 先断开网页终端：各会话线程自己关 PTY、回收 shell
    try:
        APP_MANAGER.stop_all()
    except Exception:
        pass
    for st in (SSH_STATE, TUNNEL_STATE):
        p = st.get("proc")
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
    srv = WEB_STATE.get("server")
    if srv:
        try:
            srv.shutdown()
        except Exception:
            pass
    log.info("已退出")


if __name__ == "__main__":
    main()
