// =====================================================================
// 视图: 极坐标雷达主显示 / Radar
// Canvas 绘制: 距离环/角度线/扫描线/余辉点/麦克风标记/DOA 光束
// 自适应尺寸 + 平滑插值方位角
// =====================================================================
import { MIC_ANGLES, SWEEP_SPEED } from '../config.js';
import { store } from '../core/store.js';
import { clamp } from '../utils.js';

const radarEl = document.getElementById('radar');
const ctx = radarEl.getContext('2d');

let W = 0, H = 0, CX = 0, CY = 0, RR = 0, DPR = 1;

function resize() {
  // DPR 上限 2: 高分屏手机 (DPR=3) 全分辨率渲染会导致每帧 9x 像素卡顿
  DPR = Math.min(window.devicePixelRatio || 1, 2);
  const r = radarEl.getBoundingClientRect();
  W = r.width; H = r.height;
  radarEl.width = Math.round(W * DPR);
  radarEl.height = Math.round(H * DPR);
  ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
  CX = W / 2; CY = H / 2;
  // 自适应边距: 保证角度刻度 (RR+16) 始终完整落在画布内,
  // 容器扁平/狭小时圆依然居中且不被裁切 (旧版固定 30px 会导致麦克风标签贴边被裁)
  const M = Math.max(24, Math.min(40, Math.min(W, H) * 0.11));
  RR = Math.max(20, Math.min(W, H) / 2 - M);
}

function needsResize() {
  const r = radarEl.getBoundingClientRect();
  return Math.abs(r.width - W) > 1 || Math.abs(r.height - H) > 1;
}

export function init() {
  resize();
  window.addEventListener('resize', resize);
}

export function render(s) {
  if (needsResize()) resize();
  if (W < 10 || H < 10) return;

  ctx.clearRect(0, 0, W, H);
  drawBackground();
  drawGrid();
  drawSweep(s);
  drawTrail(s.trail);
  drawMics();
  drawDoa(s);
  drawCenter();
}

function drawBackground() {
  const bg = ctx.createRadialGradient(CX, CY, 0, CX, CY, RR * 1.2);
  bg.addColorStop(0, 'rgba(255,180,84,0.04)');
  bg.addColorStop(1, 'rgba(0,0,0,0)');
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, W, H);
}

function drawGrid() {
  ctx.lineWidth = 1;
  // 距离环
  for (let i = 1; i <= 4; i++) {
    const rad = RR * i / 4;
    ctx.beginPath();
    ctx.arc(CX, CY, rad, 0, Math.PI * 2);
    ctx.strokeStyle = i === 4 ? 'rgba(36,52,71,0.9)' : 'rgba(28,43,61,0.55)';
    ctx.stroke();
  }
  // 角度辐射线 (每30°)
  ctx.strokeStyle = 'rgba(28,43,61,0.5)';
  for (let a = 0; a < 360; a += 30) {
    const rad = a * Math.PI / 180;
    ctx.beginPath();
    ctx.moveTo(CX, CY);
    ctx.lineTo(CX + Math.cos(rad) * RR, CY + Math.sin(rad) * RR);
    ctx.stroke();
  }
  // 角度刻度
  ctx.font = '10px monospace';
  ctx.fillStyle = 'rgba(90,102,113,0.8)';
  ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
  for (let a = 0; a < 360; a += 30) {
    const rad = a * Math.PI / 180;
    ctx.fillText(a + '°', CX + Math.cos(rad) * (RR + 16), CY + Math.sin(rad) * (RR + 16));
  }
}

function drawSweep(s) {
  s.sweep = (s.sweep + SWEEP_SPEED) % 360;
  if (!ctx.createConicGradient) return;
  const sw = s.sweep * Math.PI / 180;
  const g = ctx.createConicGradient(sw, CX, CY);
  g.addColorStop(0, 'rgba(255,180,84,0.10)');
  g.addColorStop(0.08, 'rgba(255,180,84,0)');
  g.addColorStop(1, 'rgba(255,180,84,0)');
  ctx.fillStyle = g;
  ctx.beginPath();
  ctx.arc(CX, CY, RR, 0, Math.PI * 2);
  ctx.fill();
}

function drawTrail(trail) {
  const n = trail.length;
  trail.forEach((p, i) => {
    const age = (n - i) / n;
    const alpha = age * 0.5 * (p.vad ? 1 : 0.3);
    const rad = p.az * Math.PI / 180;
    const dist = RR * (0.45 + 0.5 * p.conf);
    const px = CX + Math.cos(rad) * dist;
    const py = CY + Math.sin(rad) * dist;
    ctx.beginPath();
    ctx.arc(px, py, 2.5, 0, Math.PI * 2);
    ctx.fillStyle = `rgba(255,180,84,${alpha})`;
    ctx.fill();
  });
}

function drawMics() {
  MIC_ANGLES.forEach((ang, i) => {
    const rad = ang * Math.PI / 180;
    const mx = CX + Math.cos(rad) * RR;
    const my = CY + Math.sin(rad) * RR;
    ctx.beginPath();
    ctx.arc(mx, my, 6, 0, Math.PI * 2);
    ctx.fillStyle = 'rgba(13,20,30,0.95)';
    ctx.fill();
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = 'rgba(94,234,212,0.9)';
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(mx, my, 2, 0, Math.PI * 2);
    ctx.fillStyle = '#5eead4';
    ctx.fill();
    ctx.font = '9px monospace';
    ctx.fillStyle = 'rgba(138,153,171,0.9)';
    // 麦克风标签画在圆环内侧 (RR-15): 任何容器宽高比下都不会被画布边缘裁切
    ctx.fillText('M' + (i + 1), CX + Math.cos(rad) * (RR - 15), CY + Math.sin(rad) * (RR - 15));
  });
}

function drawDoa(s) {
  if (!(s.confidence > 0 || s.connState === 'streaming')) return;
  const rad = s.azDisp * Math.PI / 180;
  const len = RR * (0.25 + 0.7 * clamp(s.confidence, 0.1, 1));

  // 不确定锥
  const cone = clamp(28 - s.confidence * 24, 6, 28) * Math.PI / 180;
  const cg = ctx.createRadialGradient(CX, CY, 0, CX, CY, len);
  cg.addColorStop(0, `rgba(255,180,84,${0.05 + 0.12 * s.confidence})`);
  cg.addColorStop(1, 'rgba(255,180,84,0)');
  ctx.fillStyle = cg;
  ctx.beginPath();
  ctx.moveTo(CX, CY);
  ctx.arc(CX, CY, len, rad - cone, rad + cone);
  ctx.closePath();
  ctx.fill();

  // 主光束
  ctx.beginPath();
  ctx.moveTo(CX, CY);
  ctx.lineTo(CX + Math.cos(rad) * len, CY + Math.sin(rad) * len);
  ctx.lineWidth = 2.5;
  ctx.strokeStyle = `rgba(255,208,137,${0.6 + 0.4 * s.confidence})`;
  ctx.shadowColor = 'rgba(255,180,84,0.8)';
  ctx.shadowBlur = 14;
  ctx.stroke();
  ctx.shadowBlur = 0;

  // 端点光球
  const ex = CX + Math.cos(rad) * len;
  const ey = CY + Math.sin(rad) * len;
  const tg = ctx.createRadialGradient(ex, ey, 0, ex, ey, 12);
  tg.addColorStop(0, 'rgba(255,220,160,0.9)');
  tg.addColorStop(0.4, `rgba(255,180,84,${0.5 + 0.4 * s.confidence})`);
  tg.addColorStop(1, 'rgba(255,180,84,0)');
  ctx.fillStyle = tg;
  ctx.beginPath();
  ctx.arc(ex, ey, 12, 0, Math.PI * 2);
  ctx.fill();
  ctx.beginPath();
  ctx.arc(ex, ey, 3, 0, Math.PI * 2);
  ctx.fillStyle = '#ffe0b0';
  ctx.fill();
}

function drawCenter() {
  ctx.beginPath();
  ctx.arc(CX, CY, 3, 0, Math.PI * 2);
  ctx.fillStyle = 'rgba(255,180,84,0.7)';
  ctx.fill();
  ctx.beginPath();
  ctx.arc(CX, CY, 7, 0, Math.PI * 2);
  ctx.strokeStyle = 'rgba(255,180,84,0.2)';
  ctx.lineWidth = 1;
  ctx.stroke();
}
