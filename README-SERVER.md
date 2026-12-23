# 服务器部署（自建 VPS）

上传本目录到服务器后执行：

## 方式 A：systemd 原生（有 Python 3.8+，最省事）

```bash
tar xzf member-relay-server.tar.gz && cd member-relay
sudo PORT=8080 PUBLIC_BASE=https://relay.example.com bash deploy/linux/install.sh
```

装好后：
- 服务：`systemctl status member-relay`
- 目录：`/opt/member-relay/relay`
- 首次后台密码：`/opt/member-relay/relay/admin-password.txt`
- 日志：`journalctl -u member-relay -f`

## 方式 B：Docker

```bash
cd member-relay
mkdir -p deploy/docker/data
docker compose -f deploy/docker/docker-compose.yml up -d --build
# 首次密码：deploy/docker/data/admin-password.txt
```

## 反代（Nginx）

把 `deploy/nginx.relay.conf` 复制到 `/etc/nginx/conf.d/member-relay.conf`，
替换 `relay.example.com` 与 `[你的公网IP]`，然后：

```bash
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d relay.example.com
```

后端只绑 127.0.0.1:8080，公网只走 443。

## 配好之后要做的

1. 打开 `https://relay.example.com/panel` 登录，**改初始密码**。
2. 面板 → 会员会话 → 导入 VIP cookie，确认「登录状态：已登录」。
3. 面板 → 设备身份 → 填 `guid / qimei36 / model / brand / s4`（与 cookie 同源设备）。
4. 开指纹统一并重启：
   ```bash
   echo 2 > /opt/member-relay/relay/fp_unify && sudo systemctl restart member-relay
   ```
5. 客户端 APK 的 `RELAY` 改成 `https://relay.example.com`，`relay_key` 改成 `relay/config.json` 里的值。
6. 面板 → 接入授权 → 打开准入闸，新设备需 approve 或用接入码。

## 随包已修

- `deploy/docker/Dockerfile` 原来漏拷 `resolver.py / ckey.py / session_refresh.py` 与 `web/`，已补；
- `deploy/linux/install.sh` 同步文件清单同样漏了这三个模块，已补；
- 新增 `deploy/nginx.relay.conf`（原模板只有 4 个 location，缺 native 入口与分片缓冲设置）。
