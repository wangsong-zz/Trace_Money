#!/usr/bin/env bash
# ===========================================================================
# 兼容入口：本脚本已并入仓库根目录的一键安装脚本 install.sh。
#
# 新用法请直接执行（支持 CentOS / Ubuntu 及三种网络环境，详见 README 第 0、6 章）：
#   sudo bash install.sh
#
# 保留本文件只为兼容旧文档的引用路径；它会原样转交所有环境变量：
#   APP_DIR / PORT / ENABLE_OCR / PIP_INDEX / BASE_IMAGE / INSTALL_DOCKER
# 旧脚本中的 REGISTRY_MIRROR 参数不再使用——换基础镜像请用 BASE_IMAGE。
# ===========================================================================
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec bash "$ROOT/install.sh" "$@"
