#!/usr/bin/env bash
# 卸载 systemd 服务。默认保留 /opt/member-relay（里面是设备身份与会员会话，删了要重新登录）。
#   sudo bash deploy/linux/uninstall.sh           # 只停服务、删 unit
#   sudo bash deploy/linux/uninstall.sh --purge   # 连数据目录一起删
set -euo pipefail

SVC_NAME="member-relay"
SVC_USER="member-relay"
DEST="${DEST:-/opt/member-relay}"
PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

[ "$(id -u)" -eq 0 ] || { echo "需要 root：sudo bash $0" >&2; exit 1; }

systemctl stop "$SVC_NAME" 2>/dev/null || true
systemctl disable "$SVC_NAME" 2>/dev/null || true
rm -f "/etc/systemd/system/${SVC_NAME}.service"
systemctl daemon-reload

echo "[uninstall] 服务已停止并移除 unit"

if [ "$PURGE" -eq 1 ]; then
    rm -rf "$DEST"
    userdel "$SVC_USER" 2>/dev/null || true
    echo "[uninstall] 已删除 $DEST 与用户 $SVC_USER"
else
    echo "[uninstall] 数据目录保留在 $DEST（如需彻底删除：sudo bash $0 --purge）"
fi
