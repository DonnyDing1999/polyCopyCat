#!/bin/bash
# polyCopyCat 看门狗（Mac mini）。cron 每分钟调一次：引擎没在跑就拉起来，所以开机后
# 不用有人登录也会自己起来，挂了下一分钟重拉。和这台机器上 polyArb / predictionTradingBot
# 的做法一致（LaunchAgent 要有人登录图形界面才启动，LaunchDaemon 要 sudo，cron 两样都不用）。
#
# 不拉起的两种情况：配置文件不存在（还没放 paper-week.json）；data/ENGINE_OFF 存在
# （ctl.sh stop 留下的人为停用标记）。
set -u
. "$(cd "$(dirname "$0")" && pwd)/lib.sh"

[ -f "$CONFIG" ] || exit 0
rotate_log
[ -e "$OFF" ] && exit 0
engine_pid > /dev/null && exit 0

engine_start
echo "$(date '+%Y-%m-%d %H:%M:%S') 看门狗拉起引擎 pid=$(cat "$PIDFILE")" >> "$APP_DIR/logs/watchdog.log"
