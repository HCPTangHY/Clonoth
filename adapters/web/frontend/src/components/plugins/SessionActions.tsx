import { createContext, useCallback, useContext, useEffect, useRef, useState, type MouseEvent, type ReactNode } from 'react';
import type { WsMessage } from '../../types/message';
import { createPortal } from 'react-dom';
import { android } from '../../api/android';
import { remoteOrigin } from '../../api/connection';
import { isInstance } from '../../api/instance';
import { pluginDownloadResponse } from '../../api/supervisorClient';
import { openWebSession, useChatStore } from '../../store/chatStore';
import { captureStoreGeneration, isCurrentStoreGeneration } from '../../store/historyLoader';
import { usePluginsStore } from '../../store/pluginsStore';
import { useViewStore } from '../../store/viewStore';
import { savePluginDownload } from '../chat/attachmentResources';
import { Button, Modal } from '../common';
import { PluginSlotHost } from './PluginSlotHost';

type Slot = 'session_item_actions' | 'session_browser_actions' | 'session_browser_item_actions' | 'message_actions';
type Target = { sessionId: string; channel: string; title: string; conversationTitle?: string;
  anchor?: { role: string; message_id?: string; source_inbound_seq?: number; llm_request_id?: string } };
type RowMenu = { target: Target; x: number; y: number; remove?: () => void; extra?: ReactNode };
type Preview = { text: string; version: string };

export interface SessionAction {
  label: string;
  description: string;
  confirmLabel: string;
  fileExtension?: string;
  options?: Record<string, string>;
  danger?: boolean;
  preview?: (target: Target, signal: AbortSignal) => Promise<Preview>;
  run: (context: {
    preview?: Preview;
    target?: Target;
    file?: File;
    values: Record<string, boolean>;
    signal: AbortSignal;
    download: (path: string, name: string, type: string, ticketPath?: string) => Promise<unknown>;
  }) => Promise<{ message?: string; openSession?: unknown; refresh?: boolean } | void>;
}

// One registration host per surface, not one module import per conversation.
export function useSessionActions(slot: Slot, refresh?: () => void) {
  const slots = usePluginsStore(s => s.slotsBySlot[slot]);
  const [registered, setRegistered] = useState(() => new Map<string, SessionAction>());
  const [menu, setMenu] = useState<RowMenu>();
  const [dialog, setDialog] = useState<{ action: SessionAction; target?: Target }>();
  const register = useCallback((id: string, action: SessionAction) => {
    // Slot scripts are JavaScript. Reject invalid labels before React renders them.
    if (![action?.label, action?.description, action?.confirmLabel].every(text => typeof text === 'string' && text.trim())
        || (action.preview !== undefined && typeof action.preview !== 'function')
        || typeof action.run !== 'function'
        || (action.fileExtension !== undefined && !/^\.[a-z0-9]+$/.test(action.fileExtension))
        || Object.values(action.options ?? {}).some(label => typeof label !== 'string')) {
      throw new Error('无效的会话操作');
    }
    setRegistered(prev => new Map(prev).set(id, action));
    return () => {
      setRegistered(prev => {
        if (prev.get(id) !== action) return prev;
        const next = new Map(prev);
        next.delete(id);
        return next;
      });
      setDialog(prev => prev?.action === action ? undefined : prev);
      setMenu(undefined);
    };
  }, []);
  const entries = (slots ?? []).flatMap(({ slotId }) => {
    const action = registered.get(slotId);
    return action ? [{ slotId, action }] : [];
  });
  const open = (event: MouseEvent, target: Target, remove?: () => void, extra?: ReactNode) => {
    if ((!entries.length && !extra) || !target.sessionId) return;
    event.preventDefault();
    const { left, bottom } = event.currentTarget.getBoundingClientRect();
    const pointer = event.type === 'contextmenu' && (event.clientX || event.clientY);
    setMenu({ target, remove, extra, x: pointer ? event.clientX : left, y: pointer ? event.clientY : bottom });
  };
  return {
    available: entries.length > 0,
    open,
    toolbar: slot === 'session_browser_actions' && entries.map(({ slotId, action }) => (
      <Button compact key={slotId} onClick={() => setDialog({ action })}>{action.label}</Button>
    )),
    host: <>
      <PluginSlotHost className="hidden" slot={slot} registerAction={register} />
      {menu && createPortal(
        <ActionMenu menu={menu} close={() => setMenu(undefined)}>
          {menu.extra}
          {entries.map(({ slotId, action }) => (
            <button key={slotId} type="button" className={action.danger ? 'text-red-500' : ''} onClick={() => setDialog({ action, target: menu.target })}>{action.label}</button>
          ))}
          {menu.remove && <button type="button" className="text-red-500" onClick={menu.remove}>删除对话</button>}
        </ActionMenu>, document.body,
      )}
      {dialog && createPortal(<ActionDialog {...dialog} refresh={refresh} close={() => setDialog(undefined)} />, document.body)}
    </>,
  };
}

const MessageActions = createContext<((event: MouseEvent, message: WsMessage, text: string) => void) | null>(null);

export function useMessageActions(message: WsMessage | undefined, text: string) {
  const open = useContext(MessageActions);
  if (!open || !message || message.status !== 'completed') return {};
  const user = message.role === 'user';
  if (!user && (message.role !== 'assistant' || !['finish', 'ask'].includes(message.completionType || ''))) return {};
  const { storedId, inboundSeq, llmRequestId } = message.source;
  if (!storedId && !(user ? inboundSeq : llmRequestId)) return {};
  return {
    onContextMenu(event: MouseEvent) {
      if (!window.getSelection()?.toString() && !(event.target as Element).closest('a,button,input,textarea,pre')) {
        open(event, message, text);
      }
    },
    button: <button type="button" aria-label="消息操作" title="消息操作"
      className="inline-flex size-6 items-center justify-center text-[var(--duties-tertiary)] hover:text-[var(--duties-text)]"
      onClick={event => open(event, message, text)}>⋯</button>,
  };
}

export function MessageActionsProvider({ sessionId, children }: { sessionId: string; children: ReactNode }) {
  const actions = useSessionActions('message_actions', () => {
    const state = useChatStore.getState();
    const id = state.conversationIdsBySession[sessionId];
    if (id && state.activeConversationId === id && !state.viewingChildSessionId) state.selectConversation(id);
  });
  const open = useCallback((event: MouseEvent, message: WsMessage, text: string) => {
    if (message.sessionId !== sessionId) return;
    const { storedId, inboundSeq, llmRequestId } = message.source;
    actions.open(event, {
      sessionId, channel: 'web', title: text.trim().slice(0, 80),
      conversationTitle: useChatStore.getState().conversations.find(c => c.sessionId === sessionId)?.title,
      anchor: { role: message.role, message_id: storedId || undefined,
        source_inbound_seq: inboundSeq || undefined, llm_request_id: llmRequestId || undefined },
    });
  }, [sessionId, actions.available]);
  return <MessageActions.Provider value={sessionId && actions.available ? open : null}>
    {children}{actions.host}
  </MessageActions.Provider>;
}

// Consume Escape before the underlying settings modal, including Android Back.
function useDismiss(close: () => void) {
  const latest = useRef(close);
  latest.current = close;
  useEffect(() => {
    const back = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopImmediatePropagation();
      latest.current();
    };
    window.addEventListener('keydown', back, true);
    return () => window.removeEventListener('keydown', back, true);
  }, []);
}

function ActionMenu({ menu, close, children }: { menu: RowMenu; close: () => void; children: React.ReactNode }) {
  const group = useRef<HTMLDivElement>(null);
  useDismiss(close);
  useEffect(() => {
    const previous = document.activeElement;
    group.current?.querySelector('button')?.focus({ preventScroll: true });
    return () => { if (previous instanceof HTMLElement) previous.focus({ preventScroll: true }); };
  }, []);
  return (
    <div data-dismiss-on-back className="fixed inset-0 z-[60]" onMouseDown={event => event.stopPropagation()} onClick={close}
      onContextMenu={event => { event.preventDefault(); close(); }}>
      <div ref={group} role="group" aria-label="会话操作" onBlur={e => { if (e.relatedTarget && !e.currentTarget.contains(e.relatedTarget)) close(); }}
        className="absolute flex max-h-[80dvh] min-w-32 flex-col overflow-auto border border-[var(--duties-border)] bg-[var(--duties-panel)] text-xs text-[var(--duties-text)] shadow-sm [&>button]:min-h-8 [&>button]:px-3 [&>button]:text-left [&>button:hover]:bg-[var(--duties-muted)]"
        style={{ left: Math.max(8, Math.min(menu.x, window.innerWidth - 160)), top: menu.y > window.innerHeight / 2 ? undefined : menu.y,
          bottom: menu.y > window.innerHeight / 2 ? window.innerHeight - menu.y : undefined }}>
        {children}
      </div>
    </div>
  );
}

function ActionDialog({ action, target, refresh, close }: {
  action: SessionAction; target?: Target; refresh?: () => void; close: () => void;
}) {
  const [values, setValues] = useState<Record<string, boolean>>(() => Object.fromEntries(Object.keys(action.options ?? {}).map(k => [k, true])));
  const [file, setFile] = useState<File>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef<AbortController>();
  const input = useRef<HTMLInputElement>(null);
  const [preview, setPreview] = useState<Preview>();
  useEffect(() => {
    if (!action.preview || !target) return;
    const controller = new AbortController();
    const { signal } = controller;
    action.preview(target, signal).then(value => {
      if (!signal.aborted) setPreview(value);
    }).catch(err => { if (!signal.aborted) setError(err instanceof Error ? err.message : '读取操作范围失败。'); });
    return () => controller.abort();
  }, [action, target]);
  const extension = action.fileExtension;
  const cancel = () => { if (!busy) close(); };
  useDismiss(cancel);
  useEffect(() => () => pending.current?.abort(), []);

  function choose(next?: File) {
    if (!next || !extension || busy) return;
    const valid = next.name.toLowerCase().endsWith(extension);
    setFile(valid ? next : undefined);
    setError(valid ? '' : `请选择 ${extension} 文件。`);
  }

  async function submit() {
    if (pending.current) return;
    const generation = captureStoreGeneration();
    const controller = new AbortController();
    pending.current = controller;
    const { signal } = controller;
    setBusy(true);
    setError('');
    try {
      const result = await action.run({ target, file, values, signal, preview,
        download: (path, name, type, ticketPath) => savePluginDownload(name,
          ticket => pluginDownloadResponse(path, type, signal, ticket), signal, ticketPath),
      });
      if (signal.aborted || !isCurrentStoreGeneration(generation)) return;
      if (result?.openSession) {
        openWebSession(result.openSession);
        useViewStore.getState().closeSettings();
        window.dispatchEvent(new Event('clonoth:close-sidebar'));
      } else if (result?.refresh) refresh?.();
      if (result?.message) window.dispatchEvent(new CustomEvent('clonoth:notice', { detail: result.message }));
      close();
    } catch (err) {
      if (signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) return;
      setError(err instanceof Error ? err.message : '操作失败，请重试。');
    } finally {
      pending.current = undefined;
      setBusy(false);
    }
  }

  return (
    <Modal open title={action.label} maxWidth="max-w-sm" onClose={cancel}>
      <div className="space-y-2 p-3 text-xs leading-5">
        {target && <p className="break-all font-mono text-xs text-[var(--duties-secondary)]">{target.title} · {target.sessionId}</p>}
        <p>{action.description}</p>
        {action.preview && !error && <p role="status">{preview?.text || '正在核对消息范围…'}</p>}
        {extension && <>
          <input ref={input} hidden type="file" accept={android ? '*/*' : extension} onChange={e => choose(e.target.files?.[0])} />
          <button type="button" disabled={busy} onClick={() => input.current?.click()}
            onDragOver={e => e.preventDefault()} onDrop={e => { e.preventDefault(); choose(e.dataTransfer.files[0]); }}
            className="w-full break-all border border-dashed border-[var(--duties-border)] p-3 transition-colors hover:bg-[var(--duties-muted)]">
            {file?.name || `选择或拖入 ${extension} 文件`}
          </button>
        </>}
        {action.options && <div className="flex flex-wrap gap-x-3 gap-y-1">
          {Object.entries(action.options).map(([key, label]) => (
            <label key={key} className="flex min-h-7 items-center gap-1">
              <input type="checkbox" className="size-4 accent-[var(--duties-text)]" disabled={busy} checked={values[key]}
                onChange={e => setValues({ ...values, [key]: e.target.checked })} />{label}
            </label>
          ))}
        </div>}
        {!action.preview && isInstance(remoteOrigin) && <p className="text-xs text-[var(--duties-secondary)]">实例中继仅支持小于约 24 MiB 的文件。较大文件请直连服务器。</p>}
        {!action.preview && android && !extension && <p className="text-xs text-[var(--duties-secondary)]">Android 最多保存 24 MiB，较大文件请使用浏览器。</p>}
        {error && <p role="alert" className="break-words text-sm text-red-600">{error}</p>}
        <div className="flex justify-end gap-1">
          <Button compact disabled={busy} onClick={cancel}>取消</Button>
          <Button compact variant={action.danger ? 'danger' : 'primary'} disabled={busy || (!!extension && !file) || (!!action.preview && !preview)} onClick={submit}>
            {busy ? '处理中…' : action.confirmLabel}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

export function ActionNotice() {
  const [notice, setNotice] = useState('');
  useEffect(() => {
    let timer: number;
    const show = (event: Event) => {
      window.clearTimeout(timer);
      setNotice(String((event as CustomEvent).detail));
      timer = window.setTimeout(() => setNotice(''), 6000);
    };
    window.addEventListener('clonoth:notice', show);
    return () => { window.clearTimeout(timer); window.removeEventListener('clonoth:notice', show); };
  }, []);
  return notice ? createPortal(<p role="status" className="pointer-events-none fixed inset-x-4 top-4 z-[60] mx-auto max-w-md bg-[var(--duties-panel)] p-2 text-center text-xs shadow-sm">{notice}</p>, document.body) : null;
}
