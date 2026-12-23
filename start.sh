#!/bin/sh
# Altare / 任意平台的启动脚本：
#   - 首次运行自动从 config.example.json 生成 config.json
#   - 监听 $PORT（平台给的端口），没有就用 8080
#   - PUBLIC_BASE 环境变量会写进 config.json
set -e
cd "$(dirname "$0")" || exit 1

PORT="${PORT:-8080}"
CONF="relay/config.json"
if [ ! -f "$CONF" ]; then
  cp relay/config.example.json "$CONF"
  echo "[start] 生成 $CONF"
fi

python3 - "$CONF" "$PORT" "${PUBLIC_BASE:-}" <<'PY'
import json, sys
p, port, base = sys.argv[1], int(sys.argv[2]), sys.argv[3]
d = json.load(open(p, encoding="utf-8"))
net = d.setdefault("network", {})
net["listen_host"] = "0.0.0.0"
net["listen_port"] = port
if base:
    net["public_base"] = base.rstrip("/")
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("[start] listen 0.0.0.0:%d public_base=%s" % (port, net.get("public_base") or "(空)"))
PY

exec python3 relay/server.py --config "$CONF"
