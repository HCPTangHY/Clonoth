import { scopedKey, serverOrigin } from '../../api/connection';
import { pluginApiRequest } from '../../api/supervisorClient';
import client from './panelClient.js?raw';
import { resolvePanelEntry } from './panelEntry';
import { applyHostTheme } from './themeBridge';

// A panel is an isolated document. Fetch its own resources with the active
// session, then run them without exposing a token, a parent DOM or cookies.
export async function panelDocument(entry: string, sessionId: string, id: string, signal: AbortSignal) {
  const resolved = resolvePanelEntry(entry, serverOrigin);
  if (!resolved.path) throw new Error(resolved.error);
  const base = new URL(resolved.path, serverOrigin);
  const owner = base.pathname.split('/')[3];
  const prefix = `/v1/plugins/${owner}/web/`;
  const read = async (path: string) => {
    const url = new URL(path, base);
    if (url.origin !== serverOrigin || url.username || url.password || !url.pathname.startsWith(prefix)
        || /%(?:2e|2f|5c|25)/i.test(url.pathname)) throw new Error('面板资源必须位于当前插件的 web 目录。');
    const result = await pluginApiRequest(url.pathname.slice(3) + url.search, { signal });
    if (typeof result === 'string') return result;
    if (result instanceof Blob) return result.text();
    throw new Error('无法读取面板资源。');
  };
  const html = await read(base.pathname);
  // Parse in an inert template, so even images cannot initiate host requests.
  const doc = document.implementation.createHTMLDocument('');
  doc.documentElement.innerHTML = html;
  doc.querySelectorAll('base, meta[http-equiv]').forEach(node => node.remove());
  const jsUrl = (text: string) => `data:text/javascript;charset=utf-8,${encodeURIComponent(text).replace(/'/g, '%27')}`;
  await Promise.all(Array.from(doc.querySelectorAll('script,link[rel="stylesheet"]'), async node => {
    if (node.tagName === 'LINK') {
      const css = await read(node.getAttribute('href') || '');
      node.setAttribute('href', 'data:text/css;charset=utf-8,' + encodeURIComponent(css));
    } else if (node.hasAttribute('src')) {
      node.setAttribute('src', jsUrl(await read(node.getAttribute('src')!)));
    } else if (node.getAttribute('type') === 'module') {
      // Single-file module dependencies, including the Goal panel.
      let script = node.textContent || '';
      for (const match of script.matchAll(/\bfrom\s+['"](\.\/[^'"]+)['"]/g)) {
        script = script.replace(match[0], `from "${jsUrl(await read(match[1]))}"`);
      }
      node.textContent = script;
    }
  }));
  applyHostTheme(doc);
  const runtime = doc.createElement('script');
  runtime.dataset.context = JSON.stringify({
    origin: window.location.origin, id, sessionId, params: Object.fromEntries(base.searchParams), width: window.innerWidth,
    indent: owner === 'ide' ? Number(localStorage.getItem(scopedKey('clonoth_ide_indent'))) : undefined,
  });
  runtime.textContent = client;
  const policy = doc.createElement('meta');
  policy.httpEquiv = 'Content-Security-Policy';
  policy.content = "default-src 'none'; script-src 'unsafe-inline' data:; style-src 'unsafe-inline' data:; img-src data: blob:; font-src data:; form-action 'none'; base-uri 'none'";
  doc.head.prepend(policy, runtime);
  return { owner, html: '<!doctype html>' + doc.documentElement.outerHTML };
}
