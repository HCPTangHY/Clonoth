// Composer URLs belong to ChatInput. Message files are fetched only on click,
// while message images are fetched only when their preview is on screen.
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Icon } from '../common';
import { ImageViewer } from './ImageViewer';
import { useSettingsStore } from '../../store/settingsStore';
import { apiBase } from '../../api/connection';
import { forgetPreview, readPreview } from './attachmentResources';
import { cancelDownload, downloadPercent, startDownload, useDownload } from './attachmentDownloads';

export type RenderableAttachment = {
  name?: string;
  size?: number;
  url?: string;
  type?: string;
  path?: string;
  mime_type?: string;
};

interface AttachmentListProps {
  attachments: readonly RenderableAttachment[];
  variant?: 'message' | 'composer';
  sessionId?: string;
  onRemove?: (index: number) => void;
}

const IMAGE_EXTENSIONS = new Set(['.apng', '.avif', '.bmp', '.gif', '.jpeg', '.jpg', '.png', '.webp']);
const ARCHIVE_EXTENSIONS = new Set(['.7z', '.gz', '.rar', '.tar', '.tgz', '.zip']);
const TEXT_EXTENSIONS = new Set(['.csv', '.json', '.log', '.md', '.py', '.ts', '.tsx', '.txt', '.yaml', '.yml']);

function cleanPath(value: string | undefined): string {
  return (value || '').replace(/\\/g, '/').replace(/^file:\/\//, '').trim();
}

function getExtension(value: string): string {
  const clean = value.split('?')[0].split('#')[0];
  const dot = clean.lastIndexOf('.');
  return dot >= 0 ? clean.slice(dot).toLowerCase() : '';
}

function safeDecodeURIComponent(value: string): string {
  try { return decodeURIComponent(value); } catch { return value; }
}

export function getAttachmentName(attachment: RenderableAttachment): string {
  const explicit = (attachment.name || '').trim();
  if (explicit) return explicit;
  const path = cleanPath(attachment.path) || cleanPath(attachment.url);
  if (path) return safeDecodeURIComponent(path.split('/').pop() || '附件');
  return '附件';
}

function getDirectUrl(attachment: RenderableAttachment): string | undefined {
  const url = (attachment.url || '').trim();
  if (url && /^(blob:|data:|https?:\/\/)/i.test(url)) return url;
  return undefined;
}

export function getAttachmentHref(attachment: RenderableAttachment, sessionId?: string): string | undefined {
  const direct = getDirectUrl(attachment);
  if (direct) return direct;
  const path = cleanPath(attachment.path) || cleanPath(attachment.url);
  if (!path) return undefined;
  const sid = encodeURIComponent(sessionId || '_default');
  // Runtime attachment copies are relative to the server root, even when
  // the active conversation uses a separate project workspace.
  const source = path.startsWith('data/attachments/') ? '&source=attachment' : '';
  return `${apiBase}/sessions/${sid}/file?path=${encodeURIComponent(path)}${source}`;
}

export function isImageAttachment(attachment: RenderableAttachment): boolean {
  const mime = (attachment.mime_type || '').toLowerCase();
  const name = getAttachmentName(attachment);
  const path = cleanPath(attachment.path) || cleanPath(attachment.url);
  // The server marks rejected raster images and SVG documents as files.
  if (attachment.type === 'file' || mime.startsWith('image/svg') || getExtension(path || name) === '.svg') return false;
  if (attachment.type === 'image' || mime.startsWith('image/')) return true;
  return IMAGE_EXTENSIONS.has(getExtension(name)) || IMAGE_EXTENSIONS.has(getExtension(path));
}

function getFileIcon(attachment: RenderableAttachment): string {
  const mime = (attachment.mime_type || '').toLowerCase();
  const name = getAttachmentName(attachment);
  const ext = getExtension(name);
  if (mime.startsWith('audio/')) return 'audio_file';
  if (mime.startsWith('video/')) return 'movie';
  if (mime === 'application/pdf' || ext === '.pdf') return 'picture_as_pdf';
  if (ARCHIVE_EXTENSIONS.has(ext)) return 'folder_zip';
  if (TEXT_EXTENSIONS.has(ext) || mime.startsWith('text/')) return 'description';
  return 'attach_file';
}

function formatAttachmentSize(size: number | undefined): string {
  if (!size || size <= 0) return '';
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${Math.max(1, Math.round(size / 1024))} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function getAttachmentMeta(attachment: RenderableAttachment): string {
  const size = formatAttachmentSize(attachment.size);
  const mime = (attachment.mime_type || '').trim();
  if (size && mime) return `${size} · ${mime}`;
  return size || mime;
}

interface ImagePreviewProps {
  name: string;
  meta: string;
  direct?: string;
  apiPath?: string;
  isComposer: boolean;
  removeButton: ReactNode;
}

function ImagePreview({ name, meta, direct, apiPath, isComposer, removeButton }: ImagePreviewProps) {
  const figure = useRef<HTMLElement>(null);
  const token = useSettingsStore(s => s.isAuthenticated ? s.adminToken : null);
  const [viewing, setViewing] = useState(false);
  const [inView, setVisible] = useState(isComposer || typeof IntersectionObserver === 'undefined');
  const visible = inView || viewing;
  const [preview, setPreview] = useState<{ token: string; url: string }>();
  const [failed, setFailed] = useState(false);
  // Retain the measured footprint when recycling an offscreen preview. This
  // keeps messages above the reader from collapsing underneath the scrollbar.
  const [size, setSize] = useState<{ width: number; height: number }>();

  useEffect(() => {
    if (isComposer || !figure.current || typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver(entries => setVisible(entries[entries.length - 1].isIntersecting));
    observer.observe(figure.current);
    return () => observer.disconnect();
  }, [isComposer]);

  useEffect(() => {
    if (!visible || !apiPath || !token || failed) return;
    const controller = new AbortController();
    let url: string | undefined;
    readPreview(apiPath, controller.signal).then(blob => {
      if (controller.signal.aborted || useSettingsStore.getState().adminToken !== token) return;
      url = URL.createObjectURL(blob);
      setPreview({ token, url });
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
      setPreview(undefined);
    };
  }, [apiPath, token, visible, failed]);

  const url = visible ? direct || (preview?.token === token ? preview?.url : undefined) : undefined;
  const image = url && !failed && (
    <img alt={name} src={url} referrerPolicy="no-referrer"
      className={isComposer ? 'h-20 w-20 object-cover' : 'max-h-72 max-w-full object-contain'}
      onLoad={e => setSize({ width: e.currentTarget.width, height: e.currentTarget.height })}
      onError={() => { if (apiPath) forgetPreview(apiPath); setFailed(true); }} />
  );
  return (
    <figure ref={figure} className="group relative inline-block max-w-full overflow-hidden border border-[var(--duties-border)] bg-[var(--duties-panel)]"
      title={meta ? `${name} · ${meta}` : name}>
      {image && url ? <>
        <button type="button" aria-label={`预览图片 ${name}`} onClick={() => setViewing(true)}
          className="block max-w-full cursor-zoom-in transition-all duration-150 hover:opacity-90 focus-visible:outline active:scale-[0.98]">{image}</button>
        {viewing && <ImageViewer src={url} name={name} apiPath={apiPath} onClose={() => setViewing(false)} />}
      </> : (
        <div style={size} className={`${isComposer ? 'h-20 w-20' : 'h-32 w-32'} flex max-w-full items-center justify-center text-[var(--duties-secondary)]`}>
          {!direct && (!apiPath || !token) ? (
            <span className="text-xs">{apiPath ? '请重新登录' : '缺少附件地址'}</span>
          ) : failed ? (
            <button type="button" className="text-xs underline hover:text-[var(--duties-text)]" onClick={() => setFailed(false)}>
              加载失败，重试
            </button>
          ) : <Icon name={visible ? 'progress_activity' : 'image'} size={20} className={visible ? 'animate-spin' : ''} />}
        </div>
      )}
      {removeButton}
      <figcaption className="max-w-56 truncate px-2 py-1 text-[0.68rem] text-[var(--duties-secondary)]">
        {name}{meta && <span className="text-[var(--duties-tertiary)]"> · {meta}</span>}
      </figcaption>
    </figure>
  );
}

function AttachmentItem({ attachment, index, isComposer, sessionId, onRemove }: {
  attachment: RenderableAttachment;
  index: number;
  isComposer: boolean;
  sessionId?: string;
  onRemove?: (index: number) => void;
}) {
  const name = getAttachmentName(attachment);
  const meta = getAttachmentMeta(attachment);
  const direct = getDirectUrl(attachment);
  const apiPath = direct ? undefined : getAttachmentHref(attachment, sessionId);
  const task = useDownload(!isComposer && !onRemove ? apiPath : undefined);
  const loading = task?.phase === 'preparing';
  const failed = task?.phase === 'failed';

  const removeButton = onRemove && (
    <button aria-label={`移除附件 ${name}`} type="button" onClick={() => onRemove(index)}
      className="absolute right-1 top-1 inline-flex h-6 w-6 items-center justify-center bg-[var(--duties-panel)] text-[var(--duties-text)] hover:bg-[var(--duties-accent)]">
      <Icon name="close" size={14} />
    </button>
  );
  if (isImageAttachment(attachment)) {
    return <ImagePreview name={name} meta={meta} direct={direct} apiPath={apiPath} isComposer={isComposer} removeButton={removeButton} />;
  }

  if (apiPath && task?.phase === 'saving') {
    const { received, total, speed } = task;
    const percent = downloadPercent(received, total);
    const amount = `${formatAttachmentSize(received) || '0 B'}${total ? ` / ${formatAttachmentSize(total)}` : ''}`;
    return (
      <div className="w-80 max-w-full space-y-2 border border-[var(--duties-border)] bg-[var(--duties-panel)] p-3 text-xs text-[var(--duties-secondary)]">
        <div className="flex items-center gap-2">
          <Icon name={getFileIcon(attachment)} size={18} />
          <span className="min-w-0 flex-1 truncate font-medium text-[var(--duties-text)]" title={name}>{name}</span>
          <span className="shrink-0 tabular-nums">{percent === null ? '保存中…' : `保存中 ${percent}%`}</span>
        </div>
        <div role="progressbar" aria-label={`${name} 下载进度`} aria-valuenow={percent ?? undefined} aria-valuetext={amount}
          className="h-1 overflow-hidden bg-[var(--duties-muted)]">
          <div className={`h-full bg-[var(--duties-accent)] ${percent === null ? 'w-full motion-safe:animate-pulse' : 'motion-safe:transition-[width] duration-150'}`}
            style={percent === null ? undefined : { width: `${percent}%` }} />
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 tabular-nums">
          <span>{amount}</span>
          {speed > 0 && <span>{formatAttachmentSize(Math.round(speed))}/s</span>}
          <button type="button" onClick={() => cancelDownload(apiPath)}
            className="px-2 py-1 transition-colors hover:bg-[var(--duties-muted)] focus-visible:outline">取消下载</button>
        </div>
      </div>
    );
  }

  const fileInner = (
    <>
      <Icon name={loading ? 'progress_activity' : getFileIcon(attachment)} size={18} className={loading ? 'animate-spin' : ''} />
      <span className="min-w-0 flex-1 truncate">{name}</span>
      {failed ? <span role="alert" className="shrink-0 text-red-500">下载失败，重试</span>
        : task?.phase === 'saved' ? <span role="status" className="shrink-0">已保存</span>
        : meta && <span className="truncate text-[var(--duties-tertiary)]">{meta}</span>}
    </>
  );
  const fileClass = `relative inline-flex ${isComposer ? 'max-w-72' : 'max-w-full'} items-center gap-2 border border-[var(--duties-border)] bg-[var(--duties-panel)] px-2 py-1.5 text-xs text-[var(--duties-secondary)] transition-colors hover:border-[var(--duties-text)] hover:text-[var(--duties-text)] ${onRemove ? 'pr-8' : ''}`;
  const title = meta ? `${name} · ${meta}` : name;
  if (isComposer || onRemove || (!apiPath && !direct)) {
    return <div className={fileClass} title={title}>{fileInner}{removeButton}</div>;
  }
  if (direct) {
    return <a className={fileClass} download={name} href={direct} rel="noopener noreferrer" target="_blank" title={title}>{fileInner}</a>;
  }
  return (
    <div className="flex max-w-full items-center gap-2">
      <button type="button" className={fileClass} title={title} disabled={loading}
        onClick={() => apiPath && startDownload(apiPath, name)}>{fileInner}</button>
      {loading && apiPath && <button type="button" onClick={() => cancelDownload(apiPath)}
        className="shrink-0 px-2 py-1 text-xs transition-colors hover:bg-[var(--duties-muted)] focus-visible:outline">取消下载</button>}
    </div>
  );
}

export function AttachmentList({ attachments, variant = 'message', sessionId, onRemove }: AttachmentListProps) {
  if (attachments.length === 0) return null;
  const isComposer = variant === 'composer';
  return (
    <div className={`${isComposer ? 'mb-2' : 'mt-2'} flex flex-wrap gap-2`}>
      {attachments.map((attachment, index) => (
        <AttachmentItem
          key={`${sessionId}:${index}:${attachment.url || attachment.path || attachment.name}`}
          attachment={attachment}
          index={index}
          isComposer={isComposer}
          sessionId={sessionId}
          onRemove={onRemove}
        />
      ))}
    </div>
  );
}
