import { useEffect, useRef, useState } from 'react';
import {
  connectServer, desktop, desktopHost, forgetServer, homeOrigin, parseServer, recentServers,
  rememberServer, remoteOrigin, serverName,
} from '../api/connection';
import { instanceFetch } from '../api/instance';
import type { Server } from '../api/serverAddress';
import { hasComposerDrafts } from '../store/composerModes';

function savedServers(): Server[] {
  if (desktopHost) return [];
  const origins = recentServers();
  if (homeOrigin || desktop) origins.unshift('');
  return origins.map(origin => ({ origin, name: serverName(origin) }));
}

export function useServers() {
  const [servers, setServers] = useState(savedServers);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const probe = useRef<AbortController>();

  useEffect(() => {
    let revision = 0;
    const refresh = async () => {
      const request = ++revision;
      try {
        const list = desktopHost ? (await desktopHost.list()).servers : savedServers();
        if (request === revision) setServers(list);
      } catch (err) {
        if (request === revision) setError(String(err));
      }
    };
    if (desktopHost) void refresh();
    window.addEventListener('focus', refresh);
    window.addEventListener('clonoth:servers-changed', refresh);
    window.addEventListener('storage', refresh);
    return () => {
      ++revision;
      probe.current?.abort();
      window.removeEventListener('focus', refresh);
      window.removeEventListener('clonoth:servers-changed', refresh);
      window.removeEventListener('storage', refresh);
    };
  }, []);

  async function run(operation: () => Promise<void> | void) {
    if (busy) return;
    setBusy(true);
    setError('');
    try { await operation(); }
    catch (err) {
      if (!probe.current?.signal.aborted) setError(err instanceof Error ? err.message : String(err));
    } finally { setBusy(false); }
  }

  function newOrigin(value: string) {
    const origin = parseServer(value);
    if (recentServers().includes(origin)) throw new Error('该服务器已保存，请从列表中选择或改名。');
    return origin;
  }

  function choose(value: string, name?: string, opened?: () => void) {
    return run(async () => {
      if (desktopHost) {
        await desktopHost.open(value, 'replace');
        opened?.();
        return;
      }
      const origin = name === undefined ? value : newOrigin(value);
      // A local desktop window probes from the bundled origin after relaunch.
      if (desktop && !remoteOrigin) return connectServer(origin);
      if (origin) {
        const controller = new AbortController();
        probe.current = controller;
        const timer = window.setTimeout(() => controller.abort(), 8000);
        try {
          const reply = await instanceFetch(origin + '/v1/health', {
            credentials: 'omit', redirect: 'error', signal: controller.signal, cache: 'no-store',
          });
          if (!reply.ok || (await reply.json())?.status !== 'ok') throw new Error();
          controller.signal.throwIfAborted();
        } catch {
          throw new Error('无法连接。请检查地址、服务状态和服务器允许的网页来源。');
        } finally {
          window.clearTimeout(timer);
          probe.current = undefined;
        }
      }
      if (hasComposerDrafts() && !window.confirm('切换服务器会清除未发送的草稿和附件，是否继续？')) return;
      await connectServer(origin, name);
    });
  }

  function save(value: string, name: string, editing: boolean, done: () => void) {
    return run(() => {
      rememberServer(editing ? value : newOrigin(value), name);
      done();
    });
  }

  function remove(origin: string, done: () => void) {
    const current = origin === remoteOrigin;
    const warning = current && hasComposerDrafts() ? '未发送的草稿和附件也会清除。' : '';
    if (!window.confirm(`${current ? '断开并' : ''}移除 ${origin}？将清除此服务器在本机的登录凭据。${warning}`)) return;
    return run(async () => {
      await forgetServer(origin);
      if (current) return connectServer('');
      done();
    });
  }

  return { servers, busy, error, setError, run, choose, save, remove };
}
