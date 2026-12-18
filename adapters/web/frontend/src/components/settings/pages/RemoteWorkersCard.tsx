import { useEffect, useState } from 'react';
import { serverAddress } from '../../../api/serverAddress';
import { remoteOrigin, serverOrigin, standalone } from '../../../api/connection';
import { instanceAccess, manageWorker, remoteDevices, type DeviceList, type RemoteDevice, type WorkerAction, type WorkerPolicy } from '../../../api/supervisorClient';
import { Button } from '../../common';

const field = 'h-10 min-w-0 max-w-full border border-[var(--duties-border)] bg-[var(--duties-bg)] px-2 text-sm text-[var(--duties-text)] focus:border-[var(--duties-text)]';
const policies = { session: '按会话启用', global: '全局启用', disabled: '禁用' };
const localPage = typeof location !== 'undefined' && !standalone && !remoteOrigin && ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname);

function EnrollmentKey({ token, close }: { token: string; close: () => void }) {
  const [address, setAddress] = useState(serverOrigin.startsWith('https://') ? serverOrigin : '');
  const [message, setMessage] = useState('');
  useEffect(() => {
    // Only the local instance settings endpoint can suggest an alternate relay address.
    if (!localPage) return;
    let live = true;
    void instanceAccess().then(info => {
      if (live && info.enabled) setAddress(current => current || info.address);
    }).catch(() => {}); // A direct server does not need a relay address.
    return () => { live = false; };
  }, []);

  async function copy(config: boolean) {
    let supervisor: string;
    try { supervisor = config ? serverAddress(address) : ''; }
    catch { setMessage('请填写完整的 HTTPS 直连地址或实例连接地址。'); return; }
    try {
      await navigator.clipboard.writeText(config ? JSON.stringify({ supervisor, token }, null, 2) : token);
      setMessage(config ? '已复制连接配置。' : '已复制密钥。');
    } catch { setMessage('无法访问剪贴板，请手动复制。'); }
  }

  return <div className="space-y-2 bg-[var(--duties-muted)] p-3 text-sm">
    <p>接入密钥只显示这一次。请妥善保存，仅交给可信设备。</p>
    <input aria-label="Worker 接入密钥" className={`${field} w-full font-mono`} readOnly autoComplete="off" spellCheck={false}
      value={token} onFocus={event => event.target.select()} />
    <input aria-label="Worker 连接地址" className={`${field} w-full font-mono`} placeholder="HTTPS 直连地址或实例连接地址"
      value={address} onChange={event => { setAddress(event.target.value); setMessage(''); }} autoComplete="off" spellCheck={false} />
    <div className="flex flex-wrap gap-2">
      <Button onClick={() => copy(false)}>复制密钥</Button>
      <Button onClick={() => copy(true)} disabled={!address.trim()}>复制连接配置</Button>
      <Button onClick={close}>关闭密钥</Button>
    </div>
    {message && <p role="status" className="text-xs">{message}</p>}
  </div>;
}

function DeviceSettings({ worker, manage, busy }: {
  worker: RemoteDevice; manage?: (action: WorkerAction) => void; busy: boolean;
}) {
  const [mode, setMode] = useState(worker.mode);
  const [disabled, setDisabled] = useState(worker.disabled_tools);
  const [limit, setLimit] = useState(String(worker.max_concurrency));
  const editable = manage && !worker.revoked;
  const worker_id = worker.worker_id;
  const save = () => {
    if (mode === 'global' && worker.mode !== mode && !window.confirm('全局启用后，所有继承默认设置的会话都可使用此设备已启用的工具，包括已授权的文件访问。确认启用吗？')) return;
    if (mode === 'disabled' && worker.mode !== mode && !window.confirm('禁用后会断开此设备，并拒绝它重新连接。继续吗？')) return;
    manage?.({ action: 'update', worker_id, revision: worker.revision ?? '', mode, disabled_tools: disabled, max_concurrency: Number(limit) });
  };
  return <div className="space-y-3 pb-4 text-sm">
    <p className="break-all font-mono text-xs text-[var(--duties-secondary)]">
      {[worker_id, worker.legacy && '旧版配置', worker.transport === 'relay' ? '中继' : '直连', worker.platform, worker.version,
        `并发 ${worker.running_calls}/${worker.max_concurrency}`, worker.last_seen_at && `最近在线 ${new Date(worker.last_seen_at).toLocaleString()}`]
        .filter(Boolean).join(' · ')}
    </p>
    {editable && <div className="flex flex-wrap items-center gap-3">
      <label className="flex items-center gap-2">使用策略
        <select className={field} value={mode} disabled={busy} onChange={event => setMode(event.target.value as WorkerPolicy)}>
          {Object.entries(policies).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select>
      </label>
      <label className="flex items-center gap-2">最大并发
        <input type="number" min={1} max={128} className={`${field} w-20`} disabled={busy} value={limit} onChange={event => setLimit(event.target.value)} />
      </label>
    </div>}
    {worker.changes.length > 0 && <details className="text-xs text-[var(--duties-secondary)]">
      <summary className="cursor-pointer">工具变更记录</summary>
      <ul className="mt-2 space-y-1 break-all">{worker.changes.map((change, i) => <li key={i}>{change}</li>)}</ul>
    </details>}
    {editable && !worker.legacy && <p className="text-xs text-[var(--duties-secondary)]">重新注册时，新增或变更的工具默认禁用。请核对定义后再勾选。</p>}
    {worker.tools.map(name => {
      const definition = worker.definitions?.[name];
      return <div key={name} className="flex items-start gap-3">
        <input aria-label={name} type="checkbox" className="mt-1 size-4 shrink-0 accent-[var(--duties-text)]"
          checked={!disabled.includes(name)} disabled={!editable || busy}
          onChange={event => setDisabled(event.target.checked ? disabled.filter(n => n !== name) : [...disabled, name])} />
        {definition ? <details className="min-w-0 flex-1 break-all">
          <summary className="cursor-pointer font-mono">{name}</summary>
          <p className="my-2 whitespace-pre-wrap">{definition.description || '未提供描述'}</p>
          <pre className="max-h-56 overflow-auto bg-[var(--duties-muted)] p-3 text-xs">{JSON.stringify(definition.input_schema, null, 2)}</pre>
        </details> : <span className="min-w-0 break-all font-mono">{name}</span>}
      </div>;
    })}
    {editable && <div className="flex flex-wrap gap-2">
      <Button variant="primary" disabled={busy || !Number.isInteger(Number(limit)) || Number(limit) < 1 || Number(limit) > 128} onClick={save}>保存设备</Button>
      {worker.online && <Button disabled={busy} onClick={() => {
        if (window.confirm('断开将中止正在执行的任务，设备可以自动重连。继续吗？')) manage({ action: 'disconnect', worker_id });
      }}>断开连接</Button>}
      {!worker.legacy && <Button variant="danger" disabled={busy} onClick={() => {
        if (window.confirm(`撤销 ${worker_id} 的凭据后，此设备 ID 不可重新使用。确认撤销吗？`)) manage({ action: 'revoke', worker_id });
      }}>撤销凭据</Button>}
    </div>}
  </div>;
}

export function RemoteWorkersCard() {
  const [list, setList] = useState<DeviceList>();
  const [token, setToken] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [refresh, setRefresh] = useState(0);
  // Older servers may only return the device list, without management settings.
  const canManage = typeof list?.enabled === 'boolean';
  useEffect(() => {
    if (busy) return;
    let live = true;
    let timer: number;
    async function read() {
      try {
        const data = await remoteDevices();
        if (!live) return;
        setList(data);
        setError('');
        timer = window.setTimeout(read, 8000);
      } catch { if (live) setError('无法读取远程设备，请检查服务版本和连接。'); }
    }
    void read();
    return () => { live = false; window.clearTimeout(timer); };
  }, [busy, refresh]);

  async function change(action: WorkerAction) {
    if (busy || !canManage || !list) return;
    if (action.action === 'settings') {
      const global = 'default_mode' in action ? action.default_mode === 'global' : action.enabled && list.default_mode === 'global';
      if (global && !window.confirm('新接入的设备将默认对所有继承默认设置的会话开放。确认使用全局策略吗？')) return;
    }
    if (action.action === 'rotate') {
      if (list.has_key && !window.confirm('重新生成后，旧接入密钥立即失效。已注册的设备不受影响。继续吗？')) return;
      setToken('');
    }
    setBusy(true);
    setMessage('');
    try {
      const result = await manageWorker(action);
      if (result.token) setToken(result.token);
      setMessage(action.action === 'disconnect' ? '已断开连接。' : '已保存。');
    } catch { setMessage('操作失败，请刷新后核对设备状态和设置。'); }
    finally { setBusy(false); }
  }

  return <section aria-label="远程设备" className="mb-4 min-w-0 space-y-3 border border-[var(--duties-border)] p-4 text-sm leading-relaxed">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h3 className="font-mono text-xs tracking-widest text-[var(--duties-tertiary)]">远程设备</h3>
        {list && <p className="mt-1">已注册 {list.workers.length} 台 · {list.workers.filter(w => w.online).length} 台在线</p>}
      </div>
      <Button disabled={busy} onClick={() => setRefresh(n => n + 1)}>刷新设备</Button>
    </div>
    {error && <p role="alert" className="text-red-500">{error}</p>}
    {!list && !error && <div className="h-10 animate-pulse bg-[var(--duties-muted)]" aria-label="正在读取远程设备" />}
    {list && canManage && <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span>允许新设备接入</span>
        <Button role="switch" aria-label="允许新设备接入" aria-checked={!!list.enabled} disabled={busy}
          variant={list.enabled ? 'primary' : 'ghost'} onClick={() => change({ action: 'settings', enabled: !list.enabled })}>
          {list.enabled ? '已开启' : '已关闭'}
        </Button>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <label className="flex w-full flex-wrap items-center justify-between gap-2 sm:w-auto">新设备默认策略
          <select className={field} value={list.default_mode || 'session'} disabled={busy}
            onChange={event => change({ action: 'settings', default_mode: event.target.value === 'global' ? 'global' : 'session' })}>
            <option value="session">按会话启用</option><option value="global">全局启用</option>
          </select>
        </label>
        <Button disabled={busy} onClick={() => change({ action: 'rotate' })}>{list.has_key ? '重置接入密钥' : '生成接入密钥'}</Button>
      </div>
      <p className="text-xs text-[var(--duties-secondary)]">新设备使用服务器地址和接入密钥自行注册。关闭接入不影响已注册设备。</p>
      {token && <EnrollmentKey token={token} close={() => setToken('')} />}
    </>}
    {message && <p role="status">{message}</p>}
    {list && <>
      {!canManage && <p className="text-xs text-[var(--duties-secondary)]">请更新服务器以管理远程设备。</p>}
      {list.workers.map(w => <details key={w.worker_id} className="min-w-0 border-t border-[var(--duties-border)]">
        <summary className="cursor-pointer break-all py-3 hover:text-[var(--duties-secondary)]">
          <strong>{w.worker_name}</strong> · {w.revoked ? '已撤销' : w.online ? '在线' : '离线'}
          <span className="mt-1 block pl-4 text-xs text-[var(--duties-secondary)]">{w.namespace} · {w.tools.length} 个工具 · {policies[w.mode]}</span>
        </summary>
        <DeviceSettings key={w.revision ?? w.worker_id}
          worker={w} manage={canManage ? change : undefined} busy={busy} />
      </details>)}
    </>}
  </section>;
}
