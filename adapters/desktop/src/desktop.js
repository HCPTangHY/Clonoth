// Injected in the main desktop window only. The login token stays in this page.
(() => {
  const server = __SERVER_JSON__;
  if (window !== top || location.origin !== '__ORIGIN__') return;
  if (server ? !['/', '/index.html'].includes(location.pathname) : !location.pathname.startsWith('/web/')) return;
  Object.defineProperty(window, '__CLONOTH_DESKTOP_SERVER__', { value: server });
  Object.defineProperty(window, '__CLONOTH_WINDOW_ID__', { value: '__WINDOW_ID__' });
  const invoke = (name, args) => window.__TAURI_INTERNALS__.invoke(name, args);
  const picker = origin => invoke('desktop_connect', { origin: origin ?? null });
  const list = () => invoke('desktop_list');
  const open = (origin, mode, id) => invoke('desktop_open', { origin, mode, id: id ?? null });
  const setContext = (workspace, dirty, session = null) => invoke('desktop_context', { workspace, dirty, session }).catch(() => {});
  window.addEventListener('keydown', event => {
    if (!event.isTrusted || !event.ctrlKey || !event.shiftKey || event.altKey || event.metaKey || event.code !== 'KeyN') return;
    event.preventDefault();
    if (!event.repeat) void picker();
  }, true);

  // Keep the chat in the WebView. Let Windows open only user-activated web links.
  function openMarkdownLink(event) {
    if (!event.isTrusted || event.defaultPrevented || ![0, 1].includes(event.button)) return;
    const link = event.target.closest?.('.markdown-body a[href]:not([download])');
    if (!link) return;
    const href = link.getAttribute('href').trim();
    if (!/^(?:https?:)?\/\//i.test(href)) return;
    event.preventDefault();
    const url = href.startsWith('//') ? 'https:' + href : href;
    invoke('desktop_open_link', { url }).catch(() => {
      window.prompt('无法打开默认浏览器。请复制链接后在浏览器中打开。', url);
    });
  }
  document.addEventListener('click', openMarkdownLink);
  document.addEventListener('auxclick', openMarkdownLink);
  const events = (server || location.origin).replace(/^http/, 'ws') + '/v1/ws';
  const token = () => localStorage.getItem('clonoth_admin_token' + (server ? ':' + server : ''));
  const cu = '/plugins/computer_use/';
  let revision = 0;

  async function api(path, method = 'GET', timeout = 2200) {
    const auth = token();
    if (!auth) throw 401;
    const virtual = server && (/^https:\/\/cln\d+-/i.test(server) || new URL(server).hostname.endsWith('.invalid'));
    const transport = virtual ? window.__CLONOTH_INSTANCE_FETCH__ : fetch;
    if (!transport) throw Error('等待 Clonoth 连接初始化');
    const response = await transport(server + '/v1' + path, {
      method, cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(timeout),
      headers: { Authorization: `Bearer ${auth}` },
    });
    if (!response.ok) throw response.status;
    return response.json();
  }

  async function poll(request, stopFailed = false) {
    const current = ++revision;
    const auth = token();
    const status = { service: 'locked', tasks: 0, approvals: 0, granted: false, local: false, cu_known: false };
    if (auth) {
      try {
        // Exit checks have a separate three-second native deadline.
        const timeout = request ? 2200 : 5000;
        const [summary, device] = await Promise.all([
          api('/admin/state', 'GET', timeout),
          api(cu + 'status', 'GET', timeout).catch(error => error === 404 ? { running: false } : null),
        ]);
        const { running, pending, suspended } = summary.tasks;
        const approvals = summary.approvals.pending;
        if (![running, pending, suspended, approvals].every(n => Number.isSafeInteger(n) && n >= 0)) throw Error();
        if (auth === token()) Object.assign(status, {
          service: 'online', tasks: running + pending + suspended, approvals,
          granted: !!device?.grant, local: !server && !!device?.running, cu_known: typeof device?.running === 'boolean',
        });
      } catch (error) {
        if (error !== 401 && error !== 403) status.service = 'offline';
      }
    }
    if (current !== revision && !request && !stopFailed) return;
    const notices = await invoke('desktop_status', { status, request, stopFailed });
    if (current === revision) configure(notices);
  }

  async function stop() {
    // /stop controls the worker local to the Supervisor. An external
    // Supervisor does not own this desktop and must never receive this action.
    if (server) return;
    let failed = false;
    try {
      // Revoke remote grants as well. /stop alone stops only the local worker.
      const device = await api(cu + 'revoke', 'POST');
      if (device.running) await api(cu + 'stop', 'POST');
    } catch { failed = true; }
    await poll(0, failed);
    window.dispatchEvent(new Event('clonoth:computer-use-changed'));
  }

  // Reuse the client's unread checks, deduplication and existing click handler.
  // Native taskbar alerts do not require permission for system notifications.
  const BrowserNotice = window.Notification;
  const callbacks = new Map();
  let nextId = crypto.getRandomValues(new Uint32Array(1))[0] >>> 1;
  let enabled = false;
  const kinds = new Map([['有新的回复', 'reply'], ['等待你的回复', 'ask'], ['任务失败', 'failure'], ['等待审批', 'approval']]);
  class DesktopNotice {
    static permission = 'granted';
    static requestPermission = async () => 'granted';
    constructor(title, options) {
      if (title !== 'Clonoth' || !options?.tag?.startsWith('clonoth:')) return new BrowserNotice(title, options);
      this.id = ++nextId;
      callbacks.set(this.id, this);
      if (callbacks.size > 64) callbacks.values().next().value.close();
      const kind = options.data?.kind ?? kinds.get(options.body) ?? 'goal';
      invoke('desktop_notice', { kind, id: this.id, eventKey: options.data?.clonothEvent ?? null,
        session: options.data?.session ?? null })
        .then(shown => { if (!shown) this.release(); }, () => this.release());
    }
    release() { if (callbacks.delete(this.id)) this.onclose?.(); }
    close() {
      if (!callbacks.has(this.id)) return;
      this.release();
      invoke('desktop_notice', { kind: 'clear', id: this.id }).catch(() => {});
    }
  }
  function configure(notices) {
    if (notices === enabled) return;
    enabled = notices;
    window.Notification = enabled ? DesktopNotice : BrowserNotice;
    localStorage.setItem('clonoth_desktop_notifications', enabled ? 'on' : 'off');
  }
  function activate(id) { callbacks.get(id)?.onclick?.(); }

  // Scheduled jobs outside web conversations have no per-session web notice.
  // Listen on the already authenticated stream, without opening another socket.
  window.WebSocket = new Proxy(WebSocket, {
    construct(target, args) {
      const socket = new target(...args);
      if (socket.url === events) socket.addEventListener('message', event => {
        if ((!document.hidden && document.hasFocus()) || typeof event.data !== 'string' || !event.data.includes('task_completed')) return;
        let message;
        try { message = JSON.parse(event.data); } catch { return; }
        const task = message.payload;
        if (message.type !== 'task_completed' || !task?.input?.schedule_id || task.caller_task_id ||
            task.input.task_context?.channel === 'web') return;
        if (task.status === 'completed' || task.status === 'failed') {
          invoke('desktop_notice', { kind: task.status === 'failed' ? 'failure' : 'schedule', id: 0, eventKey: message.event_id ?? null });
        }
      });
      return socket;
    },
  });

  function settingsLink() {
    const toggle = document.querySelector('button[aria-label="浏览器通知"]');
    if (!toggle || toggle.parentElement.querySelector('[data-desktop-settings]')) return;
    const button = document.createElement('button');
    button.className = toggle.className;
    button.type = 'button';
    button.dataset.desktopSettings = '';
    button.textContent = '桌面设置';
    button.onclick = () => invoke('desktop_settings');
    toggle.hidden = true;
    toggle.after(button);
    const heading = toggle.parentElement.querySelector('h3');
    if (heading) heading.textContent = '桌面应用';
    const help = toggle.parentElement.querySelector('[role="status"]');
    if (help) help.textContent = '管理关闭主窗口时的操作、系统托盘、登录时启动和桌面通知。';
  }
  // No attachment names, paths or credentials leave the WebView.
  function downloads(count, percent, received, total = 0) {
    return invoke('desktop_downloads', { count, percent, received, total }).catch(() => {});
  }
  window.clonothDesktop = Object.freeze({ poll, stop, activate, configure, connect: picker, picker, list, open, setContext, downloads, Notice: DesktopNotice });
  window.addEventListener('pagehide', () => {
    for (const notice of callbacks.values()) notice.close();
    downloads(0, null, 0);
  });
  window.addEventListener('clonoth:computer-use-changed', () => poll(0));
  window.addEventListener('DOMContentLoaded', () => {
    new MutationObserver(settingsLink).observe(document.body, { childList: true, subtree: true });
    settingsLink();
    poll(0);
  });
})();
