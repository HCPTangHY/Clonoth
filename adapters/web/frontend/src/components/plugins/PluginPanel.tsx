import { useEffect, useRef, useState } from 'react';
import { useSettingsStore } from '../../store/settingsStore';
import { useViewStore } from '../../store/viewStore';
import { Button, Icon } from '../common';
import { attachPanel } from './panelBridge';
import { panelDocument } from './panelDocument';

interface PluginPanelProps {
  entry: string;
  title: string;
  sessionId: string;
  onClose: () => void;
  overlayId?: string;
  chrome?: boolean;
}

// The key remounts the entire channel when the account, panel or session changes.
export function PluginPanel(props: PluginPanelProps) {
  const token = useSettingsStore(s => s.adminToken);
  if (!token) return <p role="status">请先登录</p>;
  return <PanelFrame key={JSON.stringify([props.entry, props.sessionId, token])} {...props} token={token} />;
}

function PanelFrame({ entry, title, sessionId, token, onClose, overlayId, chrome = true }: PluginPanelProps & { token: string }) {
  const frame = useRef<HTMLIFrameElement>(null);
  const close = useRef(onClose);
  close.current = onClose;
  const [attempt, retry] = useState(0);
  const [html, setHtml] = useState('');
  const [error, setError] = useState('');
  const [port, setPort] = useState<MessagePort>();
  const intent = useViewStore(state => state.panelOverlay.rightIntent);
  useEffect(() => {
    const controller = new AbortController();
    const id = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
    let owner = '';
    let dispose: (() => void) | undefined;
    const ready = (event: MessageEvent) => {
      if (!owner || event.origin !== 'null' || event.data?.panel !== id || !event.ports[0]
          || !frame.current || event.source !== frame.current.contentWindow) return;
      window.removeEventListener('message', ready);
      dispose = attachPanel(event.ports[0], owner, token, () => close.current());
      setPort(event.ports[0]);
    };
    setError('');
    window.addEventListener('message', ready);
    panelDocument(entry, sessionId, id, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      owner = result.owner;
      setHtml(result.html);
    }).catch(reason => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '面板加载失败');
    });
    return () => {
      window.removeEventListener('message', ready);
      controller.abort();
      dispose?.();
    };
  }, [entry, sessionId, token, attempt]);
  useEffect(() => {
    if (overlayId && port) port.postMessage({ type: 'clonoth:panel-intent', detail: intent });
  }, [overlayId, intent, port]);

  return (
    <div className="flex h-full min-h-0 flex-col">
      {chrome && (
        <div className="flex items-center justify-between border-b border-[var(--duties-border)] px-3 py-2">
          <div className="flex min-w-0 items-center gap-2">
            <Icon name="extension" size={14} />
            <span className="truncate font-mono text-xs font-semibold">{title}</span>
          </div>
          <button className="p-1 text-[var(--duties-tertiary)] transition-colors hover:text-[var(--duties-text)]" onClick={onClose} title="关闭面板" type="button">
            <Icon name="close" size={16} />
          </button>
        </div>
      )}
      {html ? (
        <iframe ref={frame} sandbox="allow-scripts allow-downloads" srcDoc={html} title={title}
          className="min-h-0 w-full flex-1 border-0 bg-[var(--duties-bg)]" />
      ) : (
        <div className="p-3 text-sm text-[var(--duties-secondary)]" role="status">
          {error ? <><p>{error}</p><Button className="mt-2" onClick={() => retry(n => n + 1)}>重试</Button></> : '正在加载面板…'}
        </div>
      )}
    </div>
  );
}
