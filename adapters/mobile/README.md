# Clonoth Android 0.2.7 预览版

在要访问的 Clonoth 实例中打开「设置 → 通用 → 远程访问」，启用后复制完整的 `https://cln3-…` 连接地址。将它粘贴到手机的「服务器地址」中，使用该实例的账号登录。中继域名已包含在连接地址中。旧版 `cln1-` 地址需要重新复制。

## 本机 Worker

Worker 默认关闭。它使用单独的实例地址和设备凭据，与聊天登录无关。手机可以在连接 A 实例聊天时为 B 实例提供工具。新版不需要 `device_use` 插件，也不使用输入框上的手机工具按钮。Supervisor 和 Engine 需同步更新，以便向手机提供已核实的会话身份。

1. 登录目标实例，打开「设置 → 通用 → 远程设备」，允许接入，选择「按会话启用」，生成接入密钥并复制连接配置。远程登录时默认填写当前 HTTPS 地址或完整的 `cln3` 地址，请核对后复制。
2. 在手机的「设置 → 通用 → 本机 Worker」中点击「配置 Worker」，也可以从服务器选择页或登录页打开「本机 Worker 设置」。输入名称和地址、接入密钥，或在密钥栏粘贴完整连接配置。核对服务器地址，点击「连接并共享文件」。首次连接时按系统提示允许通知和文件访问，返回应用后继续连接。注册成功后建议关闭新设备接入。
3. 在任意客户端打开目标实例的主会话，点击顶部的节点或模型 →「设备」→「仅使用指定设备」，选中手机并保存。在新任务中尝试「请查看手机 Download 目录下的前 5 项，只列名称」。
4. **连接时即授权该服务器上启用此手机的会话访问共享文件，包括后台和锁屏时。** 列目录、读取、上传、新建、复制和移动文件不再弹窗。文件名、内容和附件可发送给服务器及模型。仅连接可信实例，谨慎使用全局启用。查询最新文件时，可使用 `files` 的 `action=list, newest_files=true, limit=1`，按修改时间排序，不包含子目录。按时间排序最多可查看前 10,000 个文件；若末页返回 `truncated: true`，可去掉 `newest_files` 按原目录顺序分页查看全部文件。
5. 随时在通知或「本机 Worker 设置」中撤销文件共享或断开。撤销后即使网络自动重连也不会恢复共享，需主动断开并重新连接。忘记设备只清除手机保存的凭据，服务器端撤销设备和系统文件权限需分别操作。

从 0.2.6 升级不需要重新启用工具。若从 0.2.5 升级，沿用原设备凭据。由于文件工具声明有变化，重新连接后，请在「设置 → 通用 → 远程设备」展开手机，核对并勾选需要的 `files`、`read`、`transfer`，点击「保存设备」。

Android 11 及以上使用系统的「所有文件访问权限」，Android 10 使用共享存储读写权限。范围为主共享存储，不含其他应用私有数据、`Android` 目录、隐藏路径和符号链接；不提供删除、覆盖或命令执行。文本上限 64 KiB，上传单个文件上限 1 MiB。隔离画布预览和系统分享另行确认，文件授权不能代替这些操作的确认。

Worker 由用户手动启动，使用带通知的前台服务。连接成功且应用在前台时默认保持屏幕常亮，可在本机 Worker 设置中关闭。手动锁屏、切换应用不再中止文件操作；后台网络、省电策略和系统前台服务时限仍可能影响运行。已注册设备会在网络中断后尝试重连。手动断开、重启手机或系统停止服务后不会自动启动。

## 后台连接

**使用手机工具时，建议将 Clonoth 留在前台，并开启屏幕常亮。** 切换应用或锁屏不会撤销文件共享权限，但可能导致连接中断。部分手机即使已允许后台活动并忽略电池优化，仍会断线。若移动或写入文件时断线，返回前台后请先核对文件是否已存在，再决定是否重试。

Worker 和聊天分别维护连接。Worker 每 12 秒发送心跳，进入后台时补发一次。返回前台或默认网络恢复时优先检查现有连接；若正在等待重试，立即尝试连接。文件共享开启时，切到后台和在后台执行文件操作会短时保持 CPU 唤醒，每次最多 2 分钟，不会点亮屏幕。返回前台、撤销或断开服务时释放。系统休眠和厂商后台限制仍可能使连接中断。未确认完成的移动或写入不会自动重放。

在「本机 Worker 设置 → 后台运行与连接记录」查看最近 8 条本地记录及电池设置。记录不含文件、服务器地址或密钥。华为设备若切到后台就断线，可检查「应用启动管理」是否允许 Clonoth 后台活动。放宽电池限制可能增加耗电。

## 图片预览

点击聊天图片或待发送的图片即可预览。点击图片放大或还原，放大后可滑动查看。选择「复制」后，可在支持图片粘贴的应用中粘贴。选择「保存原图」可保存至系统下载目录。按系统返回键可关闭预览。外部网站可能限制图片的复制和保存。

## 服务器管理

首次启动时可填写地址和可选名称，点击「连接」或「仅保存」。点击聊天侧栏左下角的服务器名称，展开列表后直接点选目标服务器即可切换。选择「管理服务器…」可添加、改名和移除服务器。登录页和「设置 → 通用」也可管理列表。切换前若有未发送的草稿或附件，客户端会请求确认。移除只会清除该服务器在本机的记录和登录凭据。

以下来源白名单设置仅适用于 HTTPS 直连。

0.1.2 与 Windows 共用 `http://tauri.localhost` 作为内置页面来源。远程连接仍使用 HTTPS 和 WSS。从 0.1.0 或 0.1.1 覆盖升级后，需要重新填写服务器地址和设置通知偏好。输入原来的服务器地址后，应用会尝试恢复原生加密存储中仍有效的凭据。

0.1.1 调整了 Android 自适应图标的前景大小，圆形和圆角方形图标都能保留完整标志。可以覆盖安装 0.1.0。

本版面向 Android 10 及以上的 ARM64 手机。应用内置独立版 Web 前端，只通过 HTTPS 和 WSS 连接远端 Supervisor。请保持 Android System WebView 为最新版本。手机不运行 Python 服务，关闭应用不会停止服务器上的任务。

## 连接服务器

如果服务器已经允许 Windows 客户端的 `http://tauri.localhost` 来源，Android 0.1.2 可以直接连接。首次配置时，将该来源追加到服务器 `data/config.yaml` 中的 `web.allowed_origins`，保留其他设置，然后重启对应的 Supervisor。

```yaml
web:
  allowed_origins:
    - http://tauri.localhost
```

如果设置了 `CLONOTH_WEB_ALLOWED_ORIGINS`，请在该环境变量的逗号分隔列表中添加 Android 来源。它会覆盖 YAML 配置。反向代理需要转发 `/v1/` 和 `/v1/ws`，服务器证书需受设备信任。来源限制不能代替登录认证。

首次打开时填写自己的服务器地址，例如 `https://ai.example.com`，不要附加 `/web` 或 `/v1`。应用先检查服务状态，再显示登录页。点击侧栏底部的服务器名称，选择另一台服务器即可在当前窗口切换。点击「管理服务器…」会打开弹窗，关闭后返回聊天。切换会重新加载应用，请先处理草稿和附件。

## 凭据、附件和通知

- 应用记住上次连接的地址。每个服务器的登录凭据用 Android Keystore 密钥和 AES-GCM 加密，退出登录会删除对应凭据。
- 选择附件时使用系统文件选择器。下载会使用服务器签发的一次性凭证，将完成的文件保存到系统下载目录。下载期间请保持应用运行。
- 在“设置 → 通用 → 系统通知”中开启提醒。Android 13 及以上首次开启时会请求系统许可。提醒不包含会话标题或正文。点按通知回到应用。
- 应用退到后台，连接仍在且系统允许执行时才能提醒。系统暂停或回收应用后无法保证送达。回到前台会复用健康的聊天连接。连接断开或长时间无响应时才重连并同步会话、未读状态和待审批事项。本版未接入推送服务。可选的 Worker 前台服务只维护设备连接，不负责聊天通知。

## GitHub Actions 打包和签名

在 Actions → Client packages → Run workflow 选择 `android` 或 `all`。默认构建未签名的 ARM64 APK，适合验证编译。需要可安装的 APK 时，选择 `main` 并勾选 `sign_android`，从运行页面下载 `Clonoth-Android-arm64`。手动构建只生成工作流附件。

维护者首次启用签名时，在仓库 Settings → Environments 新建 `android-signing`。建议设置 Required reviewers，限制部署来源为分支 `main` 和标签 `android-v*`，并通过仓库规则限制发布标签的创建和修改。审批前请核对触发提交和工作流。

在该环境的 Environment secrets 中配置 `ANDROID_KEYSTORE_BASE64` 和 `ANDROID_KEYSTORE_PASSWORD`。前者保存原 PKCS#12 签名文件的单行 Base64，后者保存相应密码。Base64 只是编码，两项都应保密。保留离线备份。已登录 GitHub CLI 的维护者可在持有原签名文件的机器上，从仓库根目录执行以下命令。运行前核对目标仓库和环境，命令会更新同名 Secret。

```bash
set -eo pipefail
base64 -w 0 adapters/mobile/.signing/preview.p12 | gh secret set ANDROID_KEYSTORE_BASE64 --repo HCPTangHY/Clonoth --env android-signing
gh secret set ANDROID_KEYSTORE_PASSWORD --repo HCPTangHY/Clonoth --env android-signing < adapters/mobile/.signing/preview.pass
```

签名任务独立运行，只下载本次构建的 APK，核对现有预览版证书的 SHA-256 指纹。普通提交和拉取请求不会进入签名任务。

发布新版本时，同步更新 `tauri.conf.json`、`Cargo.toml` 和 `Cargo.lock` 中的版本号，并递增 `versionCode`。推送与版本号一致的标签（如 `android-v0.1.3`）会触发构建。签名成功后，工作流将 APK 及其 SHA-256 校验文件上传到 GitHub Releases。

## 从源码构建

构建环境为 Linux、Python 3 和 Pillow 9.1 及以上版本、Node.js 22、JDK 21、Rust stable、Android SDK 36、Build Tools 36.0.0、NDK r27d 和 Tauri CLI 2.12.4。设置好 `JAVA_HOME`、`ANDROID_HOME` 和 `NDK_HOME`，确保 `tauri` 在 `PATH` 中。从仓库根目录执行以下命令。

```sh
rustup target add aarch64-linux-android
cd adapters/web/frontend
npm ci
npm run build:standalone
cd ../../mobile
sh prepare-android.sh
tauri android build --ci --apk --target aarch64
```

`gen/android` 是生成目录。准备脚本会将共享的 v3 加密中继代码单独打包到 APK 的 `worker-relay.js`，不复用聊天 WebView。可在 `gen/android` 下运行 `./gradlew :app:testUniversalDebugUnitTest --tests app.clonoth.mobile.FileConsentTest -x rustBuildUniversalDebug` 检查授权范围、撤权与后台工具范围。修改 `android/` 下的源码后重新执行准备脚本。修改前端后先重建 `dist-standalone`。在 `gen/android/app/build/outputs/apk/` 下找到未签名的 release 包，用自己的 `apksigner` 签名并执行 `apksigner verify --verbose`。同一应用的覆盖安装需要沿用原签名，请妥善备份签名密钥，不要将它放入版本管理。

在 `adapters/web/frontend` 完成两种前端构建后，用已安装的 `playwright-core` 和 Chromium 执行 `node --test test/android.cjs test/standalone.cjs test/timeline.cjs`。其中 `android.cjs` 使用模拟的原生接口和服务器，不能替代 Android 设备测试。
