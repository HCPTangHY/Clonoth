'use strict';
const invoke = (name, args) => window.__TAURI_INTERNALS__.invoke(name, args);
const byId = id => document.getElementById(id);
const form = byId('connect');
const address = byId('origin');
const alias = byId('name');
const labels = { stopped: '未启动', starting: '启动中…', running: '运行中', stopping: '停止中…', failed: '启动失败' };
let state;
let serial = 0;
let pending = false;

function parseOrigin(value) {
  const text = value.trim();
  // Reject credentials, paths (including /..), queries and fragments before URL normalization.
  if (!/^https?:\/\/[^\s/?#@\\]+\/?$/i.test(text)) throw Error('请填写完整的服务器地址，不含账号、路径、参数或片段。');
  let url;
  try { url = new URL(text); } catch { throw Error('服务器地址无效，请检查主机名和端口。'); }
  if (url.protocol === 'http:' && !['127.0.0.1', '[::1]'].includes(url.hostname)) {
    throw Error('远程服务器需要 HTTPS。本机可使用 http://127.0.0.1 或 http://[::1] 加端口。');
  }
  return url.origin;
}

function feedback(message, error = false) {
  byId('feedback').textContent = String(message);
  byId('feedback').classList.toggle('error', error);
}

function edit(server) {
  address.value = server?.origin || '';
  alias.value = server && server.name !== server.origin ? server.name : '';
  address.readOnly = !!server;
  byId('new').hidden = !!server;
  byId('replace').hidden = !!server || !state?.source;
  byId('save').classList.toggle('primary', !!server);
  byId('save').textContent = server ? '保存名称' : '保存连接';
  byId('reset').hidden = !server;
}

function setBusy() {
  const busy = pending || !!state?.busy;
  document.querySelector('main').inert = busy;
  form.setAttribute('aria-busy', String(busy));
}

async function act(action, args = {}) {
  if (pending || (state?.busy && action !== 'cancel')) return;
  pending = true;
  setBusy();
  feedback('');
  try {
    await invoke('chooser_action', { action, ...args });
    if (action === 'save' || action === 'remove') {
      if (action === 'save' || address.value === args.origin) edit();
      await window.refreshChooser();
      feedback(action === 'save' ? '连接已保存。' : '连接记录已移除。');
    } else if (['focus', 'new', 'replace', 'cancel'].includes(action)) {
      edit();
    }
  } catch (error) {
    feedback(error, true);
  } finally {
    pending = false;
    setBusy();
  }
}

function element(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(text, action, cls) {
  const node = element('button', cls, text);
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}

function serverRow(server) {
  const { origin, name, windows } = server;
  const local = origin === '';
  const running = state.localState === 'running';
  const waiting = local && ['starting', 'stopping'].includes(state.localState);
  const row = element('article');
  const line = element('div', 'line');
  const identity = element('div', 'identity');
  const heading = element('div', 'heading');
  const title = local ? '本地服务' : name || origin;
  const detail = local ? labels[state.localState] : server.running ? '已连接' : windows.length ? '未连接' : '';
  heading.append(element('h3', '', title), element('span', 'count', [detail, `${windows.length} 个窗口`].filter(Boolean).join(' · ')));
  identity.append(heading);
  if (local && running && state.port) identity.append(element('p', 'origin', `http://127.0.0.1:${state.port}`));
  if (!local && title !== origin) identity.append(element('p', 'origin', origin));
  const actions = element('div', 'actions');
  const label = local && !running ? (state.localState === 'failed' ? '重试启动' : '启动并打开') : '新窗口';
  const open = button(label, () => act('new', { origin }), 'open');
  open.disabled = waiting;
  actions.append(open);
  if (state.source && !waiting && !windows.some(win => win.id === state.source)) {
    actions.append(button('当前窗口', () => act('replace', { origin })));
  }
  if (local) {
    if (running) actions.append(button('重启', () => act('restart')), button('停止', () => act('stop')));
    actions.append(button('日志', () => act('logs')));
  } else {
    actions.append(button('重命名', () => {
      edit(server);
      alias.focus();
      alias.select();
    }), button('移除', () => act('remove', { origin }), 'remove'));
  }
  line.append(identity, actions);
  row.append(line);
  if (local && state.localError) row.append(element('p', 'error', state.localError));
  for (const win of windows) {
    const focus = button('', () => act('focus', { origin, id: win.id }), 'window');
    focus.append(element('span', '', win.id === state.source ? '当前窗口' : '切换至'), win.title || title);
    row.append(focus);
  }
  return row;
}

window.refreshChooser = async () => {
  const request = ++serial;
  try {
    const next = await invoke('chooser_state');
    if (request !== serial || !next) return;
    // Keep entered text and keyboard focus during unchanged status polls.
    if (state && JSON.stringify(state) === JSON.stringify(next)) return;
    if (!state || state.source !== next.source || state.prefill !== next.prefill) {
      edit();
      address.value = next.prefill || '';
      feedback('');
    }
    state = next;
    setBusy();
    byId('replace').hidden = !state.source || address.readOnly;
    const [local, ...servers] = state.servers;
    byId('local').replaceChildren(serverRow(local));
    byId('servers').replaceChildren(...(servers.length ? servers.map(serverRow) : [element('p', '', '尚未保存服务器。')]));
  } catch (error) {
    if (request === serial) feedback(error, true);
  }
};

form.addEventListener('submit', event => {
  event.preventDefault();
  let origin;
  try { origin = parseOrigin(address.value); }
  catch (error) { feedback(error.message, true); address.focus(); return; }
  const action = address.readOnly ? 'save' : event.submitter?.value || 'new';
  if (action === 'replace' && !state?.source) return;
  const name = alias.value.trim() || (address.readOnly ? origin : '');
  act(action, { origin, name });
});
byId('reset').addEventListener('click', () => { edit(); address.focus(); });
byId('cancel').addEventListener('click', () => act('cancel'));
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !event.repeat) act('cancel');
});
window.refreshChooser();
