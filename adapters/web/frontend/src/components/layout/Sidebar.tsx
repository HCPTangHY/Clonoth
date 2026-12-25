// [2026-05-16] Upgraded: connection status from settingsStore, settings toggle, delete conversation.
// [2026-05-31] Step 3 accepts V2 ConversationMeta rows instead of legacy
// Conversation objects. Why: chatStore keeps message bodies normalized outside the
// sidebar list. How: render title, session preview, and updated time without reading a
// messages array. Purpose: let App switch stores without changing sidebar behavior.
import { useMemo, useState } from 'react';
import { SidebarGroups } from './SidebarGroups';
import { useChildGroups, type ChildGroup } from '../plugins/ChildGroups';
import { useSessionActions } from '../plugins/SessionActions';

import { useChatStore, type ChildNodeState, type ConversationMeta } from '../../store/chatStore';
import { shouldHideChildNode } from '../../store/chatTypes';
import { noticeLabel, unreadKind } from '../../store/notifications';
import { useSettingsStore } from '../../store/settingsStore';
import { useViewStore } from '../../store/viewStore';
import { Button, getChildNodeStatusLabel, Icon, StatusDot } from '../common';
import { PluginSlotHost } from '../plugins/PluginSlotHost';
import { ConnectionMenu } from './ConnectionMenu';
import { clientLabel } from '../../api/connection';

function closeSidebar() {
  window.dispatchEvent(new Event('clonoth:close-sidebar'));
}

interface SidebarProps {
  conversations: ConversationMeta[];
  activeConversationId: string | null;
  onCreateConversation: () => void;
  onSelectConversation: (conversationId: string) => void;
  onDeleteConversation: (conversationId: string) => void;
  childNodesByConversation?: Record<string, ChildNodeState[]>;
}

const sidebarTime = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit' });
const formatTime = (isoDate: string) => sidebarTime.format(new Date(isoDate));

function groupChildNodesByConversation(
  childNodes: Readonly<Record<string, ChildNodeState>>,
  conversations: ConversationMeta[],
): Record<string, ChildNodeState[]> {
  // [2026-06-03] Sidebar receives a flat normalized childNodes map from chatStore.
  // Why: hooks cannot be called inside conversations.map for each row. How: group the
  // map once per render and sort each child list by startedAt. Purpose: each parent
  // conversation can render a stable tree without violating React hook rules.
  const knownConversationIds = new Set(conversations.map((conversation) => conversation.id));
  const grouped: Record<string, ChildNodeState[]> = {};

  Object.values(childNodes).forEach((child) => {
    if (!knownConversationIds.has(child.parentConversationId)) return;
    // [AutoC 2026-06-04] Filter out system nodes.
    if (child.nodeId.startsWith('system.')) return;
    // [2026-09-14] 与浮动面板（ChildNodePanel）保持同一条规则：终态子节点在
    // completedAt 超过 30 秒后从会话树隐藏。Why: registry 里保留 24 小时的已结束
    // 子会话（dispatch/_worker 等）会一直挂在侧边栏，任务早已结束却像遗留的幽灵行。
    // [2026-10-02] How: 改用 chatTypes.shouldHideChildNode 的共享规则，只有
    // “真正的终态”才计时。旧写法只看 completedAt 是否存在，running/awaiting_approval
    // 行一旦残留历史完成时间（会话恢复、同 session 新任务），就会被误隐藏。
    // Purpose: 侧边栏和浮动面板对同一条子节点给出完全一致的可见性。
    if (shouldHideChildNode(child)) return;
    grouped[child.parentConversationId] = [...(grouped[child.parentConversationId] || []), child];
  });

  Object.values(grouped).forEach((children) => {
    children.sort((a, b) => (a.startedAt || '').localeCompare(b.startedAt || ''));
  });

  return grouped;
}

function ConversationSummary({ conv, grouped }: { conv: ConversationMeta; grouped: boolean }) {
  const { sessionId, title, workspaceName, updatedAt } = conv;
  const kind = useChatStore((s) => unreadKind(s.notifications[sessionId]));
  const running = useChatStore((s) => !!s.generatingBySession[sessionId]);
  const unread = kind === 'finish' || kind === 'goal_completed';
  const failed = kind === 'fail' || kind === 'goal_blocked';
  const status = kind && !unread ? noticeLabel(kind) : '';
  const time = formatTime(updatedAt);

  return (
    <>
      <span className={`block pr-4 font-mono text-xs [overflow-wrap:anywhere] ${unread ? 'font-bold' : 'font-normal'}`}>
        {title}
      </span>
      {!grouped && <span
        className={`mt-1.5 flex items-center gap-1 truncate text-[0.7rem] text-[var(--duties-tertiary)] ${
          unread ? '[mask-image:linear-gradient(to_left,transparent_0.75rem,black_1.5rem)]' : ''
        }`}
        title={workspaceName}
      >
        {workspaceName
          ? <><Icon name="folder" size={10} className="shrink-0" /><span className="truncate">{workspaceName}</span></>
          : sessionId ? `会话 ${sessionId.slice(0, 8)}` : '暂无会话'}
      </span>}
      <span className={`${grouped ? 'mt-1' : 'mt-2'} flex h-4 items-center gap-1 text-[11px] leading-4 text-[var(--duties-tertiary)]`} title={kind ? `${noticeLabel(kind)} · ${time}` : time}>
        {status ? (
          <span className={failed ? 'text-red-700 group-hover:text-red-950' : 'text-amber-800 group-hover:text-amber-950'}>
            {kind === 'ask' ? '等待回复' : kind === 'fail' ? '执行失败' : status}
          </span>
        ) : running ? (
          <>
            <Icon name="progress_activity" size={12} className="motion-safe:animate-spin" />
            正在运行
          </>
        ) : (
          <time dateTime={updatedAt} className="font-mono text-[0.6rem] tracking-[0.16em]">{time}</time>
        )}
      </span>
      {/* Anchor to the conversation button, not its plugin slots or child sessions. */}
      {unread && (
        <span className="pointer-events-none absolute right-3 top-1/2 size-2 -translate-y-1/2 rounded-full bg-red-600 motion-safe:animate-unread">
          <span className="sr-only">{noticeLabel(kind)}</span>
        </span>
      )}
    </>
  );
}

function ChildGroupRow({ group, groups, selectParent }: {
  group: ChildGroup; groups: ChildGroup[]; selectParent: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const nested = !!group.parentMemberId;
  const counter = group.counter && (
    <span className="ml-auto shrink-0 pl-1 font-mono text-[11px] font-normal text-[var(--duties-secondary)] @max-[144px]:hidden">
      {group.counter}
    </span>
  );
  const toggleLabel = `${expanded ? '收起' : '展开'}${group.label}的成员（${group.members.length}）`;
  return (
    <div className={nested ? 'ml-8 text-xs' : 'pb-1 text-xs'}>
      <div className="@container flex items-start">
        <button type="button" aria-expanded={expanded} aria-label={toggleLabel} title={toggleLabel}
          className="flex h-6 w-6 shrink-0 items-center justify-center text-[var(--duties-secondary)] hover:bg-[var(--duties-muted)]"
          onClick={() => setExpanded(!expanded)}>
          <Icon name={expanded ? 'expand_more' : 'chevron_right'} size={16} />
        </button>
        <button type="button" className="min-w-0 flex-1 py-1 pr-3 text-left hover:bg-[var(--duties-muted)]"
          title={group.label} aria-label={[group.label, group.detail, group.counter].filter(Boolean).join('，')}
          onClick={() => { selectParent(); group.open(); }}>
          <span className="flex items-center font-semibold">
            <Icon name="groups" size={16} className="shrink-0" />
            <span className="truncate pl-1">{group.label}</span>
            {nested && counter}
          </span>
          {!nested && <span className="flex justify-between pl-5 text-[11px] leading-4 text-[var(--duties-secondary)]">
            <span className="truncate">{group.detail}</span>
            {counter}
          </span>}
        </button>
      </div>
      {expanded && group.members.map((member, index) => (
        <div key={member.sessionId} className={index === group.members.length - 1 ? '' : 'relative before:absolute before:bottom-0 before:left-8 before:top-6 before:border-l before:border-[var(--duties-border)]'}>
          <button type="button" title={`${member.label} · ${member.detail}`}
            aria-label={`${member.label}，${member.detail}，查看执行记录`}
            className="flex h-6 w-full items-center pl-8 pr-3 text-left hover:bg-[var(--duties-muted)]"
            onClick={() => {
              selectParent();
              useViewStore.getState().clearPanelOverlays();
              useChatStore.getState().viewChildSession(member.sessionId, undefined, undefined, true);
            }}>
            <span aria-hidden="true" className={`w-2 shrink-0 self-start border-l border-[var(--duties-border)] before:block before:h-3 before:border-b before:border-inherit ${index === group.members.length - 1 ? 'h-3' : 'h-full'}`} />
            {member.status && <StatusDot status={member.status} className="ml-1 shrink-0" />}
            <span className="truncate pl-1.5">{member.label}</span>
            {!member.status && <span className="ml-auto truncate pl-1 text-[var(--duties-secondary)]">{member.detail}</span>}
          </button>
          {groups.filter(child => child.parentMemberId === member.sessionId).map(child => (
            <ChildGroupRow key={child.id} group={child} groups={groups} selectParent={selectParent} />
          ))}
        </div>
      ))}
    </div>
  );
}

export const Sidebar = ({
  conversations, activeConversationId,
  onCreateConversation, onSelectConversation, onDeleteConversation,
  childNodesByConversation: providedChildNodesByConversation,
}: SidebarProps) => {
  const actions = useSessionActions('session_item_actions');
  const isConnected = useSettingsStore(state => state.isConnected);
  const openSettings = useViewStore(state => state.openSettings);
  const { bySession, claimed } = useChildGroups();
  const childNodeMap = useChatStore(state => state.childNodes);
  const viewChildSession = useChatStore(state => state.viewChildSession);
  const groupedChildNodes = useMemo(
    () => providedChildNodesByConversation || groupChildNodesByConversation(childNodeMap, conversations),
    [childNodeMap, conversations, providedChildNodesByConversation],
  );

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* Header */}
      <div className="border-b border-[var(--duties-border)] p-3">
        <div className="flex items-center gap-2.5">
          <img src={`${import.meta.env.BASE_URL}logo-sm.jpg`} alt="Clonoth" className="h-9 w-9 rounded-lg" />
          <div>
            <h1 className="font-mono text-base font-semibold tracking-[-0.04em]">Clonoth</h1>
            <p className="text-[0.6rem] text-[var(--duties-tertiary)]">{clientLabel}</p>
          </div>
        </div>
        <Button className="mt-3 w-full" onClick={() => { onCreateConversation(); closeSidebar(); }} variant="primary">
          新对话
        </Button>
        {actions.host}
      </div>

      {/* Conversation list */}
      <nav aria-label="对话" className="min-h-0 flex-1 overflow-y-auto">
        {conversations.length === 0 && (
          <p className="p-3 text-center text-xs text-[var(--duties-tertiary)]">暂无对话</p>
        )}
        <SidebarGroups conversations={conversations}>{(conv, grouped, extra) => {
          const isActive = conv.id === activeConversationId;
          const childNodes = (groupedChildNodes[conv.id] || []).filter(child => !claimed.has(child.sessionId));
          const groups = bySession.get(conv.sessionId)?.filter(group => group.active) ?? [];
          const selectParent = () => {
            if (!isActive || useChatStore.getState().viewingChildSessionId) onSelectConversation(conv.id);
            closeSidebar();
          };
          const remove = () => onDeleteConversation(conv.id);
          const more = (actions.available || extra) && conv.sessionId ? (event: React.MouseEvent) => actions.open(event, {
            sessionId: conv.sessionId, title: conv.title, channel: 'web',
          }, remove, extra) : undefined;
          return (
            <div
              className={`group relative border-b border-[var(--duties-border)] transition-colors hover:bg-[var(--duties-accent)] ${
                isActive ? 'bg-[var(--duties-muted)]' : 'bg-transparent'
              }`}
              key={conv.id}
            >
              <button
                className={`relative block w-full text-left focus:outline-none ${grouped ? 'py-2 pl-6 pr-3' : 'p-3'}`}
                onContextMenu={more}
                onClick={() => { onSelectConversation(conv.id); closeSidebar(); }}
                type="button"
              >
                <ConversationSummary conv={conv} grouped={grouped} />
              </button>
              {/* Reserved slot: plugins may append badges under each conversation row. */}
              <PluginSlotHost
                className="px-3 pb-1"
                data={{ conversationId: conv.id, sessionId: conv.sessionId, title: conv.title }}
                slot="session_item_suffix"
              />
              <button
                className="absolute right-0 top-0 p-2 text-[var(--duties-tertiary)] hover:text-[var(--duties-text)] md:opacity-0 md:group-hover:opacity-100 md:group-focus-within:opacity-100"
                onClick={more || remove}
                title={more ? '更多操作' : '删除对话'}
                aria-label={more ? '更多操作' : '删除对话'}
                type="button"
              >
                <Icon name={more ? 'more_horiz' : 'delete'} size={16} />
              </button>
              {groups.filter(group => !group.parentMemberId).map(group => (
                <ChildGroupRow key={group.id} group={group} groups={groups} selectParent={selectParent} />
              ))}
              {childNodes.length > 0 && childNodes.map((child) => (
                <div
                  className="ml-3 border-l border-[var(--duties-border)] pl-6"
                  key={child.sessionId}
                >
                  <button
                    aria-label={`子节点 ${child.nodeId}`}
                    className="block w-full p-2 text-left text-[0.65rem] text-[var(--duties-secondary)] transition-colors hover:bg-[var(--duties-muted)]"
                    onClick={(event) => {
                      event.stopPropagation();
                      // [2026-06-03] Why: the sidebar child row should open the same
                      // child stream as the floating panel. How: call the store-level
                      // navigation action with the child session id. Purpose: users can
                      // inspect delegated work directly from the conversation tree.
                      viewChildSession(child.sessionId);
                      closeSidebar();
                    }}
                    type="button"
                  >
                    {/* [2026-06-03] Render child sessions as navigable tree rows.
                        Why: Phase 3 adds child-session chat streams. How: keep the
                        shared status dot, node id, and start time while wiring the row
                        to chatStore.viewChildSession. Purpose: users can see and open
                        delegated work without creating a separate sidebar conversation. */}
                    <span className="flex items-center gap-1.5">
                      <StatusDot
                        label={`子节点 ${child.nodeId} 状态：${getChildNodeStatusLabel(child.status)}`}
                        status={child.status}
                      />
                      <span className="font-mono font-medium">{child.nodeId}</span>
                    </span>
                    {child.startedAt && (
                      <span className="mt-0.5 block text-[var(--duties-tertiary)]">
                        {formatTime(child.startedAt)}
                      </span>
                    )}
                  </button>
                </div>
              ))}
            </div>
          );
        }}</SidebarGroups>
      </nav>

      {/* Bottom — connection status + settings */}
      <div className="border-t border-[var(--duties-border)] p-3">
        <ConnectionMenu connected={isConnected} />
        <button
          className="mt-2 flex w-full items-center gap-2 px-2 py-1.5 text-xs text-[var(--duties-secondary)] transition-colors hover:bg-[var(--duties-muted)]"
          onClick={() => {
            // [2026-06-01] Settings is now a full registered view, not a legacy
            // right-panel toggle. Why: the left sidebar must be replaced by
            // settings categories while the right panel remains independent. How:
            // route through viewStore.openSettings(). Purpose: AppLayout receives
            // settings slots from viewRegistry without Sidebar knowing the details.
            openSettings();
            closeSidebar();
          }}
          type="button"
        >
          {/* [2026-06-01] Why: replace the settings gear emoji with Material Symbols.
              How: render the shared Icon using the settings symbol. Purpose: sidebar
              actions stay on the same icon system as layout and message controls. */}
          <Icon name="settings" size={16} />
          <span>设置</span>
        </button>
      </div>
    </div>
  );
};
