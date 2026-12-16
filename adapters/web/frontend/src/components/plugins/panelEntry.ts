// Panel paths are always resolved against the selected Supervisor, never the static site.
export const PANEL_ENTRY_PATH_PATTERN = /^\/v1\/plugins\/[A-Za-z0-9_-]{1,64}\/web\//;

export const PANEL_ENTRY_REJECTED = '面板地址必须指向当前服务器上的插件静态资源';

export type PanelEntryResolution = { path: string; error?: undefined } | { path?: undefined; error: string };

export function resolvePanelEntry(entry: string, origin: string): PanelEntryResolution {
  let url: URL;
  try {
    url = new URL(entry, origin);
  } catch {
    return { error: '面板地址无效' };
  }
  if (url.origin !== origin || url.username || url.password || url.hash
      || !PANEL_ENTRY_PATH_PATTERN.test(url.pathname)) {
    return { error: PANEL_ENTRY_REJECTED };
  }
  return { path: url.pathname + url.search };
}
