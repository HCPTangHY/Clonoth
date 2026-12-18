# Clonoth Web 前端

基于 React、Vite 和 Tailwind CSS。点击聊天侧边栏左下角的服务器名称可直接切换。选择「管理服务器…」会打开弹窗，可添加、仅保存、改名或移除地址。关闭弹窗后仍在当前聊天。登录页和「设置 → 通用」也可管理服务器。切换前若有未发送的草稿或附件，客户端会请求确认。

随 Supervisor 挂载在 `/web/` 的常规构建默认连接当前网站的协议、域名和端口。「本站」固定在列表中，切换后可随时返回。独立构建供 Pages 等静态站点使用，首次打开先选择服务器，不把静态站点当成后端。两种模式由构建命令决定，自定义域名同样适用。

点击聊天附件、正文或输入框里的图片可以预览、放大、复制和保存原图。按 `Esc` 或点击图片周围的空白区域即可关闭预览。复制图片需要浏览器允许写入剪贴板，通常要求 HTTPS 或本机地址。部分外部网站允许展示图片，但限制复制和下载。

## 独立部署

在 `adapters/web/frontend` 执行 `npm ci` 和 `npm run build:standalone`，将 `dist-standalone/` 的内容发布到网站根目录。Cloudflare Pages 可直接使用该目录作为构建输出，构建根目录为 `adapters/web/frontend`。浏览器直接连接 Supervisor，Pages 无需转发 `/v1`。选择自己信任的静态站点，提供前端脚本的站点有能力访问登录信息。

将实际使用的客户端来源加入服务器 `data/config.yaml`，保留其他配置，并重启该 Supervisor。以下示例同时允许独立网站、Windows 客户端和 Android 客户端。

```yaml
web:
  serve_frontend: true
  allowed_origins:
    - https://your-project.pages.dev
    - http://tauri.localhost
```

Windows 和 Android 0.1.2 及以上共用 `http://tauri.localhost`。只有仍需兼容 Android 0.1.0 或 0.1.1 时才需额外允许 `https://tauri.localhost`。

每个来源只填写协议、主机和可选的端口。默认只允许同源访问，`CLONOTH_WEB_ALLOWED_ORIGINS` 可用逗号分隔的列表覆盖配置。`serve_frontend: false` 跳过内置 Web 构建和挂载，适合仅提供 API 的服务器。使用本地 Desktop 模式时保留 `true`。反向代理应保留外部 Host、转发协议，并支持 WebSocket 升级。仅信任自己的反向代理。

远程服务器地址使用 HTTPS。本机可填写 `http://127.0.0.1:端口`。Windows 本地服务实际端口记录在 `app/data/desktop.port`，浏览器可能询问本地网络权限。网页与服务器的地址都不需要加 `/web` 或 `/v1`。浏览器在当前标签页保存连接选择，切换后重新加载。最近使用的地址与每个服务器的登录凭据保存在当前网站的本地存储中。删除最近地址时同时移除该登录凭据。

远程服务器提供的面板运行在隔离的 iframe 内。直接在主页面执行的脚本和样式仅接受 `src/api/hostAssets.json` 列出的内置版本。修改内置贡献后，先审查源文件，再从仓库根目录运行 `python adapters/web/frontend/pin_host_assets.py` 更新摘要。使用 `--check` 核对版本，重新构建客户端后生效。

## 目录结构

```
adapters/web/
└── frontend/
    ├── src/
    │   ├── components/     # React 组件
    │   │   ├── chat/       # 对话界面
    │   │   └── settings/   # 设置面板（节点、工具、模型、MCP 等）
    │   ├── api/            # Supervisor API 客户端
    │   ├── stores/         # Zustand 状态管理
    │   └── App.tsx         # 路由入口
    ├── dist/               # 构建产物（由 Supervisor 挂载）
    ├── vite.config.ts      # Vite 配置，base 路径为 /web/
    ├── tailwind.config.ts  # Tailwind CSS 配置
    ├── package.json
    └── tsconfig.json
```

## 前置依赖

- Node.js 18+
- npm 或 pnpm

## 构建步骤

### 1. 安装依赖

```bash
cd adapters/web/frontend
npm ci
```

`npm ci` 会严格按照 `package-lock.json` 安装依赖，更适合部署环境。日常开发需要更新依赖时再使用 `npm install`。

### 2. 开发模式

```bash
npm run dev
# 访问 http://localhost:5173/web/
```

开发模式下，API 请求需要 Supervisor 在 `http://127.0.0.1:8765` 运行。可在 `src/api/supervisorClient.ts` 中修改默认地址。

### 3. 生产构建

```bash
npm run build
```

构建产物输出到 `dist/` 目录。

### 4. 离线检查（测试）

前端离线测试使用 Vite 自带的 esbuild 和 Node 原生 `assert`。浏览器测试需额外提供 `playwright-core` 和 Chromium，执行 `npm run build:standalone` 后运行 `node --test test/standalone.cjs`。必要时设置 `CHROMIUM_PATH`。

```bash
npm ci
node test/build.mjs && node /tmp/clonoth-offline.mjs
```

输出路径可用 `CLONOTH_OFFLINE_OUT=/path/to/out.mjs` 覆盖。

若终端环境继承了 `NODE_CHANNEL_FD`（部分 agent 运行时会在 Node 退出时触发 libuv 断言），用 `env -u NODE_CHANNEL_FD -u NODE_CHANNEL_SERIALIZATION_MODE` 前缀执行同样的命令即可。

覆盖范围：子会话按 sessionId 建索引、dispatch 子任务事件路由、子会话历史空态、`response_info` 的 request 归属与 notices 独立性、reasoning 展示契约（`thinking_blocks` 优先，`thought_summary` 仅旧数据兜底）、manual/smart/yolo 审批边界、插件面板入口同源校验。两仓默认都没有 `node_modules`，先 `npm ci` 才能跑。

## 部署方式

### 方式一：Supervisor 自动挂载（默认）

Supervisor 启动时会自动检测 `adapters/web/frontend/dist/` 目录。如果存在，将其挂载到 `/web/` 路径：

```
http://{supervisor_host}:{supervisor_port}/web/
```

无需额外配置。只需确保 `dist/` 目录存在即可。

### 方式二：独立 HTTP 服务

也可以用 nginx 或其他 Web 服务器单独托管 `dist/` 目录。需要配置反向代理，将 `/v1/` 路径转发到 Supervisor API：

```nginx
server {
    listen 80;
    server_name clonoth.example.com;

    location /web/ {
        alias /path/to/clonoth/adapters/web/frontend/dist/;
        try_files $uri $uri/ /web/index.html;
    }

    location /v1/ {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
```

## 生产部署注意事项

### 构建产物同步

在多实例部署中，应在 `clonoth_original` 中执行 `npm run build`，然后将整个 `dist/` 目录（包括 `index.html`）复制到各生产实例。不要在生产实例中单独构建，因为每次 Vite 构建会生成不同的文件名哈希，导致 `index.html` 引用的文件名与实际文件不匹配。

```bash
# 正确做法
cd /path/to/clonoth_original/adapters/web/frontend
npm ci
npm run build
rm -rf /path/to/production/adapters/web/frontend/dist
mkdir -p /path/to/production/adapters/web/frontend/dist
cp -a dist/. /path/to/production/adapters/web/frontend/dist/
```

⚠️ 注意：

- `cp -a dist/. 目标目录/` 复制的是 `dist` 目录中的内容。
- 不要写成 `cp -r dist/ 目标目录/dist/`，否则在目标目录已存在时可能得到 `dist/dist/` 这种嵌套目录。
- 多实例部署时，应先在同一个构建目录生成 `dist/`，再同步到各生产实例。

### Admin Token

设置面板中的部分功能（节点编辑、工具管理、模型配置、引擎重启等）需要 Admin Token。Token 存储在 `data/.admin_token` 文件中，首次使用时在前端设置页面输入。

### base 路径

`vite.config.ts` 中 `base` 设置为 `/web/`，与 Supervisor 的挂载路径一致。如需修改挂载路径，需同步修改 `vite.config.ts` 中的 `base` 和 Supervisor 中的 `app.mount()` 路径。

## 技术栈

- React 18
- Vite 6
- Tailwind CSS 4
- Zustand（状态管理）
- js-yaml（配置文件解析）
- react-markdown + remark-gfm（Markdown 渲染）
- 无测试框架依赖（离线检查见「测试」）
