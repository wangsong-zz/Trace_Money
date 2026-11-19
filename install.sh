#!/usr/bin/env bash
# ===========================================================================
# Trace_Money / bill-analyzer · 一键安装（幂等，可重复执行）
#
# 设计目标：**一条命令装完**，且不依赖现场 npm 构建、不强依赖多镜像拉取。
#   - 前端用仓库内已构建的 frontend/dist（无需 node/npm）
#   - 单阶段发布镜像，只拉 python:3.12-slim 一个基础镜像
#   - 基础镜像源 / pip 源全部可通过环境变量覆盖（弱网换国内源）
#   - 完全离线的机器可先用 docker load 导入基础镜像再安装
#
# 用法（任选其一）：
#   bash install.sh                                   # 默认：能连 Docker Hub
#   PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple bash install.sh   # 国内 pip 源
#   BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim bash install.sh  # 基础镜像走加速站
#   PORT=8100 bash install.sh                         # 换端口
#   ENABLE_OCR=1 bash install.sh                      # 镜像内置 OCR
#   INSTALL_DOCKER=1 bash install.sh                  # 未装 Docker 时尝试自动安装（网络可用时）
#
# 只碰自己的东西：仅创建/替换 bill-analyzer 容器与 bill-analyzer:local 镜像，
# 只操作 APP_DIR 目录，绝不动其它容器 / 网络 / 守护进程配置。
# ===========================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/bill-analyzer}"
PORT="${PORT:-8000}"
IMAGE="bill-analyzer:local"
NAME="bill-analyzer"
ENABLE_OCR="${ENABLE_OCR:-0}"
BASE_IMAGE="${BASE_IMAGE:-python:3.12-slim}"
PIP_INDEX="${PIP_INDEX:-}"
INSTALL_DOCKER="${INSTALL_DOCKER:-0}"
BUILD_NO_CACHE="${BUILD_NO_CACHE:-0}"

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m    OK  \033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m    WARN\033[0m %s\n' "$*"; }
info() { printf '        %s\n' "$*"; }
die()  { printf '\n\033[1;31m!! %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "请用 root 执行本脚本（sudo bash install.sh）"

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

# ---------------------------------------------------------------------------
log "1/8 环境检查"
# ---------------------------------------------------------------------------
OS_LABEL="$(cat /etc/redhat-release 2>/dev/null || uname -s)"
printf '    系统: %s\n' "$OS_LABEL"
MEM_MB="$(free -m 2>/dev/null | awk '/Mem:/{print $2}')"
DISK_MB="$(df -Pm / 2>/dev/null | awk 'NR==2{print $4}')"
printf '    内存: %sMB  磁盘可用: %sMB\n' "${MEM_MB:-?}" "${DISK_MB:-?}"
[ "${MEM_MB:-0}" -lt 800 ] && warn "内存偏小（${MEM_MB}MB），构建可能较慢"

# 组件：Docker 检测 / 可选安装
if ! command -v docker >/dev/null 2>&1; then
  if [ "$INSTALL_DOCKER" = "1" ]; then
    warn "未检测到 docker，按 INSTALL_DOCKER=1 尝试自动安装"
    if [ -f /etc/redhat-release ]; then
      yum install -y yum-utils >/dev/null 2>&1 || true
      yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo >/dev/null 2>&1 || true
      yum install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
        || die "Docker 自动安装失败（yum 源/network）。请手动安装 Docker 后重试。"
    elif [ -f /etc/debian_version ]; then
      apt-get update -y >/dev/null 2>&1 || true
      apt-get install -y docker.io docker-compose-plugin \
        || die "Docker 自动安装失败（apt 源/network）。请手动安装 Docker 后重试。"
    else
      die "未识别的发行版，无法自动安装 Docker，请手动安装后重试。"
    fi
    systemctl enable --now docker >/dev/null 2>&1 || true
    ok "Docker 已安装"
  else
    cat >&2 <<'EOF'
!! 未检测到 docker。请先安装 Docker（二选一），再执行本脚本：

   ▶ CentOS / RHEL / Rocky / AlmaLinux：
       sudo yum install -y yum-utils
       sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
       sudo yum install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
       sudo systemctl enable --nowdocker

   ▶ Ubuntu / Debian：
       sudo apt-get update
       sudo apt-get install -y docker.io docker-compose-plugin
       sudo systemctl enable --now docker

   网络受限拉不到官方源时，可改用国内镜像安装脚本：
       CentOS:  bash <(curl -fsSL https://get.daocloud.io/docker)
       Ubuntu:  bash <(curl -fsSL https://get.daocloud.io/docker)

   若本机网络可直连安装源，也可直接重跑： INSTALL_DOCKER=1 bash install.sh
EOF
    exit 1
  fi
fi

docker info >/dev/null 2>&1 || die "docker 守护进程不可用（systemctl status docker 查看）。拒绝继续以免影响现有服务。"
DOCKER_VER="$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo unknown)"
ok "docker: $DOCKER_VER"

RUNNING="$(docker ps --format '{{.Names}}\t{{.Ports}}' 2>/dev/null | head -20 || true)"
if [ -n "$RUNNING" ]; then
  info "当前运行中的容器（不会被改动）:"
  printf '%s\n' "$RUNNING" | sed 's/^/      /'
fi

# ---------------------------------------------------------------------------
log "2/8 端口检查 :$PORT"
# ---------------------------------------------------------------------------
PORT_BUSY=0
if command -v ss >/dev/null 2>&1; then
  ss -ltn 2>/dev/null | awk 'NR>1{print $4}' | grep -qE "[:.]${PORT}\$" && PORT_BUSY=1
elif command -v netstat >/dev/null 2>&1; then
  netstat -ltn 2>/dev/null | awk 'NR>2{print $4}' | grep -qE "[:.]${PORT}\$" && PORT_BUSY=1
fi
if [ "$PORT_BUSY" = "1" ]; then
  if docker ps --format '{{.Names}} {{.Ports}}' | grep -q "^${NAME} .*:${PORT}->"; then
    ok "端口 $PORT 由本项目容器占用，将原地重建"
  else
    printf '\n    端口 %s 已被下列进程占用：\n' "$PORT"
    (ss -ltnp 2>/dev/null || netstat -ltnp 2>/dev/null) | grep -E "[:.]${PORT}\$" | sed 's/^/      /' || true
    die "拒绝抢占现有服务端口。请改用其它端口，例如：PORT=8100 bash install.sh"
  fi
else
  ok "端口 $PORT 空闲"
fi

# ---------------------------------------------------------------------------
log "3/8 校验源码与前端产物"
# ---------------------------------------------------------------------------
[ -d "$SRC_DIR/backend/app" ] || die "源码不完整：$SRC_DIR/backend/app 不存在（请在项目根目录执行）"
[ -f "$SRC_DIR/backend/requirements.txt" ] || die "缺少 $SRC_DIR/backend/requirements.txt"
[ -d "$SRC_DIR/frontend/dist" ] || die "缺少 frontend/dist。请重新下载完整发布包，或在开发机 npm run build 后上传。"
[ -f "$SRC_DIR/frontend/dist/index.html" ] || die "frontend/dist 不完整（无 index.html）"
[ -f "$SRC_DIR/Dockerfile.release" ] || die "缺少 Dockerfile.release（请在项目根目录执行）"
ok "源码与前端产物齐全（dist: $(du -sh "$SRC_DIR/frontend/dist" 2>/dev/null | awk '{print $1}')）"

# ---------------------------------------------------------------------------
log "4/8 准备目录与配置"
# ---------------------------------------------------------------------------
mkdir -p "$APP_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  for item in backend frontend deploy Dockerfile Dockerfile.release docker-compose.yml .env.example README.md install.sh; do
    [ -e "$SRC_DIR/$item" ] || continue
    rm -rf "${APP_DIR:?}/$item"
    cp -a "$SRC_DIR/$item" "$APP_DIR/$item"
  done
  ok "源码已同步到 $APP_DIR"
else
  ok "已在目标目录执行，跳过同步"
fi

mkdir -p "$APP_DIR/data"
if [ ! -f "$APP_DIR/.env" ]; then
  TOKEN="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
  cat > "$APP_DIR/.env" <<EOF
# bill-analyzer 运行配置（一键安装首次生成）
TZ=Asia/Shanghai
BILL_ANALYZER_ACCESS_TOKEN=$TOKEN
BILL_ANALYZER_DISABLE_SCHEDULER=0
BILL_ANALYZER_DISABLE_OCR=$([ "$ENABLE_OCR" = "1" ] && echo 0 || echo 1)
EOF
  chmod 600 "$APP_DIR/.env"
  ok "已生成 .env（含随机访问口令）"
else
  ok "沿用已有 .env（不覆盖你的配置）"
fi

# data 属主对齐容器内 appuser(UID 10001)
chown -R 10001:10001 "$APP_DIR/data" 2>/dev/null || \
  die "data 目录 chown 失败：appuser(UID 10001) 需要写权限，否则应用反复重启。"

# ---------------------------------------------------------------------------
log "5/8 准备基础镜像 $BASE_IMAGE"
# ---------------------------------------------------------------------------
if docker image inspect "$BASE_IMAGE" >/dev/null 2>&1; then
  ok "基础镜像已存在本地：$BASE_IMAGE"
else
  info "拉取基础镜像：$BASE_IMAGE"
  info "若此处超时/失败，是本机到镜像仓库的出口受限，见 README『无法拉取镜像怎么办』"
  if ! docker pull "$BASE_IMAGE"; then
    cat >&2 <<EOF

!! 基础镜像拉取失败。这是网络出口问题，不是代码问题。任选一种方式解决后重跑本脚本：

   方式 A · 换可达的加速站（BASE_IMAGE 覆盖）：
       BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim bash install.sh
       BASE_IMAGE=docker.1ms.run/library/python:3.12-slim bash install.sh

   方式 B · 配置 Docker 守护进程镜像加速（编辑 /etc/docker/daemon.json）：
       {"registry-mirrors": ["https://docker.m.daocloud.io", "https://docker.1ms.run"]}
       然后 systemctl daemon-reload && systemctl restart docker

   方式 C · 完全离线：在一台能拉镜像的机器上导出后导入：
       源机: docker pull python:3.12-slim && docker save -o python312.tar python:3.12-slim
       本机: docker load -i python312.tar
       重跑: bash install.sh   （脚本检测到本地已有镜像会跳过拉取）
EOF
    exit 1
  fi
  ok "基础镜像拉取成功"
fi

# ---------------------------------------------------------------------------
log "6/8 构建应用镜像（ENABLE_OCR=$ENABLE_OCR）"
# ---------------------------------------------------------------------------
BUILD_ARGS=(--build-arg "BASE_IMAGE=$BASE_IMAGE" --build-arg "ENABLE_OCR=$ENABLE_OCR")
[ -n "$PIP_INDEX" ] && BUILD_ARGS+=(--build-arg "PIP_INDEX_URL=$PIP_INDEX")
[ "$BUILD_NO_CACHE" = "1" ] && BUILD_ARGS+=(--no-cache)

if ! docker build "${BUILD_ARGS[@]}" -f "$APP_DIR/Dockerfile.release" -t "$IMAGE" "$APP_DIR"; then
  warn "构建失败，尝试无缓存重建一次"
  docker build --no-cache "${BUILD_ARGS[@]}" -f "$APP_DIR/Dockerfile.release" -t "$IMAGE" "$APP_DIR" \
    || die "镜像构建失败。常见原因：① pip 源不可达（试 PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple）② apt 源不可达（OCR 模式）③ 磁盘不足。详见 README。"
fi
ok "镜像构建完成：$(docker images --format '{{.Repository}}:{{.Tag}} {{.Size}}' | grep "^$IMAGE " || echo "$IMAGE")"

# ---------------------------------------------------------------------------
log "7/8 启动容器"
# ---------------------------------------------------------------------------
if docker ps -a --format '{{.Names}}' | grep -qx "$NAME"; then
  warn "已存在同名容器，仅替换本项目容器（不动其它容器）"
  docker rm -f "$NAME" >/dev/null
fi

docker run -d \
  --name "$NAME" \
  --restart unless-stopped \
  -p "0.0.0.0:${PORT}:8000" \
  -v "$APP_DIR/data:/app/data" \
  --env-file "$APP_DIR/.env" \
  -e "DATA_DIR=/app/data" \
  -e "STATIC_DIR=/app/static" \
  "$IMAGE" >/dev/null
ok "容器已启动：$NAME"

# ---------------------------------------------------------------------------
log "8/8 等待健康检查"
# ---------------------------------------------------------------------------
HEALTHY=0
for i in $(seq 1 40); do
  if docker exec "$NAME" python -c \
      "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=3).status==200 else 1)" \
      >/dev/null 2>&1; then
    HEALTHY=1; break
  fi
  sleep 2
done

if [ "$HEALTHY" != "1" ]; then
  printf '\n    健康检查未通过，最近日志：\n'
  docker logs --tail 40 "$NAME" 2>&1 | sed 's/^/      /'
  die "部署未就绪，请把上面的日志发我排查"
fi
ok "健康检查通过"

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
TOKEN_SHOW="$(grep -E '^BILL_ANALYZER_ACCESS_TOKEN=' "$APP_DIR/.env" | cut -d= -f2- || true)"
printf '\n    \033[1;32m安装完成。访问地址: http://%s:%s\033[0m\n' "${IP:-<本机IP>}" "$PORT"
if [ -n "$TOKEN_SHOW" ]; then
  printf '    访问口令: %s   （保存在 %s/.env）\n' "$TOKEN_SHOW" "$APP_DIR"
else
  printf '    访问口令: 未设置（仅限完全可信的内网）\n'
fi
printf '    数据目录: %s/data （备份此目录即可）\n' "$APP_DIR"
printf '    查看日志: docker logs -f %s\n\n' "$NAME"
