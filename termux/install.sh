#!/usr/bin/env bash
# B站 & 抖音视频下载器 — 安卓 Termux 一键安装脚本
#
# 支持两种运行方式：
#   1) 已克隆仓库：bash termux/install.sh
#   2) 远程一键安装：curl -fsSL https://raw.githubusercontent.com/Huaxiyao/video-downloader/main/termux/install.sh | bash

set -euo pipefail

REPO_URL="${VD_REPO_URL:-https://github.com/Huaxiyao/video-downloader.git}"
DEFAULT_INSTALL_DIR="${VD_INSTALL_DIR:-$HOME/video-downloader}"

echo "========================================================"
echo "  B站 & 抖音视频下载器 — 安卓 Termux 一键安装"
echo "========================================================"

IS_TERMUX=0
if [[ -n "${TERMUX_VERSION:-}" ]] || [[ "${PREFIX:-}" == *"com.termux"* ]] || [[ -d "/data/data/com.termux/files/usr" ]]; then
  IS_TERMUX=1
fi

if [[ "$IS_TERMUX" == "1" ]]; then
  # 1. 申请手机共享存储权限（让下载的视频直接进系统相册 Movies/VideoDownloader）
  if [[ ! -d "$HOME/storage/shared" ]]; then
    echo ""
    echo "[1/5] 正在申请手机存储权限，请在系统弹窗中点击「允许」..."
    termux-setup-storage || true
    # 等待用户点击授权弹窗（最多 10 秒，未授权也会继续，后续可手动补跑 termux-setup-storage）
    for _ in $(seq 1 10); do
      [[ -d "$HOME/storage/shared" ]] && break
      sleep 1
    done
  else
    echo "[1/5] 手机存储权限已就绪"
  fi

  # 2. 安装系统基础依赖
  echo ""
  echo "[2/5] 正在安装 Python、ffmpeg、git、curl..."
  pkg update -y
  pkg install -y python ffmpeg git curl
else
  echo "[提示] 当前未检测到 Termux 环境，将按通用 Linux 环境执行安装步骤。"
fi

# 3. 定位或克隆项目目录
echo ""
echo "[3/5] 正在准备项目文件..."
SCRIPT_SOURCE="${BASH_SOURCE[0]:-}"
APP_DIR=""
if [[ -n "$SCRIPT_SOURCE" ]] && [[ -f "$SCRIPT_SOURCE" ]]; then
  CANDIDATE_DIR="$(cd "$(dirname "$SCRIPT_SOURCE")/.." && pwd)"
  if [[ -f "$CANDIDATE_DIR/server.py" && -f "$CANDIDATE_DIR/downloader.py" ]]; then
    APP_DIR="$CANDIDATE_DIR"
  fi
fi

if [[ -z "$APP_DIR" ]]; then
  APP_DIR="$DEFAULT_INSTALL_DIR"
  if [[ -d "$APP_DIR/.git" ]]; then
    echo "检测到已有目录 $APP_DIR，正在拉取最新代码..."
    git -C "$APP_DIR" pull --ff-only || true
  else
    git clone "$REPO_URL" "$APP_DIR"
  fi
fi

chmod +x "$APP_DIR/termux/start.sh" "$APP_DIR/termux/url-opener.sh" "$APP_DIR/termux/install.sh"

# 4. 安装/更新 yt-dlp
echo ""
echo "[4/5] 正在安装 / 更新 yt-dlp..."
python3 -m pip install --upgrade yt-dlp

# 5. 安装快捷命令 `vd` 与安卓系统分享入口 `~/bin/termux-url-opener`
echo ""
echo "[5/5] 正在配置快捷命令 vd 与「分享 → Termux」直达..."
BIN_DIR="${PREFIX:-$HOME/.local}/bin"
mkdir -p "$BIN_DIR"
cat >"$BIN_DIR/vd" <<EOF
#!/usr/bin/env bash
exec bash "$APP_DIR/termux/start.sh" "\$@"
EOF
chmod +x "$BIN_DIR/vd"

mkdir -p "$HOME/bin"
URL_OPENER="$HOME/bin/termux-url-opener"
if [[ -f "$URL_OPENER" ]] && ! grep -q "video-downloader" "$URL_OPENER" 2>/dev/null; then
  BACKUP="${URL_OPENER}.bak.$(date +%s)"
  cp "$URL_OPENER" "$BACKUP"
  echo "已备份原有 termux-url-opener 到: $BACKUP"
fi
cat >"$URL_OPENER" <<EOF
#!/usr/bin/env bash
# video-downloader: 安卓系统分享直达入口
exec bash "$APP_DIR/termux/url-opener.sh" "\$@"
EOF
chmod +x "$URL_OPENER"

# 若已授权共享存储，提前创建默认相册子目录
if [[ -d "$HOME/storage/movies" ]]; then
  mkdir -p "$HOME/storage/movies/VideoDownloader"
fi

echo ""
echo "========================================================"
echo "  安装完成！"
echo "========================================================"
echo "常用操作："
echo "  1. 输入  vd          启动下载器并自动打开手机浏览器"
echo "  2. 输入  vd stop     停止后台服务"
echo "  3. 输入  vd update   一键更新代码与 yt-dlp"
echo "  4. 在 B站 / 抖音点「分享 → 更多 → Termux」可直接发给下载器！"
echo ""
if [[ -d "$HOME/storage/movies" ]]; then
  echo "默认保存位置：手机存储 / Movies / VideoDownloader（相册可见）"
else
  echo "提示：如需将视频直接存到手机相册，请运行一次：termux-setup-storage"
fi
echo "可选增强：安装 Termux:API App 并执行 pkg install termux-api，"
echo "          下载完成后将自动刷新系统相册，无需手动扫描。"
echo "========================================================"
