'use strict';
const invoke = (name, args) => window.__TAURI_INTERNALS__.invoke(name, args);
const byId = id => document.getElementById(id);
const checked = name => document.querySelector(`input[name=${name}]:checked`).value;
const switches = ['hidden', 'startup', 'protect', 'taskbarFlash', 'notices', 'badges'];
const titles = { choice: '关闭最后一个窗口', settings: '桌面设置', checking: '正在检查本地服务…', confirm: '确认退出 Clonoth？' };
const confirmation = {
  exit: ['确认退出 Clonoth？', '仍然退出'],
  close: ['关闭当前窗口？', '仍然关闭'],
  replace: ['在当前窗口打开以下服务？', '切换连接'],
  stop: ['停止本地服务？', '停止服务'],
  restart: ['重启本地服务？', '重启服务'],
};
let serial = 0;
let busy = false;

function summary(s) {
  if (s.service === 'locked') return '本地账号未登录，无法核实任务。';
  if (s.service !== 'online') return '暂时无法确认本地任务和授权状态。';
  const workload = s.tasks || s.approvals ? `本地有 ${s.tasks} 个未完成任务，${s.approvals} 项待审批` : '本地没有未完成的任务';
  if (!s.cu_known) return workload + '，无法确认计算机授权状态。';
  if (s.granted) return workload + '，计算机操作已授权。';
  return workload + '。';
}

window.refreshPanel = async (statusOnly = false) => {
  const request = ++serial;
  const state = await invoke('panel_state');
  if (request !== serial || !state || !titles[state.view]) return;
  const { view, prefs, status, localRunning, downloads, dirty, action = 'exit', destination, canHide } = state;
  const single = action === 'close' || action === 'replace';
  const issues = [];
  if (downloads) issues.push(`正在下载 ${downloads} 个文件`);
  if (dirty) issues.push(`${dirty} 个窗口有未保存的草稿`);
  const local = localRunning && !single ? summary(status) : '';
  const description = local + (issues.length ? issues.join('，') + '。' : '');
  const remote = '仅断开远程连接，服务器上的任务和授权继续有效。';
  const stop = '停止本地服务会中断本地任务并撤销本地计算机授权。';
  const impact = {
    exit: localRunning ? stop + '远程任务继续运行。' : remote,
    stop: stop + '远程窗口不受影响。',
    restart: '重启会中断本地任务并撤销本地计算机授权。远程窗口不受影响。',
    close: '只关闭当前窗口。其他窗口和服务继续运行。',
    replace: '只切换当前窗口的连接。其他窗口和服务继续运行。',
  };
  const losses = [downloads && '中断下载', dirty && '丢失未保存的草稿'].filter(Boolean);
  byId('summary').textContent = view === 'settings' ? '设置对当前目录中的所有窗口生效。'
    : view === 'checking' ? '正在确认未完成的任务、审批和计算机授权。'
    : description || (single ? '' : '本地服务未运行。');
  byId('exit-help').textContent = localRunning ? '停止本地服务并撤销本地授权，远程任务继续运行。' : remote;
  byId('warning').textContent = [impact[action], losses.length && `继续操作将${losses.join('，并')}。`,
    canHide && (single ? '隐藏窗口可以保留草稿并继续下载。' : '如需继续运行，请选择最小化到托盘。')].filter(Boolean).join('\n');
  byId('tray').hidden = view !== 'confirm' || !canHide;
  byId('tray').textContent = single ? '隐藏窗口' : '最小化到托盘';
  byId('destination').textContent = destination || '本地服务';
  if (statusOnly && document.body.dataset.view === view && document.body.dataset.action === action) return;
  document.body.dataset.view = view;
  document.body.dataset.action = action;
  byId('title').textContent = view === 'confirm' ? confirmation[action][0] : titles[view];
  byId('error').textContent = '';
  byId('choice').hidden = view !== 'choice';
  byId('settings').hidden = view !== 'settings';
  byId('warning').hidden = view !== 'confirm';
  byId('destination').hidden = view !== 'confirm' || action !== 'replace';
  byId('remember').checked = false;
  document.querySelector('input[value=tray]').checked = true;
  document.querySelector(`input[name=mode][value=${prefs.close}]`).checked = true;
  for (const key of switches) byId(key).checked = prefs[key];
  byId('startupMode').value = prefs.startupMode || 'demand';
  const accept = byId('accept');
  accept.hidden = view === 'checking';
  accept.textContent = view === 'confirm' ? confirmation[action][1] : view === 'settings' ? '保存' : '确定';
  accept.dataset.action = view === 'settings' ? 'save' : view;
  const focus = view === 'choice' ? 'input[name=close]:checked' : view === 'settings' ? 'input[name=mode]:checked' : 'footer [data-action=cancel]';
  document.querySelector(focus).focus({ preventScroll: true });
};

async function submit(action) {
  if (busy) return;
  busy = true;
  const args = { action };
  if (action === 'choice') {
    args.action = checked('close');
    args.remember = byId('remember').checked;
  } else if (action === 'save') {
    args.prefs = { close: checked('mode'), startupMode: byId('startupMode').value };
    for (const key of switches) args.prefs[key] = byId(key).checked;
  }
  try { await invoke('panel_action', args); }
  catch (error) { byId('error').textContent = String(error); byId('error').scrollIntoView(); }
  finally { busy = false; }
}

document.addEventListener('click', event => {
  const action = event.target.closest('button')?.dataset.action;
  if (action) submit(action);
});
document.addEventListener('keydown', event => {
  if (event.repeat) { if (event.key === 'Enter') event.preventDefault(); return; }
  if (event.key === 'Escape') submit('cancel');
  if (event.key === 'Enter' && event.target.name === 'close') submit('choice');
});
window.refreshPanel();
