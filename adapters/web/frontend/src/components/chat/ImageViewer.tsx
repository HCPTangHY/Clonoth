import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { android } from '../../api/android';
import { desktop } from '../../api/connection';
import { Icon } from '../common';
import { cancelDownload, startDownload, useDownload } from './attachmentDownloads';
import { sendAndroidImage } from './attachmentResources';

interface Props {
  src: string;
  name: string;
  apiPath?: string;
  onClose: () => void;
}

const action = 'inline-flex min-h-11 min-w-11 items-center justify-center gap-2 rounded-none px-3 text-sm font-medium transition-all duration-150 hover:bg-white/10 active:scale-[0.98] focus-visible:ring-2 focus-visible:ring-zinc-300 disabled:opacity-40';

async function original(src: string, signal: AbortSignal) {
  // Never attach a session token or cookies to a Markdown image.
  const response = await fetch(src, { credentials: 'omit', referrerPolicy: 'no-referrer', signal });
  if (!response.ok) throw new Error();
  return response.blob();
}

async function asPng(image: HTMLImageElement, signal: AbortSignal): Promise<Blob> {
  const { naturalWidth: width, naturalHeight: height } = image;
  if (!width || !height || width * height > 32_000_000) throw new Error();
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext('2d');
  if (!context) throw new Error();
  if (new URL(image.src).origin === location.origin || image.src.startsWith('data:')) {
    context.drawImage(image, 0, 0);
  } else {
    // A cross-origin <img> can be displayed even when canvas access is denied.
    const bitmap = await createImageBitmap(await original(image.src, signal));
    try { context.drawImage(bitmap, 0, 0); } finally { bitmap.close(); }
  }
  return new Promise((resolve, reject) => canvas.toBlob(blob => blob ? resolve(blob) : reject(), 'image/png'));
}

async function saveDirect(src: string, name: string, signal: AbortSignal) {
  const suggestedName = name.replace(/[\\/:*?"<>|\x00-\x1f]/g, '_') || 'image';
  const host = window as Window & { showSaveFilePicker?: (options: { suggestedName: string }) => Promise<FileSystemFileHandle> };
  const handle = desktop && host.showSaveFilePicker ? await host.showSaveFilePicker({ suggestedName }) : null;
  const blob = await original(src, signal);
  signal.throwIfAborted();
  if (android) return sendAndroidImage(blob, suggestedName, 'save', signal);
  if (handle) return blob.stream().pipeTo(await handle.createWritable(), { signal });
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = suggestedName;
  try { link.click(); } finally { window.setTimeout(() => URL.revokeObjectURL(link.href), 60_000); }
  return 'started';
}

export function ImageViewer({ src, name, apiPath, onClose }: Props) {
  const modal = useRef<HTMLDialogElement>(null);
  const stage = useRef<HTMLDivElement>(null);
  const image = useRef<HTMLImageElement>(null);
  const controller = useRef<AbortController>();
  const [zoom, setZoom] = useState(1);
  const [size, setSize] = useState('');
  const [fitWidth, setFitWidth] = useState(0);
  const drag = useRef<{ x: number; y: number; left: number; top: number; moved: boolean }>();
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const task = useDownload(apiPath);
  const saving = task?.phase === 'saving' || task?.phase === 'preparing';

  useLayoutEffect(() => {
    const dialog = modal.current!;
    dialog.showModal();
    const back = (event: Event) => {
      event.preventDefault();
      event.stopImmediatePropagation();
      dialog.close();
    };
    window.addEventListener('clonoth:back', back, true);
    return () => {
      window.removeEventListener('clonoth:back', back, true);
      controller.current?.abort();
      dialog.close();
    };
  }, []);

  useLayoutEffect(() => {
    if (!size) return;
    const area = stage.current!;
    const photo = image.current!;
    const fit = () => setFitWidth(Math.min(photo.naturalWidth, area.clientWidth,
      area.clientHeight * photo.naturalWidth / photo.naturalHeight));
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(area);
    return () => observer.disconnect();
  }, [size]);

  useEffect(() => {
    const area = stage.current!;
    area.scrollLeft = (area.scrollWidth - area.clientWidth) / 2;
    area.scrollTop = (area.scrollHeight - area.clientHeight) / 2;
  }, [zoom, fitWidth]);

  async function perform(copy: boolean) {
    setNotice('');
    const { signal } = controller.current = new AbortController();
    setBusy(true);
    try {
      if (copy) {
        if (android) await sendAndroidImage(await asPng(image.current!, signal), 'image.png', 'copy', signal);
        else if (navigator.clipboard?.write && typeof ClipboardItem !== 'undefined') {
          // Call write in the click handler so the browser retains user activation.
          await navigator.clipboard.write([new ClipboardItem({ 'image/png': asPng(image.current!, signal) })]);
        } else {
          setNotice('当前环境不支持复制图片，请保存原图。');
          return;
        }
        setNotice('已复制图片');
      } else if (apiPath) {
        await startDownload(apiPath, name);
      } else {
        const result = await saveDirect(src, name, signal);
        setNotice(result === 'started' ? '已开始下载' : '已保存');
      }
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') return;
      setNotice(copy ? '无法复制图片，请检查剪贴板权限或保存原图。' : '无法保存，图片来源可能限制了下载。');
    } finally { setBusy(false); }
  }

  return createPortal(
    <dialog ref={modal} aria-label="图片预览" onClose={event => { if (!event.currentTarget.open) onClose(); }}
      onKeyDown={event => event.stopPropagation()} onClick={event => event.stopPropagation()}
      className="fixed inset-0 m-auto h-dvh max-h-none w-full max-w-none overflow-hidden rounded-none bg-transparent p-0 text-zinc-100 backdrop:bg-zinc-950/95">
      <div className="flex h-full flex-col gap-2 p-2 sm:p-4">
        <header className="flex items-center gap-3 pl-3">
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-medium" title={name}>{name}</div>
            <div className="text-xs tabular-nums text-zinc-400">{size}</div>
          </div>
          <button type="button" className={action} aria-label="关闭预览" onClick={() => modal.current?.close()}><Icon name="close" size={22} /></button>
        </header>
        <div ref={stage} className="flex min-h-0 flex-1 overflow-auto overscroll-contain"
          onClick={event => { if (event.target === event.currentTarget) modal.current?.close(); }}>
          <img ref={image} src={src} alt={name} referrerPolicy="no-referrer" draggable={false}
            className={`m-auto h-auto shrink-0 select-none ${zoom === 1 ? 'cursor-zoom-in' : 'cursor-grab active:cursor-grabbing'}`}
            style={fitWidth ? { width: fitWidth * zoom, maxWidth: 'none' } : { maxHeight: '100%' }}
            onPointerDown={event => {
              drag.current = undefined;
              if (zoom === 1 || event.pointerType !== 'mouse' || event.button !== 0) return;
              const area = stage.current!;
              event.currentTarget.setPointerCapture(event.pointerId);
              drag.current = { x: event.clientX, y: event.clientY, left: area.scrollLeft, top: area.scrollTop, moved: false };
            }}
            onPointerMove={event => {
              const start = drag.current;
              if (!start || !event.currentTarget.hasPointerCapture(event.pointerId)) return;
              const dx = event.clientX - start.x, dy = event.clientY - start.y;
              if (!start.moved && Math.hypot(dx, dy) < 4) return;
              start.moved = true;
              stage.current!.scrollTo(start.left - dx, start.top - dy);
            }}
            onClick={() => { if (!drag.current?.moved) setZoom(zoom === 1 ? 2 : 1); }}
            onLoad={event => setSize(`${event.currentTarget.naturalWidth} × ${event.currentTarget.naturalHeight}`)}
            onError={() => setNotice('图片加载失败，请关闭后重试。')} />
        </div>
        <div role="status" className="min-h-4 text-center text-xs text-zinc-300">
          {notice || (saving ? '正在保存…' : task?.phase === 'saved' ? '已保存' : task?.phase === 'failed' ? '保存失败，请重试。' : '')}
        </div>
        <footer className="mx-auto flex max-w-full flex-wrap items-center justify-center gap-1 rounded-none border border-white/10 bg-zinc-900 p-1">
          <button type="button" aria-label="缩小" className={action} disabled={zoom <= 1} onClick={() => setZoom(zoom - 0.5)}>−</button>
          <button type="button" aria-label="适应窗口" className={`${action} tabular-nums`} onClick={() => setZoom(1)}>{zoom === 1 ? '适应' : `${zoom}×`}</button>
          <button type="button" aria-label="放大" className={action} disabled={zoom >= 5} onClick={() => setZoom(zoom + 0.5)}>+</button>
          <span className="h-5 w-px bg-white/15" />
          <button type="button" className={action} aria-label="复制图片" disabled={busy || !size} onClick={() => void perform(true)}>
            <Icon name="content_copy" size={16} />复制
          </button>
          <button type="button" className={action} disabled={!saving && (busy || !size)}
            onClick={() => saving && apiPath ? cancelDownload(apiPath) : void perform(false)}>{saving ? '取消保存' : '保存原图'}</button>
        </footer>
      </div>
    </dialog>, document.body,
  );
}
