# 计算机操作（Computer Use）

此插件提供设备列表、会话授权、截图设置和同一套 12 个工具。Windows 桌面端内置本机进程。服务器端可以连接独立运行的 Worker。插件管理页负责启停插件，设备列表根据连接生成。

## Windows 桌面端

1. 打开「设置 → 计算机操作」，启动本机进程。也可在输入区的「电脑」中启动。启动时只登记显示器信息。
2. 在已有主会话打开「电脑」，选择设备和权限。仅观察可截图和等待。允许控制还可操作鼠标、键盘和剪贴板。
3. 在目标电脑的「Clonoth · 计算机操作授权」窗口核对设备、会话和来源，点击「允许本会话」。可按 `Alt+Tab` 或通过任务栏查找该窗口。30 秒内未确认会自动拒绝。如果提示 `Ctrl+Alt+F11` 已被占用，请先释放该快捷键，再重新申请。
4. 在该会话发送任务。请使用支持图片的模型。「编程助手」和「执行节点」可以直接使用工具，默认入口可以委派给「执行节点」。工具仍受节点和现有审批策略限制。任务运行中首次授权后，下一次模型请求就能看到工具，也可以追加指令。撤销后重新授权时，请重新发送任务，以免旧任务继续操作新设备。
5. 授权后，右上角的状态栏显示「观察中」或「控制中」。按住左侧的点阵可拖动状态栏。点击会话顶部「撤销」结束本次授权。Windows 按 **Ctrl+Alt+F11** 或点击「立即停止」会退出设备进程。其他系统的独立 Worker 需要前台交互终端，按提示输入一次性确认码，授权后按回车停止。

同一实例一次只允许一个会话使用一台设备。撤销、会话取消或删除、掉线、插件卸载及重启都会使授权失效。重新连接后再次授权。保留的设置位于 `data/computer_use.yaml`，包括显示器、图片类型、宽度、JPEG 质量、光标标记、操作后截图和延时。切换显示器或修改设置前先撤销本机授权。主屏编号为 0，其他编号对应当前设备的显示器列表。

## 独立 Worker

在受控电脑上解压独立 Worker 包，或使用仓库根目录。建议使用 Python 3.13 和独立虚拟环境。独立包只包含 Worker、通用 SDK、依赖清单和文档。首次安装依赖需要访问软件源。

```sh
python -m pip install -r plugins/computer_use/requirements.txt
```

为每台电脑生成独立的随机令牌。在可信终端执行以下命令，第一行留在设备上，第二行是写入服务器的 SHA-256 摘要。

```sh
python -c "import hashlib,secrets; t=secrets.token_urlsafe(32); print(t); print(hashlib.sha256(t.encode()).hexdigest())"
```

将该设备加入服务器的 `data/remote_workers.yaml`，保留原有配置。`computer` 使用插件内的工具定义，无需复制工具清单。原有 `allowed_tools` 限制仍然生效。

```yaml
workers:
  office:
    enabled: true
    namespaces: [computer]
    token_sha256: '替换为第二行的摘要'
    max_concurrency: 1
```

在受控电脑的 `remote_worker_sdk/.env` 写入以下内容。请限制文件读取权限，避免使用管理员令牌。系统环境变量优先。远程连接需要 HTTPS 或 WSS，反向代理需支持 `/v1/ws/worker`。回环地址允许 HTTP。

```dotenv
CLONOTH_SUPERVISOR_URL=https://clonoth.example.org
CLONOTH_WORKER_ID=office
CLONOTH_WORKER_NAME=办公室电脑
CLONOTH_WORKER_TOKEN=替换为第一行的随机令牌
```

```sh
python -m plugins.computer_use.worker
```

Windows 需要可交互的用户桌面。其他平台需要截屏与辅助功能权限、可用的剪贴板和图形会话。Linux 的 PyAutoGUI 需要 X11 和 Tk。连接成功后从服务器的「电脑」入口选择设备，授权仍由目标电脑上的用户确认。远端默认使用主屏。变更令牌后请断开现有连接再重新连接。

只需独立 Worker 包时，在仓库根目录运行 `python adapters/desktop/package_windows.py --worker-only`。文件会写入 `adapters/desktop/dist/Clonoth-Computer-Use-Worker.zip`。

## 数据和权限

- 截图随工具结果保存在 Supervisor 的 `data/attachments/remote/`，可进入会话历史并发送给模型。撤销权限不会删除已有记录。请先关闭敏感窗口。
- 图片按所选显示器缩放，工具坐标使用 0 至 1000 的相对值。键盘输入作用于当前焦点。显示器选择不限制桌面访问范围。粘贴会短暂使用系统剪贴板，按纯文本尝试恢复。富文本格式和强制退出时的恢复无法保证。
- 本机 Worker 的随机令牌通过专用管道传递。授权只在内存中保存。旧版 Worker 需升级后才能办理设备确认。自动化操作前请确认正在查看可信的会话和桌面。
