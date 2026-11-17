// =====================================================================
// 视图: 底部统计条 / Stats Bar
// 帧数/丢帧/数据量/运行时长/SNR
// =====================================================================
import { $ } from '../utils.js';

let framesEl, lostEl, mbEl, uptimeEl, snrEl;

export function init() {
  framesEl = $('stFrames');
  lostEl = $('stLost');
  mbEl = $('stMb');
  uptimeEl = $('stUptime');
  snrEl = $('stSnr');
}

export function render(s) {
  framesEl.textContent = s.frames.toLocaleString();
  lostEl.textContent = s.lost.toLocaleString();
  mbEl.innerHTML = s.mb.toFixed(1) + '<span class="small">MB</span>';
  snrEl.innerHTML = (s.windowReady ? s.snr.toFixed(0) : '--') + '<span class="small">dB</span>';
  // 运行时长由 main 循环单独更新 (避免订阅频率不足)
}

/** 运行时长独立刷新 (1Hz), 由动画帧驱动 */
export function tickUptime(s) {
  let sec = 0;
  if (s.streamingStart) sec = (performance.now() - s.streamingStart) / 1000;
  uptimeEl.innerHTML = sec.toFixed(1) + '<span class="small">s</span>';
}
