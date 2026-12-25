// Preserve tool evidence. A snapshot points to the live team; it is not a live status badge.
export default {
  mount(ctx) { this.update(ctx); },
  update({ el, data, api }) {
    if (this.result === data.result && this.args === data.argumentsText && this.error === data.error && this.ready) return;
    this.ready = true;
    this.result = data.result;
    this.args = data.argumentsText;
    this.error = data.error;
    const body = document.createDocumentFragment();
    let result;
    try { result = JSON.parse(data.result); } catch { /* In flight or plain-text tool error. */ }
    const teams = Array.isArray(result?.tables) ? result.tables : [result];
    for (const t of teams) {
      if (typeof t?.id !== 'string' || !t.id.startsWith('table_')) continue;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'table-link';
      button.textContent = `${t.name || t.id} · 查看团队 →`;
      button.onclick = () => api.call('openPanel', 'plugin:agent_table:team', { table_id: t.id });
      body.append(button);
    }
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = '调用参数与返回结果';
    const raw = document.createElement('pre');
    raw.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;max-height:40vh;overflow:auto';
    raw.textContent = [data.argumentsText || JSON.stringify(data.arguments), data.error || data.result].filter(Boolean).join('\n');
    details.open = !body.childElementCount || !!data.error;
    details.append(summary, raw);
    body.append(details);
    el.replaceChildren(body);
  },
};
