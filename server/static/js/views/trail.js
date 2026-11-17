// =====================================================================
// 视图: DOA 历史余辉小图 / Trail
// 极坐标散点 + 连线, 显示最近方位角轨迹
// =====================================================================
import { store } from '../core/store.js';

const trailEl = document.getElementById('trail');
const ctx = trailEl.getContext('2d');

let W = 0, H = 0, DPR = 1;

function resize() {
  DPR = Math.min(window.devicePixelRatio || 1, 2);
  const r = trailEl.getBoundingClientRect();
  W = r.width; H = r.height;
  trailEl.width = Math.round(W * DPR);
  trailEl.height = Math.round(H * DPR);
  ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
}

function needsResize() {
  const r = trailEl.getBoundingClientRect();
  return Math.abs(r.width - W) > 1 || Math.abs(r.height - H) > 1;
}

export function init() {
  resize();
  window.addEventListener('resize', resize);
}

export function render(s) {
  if (needsResize()) resize();
  if (H < 10) return;

  ctx.clearRect(0, 0, W, H);
  const pad = 14;
  const w = W - pad * 2;
  const h = H - pad * 2;
  const cx = pad + w / 2;
  const cy = pad + h / 2;
  const rad = Math.min(w, h) / 2;

  // 网格
  ctx.strokeStyle = 'rgba(28,43,61,0.6)';
  ctx.lineWidth = 1;
  ctx.beginPath(); ctx.arc(cx, cy, rad, 0, Math.PI * 2); ctx.stroke();
  ctx.beginPath(); ctx.arc(cx, cy, rad * 0.5, 0, Math.PI * 2); ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(cx - rad, cy); ctx.lineTo(cx + rad, cy);
  ctx.moveTo(cx, cy - rad); ctx.lineTo(cx, cy + rad);
  ctx.stroke();

  const tr = s.trail;
  if (tr.length < 2) {
    ctx.fillStyle = 'rgba(90,102,113,0.6)';
    ctx.font = '10px monospace';
    ctx.textAlign = 'center';
    ctx.fillText('等待数据…', cx, cy);
    return;
  }

  // 连线
  ctx.lineWidth = 1.2;
  ctx.strokeStyle = 'rgba(255,180,84,0.35)';
  ctx.beginPath();
  tr.forEach((p, i) => {
    const a = p.az * Math.PI / 180;
    const d = rad * (0.4 + 0.55 * p.conf);
    const x = cx + Math.cos(a) * d;
    const y = cy + Math.sin(a) * d;
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  });
  ctx.stroke();

  // 散点
  tr.forEach((p, i) => {
    const age = i / tr.length;
    const a = p.az * Math.PI / 180;
    const d = rad * (0.4 + 0.55 * p.conf);
    const x = cx + Math.cos(a) * d;
    const y = cy + Math.sin(a) * d;
    ctx.beginPath();
    ctx.arc(x, y, 1.8, 0, Math.PI * 2);
    ctx.fillStyle = `rgba(255,180,84,${0.2 + age * 0.6})`;
    ctx.fill();
  });

  // 最新点高亮
  const last = tr[tr.length - 1];
  const la = last.az * Math.PI / 180;
  const ld = rad * (0.4 + 0.55 * last.conf);
  const lx = cx + Math.cos(la) * ld;
  const ly = cy + Math.sin(la) * ld;
  ctx.beginPath();
  ctx.arc(lx, ly, 3.5, 0, Math.PI * 2);
  ctx.fillStyle = '#ffd089';
  ctx.shadowColor = 'rgba(255,180,84,0.8)';
  ctx.shadowBlur = 8;
  ctx.fill();
  ctx.shadowBlur = 0;
}
