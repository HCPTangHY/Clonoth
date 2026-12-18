import { useState, type ReactNode } from 'react';
import { Button } from '../common/Button';
import { isInstance } from '../../api/instance';
import type { Server } from '../../api/serverAddress';

interface ManagerProps {
  servers: Server[];
  current?: string;
  busy: boolean;
  error: string;
  clearError: () => void;
  choose?: (origin: string, name?: string) => void;
  openNew?: (origin: string, name?: string) => void;
  save: (origin: string, name: string, editing: boolean, done: () => void) => void;
  remove: (origin: string, done: () => void) => void;
  alias: (server: Server) => string;
  prefill?: string;
  extra?: (server: Server) => ReactNode;
}

const field = 'mt-1 h-10 w-full min-w-0 rounded-none border border-[var(--duties-border)] bg-[var(--duties-bg)] px-3 font-mono text-sm text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]';

export function ServerIdentity({ server, current, compact = false }: { server: Server; current: boolean; compact?: boolean }) {
  const text = compact ? 'truncate' : 'break-all select-text';
  return <span className="block min-w-0 flex-1 text-left">
    <span className="flex items-center gap-2">
      <strong className={`min-w-0 flex-1 ${text}`} title={server.name}>{server.name}</strong>
      {current && <span className="shrink-0 text-xs text-[var(--duties-secondary)]">当前服务器</span>}
      {server.windows && <span className="shrink-0 text-xs text-[var(--duties-tertiary)]">{server.windows.length} 个窗口</span>}
    </span>
    {server.origin && server.origin !== server.name && <span title={server.origin} className={`block font-mono text-xs text-[var(--duties-secondary)] ${text}`}>{server.origin}</span>}
  </span>;
}

// The window owns navigation and persistence. The form only owns unsaved edits.
export function ServerManager({ servers, current, busy, error, clearError, choose, openNew, save, remove, alias, prefill, extra }: ManagerProps) {
  const [adding, setAdding] = useState(!servers.length || !!prefill || !!openNew);
  const [address, setAddress] = useState(prefill || '');
  const [editing, setEditing] = useState('');
  const [name, setName] = useState('');
  function edit(server?: Server, add = false) {
    setAdding(add);
    setAddress('');
    setEditing(server?.origin || '');
    setName(server ? alias(server) : '');
    clearError();
  }
  const connect = openNew || choose!;
  return <section aria-label="服务器管理" className="min-w-0 space-y-3 text-sm leading-relaxed">
    {!adding && !editing && <Button disabled={busy} onClick={() => edit(undefined, true)}>添加服务器</Button>}
    {adding && <form className="space-y-3" noValidate onSubmit={event => {
      event.preventDefault();
      if (address.trim()) connect(address, name);
    }}>
      <label className="block">服务器地址
        <input className={field} type="url" spellCheck={false} autoCapitalize="none" autoComplete="off" required disabled={busy}
          placeholder="https://ai.example.com" value={address} onChange={event => { setAddress(event.target.value); clearError(); }} />
      </label>
      <p className="break-words text-xs text-[var(--duties-secondary)]">
        {isInstance(address.trim()) ? '使用该实例的 Clonoth 账号登录。' : <>粘贴 Clonoth 实例连接地址或 HTTPS 服务器地址。直连服务器需允许来源 <code className="break-all">{window.location.origin}</code>。</>}
      </p>
      <label className="block">名称（可选）
        <input className={field} placeholder="使用服务器地址" maxLength={64} disabled={busy} value={name} onChange={event => setName(event.target.value)} />
      </label>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" variant="primary" disabled={busy || !address.trim()}>{openNew ? '新窗口打开' : '连接'}</Button>
        {openNew && choose && <Button disabled={busy || !address.trim()} onClick={() => choose(address, name)}>当前窗口打开</Button>}
        <Button disabled={busy || !address.trim()} onClick={() => save(address, name, false, () => edit())}>仅保存</Button>
        {!!servers.length && <Button disabled={busy} onClick={() => edit()}>取消</Button>}
      </div>
    </form>}
    {error && <p role="alert" className="break-words text-xs text-red-600">{error}</p>}
    {servers.map(server => {
      const { origin } = server;
      const active = origin === current;
      return <div key={origin} role="group" aria-label={origin || server.name} className="space-y-2 border-t border-[var(--duties-border)] pt-3">
        <ServerIdentity server={server} current={active} />
        {origin && editing === origin ? <form onSubmit={event => { event.preventDefault(); save(origin, name, true, () => edit()); }}>
          <input autoFocus className={field} aria-label="服务器名称" maxLength={64} disabled={busy} value={name} onChange={event => setName(event.target.value)} />
          <div className="mt-2 flex gap-2"><Button disabled={busy} type="submit" variant="primary">保存</Button><Button disabled={busy} onClick={() => edit()}>取消</Button></div>
        </form> : <div className="flex flex-wrap gap-2">
          {openNew && <Button disabled={busy} onClick={() => openNew(origin)}>新窗口打开</Button>}
          {!active && choose && <Button variant="primary" disabled={busy} onClick={() => choose(origin)}>
            {openNew ? '当前窗口打开' : !origin ? '返回本站' : current === undefined ? '连接' : '切换'}
          </Button>}
          {origin && <>
            <Button disabled={busy} onClick={() => edit(server)}>改名</Button>
            <Button disabled={busy} onClick={() => remove(origin, () => edit(undefined, current === undefined && servers.length === 1))}>移除</Button>
          </>}
        </div>}
        {extra?.(server)}
      </div>;
    })}
  </section>;
}
