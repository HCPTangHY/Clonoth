// One lightweight index for the current chat, not a poller per sidebar row.
const phase = { discussion: '讨论', work: '工作', review: '复核' };
const state = { running: '执行中', waiting: '等待中', paused: '已暂停', blocked: '未完成', completed: '已完成', cancelled: '已取消' };
const active = t => t.status === 'active' || t.status === 'paused';
const stage = t => `${t.status === 'paused' ? '已暂停' : phase[t.phase]} · 第 ${t.round} 轮`;
const counter = t => t.total ? `${t.done}/${t.total}` : `${t.members.length} 名成员`;
const detail = t => `${stage(t)} · ${t.total ? '待办 ' : ''}${counter(t)}`;

export default {
  mount(ctx) {
    this.index = new Map();
    this.refresh = () => {
      if (this.sid && !document.hidden) void this.load();
    };
    document.addEventListener('visibilitychange', this.refresh);
    ctx.events.on('tool_call_end', payload => {
      if (['spawn_table', 'manage_table'].includes(payload?.tool_name || payload?.name)) this.refresh();
    });
    this.update(ctx);
  },
  update(ctx) {
    this.ctx = ctx;
    const sid = ctx.data.isChildSession ? '' : ctx.data.sessionId;
    if (sid === this.sid) return;
    this.stop();
    this.sid = sid;
    this.rendered = null;
    ctx.el.replaceChildren();
    if (sid) this.refresh();
  },
  stop() {
    clearTimeout(this.timer);
    this.request?.abort();
    this.request = null;
    this.pending = false;
  },
  async load() {
    if (this.request) { this.pending = true; return; }
    clearTimeout(this.timer);
    const sid = this.sid;
    const request = this.request = new AbortController();
    const timeout = setTimeout(() => request.abort(), 12000);
    let delay = 15000;
    try {
      const data = await this.ctx.api.request('/plugins/agent_table/tables?session_id=' + encodeURIComponent(sid), { signal: request.signal });
      if (this.request !== request || !Array.isArray(data?.tables)) return;
      const tables = data.tables;
      const previous = this.index.get(sid);
      if (!previous || JSON.stringify(previous) !== JSON.stringify(tables)) {
        this.index.set(sid, tables);
        const sources = Array.from(this.index, ([sessionId, rows]) => ({sessionId, groups: rows.map(t => ({
          id: t.id, label: t.name, parentMemberId: t.parent_member_id || undefined,
          detail: stage(t), counter: counter(t), active: active(t),
          open: () => this.open(t.id), members: t.members.map(m => ({
            sessionId: m.session_id, label: m.name, status: m.status, detail: state[m.status] || m.status,
          })),
        }))}));
        this.release = this.ctx.data.publishGroups(this.ctx.el, sources);
      }
      const current = this.index.get(sid);
      if (current !== this.rendered) this.render(current);
      delay = tables.some(active) ? 4000 : 30000;
    } catch {
      // Retain the last confirmed groups across a brief disconnect. Before
      // the first successful read the normal session tree is the fallback.
    } finally {
      clearTimeout(timeout);
      if (this.request === request) {
        this.request = null;
        this.timer = setTimeout(this.refresh, this.pending ? 0 : delay);
        this.pending = false;
      }
    }
  },
  open(id) {
    return this.ctx.api.call('openPanel', 'plugin:agent_table:team', {table_id: id});
  },
  render(tables) {
    this.rendered = tables;
    const list = document.createDocumentFragment();
    const live = tables.filter(active);
    for (const t of live) {
      if (t.parent_id && t.root_id) continue;
      const count = live.filter(child => child.parent_id && child.root_id === t.id).length;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'table-progress';
      button.title = t.members.map(m => `${m.name} · ${state[m.status] || m.status}`).join('\n');
      const name = document.createElement('strong');
      name.textContent = t.name;
      const status = document.createElement('span');
      status.textContent = detail(t) + (count ? ` · 子团队 ${count}` : '');
      button.append(name, status);
      button.onclick = () => this.open(t.id);
      list.append(button);
    }
    this.ctx.el.replaceChildren(list);
  },
  destroy() {
    this.stop();
    this.release?.();
    document.removeEventListener('visibilitychange', this.refresh);
    this.ctx.el.replaceChildren();
  },
};
