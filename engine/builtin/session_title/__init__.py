"""Web session naming policy. The title itself belongs to the session, not the plugin."""
from pathlib import Path

PLUGIN_META = {
    'handler_class': 'SessionTitlePlugin', 'hook_points': [], 'wants_context': True,
    'description': 'Web 主会话首条消息命名、模型命名与手动重新生成', 'author': 'core',
    'nodes': [{'file': 'nodes/system.session_title.yaml'}],
    'web': {'panels': [{'id': 'session_title', 'slot': 'settings', 'order': 89,
                        'title': '会话标题', 'entry': '/v1/plugins/session_title/web/settings.html'}]},
}


class SessionTitlePlugin:
    name = 'session_title'

    def __init__(self, ctx=None):
        self.service = None
        if ctx is None:
            return
        runtime = ctx.contributions.get('execution')
        routes = ctx.contributions.get('routes')
        if runtime is None or routes is None:
            return  # The engine only needs the node declaration.

        from fastapi import APIRouter, Depends
        from engine.faces.routes import static_router
        from supervisor.admin_api import require_admin_token
        from .service import TitleService

        self.service = TitleService(runtime)
        try:
            api = APIRouter(dependencies=[Depends(require_admin_token)])
            api.add_api_route('/settings', self.service.settings, methods=['GET'])
            api.add_api_route('/settings', self.service.configure, methods=['PUT'])
            api.add_api_route('/regenerate', self.service.regenerate, methods=['POST'])
            routes.register(api, description='会话标题设置与重新生成')
            panel = APIRouter()
            panel.include_router(static_router(Path(__file__).parent / 'web'), prefix='/web')
            routes.register(panel, description='会话标题设置面板')
        except Exception:
            self.service.close()
            raise

    def teardown(self):
        if self.service is not None:
            self.service.close()
