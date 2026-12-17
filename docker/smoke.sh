#!/usr/bin/env bash
# 镜像冒烟：把刚构建好的镜像起成容器，确认「能启动 + 前端文件一个不缺 + 健康检查通」。
#
#   bash docker/smoke.sh iamplusdev/still-stream:0.2.5
#   STILLSTREAM_SMOKE_PORT=18801 bash docker/smoke.sh <image>
#
# 为什么单独成一个脚本：本地发版（push.sh）、CI 的门禁、打标签后对已推镜像的复检
# 都要做同一件事。三处各写一遍的结局是「本地验的是 8 个路径、CI 验的是 3 个」，
# 而漏掉的那个模块（比如 ui/board.js）恰好只在别人机器上 404——页面停在骨架不动，
# 健康检查却一路绿灯。
#
# 只验「静态资源与服务活着」：真下载要 Cookie，那是用户自己的东西，不进流水线。
set -euo pipefail

IMAGE="${1:-}"
[ -n "$IMAGE" ] || { echo "[错误] 用法：bash docker/smoke.sh <image> [port]" >&2; exit 2; }

PORT="${2:-${STILLSTREAM_SMOKE_PORT:-18766}}"
NAME="still-stream-smoke"
BASE="http://127.0.0.1:$PORT"

# 启动到就绪最多等 60 秒：冷启动要 import 一堆模块，QEMU 模拟下更慢。
WAIT_SECONDS="${STILLSTREAM_SMOKE_WAIT:-60}"

# 入口 + 样式 + 入口模块 + 每个子模块。`ui/core.js` 单独列出来是有原因的：
# 入口 200 而子模块 404 时页面是白屏，只看 `/` 的检查永远发现不了。
PATHS=(/ /ui.css /ui.js /ui/core.js /ui/jobs.js /ui/settings.js /ui/logs.js
       /ui/board.js /ui/tracks.js /ui/search.js /api/health
       /sw.js /manifest.webmanifest /icon.svg /icon-256.png
       /apple-touch-icon.png)

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

cleanup
echo "==> 冒烟 $IMAGE（端口 $PORT）"
# --read-only + tmpfs /tmp：镜像本来就该能只读跑，这条顺带把「往包里写文件」的
# 隐患变成一次失败，而不是等到用户挂只读卷时才炸。
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:8765" \
    --read-only --tmpfs /tmp \
    -e STILLSTREAM_WEB_HOST=0.0.0.0 \
    "$IMAGE" web >/dev/null

ok=0
for _ in $(seq 1 "$WAIT_SECONDS"); do
    if curl -fsS --max-time 3 "$BASE/api/health" >/dev/null 2>&1; then ok=1; break; fi
    # 容器已经退出就别再等了，直接打日志——比等满 60 秒再说话有用。
    if ! docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
        echo "[失败] 容器已退出，日志：" >&2
        docker logs "$NAME" 2>&1 | tail -40 >&2
        exit 1
    fi
    sleep 1
done

if [ "$ok" != "1" ]; then
    echo "[失败] ${WAIT_SECONDS}s 内 /api/health 没通，日志：" >&2
    docker logs "$NAME" 2>&1 | tail -40 >&2
    exit 1
fi

for path in "${PATHS[@]}"; do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$BASE$path")"
    echo "    $path -> $code"
    if [ "$code" != "200" ]; then
        echo "[失败] $path 不是 200（前端文件没打进包？）" >&2
        exit 1
    fi
done

echo "    冒烟通过：${#PATHS[@]} 个路径全 200"
