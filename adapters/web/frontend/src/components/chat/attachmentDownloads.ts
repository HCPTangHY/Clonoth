import { create } from 'zustand';
import { desktop } from '../../api/connection';
import { useSettingsStore } from '../../store/settingsStore';
import { downloadAttachment } from './attachmentResources';

type Download =
  | { phase: 'preparing' | 'saved' | 'failed' }
  | { phase: 'saving'; received: number; total: number; speed: number };

// The API path includes the server, session, source and file. Cards can come
// and go without owning the transfer or retaining the chosen file handle.
const active = new Map<string, AbortController>();
const downloads = create<Map<string, Download>>(() => new Map());
export function useDownload(path?: string) {
  return downloads(state => path ? state.get(path) : undefined);
}

export function downloadPercent(received: number, total: number) {
  return total ? Math.min(99, Math.floor(received * 100 / total)) : null;
}

function publish(state: Map<string, Download>) {
  downloads.setState(state, true);
  if (!desktop) return;
  let count = 0, received = 0, total = 0, known = true;
  for (const item of state.values()) {
    if (item.phase !== 'saving') continue;
    count++;
    received += item.received;
    total += item.total;
    if (!item.total) known = false;
  }
  window.clonothDesktop?.downloads?.(count, known ? downloadPercent(received, total) : null, received, known ? total : 0);
}

function update(path: string, item?: Download) {
  const next = new Map(downloads.getState());
  next.delete(path);
  if (item) next.set(path, item);
  // Retain recent outcomes on a return visit, never evict active transfers.
  if (next.size > active.size + 64) {
    for (const key of next.keys()) {
      if (!active.has(key)) { next.delete(key); break; }
    }
  }
  publish(next);
}

useSettingsStore.subscribe((next, prev) => {
  if (next.adminToken === prev.adminToken && next.isAuthenticated === prev.isAuthenticated) return;
  for (const controller of active.values()) controller.abort();
  active.clear();
  if (downloads.getState().size) publish(new Map());
});

export function cancelDownload(path: string) {
  active.get(path)?.abort();
}

export async function startDownload(path: string, name: string) {
  if (active.has(path)) return;
  const controller = new AbortController();
  active.set(path, controller);
  update(path, { phase: 'preparing' });
  let start = 0, previous = 0, speed = 0;
  let result: Download | undefined;
  try {
    const saved = await downloadAttachment(path, name, controller.signal, (received, total) => {
      if (controller.signal.aborted) return;
      const now = performance.now();
      if (!received) start = now;
      if (now - start >= 500) {
        speed = (received - previous) * 1000 / (now - start);
        previous = received;
        start = now;
      }
      update(path, { phase: 'saving', received, total, speed });
    });
    if (saved) result = { phase: saved };
  } catch {
    if (!controller.signal.aborted) result = { phase: 'failed' };
    controller.abort();
  } finally {
    if (active.get(path) === controller) {
      active.delete(path);
      update(path, result);
    }
  }
}
