#!/usr/bin/env bash
# 会员中转服务 · Linux 原生安装（systemd）
#
# 用法：
#   sudo bash deploy/linux/install.sh                    # 默认 8080，装在 /opt/member-relay
#   sudo PORT=9000 bash deploy/linux/install.sh          # 换端口
#   sudo PUBLIC_BASE=https://relay.example.com bash deploy/linux/install.sh
#
# 特点：relay 只用 Python 标准库，不创建 venv、不 pip install。
# 重复执行是安全的：已存在的 config.json / state.json 一律保留（里面是设备身份和会员会话）。
set -euo pipefail

SVC_NAME="member-relay"
SVC_USER="member-relay"
DEST="${DEST:-/opt/member-relay}"
PORT="${PORT:-8080}"
PUBLIC_BASE="${PUBLIC_BASE:-}"
PY="${PY:-python3}"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "$HERE/../.." && pwd)/relay"

log()  { printf '\033[36m[install]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[warn]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[fail]\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "需要 root：sudo bash $0"
[ -d "$SRC" ] || die "找不到源码目录 $SRC"

# ---------- 1. 检查 Python ----------
command -v "$PY" >/dev/null 2>&1 || die "缺少 $PY，请先安装 python3"
"$PY" - <<'PY' || die "Python 版本过低，需要 3.8+"
import sys
sys.exit(0 if sys.version_info >= (3, 8) else 1)
PY
log "Python: $("$PY" -V 2>&1)"

# ---------- 2. 建服务账号 ----------
if ! id "$SVC_USER" >/dev/null 2>&1; then
    useradd --system --home-dir "$DEST" --shell /usr/sbin/nologin "$SVC_USER" 2>/dev/null \
        || useradd -r -d "$DEST" -s /sbin/nologin "$SVC_USER"
    log "已创建系统用户 $SVC_USER"
else
    log "系统用户 $SVC_USER 已存在"
fi

# ---------- 3. 同步代码（保留运行期状态） ----------
mkdir -p "$DEST/relay"
for f in server.py admin_core.py pool.py qr.py resolver.py ckey.py session_refresh.py; do
    install -m 0644 "$SRC/$f" "$DEST/relay/$f"
done
rm -rf "$DEST/relay/panel" "$DEST/relay/web"
cp -r "$SRC/panel" "$DEST/relay/panel"
cp -r "$SRC/web" "$DEST/relay/web"
chmod -R a+r "$DEST/relay/panel" "$DEST/relay/web"

if [ -f "$DEST/relay/config.json" ]; then
    log "保留已有 config.json（含 admin_token）"
else
    install -m 0600 "$SRC/config.json" "$DEST/relay/config.json"
    # 模板里的 admin_token 是公开值，必须换成本机独立密钥
    "$PY" - "$DEST/relay/config.json" <<'PY'
import json, secrets, sys
p = sys.argv[1]
d = json.load(open(p, encoding="utf-8"))
d["admin_token"] = secrets.token_hex(12)
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("[install] admin_token 已随机生成")
PY
    log "已安装 config.json 模板（admin_token 已随机化）"
fi

if [ -f "$DEST/relay/state.json" ]; then
    log "保留已有 state.json（设备 guid + 会员会话），不重置"
else
    warn "首次部署：state.json 将在启动时生成新的设备 guid"
fi

# ---------- 4. 写配置：端口 / 对外地址 ----------
"$PY" - "$DEST/relay/config.json" "$PORT" "$PUBLIC_BASE" <<'PY'
import json, sys
path, port, base = sys.argv[1], int(sys.argv[2]), sys.argv[3].rstrip("/")
d = json.load(open(path, encoding="utf-8"))
net = d.setdefault("network", {})
net["listen_host"] = "0.0.0.0"
net["listen_port"] = port
if base:
    net["public_base"] = base
json.dump(d, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("[install] 监听 0.0.0.0:%d  public_base=%s" % (port, base or "(未设置，客户端将按请求 Host 推断)"))
PY

chown -R "$SVC_USER":"$SVC_USER" "$DEST/relay"
chmod 700 "$DEST/relay"
chmod 600 "$DEST/relay/config.json"

# ---------- 5. systemd ----------
UNIT="/etc/systemd/system/${SVC_NAME}.service"
cat > "$UNIT" <<EOF
[Unit]
Description=Member Relay (Tencent Video session relay)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${SVC_USER}
Group=${SVC_USER}
WorkingDirectory=${DEST}/relay
ExecStart=${PY} -u ${DEST}/relay/server.py --config ${DEST}/relay/config.json
Restart=always
RestartSec=3
# 只允许服务用户读写状态与密码文件
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=true
# 允许主动出网（要访问腾讯上游）
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$SVC_NAME" >/dev/null 2>&1 || true
systemctl restart "$SVC_NAME"
sleep 2

# ---------- 6. 自检 ----------
if systemctl is-active --quiet "$SVC_NAME"; then
    log "服务已启动"
else
    warn "服务未处于 active 状态，最近日志："
    journalctl -u "$SVC_NAME" -n 30 --no-pager || true
    die "启动失败"
fi

if command -v curl >/dev/null 2>&1; then
    for i in 1 2 3 4 5; do
        if curl -fsS -m 3 "http://127.0.0.1:${PORT}/health" >/tmp/relay_health.json 2>/dev/null; then
            log "健康检查通过：$(cat /tmp/relay_health.json)"
            break
        fi
        sleep 1
    done
fi

cat <<EOF

================================================================
安装完成
  服务名   : ${SVC_NAME}
  安装目录 : ${DEST}/relay
  监听     : 0.0.0.0:${PORT}
  控制台   : http://<服务器IP>:${PORT}/panel
  首次密码 : ${DEST}/relay/admin-password.txt
  日志     : journalctl -u ${SVC_NAME} -f
  重启     : systemctl restart ${SVC_NAME}
  卸载     : sudo bash ${HERE}/uninstall.sh
================================================================
接下来要做两件事：
  1) 打开控制台，用初始密码登录，扫码/填入会员 Cookie，确认「登录状态：已登录」
  2) 用 Nginx 或 Caddy 反代到 ${PORT}，并把 deploy/nginx.example.conf 里的域名改成你的
EOF
