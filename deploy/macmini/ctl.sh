#!/bin/bash
# polyCopyCat 引擎的手动开关（Mac mini）。
#   ctl.sh status    是否在跑、pid、最近几行日志
#   ctl.sh stop      停引擎并留下停用标记（看门狗不再拉起）
#   ctl.sh start     去掉停用标记并立刻拉起
#   ctl.sh restart   改了配置或更新代码后用
set -u
. "$(cd "$(dirname "$0")" && pwd)/lib.sh"

case "${1:-status}" in
    status)
        if pid="$(engine_pid)"; then
            echo "在跑 pid=${pid}（启动于 $(ps -p "$pid" -o lstart= | sed 's/^ *//')）"
        else
            echo "没在跑"
        fi
        [ -e "$OFF" ] && echo "停用标记存在：${OFF}（看门狗不会拉起，ctl.sh start 恢复）"
        [ -f "$CONFIG" ] || echo "配置不存在：${CONFIG}（看门狗不会拉起）"
        [ -f "$LOG" ] && { echo "--- $LOG 最后 5 行"; tail -n 5 "$LOG"; }
        ;;
    stop)
        mkdir -p "$APP_DIR/data"; touch "$OFF"
        engine_stop; echo "已停，并留下停用标记"
        ;;
    start)
        rm -f "$OFF"
        if engine_pid > /dev/null; then echo "已经在跑"; else engine_start; echo "已拉起 pid=$(cat "$PIDFILE")"; fi
        ;;
    restart)
        rm -f "$OFF"
        engine_stop; engine_start; echo "已重启 pid=$(cat "$PIDFILE")"
        ;;
    *)
        echo "用法: $0 {status|start|stop|restart}" >&2; exit 2
        ;;
esac
