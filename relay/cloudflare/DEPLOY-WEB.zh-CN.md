# Clonoth 中继 v3 · 用浏览器部署 Cloudflare Worker

适用于随附的 `Clonoth-Relay-v3-GitHub.zip`。可以在浏览器里完成整个流程，电脑上无需安装 Node.js 或 Wrangler。首次测试用免费的 workers.dev 子域即可。

## 1. 上传到自己的 GitHub 仓库

1. 在电脑上解压 ZIP。应能看到 `relay.js`、`instance.js`、`package.json`、`package-lock.json`、`wrangler.json` 等文件。
2. 登录 [GitHub](https://github.com/new)，新建一个名为 `clonoth-pair-relay` 的 **Private** 仓库。
3. 在空仓库点 **uploading an existing file**。如果仓库已有文件，点 **Add file → Upload files**。
4. 选中解压出来的文件，拖到上传区域。请确认 `wrangler.json` 与 `relay.js` 都在仓库根目录。只上传中继源码，不要上传 ZIP 本身、电脑上的 `data` 目录、账号密码或任何密钥。
5. 点击 **Commit changes**，将文件提交到 `main` 分支。

## 2. 在 Cloudflare 创建应用程序

1. 登录 [Cloudflare 控制台](https://dash.cloudflare.com/)，选择账户，进入 **Workers & Pages → 创建应用程序**。
2. 选择 **GitHub** 或 **导入现有 Git 存储库**。进入的是 Workers 构建流程。静态文件上传入口只负责托管文件，无法按这个项目的配置创建中继服务。
3. 首次使用时，给 Cloudflare 授权访问刚建的仓库即可。选择 `clonoth-pair-relay`。
4. 核对以下设置。

| 设置 | 填写内容 |
| --- | --- |
| Worker 名称 | `clonoth-pair-relay`，与 `wrangler.json` 的 `name` 一致 |
| 生产分支 | `main` |
| 根目录 | 保持默认的仓库根目录 |
| 构建命令 | 留空，使用默认依赖安装 |
| 部署命令 | `npx wrangler deploy`，由 Cloudflare 执行 |
| 构建变量 | `NODE_VERSION` 设为 `22` |

如果账户中已有同名 Worker，请先在 GitHub 编辑 `wrangler.json` 的 `name`，再在控制台使用相同的新名称，避免覆盖现有服务。这个附件的配置已启用 `workers_dev`。若直接导入完整的 Clonoth 仓库，根目录要改成 `relay/cloudflare`，还需要在自己的配置中将 `workers_dev` 设为 `true` 或配置自有域名。

5. 点 **部署**。这一步会公开 Worker 入口。若提示设置 `workers.dev` 子域，按提示选择可用名称。构建完成后，打开 Worker 的 **设置 → 域和路由**，复制实际分配的域名。检查 **绑定** 中有 `ROOMS` 和 `INSTANCES` 两个 Durable Object。首次部署会自动创建它们，无需手工建立数据库。
6. 以后推送到生产分支可能触发自动部署。只允许可信人员修改仓库。首次测试请留意 Workers 的流量与费用，公开推广前应另配限流和滥用监控。

## 3. 把地址填到正确的位置

假设控制台给出的地址为 `https://clonoth-pair-relay.myname.workers.dev`。直接访问首页返回 404 是正常情况。实际操作请用你自己的域名。

- **电脑 1** 打开最新版 Clonoth，进入「设置 → 通用 → 远程访问」。展开「中继地址」，将域名写为 `wss://clonoth-pair-relay.myname.workers.dev`，不带路径。点「启用远程访问」，等到「已连接中继」后点「复制连接地址」。
- **手机和电脑 2** 在 Clonoth 的服务器地址栏粘贴电脑 1 复制的完整 `https://cln3-…invalid` 地址，使用电脑 1 的 Clonoth 账号登录。请勿手工替换旧版地址前缀。
- **验证** 手机关闭 Wi-Fi，改用移动数据访问，发送一条测试消息。停用电脑 1 的远程访问后，检查手机连接是否断开。

需要支持 v3 的主机与客户端。旧安装包无法使用新版中继。若要停止整个中继，可在 Worker 的「域和路由」关闭公开入口。使用公共域名测试时，应保护好账号并避免记录请求正文和 WebSocket 协议头。此版本尚未通过独立安全审计。

[Cloudflare 官方的 Git 导入说明](https://developers.cloudflare.com/workers/ci-cd/builds/)
