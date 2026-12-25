export default function mount({ registerAction, api }) {
  registerAction({
    label: '导入会话',
    description: '仅导入可信来源的会话包。导入后将打开新的 Web 会话，不会自动执行任务，也不继承原会话权限。',
    fileExtension: '.clonoth',
    confirmLabel: '确认导入',
    async run({ file, signal }) {
      const entry = await api.call('getNewConversationNode');
      if (!entry) throw new Error('请先在「设置 → 客户端」选择新对话的入口节点。');
      const result = await api.request(`/sessions/import?entry_node_id=${encodeURIComponent(entry)}`, {
        method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file, signal,
      });
      if (!result?.session_id || result.channel !== 'web' || !result.conversation_key?.startsWith('web:')) {
        throw new Error('导入响应异常，请刷新会话列表确认结果。');
      }
      return {
        openSession: result,
        message: `已导入 ${result.messages} 条消息、${result.attachments} 个附件、${result.children} 个子会话。`
          + (result.missing ? `有 ${result.missing} 个附件缺失。` : ''),
      };
    },
  });
}
