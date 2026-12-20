// File-link annotator for assistant messages.
// Declared in PLUGIN_META.client.annotators; loaded by the host's annotator
// registry as a blob ES module. Async results invalidate only matching spans.
// The host renders matched spans as clickable buttons that open the 'files'
// panel with the ide-private intent {kind:'open-file', path}.

// Resolve only literal path candidates seen in visible message fragments. The
// cache expires on access; neither past sessions nor timers refresh it.
const cache = new Map();
const pending = new Map();

function check(path, ctx) {
  const key = JSON.stringify([ctx.sessionId, path]);
  const hit = cache.get(key);
  if (hit && hit.until > Date.now()) return hit.exists;
  let batch = pending.get(ctx.sessionId);
  if (!batch) {
    batch = new Map();
    pending.set(ctx.sessionId, batch);
    setTimeout(() => flush(ctx, batch), 25);
  }
  if (!batch.has(path)) batch.set(path, new Set());
  if (ctx.invalidate) batch.get(path).add(ctx.invalidate);
  return false;
}

async function flush(ctx, batch) {
  pending.delete(ctx.sessionId);
  const paths = [...batch.keys()];
  const notify = new Set();
  for (let i = 0; i < paths.length; i += 128) {
    const chunk = paths.slice(i, i + 128).filter(path => {
      const listeners = batch.get(path);
      return !listeners.size || [...listeners].some(fn => !fn.signal.aborted);
    });
    if (document.hidden) break;
    if (!chunk.length) continue;
    try {
      const data = await ctx.request('/workspace/files?session_id=' + encodeURIComponent(ctx.sessionId), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(chunk),
      });
      const files = new Set(data.files);
      for (const path of chunk) {
        const exists = files.has(path);
        cache.set(JSON.stringify([ctx.sessionId, path]), { exists, until: Date.now() + 60_000 });
        if (cache.size > 2048) cache.delete(cache.keys().next().value);
        if (exists) for (const fn of batch.get(path)) notify.add(fn);
      }
    } catch { break; } // A failed check leaves plain text, never a polling loop.
  }
  for (const fn of notify) if (!fn.signal.aborted) fn();
}

// Match workspace-relative paths, including non-Latin filenames.
const _PATH_RE = /[\p{L}\p{N}_.@~-][\p{L}\p{N}_./@~-]*/gu;

function _looksLikePath(s) {
  if (!s || s.length < 3) return false;
  if (!/\.[A-Za-z0-9]{1,12}$/.test(s) && !s.includes('/')) return false;
  if (/^(https?:|mailto:|\d+\.\d+)/.test(s)) return false;
  return true;
}

export default function match(text, ctx) {
  const sid = (ctx && ctx.sessionId) || '';
  const out = [];

  if (!sid || document.hidden) return out;
  let candidates = 0;
  let m;
  _PATH_RE.lastIndex = 0;
  while ((m = _PATH_RE.exec(text))) {
    const p = m[0];
    if (text[m.index - 1] === '/' || !_looksLikePath(p)) continue;
    let norm = p;
    while (norm.startsWith('./')) norm = norm.slice(2);
    if (!norm || norm.length > 4096 || norm.startsWith('/') || norm.split('/').includes('..')) continue;
    if (++candidates > 128) break;
    if (!check(norm, ctx)) continue;
    out.push({
      start: m.index,
      end: m.index + p.length,
      open: { panel: 'files', intent: { kind: 'open-file', path: norm } },
    });
  }
  return out;
}
