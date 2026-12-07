#!/bin/sh
# 容器入口。
#
#   web           起浏览器控制台（默认）。监听 0.0.0.0:8765，端口用
#                 `-p 8765:8765` 映射出来；队列有任务时会自动开始。
#   loop          不开 Web，纯后台按间隔循环跑队列（更省内存）
#   其它命令       原样转给 stillstream（run / add / jobs / pause / ...），
#                 用来在不开浏览器时用命令行动手
#
# 不用 cron：一个 while 循环已经够用，而且能在两次运行之间自然退出进程。
set -e

case "$1" in
    web)
        shift
        # 容器里必须监听 0.0.0.0，否则宿主机映射不进来
        exec stillstream web --host "${STILLSTREAM_WEB_HOST:-0.0.0.0}" \
             --port "${STILLSTREAM_WEB_PORT:-8765}" "$@"
        ;;
    loop)
        shift
        while true; do
            stillstream run "$@" || echo "[loop] 本轮退出码 $?，$STILLSTREAM_INTERVAL 秒后重试"
            echo "[loop] 等待 $STILLSTREAM_INTERVAL 秒"
            sleep "${STILLSTREAM_INTERVAL:-1800}"
        done
        ;;
esac

if [ "$#" -gt 0 ]; then
    exec stillstream "$@"
fi

exec stillstream web --host "${STILLSTREAM_WEB_HOST:-0.0.0.0}" --port "${STILLSTREAM_WEB_PORT:-8765}"
