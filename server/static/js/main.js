// =====================================================================
// 应用入口 / Main
// 职责: 初始化所有模块 + 组装渲染循环 + 启动实时连接
// 录制控制 / VAD 曲线 / VAD 阈值滑块全部内联于此, 不依赖额外文件
// =====================================================================
import { store } from './core/store.js';
import { init as initToast, toast } from './core/toast.js';
import { connectWS, closeWS } from './services/ws.js';
import {
  connect as apiConnect, disconnect as apiDisconnect, scan as apiScan,
  startRecording, stopRecording, listRecordings, recordingDownloadUrl,
  startMultiRecording, stopMultiRecording,
  setVadThreshold, setVoiceVadEnabled, classifierStatus as apiClassifierStatus,
  classifierConfig as apiClassifierConfig,
  birdStatus as apiBirdStatus, birdConfig as apiBirdConfig,
  speakerStatus as apiSpeakerStatus,
  speakerConfig as apiSpeakerConfig,
  speakerList as apiSpeakerList,
  speakerRegisterWav, speakerDelete,
  sessionStart, sessionStop, conversationLogs as apiConversationLogs,
  denoiseStatus as apiDenoiseStatus,
  denoiseConfig as apiDenoiseConfig,
  asrStatus as apiAsrStatus,
  asrConfig as apiAsrConfig,
} from './services/api.js';
import { clamp, $, debounce } from './utils.js';
import { VAD_ENERGY_MIN_DB, VAD_ENERGY_MAX_DB } from './config.js';

// 核心视图
import * as statusBadge from './views/status-badge.js';
import * as connectionPanel from './views/connection-panel.js';
import * as meters from './views/meters.js';
import * as radar from './views/radar.js';
import * as trail from './views/trail.js';
import * as readouts from './views/readouts.js';
import * as statsBar from './views/stats-bar.js';

const views = [statusBadge, connectionPanel, meters, readouts];

// ===================== 内联: VAD 能量曲线 =====================
const vadCanvas = document.getElementById('vadCanvas');
const vctx = vadCanvas.getContext('2d');
let VW = 0, VH = 0, VDPR = 1;

function vadResize() {
  VDPR = Math.min(window.devicePixelRatio || 1, 2);
  const r = vadCanvas.getBoundingClientRect();
  VW = r.width; VH = r.height;
  vadCanvas.width = Math.round(VW * VDPR);
  vadCanvas.height = Math.round(VH * VDPR);
  vctx.setTransform(VDPR, 0, 0, VDPR, 0, 0);
}

function vadNeedsResize() {
  const r = vadCanvas.getBoundingClientRect();
  return Math.abs(r.width - VW) > 1 || Math.abs(r.height - VH) > 1;
}

function drawVad(s) {
  if (vadNeedsResize()) vadResize();
  if (VW < 10 || VH < 10) return;
  vctx.clearRect(0, 0, VW, VH);

  const pad = { l: 28, r: 8, t: 8, b: 14 };
  const w = VW - pad.l - pad.r;
  const h = VH - pad.t - pad.b;
  if (w < 10 || h < 10) return;

  const minDb = VAD_ENERGY_MIN_DB;
  const maxDb = VAD_ENERGY_MAX_DB;
  const dbToY = (db) => pad.t + h * (1 - clamp((db - minDb) / (maxDb - minDb), 0, 1));
  const hist = s.vadHistory;
  const n = hist.length;
  const maxN = 180;

  // VAD 激活区域背景
  for (let i = 0; i < n; i++) {
    if (!hist[i].vad) continue;
    const x0 = pad.l + (i / maxN) * w;
    const x1 = pad.l + ((i + 1) / maxN) * w;
    vctx.fillStyle = 'rgba(134,239,172,0.10)';
    vctx.fillRect(x0, pad.t, Math.max(1, x1 - x0), h);
  }

  // 网格 + Y 刻度
  vctx.strokeStyle = 'rgba(28,43,61,0.5)';
  vctx.lineWidth = 1;
  vctx.font = '8.5px monospace';
  vctx.fillStyle = 'rgba(90,102,113,0.8)';
  vctx.textAlign = 'right'; vctx.textBaseline = 'middle';
  for (let db = minDb; db <= maxDb; db += 10) {
    const y = dbToY(db);
    vctx.beginPath();
    vctx.moveTo(pad.l, y); vctx.lineTo(VW - pad.r, y);
    vctx.stroke();
    vctx.fillText(db + '', pad.l - 4, y);
  }

  // 噪底线
  if (n > 0) {
    const noise = hist[n - 1].noise;
    const y = dbToY(noise);
    vctx.strokeStyle = 'rgba(90,102,113,0.7)';
    vctx.setLineDash([3, 3]);
    vctx.beginPath();
    vctx.moveTo(pad.l, y); vctx.lineTo(VW - pad.r, y);
    vctx.stroke();
    vctx.setLineDash([]);
    vctx.fillStyle = 'rgba(138,153,171,0.8)';
    vctx.textAlign = 'left';
    vctx.fillText('噪底 ' + noise.toFixed(0) + 'dB', pad.l + 4, y - 6);
  }

  // 阈值线 = 噪底 + threshold
  if (n > 0) {
    const thr = hist[n - 1].noise + hist[n - 1].threshold;
    const y = dbToY(thr);
    vctx.strokeStyle = 'rgba(255,180,84,0.6)';
    vctx.setLineDash([5, 3]);
    vctx.beginPath();
    vctx.moveTo(pad.l, y); vctx.lineTo(VW - pad.r, y);
    vctx.stroke();
    vctx.setLineDash([]);
    vctx.fillStyle = 'rgba(255,180,84,0.9)';
    vctx.textAlign = 'right';
    vctx.fillText('阈值 +' + hist[n - 1].threshold.toFixed(0) + 'dB', VW - pad.r - 4, y - 6);
  }

  // 能量曲线
  if (n >= 2) {
    vctx.beginPath();
    for (let i = 0; i < n; i++) {
      const x = pad.l + (i / (maxN - 1)) * w;
      const y = dbToY(hist[i].energy);
      if (i === 0) vctx.moveTo(x, y); else vctx.lineTo(x, y);
    }
    const lastX = pad.l + ((n - 1) / (maxN - 1)) * w;
    vctx.lineTo(lastX, pad.t + h);
    vctx.lineTo(pad.l, pad.t + h);
    vctx.closePath();
    const fg = vctx.createLinearGradient(0, pad.t, 0, pad.t + h);
    fg.addColorStop(0, 'rgba(94,234,212,0.25)');
    fg.addColorStop(1, 'rgba(94,234,212,0)');
    vctx.fillStyle = fg;
    vctx.fill();

    for (let i = 1; i < n; i++) {
      const x0 = pad.l + ((i - 1) / (maxN - 1)) * w;
      const y0 = dbToY(hist[i - 1].energy);
      const x1 = pad.l + (i / (maxN - 1)) * w;
      const y1 = dbToY(hist[i].energy);
      vctx.beginPath();
      vctx.moveTo(x0, y0); vctx.lineTo(x1, y1);
      vctx.lineWidth = 1.5;
      vctx.strokeStyle = hist[i].vad ? 'rgba(134,239,172,0.95)' : 'rgba(94,234,212,0.4)';
      vctx.stroke();
    }

    const ly = dbToY(hist[n - 1].energy);
    vctx.beginPath();
    vctx.arc(lastX, ly, 3, 0, Math.PI * 2);
    vctx.fillStyle = hist[n - 1].vad ? '#86efac' : '#5eead4';
    vctx.shadowColor = hist[n - 1].vad ? 'rgba(134,239,172,0.8)' : 'rgba(94,234,212,0.6)';
    vctx.shadowBlur = 6;
    vctx.fill();
    vctx.shadowBlur = 0;
  }

  vctx.strokeStyle = 'rgba(28,43,61,0.8)';
  vctx.lineWidth = 1;
  vctx.strokeRect(pad.l, pad.t, w, h);
}

// ===================== 内联: 录制控制 =====================
let btnRecStart, btnRecStop, btnRecRefresh, recStatusEl, recListEl;
let btnMultiStart, btnMultiStop, multiStatusEl;

function initRecording() {
  btnRecStart = $('btnRecStart');
  btnRecStop = $('btnRecStop');
  btnRecRefresh = $('btnRecRefresh');
  recStatusEl = $('recStatus');
  recListEl = $('recList');
  btnMultiStart = $('btnMultiStart');
  btnMultiStop = $('btnMultiStop');
  multiStatusEl = $('multiStatus');

  if (btnRecStart) btnRecStart.addEventListener('click', onRecStart);
  if (btnRecStop) btnRecStop.addEventListener('click', onRecStop);
  if (btnRecRefresh) btnRecRefresh.addEventListener('click', refreshRecList);
  if (btnMultiStart) btnMultiStart.addEventListener('click', onMultiStart);
  if (btnMultiStop) btnMultiStop.addEventListener('click', onMultiStop);
  refreshRecList();
}

async function onRecStart() {
  if (!btnRecStart) return;
  btnRecStart.disabled = true;
  try {
    const r = await startRecording();
    if (!r.ok) toast(r.msg || '无法开始录制', 'err');
    else toast('开始录制 ' + r.filename, 'ok');
  } catch (e) {
    toast('请求失败: ' + e, 'err');
  } finally {
    btnRecStart.disabled = false;
  }
}

async function onRecStop() {
  if (!btnRecStop) return;
  btnRecStop.disabled = true;
  try {
    const r = await stopRecording();
    if (!r.ok) toast(r.msg || '无法停止', 'err');
    else { toast('已保存 ' + r.filename + ` (${r.seconds}s)`, 'ok'); refreshRecList(); }
  } catch (e) {
    toast('请求失败: ' + e, 'err');
  } finally {
    btnRecStop.disabled = false;
  }
}

async function onMultiStart() {
  if (!btnMultiStart) return;
  btnMultiStart.disabled = true;
  try {
    const r = await startMultiRecording();
    if (!r.ok) toast(r.msg || '无法开始 4 麦独立录制', 'err');
    else toast('开始 4 麦独立录制 (MIC1-4 分轨)', 'ok');
  } catch (e) {
    toast('请求失败: ' + e, 'err');
  } finally {
    btnMultiStart.disabled = false;
  }
}

async function onMultiStop() {
  if (!btnMultiStop) return;
  btnMultiStop.disabled = true;
  try {
    const r = await stopMultiRecording();
    if (!r.ok) toast(r.msg || '无法停止', 'err');
    else {
      toast(`已保存 ${(r.filenames || []).length} 个麦克风文件 (${r.seconds}s)`, 'ok');
      refreshRecList();
    }
  } catch (e) {
    toast('请求失败: ' + e, 'err');
  } finally {
    btnMultiStop.disabled = false;
  }
}

async function refreshRecList() {
  try {
    const r = await listRecordings();
    if (r.ok) { store.setRecList(r.files); renderRecList(r.files); }
  } catch (e) { /* 忽略 */ }
}

function fmtSize(b) {
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b / 1024).toFixed(1) + ' KB';
  return (b / 1048576).toFixed(1) + ' MB';
}

function fmtTime(m) {
  const d = new Date(m * 1000);
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

function renderRecList(files) {
  if (!recListEl) return;
  if (!files || !files.length) {
    recListEl.innerHTML = '<div class="rec-empty">暂无录制文件</div>';
    return;
  }
  recListEl.innerHTML = '';
  files.forEach((f) => {
    const item = document.createElement('a');
    item.className = 'rec-item';
    item.href = recordingDownloadUrl(f.name);
    item.download = f.name;
    const tag = f.kind === 'multi'
      ? '<span style="font-size:10px;color:#7dd3fc;border:1px solid rgba(125,211,252,.4);border-radius:4px;padding:0 4px;margin-right:6px;">分轨</span>'
      : '';
    item.innerHTML =
      '<span class="rec-icon">●</span>' +
      '<span class="rec-name">' + tag + f.name + '</span>' +
      '<span class="rec-meta">' + fmtSize(f.size) + ' · ' + fmtTime(f.mtime) + '</span>';
    recListEl.appendChild(item);
  });
}

function renderRecording(s) {
  if (btnRecStart) {
    const canRecord = (s.connState === 'connected' || s.connState === 'streaming');
    btnRecStart.disabled = !canRecord || s.recording;
    btnRecStop.disabled = !s.recording;
    if (s.recording) {
      recStatusEl.innerHTML =
        '<span class="rec-dot"></span>' +
        '<span class="rec-time">' + s.recSec.toFixed(1) + 's</span>' +
        '<span class="rec-size">' + s.recMb.toFixed(1) + ' MB</span>';
      recStatusEl.classList.add('recording');
    } else {
      recStatusEl.innerHTML = '<span class="rec-idle">就绪 (4通道合成)</span>';
      recStatusEl.classList.remove('recording');
    }

    // 4 麦独立录制
    if (btnMultiStart) btnMultiStart.disabled = !canRecord || s.multiRecording;
    if (btnMultiStop) btnMultiStop.disabled = !s.multiRecording;
    if (multiStatusEl) {
      if (s.multiRecording) {
        multiStatusEl.innerHTML =
          '<span class="rec-dot"></span>' +
          '<span class="rec-time">' + s.multiSec.toFixed(1) + 's</span>' +
          '<span class="rec-size">' + s.multiMb.toFixed(1) + ' MB · ×4</span>';
        multiStatusEl.classList.add('recording');
      } else {
        multiStatusEl.innerHTML = '<span class="rec-idle">就绪 (MIC1-4 分轨)</span>';
        multiStatusEl.classList.remove('recording');
      }
    }
  }
}

// ===================== 内联: VAD 阈值滑块 =====================
let vadSlider, vadValEl;

function initVadSlider() {
  vadSlider = $('vadSlider');
  vadValEl = $('vadVal');
  if (!vadSlider) return;
  // 防抖: 拖动停止后才发请求, 避免频繁调用
  const sendDebounced = debounce(() => {
    const db = parseFloat(vadSlider.value);
    setVadThreshold(db).catch(() => {});
  }, 200);
  vadSlider.addEventListener('input', () => {
    const db = parseFloat(vadSlider.value);
    if (vadValEl) vadValEl.textContent = db.toFixed(1) + ' dB';
    store.setState({ vadThreshold: db });
    sendDebounced();
  });
}

// ===================== 内联: 人声 VAD 开关 =====================
function initVoiceVadSwitch() {
  const sw = $('voiceVadSwitch');
  if (!sw) return;
  // 从 store 同步开关状态 (store 从 WS frame / status 拿真实值)
  const syncFromStore = () => {
    const en = store.getState().voiceVadEnabled;
    if (typeof en === 'boolean' && sw.checked !== en) {
      sw.checked = en;
      const tag = $('vadTag');
      if (tag) {
        if (!en) { tag.textContent = '能量VAD'; tag.className = 'vad-tag energy'; }
      }
    }
  };
  store.subscribe(syncFromStore);
  syncFromStore();
  sw.addEventListener('change', () => {
    const on = sw.checked;
    setVoiceVadEnabled(on).catch(() => {});
    store.setState({ voiceVadEnabled: on });
    const tag = $('vadTag');
    if (!on && tag) { tag.textContent = '能量VAD'; tag.className = 'vad-tag energy'; }
    else if (on && tag) { tag.textContent = '静音'; tag.className = 'vad-tag'; }
  });
}

// ===================== 内联: 音频分类器面板 =====================
let clEnabledEl, clIntervalEl, clIntervalValEl;
let clStatusEl, clStatusTextEl, clIntervalTextEl;
let clResultsEl, clMsgEl;
let _clRenderSeq = 0;  // 防止间隔滑块拖动期间和 WS 事件打架

function initClassifier() {
  clEnabledEl = $('classifierEnabled');
  clIntervalEl = $('classifierInterval');
  clIntervalValEl = $('classifierIntervalVal');
  clStatusEl = $('classifierStatus');
  clStatusTextEl = $('classifierStatusText');
  clIntervalTextEl = $('classifierIntervalText');
  clResultsEl = $('classifierResults');
  clMsgEl = $('classifierMsg');
  if (!clEnabledEl) return;

  // 开关: 点击 -> 发请求 -> 成功后 setState
  clEnabledEl.addEventListener('change', async () => {
    const enabled = clEnabledEl.checked;
    clEnabledEl.disabled = true;
    try {
      const r = await apiClassifierConfig({ enabled });
      if (r.ok) {
        toast(enabled ? '已开启实时分类' : '已停止分类', enabled ? 'ok' : '');
        store.setClassifierConfig(r);
      } else {
        toast(r.msg || '操作失败', 'err');
        clEnabledEl.checked = store.getState().classifierEnabled;
      }
    } catch (e) {
      toast('请求失败: ' + e, 'err');
      clEnabledEl.checked = store.getState().classifierEnabled;
    } finally {
      clEnabledEl.disabled = false;
    }
  });

  // 间隔滑块: 防抖推送
  const sendIntervalDebounced = debounce(async () => {
    const interval = parseFloat(clIntervalEl.value);
    try {
      const r = await apiClassifierConfig({ interval });
      if (r.ok) store.setClassifierConfig(r);
    } catch (_) {}
  }, 300);
  clIntervalEl.addEventListener('input', () => {
    const interval = parseFloat(clIntervalEl.value);
    if (clIntervalValEl) clIntervalValEl.textContent = interval.toFixed(1) + ' s';
    // 先本地更新显示 (不触发 notify, 避免和 WS 异步覆盖竞争)
    _clRenderSeq++;
    store.setState({ classifierInterval: interval });
    sendIntervalDebounced();
  });

  // 启动时拉一次配置, 同步开关状态和模型就绪情况
  apiClassifierStatus().then((r) => {
    if (r && r.ok !== false) store.setClassifierConfig(r);
  }).catch(() => {});
}

/** 渲染分类器面板 (每次 setState 都会在 subscribe 调用) */
function renderClassifier(s) {
  if (!clEnabledEl) return;
  // 开关 (仅当和 store 不一致时同步, 防止用户正在点)
  if (clEnabledEl.checked !== s.classifierEnabled) {
    clEnabledEl.checked = !!s.classifierEnabled;
  }
  // 间隔滑块 (若当前不在拖动中才同步值)
  if (document.activeElement !== clIntervalEl) {
    const cur = parseFloat(clIntervalEl.value);
    if (Math.abs(cur - s.classifierInterval) > 0.01) {
      clIntervalEl.value = String(s.classifierInterval);
    }
  }
  if (clIntervalValEl) {
    clIntervalValEl.textContent = Number(s.classifierInterval || 2).toFixed(1) + ' s';
  }

  // ---- 状态行 ----
  let cls = '';
  let text = '就绪';
  if (s.classifierLoadError) {
    cls = 'error';
    text = s.classifierLoadError.length > 28
      ? s.classifierLoadError.slice(0, 28) + '…'
      : s.classifierLoadError;
  } else if (!s.classifierModelReady && !s.classifierEnabled) {
    cls = 'ready';
    text = '模型就绪, 点击开关开始';
  } else if (s.classifierEnabled) {
    if (s.classifierTs > 0 && s.classifierOk) {
      cls = 'running';
      text = `识别中 · 推理 ${Math.round(s.classifierInferMs || 0)}ms`;
    } else if (s.classifierTs > 0 && !s.classifierOk) {
      cls = 'running';
      text = s.classifierMsg || '运行中';
    } else {
      cls = 'ready';
      text = '已启用 · 累积音频中…';
    }
  } else {
    cls = '';
    text = '已关闭';
  }
  clStatusEl.className = 'classifier-status ' + cls;
  clStatusTextEl.textContent = text;
  clIntervalTextEl.textContent = '每 ' + Number(s.classifierInterval || 2).toFixed(1) + 's';

  // ---- 结果列表 ----
  const results = s.classifierResults || [];
  if (!results.length) {
    if (s.classifierEnabled) {
      const tip = (!s.classifierOk && s.classifierMsg) ? s.classifierMsg : '等待首次推理结果…';
      clResultsEl.innerHTML =
        '<div class="cl-empty">' + escapeHtml(tip) + '</div>';
    } else {
      clResultsEl.innerHTML =
        '<div class="cl-empty">点击右上角开关开启实时识别</div>';
    }
  } else {
    // 仅当 DOM 结构不一致时重建 (避免每 2s 破坏动画)
    const needRebuild = (clResultsEl.children.length !== results.length)
      || !clResultsEl.querySelector('.cl-row');
    if (needRebuild) {
      const frag = document.createDocumentFragment();
      results.forEach((r, i) => {
        const row = document.createElement('div');
        row.className = 'cl-row' + (i === 0 ? ' top' : '');
        row.dataset.label = r.label;
        row.innerHTML =
          '<div class="cl-label">' +
            '<span class="cl-rank">' + (i + 1) + '</span>' +
            '<span class="cl-name">' + escapeHtml(r.label) + '</span>' +
          '</div>' +
          '<div class="cl-score">0.00</div>' +
          '<div class="cl-bar-wrap"><div class="cl-bar"></div></div>';
        frag.appendChild(row);
      });
      clResultsEl.innerHTML = '';
      clResultsEl.appendChild(frag);
    }
    // 更新数值和条宽
    const rows = clResultsEl.querySelectorAll('.cl-row');
    results.forEach((r, i) => {
      const row = rows[i];
      if (!row) return;
      const top = i === 0;
      row.classList.toggle('top', top);
      const scoreEl = row.querySelector('.cl-score');
      if (scoreEl) scoreEl.textContent = Number(r.score || 0).toFixed(2);
      const barEl = row.querySelector('.cl-bar');
      if (barEl) {
        const pct = Math.max(0, Math.min(100, Number(r.score || 0) * 100));
        barEl.style.width = pct.toFixed(1) + '%';
      }
    });
  }

  // ---- 消息区 ----
  const msgMode = s.classifierEnabled && !s.classifierOk && s.classifierMsg
    && results.length === 0;
  if (msgMode) {
    const isInfo = /缓冲|等待|累积/.test(s.classifierMsg);
    clMsgEl.textContent = s.classifierMsg;
    clMsgEl.className = 'classifier-msg' + (isInfo ? ' info' : '');
    clMsgEl.style.display = '';
  } else {
    clMsgEl.style.display = 'none';
  }
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[c]);
}

// ===================== 鸟叫定位面板 (BirdNET) =====================
let bdEnabledEl, bdThresholdEl, bdThresholdValEl, bdIntervalEl, bdIntervalValEl;
let bdStatusEl, bdStatusTextEl, bdIntervalTextEl, bdResultsEl, bdMsgEl;

function initBird() {
  bdEnabledEl = $('birdEnabled');
  bdThresholdEl = $('birdThreshold');
  bdThresholdValEl = $('birdThresholdVal');
  bdIntervalEl = $('birdInterval');
  bdIntervalValEl = $('birdIntervalVal');
  bdStatusEl = $('birdStatus');
  bdStatusTextEl = $('birdStatusText');
  bdIntervalTextEl = $('birdIntervalText');
  bdResultsEl = $('birdResults');
  bdMsgEl = $('birdMsg');
  if (!bdEnabledEl) return;
  window.__BIRD_UI_READY__ = true;

  // 开关: 开启后服务器仅对检测到的鸟叫输出方位
  bdEnabledEl.addEventListener('change', async () => {
    const enabled = bdEnabledEl.checked;
    bdEnabledEl.disabled = true;
    try {
      const r = await apiBirdConfig({ enabled });
      if (r.ok) {
        toast(enabled ? '已开启: 只定位鸟叫声' : '已恢复: 定位所有声音',
          enabled ? 'ok' : '');
        store.setBirdConfig(r);
      } else {
        toast(r.msg || '操作失败', 'err');
        bdEnabledEl.checked = store.getState().birdEnabled;
      }
    } catch (e) {
      toast('请求失败: ' + e, 'err');
      bdEnabledEl.checked = store.getState().birdEnabled;
    } finally {
      bdEnabledEl.disabled = false;
    }
  });

  const sendThreshold = debounce(async () => {
    try {
      const r = await apiBirdConfig({ threshold: parseFloat(bdThresholdEl.value) });
      if (r.ok) store.setBirdConfig(r);
    } catch (_) {}
  }, 300);
  bdThresholdEl.addEventListener('input', () => {
    const v = parseFloat(bdThresholdEl.value);
    if (bdThresholdValEl) bdThresholdValEl.textContent = v.toFixed(2);
    store.setState({ birdThreshold: v });
    sendThreshold();
  });

  const sendInterval = debounce(async () => {
    try {
      const r = await apiBirdConfig({ interval: parseFloat(bdIntervalEl.value) });
      if (r.ok) store.setBirdConfig(r);
    } catch (_) {}
  }, 300);
  bdIntervalEl.addEventListener('input', () => {
    const v = parseFloat(bdIntervalEl.value);
    if (bdIntervalValEl) bdIntervalValEl.textContent = v.toFixed(1) + ' s';
    store.setState({ birdInterval: v });
    sendInterval();
  });

  // 启动时拉一次配置, 同步开关/模型状态
  apiBirdStatus().then((r) => {
    if (r && r.ok !== false) store.setBirdConfig(r);
  }).catch(() => {});
}

/** 渲染鸟叫定位面板 */
function renderBird(s) {
  if (!bdEnabledEl) return;

  if (bdEnabledEl.checked !== s.birdEnabled) {
    bdEnabledEl.checked = !!s.birdEnabled;
  }
  if (document.activeElement !== bdThresholdEl) {
    const cur = parseFloat(bdThresholdEl.value);
    if (Math.abs(cur - s.birdThreshold) > 0.001) {
      bdThresholdEl.value = String(s.birdThreshold);
    }
  }
  if (bdThresholdValEl) {
    bdThresholdValEl.textContent = Number(s.birdThreshold || 0.25).toFixed(2);
  }
  if (document.activeElement !== bdIntervalEl) {
    const cur = parseFloat(bdIntervalEl.value);
    if (Math.abs(cur - s.birdInterval) > 0.01) {
      bdIntervalEl.value = String(s.birdInterval);
    }
  }
  if (bdIntervalValEl) {
    bdIntervalValEl.textContent = Number(s.birdInterval || 1).toFixed(1) + ' s';
  }

  // ---- 状态行 ----
  let cls = '';
  let text = '已关闭';
  if (s.birdLoadError) {
    cls = 'error';
    text = s.birdLoadError.length > 28
      ? s.birdLoadError.slice(0, 28) + '…'
      : s.birdLoadError;
  } else if (s.birdEnabled) {
    if (s.birdActive) {
      cls = 'running';
      text = '鸟叫定位中 · ' + Number(s.birdScore || 0).toFixed(2);
    } else if (s.birdTs > 0) {
      cls = 'running';
      text = '未检测到鸟叫 · 最高 ' + Number(s.birdScore || 0).toFixed(2);
    } else if (s.birdModelReady) {
      cls = 'ready';
      text = '已启用 · 累积音频中…';
    } else {
      cls = 'ready';
      text = '模型加载中…';
    }
  } else if (s.birdModelReady) {
    cls = 'ready';
    text = '模型就绪, 开启后只定位鸟叫';
  } else {
    text = '模型未加载 (开启后加载)';
  }
  bdStatusEl.className = 'classifier-status ' + cls;
  bdStatusTextEl.textContent = text;
  bdIntervalTextEl.textContent = '每 ' + Number(s.birdInterval || 1).toFixed(1)
    + 's' + (s.birdInferMs > 0 ? ' · ' + Math.round(s.birdInferMs) + 'ms' : '');

  // ---- Top 物种 ----
  const top = s.birdTop || [];
  if (!s.birdEnabled) {
    bdResultsEl.innerHTML =
      '<div class="cl-empty">开启后仅在检测到鸟叫时输出方位</div>';
  } else if (!top.length) {
    bdResultsEl.innerHTML = '<div class="cl-empty">累积 3 秒音频后开始检测…</div>';
  } else {
    const needRebuild = (bdResultsEl.children.length !== top.length)
      || !bdResultsEl.querySelector('.cl-row');
    if (needRebuild) {
      const frag = document.createDocumentFragment();
      top.forEach((r, i) => {
        const row = document.createElement('div');
        row.className = 'cl-row' + (i === 0 ? ' top' : '');
        row.innerHTML =
          '<div class="cl-label">' +
            '<span class="cl-rank">' + (i + 1) + '</span>' +
            '<span class="cl-name">' + escapeHtml(r.species || r.label || '') + '</span>' +
          '</div>' +
          '<div class="cl-score">0.00</div>' +
          '<div class="cl-bar-wrap"><div class="cl-bar"></div></div>';
        frag.appendChild(row);
      });
      bdResultsEl.innerHTML = '';
      bdResultsEl.appendChild(frag);
    }
    const rows = bdResultsEl.querySelectorAll('.cl-row');
    top.forEach((r, i) => {
      const row = rows[i];
      if (!row) return;
      row.classList.toggle('top', i === 0);
      const nameEl = row.querySelector('.cl-name');
      if (nameEl) {
        nameEl.textContent = r.species || r.label || '';
        nameEl.title = (r.scientific || '') + ' / ' + (r.label || '');
      }
      const scoreEl = row.querySelector('.cl-score');
      if (scoreEl) scoreEl.textContent = Number(r.score || 0).toFixed(2);
      const barEl = row.querySelector('.cl-bar');
      if (barEl) {
        const pct = Math.max(0, Math.min(100, Number(r.score || 0) * 100));
        barEl.style.width = pct.toFixed(1) + '%';
      }
    });
  }

  if (bdMsgEl) bdMsgEl.style.display = 'none';
}

// ===================== 说话人识别面板 =====================
let spEnabledEl, spIntervalEl, spIntervalValEl, spThresholdEl, spThresholdValEl;
let spStatusEl, spStatusTextEl, spIntervalTextEl, spCurrentEl, spScoresEl;
let spMsgEl, spCountEl, smListEl, smAddBtn, smModalMask, smNameEl, smFileEl;
let smRegBtn, smCancelBtn, sessionStartBtn, sessionStopBtn, sessionIdText;
let convLogBodyEl, convCountEl;

function initSpeaker() {
  spEnabledEl = $('speakerEnabled');
  spIntervalEl = $('speakerInterval');
  spIntervalValEl = $('speakerIntervalVal');
  spThresholdEl = $('speakerThreshold');
  spThresholdValEl = $('speakerThresholdVal');
  spStatusEl = $('speakerStatus');
  spStatusTextEl = $('speakerStatusText');
  spIntervalTextEl = $('speakerIntervalText');
  spCurrentEl = $('speakerCurrent');
  spScoresEl = $('speakerScores');
  spMsgEl = $('speakerMsg');
  spCountEl = $('speakerCount');
  smListEl = $('smList');
  smAddBtn = $('smAddBtn');
  smModalMask = $('smModalMask');
  smNameEl = $('smName');
  smFileEl = $('smFile');
  smRegBtn = $('smRegBtn');
  smCancelBtn = $('smCancelBtn');
  sessionStartBtn = $('sessionStartBtn');
  sessionStopBtn = $('sessionStopBtn');
  sessionIdText = $('sessionIdText');
  convLogBodyEl = $('convLogBody');
  convCountEl = $('convCount');
  if (!spEnabledEl) return;

  // 开关
  spEnabledEl.addEventListener('change', async () => {
    const enabled = spEnabledEl.checked;
    spEnabledEl.disabled = true;
    try {
      const r = await apiSpeakerConfig({ enabled });
      if (r.ok) {
        toast(enabled ? '已开启说话人识别' : '已停止说话人识别',
              enabled ? 'ok' : '');
        store.setSpeakerConfig(r);
      } else {
        toast(r.msg || '操作失败', 'err');
        spEnabledEl.checked = store.getState().speakerEnabled;
      }
    } catch (e) {
      toast('请求失败: ' + e, 'err');
      spEnabledEl.checked = store.getState().speakerEnabled;
    } finally {
      spEnabledEl.disabled = false;
    }
  });

  // 间隔滑块
  const sendInterval = debounce(async () => {
    try {
      const r = await apiSpeakerConfig({ interval: parseFloat(spIntervalEl.value) });
      if (r.ok) store.setSpeakerConfig(r);
    } catch (_) {}
  }, 300);
  spIntervalEl.addEventListener('input', () => {
    const v = parseFloat(spIntervalEl.value);
    if (spIntervalValEl) spIntervalValEl.textContent = v.toFixed(1) + ' s';
    store.setState({ speakerInterval: v });
    sendInterval();
  });

  // 阈值滑块
  const sendThreshold = debounce(async () => {
    try {
      const r = await apiSpeakerConfig({ threshold: parseFloat(spThresholdEl.value) });
      if (r.ok) store.setSpeakerConfig(r);
    } catch (_) {}
  }, 300);
  spThresholdEl.addEventListener('input', () => {
    const v = parseFloat(spThresholdEl.value);
    if (spThresholdValEl) spThresholdValEl.textContent = v.toFixed(2);
    store.setState({ speakerThreshold: v });
    sendThreshold();
  });

  // 说话人注册弹窗
  smAddBtn.addEventListener('click', () => {
    smNameEl.value = '';
    smFileEl.value = '';
    smModalMask.style.display = '';
    setTimeout(() => smNameEl.focus(), 50);
  });
  const closeSmModal = () => {
    smModalMask.style.display = 'none';
    smNameEl.value = '';
    smFileEl.value = '';
  };
  smCancelBtn.addEventListener('click', closeSmModal);
  smModalMask.addEventListener('click', (e) => {
    if (e.target === smModalMask) closeSmModal();
  });
  smRegBtn.addEventListener('click', async () => {
    const name = smNameEl.value.trim();
    const file = smFileEl.files[0];
    if (!name) { toast('请输入说话人名称', 'err'); return; }
    if (!file) { toast('请选择 WAV 音频文件', 'err'); return; }
    smRegBtn.disabled = true;
    smRegBtn.textContent = '注册中…';
    try {
      const r = await speakerRegisterWav(file, name);
      if (r.ok) {
        toast(r.msg || '注册成功', 'ok');
        closeSmModal();
        await refreshSpeakerList();
      } else {
        toast(r.msg || '注册失败', 'err');
      }
    } catch (e) {
      toast('注册请求失败: ' + e, 'err');
    } finally {
      smRegBtn.disabled = false;
      smRegBtn.textContent = '确认';
    }
  });

  // 会话管理
  sessionStartBtn.addEventListener('click', async () => {
    try {
      const r = await sessionStart('实时会议');
      if (r.ok) {
        toast('会议已开始', 'ok');
        store.setSpeakerConfig({ session_id: r.session_id });
        sessionStartBtn.style.display = 'none';
        sessionStopBtn.style.display = '';
        sessionIdText.textContent = '会话: ' + r.session_id;
      } else {
        toast(r.msg || '开始失败', 'err');
      }
    } catch (e) {
      toast('请求失败: ' + e, 'err');
    }
  });
  sessionStopBtn.addEventListener('click', async () => {
    try {
      const r = await sessionStop();
      if (r.ok !== false) {
        toast('会议已结束', '');
        store.setSpeakerConfig({ session_id: '' });
        sessionStartBtn.style.display = '';
        sessionStopBtn.style.display = 'none';
        sessionIdText.textContent = '';
      }
    } catch (e) {
      toast('请求失败: ' + e, 'err');
    }
  });

  // 启动时拉取配置
  apiSpeakerStatus().then((r) => {
    if (r && r.ok !== false) store.setSpeakerConfig(r);
  }).catch(() => {});
  refreshSpeakerList();
}

async function refreshSpeakerList() {
  try {
    const r = await apiSpeakerList();
    if (r.ok) store.setSpeakerList(r.speakers || []);
  } catch (_) {}
}

function renderSpeaker(s) {
  if (!spEnabledEl) return;
  // 开关
  if (spEnabledEl.checked !== s.speakerEnabled) {
    spEnabledEl.checked = !!s.speakerEnabled;
  }
  // 滑块
  if (document.activeElement !== spIntervalEl) {
    spIntervalEl.value = String(s.speakerInterval);
  }
  if (spIntervalValEl) spIntervalValEl.textContent = Number(s.speakerInterval).toFixed(1) + ' s';
  if (document.activeElement !== spThresholdEl) {
    spThresholdEl.value = String(s.speakerThreshold);
  }
  if (spThresholdValEl) spThresholdValEl.textContent = Number(s.speakerThreshold).toFixed(2);

  // 状态行
  let cls = '';
  let text = '未启用';
  if (s.speakerLoadError) {
    cls = 'error';
    text = s.speakerLoadError.length > 24 ? s.speakerLoadError.slice(0, 24) + '…' : s.speakerLoadError;
  } else if (!s.speakerDbConnected && !s.speakerEnabled) {
    cls = 'ready';
    text = 'MySQL 未连接';
  } else if (s.speakerEnabled) {
    if (s.speakerTs > 0) {
      cls = 'running';
      text = `识别中 · ${Math.round(s.speakerInferMs || 0)}ms`;
    } else {
      cls = 'ready';
      text = '已启用 · 累积音频中…';
    }
  } else {
    text = '已关闭';
  }
  spStatusEl.className = 'classifier-status ' + cls;
  spStatusTextEl.textContent = text;
  spIntervalTextEl.textContent = '每 ' + Number(s.speakerInterval).toFixed(1) + 's';

  // 当前说话人
  const nameEl = spCurrentEl.querySelector('.sc-name');
  const azEl = $('scAz');
  if (nameEl) {
    if (s.speakerIsSilence) {
      nameEl.textContent = '（静音）';
      spCurrentEl.className = 'speaker-current silence';
      if (azEl) azEl.textContent = '';
    } else if (s.speakerName) {
      nameEl.textContent = s.speakerName;
      spCurrentEl.className = 'speaker-current ' + (s.speakerIsMatch ? 'match' : 'unknown');
      if (azEl) azEl.textContent = s.speakerAzimuth >= 0 ? s.speakerAzimuth.toFixed(0) + '°' : '';
    } else {
      nameEl.textContent = '—';
      spCurrentEl.className = 'speaker-current';
      if (azEl) azEl.textContent = '';
    }
  }

  // 得分列表
  const scores = s.speakerAllScores || [];
  if (scores.length && s.speakerEnabled) {
    spScoresEl.style.display = '';
    const needRebuild = spScoresEl.children.length !== scores.length
      || !spScoresEl.querySelector('.cl-row');
    if (needRebuild) {
      const frag = document.createDocumentFragment();
      scores.forEach((r, i) => {
        const row = document.createElement('div');
        row.className = 'cl-row' + (i === 0 ? ' top' : '');
        row.innerHTML =
          '<div class="cl-label"><span class="cl-rank">' + (i + 1) +
          '</span><span class="cl-name">' + escapeHtml(r.name) +
          '</span></div><div class="cl-score">0.00</div>' +
          '<div class="cl-bar-wrap"><div class="cl-bar"></div></div>';
        frag.appendChild(row);
      });
      spScoresEl.innerHTML = '';
      spScoresEl.appendChild(frag);
    }
    const rows = spScoresEl.querySelectorAll('.cl-row');
    scores.forEach((r, i) => {
      const row = rows[i]; if (!row) return;
      row.classList.toggle('top', i === 0);
      const sc = row.querySelector('.cl-score');
      if (sc) sc.textContent = Number(r.score || 0).toFixed(2);
      const bar = row.querySelector('.cl-bar');
      if (bar) bar.style.width = Math.max(0, Math.min(100, Number(r.score || 0) * 100)).toFixed(1) + '%';
    });
  } else {
    spScoresEl.style.display = 'none';
  }

  // 错误消息
  const msgMode = s.speakerEnabled && !s.speakerDbConnected;
  if (msgMode) {
    spMsgEl.textContent = 'MySQL 未连接, 对话记录无法保存';
    spMsgEl.className = 'classifier-msg';
    spMsgEl.style.display = '';
  } else {
    spMsgEl.style.display = 'none';
  }

  // 说话人列表
  if (spCountEl) spCountEl.textContent = String(s.speakerCount || 0);
  const list = s.speakerList || [];
  if (!list.length) {
    smListEl.innerHTML = '<div class="cl-empty">暂无已注册说话人</div>';
  } else {
    smListEl.innerHTML = list.map((sp) =>
      '<div class="sm-item">' +
      '<span class="sm-item-id">#' + sp.id + '</span>' +
      '<span class="sm-item-name">' + escapeHtml(sp.name) + '</span>' +
      '<span class="sm-del" data-id="' + sp.id + '" title="删除">✕</span>' +
      '</div>'
    ).join('');
    // 绑定删除
    smListEl.querySelectorAll('.sm-del').forEach((el) => {
      el.addEventListener('click', async () => {
        const id = parseInt(el.dataset.id);
        try {
          const r = await speakerDelete(id);
          if (r.ok) {
            toast('已删除', '');
            await refreshSpeakerList();
          } else {
            toast(r.msg || '删除失败', 'err');
          }
        } catch (e) {
          toast('请求失败: ' + e, 'err');
        }
      });
    });
  }

  // 会话状态
  if (s.speakerSessionId) {
    sessionStartBtn.style.display = 'none';
    sessionStopBtn.style.display = '';
    sessionIdText.textContent = '会话: ' + s.speakerSessionId;
  } else {
    sessionStartBtn.style.display = '';
    sessionStopBtn.style.display = 'none';
    sessionIdText.textContent = '';
  }

  // 对话记录
  const logs = s.conversationLogs || [];
  if (convCountEl) convCountEl.textContent = logs.length + ' 条';
  if (!logs.length) {
    convLogBodyEl.innerHTML = '<div class="cl-empty">开启说话人识别后自动记录</div>';
  } else {
    convLogBodyEl.innerHTML = logs.slice(0, 50).map((log) => {
      const t = new Date(Number(log.ts) * 1000);
      const ts = String(t.getHours()).padStart(2, '0') + ':' +
        String(t.getMinutes()).padStart(2, '0') + ':' +
        String(t.getSeconds()).padStart(2, '0');
      const name = log.speaker_name || '未知';
      const cls = log.is_match ? 'match' : 'unknown';
      const az = (log.azimuth || -1) >= 0 ? log.azimuth.toFixed(0) + '°' : '—';
      const sc = Number(log.score || 0).toFixed(2);
      return '<div class="conv-row ' + cls + '">' +
        '<span class="conv-time">' + ts + '</span>' +
        '<span class="conv-name">' + escapeHtml(name) + '</span>' +
        '<span class="conv-az">' + az + '</span>' +
        '<span class="conv-score">' + sc + '</span>' +
        '</div>';
    }).join('');
  }
}

// ===================== 语音识别 (ASR) 面板 =====================
let asrEnabledEl, asrIntervalEl, asrIntervalValEl, asrLanguageEl;
let asrStatusEl, asrStatusTextEl, asrIntervalTextEl;
let asrCurrentTextEl, asrLogEl, asrMsgEl;
const ASR_LANG_LABEL = { '': '自动', Chinese: '中文', English: '英文' };

function initAsr() {
  asrEnabledEl = $('asrEnabled');
  asrIntervalEl = $('asrInterval');
  asrIntervalValEl = $('asrIntervalVal');
  asrLanguageEl = $('asrLanguage');
  asrStatusEl = $('asrStatus');
  asrStatusTextEl = $('asrStatusText');
  asrIntervalTextEl = $('asrIntervalText');
  asrCurrentTextEl = $('asrCurrentText');
  asrLogEl = $('asrLog');
  asrMsgEl = $('asrMsg');
  if (!asrEnabledEl) return;

  // 开关
  asrEnabledEl.addEventListener('change', async () => {
    const enabled = asrEnabledEl.checked;
    asrEnabledEl.disabled = true;
    try {
      const r = await apiAsrConfig({ enabled, language: asrLanguageEl.value });
      if (r.ok) {
        toast(enabled ? '已开启实时语音转写' : '已停止语音转写', enabled ? 'ok' : '');
        store.setAsrConfig(r);
      } else {
        toast(r.msg || '操作失败', 'err');
        asrEnabledEl.checked = store.getState().asrEnabled;
      }
    } catch (e) {
      toast('请求失败: ' + e, 'err');
      asrEnabledEl.checked = store.getState().asrEnabled;
    } finally {
      asrEnabledEl.disabled = false;
    }
  });

  // 间隔滑块
  const sendInterval = debounce(async () => {
    try {
      const r = await apiAsrConfig({ interval: parseFloat(asrIntervalEl.value) });
      if (r.ok) store.setAsrConfig(r);
    } catch (_) {}
  }, 300);
  asrIntervalEl.addEventListener('input', () => {
    const v = parseFloat(asrIntervalEl.value);
    if (asrIntervalValEl) asrIntervalValEl.textContent = v > 0 ? v.toFixed(1) + ' s' : '连续';
    store.setState({ asrInterval: v });
    sendInterval();
  });

  // 语言选择
  asrLanguageEl.addEventListener('change', async () => {
    try {
      const r = await apiAsrConfig({ language: asrLanguageEl.value });
      if (r.ok) store.setAsrConfig(r);
      else toast(r.msg || '语言设置失败', 'err');
    } catch (e) {
      toast('请求失败: ' + e, 'err');
    }
  });

  // 启动时拉取配置
  apiAsrStatus().then((r) => {
    if (r && r.ok !== false) store.setAsrConfig(r);
  }).catch(() => {});
}

function renderAsr(s) {
  if (!asrEnabledEl) return;
  // 开关
  if (asrEnabledEl.checked !== s.asrEnabled) {
    asrEnabledEl.checked = !!s.asrEnabled;
  }
  // 间隔滑块
  if (document.activeElement !== asrIntervalEl) {
    asrIntervalEl.value = String(s.asrInterval);
  }
  if (asrIntervalValEl) {
    asrIntervalValEl.textContent = Number(s.asrInterval) > 0
      ? Number(s.asrInterval).toFixed(1) + ' s' : '连续';
  }
  // 语言选择
  if (asrLanguageEl && asrLanguageEl.value !== s.asrLanguage) {
    asrLanguageEl.value = s.asrLanguage || '';
  }

  // 状态行
  let cls = '';
  let text = '未启用';
  if (s.asrLoadError) {
    cls = 'error';
    text = s.asrLoadError.length > 26 ? s.asrLoadError.slice(0, 26) + '…' : s.asrLoadError;
  } else if (!s.asrModelReady && !s.asrEnabled) {
    cls = 'ready';
    text = '模型就绪, 点击开关开始转写';
  } else if (s.asrEnabled) {
    if (s.asrTs > 0) {
      cls = 'running';
      text = `转写中 · 推理 ${Math.round(s.asrInferMs || 0)}ms`;
    } else {
      cls = 'ready';
      text = '已启用 · 累积音频中…';
    }
  } else {
    text = '已关闭';
  }
  asrStatusEl.className = 'classifier-status ' + cls;
  asrStatusTextEl.textContent = text;
  asrIntervalTextEl.textContent = Number(s.asrInterval) > 0
    ? '每 ' + Number(s.asrInterval).toFixed(1) + 's' : '连续';

  // 当前识别文本
  if (asrCurrentTextEl) {
    if (s.asrText) {
      const lang = ASR_LANG_LABEL[s.asrLanguageDetected] || s.asrLanguageDetected || 'auto';
      asrCurrentTextEl.textContent = `[${lang}] ${s.asrText}`;
      asrCurrentTextEl.classList.add('has');
    } else if (s.asrEnabled) {
      asrCurrentTextEl.textContent = '正在聆听…';
      asrCurrentTextEl.classList.remove('has');
    } else {
      asrCurrentTextEl.textContent = '—';
      asrCurrentTextEl.classList.remove('has');
    }
  }

  // 转写记录
  const log = s.asrLog || [];
  if (!log.length) {
    if (asrLogEl) {
      asrLogEl.innerHTML = s.asrEnabled
        ? '<div class="cl-empty">等待首次转写结果…</div>'
        : '<div class="cl-empty">点击右上角开关开启实时转写</div>';
    }
  } else {
    if (asrLogEl) {
      asrLogEl.innerHTML = log.slice(0, 60).map((it) => {
        const t = new Date(Number(it.ts) * 1000);
        const ts = String(t.getHours()).padStart(2, '0') + ':' +
          String(t.getMinutes()).padStart(2, '0') + ':' +
          String(t.getSeconds()).padStart(2, '0');
        return '<div class="asr-row">' +
          '<span class="asr-row-time">' + ts + '</span>' +
          '<span class="asr-row-text">' + escapeHtml(it.text) + '</span>' +
          '</div>';
      }).join('');
    }
  }

  // 错误消息
  const msgMode = s.asrEnabled && !s.asrModelReady && s.asrLoadError;
  if (msgMode && asrMsgEl) {
    asrMsgEl.textContent = s.asrLoadError;
    asrMsgEl.className = 'classifier-msg';
    asrMsgEl.style.display = '';
  } else if (asrMsgEl) {
    asrMsgEl.style.display = 'none';
  }
}

// ===================== 降噪 / 工作流面板 =====================
let dnStatusEl, dnStatusTextEl, dnFlowEl;

function initDenoise() {
  dnStatusEl = $('denoiseStatus');
  dnStatusTextEl = $('denoiseStatusText');
  dnFlowEl = $('denoiseFlow');
  const radios = document.querySelectorAll('input[name="denoiseMode"]');
  if (!radios.length) return;

  radios.forEach((r) => {
    r.addEventListener('change', async () => {
      const mode = r.value;
      try {
        const res = await apiDenoiseConfig(mode);
        if (res.ok) {
          store.setDenoiseConfig(res);
          const labels = { off: '已关闭', sequential: '先降噪模式', parallel: '并行模式' };
          toast(labels[mode] || mode, mode === 'off' ? '' : 'ok');
        }
      } catch (e) {
        toast('请求失败: ' + e, 'err');
      }
    });
  });

  // 启动时拉取配置
  apiDenoiseStatus().then((r) => {
    if (r && r.ok !== false) store.setDenoiseConfig(r);
  }).catch(() => {});
}

function renderDenoise(s) {
  if (!dnFlowEl) return;
  // radio 同步
  const radios = document.querySelectorAll('input[name="denoiseMode"]');
  radios.forEach((r) => {
    if (r.value === s.denoiseMode) r.checked = true;
  });

  // 状态行
  let cls = '';
  let text = '未启用';
  if (s.denoiseLoadError) {
    cls = 'error';
    text = s.denoiseLoadError.length > 22 ? s.denoiseLoadError.slice(0, 22) + '…' : s.denoiseLoadError;
  } else if (s.denoiseEnabled && s.denoiseModelReady) {
    cls = 'running';
    text = `降噪中 · ${s.denoiseProcessedBlocks} 块`;
  } else if (s.denoiseEnabled && !s.denoiseModelReady) {
    cls = 'ready';
    text = '模型加载中…';
  } else if (!s.denoiseEnabled && s.denoiseModelReady) {
    cls = 'ready';
    text = '就绪';
  }
  dnStatusEl.className = 'classifier-status ' + cls;
  dnStatusTextEl.textContent = text;

  // 工作流示意高亮
  dnFlowEl.className = 'dn-flow ' + s.denoiseMode;
}

// ===================== 主流程 =====================
function init() {
  initToast();
  views.forEach((v) => v.init());
  radar.init();
  trail.init();
  statsBar.init();
  vadResize();
  initRecording();
  initVadSlider();
  initVoiceVadSwitch();
  initClassifier();
  initBird();
  initSpeaker();
  initAsr();
  initDenoise();

  store.subscribe((s) => {
    views.forEach((v) => v.render(s));
    renderRecording(s);
    renderClassifier(s);
    renderBird(s);
    renderSpeaker(s);
    renderAsr(s);
    renderDenoise(s);
  });

  connectWS();
  requestAnimationFrame(loop);
  window.addEventListener('resize', vadResize);
  window.addEventListener('beforeunload', closeWS);
}

function loop() {
  const s = store.getState();
  radar.render(s);
  drawVad(s);
  trail.render(s);
  statsBar.tickUptime(s);
  requestAnimationFrame(loop);
}

init();
