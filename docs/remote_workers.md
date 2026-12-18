# Remote Worker 设备管理

Worker 是主动连接 Supervisor 的独立工具包。它自己声明名称、命名空间、工具说明、参数格式、超时和并发能力。普通 Worker 无需在 Supervisor 上安装插件、预建记录或编辑 YAML。**设备在线不等于当前会话有权使用它。**

## 接入一台设备

1. 登录目标实例，进入「设置 → 通用 → 远程设备」，打开「允许新设备接入」，保留「按会话启用」作为新设备默认策略。
2. 点击「生成接入密钥」。它只在生成后显示一次。填写目标地址并复制连接配置。公网服务器使用可信的 `https://` 地址；个人电脑可先启用[远程访问](../relay/cloudflare/README.md)，直接复制完整的 `https://cln3-…invalid` 实例地址，电脑无需开放入站端口。不要把密钥放进 URL、聊天记录、截图或代码仓库。
3. 在运行 Worker 的机器上使用 Python 3.11 及以上版本。从源码目录执行 `python -m pip install ./remote_worker_sdk`。使用中继时改为 `python -m pip install './remote_worker_sdk[relay]'`。中继依赖只需安装一次。
4. 在 Worker 端按下面的例子运行。首次输入复制配置中的 `supervisor` 和 `token`。SDK 先验证目标实例，向其注册工具，得到并保存独立设备凭据。下次使用相同地址、Worker ID 和命名空间，接入密钥留空即可。
5. 点击主会话顶部的节点名或模型名，在「会话配置」中切换到「设备」，选择「仅使用指定设备」，勾选设备并保存。发送新消息，例如「请调用 remote_example_ping 确认设备在线」。首次验证后建议关闭新设备接入，不影响已经注册的 Worker。

```python
import asyncio
from getpass import getpass
from clonoth_remote_worker import RemoteWorker

address = input('Supervisor 地址：').strip()
worker = RemoteWorker(
    worker_id='desk-demo-01',
    worker_name='桌面测试机',
    namespace='example',
    token=getpass('首次使用请输入 Worker 接入密钥，已注册请留空：').strip(),
)

@worker.tool('ping', '检查设备是否在线')
async def ping(args):
    return {'ok': True, 'data': {'result': 'pong'}}

asyncio.run(worker.run(address))
```

## Android 内置 Worker

[手机端连接及授权步骤](../adapters/mobile/README.md#本机-worker)。手机通过普通设备注册协议声明 `android` 命名空间，无需安装插件。Android 0.2.6 起，手机在手动连接时授权目标实例。服务器上启用了该设备的会话可在后台和锁屏时使用已启用的文件工具。通知栏可撤销文件共享或断开；系统分享、画布执行仍需手机单独确认。旧版按会话限时授权。`session_consent: 1` 表示服务端下发已核实的主会话 ID、会话代次及授权标识，不接受任务自行指定的身份。

> 使用 Android 手机工具时，建议将 Clonoth 留在前台，并开启屏幕常亮。切换应用或锁屏不会撤销文件共享授权，但可能导致设备连接中断。

## 配置和权限

- **登录后管理**：通过 HTTPS 直连、反向代理或加密中继登录的客户端都可以生成或重置接入密钥、调整默认策略、设备并发和工具、禁用、断开或撤销设备。Worker 接入密钥和设备凭据不能用于登录或管理设备。实例远程访问的开关和中继地址仍需从本机设置。
- **全局启用**：使用继承策略的会话可以看到这些设备提供的工具。相同工具池的设备继续按负载和有状态任务的会话绑定调度。
- **按会话启用**：只有明确选中该设备的会话才能使用。自定义选择会替代全局列表，每个命名空间最多一台。允许保留离线设备，离线时不会切换到其他同类设备。「全部禁用」仅排除普通 Worker，Computer Use 仍按独立的会话授权处理。
- **工具变更**：首次注册会保存设备声明。后续新增或变更的工具会自动登记，但默认禁用。展开设备核对工具说明和参数后重新勾选。多个在线设备提供同名工具时，声明必须一致。模型侧工具名为 `remote_<命名空间>_<工具名>`，自动注册时总长度不超过 64 个字符。`computer`、`device` 及其下划线前缀留给受管插件。
- **权限校验**：会话选择不能绕过节点工具权限。Supervisor 会再次核对运行中的任务、会话、设备连接及授权范围。切换设备后请发起新任务，旧任务不会转交给新设备。撤权会请求取消已派发的工作，但不能回滚已经完成的操作。
- **断开与撤销**：断开后 SDK 会自动重连。禁用可恢复，撤销凭据不可恢复，原 ID 仍保留，需换新 ID 注册。若共享接入密钥泄露，应同时重置接入密钥并撤销可疑设备的独立凭据。接入密钥仅应交给可信的工具包；认证不代表工具代码安全。

## 存储、兼容性与部署

- Supervisor 将接入密钥和设备凭据的哈希、设备清单及工具定义保存到 `data/keys.remote-workers.json`，会话覆写保存到 `data/sessions.json`。不要分发这些文件。原 `data/remote_workers.yaml` 保留，旧设备仍使用原先的凭据及工具白名单，首次上线默认全局启用。旧版凭据的撤销仍由原配置管理。
- SDK 默认将独立凭据保存在 `~/.clonoth/workers/`。服务或容器应使用持久、私有的目录，必要时用 `credential_path` 指定文件。首次接入后删除输入配置中保留的接入密钥。缓存与实例地址、设备 ID 和命名空间绑定；直连与中继地址不共享缓存。缓存损坏、丢失或首次签发后保存失败时，请在本机核对并撤销旧设备，再用新 ID 注册。
- 需要同步更新 Supervisor、Engine、Web 前端和普通 Worker SDK。现有 v3 Cloudflare Durable Object 仍转发加密消息，不需要单独部署 Worker 专用中继。每个使用中继的 Worker 会占用现有的一个客户端名额，每个实例当前共 12 个名额。
- 本地集成测试：先按[中继说明](../relay/cloudflare/README.md)启动本地 workerd，再运行 `CLONOTH_TEST_RELAY=ws://127.0.0.1:8791 python -m pytest -q tests/test_remote_workers.py tests/test_remote_scope.py remote_worker_sdk/sdk_test.py`。不设置变量时只跳过需要真实中继进程的用例。在已安装前端依赖、`playwright-core` 和 Chromium 的测试环境中，另设 `CLONOTH_TEST_ANDROID_RELAY=1` 可用安卓中继脚本验证注册、凭据重连和跨分片消息。
