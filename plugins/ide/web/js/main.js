/* 入口：监听宿主传入的文件和差异请求。 */
window.addEventListener('clonoth:panel-intent', ({ detail: intent }) => {
  if (!intent) return;
  if (intent.kind === 'open-file' && intent.path) {
    openFileTab(String(intent.path), false);
  } else if (intent.kind === 'open-diff' && intent.path && Array.isArray(intent.diffs)) {
    openDiffTab(String(intent.path), intent.diffs);
  }
});

// ── boot ─────────────────────────────────────────────────────────────────

renderTabs();
renderView();
