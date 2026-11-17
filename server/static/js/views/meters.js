// =====================================================================
// 视图: 4 路电平表 / Meters
// 订阅 store.levels, 更新电平条宽度与数值
// =====================================================================
import { METER_MIN_DB, METER_MAX_DB } from '../config.js';
import { $, dbToPercent, formatDb } from '../utils.js';

let fills = [];
let vals = [];

export function init() {
  fills = [1, 2, 3, 4].map((i) => $('mf' + i));
  vals = [1, 2, 3, 4].map((i) => $('lv' + i));
}

export function render(s) {
  const lvls = s.levels;
  for (let i = 0; i < 4; i++) {
    const db = lvls[i];
    fills[i].style.width = dbToPercent(db, METER_MIN_DB, METER_MAX_DB) + '%';
    vals[i].textContent = formatDb(db);
  }
}
