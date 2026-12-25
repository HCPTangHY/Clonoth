export default function mount({ registerAction, api }) {
  const request = (target, signal, version) => api.request(`/sessions/${encodeURIComponent(target.sessionId)}/history/truncate`, {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...target.anchor, version }),
  });
  registerAction({
    label: '截断对话', confirmLabel: '确认删除', danger: true,
    description: '只删除当前对话中的记录，不撤销文件修改、工具操作或外部消息。此操作不可撤销。',
    async preview(target, signal) {
      const { version, remove } = await request(target, signal);
      if (!version || !(remove > 0)) throw new Error('无法确认删除范围。');
      const scope = target.anchor.role === 'user' ? '删除这条提问及之后的内容' : '保留这条回复，删除之后的内容';
      return { version, text: `${scope}，共删除 ${remove} 条历史记录（含工具记录）。` };
    },
    async run({ target, signal, preview }) {
      const { removed } = await request(target, signal, preview.version);
      return { refresh: true, message: `已删除 ${removed} 条历史记录。` };
    },
  });
}
