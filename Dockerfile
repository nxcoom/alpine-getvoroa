# ============================================================================
#  alpine-getvoroa — getvoroa.com 容器平台用的 Alpine 3.25 运行镜像
#
#  init    : OpenRC（supervise-daemon 监督 sshd / tunc / panel）
#  集成    : sshx（SSH 一键配置）· tunc（Cloudflare Tunnel）· guan（服务管理菜单）
#            + panel.py（网页终端 / 文件管理 / 应用保活 / SSH 与隧道配置）
#  持久化  : 无（平台没有持久目录；主机密钥/配置每次启动由环境变量重新生成）
#
#  构建: docker build -t ghcr.io/nxcoom/alpine-getvoroa:latest .
# ============================================================================
FROM alpine:3.25

ARG TARGETARCH
ARG SSHPX_URL=https://sb.vir.kdns.fr/sh/ssh.sh
ARG TUNC_URL=https://tun.uvn.kdns.fr/tunc.sh
ARG GUAN_URL=https://tun.uvn.kdns.fr/guan.sh

LABEL org.opencontainers.image.title="alpine-getvoroa" \
      org.opencontainers.image.description="Alpine 3.25 + OpenRC + sshx/tunc/guan + web panel (getvoroa.com)" \
      org.opencontainers.image.licenses="MIT"

ENV SSH_ENABLED=true \
    SSH_PORT=2222 \
    TUNC_ENABLED=true \
    SHOW_LOG=true \
    PANEL_HOME=/root \
    FM_ROOT=/ \
    TZ=UTC

# ---- 基础包 ----------------------------------------------------------------
RUN set -e; \
    apk_try() { \
        src="$1"; shift; \
        sed -i "s#^https\?://[^ ]*/alpine/#${src}/alpine/#" /etc/apk/repositories; \
        timeout 240 "$@" && return 0; \
        return 1; \
    }; \
    PKGS="openrc openssh-server openssh-client bash curl ca-certificates tzdata \
          python3 supervisor procps iproute2 net-tools shadow musl-utils \
          tar gzip xz bzip2 unzip ncurses-terminfo-base socat openssl"; \
    ok=0; \
    for src in https://dl-cdn.alpinelinux.org https://mirrors.edge.kernel.org https://mirror.leaseweb.com; do \
        if apk_try "$src" apk add --no-cache $PKGS; then ok=1; break; fi; \
    done; \
    [ "$ok" = 1 ] || { echo "所有 apk 源均失败"; exit 1; }; \
    command -v sshd >/dev/null && command -v python3 >/dev/null && command -v rc-service >/dev/null

# ---- sshd 特权分离兼容层（平台丢弃 CAP_SYS_CHROOT/SETUID/SETGID 时 sshd 仍可登录）----
COPY scripts/chroot-noop.c /tmp/chroot-noop.c
RUN apk add --no-cache --virtual .build-deps gcc musl-dev \
 && gcc -shared -fPIC -Os -o /usr/local/lib/chroot-noop.so /tmp/chroot-noop.c -ldl \
 && apk del .build-deps \
 && rm -f /tmp/chroot-noop.c \
 && test -f /usr/local/lib/chroot-noop.so

# ---- OpenRC 容器内适配 -----------------------------------------------------
# rc_sys=docker: 不跑挂载/设备/时钟同步那套；cgroup 在只读 /sys/fs/cgroup 下不可用 -> 关掉
RUN sed -i 's/^#rc_sys=""/rc_sys="docker"/' /etc/rc.conf \
 && sed -i 's/^#rc_cgroup_mode="unified"/rc_cgroup_mode="disabled"/' /etc/rc.conf \
 && for s in devfs mdev hwdrivers modules sysfs cgroups swclock bootmisc hostname \
              dmesg sysctl loopback mount-ro killprocs savecache; do \
        rm -f /etc/runlevels/*/"$s"; \
    done \
 && rm -f /etc/runlevels/default/* 2>/dev/null || true \
 && mkdir -p /run/openrc /run/sshd /var/log /etc/tunc /etc/conf.d /root/.ssh /home/container

# ---- 平台集成脚本（构建期固化；acc update 可在运行时刷新） -------------------
ADD $SSHPX_URL /usr/local/bin/sshx
ADD $TUNC_URL /etc/alpine-getvoroa/tunc-install.sh
ADD $GUAN_URL /etc/alpine-getvoroa/guan-install.sh
RUN chmod 755 /usr/local/bin/sshx /etc/alpine-getvoroa/tunc-install.sh /etc/alpine-getvoroa/guan-install.sh \
 && bash -n /usr/local/bin/sshx \
 && sh -n /etc/alpine-getvoroa/tunc-install.sh \
 && sh -n /etc/alpine-getvoroa/guan-install.sh \
 && cp /etc/alpine-getvoroa/guan-install.sh /usr/local/bin/guan \
 && chmod 755 /usr/local/bin/guan \
 && mkdir -p /usr/local/lib/tunc /etc/tunc /var/log

# ---- tunc：测试根目录装一遍，把 cloudflared 二进制 + 管理器 + OpenRC 服务文件固化进镜像 ----
RUN set -e; \
    TUNC_INSTALL_ROOT=/tmp/troot TUNC_INIT=openrc \
      sh /etc/alpine-getvoroa/tunc-install.sh --token build-placeholder --no-start >/dev/null 2>&1; \
    cp /tmp/troot/usr/local/lib/tunc/tunc /usr/local/lib/tunc/tunc; \
    [ -f /tmp/troot/usr/local/lib/tunc/VERSION ] && cp /tmp/troot/usr/local/lib/tunc/VERSION /usr/local/lib/tunc/VERSION; \
    cp /tmp/troot/usr/local/bin/tunc /usr/local/bin/tunc; \
    cp /tmp/troot/etc/tunc/config.yml /etc/tunc/config.yml 2>/dev/null || true; \
    sed -i 's#/tmp/troot##g' /etc/tunc/config.yml 2>/dev/null || true; \
    rm -rf /tmp/troot; \
    chmod 755 /usr/local/lib/tunc/tunc /usr/local/bin/tunc; \
    chmod 600 /etc/tunc/config.yml; \
    /usr/local/lib/tunc/tunc --version | head -1

# ---- 面板 + OpenRC 服务 + 入口 ---------------------------------------------
COPY scripts/panel.py /opt/alpine-getvoroa/panel.py
COPY rootfs/etc/init.d/net-container /etc/init.d/net-container
COPY rootfs/etc/init.d/sshd /etc/init.d/sshd
COPY rootfs/etc/init.d/tunc /etc/init.d/tunc
COPY rootfs/etc/init.d/panel /etc/init.d/panel
COPY rootfs/usr/local/bin/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY rootfs/usr/local/bin/acc /usr/local/bin/acc

RUN chmod 755 /opt/alpine-getvoroa/panel.py /usr/local/bin/entrypoint.sh /usr/local/bin/acc \
              /etc/init.d/net-container /etc/init.d/sshd /etc/init.d/tunc /etc/init.d/panel \
 && python3 -m py_compile /opt/alpine-getvoroa/panel.py \
 && sh -n /usr/local/bin/entrypoint.sh \
 && sh -n /etc/init.d/net-container /etc/init.d/sshd /etc/init.d/tunc /etc/init.d/panel \
 && rc-update add net-container default \
 && rc-update add panel default \
 && rc-update add sshd default

# 注意：不要在这里 rc-update add tunc —— entrypoint 只在有 Token 时才启用 tunc
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=6s --start-period=25s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:${PORT:-3000}/health || exit 1

WORKDIR /root
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
