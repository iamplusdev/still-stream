#!/usr/bin/env bash
# 构建并推送官方镜像到 Docker Hub：iamplusdev/still-stream
#
#   bash docker/push.sh                构建 -> 冒烟 -> 打 tag -> 推送 + 同步仓库页
#   bash docker/push.sh --no-smoke     跳过冒烟（网络差、只想发镜像时用）
#   bash docker/push.sh --no-push      只构建本地镜像，不推送（先验证）
#   bash docker/push.sh --no-hub       只推镜像，不同步 Docker Hub 仓库页文案
#   bash docker/push.sh --multiarch    额外构建 amd64 + arm64 多架构清单（NAS/树莓派用）
#   bash docker/push.sh --tag dev      额外推一个自定义 tag
#
# 版本号取自 pyproject.toml 的 version；镜像标签写成 latest / 0.2.0 / 0.2。
#
# 为什么顺手同步仓库页：镜像更新了、Hub 上还是三个月前的说明，装的人照着旧文档
# 操作——这一步就是防这个。文案来源是仓库 README（见 docker/hub-push.py）。
#
# 多架构为什么要单开关：buildx 的 arm64 走 QEMU 模拟，`pip install curl_cffi`
# 在模拟环境下没有预编译轮子，会退化到源码编译并折腾十几分钟。默认只发本机架构；
# 真需要 arm64 时用 --multiarch，并用 WITH_TLS=0 避开这个坑：
#   WITH_TLS=0 bash docker/push.sh --multiarch
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="${DOCKER_REPO:-iamplusdev/still-stream}"
PLATFORMS="${PLATFORMS:-linux/amd64,linux/arm64}"

SMOKE=1
PUSH=1
HUB=1
MULTIARCH=0
EXTRA_TAG=""
for arg in "$@"; do
    case "$arg" in
        --no-smoke) SMOKE=0 ;;
        --no-push)  PUSH=0 ;;
        --no-hub)   HUB=0 ;;
        --multiarch) MULTIARCH=1 ;;
        --tag) EXTRA_TAG="${2:-}"; shift 2 ;;
        *) echo "未知参数：$arg" >&2; exit 2 ;;
    esac
done

if ! command -v docker >/dev/null 2>&1; then
    echo "[错误] 找不到 docker。" >&2
    exit 1
fi
if ! docker info >/dev/null 2>&1; then
    echo "[错误] docker 守护进程连不上（权限或未启动）。" >&2
    exit 1
fi

# tr -d '\r'：Windows 上检出/编辑过的 pyproject.toml 可能带 CRLF，
# 回车会一起被塞进 tag，docker 直接报 invalid reference format。
VERSION="$(sed -n 's/^version *= *"\(.*\)"/\1/p' "$ROOT/pyproject.toml" | head -1 | tr -d '\r')"
[ -n "$VERSION" ] || { echo "[错误] 读不到 pyproject.toml 的 version" >&2; exit 1; }
MINOR="${VERSION%.*}"; MINOR="${MINOR%$'\r'}"
REVISION="$(git -C "$ROOT" rev-parse --short=12 HEAD 2>/dev/null || echo unknown)"
CREATED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

echo "==> 仓库 $REPO   版本 $VERSION   提交 $REVISION"

if [ "$PUSH" = "1" ]; then
    # 提前检查凭据，免得白构建一遍才发现没登录。
    # 不用 $HOME：从 Windows 侧调 wsl 时 HOME 可能被改写，这里直接问 passwd 取真实家目录。
    REAL_HOME="$(getent passwd "$(id -u)" | cut -d: -f6)"
    CFG="${DOCKER_CONFIG:-$REAL_HOME/.docker}/config.json"
    if ! grep -q 'index.docker.io' "$CFG" 2>/dev/null; then
        echo "[错误] 没登录 Docker Hub（$CFG）。先执行：docker login -u <用户名>" >&2
        exit 1
    fi
fi

if [ "$MULTIARCH" = "1" ]; then
    echo "==> 构建多架构镜像（$PLATFORMS）"
    ARGS=(--platform "$PLATFORMS"
          --build-arg "VERSION=$VERSION"
          --build-arg "REVISION=$REVISION"
          --build-arg "CREATED=$CREATED"
          -f "$ROOT/docker/Dockerfile")
    [ -n "${WITH_TLS:-}" ] && ARGS+=(--build-arg "WITH_TLS=$WITH_TLS")
    TAGS=(-t "$REPO:latest" -t "$REPO:$VERSION" -t "$REPO:$MINOR")
    [ -n "$EXTRA_TAG" ] && TAGS+=(-t "$REPO:$EXTRA_TAG")
    if [ "$PUSH" = "1" ]; then
        docker buildx build "${ARGS[@]}" "${TAGS[@]}" --push "$ROOT"
    else
        docker buildx build "${ARGS[@]}" "${TAGS[@]}" --load "$ROOT"
    fi
else
    echo "==> 构建本机架构镜像"
    ARGS=(--build-arg "VERSION=$VERSION"
          --build-arg "REVISION=$REVISION"
          --build-arg "CREATED=$CREATED"
          -f "$ROOT/docker/Dockerfile"
          -t "$REPO:latest" -t "$REPO:$VERSION" -t "$REPO:$MINOR")
    [ -n "${WITH_TLS:-}" ] && ARGS+=(--build-arg "WITH_TLS=$WITH_TLS")
    [ -n "$EXTRA_TAG" ] && ARGS+=(-t "$REPO:$EXTRA_TAG")
    docker build "${ARGS[@]}" "$ROOT"

    if [ "$SMOKE" = "1" ]; then
        echo "==> 冒烟：起容器 -> /api/health -> /ui.css /ui.js + /ui/*.js 模块"
        NAME="still-stream-smoke"
        PORT="${STILLSTREAM_SMOKE_PORT:-18766}"
        docker rm -f "$NAME" >/dev/null 2>&1 || true
        docker run -d --name "$NAME" -p "127.0.0.1:$PORT:8765" \
            --read-only --tmpfs /tmp \
            -e STILLSTREAM_WEB_HOST=0.0.0.0 \
            "$REPO:$VERSION" web >/dev/null
        ok=0
        for _ in $(seq 1 30); do
            if curl -fsS --max-time 3 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
                ok=1; break
            fi
            docker ps --format '{{.Names}}' | grep -qx "$NAME" || break
            sleep 2
        done
        if [ "$ok" != "1" ]; then
            echo "[失败] 健康检查没过，日志：" >&2
            docker logs "$NAME" 2>&1 | tail -40 >&2
            docker rm -f "$NAME" >/dev/null 2>&1 || true
            exit 1
        fi
        # 前端文件被打进包里没有，这一步最能暴露。模块也要逐个验：
        # 入口 200 而 `ui/core.js` 404 的话，页面会停在骨架不动。
        for path in / /ui.css /ui.js /ui/core.js /ui/jobs.js /ui/settings.js \
                    /ui/logs.js /ui/board.js; do
            code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT$path")"
            echo "    $path -> $code"
            [ "$code" = "200" ] || { echo "[失败] $path 不是 200" >&2; docker rm -f "$NAME" >/dev/null 2>&1; exit 1; }
        done
        docker rm -f "$NAME" >/dev/null 2>&1 || true
        echo "    冒烟通过"
    fi

    if [ "$PUSH" = "1" ]; then
        echo "==> 推送"
        for t in latest "$VERSION" "$MINOR" ${EXTRA_TAG:+"$EXTRA_TAG"}; do
            docker push "$REPO:$t"
        done
    fi
fi

# 镜像推完再动仓库页文案：这一步失败不该让整条发版命令变红——
# 镜像已经上去了，文案可以事后补（单独跑 hub-push.py 即可）。
if [ "$PUSH" = "1" ] && [ "$HUB" = "1" ]; then
    echo "==> 同步 Docker Hub 仓库页（描述 + README）"
    if command -v python3 >/dev/null 2>&1; then
        DOCKER_REPO="$REPO" python3 "$ROOT/docker/hub-push.py" \
            || echo "[警告] 仓库页没同步成功（镜像已推送）。网络好了单独跑：python3 docker/hub-push.py" >&2
    else
        echo "[警告] 没有 python3，跳过仓库页同步" >&2
    fi
fi

echo
echo "完成：$REPO:$VERSION"
echo "  拉取  docker pull $REPO:$VERSION"
echo "  页面  https://hub.docker.com/r/$REPO"
