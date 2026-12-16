import { useEffect, useRef, useState } from 'react';
import { android } from '../../api/android';
import { useViewStore } from '../../store/viewStore';
import { desktopHost, desktopWindowId, remoteOrigin, type DesktopServer } from '../../api/connection';

const action = 'w-full px-3 py-2 text-left transition-colors hover:bg-[var(--duties-muted)] focus-visible:outline focus-visible:-outline-offset-2 disabled:opacity-50';

export function ConnectionMenu({ connected }: { connected: boolean }) {
  const [expanded, setExpanded] = useState(false);
  const [servers, setServers] = useState<DesktopServer[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const root = useRef<HTMLDivElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const host = desktopHost;

  useEffect(() => {
    if (!host) return;
    let active = true;
    const refresh = () => {
      void host.list().then(({ servers }) => {
        if (active) { setServers(servers); setError(''); }
      }, err => { if (active) setError(String(err)); });
    };
    refresh();
    window.addEventListener('focus', refresh);
    window.addEventListener('clonoth:servers-changed', refresh);
    return () => {
      active = false;
      window.removeEventListener('focus', refresh);
      window.removeEventListener('clonoth:servers-changed', refresh);
    };
  }, [host, expanded]);

  useEffect(() => {
    if (!expanded) return;
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setExpanded(false);
    };
    document.addEventListener('pointerdown', outside);
    return () => document.removeEventListener('pointerdown', outside);
  }, [expanded]);

  const status = connected ? '已连接' : '已断开';
  const dot = <span aria-hidden="true" className={`inline-block size-1.5 shrink-0 ${connected ? 'bg-green-500' : 'bg-red-500'}`} />;
  if (android) return (
    <button type="button" className="flex w-full items-center gap-2 px-2 py-2 text-xs text-[var(--duties-secondary)]"
      aria-label={`管理服务器，${remoteOrigin}，${status}`} onClick={() => {
        useViewStore.getState().openSettings('general');
        window.dispatchEvent(new Event('clonoth:close-sidebar'));
      }}>
      {dot}<span className="truncate">{localStorage.getItem(`clonoth_name:${remoteOrigin}`) || remoteOrigin}</span>
    </button>
  );
  if (!host) return <div className="flex items-center gap-2 text-[0.7rem] text-[var(--duties-tertiary)]">{dot}{status}</div>;
  const current = servers.find(s => s.origin === remoteOrigin)?.name || remoteOrigin || '本地服务';
  async function run(operation: () => Promise<void>) {
    setBusy(true);
    setError('');
    try { await operation(); setExpanded(false); }
    catch (err) { setError(String(err)); }
    finally { setBusy(false); }
  }

  return (
    <div ref={root} className="relative text-xs text-[var(--duties-secondary)]"
      onKeyDown={event => {
        if (expanded && event.key === 'Escape') {
          event.stopPropagation();
          setExpanded(false);
          toggle.current?.focus();
        }
      }}
      onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setExpanded(false); }}>
      <button type="button" ref={toggle} aria-expanded={expanded} onClick={() => setExpanded(value => !value)}
        title={`${remoteOrigin || '本地服务'} · ${status}`} aria-label={`服务器连接，${current}，${status}`}
        className="flex w-full items-center gap-2 px-2 py-1.5 text-left hover:bg-[var(--duties-muted)] focus-visible:outline">
        {dot}<span className="min-w-0 flex-1 truncate">{current}</span><span aria-hidden="true">{expanded ? '▴' : '▾'}</span>
      </button>
      {expanded && (
        <div role="group" aria-label="服务器连接" className="absolute bottom-full left-0 z-50 mb-1 max-h-[65vh] w-72 max-w-[calc(100vw-2rem)] overflow-y-auto border border-[var(--duties-border)] bg-[var(--duties-panel)] text-[var(--duties-text)]">
          <button type="button" className={`${action} flex justify-between`} disabled={busy} onClick={() => run(() => host.picker())}>
            新建窗口<kbd className="text-[var(--duties-tertiary)]">Ctrl+Shift+N</kbd>
          </button>
          {servers.map(server => (
            <section key={server.origin} aria-label={server.name} className="border-t border-[var(--duties-border)] py-1">
              <div className="flex items-center gap-2 px-3 py-1">
                <strong className="min-w-0 flex-1 truncate" title={server.origin || server.name}>{server.name}</strong>
                <span className="text-[var(--duties-tertiary)]">{server.windows.length} 个窗口</span>
              </div>
              <div className="flex">
                <button type="button" className={action} disabled={busy} onClick={() => run(() => host.open(server.origin, 'new'))}>
                  {server.origin || server.running ? '新窗口打开' : '启动本地服务'}
                </button>
                <button type="button" className={action} disabled={busy || server.origin === remoteOrigin}
                  onClick={() => run(() => host.open(server.origin, 'replace'))}>当前窗口打开</button>
              </div>
              {server.windows.map(item => (
                <button key={item.id} type="button" disabled={busy || item.id === desktopWindowId}
                  className={`${action} block truncate text-[var(--duties-secondary)]`} title={item.title}
                  onClick={() => run(() => host.open(server.origin, 'focus', item.id))}>
                  {item.id === desktopWindowId ? '当前' : '切换至'} · {item.title}
                </button>
              ))}
            </section>
          ))}
          <button type="button" className={`${action} border-t border-[var(--duties-border)]`} disabled={busy}
            onClick={() => run(() => host.picker(remoteOrigin))}>管理服务器…</button>
          {error && <p role="alert" className="break-words px-3 py-2 text-red-500">{error}</p>}
        </div>
      )}
    </div>
  );
}
