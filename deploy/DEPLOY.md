# 自建后端部署指南

这套服务**只用 Python 标准库**，不需要 venv、不需要 pip、不需要编译。一台 1 核 1G 的机器足够。

## 0. 先明确后端在做什么（也是它能做什么的边界）

后端是**纯 HTTP 中转**，职责只有三件：

1. 保存一份会员 Cookie（`state.json`），所有客户端共用；
2. 收到客户端发来的 `getvinfo` 表单（**里面已经带了客户端自己算好的 `cKey`**），把 Cookie 换成会员的，转发给腾讯，把响应回给客户端；
3. 把播放地址里的分片请求透传给腾讯 CDN（`/s/`）。

**后端不生成 cKey，也不可能生成。** 这是实测结论，不是设计取舍：

| 通道 | 是否带 cKey | 实测结果 |
|---|---|---|
| `vv6.video.qq.com/getvinfo`（App 现行） | 带 | `em=0`，`login=0`，可出完整地址 |
| `vd.l.qq.com/proxyhttp`（Web 播放器） | 不带 | `em=85 exem=-12`，被拒 |
| `vv.video.qq.com/getinfo`（老 H5） | 不带 | `em=0` 但 `login=-2`，会员身份不被承认 |

`login` 是**会话**属性而非视频属性，同一个 Cookie 下只有带 cKey 的通道能拿到 `login=0`。另外把 `vuserid`/`vusession`/`access_token` 塞进 query、切 `platform=10201/11/101001/2`、改 `charge=1`，五种变体全部仍是 `login=-2`。

所以：**cKey 必须在有 `libqimei.so` 的客户端里算**。朋友手机上装改造版客户端，客户端算 cKey，后端只做换 Cookie 的转发——这样所有朋友共用**一个**会员会话，只占**一个**设备位。

## 1. 部署方式选择

| 方式 | 适合 | 命令 |
|---|---|---|
| Docker | 推荐，环境隔离，升级不脏系统 | 见 2 |
| systemd 原生 | 已有 Python 3.8+ 的 VPS | 见 3 |

两种方式都会**保留**已有的 `state.json`（设备 guid + 会员会话），重建容器/重装服务不会换设备身份，不会多占位。

## 2. Docker 部署

```bash
cd /path/to/member-relay

# 编辑 compose，把 PUBLIC_BASE 改成你的对外地址（不设也能跑，但分片地址可能拼错）
vim deploy/docker/docker-compose.yml

docker compose -f deploy/docker/docker-compose.yml up -d --build
docker compose -f deploy/docker/docker-compose.yml logs -f
```

数据落在 `deploy/docker/data/`：

```
data/config.json          首次启动自动生成，admin_token 随机
data/state.json           设备 guid + 会员 Cookie（务必备份）
data/admin-password.txt   控制台初始密码
data/streams.json         已登记的流
```

升级：

```bash
git pull
docker compose -f deploy/docker/docker-compose.yml up -d --build
```

容器只绑 `127.0.0.1:8080`，公网入口必须走反向代理。

## 3. systemd 原生部署

```bash
sudo PORT=8080 PUBLIC_BASE=https://relay.example.com bash deploy/linux/install.sh
```

脚本会：建 `member-relay` 系统用户 → 拷代码到 `/opt/member-relay/relay` → 写 `/etc/systemd/system/member-relay.service` → 启动 → 自检 `/health`。

```bash
systemctl status member-relay
journalctl -u member-relay -f
sudo bash deploy/linux/uninstall.sh          # 停服务，保留数据
sudo bash deploy/linux/uninstall.sh --purge  # 连数据一起删
```

## 4. 反向代理

`deploy/nginx.example.conf` 是现成模板，改域名即可。要点：

- **`/s/` 必须 `proxy_buffering off`**，否则分片被缓冲，起播要等十几秒；
- `/panel` 与 `/panel-api/` 用 IP 白名单挡掉公网，别和客户端入口混在一起；
- 客户端只用到 `/bootstrap`、`/play`、`/s/`、`/health` 四个路径。

Caddy 更省事（自动签证书）：

```
relay.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

## 5. 上线后的验收清单

```bash
# 1) 服务活着
curl -s http://127.0.0.1:8080/health
# 期望：{"ok":true,...,"logged_in":true}

# 2) 设备身份固定（记下来，之后不能变）
curl -s http://127.0.0.1:8080/bootstrap | head -c 200

# 3) 会员态
#    打开 /panel 登录 → 确认「登录状态：已登录」

# 4) 端到端
#    客户端装改造版 → 播放一个会员片 → 控制台 play 日志应出现
#    em=0 · login=0 · 档位[...]
```

`login=0` 是唯一可信的成功标志。`login=-2` 意味着上游没认这份 Cookie，回去检查会员是否过期、是否被踢下线。

## 6. 故障对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `em=85 exem=-3` | cKey 过期（cKey 是分钟级短命凭据） | 客户端重新起播，让它重算 cKey |
| `em=85 exem=-12` | 请求根本没带 cKey | 检查客户端是否走 `/play` 提交完整表单 |
| `login=-2` | 会员会话失效/被踢 | 控制台重新扫码登录 |
| `em=93` | 账号被腾讯判定违规限制播放 | 换号，这个号废了 |
| `em=61 exem=1` | vid 已下架或不存在 | 换片，不是鉴权问题 |
| 起播卡十几秒 | 反代开了 buffering | `/s/` 加 `proxy_buffering off` |
| 播放几秒后 403 | 分片地址过期（fvkey TTL） | 重新 `/play` 换新地址 |

## 7. 安全注意

- `state.json` 等价于会员账号密码，权限 600，别进 git，别放公开目录；
- `config.json` 的 `admin_token` 是管理接口凭据，各部署独立生成；
- 建议给客户端入口加一层 `access gate`（控制台里有开关），避免地址被外人扫到白嫖；
- 定期备份 `state.json`：丢了就要重新登录，而且新 guid 会多占一个设备位。
