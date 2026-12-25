import { Fragment, useEffect, useMemo, useState, type ReactNode } from 'react';
import { openWebSession, useChatStore } from '../../store/chatStore';
import { sortConversationsByRecency, type ConversationMeta } from '../../store/chatTypes';
import { captureStoreGeneration, isCurrentStoreGeneration } from '../../store/historyLoader';
import { usePluginsStore } from '../../store/pluginsStore';
import { Icon } from '../common';
import { PluginSlotHost } from '../plugins/PluginSlotHost';

interface Grouping {
  label: string;
  createLabel?: string;
  groupBy: (row: Readonly<ConversationMeta>) => string | undefined;
  create?: (name: string, source: Readonly<ConversationMeta>, signal: AbortSignal) => Promise<unknown>;
}

export function SidebarGroups({ conversations, children }: {
  conversations: ConversationMeta[];
  children: (row: ConversationMeta, grouped: boolean, extra?: ReactNode) => ReactNode;
}) {
  const slots = usePluginsStore(s => s.slotsBySlot.sidebar_grouping);
  const [registered, setRegistered] = useState(() => new Map<string, Grouping>());
  const data = useMemo(() => ({
    registerGrouping(el: HTMLElement, policy: Grouping) {
      const id = el.dataset.pluginSlot;
      if (!id || typeof policy?.groupBy !== 'function' || typeof policy.label !== 'string') {
        throw new Error('无效的会话分组策略');
      }
      setRegistered(prev => new Map(prev).set(id, policy));
      return () => setRegistered(prev => {
        if (prev.get(id) !== policy) return prev;
        const next = new Map(prev);
        next.delete(id);
        return next;
      });
    },
  }), []);
  // Choose by manifest priority, not asynchronous module import order.
  const policy = slots?.map(s => registered.get(s.slotId)).find(Boolean);
  const [collapsed, setCollapsed] = useState(() => new Set<string>());
  const [pending, setPending] = useState<AbortController>();
  useEffect(() => () => pending?.abort(), [pending, policy]);

  const sections = useMemo(() => {
    const ordered = policy ? sortConversationsByRecency(conversations) : conversations;
    const ungrouped = () => ordered.map(row => ({ name: '', rows: [row] }));
    if (!policy) return ungrouped();
    // The first (most recent) member determines the position of the whole section.
    const sections: { name: string; rows: ConversationMeta[] }[] = [];
    const groups = new Map<string, ConversationMeta[]>();
    try {
      for (const row of ordered) {
        const name = policy.groupBy(row)?.trim() || '';
        const existing = name && groups.get(name);
        if (existing) {
          existing.push(row);
          continue;
        }
        const rows = [row];
        sections.push({ name, rows });
        if (name) groups.set(name, rows);
      }
    } catch {
      return ungrouped();
    }
    return sections;
  }, [conversations, policy]);

  function fold(name: string, hide: boolean) {
    setCollapsed(prev => {
      const next = new Set(prev);
      if (hide) next.add(name); else next.delete(name);
      return next;
    });
  }

  async function create(name: string, source: ConversationMeta) {
    if (pending || !policy?.create) return;
    const controller = new AbortController();
    const generation = captureStoreGeneration();
    const { activeConversationId, viewingChildSessionId } = useChatStore.getState();
    const current = () => !controller.signal.aborted && isCurrentStoreGeneration(generation)
      && useChatStore.getState().activeConversationId === activeConversationId
      && useChatStore.getState().viewingChildSessionId === viewingChildSessionId;
    setPending(controller);
    try {
      const row = await policy.create(name, source, controller.signal);
      if (!current()) return;
      const latest = useChatStore.getState().conversations.find(c => c.sessionId === source.sessionId);
      if (!latest || policy.groupBy(latest)?.trim() !== name) throw new Error('分组已变更，请刷新后重试。');
      openWebSession(row);
      fold(name, false);
      window.dispatchEvent(new Event('clonoth:close-sidebar'));
    } catch (error) {
      if (current()) window.dispatchEvent(new CustomEvent('clonoth:notice', {
        detail: error instanceof Error ? error.message : '新建会话失败。',
      }));
    } finally { setPending(undefined); }
  }

  return <>
    <PluginSlotHost className="hidden" slot="sidebar_grouping" data={data} />
    {sections.map(({ name, rows }) => {
      if (rows.length === 1) {
        const extra = name && policy?.create && typeof policy.createLabel === 'string' && policy.createLabel
          ? <button type="button" disabled={!!pending} onClick={() => void create(name, rows[0])}>{policy.createLabel}</button>
          : undefined;
        return children(rows[0], false, extra);
      }
      const hidden = collapsed.has(name);
      return <Fragment key={`group:${name}`}>
        <div className="flex items-center border-b border-[var(--duties-border)] text-[var(--duties-tertiary)]">
          <button type="button" aria-label={name} aria-expanded={!hidden} onClick={() => fold(name, !hidden)}
            className="flex h-8 min-w-0 flex-1 items-center gap-1 px-2 text-[0.7rem] hover:text-[var(--duties-text)]">
            <Icon name={hidden ? 'chevron_right' : 'expand_more'} size={12} className="shrink-0" />
            <span className="truncate" title={name}>{name}</span>
          </button>
          {policy?.create && <button type="button" title={`在 ${name} 新建对话`} aria-label={`在 ${name} 新建对话`}
            disabled={!!pending} onClick={() => void create(name, rows[0])}
            className="inline-flex size-8 items-center justify-center hover:bg-[var(--duties-muted)] hover:text-[var(--duties-text)] disabled:opacity-50">
            <Icon name="add" size={14} />
          </button>}
        </div>
        {!hidden && rows.map(row => children(row, true))}
      </Fragment>;
    })}
  </>;
}
