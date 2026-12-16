// The settings iframe has no chat identity. It can end an existing grant, never create one.
const byId = id => document.getElementById(id);
const form = byId('settings');
const fields = form.elements;
let bridge, timer, active, action, state, base, dirty = false, stale = true;

function readConfig() {
  return {
    monitor: Number(fields.monitor.value), format: fields.format.value,
    quality: fields.quality.valueAsNumber, max_width: fields.max_width.valueAsNumber,
    mark_cursor: fields.mark_cursor.checked, after_action: fields.after_action.checked,
    delay_ms: fields.delay_ms.valueAsNumber,
  };
}

function loadConfig(config) {
  for (const name of Object.keys(readConfig())) {
    if (fields[name].type === 'checkbox') fields[name].checked = config[name];
    else fields[name].value = config[name];
  }
  dirty = false;
  base = config;
}

function controls() {
  const conflict = dirty && Object.keys(base).some(key => base[key] !== state.config[key]);
  const localGrant = state?.grant && state.grant.worker_id === state.local_id;
  const locked = Boolean(action) || stale;
  byId('refresh').disabled = Boolean(action);
  byId('start').disabled = locked;
  byId('stop').disabled = byId('revoke').disabled = ['stop', 'revoke'].includes(action);
  form.querySelector('fieldset').disabled = Boolean(action) || !base;
  if (fields.format.value === 'png' && !fields.quality.validity.valid) fields.quality.value = base.quality;
  fields.quality.disabled = fields.format.value !== 'jpeg';
  byId('discard').disabled = !dirty || Boolean(action);
  byId('save').disabled = locked || !dirty || conflict || Boolean(localGrant);
  byId('draft').textContent = conflict ? '配置已在别处更改。放弃修改后可载入最新设置。'
    : localGrant ? '请先撤销本机授权，再保存截图设置。' : dirty ? '尚未保存' : '';
}

function displayLabel(d) {
  return `${d.primary ? '主屏' : '屏幕'} ${d.id} · ${d.width} × ${d.height}`;
}

function render(data, saved) {
  const { desktop, running, grant, devices, config } = data;
  const local = devices.find(d => d.id === data.local_id && d.local);
  byId('local').hidden = byId('capture').hidden = !desktop;
  byId('start').hidden = running;
  byId('stop').hidden = !running;
  byId('running').textContent = running ? (local ? '本机在线' : '本机等待连接') : '本机已停止';
  byId('count').textContent = String(devices.length);
  byId('access').hidden = !grant;
  if (grant) {
    const device = devices.find(d => d.id === grant.worker_id);
    byId('scope').textContent = `${device?.name || grant.worker_id} · ${grant.mode === 'control' ? '允许控制' : '仅观察'}`;
    byId('owner').textContent = `授权会话 ${grant.session_id}`;
  }
  byId('empty').hidden = devices.length > 0;
  byId('empty').textContent = desktop ? '暂无在线设备，可启动本机或连接远程设备。' : '暂无在线设备，请在目标电脑上连接远程 Worker。';
  if (JSON.stringify(devices) !== JSON.stringify(state?.devices)) {
    byId('devices').replaceChildren(...devices.map(device => {
      const row = document.createElement('li');
      row.className = 'row';
      const info = document.createElement('div');
      const name = document.createElement('strong');
      name.textContent = device.name || device.id;
      const detail = document.createElement('small');
      detail.textContent = [device.id, ...device.displays.filter(Boolean).map(displayLabel)].join(' / ');
      info.append(name, detail);
      const badge = document.createElement('span');
      badge.textContent = device.local ? '本机' : '远程';
      row.append(info, badge);
      return row;
    }));
  }
  if (desktop) {
    const monitor = dirty && !saved ? Number(fields.monitor.value) : config.monitor;
    const displays = (local?.displays || []).filter(d => Number.isInteger(d?.id) && d.id > 0);
    if (JSON.stringify(displays) !== fields.monitor.dataset.displays || !fields.monitor.options.length
        || ![...fields.monitor.options].some(option => Number(option.value) === monitor)) {
      const options = [new Option('自动跟随主屏', '0')];
      for (const d of displays) options.push(new Option(displayLabel(d), d.id));
      if (monitor && !displays.some(d => d.id === monitor)) options.push(new Option(`屏幕 ${monitor} · 未连接`, monitor));
      fields.monitor.replaceChildren(...options);
      fields.monitor.dataset.displays = JSON.stringify(displays);
      fields.monitor.value = monitor;
    }
    if (saved || (!dirty && JSON.stringify(config) !== JSON.stringify(base))) loadConfig(config);
  }
  state = data;
}

async function request(path = 'status') {
  const write = path !== 'status';
  if (!bridge || (active && !write) || (action && path !== 'stop' && path !== 'revoke')) return;
  active?.abort();
  const controller = active = new AbortController();
  const timeout = setTimeout(() => controller.abort(), write ? 30000 : 8000);
  controller.signal.addEventListener('abort', () => clearTimeout(timeout), { once: true });
  const init = { signal: controller.signal, cache: 'no-store' };
  if (write) {
    action = path;
    init.method = path === 'config' ? 'PUT' : 'POST';
    init.headers = { 'Content-Type': 'application/json' };
    init.body = JSON.stringify(path === 'config' ? readConfig() : {});
    byId('notice').textContent = '正在处理…';
    controls();
  }
  try {
    const data = await bridge.request('/plugins/computer_use/' + path, init);
    if (active !== controller) return;
    render(data, path === 'config');
    if (write || stale) byId('notice').textContent = path === 'config' ? '已保存本机截图设置。' : '';
    byId('error').textContent = data.error || '';
    stale = false;
  } catch (error) {
    if (active !== controller) return;
    stale = true;
    const message = controller.signal.aborted ? '请求超时' : error.message;
    byId('notice').textContent = '';
    byId('error').textContent = `${message}，请刷新核对状态。`;
  } finally {
    clearTimeout(timeout);
    if (active === controller) {
      active = action = null;
      controls();
    }
  }
}

form.addEventListener('input', () => { dirty = true; controls(); });
form.addEventListener('submit', event => {
  event.preventDefault();
  if (!byId('save').disabled && state.desktop && form.reportValidity()) void request('config');
});
byId('discard').onclick = () => { render(state, true); controls(); };
byId('refresh').onclick = () => request();
for (const id of ['start', 'stop', 'revoke']) byId(id).onclick = () => request(id);
function refresh() { if (!document.hidden) void request(); }
function mount() {
  if (bridge || !window.__CLONOTH_PANEL__) return;
  bridge = window.__CLONOTH_PANEL__;
  document.addEventListener('visibilitychange', refresh);
  timer = setInterval(refresh, 5000);
  refresh();
}
window.addEventListener('clonoth:panel-context', mount);
window.addEventListener('pagehide', () => {
  window.removeEventListener('clonoth:panel-context', mount);
  document.removeEventListener('visibilitychange', refresh);
  clearInterval(timer);
  active?.abort();
  active = bridge = null;
}, { once: true });
mount();
