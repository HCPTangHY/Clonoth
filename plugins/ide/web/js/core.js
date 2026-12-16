/* 基础层：面板接口、常量、DOM 引用与通用工具。 */

/* [AutoC 2026-08-24] IDE 面板：单主页 + 标签栏切换 + 文本编辑保存。
 *
 * 「文件」标签固定在第一、不可关闭，内容是工作区文件树。单击树中文件
 * 打开预览标签（斜体，至多一个，再单击别的文件时复用替换）；双击固定；
 * 编辑预览标签内容会自动将其固定（VSCode 语义）。文本文件直接可编辑，
 * 脏状态在标签上显示圆点，Ctrl+S 或状态栏按钮保存，写回走本插件注册的
 * PUT /v1/plugins/ide/file。 */

const bridge = window.__CLONOTH_PANEL__;
const { request: api, sessionId: SESSION_ID } = bridge;

const IMAGE_EXTS = new Set(['png','jpg','jpeg','gif','webp','svg','ico','bmp','avif']);

// 宿主按当前服务器保存缩进设置，面板无需访问浏览器存储。
const INDENT_STEPS = [2, 4, 8];
let indentWidth = INDENT_STEPS.includes(bridge.indent) ? bridge.indent : 2;
const MAX_TEXT_BYTES = 512 * 1024;
const TREE_TAB = '::tree';

const tabbarEl = document.getElementById('tabbar');
const viewEl = document.getElementById('view');
const statusbarEl = document.getElementById('statusbar');

// 文件和差异预览需要保留源字节，包括 JSON 原文中的空白。
async function readFile(path) {
  const file = await api('/sessions/' + encodeURIComponent(SESSION_ID)
    + '/file?path=' + encodeURIComponent(path));
  if (file instanceof Blob) return file;
  if (typeof file === 'string') return new Blob([file]);
  throw new Error('无法获取文件原文，请更新客户端。');
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function fmtSize(n) {
  if (n == null) return '';
  if (n > 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + 'M';
  if (n > 1024) return (n / 1024).toFixed(1) + 'K';
  return n + 'B';
}

function extOf(path) {
  const name = String(path).split('/').pop() || '';
  const dot = name.lastIndexOf('.');
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : '';
}

function baseName(path) {
  // diff 标签的 path 带 ' (diff)' 后缀，显示时剥离
  return String(path).replace(/ \(diff\)$/, '').split('/').pop() || String(path);
}
