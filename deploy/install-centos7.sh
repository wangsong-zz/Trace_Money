#!/usr/bin/env bash
# ===========================================================================
# bill-analyzer · J900 (CentOS 7.9) 部署脚本（幂等，可重复执行）
#
# 设计原则：**只碰自己的东西**
#   - 只创建/替换名为 bill-analyzer 的容器与镜像
#   - 只操作 APP_DIR 目录
#   - 绝不执行 docker system prune / 重启 docker 守护进程 / 改动其它容器与网络
#
# 用法：
#   bash deploy/install-centos7.sh              # 默认装到 /opt/bill-analyzer，端口 8000
#   PORT=8100 bash deploy/install-centos7.sh    # 换端口
#   ENABLE_OCR=1 bash deploy/install-centos7.sh # 镜像内置 OCR 引擎
#   REGISTRY_MIRROR=1 bash deploy/install-centos7.sh  # 基础镜像走国内加速站
# ===========================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/bill-analyzer}"
PORT="${PORT:-8000}"
IMAGE="bill-analyzer:local"
NAME="bill-analyzer"
ENABLE_OCR="${ENABLE_OCR:-0}"
REGISTRY_MIRROR="${REGISTRY_MIRROR:-0}"
PIP_INDEX="${PIP_INDEX:-}"
BASE_IMAGE="python:3.12-slim"

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m    OK  \033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m    WARN\033[0m %s\n' "$*"; }
die()  { printf '\n\033[1;31m!! %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "请用 root 执行本脚本"

# ---------------------------------------------------------------------------
log "1/8 环境检查"
# ---------------------------------------------------------------------------
printf '    系统: %s\n' "$(cat /etc/redhat-release 2>/dev/null || uname -s)"
[ -f /etc/redhat-release ] && grep -qi 'CentOS' /etc/redhat-release || warn "非 CentOS，仍继续尝试"

command -v docker >/dev/null 2>&1 || die "未找到 docker 命令。请先安装 Docker 再执行本脚本。"
docker info >/dev/null 2>&1 || die "docker 守护进程不可用（systemctl status docker 查看）。拒绝继续以免影响现有服务。"
DOCKER_VER="$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo unknown)"
printf '    docker: %s\n' "$DOCKER_VER"

MEM_MB="$(free -m | awk '/Mem:/{print $2}')"
DISK_MB="$(df -Pm / 2>/dev/null | awk 'NR==2{print $4}')"
printf '    内存: %sMB  磁盘可用: %sMB\n' "$MEM_MB" "${DISK_MB:-?}"
[ "${MEM_MB:-0}" -lt 800 ] && warn "内存偏小（${MEM_MB}MB），构建镜像可能较慢"

# 现有容器概览（仅展示，不做任何改动）
RUNNING="$(docker ps --format '{{.Names}}\t{{.Ports}}' 2>/dev/null | head -20 || true)"
if [ -n "$RUNNING" ]; then
  printf '    当前运行中的容器（不会被改动）:\n'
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
  # 若占用者正是本项目容器（重复执行脚本时的正常情况），放行
  if docker ps --format '{{.Names}} {{.Ports}}' | grep -q "^${NAME} .*:${PORT}->"; then
    ok "端口 $PORT 由本项目容器占用，将原地重建"
  else
    printf '\n    端口 %s 已被下列进程占用：\n' "$PORT"
    (ss -ltnp 2>/dev/null || netstat -ltnp 2>/dev/null) | grep -E "[:.]${PORT}\$" | sed 's/^/      /' || true
    die "拒绝抢占现有服务端口。请改用其它端口，例如：PORT=8100 bash deploy/install-centos7.sh"
  fi
else
  ok "端口 $PORT 空闲"
fi

# ---------------------------------------------------------------------------
log "3/8 准备目录与配置"
# ---------------------------------------------------------------------------
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
[ -d "$SRC_DIR/backend/app" ] || die "源码目录不完整：$SRC_DIR/backend/app 不存在"
[ -d "$SRC_DIR/frontend/dist" ] || die "缺少已构建的前端产物 frontend/dist（请在开发机构建后一并上传）"

mkdir -p "$APP_DIR"
# 若已在目标目录执行，避免自我覆盖
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  log "    同步源码到 $APP_DIR"
  for item in backend frontend deploy docs Dockerfile docker-compose.yml .env.example README.md; do
    [ -e "$SRC_DIR/$item" ] || continue
    rm -rf "${APP_DIR:?}/$item"
    cp -a "$SRC_DIR/$item" "$APP_DIR/$item"
  done
fi

mkdir -p "$APP_DIR/data"

# .env：不存在才创建，已存在则保留（不覆盖用户配置）
if [ ! -f "$APP_DIR/.env" ]; then
  TOKEN="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
  cat > "$APP_DIR/.env" <<EOF
# bill-analyzer 运行配置（首次部署自动生成）
TZ=Asia/Shanghai
# 访问口令：浏览器首次打开会要求输入；留空=不校验（仅限完全可信的内网）
BILL_ANALYZER_ACCESS_TOKEN=$TOKEN
# 后台能力开关（1 = 关闭）
BILL_ANALYZER_DISABLE_SCHEDULER=0
BILL_ANALYZER_DISABLE_OCR=$([ "$ENABLE_OCR" = "1" ] && echo 0 || echo 1)
# 构建期开关，仅本次构建生效
BILL_ANALYZER_ENABLE_OCR=$ENABLE_OCR
EOF
  chmod 600 "$APP_DIR/.env"
  ok "已生成 .env（含随机访问口令，见 $APP_DIR/.env）"
else
  ok "沿用已有 .env"
fi
# 数据目录需与容器内 uid 10001 对齐，否则无法写库
if ! chown -R 10001:10001 "$APP_DIR/data"; then
  die "data 目录 chown 失败：容器内 appuser(UID 10001) 需要写权限，否则应用会反复重启。请检查 SELinux 上下文或文件系统挂载选项。"
fi

# ---------------------------------------------------------------------------
log "4/8 组装构建上下文（复用已构建的前端 dist，不跑 npm）"
# ---------------------------------------------------------------------------
CTX="$APP_DIR/.build-ctx"
rm -rf "$CTX"
mkdir -p "$CTX"
cp -a "$SRC_DIR/backend/app" "$CTX/app"
cp -a "$SRC_DIR/backend/requirements.txt" "$CTX/requirements.txt"
cp -a "$SRC_DIR/backend/requirements-ocr.txt" "$CTX/requirements-ocr.txt"
cp -a "$SRC_DIR/frontend/dist" "$CTX/static"
cp -a "$SRC_DIR/deploy/Dockerfile.prebuilt" "$CTX/Dockerfile"
# 显式清空 dockerignore，确保 static/ 不被排除
: > "$CTX/.dockerignore"
ok "上下文就绪：$(du -sh "$CTX" | awk '{print $1}')"

# ---------------------------------------------------------------------------
log "5/8 构建镜像 $IMAGE（ENABLE_OCR=$ENABLE_OCR）"
# ---------------------------------------------------------------------------
BUILD_ARGS=(--build-arg "ENABLE_OCR=$ENABLE_OCR")
[ -n "$PIP_INDEX" ] && BUILD_ARGS+=(--build-arg "PIP_INDEX_URL=$PIP_INDEX")

build_image() {
  docker build "${BUILD_ARGS[@]}" -t "$IMAGE" "$CTX"
}

if ! build_image; then
  warn "首次构建失败，尝试国内加速镜像源重试"
  MIRROR_BASE="docker.m.daocloud.io/library/python:3.12-slim"
  sed -i "1s|.*|# syntax=docker/dockerfile:1|" "$CTX/Dockerfile" 2>/dev/null || true
  if sed -i "s|^FROM python:3.12-slim|FROM ${MIRROR_BASE}|" "$CTX/Dockerfile" && \
     build_image; then
    BASE_IMAGE="$MIRROR_BASE"
    ok "使用加速站构建成功"
  else
    die "镜像构建失败。常见原因：① 无法访问 Docker Hub（可试 REGISTRY_MIRROR=1 或配置 daemon.json registry-mirrors）② 无法访问 PyPI（可试 PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple）"
  fi
fi
ok "镜像构建完成：$(docker images --format '{{.Repository}}:{{.Tag}} {{.Size}}' | grep "^$IMAGE " || echo "$IMAGE")"

# ---------------------------------------------------------------------------
log "6/8 启动容器"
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
log "7/8 等待健康检查"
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

# ---------------------------------------------------------------------------
log "8/8 完成"
# ---------------------------------------------------------------------------
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
TOKEN_SHOW="$(grep -E '^BILL_ANALYZER_ACCESS_TOKEN=' "$APP_DIR/.env" | cut -d= -f2- || true)"
printf '\n    \033[1;32m访问地址: http://%s:%s\033[0m\n' "${IP:-<本机IP>}" "$PORT"
if [ -n "$TOKEN_SHOW" ]; then
  printf '    访问口令: %s   （保存在 %s/.env，可自行修改后 docker restart %s）\n' "$TOKEN_SHOW" "$APP_DIR" "$NAME"
else
  printf '    访问口令: 未设置（BILL_ANALYZER_ACCESS_TOKEN 为空）\n'
fi
printf '    数据目录: %s/data （备份这个目录即可，含 bill.db 与 .secret_key）\n' "$APP_DIR"
printf '    查看日志: docker logs -f %s\n' "$NAME"
printf '    停止服务: docker stop %s\n\n' "$NAME"
