// Ordinary workers float over the message viewport. Table members have their own progress UI.
import { useEffect, useMemo, useState } from 'react';

import { useChatStore, type ChildNodeState } from '../../store/chatStore';
import { CHILD_NODE_ACTIVE_STATUSES, shouldHideChildNode } from '../../store/chatTypes';
import { useChildGroups } from '../plugins/ChildGroups';
import { getChildNodeStatusLabel, Icon, StatusDot } from '../common';

interface ChildNodePanelProps {
  conversationId: string;
}

function selectChildNodesForConversation(
  childNodes: Readonly<Record<string, ChildNodeState>>,
  conversationId: string,
): ChildNodeState[] {
  return Object.values(childNodes)
    .filter(child => child.parentConversationId === conversationId && !child.nodeId.startsWith('system.')
      && !shouldHideChildNode(child))
    .sort((a, b) => (a.startedAt || '').localeCompare(b.startedAt || ''));
}

function formatRuntime(startedAt: string | undefined, now: number): string | null {
  if (!startedAt) return null;
  const started = new Date(startedAt).getTime();
  if (Number.isNaN(started)) return null;

  const totalSeconds = Math.max(0, Math.floor((now - started) / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;

  if (hours > 0) return `${hours}h${String(minutes).padStart(2, '0')}m`;
  return `${minutes}m${String(seconds).padStart(2, '0')}s`;
}

function WorkerRows({ nodes }: { nodes: ChildNodeState[] }) {
  const viewChildSession = useChatStore(s => s.viewChildSession);
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const totals = new Map<string, number>();
  for (const { nodeId } of nodes) totals.set(nodeId, (totals.get(nodeId) ?? 0) + 1);
  const seen = new Map<string, number>();
  return (
    <div className="max-h-48 min-h-0 overflow-y-auto overscroll-contain">
      {nodes.map(child => {
        const { nodeId, sessionId, status } = child;
        const ordinal = (seen.get(nodeId) ?? 0) + 1;
        seen.set(nodeId, ordinal);
        if (shouldHideChildNode(child, now)) return null;
        const number = totals.get(nodeId)! > 1 ? String(ordinal).padStart(2, '0') : '';
        const name = number ? `${nodeId} ${number}` : nodeId;
        const label = getChildNodeStatusLabel(status);
        const elapsed = status === 'running' ? formatRuntime(child.startedAt, now) : label;
        return (
          <button key={sessionId} type="button" aria-label={`打开子节点 ${name}`} title={`${name} · ${label}`}
            className="flex min-h-10 w-full items-center gap-2 border-t border-[var(--duties-border)] px-2 text-left font-mono transition-colors hover:bg-[var(--duties-muted)] focus-visible:-outline-offset-2 md:min-h-8"
            onClick={() => viewChildSession(sessionId)}>
            <StatusDot status={status} label={label} className="shrink-0" />
            <span className="min-w-0 flex-1 truncate">{nodeId}</span>
            {number && <span className="text-[var(--duties-tertiary)]">{number}</span>}
            <span className="shrink-0 text-[var(--duties-secondary)] tabular-nums">{elapsed}</span>
          </button>
        );
      })}
    </div>
  );
}

export const ChildNodePanel = ({ conversationId }: ChildNodePanelProps) => {
  const childNodeMap = useChatStore(state => state.childNodes);
  const { claimed } = useChildGroups();
  const [expanded, setExpanded] = useState(() => window.matchMedia('(min-width: 768px)').matches);
  const childNodes = useMemo(
    () => selectChildNodesForConversation(childNodeMap, conversationId).filter(child => !claimed.has(child.sessionId)),
    [childNodeMap, conversationId, claimed],
  );
  useEffect(() => {
    const desktop = window.matchMedia('(min-width: 768px)');
    const reset = () => setExpanded(desktop.matches);
    desktop.addEventListener('change', reset);
    return () => desktop.removeEventListener('change', reset);
  }, []);

  const active = childNodes.filter(child => CHILD_NODE_ACTIVE_STATUSES.has(child.status));
  if (!active.length) return null;
  const waiting = active.filter(child => child.status === 'awaiting_approval').length;
  const summary = `${active.length} 个活跃子节点${waiting ? `，${waiting} 个等待审批` : ''}`;
  return (
    // Keep other overlays from closing on pointerdown and moving the target before click.
    <section aria-label="子节点" onPointerDown={event => event.stopPropagation()}
      className={`pointer-events-auto mt-2 mr-3 flex min-h-0 max-w-full flex-col self-end border border-[var(--duties-border)] bg-[var(--duties-bg)] text-xs ${expanded ? 'w-40 md:w-44' : ''}`}>
      <button type="button" aria-expanded={expanded} aria-label={`${expanded ? '收起' : '展开'}子节点，${summary}`} title={summary}
        className="flex min-h-10 shrink-0 items-center gap-2 bg-[var(--duties-panel)] px-2 transition-colors hover:bg-[var(--duties-muted)] focus-visible:-outline-offset-2 md:min-h-8"
        onClick={() => setExpanded(value => !value)}>
        <StatusDot status={waiting ? 'awaiting_approval' : 'running'} />
        <span className="flex-1 text-left font-medium">子节点</span>
        <span className="font-mono tabular-nums">{active.length}</span>
        <Icon name="expand_more" size={16} className={expanded ? 'rotate-180' : ''} />
      </button>
      {expanded && <WorkerRows nodes={childNodes} />}
    </section>
  );
};

export type { ChildNodePanelProps };
