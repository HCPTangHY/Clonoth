import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from 'react';
import { PluginSlotHost } from './PluginSlotHost';

// A group can outlive any one task. Only suppress explicitly claimed sessions;
// if the plugin fails or is disabled, ordinary child rows remain available.
export interface ChildGroup {
  id: string;
  label: string;
  detail: string;
  counter?: string;
  parentMemberId?: string;
  active: boolean;
  open: () => void;
  members: { sessionId: string; label: string; detail: string; status?: string }[];
}
type Contribution = { sessionId: string; groups: ChildGroup[] };
type Publish = (el: HTMLElement, rows: Contribution[]) => () => void;
const Publisher = createContext<Publish | null>(null);
const Groups = createContext<{ bySession: Map<string, ChildGroup[]>; claimed: Map<string, string> }>({
  bySession: new Map(), claimed: new Map(),
});
export const useChildGroups = () => useContext(Groups);

export function ChildGroupsProvider({ children }: { children: ReactNode }) {
  const [sources, setSources] = useState(() => new Map<string, Contribution[]>());
  const publish = useCallback<Publish>((el, rows) => {
    const key = el.dataset.pluginSlot;
    if (!key || !Array.isArray(rows)) throw new Error('无效的子会话分组');
    for (const row of rows) {
      if (!row?.sessionId || !Array.isArray(row.groups) || !row.groups.every((group: ChildGroup) =>
        typeof group?.id === 'string' && typeof group.label === 'string' && typeof group.detail === 'string'
        && (group.counter === undefined || typeof group.counter === 'string')
        && (group.parentMemberId === undefined || typeof group.parentMemberId === 'string')
        && typeof group.open === 'function' && Array.isArray(group.members) && group.members.every(member =>
          typeof member?.sessionId === 'string' && typeof member.label === 'string' && typeof member.detail === 'string'
          && (member.status === undefined || typeof member.status === 'string')))) {
        throw new Error('无效的子会话分组');
      }
    }
    setSources(prev => new Map(prev).set(key, rows));
    return () => setSources(prev => {
      if (prev.get(key) !== rows) return prev;
      const next = new Map(prev);
      next.delete(key);
      return next;
    });
  }, []);
  const value = useMemo(() => {
    const bySession = new Map<string, ChildGroup[]>();
    const claimed = new Map<string, string>();
    for (const rows of sources.values()) for (const { sessionId, groups } of rows) {
      bySession.set(sessionId, [...(bySession.get(sessionId) || []), ...groups]);
      for (const group of groups) for (const member of group.members) {
        claimed.set(member.sessionId, `${group.label} · ${member.label}`);
      }
    }
    return { bySession, claimed };
  }, [sources]);
  return <Publisher.Provider value={publish}><Groups.Provider value={value}>{children}</Groups.Provider></Publisher.Provider>;
}

export function ChildGroupSlot({ sessionId, isChildSession }: { sessionId: string; isChildSession: boolean }) {
  const publishGroups = useContext(Publisher);
  const data = useMemo(() => ({ sessionId, isChildSession, publishGroups }), [sessionId, isChildSession, publishGroups]);
  return <PluginSlotHost slot="child_session_groups" data={data} className="max-w-full" />;
}
