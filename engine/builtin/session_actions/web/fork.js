export default function mount({ registerAction, api }) {
  const request = (target, signal, version) => api.request(`/sessions/${encodeURIComponent(target.sessionId)}/history/fork`, {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...target.anchor, version }),
  });
  registerAction({
    label: '从这里分叉', confirmLabel: '创建分叉',
    description: '复制到这条消息为止的现有记录和可用附件，在同一工作区打开新对话。原对话不变，不会重发消息或复制授权。',
    async preview(target, signal) {
      const { version, keep } = await request(target, signal);
      if (!version) throw new Error('无法确认分叉位置。');
      return { version, text: `将复制 ${keep} 条历史记录（含工具记录）。` };
    },
    async run({ target, signal, preview }) {
      const row = await request(target, signal, preview.version);
      return {
        openSession: row,
        message: row.missing ? `已创建分叉，${row.missing} 个附件不可用。` : '已创建分叉。',
      };
    },
  });
}
