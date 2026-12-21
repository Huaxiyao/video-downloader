#!/usr/bin/env bash
# 安卓系统分享直达入口（安装到 ~/bin/termux-url-opener）
# 在 B站 / 抖音 App 中点击「分享 → 更多 → Termux」，自动唤起下载器并预填链接。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
START_SCRIPT="$SCRIPT_DIR/start.sh"
VD_HOST="${VD_HOST:-127.0.0.1}"
VD_PORT="${VD_PORT:-8765}"
VD_SHARE_AUTO="${VD_SHARE_AUTO:-}"  # 可设为 download（分享后立即开始下载）或 parse（自动解析画质）

SHARED_TEXT="$*"
if [[ -z "${SHARED_TEXT// }" ]]; then
  echo "未接收到分享内容"
  exit 0
fi

# 确保本地服务已启动（不打开空白首页）
bash "$START_SCRIPT" ensure

ENCODED="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$SHARED_TEXT")"
TARGET_URL="http://${VD_HOST}:${VD_PORT}/?text=${ENCODED}"
if [[ -n "$VD_SHARE_AUTO" ]]; then
  TARGET_URL="${TARGET_URL}&auto=${VD_SHARE_AUTO}"
fi

if command -v termux-open-url >/dev/null 2>&1; then
  termux-open-url "$TARGET_URL"
else
  echo "请在手机浏览器打开：${TARGET_URL}"
fi
