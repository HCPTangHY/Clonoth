"""Computer Use plugin. Only the Supervisor registers routes and device policy."""

PLUGIN_META = {
    "name": "computer_use",
    "version": "0.1.4",
    "description": "计算机操作。连接本机或远程设备，按会话授权观察或控制。",
    "author": "clonoth",
    "processes": ["supervisor"],
    "web": {
        "panels": [{"id": "computer_use", "slot": "settings", "order": 95,
                    "title": "计算机操作", "icon": "computer",
                    "entry": "/v1/plugins/computer_use/web/settings.html"}],
        "slots": [
            {"slot_id": "computer_use.status", "slot": "header_actions", "priority": 65,
             "mode": "append", "script": {"file": "web/header.js"}},
            {"slot_id": "computer_use.authorize", "slot": "input_controls", "priority": 65,
             "mode": "append", "script": {"file": "web/composer.js"}},
        ],
    },
}


def register(ctx):
    routes = ctx.contributions.get("routes")
    broker = ctx.contributions.get("remote_workers")
    if routes is None or broker is None:
        return
    from .manager import ComputerUse
    from .api import mount

    service = ComputerUse(broker, ctx.contributions.get("execution"), ctx.contributions.get("desktop"))
    ctx.hooks.add_plugin_disposer("computer_use", service.close)
    mount(routes, service)
