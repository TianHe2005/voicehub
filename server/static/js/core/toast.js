// =====================================================================
// 通知 / Toast
// 轻量级提示, 自带生命周期管理
// =====================================================================
import { $ } from '../utils.js';

let wrapEl = null;

/** 初始化容器 (main.js 启动时调用一次) */
export function init() {
  wrapEl = $('toastWrap');
}

/**
 * 弹出通知
 * @param {string} msg 文本
 * @param {'ok'|'err'|''} kind 样式
 * @param {number} life 存活毫秒
 */
export function toast(msg, kind = '', life = 2400) {
  if (!wrapEl) init();
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = msg;
  wrapEl.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity .3s';
  }, life - 400);
  setTimeout(() => el.remove(), life);
}
