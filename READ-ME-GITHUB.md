# 用 GitHub 给 Altare 建应用

1. 在 GitHub 新建一个 **public** 仓库，例如 `member-relay`。
2. 把本目录全部文件传上去（网页端可以直接拖拽上传，不需要 git 命令）：
   - `Dockerfile`（根目录，Altare 会用它）
   - `relay/`
   - `deploy/`
   - `README.md` / `READ-ME-GITHUB.md`
3. 在 Altare「新建应用」里选 **GitHub** 标签，填：
   - 仓库：`<你的用户名>/member-relay`
   - 分支：`main`
   - Dockerfile 路径：`Dockerfile`（根目录这份）
4. 端口 `8080`，数据卷 `/data`，环境变量 `PUBLIC_BASE=https://<平台给的域名>`。
5. 部署后打开 `https://<平台域名>/app`，初始密码在容器日志里（`后台密码 : XXXXX`），
   或在 `/data/admin-password.txt`。
