import { android, androidCall } from './android';

// The selected origin is immutable for the lifetime of a document. A switch
// unloads the entire client, including pending events, plugins and blob caches.
declare const __STANDALONE__: boolean;
export interface DesktopServer {
  origin: string;
  name: string;
  running: boolean;
  windows: { id: string; title: string }[];
}

declare global {
  interface Window {
    __CLONOTH_DESKTOP_SERVER__?: string;
    __CLONOTH_WINDOW_ID__?: string;
    clonothDesktop?: {
      connect: (origin: string) => Promise<void>;
      picker: (origin?: string) => Promise<void>;
      list: () => Promise<{ servers: DesktopServer[] }>;
      open: (origin: string, mode: 'new' | 'replace' | 'focus', id?: string) => Promise<void>;
      setContext: (workspace: string, dirty: boolean, session: string | null) => void;
      Notice?: typeof Notification;
      downloads: (count: number, percent: number | null, received: number, total: number) => void;
    };
  }
}
export const standalone = typeof __STANDALONE__ !== 'undefined' && __STANDALONE__;
export const desktop = typeof window !== 'undefined' && typeof window.__CLONOTH_DESKTOP_SERVER__ === 'string';
// Older desktop hosts have no window ID and keep using the single-window picker.
export const desktopWindowId = desktop ? window.__CLONOTH_WINDOW_ID__ : undefined;
export const desktopHost = desktopWindowId ? window.clonothDesktop : undefined;
const selected = 'clonoth_current_server';
const recent = 'clonoth_recent_servers';

export function parseServer(input: string): string {
  let url: URL;
  try { url = new URL(input.trim()); } catch { throw new Error('请填写完整的服务器地址，包含 https:// 或 http://。'); }
  if (url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
    throw new Error('请只填写协议、主机和端口，不要包含账号、路径或参数。');
  }
  if (android && url.protocol !== 'https:') throw new Error('Android 客户端仅支持 HTTPS 服务器。');
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['127.0.0.1', '[::1]'].includes(url.hostname))) {
    throw new Error('远程服务器需要 HTTPS。本机可使用 http://127.0.0.1 加端口。');
  }
  return url.origin;
}
function readOrigin() {
  try {
    const value = desktop ? window.__CLONOTH_DESKTOP_SERVER__ : (android ? localStorage : sessionStorage).getItem(selected);
    return value ? parseServer(value) : '';
  } catch { return ''; }
}
export const remoteOrigin = readOrigin();
export const serverOrigin = remoteOrigin || (typeof window !== 'undefined' ? window.location?.origin : '') || '';
export const needsServer = standalone && !remoteOrigin;
export const scopedKey = (key: string) => remoteOrigin ? `${key}:${remoteOrigin}` : key;
export const tokenKey = scopedKey('clonoth_admin_token');
export const apiBase = remoteOrigin + '/v1';

let mobileToken: string | null = null;
export function storedToken() {
  return android ? mobileToken : localStorage.getItem(tokenKey);
}
export async function restoreMobileLogin() {
  if (android && remoteOrigin) mobileToken = await androidCall('read', remoteOrigin) || null;
  return mobileToken;
}
export async function saveToken(token: string | null) {
  if (android) {
    if (mobileToken === token) return;
    await androidCall('write', remoteOrigin, { token: token || '' });
    mobileToken = token;
  } else if (token) localStorage.setItem(tokenKey, token);
  else localStorage.removeItem(tokenKey);
}

export function recentServers(): string[] {
  try {
    const values: unknown = JSON.parse(localStorage.getItem(recent) || '[]');
    return Array.isArray(values) ? values.map(parseServer).slice(0, 12) : [];
  } catch { return []; }
}
export async function forgetServer(origin: string) {
  if (android) {
    await androidCall('write', origin, { token: '' });
    localStorage.removeItem(`clonoth_name:${origin}`);
  }
  localStorage.removeItem(`clonoth_admin_token:${origin}`);
  localStorage.setItem(recent, JSON.stringify(recentServers().filter(value => value !== origin)));
}
export async function connectServer(value: string) {
  const origin = value ? parseServer(value) : '';
  if (origin) {
    const list = recentServers().filter(item => item !== origin);
    localStorage.setItem(recent, JSON.stringify([origin, ...list].slice(0, 12)));
  }
  if (desktop) {
    const host = window.clonothDesktop;
    if (!host?.connect) throw new Error('请更新桌面客户端后重试。');
    await host.connect(origin);
    return;
  }
  const storage = android ? localStorage : sessionStorage;
  if (origin) storage.setItem(selected, origin);
  else storage.removeItem(selected);
  if (android) window.location.replace(window.location.pathname);
  else window.location.reload();
}
