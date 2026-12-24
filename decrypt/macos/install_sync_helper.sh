#!/usr/bin/env bash
set -euo pipefail

# 编译安装独立的最小权限 WeComSyncHelper.app，并注册/重启 LaunchAgent。
# 用法：
#   bash decrypt/macos/install_sync_helper.sh [--ttl 180] [--profile <PROFILE_HASH>] [--open-settings]

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

TTL="${WECOM_SYNC_TTL:-180}"
PROFILE="${WECOM_PROFILE:-}"
CACHE_DIR="${WECOM_CACHE_DIR:-$HOME/.cache/wecom-agent/caches}"
SOCK_PATH="${WECOM_SYNC_SOCKET:-$HOME/.cache/wecom-agent/sync.sock}"
STATUS_PATH="${WECOM_SYNC_STATUS_FILE:-$HOME/.cache/wecom-agent/sync_status.json}"
PYTHON_BIN="${WECOM_SYNC_PYTHON:-$REPO_DIR/.venv/bin/python}"
BUNDLE_ID="local.wecom-agent.sync-helper"
APP_DIR="$HOME/Applications/WeComSyncHelper.app"
PLIST_PATH="$HOME/Library/LaunchAgents/$BUNDLE_ID.plist"
LOG_PATH="$HOME/.cache/wecom-agent/sync-helper.log"

OPEN_SETTINGS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ttl) TTL="$2"; shift 2 ;;
    --profile) PROFILE="$2"; shift 2 ;;
    --cache-dir) CACHE_DIR="$2"; shift 2 ;;
    --python) PYTHON_BIN="$2"; shift 2 ;;
    --open-settings) OPEN_SETTINGS=1; shift ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Python 可执行文件不存在: $PYTHON_BIN" >&2
  exit 1
fi

mkdir -p "$APP_DIR/Contents/MacOS" "$HOME/Library/LaunchAgents" "$HOME/.cache/wecom-agent"
chmod 700 "$HOME/.cache/wecom-agent"

cat > "$APP_DIR/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleExecutable</key>
  <string>WeComSyncHelper</string>
  <key>CFBundleIdentifier</key>
  <string>$BUNDLE_ID</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>WeComSyncHelper</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSUIElement</key>
  <true/>
</dict>
</plist>
EOF

clang -O2 -Wall -Wextra -o "$APP_DIR/Contents/MacOS/WeComSyncHelper" "$SCRIPT_DIR/sync_daemon.c"
codesign --force --sign - --identifier "$BUNDLE_ID" "$APP_DIR"

PROFILE_XML=""
if [[ -n "$PROFILE" ]]; then
  PROFILE_XML="    <key>WECOM_PROFILE</key>
    <string>$PROFILE</string>"
fi

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$BUNDLE_ID</string>
  <key>AssociatedBundleIdentifiers</key>
  <array>
    <string>$BUNDLE_ID</string>
  </array>
  <key>ProgramArguments</key>
  <array>
    <string>$APP_DIR/Contents/MacOS/WeComSyncHelper</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>$HOME</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>WECOM_SYNC_PYTHON</key>
    <string>$PYTHON_BIN</string>
    <key>WECOM_SYNC_SCRIPT</key>
    <string>$SCRIPT_DIR/sync_helper.py</string>
    <key>WECOM_SYNC_SOCKET</key>
    <string>$SOCK_PATH</string>
    <key>WECOM_SYNC_STATUS_FILE</key>
    <string>$STATUS_PATH</string>
    <key>WECOM_SYNC_TTL</key>
    <string>$TTL</string>
    <key>WECOM_CACHE_DIR</key>
    <string>$CACHE_DIR</string>
$PROFILE_XML
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$LOG_PATH</string>
  <key>StandardErrorPath</key>
  <string>$LOG_PATH</string>
</dict>
</plist>
EOF

UID_NUM="$(id -u)"
launchctl bootout "gui/$UID_NUM/$BUNDLE_ID" 2>/dev/null || true
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if ! launchctl print "gui/$UID_NUM/$BUNDLE_ID" >/dev/null 2>&1; then
    break
  fi
  sleep 0.3
done
launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH"

echo "Installed & started: $APP_DIR"
echo "LaunchAgent: $PLIST_PATH"
echo "Socket: $SOCK_PATH (TTL=${TTL}s)"
echo "提示：首次使用请在 系统设置 -> 隐私与安全性 -> 完全磁盘访问权限 中添加并勾选:"
echo "  $APP_DIR"
echo "勾选后运行以下命令重启 helper 使权限生效："
echo "  launchctl kickstart -k gui/$UID_NUM/$BUNDLE_ID"
if [[ "$OPEN_SETTINGS" -eq 1 ]]; then
  open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
  open -R "$APP_DIR"
fi
