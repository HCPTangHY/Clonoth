// Only the desktop chooser window has permission to invoke these commands.
import { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { serverAddress, type Server } from './api/serverAddress';
import type { DesktopServer } from './api/connection';
import { ServerManager } from './components/auth/ServerManager';
import { Button } from './components/common/Button';
import './styles/index.css';

const labels = { stopped: '未启动', starting: '启动中…', running: '运行中', stopping: '停止中…', failed: '启动失败' };
type State = {
  servers: DesktopServer[];
  localState: keyof typeof labels;
  localError?: string;
  port?: number;
  source?: string;
  prefill?: string;
  busy: boolean;
};
declare const window: Window & {
  __TAURI_INTERNALS__: { invoke: <T>(command: string, args?: object) => Promise<T> };
  refreshChooser?: () => Promise<void>;
};
const host = window;

function DesktopChooser() {
  const [state, setState] = useState<State>();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const request = useRef(0);
  const busy = pending || !!state?.busy;
  const clearError = () => setError('');

  useEffect(() => {
    host.refreshChooser = async () => {
      const id = ++request.current;
      try {
        const next = await host.__TAURI_INTERNALS__.invoke<State>('chooser_state');
        if (id === request.current && next) setState(next);
      } catch (err) { if (id === request.current) setError(String(err)); }
    };
    void host.refreshChooser();
    return () => { ++request.current; delete host.refreshChooser; };
  }, []);

  async function act(action: 'new' | 'replace' | 'save' | 'remove' | 'focus' | 'restart' | 'stop' | 'logs' | 'cancel',
                     origin?: string, name?: string, id?: string, done?: () => void) {
    if (pending || (state?.busy && action !== 'cancel')) return;
    setPending(true);
    clearError();
    try {
      if (origin) origin = serverAddress(origin);
      await host.__TAURI_INTERNALS__.invoke('chooser_action', {
        action, ...(origin !== undefined && { origin }), ...(name !== undefined && { name: name.trim() }), ...(id && { id }),
      });
      if (action === 'save' || action === 'remove') {
        done?.();
        await host.refreshChooser?.();
      } else if (['new', 'replace', 'focus', 'cancel'].includes(action)) setRevision(value => value + 1);
    } catch (err) { setError(err instanceof Error ? err.message : String(err)); }
    finally { setPending(false); }
  }

  const local = state?.servers.find(server => !server.origin);
  const current = state?.servers.find(server => server.windows.some(win => win.id === state.source));
  const waiting = state?.localState === 'starting' || state?.localState === 'stopping';
  const running = state?.localState === 'running';
  const windows = (server: Server) => server.windows?.map(win => (
    <button key={win.id} type="button" disabled={busy} onClick={() => void act('focus', server.origin, undefined, win.id)}
      className="block w-full break-all rounded-none border-l-2 border-[var(--duties-border)] bg-[var(--duties-muted)] px-3 py-2 text-left text-sm hover:border-[var(--duties-accent)]">
      {state?.source === win.id ? '当前窗口' : '切换至'} · {win.title || server.name}
    </button>
  ));

  useEffect(() => {
    const cancel = (event: KeyboardEvent) => { if (event.key === 'Escape' && !event.repeat) void act('cancel'); };
    window.addEventListener('keydown', cancel);
    return () => window.removeEventListener('keydown', cancel);
  });

  return <main className="mx-auto max-w-2xl space-y-4 p-4 text-sm">
    <header className="flex items-center justify-between gap-3">
      <h1 className="text-lg font-semibold">管理服务器</h1>
      <Button disabled={pending} onClick={() => void act('cancel')}>关闭</Button>
    </header>
    {state && local && <section aria-label="本地服务" className="space-y-2 border-b border-[var(--duties-border)] pb-4">
      <strong>本地服务</strong> · {labels[state.localState]} {running && state.port ? `http://127.0.0.1:${state.port}` : ''}
      <div className="flex flex-wrap gap-2">
        <Button disabled={busy || waiting} onClick={() => void act('new', '')}>{running ? '新窗口打开' : state.localState === 'failed' ? '重试启动' : '启动并打开'}</Button>
        {state.source && current !== local && <Button disabled={busy || waiting} onClick={() => void act('replace', '')}>当前窗口打开</Button>}
        {running && <><Button disabled={busy} onClick={() => void act('restart')}>重启</Button><Button disabled={busy} onClick={() => void act('stop')}>停止</Button></>}
        <Button disabled={busy} onClick={() => void act('logs')}>日志</Button>
      </div>
      {state.localError && <p className="break-words text-red-600">{state.localError}</p>}
      {windows(local)}
    </section>}
    {state ? <ServerManager key={JSON.stringify([state.source, state.prefill, revision])}
      servers={state.servers.filter(server => server.origin)} current={current?.origin}
      busy={busy} error={error} clearError={clearError} prefill={state.prefill || ''}
      alias={server => server.name === server.origin ? '' : server.name}
      choose={state.source ? (origin, name) => void act('replace', origin, name) : undefined}
      openNew={(origin, name) => void act('new', origin, name)}
      save={(origin, name, editing, done) => void act('save', origin, name.trim() || (editing ? origin : ''), undefined, done)}
      remove={(origin, done) => void act('remove', origin, undefined, undefined, done)}
      extra={windows} /> : error && <p role="alert">{error}</p>}
  </main>;
}

createRoot(document.getElementById('chooser')!).render(<DesktopChooser />);
