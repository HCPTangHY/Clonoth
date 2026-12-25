import { scopedKey } from '../../api/connection';
import { getStoredAdminToken, pluginApiRequest } from '../../api/supervisorClient';
import { callHostAction } from '../../store/hostActions';
import { usePluginsStore } from '../../store/pluginsStore';
import { useSettingsStore } from '../../store/settingsStore';

const frames = new Map<MessagePort, string>();

function checkRequest(owner: string, path: string) {
  if (typeof path !== 'string' || !/^\/[^/]/.test(path) || /[\\#\x00-\x1f]/.test(path)) throw new Error('面板请求地址无效。');
  const route = path.split('?')[0];
  if (/\.{2}|%(?:25|2f|2e|5c)/i.test(route)) throw new Error('面板请求路径无效。');
  if (route.startsWith(`/plugins/${owner}/`)) return;
  if (owner === 'ide' && (route === '/workspace/tree' || /^\/sessions\/[^/]+\/file$/.test(route))) return;
  if (owner === 'plugin_manager' && route === '/plugins') return;
  if (owner === 'knowledge_inject' && /^\/admin\/config\/(skills|memory)(\/|$)/.test(route)) return;
  if (owner === 'mcp' && /^\/admin\/config\/mcp-clients(\/|$)/.test(route)) return;
  throw new Error('该面板无权访问此接口。');
}

export function attachPanel(port: MessagePort, owner: string, token: string, close: () => void) {
  const requests = new Map<number, AbortController>();
  frames.set(port, owner);
  function dispose() {
    frames.delete(port);
    port.close();
    window.removeEventListener('resize', resize);
    for (const controller of requests.values()) controller.abort();
    requests.clear();
  }
  function resize() { port.postMessage({ type: 'resize', width: window.innerWidth }); }
  window.addEventListener('resize', resize);
  const current = () => frames.has(port) && useSettingsStore.getState().adminToken === token && getStoredAdminToken() === token;
  async function dispatch(id: number, op: string, args: unknown[]) {
    const [first, second, body, contentType] = args;
    if (op === 'changed') {
      for (const [other, plugin] of frames) {
        if (other !== port && plugin === owner) other.postMessage({ type: 'clonoth:changed' });
      }
      return;
    }
    if (op === 'close') { dispose(); close(); return; }
    if (typeof first !== 'string') throw new Error('面板参数无效。');
    if (op === 'request') {
      checkRequest(owner, first);
      const controller = new AbortController();
      requests.set(id, controller);
      try {
        return await pluginApiRequest(first, {
          method: typeof second === 'string' ? second : 'GET',
          body: typeof body === 'string' || body instanceof Blob ? body : undefined,
          headers: typeof contentType === 'string' ? { 'Content-Type': contentType } : {},
          signal: controller.signal,
        });
      } finally { requests.delete(id); }
    }
    if (op === 'call' && first === 'viewChildSession') {
      return callHostAction(first, second);
    }
    if (op === 'call' && owner === 'ide' && first === 'setIndent' && [2, 4, 8].includes(Number(second))) {
      localStorage.setItem(scopedKey('clonoth_ide_indent'), String(Number(second)));
      return;
    }
    if (op === 'call' && owner === 'ide' && ['getComposerDraft', 'setComposerDraft', 'submitComposer', 'setComposerMode'].includes(first)) {
      return callHostAction(first, ...args.slice(1));
    }
    if (op === 'alert') return window.alert(first);
    if (op === 'confirm') return window.confirm(first);
    if (op === 'prompt') return window.prompt(first, typeof second === 'string' ? second : '');
    if (first.startsWith(`plugin:${owner}:`)) {
      const store = usePluginsStore.getState();
      if (op === 'openEditor') {
        const params = Object.fromEntries(Object.entries(second || {}).filter(([, v]) => typeof v === 'string' || typeof v === 'number').map(([k, v]) => [k, String(v)]));
        store.setPluginEditorTarget({ panelKey: first, params });
        useSettingsStore.getState().setRightPanelOpen(true);
        return;
      }
      if (op === 'closeEditor') {
        if (store.pluginEditorTarget?.panelKey === first) store.setPluginEditorTarget(null);
        return;
      }
    }
    throw new Error('不支持的面板操作。');
  }
  port.onmessage = async ({ data }) => {
    if (!current()) { dispose(); return; }
    const { id, op, args } = data || {};
    if (op === 'abort') { requests.get(id)?.abort(); return; }
    if (!Number.isSafeInteger(id) || !Array.isArray(args) || requests.has(id)) return;
    try {
      const value = await dispatch(id, op, args);
      if (current()) port.postMessage({ id, value });
    } catch (error) {
      if (current()) port.postMessage({ id, error: error instanceof Error ? error.message : '面板请求失败' });
    }
  };
  return dispose;
}
