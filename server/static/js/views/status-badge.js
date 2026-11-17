// =====================================================================
// 视图: 顶栏状态徽标 / Status Badge
// 订阅 store.connState, 更新徽标样式与文案
// =====================================================================
import { store } from '../core/store.js';
import { $ } from '../utils.js';

const MSG_MAP = {
  idle: '未连接',
  connecting: '连接中…',
  connected: '已连接',
  streaming: '数据流',
  error: '连接错误',
  closed: '已断开',
};

let badgeEl, textEl;

export function init() {
  badgeEl = $('statusBadge');
  textEl = $('statusText');
}

export function render(s) {
  badgeEl.className = 'status-badge s-' + s.connState;
  textEl.textContent = s.connMsg || MSG_MAP[s.connState] || '未连接';
}
