# Go 版 media-relay 部署到 Altare（GitHub 源）

仓库：`zhaoboy9692/txsp-media-relay`（Go 1.25.5，零第三方依赖）

## 在 Altare 新建应用

| 字段 | 值 |
|---|---|
| 来源 | GitHub → `zhaoboy9692/txsp-media-relay` |
| 分支 | `main` |
| 根目录 | `./` |
| 运行时 | **Go**（若列表没有 Go，选“自定义 / 任意”并手动填命令） |
| 安装命令 | 留空 |
| 构建命令 | 留空（或 `go build -o bin/media-relay ./cmd/relay`） |
| **启动命令** | `sh start.sh` |
| 区域 | Singapore（或任意有容量的） |
| 内存 | 512 MiB ~ 1 GiB |
| 磁盘 | 2 GiB 以上 |

`start.sh` 会做四件事：
1. 没编译过就 `go build -o bin/media-relay ./cmd/relay`
2. 把 `$PORT` 当业务端口（默认 8601），管理端口取 `$PORT+1`（或 `ADMIN_PORT`）
3. 设 `BIND=0.0.0.0`
4. 启动 `./bin/media-relay`

## 端口：平台只给一个对外端口时

这个项目是**双端口**设计：`:8600` 管理台（`/panel`、`/user`、`/auth`、`/status`）
+ `:8601` 业务中转（`/_p/txsp/<app|tv>/...`）。

| 平台能力 | 怎么做 |
|---|---|
| 能开两个端口 | 业务端口=8601，管理端口=8600，两个都填上 |
| 只能开一个 | 把 `PORT` 设成平台给的那个，`start.sh` 会把管理端口放 `$PORT+1`；如果平台只转发 `$PORT`，那管理台进不去，只能靠业务口 + `relay-api-key` 调 API |

## 首次启动后

数据文件 `DATA_FILE`（默认 `./data.json`，同目录）首次启动会生成：

- `admin-password.txt` → **管理台 `/panel` 的初始密码**（12 位随机）
- `relay-api-key.txt` → **中转密钥**（`rk_` + 32 位 hex），客户端 `repoint_txsp.py --new-key` 要用它

所以**必须确保 data.json 所在目录持久化**（Altare 里通常是应用的「数据目录 / 卷」）。

## 客户端（占位包）改地址

release v1.0.0 有 4 个占位包：
- `txsp_app_placeholder.apk`（腾讯视频 Android）
- `txsp_tv_placeholder.apk`（云视听极光 TV）
- `yst_lite_placeholder.apk`（极光极速版）
- `txsp_harmony_placeholder.hap`（鸿蒙）

用仓库里的脚本改（需要 apktool / zipalign / apksigner）：

```sh
python3 scripts/repoint_txsp.py \
  --input txsp_tv_placeholder.apk \
  --output txsp_tv_mine.apk \
  --new-host <你的公网地址> \
  --new-key rk_<你的32位key>
```

注意：占位包里的中转端口写死 `:8601`，所以**服务端业务端口必须是 8601**（或你另改脚本里的端口常量）。

## 进管理台

- `http://<地址>:8600/panel` → 用 `admin-password.txt` 里的密码登录
- 首次登录后：账号池 → 导入 VIP 账号（cookie / 授权码）；设备闸门 → 放行设备
