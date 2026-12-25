export default function mount({ registerAction }) {
  registerAction({
    label: '导出会话',
    description: '会话包可能包含私密消息、工具参数和附件。文件未加密，请妥善保管。',
    options: { attachments: '包含附件', children: '包含子会话' },
    confirmLabel: '确认导出',
    async run({ target, values, download }) {
      const id = target.sessionId;
      const name = `session-${id.slice(0, 12).replace(/[^\w-]/g, '_')}.clonoth`;
      const path = `/sessions/${encodeURIComponent(id)}/export?${new URLSearchParams(values)}`;
      try {
        await download(path, name, 'application/zip', '/plugins/session_transfer/download');
      } catch (error) {
        if (/^(404|405)( Not Found| Method Not Allowed)?$/i.test(error.message)) {
          throw new Error('当前服务器不支持会话迁移，请更新后端或启用会话迁移插件。');
        }
        throw error;
      }
    },
  });
}
