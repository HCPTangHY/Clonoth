// [2026-05-17] Header: node display from backend (source of truth).
// [2026-05-31] Step 3 renames the activity prop from isTyping to isGenerating.
// Why: V2 no longer has typingConversationId or streamPreview state. How: the header
// consumes the store-level generation flag directly. Purpose: keep cancel/reset UI
// aligned with the reducer-backed chat flow.
import { useEffect, useState } from 'react';

import { getAppConfig, getNodes, getSessionWorkspace, regenerateSessionTitle } from '../../api/supervisorClient';
import { usePluginsStore } from '../../store/pluginsStore';
import { refreshActiveNode, useSettingsStore } from '../../store/settingsStore';
import { useViewStore } from '../../store/viewStore';
import { Button, Icon, Modal } from '../common';
import { useChildGroups } from '../plugins/ChildGroups';
import { PluginSlotHost } from '../plugins/PluginSlotHost';
import { SessionConfigModal } from '../settings/SessionConfigModal';

interface HeaderProps {
  title: string;
  sessionId: string;
  isGenerating: boolean;
  onTitleChange?: (newTitle: string) => Promise<void>;
  viewingChildNodeId?: string;
  onExitChildSession?: () => void;
}

function TitleEditor({ title, sessionId, save, close }: {
  title: string; sessionId: string; save: (value: string) => Promise<void>; close: () => void;
}) {
  const canGenerate = usePluginsStore(s => s.plugins.some(plugin => plugin.name === 'session_title'));
  // Follow incoming titles until the user starts editing. An unrelated WS update must not discard their draft.
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState<'save' | 'generate' | null>(null);
  const [error, setError] = useState('');
  const [submitted, setSubmitted] = useState(false);
  const value = draft ?? title;
  const trimmed = value.trim();
  const tooLong = [...trimmed].length > 120;
  const submit = async (action: 'save' | 'generate') => {
    if (busy) return;
    setBusy(action);
    setError('');
    try {
      if (action === 'save') {
        await save(trimmed);
        close();
      } else {
        setDraft(null);
        await regenerateSessionTitle(sessionId);
        setSubmitted(true);
      }
    } catch (err) {
      setError(`${action === 'save' ? '保存' : '提交'}失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(null);
    }
  };

  return (
    <Modal open title="编辑对话标题" maxWidth="max-w-sm" onClose={() => { if (!busy) close(); }}>
      <form className="space-y-3 p-4" onSubmit={event => {
        event.preventDefault();
        if (trimmed && !tooLong && trimmed !== title) void submit('save');
      }}>
        <input autoFocus aria-label="对话标题" value={value} disabled={!!busy} aria-invalid={tooLong}
          className="w-full rounded-none border border-[var(--duties-border)] bg-[var(--duties-bg)] px-3 py-2 text-sm outline-none focus:border-[var(--duties-text)]"
          onChange={event => { setDraft(event.target.value); setError(''); }} />
        {tooLong || error ? <p role="alert" className="break-words text-xs text-[var(--duties-text)]">{tooLong ? '标题不能超过 120 个字符。' : error}</p>
          : submitted && <p role="status" className="text-xs text-[var(--duties-secondary)]">已提交生成任务。生成后会自动更新标题。</p>}
        <div className="flex flex-wrap justify-end gap-2">
          {canGenerate && <Button compact className="mr-auto gap-1" disabled={!!busy || submitted || value !== title}
            title="根据已有对话重新生成标题" onClick={() => void submit('generate')}>
            <Icon name="refresh" size={14} />{busy === 'generate' ? '提交中…' : '重新生成'}
          </Button>}
          <Button compact disabled={!!busy} onClick={close}>{submitted ? '关闭' : '取消'}</Button>
          <Button compact type="submit" variant="primary" disabled={!!busy || !trimmed || tooLong || trimmed === title}>
            {busy === 'save' ? '保存中…' : '保存'}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

export const Header = ({ title: sessionTitle, sessionId, isGenerating, onTitleChange, viewingChildNodeId, onExitChildSession }: HeaderProps) => {
  const {
    adminToken, availableNodes, activeNodeId, pendingEntryNodeId, entryNodeId, activeEffectiveModel,
    setActiveNode, setGlobalConfig, setAvailableNodes,
    sessionWorkspaceName: workspaceName, setSessionWorkspaceName: setWorkspaceName,
  } = useSettingsStore();
  const { claimed, bySession } = useChildGroups();
  const title = claimed.get(sessionId) || sessionTitle;
  const childGroupIds = bySession.get(sessionId)?.map(group => group.id);
  const hasSession = sessionId && sessionId !== 'no-session';
  const displayNodeId = hasSession ? activeNodeId : pendingEntryNodeId || entryNodeId;
  const activeNode = availableNodes.find(n => n.id === displayNodeId);
  const [configModalFocus, setConfigModalFocus] = useState<'node' | 'model' | 'workspace' | 'title' | null>(null);
  const editTitle = hasSession && !viewingChildNodeId ? onTitleChange : undefined;
  // [AutoC 2026-08-27] Standalone panel entries come from the unified registry
  // (host built-ins may declare standalone too; today only plugins do).
  const pluginPanels = usePluginsStore((s) => s.standalonePanels);

  useEffect(() => { setConfigModalFocus(focus => focus === 'title' ? null : focus); }, [sessionId]);

  // 后端 /active_node 返回已解析的有效模型；Header 不再自行拼 fallback。
  const nodeLabel = activeNode?.name || displayNodeId || '选择节点';
  const displayModel = (hasSession && activeEffectiveModel) || '(默认)';

  const openSessionConfigModal = (focus: 'node' | 'model' | 'workspace' | 'title') => {
    setConfigModalFocus(focus);
  };

  // Fetch active node from backend when sessionId changes — backend is source of truth
  useEffect(() => {
    if (!sessionId || sessionId === 'no-session') return;
    void refreshActiveNode(sessionId).catch(() => {});
    return () => setActiveNode('');
  }, [sessionId, setActiveNode]);

  // Fetch global config once
  useEffect(() => {
    getAppConfig()
      .then(r => setGlobalConfig(r.openai?.model || '', r.openai?.base_url || '', r.provider_models || {}))
      .catch(() => {});
  }, [setGlobalConfig]);

  // Load nodes if needed
  useEffect(() => {
    if (availableNodes.length > 0 || !adminToken) return;
    getNodes(adminToken)
      .then(nodes => setAvailableNodes(nodes))
      .catch(() => {});
  }, [adminToken, availableNodes.length, setAvailableNodes]);

  // Fetch session workspace name for the header badge
  useEffect(() => {
    setWorkspaceName('');
    if (!sessionId || sessionId === 'no-session' || !adminToken) return;
    let current = true;
    void getSessionWorkspace(sessionId, adminToken)
      .then(ws => { if (current) setWorkspaceName(ws?.name || ''); })
      .catch(() => {});
    return () => { current = false; };
  }, [sessionId, adminToken, setWorkspaceName]);

  return (
    <>
      <header className="px-3 py-2 sm:px-4 sm:py-3">
      <div className="mx-auto flex max-w-3xl items-center justify-between gap-2">
        {/* Left: title + badges */}
        <div className="min-w-0 flex-1">
          {/* [2026-06-03] Why: the child-view title is derived from childNodes and
              should not edit the parent conversation title. How: disable the title
              click affordance while viewingChildNodeId is present. Purpose: the
              title editor remains scoped to parent conversations only. */}
          <div className="flex items-center gap-2">
            <h2 className="min-w-0 truncate font-mono text-sm font-semibold tracking-[-0.03em]">
              {editTitle ? <button type="button" aria-haspopup="dialog" aria-label={`编辑对话标题：${title}`} title="点击编辑标题"
                className="block max-w-full truncate transition-colors hover:text-[var(--duties-text)] focus-visible:underline active:text-[var(--duties-text)]"
                onClick={() => openSessionConfigModal('title')}>{title}</button> : title}
            </h2>
            <span
              className="inline-flex max-w-[45%] shrink-0 cursor-pointer items-center gap-0.5 border border-[var(--duties-border)] px-1.5 py-0.5 font-mono text-[0.55rem] text-[var(--duties-tertiary)] transition-colors hover:border-[var(--duties-text)] hover:text-[var(--duties-text)]"
              onClick={() => {
                if (workspaceName) {
                  const { panelOverlay, setPanelOverlay } = useViewStore.getState();
                  const { setRightPanelOpen } = useSettingsStore.getState();
                  if (panelOverlay.right === 'files') {
                    setPanelOverlay('right', null);
                  } else {
                    setPanelOverlay('right', 'files');
                    setRightPanelOpen(true);
                  }
                } else {
                  openSessionConfigModal('workspace');
                }
              }}
              onContextMenu={(e) => {
                e.preventDefault();
                openSessionConfigModal('workspace');
              }}
              title={workspaceName ? '左键打开文件树 · 右键编辑工作区' : '设置工作区'}
            >
              <Icon name="folder" size={11} className="shrink-0" />
              <span className="truncate">{workspaceName || '设置工作区'}</span>
            </span>
          </div>
          {/* Keep the original two-line height; button padding extends into the gutter. */}
          <div role="group" aria-label="会话配置"
            className="mt-1 flex w-fit max-w-full items-center font-mono text-[0.6rem] text-[var(--duties-tertiary)]">
            <button type="button" aria-haspopup="dialog" title={`会话配置 · 节点：${nodeLabel}`} aria-label={`会话配置 · 节点：${nodeLabel}`}
              className="-mt-1 -mb-1.5 flex min-w-0 items-center gap-0.5 pt-1 pr-1 pb-1.5 transition-colors hover:text-[var(--duties-text)] focus-visible:ring-2 active:text-[var(--duties-text)]"
              onClick={() => openSessionConfigModal('node')}>
              <Icon name="hub" size={12} className="shrink-0" />
              <span className="truncate">{nodeLabel}</span>
            </button>
            <span aria-hidden="true" className="shrink-0 text-[var(--duties-border)]">/</span>
            <button type="button" aria-haspopup="dialog" title={`会话配置 · 模型：${displayModel}`} aria-label={`会话配置 · 模型：${displayModel}`}
              className="-mt-1 -mb-1.5 flex min-w-0 items-center gap-0.5 pt-1 pb-1.5 pl-1 transition-colors hover:text-[var(--duties-text)] focus-visible:ring-2 active:text-[var(--duties-text)]"
              onClick={() => openSessionConfigModal('model')}>
              <Icon name="model_training" size={12} className="shrink-0" />
              <span className="truncate">{displayModel}</span>
              <Icon name="expand_more" size={12} className="shrink-0" />
            </button>
          </div>
        </div>

        {/* Right: action buttons */}
        <div className="flex items-center gap-2 empty:hidden">
          {viewingChildNodeId && onExitChildSession && (
            <Button className="h-7 px-2 text-[0.6rem]" onClick={onExitChildSession} variant="ghost">
              {/* [2026-06-03] Why: child-session view temporarily replaces the parent
                  message list. How: show an explicit return action in the header.
                  Purpose: users can leave the child stream without selecting the parent
                  conversation again from the sidebar. */}
              <Icon name="arrow_back" size={14} /> 返回父会话
            </Button>
          )}

          {/* [AutoC 2026-08-22] Plugin panel entries — one button per declared panel,
              toggling the same overlay channel the workspace file tree uses. */}
          {pluginPanels.map((panel) => (
            <button
              key={panel.key}
              className="inline-flex h-7 shrink-0 items-center gap-1 px-2 font-mono text-[0.6rem] text-[var(--duties-secondary)] transition-colors hover:text-[var(--duties-text)]"
              onClick={() => {
                const { panelOverlay, setPanelOverlay } = useViewStore.getState();
                const { setRightPanelOpen } = useSettingsStore.getState();
                if (panelOverlay.right === panel.key) {
                  setPanelOverlay('right', null);
                } else {
                  setPanelOverlay('right', panel.key);
                  setRightPanelOpen(true);
                }
              }}
              title={`打开插件面板：${panel.title}`}
              type="button"
            >
              <Icon name="extension" size={13} />
              <span className="hidden sm:inline">{panel.title}</span>
            </button>
          ))}

          {/* Reserved slot: plugins may append small header widgets. */}
          <PluginSlotHost slot="header_actions" data={{ sessionId, childGroupIds, isChildSession: Boolean(viewingChildNodeId) }} />
        </div>
      </div>
    </header>
      {/* Title edit modal */}
      {configModalFocus === 'title' && editTitle && (
        <TitleEditor key={sessionId} sessionId={sessionId} title={title} save={editTitle} close={() => setConfigModalFocus(null)} />
      )}
      {configModalFocus && configModalFocus !== 'title' && (
        <SessionConfigModal
          key={sessionId}
          child={Boolean(viewingChildNodeId)}
          focus={configModalFocus}
          onClose={() => setConfigModalFocus(null)}
          sessionId={sessionId}
        />
      )}
    </>
  );
};
