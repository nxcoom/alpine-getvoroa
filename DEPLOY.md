# alpine-getvoroa 部署记录（getvoroa.com）

## 当前状态

| 项 | 值 |
|---|---|
| 仓库 | https://github.com/nxcoom/alpine-getvoroa |
| 镜像 | `ghcr.io/nxcoom/alpine-getvoroa:latest`（公开，linux/amd64 + linux/arm64） |
| 平台 | getvoroa.com 工作区 `vxxo`（免费账户 `acct_free`） |
| 项目 | `box` (`af181c26-9603-49da-81c5-876ec5e9bfb3`) |
| 服务 | `alpine-getvoroa`，service id `hn8cafcgn97y1gaf8lfha1vk` |
| 域名 | https://alpine-getvoroa.onvoroa.com |
| 实例 | `nano`（免费：0.1 CPU / 512 MB，会休眠） |
| 健康检查路径 | `/health`（不鉴权，返回 `ok`） |
| 容器端口 | 3000（面板） |

## 平台实测结论（决定镜像设计的依据）

| 探测 | 结果 | 设计 |
|---|---|---|
| 平台容器内 `/proc/1/cmdline` | `/sbin/docker-init -- /entrypoint.sh`（进程不是 PID 1） | entrypoint 引导 OpenRC `openrc default`，`supervise-daemon` 监督各服务；收到 TERM 时停服务退出 |
| 平台容器内进程 | supervisord 托管 sbox/sshd，OpenRC 未装 | 镜像内自带 OpenRC（`rc_sys="docker"`、`rc_cgroup_mode="disabled"`，只读 `/sys/fs/cgroup` 下不报错） |
| 平台容器 CapEff | `00000000a80425fb`（含 SETUID/SETGID/CHROOT，Docker 默认集） | 仍内置 `chroot-noop.so` 垫片，遇到丢 capability 的平台也能登录 |
| 平台端口 | 只有一个 HTTP 入口（`PORT=3000`，平台注入） | 面板监听 `0.0.0.0:$PORT`；sshd 默认只监听 `127.0.0.1:2222`，经 Cloudflare Tunnel 或网页终端访问 |
| 持久化 | 无持久目录，每次部署新容器 | 主机密钥、authorized_keys、sshd_config、tunc token、面板配置全部每次启动按环境变量重新生成 |
| 环境变量 | 平台注入到容器，但 OpenRC 不传给服务 | entrypoint 把变量写进 `/etc/conf.d/panel`（`export`），面板/终端/应用都能读到 |
| 平台内置 SSH 终端 | `/api/apps/{id}/ssh` 返回 `paid_instance`（免费版不可用） | 用面板网页终端（xterm.js + WebSocket，网关不支持 WS 时自动降级 HTTP 流）或 Cloudflare Tunnel |

## 架构

```
平台 HTTPS 边缘 (https://alpine-getvoroa.onvoroa.com)
        │
        ▼
容器 :3000  panel.py (python3, 纯标准库)
   ├─ /health                平台健康检查（免鉴权）
   ├─ /                      Web 面板：概览 / 终端 / 文件 / 应用保活 / 配置
   ├─ /api/ws, /api/term/http  网页终端（PTY → shell）
   └─ /api/files/*           文件管理（FM_ROOT=/，可浏览整个容器）
OpenRC supervise-daemon 托管:
   ├─ panel   python3 -u /opt/alpine-getvoroa/panel.py   0.0.0.0:3000
   ├─ sshd    /usr/sbin/sshd -D -e                        127.0.0.1:2222
   └─ tunc    cloudflared tunnel run --config /etc/tunc/config.yml   （有 Token 才启用）
```

## 已配置的环境变量

| 变量 | 值 | 说明 |
|---|---|---|
| `PORT` | `3000` | 面板端口 |
| `PANEL_PASSWORD` | `Panel-2026-Gv` | 面板登录密码（Basic Auth，用户名任意） |
| `PANEL_HOME` | `/root` | 面板主目录 |
| `FM_ROOT` | `/` | 文件管理根目录 = 整个容器 |
| `SSH_PORT` | `2222` | sshd 端口 |
| `SSH_LISTEN_ADDR` | `127.0.0.1` | sshd 只监听回环（平台只暴露 HTTP 入口）；如需容器网络直连改 `0.0.0.0` |
| `SSH_PUBLIC_KEY` | 环境变量.txt 里的公钥 | root 公钥登录 |
| `TUNNEL_TOKEN` | 环境变量.txt 里的 Token | Cloudflare Tunnel（实测 4 条连接注册成功） |
| `SHOW_LOG` | `true` | panel/sshd/tunc 日志转发到平台日志 |

未设置 `PANEL_PASSWORD` 时面板会每次启动随机生成密码并打印到容器日志（`/root/.panel/panel-password`）。

## 验收结果（线上）

- [x] `https://alpine-getvoroa.onvoroa.com/health` → 200 `ok`
- [x] 无密码访问 `/` → 401；带 `PANEL_PASSWORD` → 200
- [x] `/api/status`：`suite=Alpine 3.25.1`, `init=openrc`, `ssh.running=true`, `tunnel.running=true`
- [x] 公网 WebSocket 终端（wss）握手 101，PTY 执行 `echo` 拿到输出，`/etc/alpine-release` = 3.25.1
- [x] 文件管理 API：列 `/`、写/读/删文件
- [x] 应用保活：添加 `sleep 300` 应用运行中、删除正常
- [x] 平台日志：`启动 OpenRC 服务: net-container panel sshd tunc`，`cloudflared` 注册 4 条隧道连接
- [x] 平台 redeploy（POST `/api/apps/{id}/redeploy`）后重新 `live`，`/health` 200
- [x] 本地容器：SSH 公钥登录成功（`--cap-drop=SYS_CHROOT --cap-drop=SETGID --cap-drop=SETUID` 下也成功，垫片生效）
- [x] 本地容器：`guan version`、`tunc status/config check`、`sshx --port` 改端口并重启 sshd、`acc status` 均正常
- [x] GitHub Actions：`test`（冒烟+WS 终端+文件 API+真实 SSH）与 `build-push`（多架构推 GHCR）全绿

## 怎么连 SSH

平台只暴露一个 HTTP 端口，sshd 在容器内 `127.0.0.1:2222`。三种方式：

1. **Cloudflare Tunnel（已随容器运行）**：在 Cloudflare Zero Trust → 该 Tunnel 的 Public Hostname 里加一条
   `tcp://localhost:2222`（或指向 `ssh://localhost:2222` 的 SSH 应用），客户端用
   `cloudflared access tcp --hostname ssh.example.com --url localhost:2222` 或浏览器 SSH 访问。
   注意：Token 模式下的 ingress 由 Cloudflare 面板下发，容器内 `config.yml` 的 ingress 不生效。
2. **面板网页终端**（推荐，开箱即用）：浏览器打开 `https://alpine-getvoroa.onvoroa.com/`，输入密码进「终端」页签。
3. **容器网络直连**：把 `SSH_LISTEN_ADDR` 改成 `0.0.0.0` 并重启，配合平台/侧车能访问容器 2222 的通道。

## 面板相对原 app.py 的改动

`scripts/panel.py` 由 `/root/.zcode/Workspace/orkestr-box/getvoroa.com/app.py` 改造而来，保留进程管理、网页终端、文件管理三大功能：

1. **OpenRC 托管模式**：检测 `/run/openrc` + `rc-service`，sshd/tunc 不再由面板 fork，改为 `rc-service sshd|tunc restart` 控制；状态用 `rc-service status` 判定；面板自身由 OpenRC `supervise-daemon` 监督（崩溃自动拉起）。
2. **密码**：默认不再硬编码 `BaseHTTPRequestHandler`；未设 `PANEL_PASSWORD` 时每次启动随机生成并写入 `/root/.panel/panel-password` 与日志。
3. **健康检查**：新增免鉴权 `/health`、`/healthz`、`/ready`（返回 `ok`），供平台/Docker 探活。
4. **Token 变量**：依次识别 `CLOUDFLARED_TOKEN` / `TUNNEL_TOKEN` / `CF_TOKEN` / `CLFL_TOKEN`。
5. **`FM_ROOT=/` 修复**：`fm_resolve`/`fm_vpath` 在根目录为 `/` 时正确拼接（原来会拼出 `//...`）。
6. **版本显示**：`suite` 读取 `/etc/alpine-release`（显示 `Alpine 3.25.1`）。
7. **保存公钥/Token 后**自动 `rc-service sshd|tunc restart`。
8. 其余（终端协议、HTTP 流降级、文件管理、应用保活、xterm.js CDN/自有端点回退）原样保留。

## 常用操作

```bash
# 重新部署（重新拉取 :latest 镜像）
S=<dashboard session token>
curl -s -X POST -H "Authorization: Bearer $S" \
  "https://api.getvoroa.com/api/apps/hn8cafcgn97y1gaf8lfha1vk/redeploy"

# 进入容器（平台自带 SSH 终端需要付费实例；可用面板网页终端或隧道）
# 面板里也能直接开终端执行 acc / guan / tunc / sshx
acc status
acc log tunc 100
acc key-add "ssh-ed25519 AAAA..."
acc port 2222
```

## 更新镜像

修改仓库后推 `main`，Actions 自动测试并推送 `ghcr.io/nxcoom/alpine-getvoroa:latest`；然后在 getvoroa 面板点 Redeploy（或调用上面的 redeploy 接口）。
