import { useEffect, useRef, useState } from 'react';
import { desktopHost, desktopWindowId, homeOrigin, remoteOrigin, serverName } from '../../api/connection';
import { useServers } from '../../hooks/useServers';
import { ServerIdentity } from '../auth/ServerManager';
import { ServerDialog } from '../auth/ServerPicker';

const action = 'w-full min-h-11 rounded-none px-3 py-2 text-left transition-colors hover:bg-[var(--duties-muted)] focus-visible:outline focus-visible:-outline-offset-2 disabled:opacity-60';

export function ConnectionMenu({ connected }: { connected: boolean }) {
  const [expanded, setExpanded] = useState(false);
  const [managing, setManaging] = useState(false);
  const { servers, busy, error, setError, run, choose } = useServers();
  const root = useRef<HTMLDivElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const host = desktopHost;
  const close = () => setExpanded(false);
  const openWindow = (operation: () => Promise<void>) => run(async () => {
    await operation();
    close();
  });

  function manage() {
    if (host) return openWindow(() => host.picker(remoteOrigin));
    close();
    window.dispatchEvent(new Event('clonoth:close-sidebar'));
    setManaging(true);
  }

  useEffect(() => {
    if (!expanded) return;
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) close();
    };
    const back = (event: Event) => {
      event.preventDefault();
      close();
      toggle.current?.focus();
    };
    document.addEventListener('pointerdown', outside);
    window.addEventListener('clonoth:back', back, true);
    return () => {
      document.removeEventListener('pointerdown', outside);
      window.removeEventListener('clonoth:back', back, true);
    };
  }, [expanded]);

  const status = connected ? '已连接' : '已断开';
  const current = servers.find(s => s.origin === remoteOrigin)?.name || serverName(remoteOrigin);
  return (
    <div ref={root} className="relative text-xs text-[var(--duties-secondary)]"
      onKeyDown={event => {
        if (expanded && event.key === 'Escape') {
          event.stopPropagation();
          close();
          toggle.current?.focus();
        }
      }}
      onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) close(); }}>
      <button type="button" ref={toggle} aria-expanded={expanded} onClick={() => { setError(''); setExpanded(value => !value); }}
        title={`${remoteOrigin || homeOrigin || '本地服务'} · ${status}`} aria-label={`服务器连接，${current}，${status}`}
        className="flex w-full items-center gap-2 px-2 py-1.5 text-left hover:bg-[var(--duties-muted)] focus-visible:outline">
        <span aria-hidden="true" className={`inline-block size-1.5 shrink-0 ${connected ? 'bg-green-500' : 'bg-red-500'}`} />
        <span className="min-w-0 flex-1 truncate">{current}</span><span aria-hidden="true">{expanded ? '▴' : '▾'}</span>
      </button>
      {expanded && (
        <div role="group" aria-label="服务器连接" className="absolute bottom-full left-0 z-50 mb-1 max-h-[65vh] w-72 max-w-[calc(100vw-2rem)] overflow-y-auto border border-[var(--duties-border)] bg-[var(--duties-panel)] text-[var(--duties-text)]">
          {host && <button type="button" className={`${action} flex items-center justify-between`} disabled={busy} onClick={() => openWindow(() => host.picker())}>
            新建窗口<kbd className="text-[var(--duties-tertiary)]">Ctrl+Shift+N</kbd>
          </button>}
          {servers.map(server => {
            const active = server.origin === remoteOrigin;
            const label = active ? `当前服务器 ${server.origin || (homeOrigin ? '本站' : '本地服务')}`
              : host ? '当前窗口打开' : server.origin ? `切换至 ${server.origin}` : '返回本站';
            return <section key={server.origin} aria-label={server.name} className="border-b border-[var(--duties-border)]">
              <button type="button" className={`${action} block`} disabled={busy || active} aria-label={label}
                onClick={() => void choose(server.origin, undefined, close)}>
                <ServerIdentity server={server} current={active} compact />
                {host && !active && <span className="text-[var(--duties-secondary)]">当前窗口打开</span>}
              </button>
              {host && <button type="button" className={action} disabled={busy} onClick={() => openWindow(() => host.open(server.origin, 'new'))}>
                {server.origin || server.running ? '新窗口打开' : '启动本地服务'}
              </button>}
              {host && server.windows?.map(item => (
                <button key={item.id} type="button" disabled={busy || item.id === desktopWindowId}
                  className={`${action} block truncate text-[var(--duties-secondary)]`} title={item.title}
                  onClick={() => openWindow(() => host.open(server.origin, 'focus', item.id))}>
                  {item.id === desktopWindowId ? '当前' : '切换至'} · {item.title}
                </button>
              ))}
            </section>;
          })}
          <button type="button" className={action} disabled={busy} onClick={manage}>管理服务器…</button>
          {error && <p role="alert" className="break-words px-3 py-2 text-red-500">{error}</p>}
        </div>
      )}
      {managing && <ServerDialog onClose={() => setManaging(false)} />}
    </div>
  );
}
