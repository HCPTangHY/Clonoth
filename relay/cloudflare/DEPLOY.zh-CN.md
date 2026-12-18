# Clonoth 远程访问 · Cloudflare 部署教程

适用于实例协议 v3。第一次试用可以直接使用 Cloudflare 提供的 `workers.dev` 域名。家里的电脑只需能访问外网，无需公网 IP、端口转发或 VPS。关闭部署用的终端不影响中继运行。家里电脑上的 Clonoth 服务需要保持运行。

## 先分清两个地址

| 在哪里填写 | 填什么 | 示例 |
| --- | --- | --- |
| 电脑 1 的「远程访问」 | Worker 的 WSS 地址 | `wss://clonoth-relay-test.你的子域.workers.dev` |
| 手机和电脑 2 的「服务器地址」 | 电脑 1 生成的完整实例地址 | `https://cln3-设备指纹.中继域名.invalid` |

第二个地址由软件生成。请直接复制，保留末尾的 `.invalid`。它只在 Clonoth 客户端中使用。登录时填写电脑 1 上的 Clonoth 用户名和密码。Cloudflare 不需要这些凭据。

## 1. 准备账号和文件

1. 登录 [Cloudflare 控制台](https://dash.cloudflare.com/)，选择要使用的账户，进入 **Workers & Pages**。如果尚未设置 `workers.dev` 子域，按页面提示申请一个可用名称。使用自己的域名可以跳过子域申请。
2. 在有浏览器的电脑上安装 [Node.js 22](https://nodejs.org/)。使用包含 v3 的同一份源码。只需要 `relay/cloudflare/` 目录，确认其中有 `relay.js`、`instance.js`、`wrangler.json`、`package.json`、`package-lock.json`。本地运行测试还需要 `relay.test.js`。不要上传 Clonoth 的 `data/`、`.env` 或密钥文件。
3. 打开终端。下面的命令从项目根目录开始。如果只下载了中继目录，请直接在那个目录打开终端，跳过第一行。Windows PowerShell 若限制运行脚本，可用命令提示符，或把 `npm`、`npx` 写成 `npm.cmd`、`npx.cmd`。

```sh
cd relay/cloudflare
node --version
npm ci
npx wrangler login
npx wrangler whoami
```

授权页面应由 Cloudflare 打开。检查 `whoami` 显示的账户。如果有多个账户，在下一步的配置副本里增加顶层 `account_id` 字段，填写目标账户 ID。不要将 API Token 写入配置或发送给他人。

## 2. 选择域名，生成一份部署配置

仓库默认关闭了公开地址。以下两种方式选一种。命令会在当前目录新建 `wrangler.deploy.json`，已有同名文件时会停止，请先检查原文件。以后更新沿用这份配置。

### 方式 A · 使用免费的 workers.dev 子域

```sh
node -e "const fs=require('node:fs'),c=require('./wrangler.json');c.name='clonoth-relay-test';c.workers_dev=true;fs.writeFileSync('wrangler.deploy.json',JSON.stringify(c,null,2),{flag:'wx'})"
```

测试用 Worker 名为 `clonoth-relay-test`。如果账户中已有同名服务，请在运行命令前另取一个名称，避免覆盖。部署完成后以 Wrangler 输出的域名为准。

### 方式 B · 使用自己的域名

确保域名已在当前 Cloudflare 账户下生效。选一个尚未使用的子域，不要指向家里的电脑。先把命令中的 `relay.example.com` 换成自己的子域，再运行。

```sh
node -e "const fs=require('node:fs'),c=require('./wrangler.json');c.name='clonoth-relay';c.routes=[{pattern:'relay.example.com',custom_domain:true}];fs.writeFileSync('wrangler.deploy.json',JSON.stringify(c,null,2),{flag:'wx'})"
```

Cloudflare 会为自定义域名配置 DNS 和证书。如果提示已有冲突记录，先检查该记录服务于哪个网站，建议另选空闲子域。不要直接覆盖现有记录。

两种方式都保留了 `ROOMS`、`INSTANCES` 绑定和原有的 Durable Objects 迁移记录。无需手动建库，也无需单独购买数据库。SQLite 类型的 Durable Objects 可使用 Workers Free 套餐，实际用量和费用以账户页面为准。

## 3. 检查后再发布

先做本地检查。下方命令不会上传 Worker。

```sh
npx wrangler deploy --dry-run --config wrangler.deploy.json
```

检查输出包含 `ROOMS (Room)` 和 `INSTANCES (Instance)`。若需要运行完整中继测试，另开终端在同一目录执行 `npm run dev`，等它监听 `127.0.0.1:8791` 后在原终端运行 `npm test`。完成后用 Ctrl+C 关闭本地测试服务。

**下一条命令会把中继发布到公网。** 核对账户、Worker 名称、域名和配额。首次测试建议使用独立名称，仅把地址发给自己的设备。服务有单实例限制，公开分发前仍需配置入口限流、费用提醒和滥用监控。避免记录请求正文、实例地址和 `Sec-WebSocket-Protocol` 请求头。

```sh
npx wrangler deploy --config wrangler.deploy.json
```

在控制台打开对应 Worker 的 **Settings → Domains & Routes**，确认域名已生效。在 **Bindings** 中核实两个 Durable Object 绑定。若使用自己的域名，等待证书生效。根路径直接返回 404 属于预期行为。

## 4. 验证路由

在下面命令中将 `https://relay.example.com` 换成刚部署的 HTTPS 地址。命令只检查测试路径，不需要填写真实实例地址或密码。

```sh
node -e "const base='https://relay.example.com';fetch(base+'/v3/instance/'+'a'.repeat(52)+'/auth',{method:'OPTIONS'}).then(r=>console.log(r.status,r.headers.get('access-control-allow-methods')))"
```

预期输出 `204 POST`。这只能证明域名和 v3 路由可用。下一步还需要真实登录，检查主机连接、加密握手与消息转发。

## 5. 连接 Clonoth 实例

1. 先更新电脑 1、电脑 2 和 Android 客户端至支持 v3 的版本。曾使用预览版 `cln1-` 地址的设备需要重新复制地址。先保留旧配置备份，不要手工改前缀。
2. 在电脑 1 本机登录 Clonoth，完成账号初始化。进入「设置 → 通用 → 远程访问」。展开「中继地址」，将部署输出地址开头的 `https://` 改成 `wss://`，去掉结尾斜杠和路径，填入中继地址，点击「启用远程访问」。
3. 状态变为「已连接中继」后，点击「复制连接地址」。通过可信渠道把这个完整地址传给自己的手机和电脑 2。
4. 手机关闭 Wi-Fi，使用移动数据。在 Clonoth 服务器地址栏粘贴实例地址并登录。电脑 2 可以按 `Ctrl+Shift+N` 打开连接管理器，粘贴同一地址登录。
5. 用测试会话发送消息，再断网重连。确认两端能收到新消息。最后在电脑 1 停用远程访问，检查两端断开。停用不会撤销已经签发的 JWT。设备遗失时还应修改账号密码。

## 6. 排查问题与更新

| 现象 | 检查方法 |
| --- | --- |
| 部署成功却没有访问地址 | 检查部署时是否使用 `--config wrangler.deploy.json`。仓库原始配置关闭了 workers.dev |
| `OPTIONS` 返回 404 | 检查域名、路径和部署的源码版本。v2 中继无法处理 v3 路由 |
| 电脑 1 一直重连 | 确认域名证书和 WebSocket 可用，主机能访问该域名，检查是否有重复启动的主机。不要让交互式验证页面拦截应用的连接 |
| 登录页提示离线或验证失败 | 核对 `.invalid` 完整地址，确认主机在线，三端和 Worker 都使用 v3。不要绕过证书或身份检查 |
| 返回 429 | 等待限流窗口结束并检查失败登录和连接数量。检查 Cloudflare 用量与安全规则 |
| 浏览器能访问域名，手机连接失败 | 用手机网络测试域名可达性，更新 Android System WebView。必要时改用自有域名并重新复制实例地址 |

**更新**　先保存旧源码版本和部署配置。获取新中继文件后重新运行 `npm ci`，对照新版 `wrangler.json` 合并配置变更，保留迁移记录和原域名。重复第 3、4 步。更新 Worker 可能中断已有 WebSocket。

**暂停与恢复**　只需停用某台电脑时，关闭该电脑上的远程访问。若要暂停整个中继，在 Worker 的域名及路由设置中停用相应入口。若代码更新出错，可在部署记录中查看能否回滚。涉及 Durable Objects 迁移时先检查兼容性，保留原有类和迁移历史，不要直接删除对象。

## 官方资料

- [Wrangler 命令](https://developers.cloudflare.com/workers/wrangler/commands/)
- [自定义域名](https://developers.cloudflare.com/workers/configuration/routing/custom-domains/)
- [Durable Objects 迁移](https://developers.cloudflare.com/durable-objects/reference/durable-objects-migrations/)
- [Durable Objects 计费](https://developers.cloudflare.com/durable-objects/platform/pricing/)
