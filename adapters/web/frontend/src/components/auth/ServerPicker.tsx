import { useState } from 'react';
import { connectServer, desktop, desktopHost, forgetServer, needsServer, parseServer, recentServers, remoteOrigin, serverOrigin, standalone } from '../../api/connection';
import { android } from '../../api/android';
import { composerDrafts } from '../../store/composerModes';
import { Button } from '../common';

export function ServerPicker() {
  const [open, setOpen] = useState(needsServer);
  const [value, setValue] = useState('');
  const [items, setItems] = useState(recentServers);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState('');
  const [alias, setAlias] = useState('');
  async function remove(origin: string) {
    if (android && !window.confirm(`移除 ${origin} 及其登录凭据？`)) return;
    setBusy(true);
    try { await forgetServer(origin); setItems(recentServers()); }
    catch { setError('无法移除服务器，请检查存储空间。'); }
    finally { setBusy(false); }
  }
  async function choose(address: string) {
    setBusy(true);
    setError('');
    try {
      if (address) {
        const origin = parseServer(address);
        // A local Desktop window has a dynamic loopback origin. The target
        // accepts the bundled Desktop origin only, so probe after relaunch.
        if (desktop && !remoteOrigin) return await connectServer(origin);
        // No saved credential is attached to an address probe.
        const r = await fetch(origin + '/v1/health', {
          credentials: 'omit', redirect: 'error', signal: AbortSignal.timeout(8000), cache: 'no-store',
        });
        if (!r.ok || (await r.json())?.status !== 'ok') throw new Error('服务器没有返回有效的 Clonoth 状态。');
      }
      if (android && [...composerDrafts.values()].some(draft => draft.text.length || draft.attachments.length)
        && !window.confirm('切换服务器会清除未发送的草稿和附件，是否继续？')) return;
      await connectServer(address);
    } catch (err) {
      setError(err instanceof TypeError || err instanceof DOMException
        ? '无法连接。请检查地址、服务状态、浏览器网络权限，以及服务器允许的网页来源。'
        : err instanceof Error ? err.message : '无法切换服务器。');
    } finally { setBusy(false); }
  }
  if (desktopHost?.picker) {
    const host = desktopHost;
    return (
      <div className="my-3 flex flex-wrap items-center justify-between gap-2 text-xs">
        <span className="break-all font-mono text-[var(--duties-secondary)]">{remoteOrigin || '本地服务'}</span>
        <Button disabled={busy} onClick={async () => {
          setBusy(true);
          setError('');
          try { await host.picker(remoteOrigin); }
          catch (err) { setError(String(err)); }
          finally { setBusy(false); }
        }}>管理服务器</Button>
        {error && <span role="alert" className="w-full text-red-500">{error}</span>}
      </div>
    );
  }
  if (!open) return (
    <div className="my-3 flex flex-wrap items-center justify-between gap-2 text-xs">
      <span className="break-all font-mono text-[var(--duties-secondary)]">{serverOrigin}</span>
      <Button onClick={() => setOpen(true)}>切换服务器</Button>
    </div>
  );
  return (
    <form className="my-4 space-y-4 text-sm leading-relaxed" onSubmit={e => { e.preventDefault(); if (!busy && value.trim()) void choose(value.trim()); }}>
      <label className="block">服务器地址
        <input autoFocus autoComplete="off" autoCapitalize="none" spellCheck={false} required type="url" value={value}
          className="mt-2 w-full rounded-none border border-[var(--duties-border)] bg-transparent px-3 py-2 font-mono text-sm text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]"
          placeholder="https://ai.example.com" onChange={e => setValue(e.target.value)} />
      </label>
      <p className="text-xs leading-relaxed text-[var(--duties-secondary)]">
        {android ? '仅支持 HTTPS。' : <>远程连接使用 HTTPS。本机可填写 <code className="whitespace-nowrap">http://127.0.0.1</code> 和端口。</>}
        服务器需允许来源 <code className="inline-block max-w-full break-all align-bottom">{desktop ? 'http://tauri.localhost' : window.location.origin}</code>。
      </p>
      {error && <p role="alert" className="text-xs text-red-400">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" variant="primary" disabled={busy || !value.trim()}>{busy ? '正在连接…' : '连接'}</Button>
        {remoteOrigin && (desktop || !standalone) && <Button disabled={busy} onClick={() => void choose('')}>{desktop ? '启动本地服务' : '连接本站'}</Button>}
        {!needsServer && <Button disabled={busy} onClick={() => setOpen(false)}>取消</Button>}
      </div>
      {items.filter(item => android || item !== remoteOrigin).map(item => (
        <div key={item} className="flex flex-wrap items-center gap-2">
          <button type="button" disabled={busy || item === remoteOrigin} className="min-w-0 flex-1 break-all p-2 text-left font-mono text-xs transition-colors hover:bg-[var(--duties-accent)] focus-visible:outline-[var(--duties-text)]" onClick={() => void choose(item)}>
            {android && localStorage.getItem(`clonoth_name:${item}`) && <strong className="block">{localStorage.getItem(`clonoth_name:${item}`)}</strong>}
            {item}{item === remoteOrigin && '（当前）'}
          </button>
          {android && <Button disabled={busy} onClick={() => { setEditing(item); setAlias(localStorage.getItem(`clonoth_name:${item}`) || ''); }}>改名</Button>}
          {item !== remoteOrigin && <Button disabled={busy} aria-label={`移除 ${item} 和登录凭据`} onClick={() => void remove(item)}>移除</Button>}
          {editing === item && <div className="flex w-full gap-2">
            <input aria-label="服务器备注" className="min-w-0 flex-1 border border-[var(--duties-border)] bg-transparent px-2" maxLength={40}
              value={alias} onChange={e => setAlias(e.target.value)} placeholder="服务器备注" />
            <Button onClick={() => { localStorage.setItem(`clonoth_name:${item}`, alias.trim()); setEditing(''); }}>保存</Button>
          </div>}
        </div>
      ))}
    </form>
  );
}
