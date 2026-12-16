// Runs inside the opaque-origin iframe before any plugin code. This script
// has no credential. Requests queue in the port until the parent attaches.
(() => {
  const boot = JSON.parse(document.currentScript.dataset.context);
  const { port1, port2 } = new MessageChannel();
  let sequence = 0;
  const pending = new Map();
  function send(op, args, signal) {
    return new Promise((resolve, reject) => {
      const id = ++sequence;
      const cancel = () => {
        pending.delete(id);
        port1.postMessage({ op: 'abort', id });
        reject(new DOMException('请求已取消', 'AbortError'));
      };
      if (signal?.aborted) return cancel();
      port1.postMessage({ op, id, args });
      signal?.addEventListener('abort', cancel, { once: true });
      pending.set(id, result => {
        signal?.removeEventListener('abort', cancel);
        if (result.error) reject(new Error(result.error));
        else resolve(result.value);
      });
    });
  }
  port1.onmessage = ({ data }) => {
    if (data.type === 'resize') boot.width = data.width;
    else if (data.type) window.dispatchEvent(new CustomEvent(data.type, { detail: data.detail }));
    else {
      pending.get(data.id)?.(data);
      pending.delete(data.id);
    }
  };
  window.__CLONOTH_PANEL__ = Object.freeze({
    sessionId: boot.sessionId,
    params: boot.params,
    indent: boot.indent,
    get viewportWidth() { return boot.width; },
    request: (path, init = {}) => send('request', [path, init.method, init.body, new Headers(init.headers).get('content-type')], init.signal),
    call: (...args) => send('call', args),
    close: () => send('close', []),
    openEditor: (key, params) => send('openEditor', [key, params]),
    closeEditor: key => send('closeEditor', [key]),
    alert: message => send('alert', [message]),
    confirm: message => send('confirm', [message]),
    prompt: (message, initial) => send('prompt', [message, initial]),
    changed: () => send('changed', []),
  });
  window.addEventListener('load', () => {
    window.parent.postMessage({ panel: boot.id }, boot.origin, [port2]);
  }, { once: true });
})();
