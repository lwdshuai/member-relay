#!/bin/sh
# 容器入口：首次启动时在 /data 生成独立的 config.json（随机 admin_token），
# 之后复用 volume 里的配置，保证重建容器不换设备身份、不换管理密钥。
set -eu

DATA_DIR="${DATA_DIR:-/data}"
CONF="$DATA_DIR/config.json"

mkdir -p "$DATA_DIR"

if [ ! -f "$CONF" ]; then
    echo "[init] 首次启动，生成 $CONF"
    cp /app/relay/config.default.json "$CONF"
    # 随机化 admin_token，避免所有部署共用同一密钥
    python - "$CONF" <<'PY'
import json, secrets, sys
p = sys.argv[1]
d = json.load(open(p, encoding="utf-8"))
d["admin_token"] = secrets.token_hex(12)
net = d.setdefault("network", {})
net["listen_host"] = "0.0.0.0"
net["listen_port"] = int(net.get("listen_port") or 8080)
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("[init] admin_token 已随机生成")
PY
else
    echo "[init] 复用已有配置 $CONF"
fi

# 对外地址：容器里拿不到公网域名，必须由环境变量显式给出
if [ -n "${PUBLIC_BASE:-}" ]; then
    python - "$CONF" "$PUBLIC_BASE" <<'PY'
import json, sys
p, base = sys.argv[1], sys.argv[2].rstrip("/")
d = json.load(open(p, encoding="utf-8"))
d.setdefault("network", {})["public_base"] = base
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("[init] public_base =", base)
PY
fi

# 初始密码默认写在代码目录（容器内是临时层），软链到数据卷，重建容器不丢
ln -sf "$DATA_DIR/admin-password.txt" /app/relay/admin-password.txt

echo "[init] 启动 relay，state=$RELAY_STATE streams=$RELAY_STREAMS"
exec python -u server.py --config "$CONF"
