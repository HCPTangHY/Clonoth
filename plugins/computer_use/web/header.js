// Slot scripts are loaded from independent blob URLs. Keep them self-contained.
const changed = 'clonoth:computer-use-changed';
export default {
  mount(ctx) {
    this.ctx = ctx;
    this.style = document.createElement('style');
    this.style.textContent = `
      .cu-header { display:inline-flex; align-items:center; gap:8px; min-height:28px; padding:4px 8px; border:0; border-radius:0; font:12px/20px 'Geist Mono',ui-monospace,monospace; white-space:nowrap; color:var(--duties-secondary); background:transparent; }
      .cu-header[hidden] { display:none; }
      .cu-header::before { content:''; width:6px; height:6px; flex:none; background:var(--duties-tertiary); }
      button.cu-header { cursor:pointer; color:var(--duties-text); transition:background-color 150ms,color 150ms; }
      button.cu-header::before { background:var(--duties-accent); }
      button.cu-header:hover { background:var(--duties-panel); }
      button.cu-header:disabled { cursor:wait; opacity:.5; }
      button.cu-header:focus-visible { outline:2px solid var(--duties-text); outline-offset:2px; }
      @media(max-width:767px) { span.cu-header { display:none; } }
      @media(prefers-reduced-motion:reduce) { button.cu-header { transition:none; } }
    `;
    this.idle = document.createElement('span');
    this.end = document.createElement('button');
    this.end.type = 'button';
    this.end.onclick = () => this.request(true);
    for (const el of [this.idle, this.end]) {
      el.className = 'cu-header';
      el.hidden = true;
    }
    ctx.el.append(this.style, this.idle, this.end);
    this.refresh = () => { if (!document.hidden && !this.controller) void this.request(); };
    this.invalidate = () => { if (!this.revoking) void this.request(); };
    window.addEventListener(changed, this.invalidate);
    document.addEventListener('visibilitychange', this.refresh);
    this.timer = setInterval(this.refresh, 5000);
    this.refresh();
  },
  update(ctx) {
    this.ctx = ctx;
    this.render();
  },
  render() {
    const data = this.data;
    const grant = data?.grant;
    this.idle.hidden = Boolean(grant) || !(this.error || data?.error || data?.running || data?.devices?.length);
    this.idle.textContent = this.error || data?.error ? '电脑 · 状态异常' : `电脑 · ${data?.devices?.length || 0} 台在线`;
    this.idle.title = this.error || data?.error || '在输入框上方选择「电脑」管理授权';
    this.end.hidden = !grant;
    if (!grant) return;
    const owner = grant.session_id === this.ctx.data?.sessionId ? '' : '其他会话';
    const mode = grant.mode === 'control' ? '控制中' : '观察中';
    this.end.textContent = this.revoking ? '撤销中…' : this.error ? '状态异常 · 撤销' : `${owner}${mode} · 撤销`;
    this.end.title = [this.error, `撤销会话 ${grant.session_id} 对 ${grant.worker_id} 的授权`, '紧急停止 Ctrl+Alt+F11'].filter(Boolean).join('\n');
    this.end.disabled = this.revoking;
  },
  async request(revoke = false) {
    if (this.revoking) return;
    this.controller?.abort();
    const controller = this.controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    controller.signal.addEventListener('abort', () => clearTimeout(timeout), { once: true });
    const init = { signal: controller.signal, cache: 'no-store' };
    if (revoke) {
      this.revoking = true;
      this.render();
      Object.assign(init, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    }
    try {
      const data = await this.ctx.api.request('/plugins/computer_use/' + (revoke ? 'revoke' : 'status'), init);
      if (this.controller !== controller) return;
      if (!Array.isArray(data?.devices)) throw new Error('无法核对授权状态');
      this.data = data;
      this.error = '';
      if (revoke) window.dispatchEvent(new Event(changed));
    } catch (error) {
      if (this.controller === controller) this.error = error.message;
    } finally {
      clearTimeout(timeout);
      if (this.controller === controller) {
        this.controller = null;
        this.revoking = false;
        this.render();
      }
    }
  },
  destroy() {
    clearInterval(this.timer);
    document.removeEventListener('visibilitychange', this.refresh);
    window.removeEventListener(changed, this.invalidate);
    this.controller?.abort();
    this.controller = null;
    this.idle.remove();
    this.end.remove();
    this.style.remove();
  },
};
