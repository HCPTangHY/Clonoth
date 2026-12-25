// Reuse the index from child_session_groups. The history entry never polls.
export default {
  mount(ctx) {
    this.button = document.createElement('button');
    this.button.type = 'button';
    this.button.className = 'table-history';
    this.button.textContent = '团队';
    this.button.onclick = () => ctx.api.call('openPanel', 'plugin:agent_table:team');
    ctx.el.append(this.button);
    this.update(ctx);
  },
  update({data}) {
    const count = data.childGroupIds?.filter(id => id.startsWith('table_')).length || 0;
    this.button.hidden = !count || data.isChildSession;
    this.button.title = `查看团队与历史记录（${count}）`;
  },
  destroy() { this.button.remove(); },
};
