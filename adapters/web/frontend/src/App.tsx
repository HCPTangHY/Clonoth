// [2026-05-16] Full app: login gate and chat layout.
// [2026-05-31] Step 3 switches MainApp to the reducer-backed V2 chat path.
// Why: the new message model owns streaming, tools, and event history in one store.
// How: use ChatInput, MessageList, and EventLogPanel through viewRegistry. Purpose:
// leave old files available as fallback while the active application uses V2 data.
// [2026-06-01] MainApp now selects shell content through viewRegistry.
// Why: settings mode replaces the left and center columns and should not be encoded
// as App-level modal/right-panel conditionals. How: build one AppViewContext, choose
// viewRegistry[viewMode], and pass the resolved slots to AppLayout. Purpose: App.tsx
// remains a small composition root instead of a business-routing file.
import { useEffect } from 'react';

import { checkHealth, disconnectGlobalWS, needsSocketRecovery, resetConversation } from './api/supervisorClient';
import { android } from './api/android';
import { startEventPump } from './store/eventPump';
import { LoginPage } from './components/auth/LoginPage';
import { desktopWindowId, needsServer, remoteOrigin, tokenKey } from './api/connection';
import { isInstance } from './api/instance';
import { reportWindowContext } from './store/desktopWindow';
import { ServerPicker } from './components/auth/ServerPicker';
import { AppLayout } from './components/layout';
import { ChildGroupsProvider } from './components/plugins/ChildGroups';
import { PluginStyles } from './components/plugins/PluginStyles';
import { SetupWizard } from './components/setup/SetupWizard';
import { useChat } from './hooks/useChat';
import { useChatStore } from './store/chatStore';
import { isReadOnlyChild } from './store/chatTypes';
import { reconcileNotifications, unreadCount } from './store/notifications';
import { usePluginsStore } from './store/pluginsStore';

import { ActionNotice } from './components/plugins/SessionActions';
import { useSettingsStore } from './store/settingsStore';
import { useViewStore } from './store/viewStore';
import type { Attachment } from './types';
import { viewRegistry, type AppViewContext } from './views/viewRegistry';

const MainApp = () => {
  const {
    conversations, activeConversationId, activeConversation, messages, isGenerating,
    selectConversation, createConversation, deleteConversation, renameConversation, sendMessage, cancelCurrentTask,
  } = useChat();
  // [2026-05-31] MessageList needs the normalized tool table beside ordered
  // messages. Why: tool blocks store stable tool ids, not full tool objects. How:
  // subscribe to toolExecutionsById directly from chatStore. Purpose: preserve the
  // reducer-owned data model without reintroducing legacy streamPreview state.
  const attentionCount = useChatStore(unreadCount);
  useEffect(reportWindowContext, [activeConversation?.sessionId]);
  useEffect(() => {
    const title = document.title;
    if (attentionCount) document.title = `(${attentionCount}) ${title}`;
    return () => { document.title = title; };
  }, [attentionCount]);
  const toolsById = useChatStore((state) => state.toolExecutionsById);
  const viewingChildSessionId = useChatStore((state) => state.viewingChildSessionId);
  const readOnlyChild = useChatStore(isReadOnlyChild);
  const childNodes = useChatStore((state) => state.childNodes);
  const exitChildSession = useChatStore((state) => state.exitChildSession);
  const { pendingProviderOverride, setPendingProviderOverride } = useSettingsStore();
  const viewMode = useViewStore(state => state.viewMode);
  // [AutoC 2026-08-26] 订阅 panelOverlay：overlay 开关必须立即反映到布局。
  // 此前 viewRegistry.rightOverlay 用 getState() 命令式读取，没有任何订阅者，
  // 关闭面板要等到下一个无关 store 事件（空闲时最坏 10 秒健康检查）才生效，
  // 表现为「从面板返回仪表盘很慢」。这里订阅后，App 在 overlay 变化时立即重渲染。
  const panelOverlay = useViewStore(state => state.panelOverlay);
  // [AutoC 2026-08-28] 订阅 activeSettingsTab：设置视图的右栏随页签类型增减
  // （插件 iframe 页签无右栏）。viewRegistry.rightTop 用 getState() 命令式读取，
  // 不订阅的话切页签要等下一个无关 store 事件才重渲染，右栏残留或延迟消失。
  const activeSettingsTab = useViewStore(state => state.activeSettingsTab);
  // [AutoC 2026-08-28] 订阅插件编辑器目标：列表 iframe postMessage 打开编辑器
  // 后，右栏必须在本次状态变化中立即渲染（与 panelOverlay 同类响应性修复）。
  const pluginEditorTarget = usePluginsStore(state => state.pluginEditorTarget);
  void pluginEditorTarget;

  const viewingChildNode = viewingChildSessionId ? childNodes[viewingChildSessionId] : undefined;
  const activeSessionId = viewingChildSessionId || activeConversation?.sessionId || '';
  // [2026-06-03] Why: child-session navigation renders a different chat stream while
  // the parent conversation remains selected. How: replace the header title with a
  // child label when viewingChildSessionId is set. Purpose: users can see they are
  // inspecting a child node and can return to the parent.
  const activeTitle = viewingChildSessionId
    ? (viewingChildNode?.nodeId ? `子节点: ${viewingChildNode.nodeId}` : `临时会话: ${viewingChildSessionId.slice(0, 8)}`)
    : activeConversation?.title || '未选择对话';

  // [2026-05-31] Startup loading now belongs to chatStore. Why: the canonical store
  // hydrates ConversationMeta and structured history through reducer-shaped data.
  // How: call loadStartup once from the store singleton. Purpose: avoid mounting the
  // legacy startup loader and its old message accumulator.
  // [2026-10-02] 契约：loadStartup 内部用 startupLoaded 一次性门闩，并负责调用
  // startEventPump。MainApp 只在已登录时挂载（登录门在下方 App 里），所以“登出 ->
  // 重新登录”必须让 chatStore 回到未启动状态，否则这里被短路、事件流永不启动。
  // 复位统一由 GeneralSettingsPage 的 handleLogout 调用 chatStore.resetState()
  // 完成（停泵 + 清私有会话缓存 + startupLoaded=false）；MainApp 不重复建 socket。
  useEffect(() => {
    useChatStore.getState().loadStartup();
    const loginRequired = () => {
      useChatStore.getState().resetState();
      // LoginPage checks the currently stored token again in case another
      // desktop window renewed the account while this request was in flight.
      useSettingsStore.getState().setAuthenticated(false);
    };
    if (!isInstance(remoteOrigin)) return;
    window.addEventListener('clonoth:instance-login-required', loginRequired);
    return () => window.removeEventListener('clonoth:instance-login-required', loginRequired);
  }, []);

  // [AutoC 2026-08-22] Plugin manifest: panels/slots/styles all come from the
  // backend plugin list. Why: the web adapter is one consumer of what plugins
  // declare; it holds no plugin state of its own. How: one startup fetch after
  // the chat store begins loading. Purpose: plugin UI appears without any build step.
  useEffect(() => {
    void usePluginsStore.getState().refresh();
  }, []);

  // [2026-06-01] Health check runs at App level so every registered view can show
  // the same connection status. Why: settings mode no longer mounts the legacy
  // SettingsPanel. How: update settingsStore.isConnected on an interval. Purpose:
  // Sidebar and SettingsSidebar share a current Supervisor health indicator.
  const { setConnected } = useSettingsStore();
  useEffect(() => {
    let failures = 0;
    let active = true;
    let checking = false;
    const recoverSocket = () => {
      if (document.hidden || !useSettingsStore.getState().isAuthenticated || !needsSocketRecovery()) return;
      disconnectGlobalWS();
      useChatStore.setState({ connectionStatus: 'reconnecting' });
      startEventPump(useChatStore.setState, useChatStore.getState);
    };
    const check = async () => {
      if (checking) return;
      checking = true;
      try {
        await checkHealth(AbortSignal.timeout(5000));
        failures = 0;
        if (active) setConnected(true);
      } catch {
        if (active && ++failures >= 3) setConnected(false);
      } finally {
        checking = false;
      }
    };
    const syncSidebar = () => {
      if (document.hidden || !useSettingsStore.getState().isAuthenticated
          || useChatStore.getState().connectionStatus === 'idle') return;
      void reconcileNotifications(useChatStore.setState, useChatStore.getState, 'sidebar');
    };
    const resume = () => {
      if (document.hidden || !useSettingsStore.getState().isAuthenticated) return;
      void check();
      syncSidebar();
      // Android also resumes after a dialog or a brief app switch. Only a
      // missing, closed or stale stream needs history reconciliation.
      recoverSocket();
    };
    void check();
    const iv = setInterval(() => {
      if (android && document.hidden) return;
      void check();
      syncSidebar();
      // A suspended WebView can report OPEN even after the network changed.
      if (android && useChatStore.getState().connectionStatus === 'open') recoverSocket();
    }, 10000);
    document.addEventListener('visibilitychange', resume);
    window.addEventListener('online', resume);
    window.addEventListener('focus', resume);
    return () => {
      active = false;
      clearInterval(iv);
      document.removeEventListener('visibilitychange', resume);
      window.removeEventListener('online', resume);
      window.removeEventListener('focus', resume);
    };
  }, [setConnected]);

  const handleSend = async (text: string, attachments?: Attachment[], onUploaded?: () => void) => {
    // [2026-06-16] Pass the welcome-page model selection so the backend applies it
    // during session creation, before the first task runs.
    const override = pendingProviderOverride && Object.keys(pendingProviderOverride).length > 0
      ? pendingProviderOverride
      : null;
    await sendMessage(text, attachments, undefined, override, onUploaded);
    if (override && useSettingsStore.getState().pendingProviderOverride === override) setPendingProviderOverride(null);
  };

  const handleReset = async () => {
    if (!activeConversationId) return;
    const convKey = `web:${activeConversationId}`;
    try { await resetConversation(convKey); } catch { /* ignore reset failures in the shell */ }
  };

  const view = viewRegistry[viewMode];
  // panelOverlay 在上面订阅，这里引用一次避免 lint 报未使用；
  // viewRegistry 槽位内的 getState() 读取会在本次重渲染中拿到新值。
  void panelOverlay;
  const viewContext: AppViewContext = {
    sessionId: activeSessionId,
    title: activeTitle,
    conversations,
    activeConversationId,
    messages,
    toolsById,
    isGenerating,
    viewingChildSessionId,
    readOnlyChild,
    viewingChildNodeId: viewingChildNode?.nodeId,
    onExitChildSession: exitChildSession,
    onCreateConversation: createConversation,
    onSelectConversation: selectConversation,
    onDeleteConversation: deleteConversation,
    onSendMessage: handleSend,
    onTitleChange: activeConversationId
      ? (newTitle: string) => renameConversation(activeConversationId, newTitle)
      : undefined,
  };

  return (
    <ChildGroupsProvider>
      {/* [AutoC 2026-08-22] Style-tier plugin contributions render as synced
          <style> tags; null component keeps it out of layout flow. */}
      <PluginStyles />
      <ActionNotice />
      <AppLayout
        attentionCount={attentionCount}
        composer={view.composer?.(viewContext)}
        header={view.header(viewContext)}
        mainTop={view.mainTop?.(viewContext)}
        logPanel={view.rightBottom?.(viewContext)}
        rightOverlay={view.rightOverlay?.(viewContext)}
        rightPanel={view.rightTop?.(viewContext)}
        sidebar={view.sidebar(viewContext)}
      >
        {view.main(viewContext)}
      </AppLayout>
    </ChildGroupsProvider>
  );
};

const App = () => {
  const { isAuthenticated, needsSetup, sessionWorkspaceName } = useSettingsStore();
  useEffect(reportWindowContext, [isAuthenticated, sessionWorkspaceName]);
  useEffect(() => {
    if (!desktopWindowId) return;
    const syncLogin = () => {
      // Read the latest value in case several storage events arrived together.
      const token = localStorage.getItem(tokenKey);
      if (useSettingsStore.getState().adminToken === token) return;
      useChatStore.getState().resetState();
      // Never write the changed token back. Stop downloads and clear the old
      // account immediately, then let LoginPage verify the new token on load.
      useSettingsStore.setState({ ...useSettingsStore.getInitialState(), adminToken: token });
      reportWindowContext();
      window.location.reload();
    };
    const onStorage = (event: StorageEvent) => {
      if (event.storageArea === localStorage && (event.key === tokenKey || event.key === null)) syncLogin();
    };
    window.addEventListener('storage', onStorage);
    syncLogin();
    return () => window.removeEventListener('storage', onStorage);
  }, []);
  if (needsServer) return (
    <main className="flex h-dvh items-start justify-center overflow-y-auto bg-[var(--duties-bg)] p-4 text-[var(--duties-text)]">
      <section className="my-auto w-full max-w-md border border-[var(--duties-border)] bg-[var(--duties-panel)] p-6">
        <h1 className="flex items-center gap-3 font-mono text-xl font-semibold tracking-[-0.04em]">
          <img alt="" className="h-11 w-11 rounded-lg" src={`${import.meta.env.BASE_URL}logo-sm.jpg`} />
          Clonoth
        </h1>
        <ServerPicker />
      </section>
    </main>
  );
  if (!isAuthenticated) return <LoginPage />;
  if (needsSetup) return <SetupWizard />;
  return <MainApp />;
};

export default App;
