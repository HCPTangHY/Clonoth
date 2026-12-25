// The host owns the existing conversation rows, selection and menu actions.
export default {
  mount({ el, data, api }) {
    this.dispose = data.registerGrouping(el, {
      label: '按工作区分组',
      createLabel: '在此工作区新建对话',
      groupBy: row => row.workspaceName,
      async create(name, source, signal) {
        // The server checks the current binding. Never open an unbound fallback session.
        const entry = await api.call('getNewConversationNode');
        if (!entry) throw new Error('请先在「设置 → 客户端」选择新对话的入口节点。');
        const row = await api.request(`/sessions/${encodeURIComponent(source.sessionId)}/new-in-workspace?entry_node_id=${encodeURIComponent(entry)}`, {
          method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ workspace_name: name }),
        });
        if (row?.workspace_name !== name || row.session_id === source.sessionId) {
          throw new Error('工作区已变更，请刷新会话列表后重试。');
        }
        return { title: '新对话', ...row };
      },
    });
  },
  destroy() { this.dispose?.(); },
};
