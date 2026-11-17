// =====================================================================
// 视图: 右栏实时读数 / Readouts
// 订阅 store, 更新方位角/置信度/SNR/TDOA/方向分量/VAD/雷达叠层
// =====================================================================
import { $, signed } from '../utils.js';

let azBigEl, confSubEl, rAzEl, rConfEl, rSnrEl, rTxEl, rTyEl, rCosEl, rSinEl, vadTagEl;

export function init() {
  azBigEl = $('azBig');
  confSubEl = $('confSub');
  rAzEl = $('rAz');
  rConfEl = $('rConf');
  rSnrEl = $('rSnr');
  rTxEl = $('rTx');
  rTyEl = $('rTy');
  rCosEl = $('rCos');
  rSinEl = $('rSin');
  vadTagEl = $('vadTag');
}

export function render(s) {
  const d = s;
  azBigEl.textContent = d.vad ? String(d.az.toFixed(0)).padStart(3, ' ') : '---';
  confSubEl.textContent = d.windowReady
    ? (d.vad ? `置信度 ${d.confidence.toFixed(2)} · SNR ${d.snr.toFixed(1)}dB` : '静音 — 等待声源')
    : '填充窗口…';
  rAzEl.textContent = d.az.toFixed(1) + '°';
  rConfEl.textContent = d.confidence.toFixed(2);
  rSnrEl.textContent = (d.windowReady ? d.snr.toFixed(1) : '--') + ' dB';
  rTxEl.textContent = signed(d.tdoaX);
  rTyEl.textContent = signed(d.tdoaY);
  rCosEl.textContent = d.cosEst.toFixed(3);
  rSinEl.textContent = d.sinEst.toFixed(3);
  vadTagEl.textContent = d.vad ? '有声' : '静音';
  vadTagEl.className = 'vad-tag' + (d.vad ? ' active' : '');
}
