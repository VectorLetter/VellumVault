#!/bin/bash
# VideoVault 安装脚本
# 安装系统依赖 + 配置开机自启动

set -e

echo "=== VideoVault 安装 ==="

# 1. Check system dependencies
echo ""
echo "检查系统依赖..."

if ! command -v yt-dlp &> /dev/null; then
    echo "安装 yt-dlp..."
    brew install yt-dlp
else
    echo "✅ yt-dlp 已安装"
fi

if ! command -v ffmpeg &> /dev/null; then
    echo "安装 ffmpeg..."
    brew install ffmpeg
else
    echo "✅ ffmpeg 已安装"
fi

if ! command -v uv &> /dev/null; then
    echo "安装 uv..."
    brew install uv
else
    echo "✅ uv 已安装"
fi

# 2. Install Python dependencies
echo ""
echo "安装 Python 依赖..."
cd "$(dirname "$0")/.."
uv sync

# 3. Create config if not exists
if [ ! -f config.yaml ]; then
    echo ""
    echo "创建配置文件..."
    cp config.example.yaml config.yaml
    echo "⚠️  请编辑 config.yaml 填入飞书配置"
fi

# 4. Create archive directories
ARCHIVE_DIR="$HOME/VideoArchive"
mkdir -p "$ARCHIVE_DIR/logs"
mkdir -p "$ARCHIVE_DIR/db"
mkdir -p "$ARCHIVE_DIR/videos"
echo "✅ 存档目录已创建: $ARCHIVE_DIR"

# 5. Setup LaunchAgent (optional)
echo ""
read -p "是否配置开机自启动？(y/n) " -n 1 -r
echo ""
if [[ $REPLY =~ ^[Yy]$ ]]; then
    PLIST_SRC="$(pwd)/scripts/com.vellumvault.plist"
    PLIST_DST="$HOME/Library/LaunchAgents/com.vellumvault.plist"

    sed -e "s|__PROJECT_DIR__|$(pwd)|g" \
        -e "s|__ARCHIVE_DIR__|$ARCHIVE_DIR|g" \
        "$PLIST_SRC" > "$PLIST_DST"
    launchctl load "$PLIST_DST"
    echo "✅ 开机自启动已配置"
    echo "   管理命令:"
    echo "   启动:  launchctl load ~/Library/LaunchAgents/com.vellumvault.plist"
    echo "   停止:  launchctl unload ~/Library/LaunchAgents/com.vellumvault.plist"
    echo "   查看日志: tail -f ~/VideoArchive/logs/stdout.log"
fi

echo ""
echo "=== 安装完成 ==="
echo ""
echo "使用方法:"
echo "  手动添加视频:   uv run vellumvault add <url>"
echo "  查看队列状态:   uv run vellumvault status"
echo "  手动运行一次:   uv run vellumvault run --once"
echo "  启动守护进程:   uv run vellumvault run"
echo ""
