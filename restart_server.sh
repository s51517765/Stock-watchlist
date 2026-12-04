#!/usr/bin/env bash
set -e

# このスクリプトが配置されているディレクトリを取得
APP_DIR="$(cd "$(dirname "$0")" && pwd)"

VENV_PYTHON="$APP_DIR/venv/bin/python"
LOG_DIR="$APP_DIR/logs"
LOG_FILE="$LOG_DIR/runserver.log"

mkdir -p "$LOG_DIR"
cd "$APP_DIR"

echo "Stopping existing runserver processes..."

# 既存の runserver 関連プロセスを停止（8000のみ）
if command -v fuser >/dev/null 2>&1; then
    sudo fuser -k 8000/tcp || true
fi

echo "Starting runserver with nohup..."
nohup "$VENV_PYTHON" manage.py runserver 0.0.0.0:8000 >> "$LOG_FILE" 2>&1 &

sleep 1
ps aux | grep "[m]anage.py runserver" || true
echo "Done. Log: $LOG_FILE"