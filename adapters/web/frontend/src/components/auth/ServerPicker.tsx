import { useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { desktopHost, needsServer, remoteOrigin, serverAlias, serverOrigin } from '../../api/connection';
import { useServers } from '../../hooks/useServers';
import { Button } from '../common';
import { android, androidSend } from '../../api/android';
import { ServerManager } from './ServerManager';

function ManagedServers() {
  const { servers, busy, error, setError, choose, save, remove } = useServers();
  return <ServerManager servers={servers} current={needsServer ? undefined : remoteOrigin}
    busy={busy} error={error} clearError={() => setError('')} alias={server => serverAlias(server.origin)}
    choose={choose} save={save} remove={remove} />;
}

export function ServerDialog({ onClose }: { onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    const back = (event: Event) => {
      event.preventDefault();
      event.stopImmediatePropagation();
      dialog.close();
    };
    window.addEventListener('clonoth:back', back, true);
    return () => {
      window.removeEventListener('clonoth:back', back, true);
      dialog.close();
    };
  }, []);
  return createPortal(
    <dialog ref={ref} aria-label="管理服务器" onClose={event => { if (!event.currentTarget.open) onClose(); }}
      onKeyDown={event => event.stopPropagation()}
      className="fixed inset-0 m-auto max-h-[88dvh] w-[calc(100%-2rem)] max-w-lg overflow-y-auto rounded-none border border-[var(--duties-border)] bg-[var(--duties-panel)] p-0 text-[var(--duties-text)] backdrop:bg-zinc-950/40">
      <header className="sticky top-0 z-10 flex items-center justify-between gap-3 border-b border-[var(--duties-border)] bg-[var(--duties-panel)] px-4 py-2">
        <h2 className="text-sm font-semibold">管理服务器</h2>
        <Button aria-label="关闭管理服务器" onClick={() => ref.current?.close()}>关闭</Button>
      </header>
      <div className="p-4"><ManagedServers /></div>
    </dialog>, document.body,
  );
}

export function ServerPicker({ inSettings = false }: { inSettings?: boolean }) {
  const [open, setOpen] = useState(false);
  const [error, setError] = useState('');
  const workerSettings = android && <Button onClick={() => androidSend('workerSettings', '')}>本机 Worker 设置</Button>;
  if (needsServer) return <div className="mt-4 space-y-3"><ManagedServers />{workerSettings}</div>;
  function manage() {
    setError('');
    if (desktopHost) void desktopHost.picker(remoteOrigin).catch(err => setError(String(err)));
    else setOpen(true);
  }
  return (
    <div className="mt-2 flex min-w-0 flex-wrap items-center gap-2 text-xs">
      <span className="w-full min-w-0 break-all font-mono leading-relaxed text-[var(--duties-secondary)] sm:flex-1">{desktopHost ? remoteOrigin || '本地服务' : serverOrigin}</span>
      <Button onClick={manage}>管理服务器</Button>
      {!inSettings && workerSettings}
      {open && <ServerDialog onClose={() => setOpen(false)} />}
      {error && <span role="alert" className="w-full text-red-500">{error}</span>}
    </div>
  );
}
