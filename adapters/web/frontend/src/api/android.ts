// AndroidX WebKit exposes this port only to the bundled Tauri origin. The
// activity ignores subframes. Credentials never enter WebView storage.
declare global {
  interface Window {
    __CLONOTH_ANDROID__?: boolean;
    ClonothAndroid?: {
      postMessage: (message: string) => void;
      onmessage: ((event: MessageEvent<string>) => void) | null;
    };
  }
}

export const android = typeof window !== 'undefined' && window.__CLONOTH_ANDROID__ === true;
const bridge = android && window.ClonothAndroid;
const pending = new Map<string, (value?: string) => void>();
if (bridge) bridge.onmessage = event => {
  const { id, value } = JSON.parse(event.data);
  pending.get(id)?.(value);
};

export function androidSend(action: string, origin: string, fields: Record<string, string> = {}) {
  if (!bridge) throw new Error('请更新 Android 系统 WebView 后重试。');
  bridge.postMessage(JSON.stringify({ action, origin, ...fields }));
}

export function androidCall(action: 'read' | 'write' | 'download' | 'instanceChunk' | 'permission' | 'workerStatus', origin: string,
                            fields: Record<string, string> = {}, signal?: AbortSignal): Promise<string> {
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
    const id = crypto.randomUUID();
    const cancel = () => {
      if (action === 'download') androidSend('cancel', origin, { transfer: id });
      finish();
    };
    const timeout = action === 'permission' ? 120000 : 15000;
    const timer = window.setTimeout(cancel, action === 'download' ? 3600000 : timeout);
    function finish(value?: string) {
      clearTimeout(timer);
      pending.delete(id);
      signal?.removeEventListener('abort', cancel);
      if (typeof value === 'string') resolve(value);
      else reject(new Error('Android 操作未完成，请重试。'));
    }
    pending.set(id, finish);
    signal?.addEventListener('abort', cancel, { once: true });
    try { androidSend(action, origin, { ...fields, id }); }
    catch { finish(); }
  });
}
