# alpine-getvoroa

[getvoroa.com](https://getvoroa.com) 容器平台用的 **Alpine Linux 3.25 运行镜像**：
**OpenRC** 做服务管理（`supervise-daemon` 监督），集成三个平台脚本 + 一个纯标准库 Web 面板。

```
平台 HTTP 入口 → :3000  panel.py（网页终端 / 文件管理 / 应用保活 / SSH 与隧道配置）
OpenRC supervise-daemon 托管:
  ├─ panel    python3 /opt/alpine-getvoroa/panel.py   :3000
  ├─ sshd     /usr/sbin/sshd -D -e                    127.0.0.1:2222（默认仅回环）
  └─ tunc     cloudflared tunnel run --config /etc/tunc/config.yml   （有 Token 才启用）
```

## 集成内容

| 组件 | 来源 | 说明 |
|---|---|---|
| `panel.py` | 由 `getvoroa.com/app.py` 改造 | 网页终端（xterm.js + WebSocket/HTTP 流）、文件管理（浏览/编辑/上传/下载/压缩解压）、应用保活、SSH/隧道配置 |
| `sshx` | `https://sb.vir.kdns.fr/sh/ssh.sh` | SSH 一键配置（公钥/密码/端口/重装，交互菜单 + 命令行） |
| `tunc` | `https://tun.uvn.kdns.fr/tunc.sh` | Cloudflare Tunnel 安装 + 管理（官方 cloudflared，OpenRC 后端） |
| `guan` | `https://tun.uvn.kdns.fr/guan.sh` | 通用服务管理菜单（本镜像里直接管理 OpenRC 服务） |
| `acc` | 本仓库 | 命令行/交互管理台（状态、服务启停、公钥、Token、端口、日志） |

> 三个平台脚本在构建期下载并固化进镜像（`/usr/local/bin/sshx`、`/usr/local/bin/tunc` + `/usr/local/lib/tunc/tunc`、`/usr/local/bin/guan`），运行时 `acc update` 可从上游刷新。

## 环境变量

全部可选；平台没给的变量镜像里都有合理默认。

| 变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | `3000` | 面板监听端口（平台注入；未注入时用 3000） |
| `PANEL_PASSWORD` | 随机生成 | 面板密码；不设置时每次启动随机生成并打印到日志 / `/root/.panel/panel-password` |
| `PANEL_HOME` | `/root` | 面板主目录（面板数据在 `/root/.panel/`） |
| `FM_ROOT` | `/` | 文件管理可访问的根目录（`/` = 整个容器文件系统） |
| `SSH_ENABLED` | `true` | 是否启用 sshd |
| `SSH_PORT` | `2222` | sshd 端口（仅监听回环，需经隧道/转发访问；平台只暴露一个 HTTP 端口） |
| `SSH_LISTEN_ADDR` | `127.0.0.1` | sshd 监听地址；设 `0.0.0.0` 可对容器网络开放（如自定义 TCP 映射） |
| `SSH_PUBLIC_KEY` | 内置公钥 | root 登录公钥（逗号/换行分隔多个） |
| `SSH_PASSWORD` | 空 | 设置后开启 root 密码登录（`chpasswd`） |
| `TUNNEL_TOKEN` / `CLOUDFLARED_TOKEN` / `CF_TOKEN` / `CLFL_TOKEN` | 空 | Cloudflare Tunnel Token，任意一个即可；有 Token 时 tunc 才随开机启动 |
| `TUNC_ENABLED` | `true` | 设为 `false` 时即使有 Token 也不启动 tunc |
| `SHOW_LOG` | `true` | 把 panel / sshd / tunc 日志转发到容器 stdout |
| `ENABLE_WEB` / `ENABLE_TERMINAL` / `ENABLE_FILES` | `true` | 面板 / 网页终端 / 文件管理开关 |
| `WEB_PORT` / `ENABLE_PORT_AUTODETECT` | 自动 | 面板端口覆盖（一般不用设） |
| `TZ` | `UTC` | 时区 |

## 平台限制与设计

| 平台实测 | 设计 |
|---|---|
| 没有持久目录，每次部署都是新容器 | 主机密钥、authorized_keys、sshd_config、tunc token、面板配置全部由 `entrypoint.sh` 每次启动按环境变量重新生成 |
| 只暴露一个 HTTP 端口（`PORT`，默认 3000） | 面板监听 `0.0.0.0:$PORT`；sshd 默认只监听 `127.0.0.1:2222`，通过 Cloudflare Tunnel 的 ingress（`tcp://localhost:2222` 或 `http://localhost:3000`）访问；`/health` 不鉴权供平台健康检查 |
| 进程不是 PID 1（平台用小 init 转发信号） | `entrypoint.sh` 是容器主进程，负责引导 OpenRC（`openrc default`）并在收到 TERM 时停掉服务；`supervise-daemon` 自动拉起崩溃的 sshd/tunc/panel |
| 平台可能丢弃 `CAP_SYS_CHROOT/SETUID/SETGID` | 镜像内置 `chroot-noop.so`，经 sshd 的 init 脚本 `LD_PRELOAD` 注入，capability 完整时不干预 |
| OpenRC 不把调用方环境变量传给服务 | `entrypoint.sh` 把平台环境变量写进 `/etc/conf.d/panel`（`export`），面板和终端/应用保活都能读到 |

## 构建与发布

GitHub Actions（`.github/workflows/docker.yml`）在推送 `main` / `v*` 标签或手动触发时：
1. 构建镜像并启动容器做冒烟测试（OpenRC 服务、面板鉴权、`/health`、文件 API、WebSocket 终端 PTY、真实 SSH 公钥登录、`guan/tunc/sshx/acc` 可用性）；
2. 通过后构建 `linux/amd64` + `linux/arm64` 双架构镜像推送到 GHCR：`ghcr.io/nxcoom/alpine-getvoroa:latest`。

本地构建：

```bash
docker build -t alpine-getvoroa:test .
```

## 本地运行

```bash
docker run -d --init --name gv \
  -p 3000:3000 -p 2222:2222 \
  -e PORT=3000 -e PANEL_HOME=/root -e FM_ROOT=/ \
  -e SSH_LISTEN_ADDR=0.0.0.0 \
  -e PANEL_PASSWORD=your-password \
  -e SSH_PUBLIC_KEY="ssh-ed25519 AAAA..." \
  -e TUNNEL_TOKEN="eyJ..." \
  ghcr.io/nxcoom/alpine-getvoroa:latest
```

进入容器后：

```bash
acc            # 管理台菜单（状态/服务/公钥/Token/端口/日志）
acc status     # 服务总览
sshx           # SSH 配置菜单
tunc           # Tunnel 管理菜单
guan           # 服务管理菜单（OpenRC）
```

## 部署到 getvoroa.com

见 [DEPLOY.md](DEPLOY.md)。

## 目录结构

```
Dockerfile                 镜像构建
rootfs/etc/init.d/         OpenRC 服务脚本（net-container / sshd / tunc / panel）
rootfs/usr/local/bin/      entrypoint.sh（容器入口）、acc（管理台）
scripts/panel.py           面板（由 getvoroa.com/app.py 改造，纯标准库）
scripts/chroot-noop.c      sshd 特权分离兼容层（musl 编译）
scripts/sshx.sh, tunc.sh, guan.sh   上游平台脚本副本（Dockerfile 构建期用 ADD 拉最新）
tests/smoke.sh             容器内冒烟测试
tests/ws_terminal_test.py  WebSocket 终端会话测试
.github/workflows/docker.yml  CI：测试 + 多架构推送 GHCR
```
