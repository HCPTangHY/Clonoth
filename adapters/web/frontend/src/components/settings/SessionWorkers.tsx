import { useEffect, useState } from 'react';
import { remoteDevices, sessionWorkers, type RemoteDevice, type WorkerOverride } from '../../api/supervisorClient';
import { Button } from '../common';

export function SessionWorkers({ sessionId }: { sessionId: string }) {
  const [devices, setDevices] = useState<RemoteDevice[]>([]);
  const [mode, setMode] = useState<WorkerOverride['mode']>('inherit');
  const [selected, setSelected] = useState<string[]>([]);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    let live = true;
    setLoading(true);
    setError('');
    setSaved(false);
    Promise.all([remoteDevices(), sessionWorkers(sessionId)]).then(([list, override]) => {
      if (!live) return;
      setDevices(list.workers);
      setMode(override.mode);
      setSelected(override.workers);
    }).catch(() => {
      if (live) setError('无法读取会话的设备设置。');
    }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [sessionId, refresh]);

  const available = devices.filter(w => !w.revoked && w.mode !== 'disabled');
  const unavailable = selected.filter(id => !available.some(w => w.worker_id === id));
  const selectedGroups = new Set(devices.filter(w => selected.includes(w.worker_id)).map(w => w.namespace));
  const custom = mode === 'custom';
  const visible = custom ? available : available.filter(w => mode === 'inherit' && w.mode === 'global');

  function select(worker: RemoteDevice, checked: boolean) {
    const others = selected.filter(id => !devices.some(w => w.worker_id === id && w.namespace === worker.namespace));
    setSelected(checked ? [...others, worker.worker_id] : others);
    setSaved(false);
    setError('');
  }

  async function save(next: WorkerOverride['mode']) {
    setSaving(true);
    setSaved(false);
    setError('');
    try {
      const result = await sessionWorkers(sessionId, { mode: next, workers: next === 'custom' ? selected : [] });
      setMode(result.mode);
      setSelected(result.workers);
      setSaved(true);
    } catch { setError('保存失败，请重新读取并确认设备仍可用。'); }
    finally { setSaving(false); }
  }

  if (loading) return <div role="status" className="h-16 animate-pulse bg-[var(--duties-muted)] p-3 text-sm">正在读取设备…</div>;
  return <section aria-label="远程设备设置" className="mt-2 space-y-2 text-xs leading-5">
    {!error && <>
      <select aria-label="会话设备策略" disabled={saving} value={mode}
        className="h-8 w-full border border-[var(--duties-border)] bg-[var(--duties-bg)] px-2 text-xs focus:border-[var(--duties-text)]"
        onChange={event => { setMode(event.target.value as WorkerOverride['mode']); setSaved(false); }}>
        <option value="inherit">继承默认配置</option>
        <option value="custom">仅使用指定设备</option>
        <option value="disabled">全部禁用</option>
      </select>
      <p className="text-xs text-[var(--duties-secondary)]">
        {custom ? '每个命名空间只能选一台，选择同组设备会替换原选择。离线时不会改用其他设备。'
          : mode === 'inherit' ? '使用全局启用的设备。' : '不向本会话提供普通 Remote Worker 工具。'}
        计算机操作仍需单独授权。
      </p>
      {visible.some(w => w.namespace === 'android') && (
        <p className="text-xs text-[var(--duties-secondary)]">Android 0.2.6 起，手机连接时授权文件共享，启用该手机的会话在锁屏时也可访问文件。旧版请在手机上核对会话 ID：<span className="break-all font-mono">{sessionId}</span></p>
      )}
      {mode !== 'disabled' && !visible.length && <p className="text-xs">暂无可用设备。</p>}
      {visible.map(w => <label key={w.worker_id} className="flex min-w-0 items-center gap-2 bg-[var(--duties-muted)] p-2">
        {custom && <input type="checkbox" className="size-4 shrink-0 accent-[var(--duties-text)]"
          disabled={saving || (selected.length >= 128 && !selectedGroups.has(w.namespace))}
          checked={selected.includes(w.worker_id)} onChange={event => select(w, event.target.checked)} />}
        <span className="min-w-0 flex-1 break-all">{w.worker_name}
          <span className="block font-mono text-xs text-[var(--duties-secondary)]">{w.namespace} · {w.worker_id}</span>
        </span>
        <span className="shrink-0 text-xs">{w.online ? '在线' : '离线'}</span>
      </label>)}
      {custom && unavailable.map(id => <label key={id} className="flex items-center gap-2 break-all">
        <input type="checkbox" className="size-4 shrink-0 accent-[var(--duties-text)]" checked disabled={saving}
          onChange={() => { setSelected(selected.filter(key => key !== id)); setSaved(false); }} />
        {id} 已不可用，请取消勾选。
      </label>)}
      <div className="flex flex-wrap gap-1">
        <Button compact variant="primary" disabled={saving || (custom && (!selected.length || unavailable.length > 0))} onClick={() => save(mode)}>
          {saving ? '保存中…' : '保存设备设置'}
        </Button>
        {mode !== 'inherit' && <Button compact disabled={saving} onClick={() => save('inherit')}>恢复默认</Button>}
      </div>
      {saved && <p role="status" className="text-xs">已保存。请在新任务中使用所选设备。</p>}
    </>}
    {error && <div className="flex flex-wrap items-center gap-2"><p role="alert">{error}</p>
      <Button compact onClick={() => setRefresh(value => value + 1)}>重新读取</Button></div>}
  </section>;
}
