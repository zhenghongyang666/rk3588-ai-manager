#!/usr/bin/env bash
# =========================================================
# rk3588-ai-manager 一键安装 / 升级
#
#   bash scripts/install.sh              # 在当前目录安装
#   FORCE_REBUILD=1 bash scripts/install.sh   # 不用构建缓存
#
# 做的事：检查依赖 → 生成/更新 .env → 构建 → 启动 → 等就绪 → 打印地址
# 重复执行即为升级：.env 中已有配置会保留。
# =========================================================

set -euo pipefail

cd "$(dirname "$0")/.."
REPO_DIR="$PWD"

echo "=========================================="
echo " RK3588 AI Manager —— 安装"
echo "=========================================="
echo "  目录：$REPO_DIR"

# ---------------------------------------------------------
# 1. 依赖检查
# ---------------------------------------------------------

command -v docker >/dev/null 2>&1 || {
    echo "✗ 未找到 docker，请先安装 Docker" >&2
    exit 1
}

docker info >/dev/null 2>&1 || {
    echo "✗ Docker 未运行（systemctl start docker）" >&2
    exit 1
}

if docker compose version >/dev/null 2>&1; then
    COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE=(docker-compose)
else
    echo "✗ 缺少 docker compose（docker compose / docker-compose 都不可用）" >&2
    exit 1
fi

# 温度 / DDR / NPU 读数依赖 /sys 可读
if [ ! -r /sys/class/thermal ] || [ ! -r /sys/class/devfreq ]; then
    echo "⚠ /sys/class/{thermal,devfreq} 不可读：温度与内存频率将不可用" >&2
fi

# ---------------------------------------------------------
# 2. .env
# ---------------------------------------------------------

if [ ! -f .env ]; then
    cp .env.example .env
    chmod 600 .env
    echo "  已从 .env.example 生成 .env"
fi

# 始终用真实路径覆盖 COMPOSE_HOST_DIR（搬家后自动纠正）
if grep -q '^COMPOSE_HOST_DIR=' .env; then
    sed -i "s#^COMPOSE_HOST_DIR=.*#COMPOSE_HOST_DIR=$REPO_DIR#" .env
else
    printf 'COMPOSE_HOST_DIR=%s\n' "$REPO_DIR" >> .env
fi
echo "  COMPOSE_HOST_DIR=$REPO_DIR"

MODELS_HOST_DIR="$(sed -n 's/^MODELS_HOST_DIR=//p' .env | head -1)"
MODELS_HOST_DIR="${MODELS_HOST_DIR:-/data/ai/models}"
if [ ! -d "$MODELS_HOST_DIR" ]; then
    echo "  ⚠ 模型目录不存在，正在创建：$MODELS_HOST_DIR"
    mkdir -p "$MODELS_HOST_DIR" 2>/dev/null || \
        echo "  ⚠ 创建失败（权限不足），请手动创建或改用 .env 里的 MODELS_HOST_DIR" >&2
fi

# ---------------------------------------------------------
# 3. 构建并启动
# ---------------------------------------------------------

BUILD_FLAGS=()
if [ "${FORCE_REBUILD:-0}" = "1" ]; then
    BUILD_FLAGS+=(--no-cache)
fi

echo
echo "  构建镜像（首次约 2-5 分钟）…"
"${COMPOSE[@]}" build "${BUILD_FLAGS[@]+"${BUILD_FLAGS[@]}"}"

echo "  启动服务…"
"${COMPOSE[@]}" up -d

# ---------------------------------------------------------
# 4. 等待就绪
# ---------------------------------------------------------

PORT="$(sed -n 's/^MANAGER_PORT=//p' .env | head -1)"
PORT="${PORT:-9090}"

echo "  等待服务就绪…"
ready=0
for _ in $(seq 1 40); do
    if curl -fsS -o /dev/null --max-time 3 "http://127.0.0.1:${PORT}/" 2>/dev/null; then
        ready=1
        break
    fi
    sleep 2
done

if [ "$ready" -ne 1 ]; then
    echo >&2
    echo "✗ 服务在 80 秒内未就绪，最近日志：" >&2
    docker logs --tail 50 rk3588-ai-manager >&2 || true
    exit 1
fi

# ---------------------------------------------------------
# 5. 输出
# ---------------------------------------------------------

IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
[ -n "$IP" ] || IP="127.0.0.1"

TOKEN="$(sed -n 's/^MANAGER_TOKEN=//p' .env | head -1)"

echo
echo "=========================================="
echo " 安装完成"
echo "=========================================="
if [ -n "$TOKEN" ]; then
    echo "  访问： http://$IP:${PORT}/?token=$TOKEN"
else
    echo "  访问： http://$IP:${PORT}/"
    echo
    echo "  ⚠ 当前无鉴权。同网段任何人都能切换模型、编辑配置并重启服务。"
    echo "    跨网段使用请在 .env 里设置 MANAGER_TOKEN 后重新执行本脚本。"
fi

echo
echo "---------- 自检 ----------"
curl -fsS --max-time 5 "http://127.0.0.1:${PORT}/api/health" || echo "（health 失败）"
echo
curl -fsS --max-time 5 "http://127.0.0.1:${PORT}/api/memory" || echo "（memory 失败）"
echo
echo
echo "常用命令："
echo "  ${COMPOSE[*]} logs -f          # 看日志"
echo "  ${COMPOSE[*]} restart          # 重启"
echo "  ${COMPOSE[*]} down             # 停止"
