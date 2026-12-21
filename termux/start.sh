#!/usr/bin/env bash
# B站 & 抖音视频下载器 — 安卓 Termux 控制脚本（安装后可通过全局命令 `vd` 调用）

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DATA_DIR="$APP_DIR/data"
PID_FILE="$DATA_DIR/termux_server.pid"
LOG_FILE="$DATA_DIR/termux_server.log"
VD_HOST="${VD_HOST:-127.0.0.1}"
VD_PORT="${VD_PORT:-8765}"
BASE_URL="http://${VD_HOST}:${VD_PORT}"

mkdir -p "$DATA_DIR"

is_running() {
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
    rm -f "$PID_FILE"
  fi
  return 1
}

wait_healthy() {
  local tries=30
  while (( tries > 0 )); do
    if curl -fsS --max-time 1 "${BASE_URL}/api/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.3
    tries=$((tries - 1))
  done
  return 1
}

open_url() {
  local target_url="$1"
  if command -v termux-open-url >/dev/null 2>&1; then
    termux-open-url "$target_url" >/dev/null 2>&1 || true
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$target_url" >/dev/null 2>&1 || true
  fi
}

start_bg() {
  local should_open="${1:-1}"
  if is_running; then
    echo "下载器已在运行：${BASE_URL}"
    if [[ "$should_open" == "1" ]]; then
      open_url "$BASE_URL"
    fi
    return 0
  fi

  if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock >/dev/null 2>&1 || true
  fi

  nohup python3 "$APP_DIR/server.py" \
    --host "$VD_HOST" \
    --port "$VD_PORT" \
    --no-browser \
    >>"$LOG_FILE" 2>&1 &
  local pid=$!
  echo "$pid" >"$PID_FILE"

  if wait_healthy; then
    echo "========================================"
    echo "  视频下载器已启动（后台运行中）"
    echo "  访问地址: ${BASE_URL}"
    echo "  日志文件: ${LOG_FILE}"
    echo "  停止服务: vd stop"
    echo "========================================"
    if [[ "$should_open" == "1" ]]; then
      open_url "$BASE_URL"
    fi
  else
    echo "启动超时，请查看日志：${LOG_FILE}" >&2
    tail -n 20 "$LOG_FILE" >&2 || true
    return 1
  fi
}

start_fg() {
  if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock >/dev/null 2>&1 || true
    trap 'termux-wake-unlock >/dev/null 2>&1 || true' EXIT
  fi
  exec python3 "$APP_DIR/server.py" --host "$VD_HOST" --port "$VD_PORT"
}

stop_bg() {
  if is_running; then
    local pid
    pid="$(cat "$PID_FILE")"
    kill "$pid" 2>/dev/null || true
    rm -f "$PID_FILE"
    echo "已停止视频下载器 (PID: $pid)"
  else
    echo "视频下载器当前未在运行"
  fi
  if command -v termux-wake-unlock >/dev/null 2>&1; then
    termux-wake-unlock >/dev/null 2>&1 || true
  fi
}

show_status() {
  if is_running; then
    echo "运行中 (PID: $(cat "$PID_FILE")) — ${BASE_URL}"
  else
    echo "未运行（输入 vd 启动）"
  fi
}

update_app() {
  local was_running=0
  if is_running; then
    was_running=1
    stop_bg
  fi
  if [[ -d "$APP_DIR/.git" ]]; then
    echo "正在拉取最新代码..."
    git -C "$APP_DIR" pull --ff-only || echo "提示：代码拉取跳过（可能有本地修改）"
  fi
  echo "正在更新 yt-dlp..."
  python3 -m pip install --upgrade yt-dlp
  echo "更新完成！"
  if [[ "$was_running" == "1" ]]; then
    start_bg 0
  fi
}

show_help() {
  cat <<'EOF'
用法：vd [命令]

命令：
  start / (留空)   后台启动下载器并自动打开手机浏览器（默认）
  fg               前台启动（实时查看日志，按 Ctrl+C 停止）
  stop             停止后台下载器并释放防休眠锁
  status           查看当前运行状态
  open             重新在浏览器中打开下载器页面
  update           更新仓库代码与 yt-dlp
  log              查看最近 40 行运行日志
  help             显示本帮助
EOF
}

cmd="${1:-start}"
case "$cmd" in
  start)  start_bg 1 ;;
  ensure) start_bg 0 ;;
  fg)     start_fg ;;
  stop)   stop_bg ;;
  status) show_status ;;
  open)   start_bg 1 ;;
  update) update_app ;;
  log)    tail -n 40 "$LOG_FILE" 2>/dev/null || echo "暂无日志" ;;
  help|-h|--help) show_help ;;
  *)
    echo "未知命令: $cmd" >&2
    show_help >&2
    exit 1
    ;;
esac
