// [2026-05-31] Right-rail event-log panel for reducer-backed chat sessions.
// Why: Step 2A adds a dedicated place for low-level Supervisor events so the chat
// stream can stay focused on messages. How: read eventLog through selectEventLog,
// render recent rows in a full-height monospace scroller, and keep the viewport at
// the newest row. Purpose: expose realtime reducer input without coupling the main
// message renderer to audit/debug events.
import { memo, useLayoutEffect, useRef } from 'react';
import { useShallow } from 'zustand/react/shallow';

import { selectEventLog } from '../../store/eventSelectors';
import { useChatStore } from '../../store/chatStore';
import type { EventLogEntry } from '../../types/message';

interface EventLogPanelProps {
  limit?: number;
  defaultCollapsed?: boolean;
}

const logTime = new Intl.DateTimeFormat('en', {
  hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
});

const LogRow = memo(function LogRow({ entry }: { entry: EventLogEntry }) {
  const timestamp = Date.parse(entry.ts);
  const time = Number.isNaN(timestamp) ? '--:--:--' : logTime.format(timestamp);
  return (
    <div className="whitespace-pre-wrap break-words">
      <span className="text-[var(--duties-tertiary)]">[{time}]</span>{' '}
      <span className="text-[var(--duties-text)]">[{entry.type}]</span>{' '}
      <span>{entry.summary || `seq ${entry.seq}`}</span>
    </div>
  );
});

export const EventLogPanel = memo(function EventLogPanel({ limit = 200 }: EventLogPanelProps) {
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const activeSessionId = useChatStore((state) => state.viewingChildSessionId
    || state.conversations.find((conversation) => conversation.id === state.activeConversationId)?.sessionId || '');
  // Ignore background traffic as long as the visible tail is unchanged.
  const logs = useChatStore(useShallow((state) => activeSessionId ? selectEventLog(state, activeSessionId, limit) : []));

  const latestLogId = logs[logs.length - 1]?.id || '';

  useLayoutEffect(() => {
    const node = scrollContainerRef.current;
    if (!node) return;

    node.scrollTop = node.scrollHeight;
  }, [activeSessionId, latestLogId, logs.length]);

  return (
    <section
      className="flex h-full min-h-0 flex-col bg-[var(--duties-panel)]"
      // Why: AppLayout already labels the containing right rail as the event log panel.
      // How: give this inner section a distinct accessible name. Purpose: screen-reader
      // and test queries see one panel landmark instead of two identical labels.
      aria-label="事件日志内容"
    >
      <div className="flex flex-shrink-0 items-center justify-between border-b border-[var(--duties-border)] px-3 py-1.5">
        <div className="min-w-0 font-mono text-[0.65rem] uppercase tracking-[0.18em] text-[var(--duties-tertiary)]">
          事件日志{activeSessionId ? ` · ${activeSessionId.slice(0, 8)}` : ''}
        </div>
      </div>
      <div ref={scrollContainerRef} className="min-h-0 flex-1 overflow-y-auto px-3 py-2 font-mono text-[0.68rem] leading-5 text-[var(--duties-secondary)]">
        {logs.length === 0 ? (
          <div className="text-[var(--duties-tertiary)]">当前会话暂无事件。</div>
        ) : (
          logs.map((entry) => <LogRow key={entry.id} entry={entry} />)
        )}
      </div>
    </section>
  );
});
