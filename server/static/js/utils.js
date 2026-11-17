// =====================================================================
// 工具函数 / Utils
// 纯函数, 无副作用, 无依赖
// =====================================================================

/** 限制数值到 [a, b] 区间 */
export function clamp(v, a, b) {
  return Math.max(a, Math.min(b, v));
}

/** 线性插值 */
export function lerp(a, b, t) {
  return a + (b - a) * t;
}

/** 取角度差到 [-180, 180], 用于最短路径插值 */
export function angleDiff(target, current) {
  return ((target - current + 540) % 360) - 180;
}

/** DOM id 查询快捷 */
export function $(id) {
  return document.getElementById(id);
}

/** 创建元素 + 属性 */
export function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else node.setAttribute(k, v);
  }
  for (const c of children) node.appendChild(c);
  return node;
}

/** 格式化 dBFS 显示 */
export function formatDb(db) {
  return db <= -90 ? '-∞' : db.toFixed(1);
}

/** dBFS -> 电平条百分比 */
export function dbToPercent(db, minDb, maxDb) {
  return clamp((db - minDb) / (maxDb - minDb) * 100, 0, 100);
}

/** 带符号整数显示 */
export function signed(n) {
  return (n > 0 ? '+' : '') + n;
}

/** 防抖 */
export function debounce(fn, ms) {
  let t;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}
