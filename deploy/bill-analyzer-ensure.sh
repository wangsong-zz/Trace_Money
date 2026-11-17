#!/bin/sh
# 开机自启兜底：确保 bill-analyzer 容器存在且在运行。
#   - 在跑：直接退出
#   - 被删：按固定参数重建（容器 restart 策略管不到"容器不存在"这种情况）
#   - 停了：docker start
set -eu

NAME="bill-analyzer"
IMAGE="bill-analyzer:local"
ENV_FILE="/etc/bill-analyzer.env"
DATA_DIR="/opt/bill-analyzer/data"

if docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null | grep -q '^true$'; then
    echo "$NAME 已在运行"
    exit 0
fi

if docker inspect "$NAME" >/dev/null 2>&1; then
    echo "$NAME 存在但已停止，启动中"
    docker start "$NAME"
    exit 0
fi

echo "$NAME 不存在，按固定参数重建"
docker run -d --name "$NAME" --restart unless-stopped \
    -p 8000:8000 \
    -v "$DATA_DIR:/app/data" \
    --env-file "$ENV_FILE" \
    "$IMAGE"
