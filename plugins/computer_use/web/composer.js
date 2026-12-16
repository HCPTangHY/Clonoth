// All device and session strings go through textContent or Option, never markup.
const changed = 'clonoth:computer-use-changed';
const markup = `
<style>
.cu-open, .cu-access { --cu-mono:'Geist Mono',ui-monospace,monospace; --cu-edge:1px solid var(--duties-border,#ccc); border:var(--cu-edge); border-radius:0; }
.cu-open, .cu-access button { display:inline-flex; align-items:center; justify-content:center; gap:4px; cursor:pointer; transition:background-color 150ms,border-color 150ms,color 150ms; }
.cu-open { min-height:24px; padding:2px 8px; background:var(--duties-bg,#f1f0ee); color:var(--duties-secondary,#4a4a4a); font:12px/18px var(--cu-mono); }
.cu-open:hover, .cu-open:has(+ .cu-access[open]) { border-color:var(--duties-text,#252525); color:var(--duties-text,#252525); }
.cu-open:has(+ .cu-access[open]) { background:var(--duties-accent,#feaf2c); }
.cu-access, .cu-access * { box-sizing:border-box; }
.cu-access { margin:auto; padding:0; width:min(32rem,calc(100vw - 32px)); max-height:86dvh; overflow:auto; overflow-wrap:anywhere; white-space:normal; text-align:left; letter-spacing:normal; color:var(--duties-text,#252525); background:var(--duties-panel,#e8e7e5); font:14px/1.5 'Inter',system-ui,sans-serif; box-shadow:0 20px 25px -5px rgb(0 0 0 / .1),0 8px 10px -6px rgb(0 0 0 / .1); }
.cu-access::backdrop { background:rgb(0 0 0 / .4); }
.cu-access :is([hidden],p:empty) { display:none; }
.cu-access header, .cu-access footer, .cu-access .cu-actions { display:flex; align-items:center; flex-wrap:wrap; gap:8px; }
.cu-access header { padding:8px 12px; border-bottom:var(--cu-edge); justify-content:space-between; }
.cu-access h2 { font:600 14px/20px var(--cu-mono); letter-spacing:-.03em; margin:0; }
.cu-access button[data-act=close] { background:transparent; border:0; padding:4px; color:var(--duties-tertiary,#6e6e73); }
.cu-access button[data-act=close]:hover { background:var(--duties-muted,#dddcda); color:inherit; }
.cu-access .cu-content { display:grid; grid-template-columns:minmax(0,1fr); gap:12px; padding:16px; }
.cu-access p { margin:0; font-size:12px; line-height:20px; color:var(--duties-secondary,#4a4a4a); }
.cu-access label { display:grid; gap:4px; font-size:12px; font-weight:600; }
.cu-access select { font:14px/20px var(--cu-mono); padding:8px 12px; cursor:pointer; background:var(--duties-bg,#f1f0ee); color:inherit; border:var(--cu-edge); border-radius:0; width:100%; min-width:0; }
.cu-access [data-field=owner], .cu-access [role=alert] { padding-left:12px; border-left:4px solid var(--duties-accent,#feaf2c); color:inherit; }
.cu-access .cu-warning { padding-top:12px; border-top:var(--cu-edge); }
.cu-access kbd { font:600 12px/20px var(--cu-mono); white-space:nowrap; color:var(--duties-text,#252525); }
.cu-access footer { padding:0 16px 16px; justify-content:space-between; }
.cu-access footer button { height:40px; border:var(--cu-edge); border-radius:0; padding:0 12px; font:12px/16px var(--cu-mono); letter-spacing:.18em; background:transparent; color:inherit; }
.cu-access button:is([data-act=control],[data-act=revoke]) { background:var(--duties-text,#252525); border-color:var(--duties-text,#252525); color:var(--duties-bg,#f1f0ee); }
.cu-access footer button:enabled:hover { background:var(--duties-accent,#feaf2c); color:var(--duties-text,#252525); border-color:currentColor; }
.cu-access :disabled { opacity:.5; cursor:not-allowed; }
.cu-access :focus-visible, .cu-open:focus-visible { outline:2px solid var(--duties-text,#252525); outline-offset:1px; }
@media(prefers-reduced-motion:reduce) { .cu-open,.cu-access button { transition:none; } }
</style>
<button class="cu-open" type="button" aria-haspopup="dialog">
  <svg width="14" height="14" viewBox="0 -960 960 960" fill="currentColor" aria-hidden="true"><path d="M40-120v-60h880v60H40Zm100-120q-24 0-42-18t-18-42v-480q0-24 18-42t42-18h680q24 0 42 18t18 42v480q0 24-18 42t-42 18H140Zm0-60h680v-480H140v480Z"/></svg>电脑
</button>
<dialog class="cu-access" aria-label="电脑操作">
  <header>
    <h2>电脑操作</h2>
    <button type="button" data-act="close" aria-label="关闭电脑操作" autofocus>
      <svg width="18" height="18" viewBox="0 -960 960 960" fill="currentColor" aria-hidden="true"><path d="m249-207-42-42 231-231-231-231 42-42 231 231 231-231 42 42-231 231 231 231-42 42-231-231-231 231Z"/></svg>
    </button>
  </header>
  <div class="cu-content">
    <label hidden>目标电脑<select></select></label>
    <p data-field="hint"></p>
    <p data-field="owner" role="status"></p>
    <p class="cu-warning">截图会发送给模型。允许控制后，模型还可以操作鼠标、键盘和剪贴板。<br>Windows 紧急停止 <kbd>Ctrl+Alt+F11</kbd></p>
    <p data-field="message" role="status"></p>
    <p data-field="error" role="alert"></p>
  </div>
  <footer>
    <div class="cu-actions">
      <button type="button" data-act="status">刷新</button>
      <button type="button" data-act="start" hidden>启动本机</button>
      <button type="button" data-act="stop" hidden>停止本机</button>
    </div>
    <div class="cu-actions">
      <button type="button" data-act="observe" hidden>仅观察</button>
      <button type="button" data-act="control" hidden>允许控制</button>
      <button type="button" data-act="revoke" hidden>撤销授权</button>
    </div>
  </footer>
</dialog>`;

export default {
  mount(ctx) {
    const template = document.createElement('template');
    template.innerHTML = markup;
    this.nodes = [...template.content.children];
    const [, open, dialog] = this.nodes;
    this.dialog = dialog;
    this.select = dialog.querySelector('select');
    this.controls = Object.fromEntries([...dialog.querySelectorAll('button')].map(button => [button.dataset.act, button]));
    this.fields = Object.fromEntries([...dialog.querySelectorAll('[data-field]')].map(el => [el.dataset.field, el]));
    ctx.el.append(...this.nodes);
    this.update(ctx);
    this.refresh = () => { if (dialog.open && !document.hidden && !this.active) void this.request('status'); };
    this.invalidate = () => { if (dialog.open && !this.action) void this.request('status'); };
    open.onclick = () => {
      clearInterval(this.timer);
      dialog.showModal();
      this.stale = true;
      this.render();
      this.refresh();
      this.timer = setInterval(this.refresh, 5000);
    };
    this.select.onchange = () => this.render();
    dialog.onclose = () => {
      if (dialog.open) return;
      clearInterval(this.timer);
      if (!this.action) this.cancel();
    };
    this.controls.close.onclick = () => dialog.close();
    for (const button of dialog.querySelectorAll('footer button')) {
      button.onclick = () => {
        this.manualRefresh = button.dataset.act === 'status';
        return this.request(button.dataset.act);
      };
    }
    document.addEventListener('visibilitychange', this.refresh);
    window.addEventListener(changed, this.invalidate);
  },
  update(ctx) {
    this.ctx = ctx;
    const { sessionId, isChildSession, isTemporaryView } = ctx.data || {};
    const child = Boolean(isChildSession || isTemporaryView);
    const sid = sessionId && sessionId !== 'no-session' ? sessionId : '';
    if (this.sid === sid && this.child === child) return;
    this.sid = sid;
    this.child = child;
    // Never carry a device choice or an open permission prompt to a different chat.
    if (this.dialog.open) this.dialog.close();
    this.select.replaceChildren();
    this.fields.message.textContent = '';
    this.render();
  },
  render() {
    const { fields, controls, select, data, action } = this;
    const { devices = [], desktop, running, grant } = data || {};
    const canAsk = !this.child && Boolean(this.sid) && !grant && devices.length > 0;
    const busy = Boolean(action);
    fields.hint.textContent = this.child ? '子会话无法申请权限，请返回主会话。'
      : !this.sid ? '请先开始一次聊天，再为该会话申请权限。'
      : !data ? '正在读取设备…' : grant ? '' : !devices.length ? '暂无在线设备。'
      : '仅限当前会话。发出请求后，请在目标电脑上确认。';
    const owner = grant?.session_id === this.sid ? '当前会话' : `其他会话 ${grant?.session_id}`;
    fields.owner.textContent = grant ? `${owner} · ${grant.worker_id} · ${grant.mode === 'control' ? '允许控制' : '仅观察'}` : '';
    select.parentElement.hidden = !canAsk;
    select.disabled = busy || this.stale;
    controls.observe.hidden = controls.control.hidden = !canAsk;
    controls.observe.disabled = controls.control.disabled = !canAsk || busy || this.stale || !devices.some(d => d.id === select.value);
    controls.revoke.hidden = !grant && action !== 'grant';
    controls.revoke.disabled = controls.stop.disabled = action === 'stop' || action === 'revoke';
    controls.start.hidden = !desktop || running;
    controls.start.disabled = busy || this.stale;
    controls.stop.hidden = !desktop || !running;
    controls.status.disabled = busy;
  },
  async request(path) {
    if (!this.dialog.open || this.controls[path].disabled || this.controls[path].hidden) return;
    const mode = path === 'observe' || path === 'control' ? path : null;
    if (mode) path = 'grant';
    const write = path !== 'status';
    const body = mode ? { session_id: this.sid, worker_id: this.select.value, mode } : {};
    this.cancel();
    const controller = this.active = new AbortController();
    const timeout = setTimeout(() => controller.abort(), mode ? 60000 : write ? 30000 : 8000);
    controller.signal.addEventListener('abort', () => clearTimeout(timeout), { once: true });
    const init = { signal: controller.signal, cache: 'no-store' };
    if (write) {
      this.action = path;
      const local = mode && this.data.devices.some(device => device.local && device.id === body.worker_id);
      this.fields.message.textContent = !mode ? '正在处理…' : local
        ? '请在 30 秒内切换到 Windows 的「Clonoth · 计算机操作授权」窗口，核对信息后点击「允许本会话」。可按 Alt+Tab 查找窗口。'
        : '请在 30 秒内到目标电脑的授权窗口或 Worker 终端确认。';
      Object.assign(init, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      this.render();
    }
    try {
      const data = await this.ctx.api.request('/plugins/computer_use/' + path, init);
      if (this.active !== controller) return;
      const { devices } = data;
      if (!Array.isArray(devices) || typeof data.desktop !== 'boolean' || !('grant' in data)) throw new Error('无法核对设备状态');
      if (!this.select.options.length || JSON.stringify(devices) !== JSON.stringify(this.data?.devices)) {
        const previous = this.select.value;
        const options = devices.map(d => new Option(`${d.local ? '本机' : '远程'} · ${d.name || d.id} (${d.id})`, d.id));
        this.select.replaceChildren(new Option('请选择设备', ''), ...options);
        // A disconnected selection must never silently switch to another device.
        this.select.value = devices.some(d => d.id === previous) ? previous : (!previous && devices.length === 1 ? devices[0].id : '');
      }
      this.stale = false;
      this.data = data;
      this.fields.error.textContent = data.error || '';
      if (write || this.manualRefresh) this.fields.message.textContent = '';
      this.manualRefresh = false;
      if (write) window.dispatchEvent(new Event(changed));
    } catch (error) {
      if (this.active !== controller) return;
      this.stale = true;
      const detail = controller.signal.aborted ? '请求超时' : error.message;
      const refusal = mode && /^409\s/.test(detail);
      this.fields[write ? 'message' : 'error'].textContent = refusal
        ? detail.replace(/^409\s+/, '') : `${detail.replace(/[。，]+$/, '')}，请刷新核对状态。`;
    } finally {
      clearTimeout(timeout);
      if (this.active === controller) {
        this.active = this.action = null;
        this.render();
      }
    }
  },
  cancel() {
    this.active?.abort();
    this.active = null;
  },
  destroy() {
    clearInterval(this.timer);
    window.removeEventListener(changed, this.invalidate);
    document.removeEventListener('visibilitychange', this.refresh);
    this.cancel();
    this.dialog.close();
    for (const node of this.nodes) node.remove();
  },
};
