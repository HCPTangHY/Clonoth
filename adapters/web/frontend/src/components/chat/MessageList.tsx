// The parent keys this list by conversation, never by the first page's message IDs.
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

import type { ToolExecution, WsMessage } from '../../types/message';
import { useChatStore } from '../../store';
import { getActiveConversation, resolveChildSessionHistoryView } from '../../store/chatTypes';
import { acknowledge, readableSeq } from '../../store/notifications';
import { Button } from '../common';
import { MessageCard, sameMessageTools } from './MessageCard';
import { MessageActionsProvider } from '../plugins/SessionActions';
import { WorkingGroup } from './WorkingGroup';

interface MessageListProps {
  messages: WsMessage[];
  toolsById: Record<string, ToolExecution>;
}

const LOAD_MORE_THRESHOLD = 200;
const BOTTOM_EPSILON = 3;

type RenderItem = { message: WsMessage; cards?: WsMessage[] };

function groupMessages(messages: WsMessage[]) {
  const items: RenderItem[] = [];
  let group: WsMessage[] | undefined;
  let lastGroup: RenderItem | undefined;
  let lastUser: WsMessage | undefined;
  for (const message of messages) {
    if (message.role !== 'assistant') {
      group = undefined;
      if (message.role === 'user') lastUser = message;
      items.push({ message });
      continue;
    }
    if (!group) {
      group = [];
      lastGroup = { message, cards: group };
      items.push(lastGroup);
    }
    group.push(message);
    if (message.completionType) group = undefined;
  }
  return { items, lastGroup, lastUser };
}

function atBottom(el: HTMLElement) {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= BOTTOM_EPSILON;
}

// Anchor a visible row, not the entire scrollHeight. The tail may be streaming
// while an earlier page loads, and native scroll anchoring may already have run.
function visibleRow(el: HTMLElement, content: HTMLElement) {
  const top = el.getBoundingClientRect().top;
  for (const child of content.children) {
    if (!(child instanceof HTMLElement) || !child.dataset.row) continue;
    const rect = child.getBoundingClientRect();
    if (rect.bottom > top) return { child, y: rect.top - top };
  }
  return null;
}

export const MessageList = memo(function MessageList({ messages, toolsById }: MessageListProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const paddingRef = useRef<HTMLDivElement>(null);
  const anchorUser = useRef<HTMLElement | null>(null);
  const pagination = useRef<ReturnType<typeof visibleRow>>(null);
  const initialized = useRef(false);
  const following = useRef(true);
  const [showLatest, setShowLatest] = useState(false);
  const childId = useChatStore(s => s.viewingChildSessionId);
  const sessionId = useChatStore(s => s.viewingChildSessionId ? '' : getActiveConversation(s)?.sessionId || '');
  const historyError = useChatStore(s => s.viewingChildSessionId ? null : s.historyError);
  const hasMore = useChatStore(s => !s.viewingChildSessionId && !s.historyFullyLoaded);
  const loading = useChatStore(s => !s.viewingChildSessionId && s.isLoadingMoreHistory);
  const unread = useChatStore(s => readableSeq(s, sessionId));
  const childViewState = useChatStore(s => {
    const id = s.viewingChildSessionId;
    return id ? resolveChildSessionHistoryView(s.childSessionMessages[id]?.length ?? 0,
      s.childSessionEmpty?.[id], s.childSessionLoadFailed?.[id]) : 'none';
  });
  const { items, lastGroup, lastUser } = useMemo(() => groupMessages(messages), [messages]);
  const lastUserId = useRef<string>();
  const hasRows = items.length > 0;

  const follow = useCallback((enabled: boolean) => {
    following.current = enabled;
    setShowLatest(!enabled);
  }, []);

  const loadEarlier = () => {
    if (childId || loading || (!hasMore && !historyError)) return;
    const el = containerRef.current;
    if (el && contentRef.current) {
      pagination.current = visibleRow(el, contentRef.current);
      follow(false);
    }
    void useChatStore.getState().loadMoreHistory();
  };

  const handleScroll = () => {
    const el = containerRef.current;
    if (!el || !initialized.current) return;
    const bottom = atBottom(el);
    follow(bottom);
    if (bottom) pagination.current = null;
    else if (pagination.current && contentRef.current) pagination.current = visibleRow(el, contentRef.current);
    if (!bottom && el.scrollTop < LOAD_MORE_THRESHOLD && !historyError) loadEarlier();
  };

  // Retain the space below a newly sent user message while the answer fills it.
  // Scrolling up always takes precedence over following a stream or a late image.
  const updateLayout = useCallback(() => {
    const el = containerRef.current;
    const content = contentRef.current;
    const padding = paddingRef.current;
    if (!el || !content || !padding) return;
    const user = anchorUser.current;
    if (user) {
      const below = content.getBoundingClientRect().bottom - user.getBoundingClientRect().top;
      const height = user.isConnected ? Math.max(0, el.clientHeight - below) : 0;
      padding.style.height = `${height}px`;
      if (!height) anchorUser.current = null;
    }
    if (following.current && !atBottom(el)) el.scrollTop = el.scrollHeight;
  }, []);

  useLayoutEffect(() => {
    const el = containerRef.current;
    const content = contentRef.current;
    if (!hasRows || !el || !content) {
      initialized.current = false;
      pagination.current = null;
      anchorUser.current = null;
      return;
    }
    if (!initialized.current) {
      initialized.current = true;
      follow(true);
    } else if (!loading && pagination.current) {
      const { child, y } = pagination.current;
      pagination.current = null;
      if (child.isConnected && !following.current) {
        el.scrollTop += child.getBoundingClientRect().top - el.getBoundingClientRect().top - y;
      }
    } else if (lastUser && !lastUser.hydratedFromHistory && lastUser.id !== lastUserId.current
      && following.current && !pagination.current) {
      anchorUser.current = content.querySelector<HTMLElement>(`[data-row="${CSS.escape(lastUser.id)}"]`);
    }
    lastUserId.current = lastUser?.id;
    updateLayout();
  }, [hasRows, lastUser, loading, follow, updateLayout]);

  useLayoutEffect(() => {
    const el = containerRef.current;
    const content = contentRef.current;
    if (!hasRows || !el || !content) return;
    const observer = new ResizeObserver(updateLayout);
    observer.observe(el);
    observer.observe(content);
    return () => observer.disconnect();
  }, [hasRows, updateLayout]);

  useEffect(() => {
    if (!unread || showLatest || !hasRows) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let disposed = false;
    let busy = false;
    const check = () => {
      if (disposed || busy || document.visibilityState !== 'visible' || !document.hasFocus()) return;
      const el = containerRef.current;
      if (!el?.clientHeight || !following.current || !atBottom(el)) return;
      if (readableSeq(useChatStore.getState(), sessionId) !== unread) return;
      busy = true;
      void acknowledge(sessionId, unread, useChatStore.setState).catch(() => {
        busy = false;
        if (!disposed) timer = setTimeout(check, 5000);
      });
    };
    const frame = requestAnimationFrame(check);
    window.addEventListener('focus', check);
    document.addEventListener('visibilitychange', check);
    const el = containerRef.current;
    el?.addEventListener('scroll', check);
    return () => {
      disposed = true;
      cancelAnimationFrame(frame);
      clearTimeout(timer);
      window.removeEventListener('focus', check);
      document.removeEventListener('visibilitychange', check);
      el?.removeEventListener('scroll', check);
    };
  }, [sessionId, unread, showLatest, hasRows]);

  const scrollToBottom = () => {
    pagination.current = null;
    anchorUser.current = null;
    if (paddingRef.current) paddingRef.current.style.height = '0px';
    follow(true);
    updateLayout();
  };
  const retryChild = () => {
    const s = useChatStore.getState();
    if (childId) s.viewChildSession(childId, s.viewingChildTaskId || undefined, s.viewingChildConversationKey || undefined);
  };
  const historyButton = (
    <button className="w-full py-3 text-xs text-[var(--duties-tertiary)] hover:text-[var(--duties-text)]"
      type="button" disabled={loading} onClick={loadEarlier}>
      {loading ? '加载中…' : historyError ? `${historyError}，点击重试` : '↑ 加载更早的消息'}
    </button>
  );
  if (!hasRows) return (
    <div className="flex h-full flex-col items-center justify-center gap-3 p-6 text-sm text-[var(--duties-tertiary)]">
      {childViewState === 'failed' ? (
        <><span>子会话记录加载失败（网络或后端异常）。</span><Button onClick={retryChild}>重试</Button></>
      ) : childViewState === 'empty' ? '该子会话已清理或没有可显示的记录。'
        : childViewState === 'loading' ? '正在加载子会话记录…'
        : historyError || loading || (sessionId && hasMore) ? historyButton : '请选择或创建一个对话。'}
    </div>
  );

  return (
    <MessageActionsProvider key={sessionId} sessionId={sessionId}>
    <div className="relative h-full">
      <div ref={containerRef} className="h-full overflow-y-auto" onScroll={handleScroll}>
        <div className="mx-auto max-w-3xl">
          <div ref={contentRef}>
            {(hasMore || historyError) && historyButton}
            {items.map(({ message, cards }, index) => (
              <div key={message.id} data-row={message.id}>
                {cards ? (
                  <WorkingGroup cards={cards} toolsById={toolsById} defaultExpanded={lastGroup?.cards === cards} />
                ) : (
                  <MessageCard message={message} toolsById={toolsById}
                    prevRole={items[index - 1]?.message.role} nextRole={items[index + 1]?.message.role} />
                )}
              </div>
            ))}
          </div>
          <div ref={paddingRef} />
        </div>
      </div>
      {showLatest && (
        <button type="button" onClick={scrollToBottom}
          className="absolute bottom-4 left-1/2 z-10 -translate-x-1/2 inline-flex items-center gap-1.5 bg-[var(--duties-panel)] px-3 py-1.5 font-mono text-[0.65rem] text-[var(--duties-secondary)] border border-[var(--duties-border)] transition-colors hover:text-[var(--duties-text)] hover:border-[var(--duties-text)]">
          ↓ 回到最新
        </button>
      )}
    </div>
    </MessageActionsProvider>
  );
}, (before, after) => before.messages === after.messages && (before.toolsById === after.toolsById
  || after.messages.every(m => sameMessageTools(m, before.toolsById, after.toolsById))));

export type { MessageListProps };
