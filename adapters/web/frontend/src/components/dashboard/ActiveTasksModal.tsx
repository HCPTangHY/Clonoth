// [AutoC 2026-06-04] Active task monitor modal.
// Why: operators need details behind the running-task count. How: poll the
// active-task summary endpoint every 5s while the modal is open, using the
// shared Modal shell. Purpose: DRY modal UX, reusable from any page.
import { useEffect, useState } from 'react';

import { cancelAsyncTool, cancelTask, fetchActiveTasks, fetchAsyncTools, type ActiveTask, type AsyncToolEntry } from '../../api/supervisorClient';
import { useSettingsStore } from '../../store/settingsStore';
import { useChatStore, type TaskActivity } from '../../store/chatStore';
import { useViewStore } from '../../store/viewStore';
import { Modal } from '../common';

interface ActiveTasksModalProps {
  open: boolean;
  onClose: () => void;
}

function shortId(value: string | null | undefined, length = 8): string {
  return value ? value.slice(0, length) : '';
}

function parseTime(value: string): number {
  const parsed = new Date(value).getTime();
  return Number.isFinite(parsed) ? parsed : Date.now();
}

function formatRuntime(createdAt: string): string {
  const elapsedSeconds = Math.max(0, Math.floor((Date.now() - parseTime(createdAt)) / 1000));
  const minutes = Math.floor(elapsedSeconds / 60);
  const seconds = elapsedSeconds % 60;
  return `${minutes}m ${seconds}s`;
}

function formatRelativeMs(timestamp: number): string {
  const elapsedSeconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (elapsedSeconds < 60) return `${elapsedSeconds}s ago`;
  const minutes = Math.floor(elapsedSeconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

function formatRelative(updatedAt: string): string {
  return formatRelativeMs(parseTime(updatedAt));
}

function statusClass(status: ActiveTask['status']): string {
  if (status === 'running') return 'border-green-500/40 bg-green-500/10 text-green-700';
  if (status === 'pending') return 'border-yellow-500/40 bg-yellow-500/10 text-yellow-700';
  return 'border-gray-400/40 bg-gray-400/10 text-gray-600';
}

function activityClass(activity: TaskActivity): string {
  if (activity.phase === 'thinking') return 'animate-pulse border-yellow-500/50 bg-yellow-500/10 text-yellow-700';
  if (activity.phase === 'generating') return 'animate-pulse border-green-500/50 bg-green-500/10 text-green-700';
  if (activity.phase === 'tool_call') return 'border-blue-500/50 bg-blue-500/10 text-blue-700';
  if (activity.phase === 'network_wait') return 'border-amber-500/50 bg-amber-500/10 text-[var(--duties-text)]';
  if (activity.phase === 'awaiting_approval') return 'border-orange-500/50 bg-orange-500/10 text-orange-700';
  return '';
}

function activityLabel(activity: TaskActivity): string {
  if (activity.phase === 'thinking') return '思考中';
  if (activity.phase === 'generating') return '生成中';
  if (activity.phase === 'tool_call') return `工具: ${activity.detail || '未知'}`;
  if (activity.phase === 'network_wait') return '等待模型连接';
  if (activity.phase === 'awaiting_approval') return '等待审批';
  return '';
}

function selectTaskActivity(task: ActiveTask, activities: Readonly<Record<string, TaskActivity>>): TaskActivity | undefined {
  // [AutoC 2026-06-04] Why: the backend now maintains current_phase/current_detail
  // on the live Task object, so the API response already carries the real-time state.
  // How: prefer backend fields; fall back to WS-driven taskActivities for sub-5s
  // freshness between API polls. Purpose: modal shows correct state on first open.
  if (task.current_phase) {
    return { phase: task.current_phase as TaskActivity['phase'], detail: task.current_detail || '', lastEventAt: Date.now() };
  }
  const candidates: TaskActivity[] = [];
  const byTask = activities[task.task_id];
  if (byTask?.phase === 'network_wait') return byTask;
  if (byTask) candidates.push(byTask);
  if (task.node_id) {
    const bySessionNode = activities[`${task.session_id}:${task.node_id}`];
    const byNode = activities[task.node_id];
    if (bySessionNode) candidates.push(bySessionNode);
    if (byNode) candidates.push(byNode);
  }
  const bySession = activities[task.session_id];
  if (bySession) candidates.push(bySession);
  return candidates.sort((a, b) => b.lastEventAt - a.lastEventAt)[0];
}

function taskTitle(task: ActiveTask): string {
  return task.node_id || `task:${shortId(task.task_id)}`;
}

function asyncToolStatusClass(status: AsyncToolEntry['status']): string {
  if (status === 'running') return 'animate-pulse border-green-500/40 bg-green-500/10 text-green-700';
  if (status === 'done') return 'border-gray-400/40 bg-gray-400/10 text-gray-600';
  if (status === 'failed') return 'border-red-500/40 bg-red-500/10 text-red-700';
  return 'border-orange-500/40 bg-orange-500/10 text-orange-700'; // lost
}

function asyncToolStatusLabel(status: AsyncToolEntry['status']): string {
  if (status === 'running') return '运行中';
  if (status === 'done') return '已完成';
  if (status === 'failed') return '失败';
  return '已丢失';
}

function formatElapsed(entry: AsyncToolEntry): string {
  const sec = entry.elapsed_sec;
  if (sec == null || !Number.isFinite(sec)) return '';
  if (sec < 60) return `${Math.floor(sec)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  if (m < 60) return `${m}m ${s}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

export const ActiveTasksModal = ({ open, onClose }: ActiveTasksModalProps) => {
  const adminToken = useSettingsStore(state => state.adminToken);
  const taskActivities = useChatStore(state => state.taskActivities);
  const [tab, setTab] = useState<'tasks' | 'async'>('tasks');
  const [showAsyncHistory, setShowAsyncHistory] = useState(false);
  const [tasks, setTasks] = useState<ActiveTask[]>([]);
  const [asyncTools, setAsyncTools] = useState<AsyncToolEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [refreshTick, setRefreshTick] = useState(0);
  const [cancellingTaskIds, setCancellingTaskIds] = useState<Record<string, boolean>>({});
  const [cancellingAsyncIds, setCancellingAsyncIds] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (!open) return undefined;
    let cancelled = false;

    const load = async () => {
      if (!adminToken) {
        if (!cancelled) {
          setTasks([]);
          setError('需要管理员令牌才能读取活跃任务。');
          setLoading(false);
        }
        return;
      }

      try {
        setLoading(true);
        // Why: both tabs share one polling cycle; fetching both lists on every tick
        // keeps switching tabs free of a loading flash. Purpose: the async-tool
        // shadow list and the task list age at the same rate.
        const [nextTasks, nextAsyncTools] = await Promise.all([fetchActiveTasks(adminToken), fetchAsyncTools()]);
        if (!cancelled) {
          setTasks(nextTasks);
          setAsyncTools(nextAsyncTools);
          setError('');
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : '活跃任务刷新失败。');
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    void load();
    const timer = setInterval(load, 5000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [adminToken, open, refreshTick]);

  const handleCancelAsync = async (entry: AsyncToolEntry) => {
    if (!adminToken || entry.status !== 'running' || entry.cancel_requested || cancellingAsyncIds[entry.async_id]) return;
    // [2026-09-05] Why: mirrors handleCancel for tasks — per-row disabled state
    // plus an immediate refresh after the POST. How: the endpoint only queues a
    // cancel mark on the owning worker; only execute_command actually kills the
    // process group, other async tools just see the flag and finish normally.
    setCancellingAsyncIds(current => ({ ...current, [entry.async_id]: true }));
    try {
      await cancelAsyncTool(entry.async_id);
      setRefreshTick(value => value + 1);
    } catch (cancelError) {
      setError(cancelError instanceof Error ? cancelError.message : '异步工具取消失败。');
    } finally {
      setCancellingAsyncIds(current => {
        const next = { ...current };
        delete next[entry.async_id];
        return next;
      });
    }
  };

  const handleCancel = async (task: ActiveTask) => {
    if (!adminToken || task.cancel_requested || cancellingTaskIds[task.task_id]) return;
    // [AutoC 2026-06-04] Why: cancellation is per row and may take a backend worker
    // round-trip to become visible in polling. How: keep a local disabled state,
    // call the precise cancel endpoint, then trigger an immediate list refresh.
    // Purpose: users get fast feedback and cannot double-submit the same task cancel.
    setCancellingTaskIds(current => ({ ...current, [task.task_id]: true }));
    try {
      await cancelTask(adminToken, task.task_id);
      setRefreshTick(value => value + 1);
    } catch (cancelError) {
      setError(cancelError instanceof Error ? cancelError.message : '任务取消失败。');
    } finally {
      setCancellingTaskIds(current => {
        const next = { ...current };
        delete next[task.task_id];
        return next;
      });
    }
  };

  return (
    <Modal
      ariaLabel="活跃任务详情"
      maxWidth="max-w-4xl"
      onClose={onClose}
      open={open}
      subtitle="任务监控"
      title="活跃任务详情"
    >
      <div className="p-3">
        {/* 标签页：活跃任务 / 异步工具 */}
        <div aria-label="任务监控标签页" className="mb-3 flex border-b border-[var(--duties-border)]" role="tablist">
          {([
            { key: 'tasks', label: `活跃任务 ${tasks.length > 0 ? `(${tasks.length})` : ''}` },
            { key: 'async', label: `异步工具 ${asyncTools.filter(t => t.status === 'running').length > 0 ? `(${asyncTools.filter(t => t.status === 'running').length})` : ''}` },
          ] as const).map(item => (
            <button
              aria-selected={tab === item.key}
              className={`-mb-px border-b-2 px-3 py-1.5 text-[0.7rem] transition-colors ${
                tab === item.key
                  ? 'border-blue-500 font-semibold text-[var(--duties-text)]'
                  : 'border-transparent text-[var(--duties-secondary)] hover:text-[var(--duties-text)]'
              }`}
              key={item.key}
              onClick={() => setTab(item.key)}
              role="tab"
              type="button"
            >
              {item.label}
            </button>
          ))}
        </div>

        {error && (
          <div className="mb-3 border border-orange-200 bg-orange-50 px-2.5 py-2 text-[0.65rem] text-orange-700">
            {error}
          </div>
        )}

        {tab === 'async' ? (
          (() => {
            // 默认只显示运行中的条目；已完成/失败/丢失的归入历史，按需展开。
            const runningEntries = asyncTools.filter(t => t.status === 'running');
            const historyEntries = asyncTools.filter(t => t.status !== 'running');
            const visibleEntries = showAsyncHistory ? asyncTools : runningEntries;
            return (
              <>
                <div className="mb-2 flex items-center justify-between">
                  <span className="font-mono text-[0.6rem] text-[var(--duties-tertiary)]">
                    运行中 {runningEntries.length} · 历史 {historyEntries.length}
                  </span>
                  {historyEntries.length > 0 && (
                    <button
                      className="font-mono text-[0.6rem] text-blue-600 hover:underline"
                      onClick={() => setShowAsyncHistory(v => !v)}
                      type="button"
                    >
                      {showAsyncHistory ? '收起历史' : `显示历史 (${historyEntries.length})`}
                    </button>
                  )}
                </div>
                {visibleEntries.length === 0 ? (
            <div className="border border-[var(--duties-border)] bg-[var(--duties-bg)] px-3 py-4 text-center text-[0.75rem] text-[var(--duties-secondary)]">
              {loading ? '正在加载异步工具…' : '没有异步工具记录'}
            </div>
          ) : (
            <ul className="space-y-2">
              {visibleEntries.map(entry => (
                <li
                  className="flex flex-col gap-2 border border-[var(--duties-border)] bg-[var(--duties-bg)] p-2.5 text-[0.7rem]"
                  key={entry.async_id}
                >
                  {/* Row 1: tool + status */}
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <p className="truncate font-mono text-xs font-semibold text-[var(--duties-text)]">
                        {entry.tool_name} <span className="text-[var(--duties-tertiary)]">#{entry.async_id}</span>
                        {entry.upgraded_from === 'sync_timeout' && (
                          <span className="ml-1 rounded-sm border border-blue-500/40 bg-blue-500/10 px-1 py-px text-[0.55rem] text-blue-700">超时转异步</span>
                        )}
                      </p>
                      <p className="mt-0.5 truncate font-mono text-[0.6rem] text-[var(--duties-tertiary)]">
                        {entry.node_id || '未知节点'} · task:{shortId(entry.task_id)}
                      </p>
                    </div>
                    <span className={`flex-shrink-0 rounded-sm border px-1.5 py-0.5 font-mono text-[0.6rem] ${asyncToolStatusClass(entry.status)}`}>
                      {asyncToolStatusLabel(entry.status)}
                    </span>
                  </div>
                  {/* Row 2: args summary */}
                  <p className="truncate text-[0.65rem] leading-4 text-[var(--duties-secondary)]" title={entry.args_summary || '无参数摘要'}>
                    {entry.args_summary || '无参数摘要'}
                  </p>
                  {/* Row 3: metadata + actions */}
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-[0.65rem] text-[var(--duties-secondary)]">
                    <span>{formatElapsed(entry) || '—'}</span>
                    <span>{formatRelative(entry.started_at)}</span>
                    {entry.error && <span className="truncate text-red-600" title={entry.error}>{entry.error}</span>}
                    <div className="ml-auto flex gap-1">
                      {entry.session_id && (
                        <button
                          aria-label={`查看异步工具 ${entry.async_id} 的 session`}
                          className="rounded-sm border border-blue-500/40 bg-blue-500/10 px-2 py-1 font-mono text-[0.6rem] text-blue-700 transition-colors hover:bg-blue-500/20"
                          onClick={() => {
                            useViewStore.getState().closeSettings();
                            useChatStore.getState().viewChildSession(entry.session_id, entry.task_id);
                            onClose();
                          }}
                          type="button"
                        >
                          查看
                        </button>
                      )}
                      {entry.status === 'running' && (() => {
                        const cancelling = Boolean(cancellingAsyncIds[entry.async_id]) || Boolean(entry.cancel_requested);
                        return (
                          <button
                            aria-label={`取消异步工具 ${entry.async_id}`}
                            className={`rounded-sm border px-2 py-1 font-mono text-[0.6rem] transition-colors ${
                              cancelling
                                ? 'cursor-not-allowed border-gray-300 bg-gray-100 text-gray-500'
                                : 'border-red-500/40 bg-red-500/10 text-red-700 hover:bg-red-500/20'
                            }`}
                            disabled={cancelling}
                            onClick={() => { void handleCancelAsync(entry); }}
                            type="button"
                          >
                            {cancelling ? '取消中...' : '取消'}
                          </button>
                        );
                      })()}
                    </div>
                  </div>
                </li>
              ))}
            </ul>
                )}
              </>
            );
          })()
        ) : loading && tasks.length === 0 ? (
          <div className="border border-[var(--duties-border)] bg-[var(--duties-bg)] px-3 py-4 text-center text-[0.75rem] text-[var(--duties-secondary)]">
            正在加载活跃任务…
          </div>
        ) : tasks.length === 0 ? (
          <div className="border border-[var(--duties-border)] bg-[var(--duties-bg)] px-3 py-4 text-center text-[0.75rem] text-[var(--duties-secondary)]">
            当前没有活跃任务
          </div>
        ) : (
          <ul className="space-y-2">
            {tasks.map(task => {
              const activity = selectTaskActivity(task, taskActivities);
              const hasLiveStatus = Boolean(activity && activity.phase !== 'idle');
              const statusLabel = hasLiveStatus && activity ? activityLabel(activity) : task.status;
              const statusStyles = hasLiveStatus && activity ? activityClass(activity) : statusClass(task.status);
              const cancelling = Boolean(cancellingTaskIds[task.task_id]) || task.cancel_requested;
              return (
                <li
                  className="flex flex-col gap-2 border border-[var(--duties-border)] bg-[var(--duties-bg)] p-2.5 text-[0.7rem]"
                  key={task.task_id}
                >
                  {/* Row 1: title + status */}
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <p className="truncate font-mono text-xs font-semibold text-[var(--duties-text)]">
                        {taskTitle(task)} <span className="text-[var(--duties-tertiary)]">#{shortId(task.task_id)}</span>
                      </p>
                      <p className="mt-0.5 truncate font-mono text-[0.6rem] text-[var(--duties-tertiary)]">{task.task_id}</p>
                    </div>
                    <span className={`flex-shrink-0 rounded-sm border px-1.5 py-0.5 font-mono text-[0.6rem] ${statusStyles}`}>
                      {statusLabel}
                    </span>
                  </div>
                  {/* Row 2: input summary */}
                  <p className="truncate text-[0.65rem] leading-4 text-[var(--duties-secondary)]" title={task.input_summary || '无输入摘要'}>
                    {task.input_summary || '无输入摘要'}
                  </p>
                  {/* Row 3: metadata + actions */}
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-[0.65rem] text-[var(--duties-secondary)]">
                    <span>{formatRuntime(task.created_at)}</span>
                    <span>{activity ? formatRelativeMs(activity.lastEventAt) : formatRelative(task.updated_at)}</span>
                    <span className="truncate">{shortId(task.worker_id) || '无 worker'}</span>
                    <div className="ml-auto flex gap-1">
                      <button
                        aria-label={`查看任务 ${task.task_id} 的 session`}
                        className="rounded-sm border border-blue-500/40 bg-blue-500/10 px-2 py-1 font-mono text-[0.6rem] text-blue-700 transition-colors hover:bg-blue-500/20"
                        onClick={() => {
                          useViewStore.getState().closeSettings();
                          useChatStore.getState().viewChildSession(task.session_id, task.task_id);
                          onClose();
                        }}
                        type="button"
                      >
                        查看
                      </button>
                      <button
                        aria-label={`取消任务 ${task.task_id}`}
                        className={`rounded-sm border px-2 py-1 font-mono text-[0.6rem] transition-colors ${
                          cancelling
                            ? 'cursor-not-allowed border-gray-300 bg-gray-100 text-gray-500'
                            : 'border-red-500/40 bg-red-500/10 text-red-700 hover:bg-red-500/20'
                        }`}
                        disabled={cancelling}
                        onClick={() => { void handleCancel(task); }}
                        type="button"
                      >
                        {cancelling ? '取消中...' : '取消'}
                      </button>
                    </div>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </Modal>
  );
};
