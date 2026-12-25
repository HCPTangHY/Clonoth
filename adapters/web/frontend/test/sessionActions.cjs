const { readFileSync } = require('node:fs');
const path = require('node:path');

// Use the real scripts; remote-origin tests also exercise the client-side pins.
const script = file => readFileSync(path.resolve(__dirname, '../../../../engine/builtin/session_transfer/web', file), 'utf8');
const exportScript = script('export.js');
exports.transfer = { name: 'session_transfer', web: { slots: [
  { slot_id: 'session_transfer.import', slot: 'session_browser_actions', script: script('import.js') },
  { slot_id: 'session_transfer.export', slot: 'session_item_actions', script: exportScript },
  { slot_id: 'session_transfer.browser_export', slot: 'session_browser_item_actions', script: exportScript },
] } };

exports.openBrowser = async page => {
  const button = name => page.getByRole('button', { name, exact: true });
  const narrow = page.viewportSize().width < 768;
  const toggle = page.getByTitle('收起侧栏');
  if (narrow) await toggle.click();
  await button('设置').click();
  if (narrow) await toggle.click();
  await button('系统').click();
  if (narrow) await page.mouse.click(page.viewportSize().width - 12, 140);
  await button('查看会话数详情').click();
};
