import { serverAddress, type Server } from './serverAddress';
import { android, androidCall } from './android';
import { disconnectInstance, instanceFetch, isInstance } from './instance';

// The selected origin is immutable for the lifetime of a document. A switch
// unloads the entire client, including pending events, plugins and blob caches.
declare const __STANDALONE__: boolean;
export type DesktopServer = Required<Server>;

declare global {
  interface Window {
    __CLONOTH_INSTANCE_FETCH__?: typeof instanceFetch;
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
export const clientLabel = android ? 'Android 远程客户端' : desktop ? '桌面客户端' : '调度器网页界面';
const pageOrigin = typeof window !== 'undefined' ? window.location?.origin || '' : '';
// Only the Supervisor-hosted build has an API at the page origin. Pages can use a custom domain.
export const homeOrigin = !standalone && !desktop && !android ? pageOrigin : '';
const selected = 'clonoth_current_server';
const recent = 'clonoth_recent_servers';

export function parseServer(input: string): string {
  const origin = serverAddress(input, android);
  if (!desktop && origin === pageOrigin) {
    throw new Error(homeOrigin ? '本站已在列表中，请直接选择本站。' : '此地址是客户端页面，请填写 Clonoth 服务器地址。');
  }
  return origin;
}
function readOrigin() {
  try {
    const value = desktop ? window.__CLONOTH_DESKTOP_SERVER__ : (android ? localStorage : sessionStorage).getItem(selected);
    return value ? parseServer(value) : '';
  } catch { return ''; }
}
export const remoteOrigin = readOrigin();
if (desktop && isInstance(remoteOrigin)) window.__CLONOTH_INSTANCE_FETCH__ = instanceFetch;
export const serverOrigin = remoteOrigin || pageOrigin;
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
  if (!token) disconnectInstance(remoteOrigin);
}

export function recentServers(): string[] {
  const servers = new Set<string>();
  if (remoteOrigin) servers.add(remoteOrigin);
  try {
    const values: unknown = JSON.parse(localStorage.getItem(recent) || '[]');
    if (Array.isArray(values)) {
      for (const value of values) {
        if (typeof value !== 'string') continue;
        try { servers.add(parseServer(value)); } catch { /* Skip obsolete addresses individually. */ }
      }
    }
  } catch { /* Keep the active server accessible if the saved list is damaged. */ }
  return [...servers];
}

export function serverAlias(origin: string): string {
  try { return localStorage.getItem(`clonoth_name:${origin}`) || ''; }
  catch { return ''; }
}

export function serverName(origin: string): string {
  if (!origin) return homeOrigin ? `本站 · ${new URL(homeOrigin).host}` : '本地服务';
  return serverAlias(origin) || (isInstance(origin) ? 'Clonoth 实例' : new URL(origin).host);
}

function saveList(servers: string[]) {
  localStorage.setItem(recent, JSON.stringify(servers));
  window.dispatchEvent(new Event('clonoth:servers-changed'));
}

export function rememberServer(address: string, name?: string) {
  const origin = parseServer(address);
  const servers = [origin, ...recentServers().filter(item => item !== origin)];
  if (name !== undefined) {
    if (name.trim()) localStorage.setItem(`clonoth_name:${origin}`, name.trim());
    else localStorage.removeItem(`clonoth_name:${origin}`);
  }
  saveList(servers);
}
export async function forgetServer(address: string) {
  const origin = parseServer(address);
  if (android) await androidCall('write', origin, { token: '' });
  localStorage.removeItem(`clonoth_name:${origin}`);
  localStorage.removeItem(`clonoth_admin_token:${origin}`);
  saveList(recentServers().filter(value => value !== origin));
}
export async function connectServer(value: string, name?: string) {
  const origin = value ? parseServer(value) : '';
  if (origin) rememberServer(origin, name);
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
