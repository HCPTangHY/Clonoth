import { useEffect, useState } from 'react';
import { DEFAULT_RELAY } from '../../../api/instance';
import { instanceAccess, type InstanceAccess } from '../../../api/supervisorClient';
import { Button } from '../../common';

const label = { off: '已关闭', connecting: '正在连接', online: '已连接中继', reconnecting: '正在重连', error: '设置异常' };
const input = 'h-10 w-full min-w-0 rounded-none border border-[var(--duties-border)] bg-transparent px-3 font-mono text-sm text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]';

export function InstanceAccessCard() {
  const [info, setInfo] = useState<InstanceAccess>();
  const [draft, setDraft] = useState<string>();
  const relay = draft ?? (info?.relay || DEFAULT_RELAY);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (busy) return;
    let live = true;
    let timer: number;
    async function refresh() {
      try {
        const current = await instanceAccess();
        if (!live) return;
        setInfo(current);
        if (current.enabled) timer = window.setTimeout(refresh, 4000);
      } catch {
        if (!live) return;
        setError('无法读取远程访问设置。请检查本机服务后刷新页面。');
      }
    }
    void refresh();
    return () => { live = false; window.clearTimeout(timer); };
  }, [busy]);

  async function change(enabled: boolean) {
    if (busy) return;
    setBusy(true);
    setError('');
    setCopied(false);
    try {
      const next = await instanceAccess({ enabled, relay: relay.trim() });
      setInfo(next);
      setDraft(undefined);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '无法保存远程访问设置。');
    } finally { setBusy(false); }
  }

  const tone = info?.state === 'online' ? 'bg-green-500' : info?.state === 'error' ? 'bg-red-500'
    : info?.enabled ? 'bg-[var(--duties-accent)]' : 'bg-[var(--duties-tertiary)]';
  return <section aria-label="远程访问" className="mb-4 border border-[var(--duties-border)] p-4">
    <h3 className="mb-2 font-mono text-[0.6rem] uppercase tracking-[0.2em] text-[var(--duties-tertiary)]">远程访问</h3>
    {!info && !error && <div aria-label="正在读取设置" className="h-10 animate-pulse bg-[var(--duties-muted)]" />}
    {info && <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span role="status" className="flex items-center gap-2 text-sm">
          <span aria-hidden="true" className={`h-2 w-2 shrink-0 rounded-full ${tone}`} />
          {label[info.state]}{info.state === 'online' && ` · ${info.clients} 个连接`}
        </span>
        <Button variant={info.enabled ? 'ghost' : 'primary'} disabled={busy || (!info.enabled && !relay.trim())}
          onClick={() => void change(!info.enabled)}>
          {info.enabled ? '停用远程访问' : '启用远程访问'}
        </Button>
      </div>
      <p className="mt-2 text-sm leading-relaxed text-[var(--duties-secondary)]">
        {info.enabled ? '在其他设备的「服务器地址」中粘贴连接地址，使用此实例的账号登录。'
          : '启用后，其他设备可使用此实例的账号登录并管理所有会话。'}
      </p>
      {info.enabled && <div className="mt-3 flex flex-col gap-2 sm:flex-row">
        <input className={`${input} sm:flex-1`} aria-label="实例连接地址" value={info.address} readOnly onFocus={event => event.target.select()} />
        <Button disabled={busy} onClick={async () => {
          try { await navigator.clipboard.writeText(info.address); setCopied(true); setError(''); }
          catch { setError('请选中连接地址并手动复制。'); }
        }}>{copied ? '已复制' : '复制连接地址'}</Button>
      </div>}
      {info.enabled ? <p className="mt-3 break-all font-mono text-xs text-[var(--duties-tertiary)]">中继 · {info.relay}</p> :
        <details className="mt-3 text-xs text-[var(--duties-secondary)]">
          <summary className="cursor-pointer break-all font-mono hover:text-[var(--duties-text)]">中继地址 · {relay || '未填写'}</summary>
          <div className="mt-2 flex flex-col gap-2 sm:flex-row">
            <input className={`${input} sm:flex-1`} aria-label="远程访问中继地址" placeholder={DEFAULT_RELAY} autoComplete="off" spellCheck={false}
              value={relay} onChange={event => setDraft(event.target.value)} disabled={busy} />
            <Button disabled={busy || relay === DEFAULT_RELAY} onClick={() => setDraft(DEFAULT_RELAY)}>恢复默认</Button>
          </div>
        </details>}
    </>}
    {error && <p role="alert" className="mt-2 text-sm text-red-500">{error}</p>}
  </section>;
}
