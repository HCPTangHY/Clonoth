// [2026-06-01] General settings page split from the legacy SettingsPanel.
// Why: the settings view now renders one focused page at a time. How: this page
// owns only connection status and admin-token authentication UI. Purpose: changing
// authentication no longer requires editing App.tsx or unrelated settings pages.
import { useEffect, useState } from 'react';

import { checkAdminAuth, getModelConfig, getNodes } from '../../../api/supervisorClient';
import { android, androidCall, androidSend } from '../../../api/android';
import { remoteOrigin, serverOrigin, standalone } from '../../../api/connection';
import { InstanceAccessCard } from './InstanceAccessCard';
import { RemoteWorkersCard } from './RemoteWorkersCard';
import { ServerPicker } from '../../auth/ServerPicker';
import { useChatStore } from '../../../store/chatStore';
import { desktopEnabled, nativeNotices, setNotificationsEnabled } from '../../../store/notifications';
import { useSettingsStore } from '../../../store/settingsStore';
import { Button } from '../../common';

function PhoneWorkerSettings() {
  const [status, setStatus] = useState('正在读取…');
  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function read() {
      try { setStatus(await androidCall('workerStatus', '', {}, controller.signal)); }
      catch { if (!controller.signal.aborted) setStatus('无法读取状态'); }
      if (!controller.signal.aborted) timer = window.setTimeout(read, 4000);
    }
    void read();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, []);
  return <section aria-label="本机 Worker" className="mb-4 space-y-2 border border-[var(--duties-border)] p-4 text-sm">
    <h3 className="font-mono text-xs tracking-widest text-[var(--duties-tertiary)]">本机 Worker</h3>
    <p className="leading-relaxed text-[var(--duties-secondary)]">将这部手机作为远程设备接入 Clonoth。</p>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <span role="status">{status}</span>
      <Button onClick={() => androidSend('workerSettings', '')}>配置 Worker</Button>
    </div>
  </section>;
}

function NotificationSettings() {
  const [enabled, setEnabled] = useState(desktopEnabled);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const supported = android || (window.isSecureContext && typeof Notification !== 'undefined');
  const denied = !android && supported && Notification.permission === 'denied';
  const label = android ? '系统通知' : '浏览器通知';
  const toggle = async () => {
    setBusy(true);
    setError('');
    try {
      if (!await setNotificationsEnabled(!enabled)) {
        setError(android ? '请在系统设置中允许 Clonoth 发送通知。' : '未获得通知权限，可在浏览器的网站设置中允许通知。');
        return;
      }
      setEnabled(!enabled);
    } catch { setError('无法保存通知设置，请检查浏览器权限。'); }
    finally { setBusy(false); }
  };
  return (
    <div className="mb-4 flex items-center justify-between gap-4 border border-[var(--duties-border)] p-4">
      <div>
        <h3 className="mb-2 font-mono text-xs tracking-widest text-[var(--duties-tertiary)]">{nativeNotices ? '桌面应用' : label}</h3>
        <p className="text-sm leading-relaxed" role="status">
          {nativeNotices ? '请在桌面设置中管理后台通知和任务栏提醒。'
            : !supported ? '此环境不支持系统通知，请使用支持通知的浏览器和 HTTPS。'
            : denied ? '浏览器已禁止通知，可在网站设置中允许。'
            : error || (android ? '仅在后台连接仍然有效时提醒。系统暂停应用后，返回时同步未读消息。' : '仅在网页处于后台时提醒，不显示消息正文。')}
        </p>
      </div>
      {/* desktop.js locates this button by aria-label and inserts its own settings action. */}
      <Button hidden={nativeNotices} role="switch" aria-label={label} aria-checked={enabled} disabled={nativeNotices || !supported || denied || busy}
        className="shrink-0" variant={enabled ? 'primary' : 'ghost'} onClick={toggle}>
        {enabled ? '已开启' : '已关闭'}
      </Button>
    </div>
  );
}

export const GeneralSettingsPage = () => {
  const {
    adminToken,
    isAuthenticated,
    isConnected,
    setAdminToken,
    setAuthenticated,
    setAvailableNodes,
    setModelConfig,
  } = useSettingsStore();
  const [tokenInput, setTokenInput] = useState(adminToken || '');
  const [authError, setAuthError] = useState('');
  const [authLoading, setAuthLoading] = useState(false);

  const loadAdminData = async (token: string) => {
    // [2026-06-01] Keep successful login side effects together.
    // Why: nodes and global model config are admin-protected data used by other
    // settings pages. How: refresh both caches after a token is verified. Purpose:
    // navigating to Node or Model settings does not require another login action.
    try {
      const nodes = await getNodes(token);
      setAvailableNodes(nodes);
    } catch { /* keep existing cached nodes if refresh fails */ }
    try {
      const cfg = await getModelConfig(token);
      setModelConfig(cfg);
    } catch { /* keep existing cached model config if refresh fails */ }
  };

  useEffect(() => {
    // [2026-06-01] Reuse a saved admin token when the settings page is opened.
    // Why: users can land on settings after LoginPage or after a page reload. How:
    // verify the stored token only when authentication is not already confirmed.
    // Purpose: the settings page remains self-contained without owning the login gate.
    if (!adminToken || isAuthenticated) return;
    checkAdminAuth(adminToken).then(async (ok) => {
      if (ok === null) return;
      setAuthenticated(ok);
      if (ok) await loadAdminData(adminToken);
    });
  }, [adminToken, isAuthenticated, setAuthenticated]);

  const handleAuth = async () => {
    setAuthError('');
    const token = tokenInput.trim();
    if (!token) { setAuthError('请输入令牌'); return; }
    setAuthLoading(true);
    const ok = await checkAdminAuth(token);
    setAuthLoading(false);
    if (ok) {
      try { await setAdminToken(token); }
      catch { setAuthError('无法保存凭据，请检查设备存储。'); return; }
      setAuthenticated(true);
      await loadAdminData(token);
    } else {
      setAuthError(ok === null ? '无法连接服务器，请稍后重试。' : '令牌无效');
    }
  };

  const handleLogout = async () => {
    // [2026-06-01] Logout clears admin-only caches with the token.
    // Why: node and model lists are protected data and should not remain visible
    // after authentication is removed. How: reset token, auth flag, nodes, and model
    // config together. Purpose: later settings pages correctly show the login need.
    // Unmounting the authenticated UI closes all panel ports and aborts pending requests.
    // [2026-10-02] 登出必须整体复位 chat store，而不是只停事件泵。
    // Why: stopEventPump() 只断开 socket 与定时器，chatStore 的 startupLoaded 仍是
    // true，登录后 MainApp 重新挂载时 loadStartup() 被直接短路 —— 会话列表与
    // 私有缓存（messages/childSessionMessages/childNodes/contextUsage）都停留在
    // 上一个账号的状态，且事件流再也不会启动（页面看起来“登录了但完全不刷新”）。
    // How: 复用 chatStore.resetState()：它内部 stopEventPump + resetEventPumpState、
    // 清空会话/子会话/工具/审批等私有缓存，并把 startupLoaded 复位为 false。
    // Purpose: 重新登录后 MainApp 的 loadStartup() 会重新拉会话列表并通过
    // startEventPump() 建立一条新的 socket + children 轮询（旧定时器已在
    // resetState 里清掉，不会重复创建）。
    try { await setAdminToken(null); }
    catch { window.alert('无法清除登录凭据，请检查设备存储后重试。'); return; }
    useChatStore.getState().resetState();
    setAuthenticated(false);
    setModelConfig(null);
    setTokenInput('');
  };

  return (
    <section className="mx-auto flex h-full max-w-3xl flex-col overflow-y-auto p-4 sm:p-6">
      <div className="mb-5">
        <p className="font-mono text-[0.6rem] uppercase tracking-[0.22em] text-[var(--duties-tertiary)]">设置</p>
        <h2 className="mt-1 font-mono text-xl font-semibold tracking-[-0.04em]">通用</h2>
        <p className="mt-2 max-w-xl text-sm text-[var(--duties-secondary)]">管理调度器连接和管理员访问。</p>
      </div>

      {serverOrigin.startsWith('http:') && (
        <p className="mb-4 text-sm text-[var(--duties-secondary)]" role="note">
          当前使用 HTTP，连接未加密。可用于本地部署；通过不可信网络访问时请使用 HTTPS。
        </p>
      )}
      <div className="mb-4 border border-[var(--duties-border)] p-4">
        <p className="mb-2 font-mono text-[0.6rem] uppercase tracking-[0.2em] text-[var(--duties-tertiary)]">连接</p>
        <div className="flex items-center gap-2 text-sm">
          <span className={`inline-block h-2 w-2 rounded-full ${isConnected ? 'bg-green-500' : 'bg-red-500'}`} />
          <span>{isConnected ? '调度器已连接' : '已断开'}</span>
        </div>
        <ServerPicker inSettings />
      </div>

      {!standalone && !remoteOrigin && ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname) && <InstanceAccessCard />}
      {isAuthenticated && <RemoteWorkersCard />}
      {android && <PhoneWorkerSettings />}
      <NotificationSettings />
      <div className="border border-[var(--duties-border)] p-4">
        <p className="mb-3 font-mono text-[0.6rem] uppercase tracking-[0.2em] text-[var(--duties-tertiary)]">管理员令牌</p>
        {isAuthenticated ? (
          <div>
            <div className="mb-3 flex items-center gap-2 text-sm">
              <span className="inline-block h-2 w-2 rounded-full bg-green-500" />
              <span>已认证</span>
            </div>
            <Button onClick={handleLogout} variant="ghost">退出登录</Button>
          </div>
        ) : (
          <div className="max-w-md">
            <input
              className="mb-2 w-full border border-[var(--duties-border)] bg-transparent px-3 py-2 font-mono text-sm text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]"
              onChange={e => setTokenInput(e.target.value)}
              onKeyDown={e => e.key === 'Enter' && handleAuth()}
              placeholder="输入管理员令牌..."
              type="password"
              value={tokenInput}
            />
            {authError && <p className="mb-2 text-xs text-red-500">{authError}</p>}
            <Button disabled={authLoading} onClick={handleAuth} variant="primary">
              {authLoading ? '验证中...' : '登录'}
            </Button>
          </div>
        )}
      </div>
    </section>
  );
};
