#!/usr/bin/env bash
# 在 WSL / Linux 里跑一次容器冒烟测试：构建镜像 -> 起 Web -> 等健康检查 -> 打印地址。
#
#   bash docker/wsl-test.sh              构建并启动（带本机 config.toml，有 Cookie 可真实下载）
#   bash docker/wsl-test.sh --no-cookie  用 config.example.toml（只验证 Web 能起来）
#   bash docker/wsl-test.sh --no-tls     跳过 curl_cffi，构建更快（网络差时用）
#   bash docker/wsl-test.sh --down       停掉并删除测试容器
#
# 环境变量：STILLSTREAM_TEST_PORT（默认 18765）、STILLSTREAM_TEST_HOME（默认 ~/still-stream-test）
#
# 两个刻意的取舍：
#   1. 挂载目录放 WSL 的 ext4（~/still-stream-test），不放 /mnt/d。
#      Windows 盘是 drvfs，chown 无效、权限位对不上，容器里非 root（uid 1000）写不进去。
#   2. 端口默认 18765，避开本机可能已经在跑的 8765。
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TEST_HOME="${STILLSTREAM_TEST_HOME:-$HOME/still-stream-test}"
PORT="${STILLSTREAM_TEST_PORT:-18765}"
NAME="still-stream-test"
IMAGE="still-stream:test"

WITH_COOKIE=1
WITH_TLS=1
DOWN=0
for arg in "$@"; do
    case "$arg" in
        --no-cookie) WITH_COOKIE=0 ;;
        --no-tls)    WITH_TLS=0 ;;
        --down)      DOWN=1 ;;
        *) echo "未知参数：$arg（可用 --no-cookie / --no-tls / --down）" >&2; exit 2 ;;
    esac
done

if ! command -v docker >/dev/null 2>&1; then
    echo "[错误] 找不到 docker。确认 Docker Desktop 的 WSL 集成已打开，或本机装了 docker-ce。" >&2
    exit 1
fi
if ! docker info >/dev/null 2>&1; then
    echo "[错误] docker 守护进程连不上。可能是没权限：把当前用户加进 docker 组，或用 sudo 跑。" >&2
    exit 1
fi

if [ "$DOWN" = "1" ]; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    echo "已删除测试容器 $NAME（镜像 $IMAGE 保留，删掉用 docker rmi $IMAGE）"
    exit 0
fi

echo "==> 1/4 准备挂载目录 $TEST_HOME"
mkdir -p "$TEST_HOME"/{config,data,library}
if [ ! -f "$TEST_HOME/config/config.toml" ]; then
    if [ "$WITH_COOKIE" = "1" ] && [ -f "$ROOT/config.toml" ]; then
        cp "$ROOT/config.toml" "$TEST_HOME/config/config.toml"
        chmod 600 "$TEST_HOME/config/config.toml"
        echo "    用本机 config.toml（含 Cookie）"
    else
        cp "$ROOT/config.example.toml" "$TEST_HOME/config/config.toml"
        echo "    用 config.example.toml（无 Cookie，只能看界面）"
    fi
else
    echo "    沿用已有的 $TEST_HOME/config/config.toml"
fi

echo "==> 2/4 构建镜像（ WITH_TLS=$WITH_TLS ）"
docker build -f "$ROOT/docker/Dockerfile" \
    --build-arg "WITH_TLS=$WITH_TLS" \
    -t "$IMAGE" "$ROOT"

echo "==> 3/4 启动容器 $NAME -> http://127.0.0.1:$PORT"
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" \
    -p "127.0.0.1:$PORT:8765" \
    -e TZ=Asia/Shanghai \
    -e STILLSTREAM_WEB_HOST=0.0.0.0 \
    -e STILLSTREAM_WEB_PORT=8765 \
    -v "$TEST_HOME/config:/config" \
    -v "$TEST_HOME/data:/data" \
    -v "$TEST_HOME/library:/library" \
    --memory 512m \
    "$IMAGE" web >/dev/null

echo "==> 4/4 等健康检查（最多 60 秒）"
ok=0
for i in $(seq 1 30); do
    if curl -fsS --max-time 3 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
        ok=1
        break
    fi
    if ! docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
        echo "[失败] 容器已经退出，日志：" >&2
        docker logs "$NAME" 2>&1 | tail -40 >&2
        exit 1
    fi
    sleep 2
done

if [ "$ok" != "1" ]; then
    echo "[失败] 60 秒内没通过健康检查，日志：" >&2
    docker logs "$NAME" 2>&1 | tail -40 >&2
    exit 1
fi

echo
echo "容器起来了。"
echo "  控制台   http://127.0.0.1:$PORT"
echo "  健康检查 $(curl -fsS "http://127.0.0.1:$PORT/api/health")"
echo "  数据目录 $TEST_HOME/{config,data,library}"
echo
echo "接下来："
echo "  看日志   docker logs -f $NAME"
echo "  命令行   docker exec -it $NAME stillstream jobs"
echo "  关掉     bash docker/wsl-test.sh --down"
