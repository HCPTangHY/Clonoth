import { apiBase, desktop, remoteOrigin } from '../../api/connection';
import { android, androidCall, androidSend } from '../../api/android';
import { instanceFetch, isInstance } from '../../api/instance';
import { useSettingsStore } from '../../store/settingsStore';

// Keep only preview bytes here. Each visible image owns its object URL, so
// eviction never breaks a visible image and unloading it releases the URL.
const MAX_IMAGES = 32;
const MAX_BYTES = 32 * 1024 * 1024;
const previews = new Map<string, Blob>();
let previewBytes = 0;

type Transfer = { controller: AbortController; result: Promise<Blob>; readers: number };
const transfers = new Map<string, Transfer>();

useSettingsStore.subscribe((next, prev) => {
  if (next.adminToken === prev.adminToken && next.isAuthenticated === prev.isAuthenticated) return;
  for (const transfer of transfers.values()) transfer.controller.abort();
  transfers.clear();
  previews.clear();
  previewBytes = 0;
});

export function forgetPreview(path: string) {
  const previous = previews.get(path);
  if (previous) {
    previews.delete(path);
    previewBytes -= previous.size;
  }
}

function rememberPreview(path: string, blob: Blob) {
  if (blob.size > MAX_BYTES) return;
  forgetPreview(path);
  previews.set(path, blob);
  previewBytes += blob.size;
  for (const key of previews.keys()) {
    if (previews.size <= MAX_IMAGES && previewBytes <= MAX_BYTES) break;
    forgetPreview(key);
  }
}

async function fetchFile(path: string, token: string, signal: AbortSignal): Promise<Response> {
  const response = await instanceFetch(path, {
    signal, redirect: 'error', credentials: 'omit', cache: 'no-store',
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response;
}

// Only session API paths enter this function. External URLs are rendered by
// the browser directly and must never receive the administrator credential.
export async function readPreview(path: string, signal: AbortSignal): Promise<Blob> {
  const { adminToken: token, isAuthenticated } = useSettingsStore.getState();
  if (!token || !isAuthenticated) throw new Error('请重新登录');
  signal.throwIfAborted();
  const cached = previews.get(path);
  if (cached) {
    previews.delete(path);
    previews.set(path, cached);
    return cached;
  }

  let transfer = transfers.get(path);
  if (!transfer) {
    const controller = new AbortController();
    transfer = { controller, result: fetchFile(path, token, controller.signal).then(response => response.blob()), readers: 0 };
    transfers.set(path, transfer);
  }
  const current = transfer;
  current.readers++;
  const release = () => {
    if (--current.readers || transfers.get(path) !== current) return;
    transfers.delete(path);
    if (signal.aborted) current.controller.abort();
  };
  signal.addEventListener('abort', release, { once: true });
  try {
    const blob = await current.result;
    // An old response can resolve even after the transport was cancelled.
    signal.throwIfAborted();
    current.controller.signal.throwIfAborted();
    rememberPreview(path, blob);
    return blob;
  } finally {
    signal.removeEventListener('abort', release);
    if (!signal.aborted) release();
  }
}

type DesktopWindow = Window & {
  showSaveFilePicker?: (options: { suggestedName: string; startIn: 'downloads' }) => Promise<FileSystemFileHandle>;
};

type Progress = (received: number, total: number) => void;

async function saveToDisk(handle: FileSystemFileHandle, path: string, token: string, signal: AbortSignal,
                          report: Progress) {
  signal.throwIfAborted();
  report(0, 0);
  const response = await fetchFile(path, token, signal);
  if (!response.body) throw new Error('未收到文件内容');
  const length = Number(response.headers.get('Content-Length'));
  const total = Number.isSafeInteger(length) && length > 0 && !response.headers.has('Content-Encoding') ? length : 0;
  let received = 0, last = -Infinity;
  const progress = new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, stream) {
      received += chunk.byteLength;
      // Hidden WebViews throttle animation frames and timers. Use stream events instead.
      const now = performance.now();
      if (now - last >= 250 || received === total) {
        last = now;
        report(received, total);
      }
      stream.enqueue(chunk);
    },
  });
  // pipeTo closes the destination on success and aborts uncommitted writes on failure.
  const output = await handle.createWritable();
  await response.body.pipeThrough(progress).pipeTo(output, { signal });
}

// Keep one 48 KiB chunk in flight. Image operations also work on ordinary
// HTTPS servers, without exposing their credentials or a remote URL to Android.
async function sendAndroidChunks(blob: Blob, name: string, mode: 'copy' | 'save' | 'session' | '', signal: AbortSignal,
                                 report?: Progress) {
  const transfer = crypto.randomUUID();
  const fields: Record<string, string> = mode ? { transfer, mode } : { transfer };
  let offset = 0;
  try {
    do {
      signal.throwIfAborted();
      const part = new Uint8Array(await blob.slice(offset, offset + 48 * 1024).arrayBuffer());
      const data = btoa(String.fromCharCode(...part));
      await androidCall('instanceChunk', remoteOrigin, {
        ...fields, name, offset: String(offset), total: String(blob.size), data,
      }, signal);
      offset += part.length;
      report?.(offset, blob.size);
    } while (offset < blob.size);
  } catch (error) {
    androidSend('instanceCancel', remoteOrigin, fields);
    throw error;
  }
}

export async function sendAndroidImage(blob: Blob, name: string, mode: 'copy' | 'save', signal: AbortSignal): Promise<void> {
  if (!android || !remoteOrigin || !blob.size) throw new Error('图片不可用。');
  if (blob.size > 32 * 1024 * 1024) throw new Error('图片超过 32 MB。');
  await sendAndroidChunks(blob, name, mode, signal);
}

// A virtual instance has no public download URL.
async function saveInstanceFile(path: string, name: string, token: string, signal: AbortSignal, report: Progress) {
  report(0, 0);
  const response = await fetchFile(path, token, signal);
  return saveBlob(await response.blob(), name, token, signal, '', report);
}

export async function savePluginDownload(name: string, fetchFile: (ticket: boolean) => Promise<Response>,
                                         signal: AbortSignal, ticketPath?: string) {
  const { adminToken, isAuthenticated } = useSettingsStore.getState();
  if (!isAuthenticated || !adminToken) throw new Error('请重新登录');
  const host = window as DesktopWindow;
  // Open the desktop picker while the initiating click still has user activation.
  const handle = desktop && host.showSaveFilePicker
    ? await host.showSaveFilePicker({ suggestedName: name, startIn: 'downloads' }) : null;
  signal.throwIfAborted();
  if (ticketPath && !desktop && !android && !isInstance(remoteOrigin)) {
    if (!/^\/plugins\/[a-zA-Z0-9_-]+\/download$/.test(ticketPath)) throw new Error('下载地址无效。');
    const { ticket } = await (await fetchFile(true)).json();
    signal.throwIfAborted();
    const current = useSettingsStore.getState();
    if (!current.isAuthenticated || current.adminToken !== adminToken) return;
    return submitDownload(ticketPath, ticket);
  }
  const response = await fetchFile(false);
  if (!handle) {
    const limit = 24 * 1024 * 1024;
    const tooLarge = '文件超过 Android 的 24 MiB 保存上限，请改用浏览器。';
    if (android && Number(response.headers.get('Content-Length')) > limit) {
      await response.body?.cancel();
      throw new Error(tooLarge);
    }
    const blob = await response.blob();
    if (android && blob.size > limit) throw new Error(tooLarge);
    const mode = android && !isInstance(remoteOrigin) ? 'session' : '';
    return saveBlob(blob, name, adminToken, signal, mode);
  }
  const body = response.body;
  if (!body) throw new Error('未收到文件内容。');
  const save = async () => body.pipeTo(await handle.createWritable(), { signal });
  if (navigator.locks) await navigator.locks.request('clonoth-download', { mode: 'shared', signal }, save);
  else await save();
}

async function saveBlob(blob: Blob, name: string, token: string, signal: AbortSignal, mode: '' | 'session', report?: Progress) {
  signal.throwIfAborted();
  const current = useSettingsStore.getState();
  if (!current.isAuthenticated || current.adminToken !== token) throw new Error('请重新登录');
  if (android) {
    await sendAndroidChunks(blob, name, mode, signal, report);
    return 'saved' as const;
  }
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob.slice(0, blob.size, 'application/octet-stream'));
  link.download = name.replace(/[\\/:*?"<>|\x00-\x1f]/g, '_') || 'attachment';
  link.rel = 'noopener noreferrer';
  link.hidden = true;
  document.body.append(link);
  try { link.click(); } finally {
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
  }
}

let downloadId = 0;

export async function downloadAttachment(path: string, name: string, signal: AbortSignal,
                                         report: Progress): Promise<'saved' | void> {
  const { adminToken, isAuthenticated } = useSettingsStore.getState();
  if (!isAuthenticated || !adminToken) throw new Error('请重新登录');
  if (!path.startsWith(`${apiBase}/sessions/`) || !path.includes('/file?')) throw new Error('附件地址无效');
  signal.throwIfAborted();
  const host = window as DesktopWindow;
  if (desktop && host.showSaveFilePicker) {
    // WebView2 needs the click's user activation. Do not await any HTTP call first.
    let handle: FileSystemFileHandle;
    try {
      handle = await host.showSaveFilePicker({ suggestedName: name.replace(/[\\/:*?"<>|]/g, '_'), startIn: 'downloads' });
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') return;
      throw error;
    }
    signal.throwIfAborted();
    const current = useSettingsStore.getState();
    if (!current.isAuthenticated || current.adminToken !== adminToken) throw new Error('请重新登录');
    const save = () => saveToDisk(handle, path, adminToken, signal, report);
    // Keep a shared Web Lock only while writing, so hidden downloads can run concurrently.
    if (navigator.locks) await navigator.locks.request('clonoth-download', { mode: 'shared', signal }, save);
    else await save();
    return 'saved';
  }

  if (isInstance(remoteOrigin)) return saveInstanceFile(path, name, adminToken, signal, report);

  // Ordinary browsers and legacy WebViews hand the transfer to the download manager.
  const response = await instanceFetch(path.replace('/file?', '/download-ticket?'), {
    method: 'POST', signal, redirect: 'error', credentials: 'omit', cache: 'no-store',
    headers: { Authorization: `Bearer ${adminToken}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const { ticket } = await response.json();
  signal.throwIfAborted();
  const current = useSettingsStore.getState();
  if (!current.isAuthenticated || current.adminToken !== adminToken) return;
  if (typeof ticket !== 'string' || !/^[a-zA-Z0-9_-]{43}$/.test(ticket)) throw new Error('下载凭证无效');

  if (android) {
    report(0, 0);
    await androidCall('download', remoteOrigin, { name, ticket }, signal);
    return 'saved';
  }

  submitDownload('/attachments/download', ticket);
}

function submitDownload(path: string, ticket: string) {
  if (typeof ticket !== 'string' || !/^[a-zA-Z0-9_-]{43}$/.test(ticket)) throw new Error('下载凭证无效');
  // A separate target keeps both the chat and the desktop WebView on their
  // original page. A failed response cannot run scripts in that frame.
  const frame = document.createElement('iframe');
  frame.hidden = true;
  frame.name = `clonoth-attachment-${++downloadId}`;
  frame.sandbox.add('allow-downloads');
  const form = document.createElement('form');
  form.method = 'post';
  form.action = apiBase + path;
  form.target = frame.name;
  const input = document.createElement('input');
  input.type = 'hidden';
  input.name = 'ticket';
  input.value = ticket;
  form.append(input);
  document.body.append(frame, form);
  try { form.submit(); } finally {
    form.remove();
    window.setTimeout(() => frame.remove(), 60_000);
  }
}
