# polyCopyCat 在 Mac mini 上的公共变量与函数，由 watchdog.sh / ctl.sh source。
APP_DIR="${POLYCOPYCAT_DIR:-$HOME/polyCopyCat}"
CONFIG="${POLYCOPYCAT_CONFIG:-$APP_DIR/paper-week.json}"
ENVFILE="$APP_DIR/deploy.env"          # 可选：Discord webhook 等机密，已被 .gitignore
PIDFILE="$APP_DIR/data/engine.pid"
LOG="$APP_DIR/logs/engine.log"
OFF="$APP_DIR/data/ENGINE_OFF"         # 存在即表示人为停用，看门狗不拉起
LOG_MAX_BYTES=$((50 * 1024 * 1024))

engine_pid() {
    # 打印在跑的引擎 pid；没在跑返回非零。同时核对命令行，防 pid 被别的进程复用。
    local pid
    pid="$(cat "$PIDFILE" 2>/dev/null)" || return 1
    [ -n "$pid" ] || return 1
    ps -p "$pid" -o command= 2>/dev/null | grep -q "polycopycat run" || return 1
    echo "$pid"
}

engine_start() {
    mkdir -p "$APP_DIR/data" "$APP_DIR/logs"
    cd "$APP_DIR" || return 1
    (
        if [ -f "$ENVFILE" ]; then set -a; . "$ENVFILE"; set +a; fi
        export PYTHONUNBUFFERED=1
        exec nohup "$APP_DIR/.venv/bin/python" -m polycopycat run --config "$CONFIG" \
            >> "$LOG" 2>&1 < /dev/null
    ) &
    echo $! > "$PIDFILE"
}

engine_stop() {
    local pid
    pid="$(engine_pid)" || return 0
    kill "$pid" 2>/dev/null
    for _ in $(seq 1 20); do
        kill -0 "$pid" 2>/dev/null || { rm -f "$PIDFILE"; return 0; }
        sleep 0.5
    done
    kill -9 "$pid" 2>/dev/null
    rm -f "$PIDFILE"
}

rotate_log() {
    # 日志超过上限就留一份 .1 并清空原文件（引擎以追加方式写，原地清空不用重启）。
    [ -f "$LOG" ] || return 0
    local size
    size="$(stat -f %z "$LOG" 2>/dev/null || echo 0)"
    if [ "$size" -gt "$LOG_MAX_BYTES" ]; then
        cp "$LOG" "$LOG.1" && : > "$LOG"
    fi
}
