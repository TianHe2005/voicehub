/* ========================================================================
   增强声源定位页前端逻辑
   - WebSocket 实时接收 active_speakers, 渲染多说话人雷达
   - 每槽位独立颜色光束 + 端点光球 + 活跃度环
   - 控制: 启停 / 噪声过滤 / 灵敏度 / 身份阈值 / 重置
   - 校准: 单点 / 多点 / 抗噪 三项测试结果展示
   ======================================================================== */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  // 槽位配色 (循环): 琥珀/青/绿/红/紫/蓝
  var SLOT_COLORS = ['#ffb454', '#5eead4', '#86efac', '#f87171', '#c084fc', '#60a5fa'];

  // ---- 雷达 Canvas ----
  var radar = $('lcRadar');
  var ctx = radar.getContext('2d');
  var W = 0, H = 0, CX = 0, CY = 0, RR = 0, DPR = 1;
  var sweep = 0;
  var speakers = [];        // 最新一帧的活跃槽位
  var smoothAz = {};        // slot_id -> 平滑方位 (插值)
  var trail = [];           // 余辉点 [{x,y,color,age}]

  function resize() {
    DPR = Math.min(window.devicePixelRatio || 1, 2);
    var r = radar.getBoundingClientRect();
    W = r.width; H = r.height;
    radar.width = Math.round(W * DPR);
    radar.height = Math.round(H * DPR);
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    CX = W / 2; CY = H / 2;
    var M = Math.max(24, Math.min(40, Math.min(W, H) * 0.11));
    RR = Math.max(20, Math.min(W, H) / 2 - M);
  }
  function needsResize() {
    var r = radar.getBoundingClientRect();
    return Math.abs(r.width - W) > 1 || Math.abs(r.height - H) > 1;
  }
  function init() {
    resize();
    window.addEventListener('resize', resize);
    requestAnimationFrame(loop);
  }

  function loop() {
    if (needsResize()) resize();
    if (W < 10 || H < 10) { requestAnimationFrame(loop); return; }
    ctx.clearRect(0, 0, W, H);
    drawBackground();
    drawGrid();
    drawSweep();
    drawTrail();
    drawMics();
    drawSpeakers();
    drawCenter();
    requestAnimationFrame(loop);
  }

  function drawBackground() {
    var g = ctx.createRadialGradient(CX, CY, 0, CX, CY, RR * 1.2);
    g.addColorStop(0, 'rgba(255,180,84,0.04)');
    g.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, W, H);
  }

  function drawGrid() {
    ctx.lineWidth = 1;
    for (var i = 1; i <= 4; i++) {
      var rad = RR * i / 4;
      ctx.beginPath();
      ctx.arc(CX, CY, rad, 0, Math.PI * 2);
      ctx.strokeStyle = (i === 4) ? 'rgba(36,52,71,0.9)' : 'rgba(28,43,61,0.55)';
      ctx.stroke();
    }
    ctx.strokeStyle = 'rgba(28,43,61,0.5)';
    for (var a = 0; a < 360; a += 30) {
      var ar = a * Math.PI / 180;
      ctx.beginPath();
      ctx.moveTo(CX, CY);
      ctx.lineTo(CX + Math.cos(ar) * RR, CY + Math.sin(ar) * RR);
      ctx.stroke();
    }
    ctx.font = '10px ui-monospace, monospace';
    ctx.fillStyle = 'rgba(90,102,113,0.8)';
    ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    for (var a2 = 0; a2 < 360; a2 += 30) {
      var ar2 = a2 * Math.PI / 180;
      ctx.fillText(a2 + '°', CX + Math.cos(ar2) * (RR + 16), CY + Math.sin(ar2) * (RR + 16));
    }
  }

  function drawSweep() {
    sweep = (sweep + 1.2) % 360;
    if (!ctx.createConicGradient) return;
    var sw = sweep * Math.PI / 180;
    var g = ctx.createConicGradient(sw, CX, CY);
    g.addColorStop(0, 'rgba(255,180,84,0.10)');
    g.addColorStop(0.08, 'rgba(255,180,84,0)');
    g.addColorStop(1, 'rgba(255,180,84,0)');
    ctx.fillStyle = g;
    ctx.beginPath();
    ctx.arc(CX, CY, RR, 0, Math.PI * 2);
    ctx.fill();
  }

  function drawTrail() {
    var keep = [];
    for (var i = 0; i < trail.length; i++) {
      var p = trail[i];
      p.age += 1;
      if (p.age > 30) continue;
      var alpha = (1 - p.age / 30) * 0.5;
      ctx.beginPath();
      ctx.arc(p.x, p.y, 2.5, 0, Math.PI * 2);
      ctx.fillStyle = hexA(p.color, alpha);
      ctx.fill();
      keep.push(p);
    }
    trail = keep;
  }

  function drawMics() {
    var angles = [0, 90, 180, 270];
    for (var i = 0; i < angles.length; i++) {
      var ang = angles[i] * Math.PI / 180;
      var mx = CX + Math.cos(ang) * RR;
      var my = CY + Math.sin(ang) * RR;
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
      ctx.font = '9px ui-monospace, monospace';
      ctx.fillStyle = 'rgba(138,153,171,0.9)';
      ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
      ctx.fillText('M' + (i + 1), CX + Math.cos(ang) * (RR - 15), CY + Math.sin(ang) * (RR - 15));
    }
  }

  function drawSpeakers() {
    if (!speakers.length) return;
    for (var i = 0; i < speakers.length; i++) {
      var s = speakers[i];
      var color = SLOT_COLORS[(s.slot_id - 1) % SLOT_COLORS.length];
      // 平滑插值方位
      if (smoothAz[s.slot_id] === undefined) smoothAz[s.slot_id] = s.az_deg;
      else {
        // 圆周插值
        var diff = ((s.az_deg - smoothAz[s.slot_id] + 540) % 360) - 180;
        smoothAz[s.slot_id] = (smoothAz[s.slot_id] + diff * 0.3 + 360) % 360;
      }
      var az = smoothAz[s.slot_id] * Math.PI / 180;
      var conf = Math.max(0.1, Math.min(1, s.confidence));
      var len = RR * (0.3 + 0.6 * conf);
      // 不确定锥
      var cone = (28 - conf * 24) * Math.PI / 180;
      var cg = ctx.createRadialGradient(CX, CY, 0, CX, CY, len);
      cg.addColorStop(0, hexA(color, 0.05 + 0.12 * conf));
      cg.addColorStop(1, hexA(color, 0));
      ctx.fillStyle = cg;
      ctx.beginPath();
      ctx.moveTo(CX, CY);
      ctx.arc(CX, CY, len, az - cone, az + cone);
      ctx.closePath();
      ctx.fill();
      // 主光束
      ctx.beginPath();
      ctx.moveTo(CX, CY);
      ctx.lineTo(CX + Math.cos(az) * len, CY + Math.sin(az) * len);
      ctx.lineWidth = 2.5;
      ctx.strokeStyle = hexA(color, 0.6 + 0.4 * conf);
      ctx.shadowColor = hexA(color, 0.8);
      ctx.shadowBlur = 14;
      ctx.stroke();
      ctx.shadowBlur = 0;
      // 端点光球
      var ex = CX + Math.cos(az) * len;
      var ey = CY + Math.sin(az) * len;
      var tg = ctx.createRadialGradient(ex, ey, 0, ex, ey, 14);
      tg.addColorStop(0, hexA(color, 0.9));
      tg.addColorStop(0.4, hexA(color, 0.5 + 0.4 * conf));
      tg.addColorStop(1, hexA(color, 0));
      ctx.fillStyle = tg;
      ctx.beginPath();
      ctx.arc(ex, ey, 14, 0, Math.PI * 2);
      ctx.fill();
      ctx.beginPath();
      ctx.arc(ex, ey, 3.5, 0, Math.PI * 2);
      ctx.fillStyle = lighten(color);
      ctx.fill();
      // 标签: 槽位号 + 身份
      var label = '#' + s.slot_id + (s.speaker_name && s.speaker_name !== '未识别' && s.speaker_name !== '未注册' ? ' ' + s.speaker_name : '');
      ctx.font = '11px ui-monospace, monospace';
      ctx.fillStyle = hexA(color, 0.95);
      ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
      ctx.fillText(label, ex + 10, ey - 8);
      // 余辉点
      trail.push({ x: ex, y: ey, color: color, age: 0 });
    }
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

  // 颜色工具
  function hexA(hex, alpha) {
    var h = hex.replace('#', '');
    var r = parseInt(h.substring(0, 2), 16);
    var g = parseInt(h.substring(2, 4), 16);
    var b = parseInt(h.substring(4, 6), 16);
    return 'rgba(' + r + ',' + g + ',' + b + ',' + alpha + ')';
  }
  function lighten(hex) {
    var h = hex.replace('#', '');
    var r = Math.min(255, parseInt(h.substring(0, 2), 16) + 60);
    var g = Math.min(255, parseInt(h.substring(2, 4), 16) + 60);
    var b = Math.min(255, parseInt(h.substring(4, 6), 16) + 60);
    return 'rgb(' + r + ',' + g + ',' + b + ')';
  }

  // ---- 槽位列表渲染 ----
  function renderSlots(list) {
    var box = $('slots');
    if (!list.length) {
      box.innerHTML = '<div class="lc-empty">暂无活跃说话人</div>';
      $('slotCount').textContent = '0';
      return;
    }
    $('slotCount').textContent = String(list.length);
    var now = performance.now();
    var html = '';
    for (var i = 0; i < list.length; i++) {
      var s = list[i];
      var color = SLOT_COLORS[(s.slot_id - 1) % SLOT_COLORS.length];
      var act = Math.max(0, Math.min(1, s.voice_prob));
      var scale = 0.3 + 0.7 * act;
      var fading = s.last_seen_ago > 1.5;
      var name = s.speaker_name || '未识别';
      var idConf = Math.round((s.identity_confidence || 0) * 100);
      html += '<div class="lc-slot' + (fading ? ' fading' : '') + '" style="--slot-color:' + color + '">' +
        '<span class="lc-slot-id">#' + s.slot_id + '</span>' +
        '<div class="lc-slot-body">' +
          '<span class="lc-slot-name">' + escapeHtml(name) + '</span>' +
          '<span class="lc-slot-meta">方位 ' + s.az_deg + '° · 置信 ' + round3(s.confidence) +
          ' · 采样 ' + s.samples + ' · 身份 ' + (s.identity_ready ? idConf + '%' : 'N/A') + '</span>' +
        '</div>' +
        '<div class="lc-slot-act">' +
          '<div class="lc-slot-act-ring"></div>' +
          '<div class="lc-slot-act-fill" style="transform:scale(' + scale.toFixed(2) + ')"></div>' +
        '</div>' +
      '</div>';
    }
    box.innerHTML = html;
  }

  function renderLegend(list) {
    if (!list.length) { $('legend').innerHTML = ''; return; }
    var html = '';
    for (var i = 0; i < list.length; i++) {
      var s = list[i];
      var color = SLOT_COLORS[(s.slot_id - 1) % SLOT_COLORS.length];
      var name = s.speaker_name && s.speaker_name !== '未识别' && s.speaker_name !== '未注册' ? s.speaker_name : ('槽位 ' + s.slot_id);
      html += '<div class="lc-legend-item"><span class="lc-legend-dot" style="color:' + color + ';background:' + color + '"></span>' + escapeHtml(name) + ' · ' + s.az_deg + '°</div>';
    }
    $('legend').innerHTML = html;
  }

  function renderEnv(st) {
    var t = st.tracker || {};
    var modelReady = !!t.identity_model_ready;
    var dbConnected = !!t.db_connected;
    var el = $('envModel');
    el.textContent = modelReady ? '就绪' : (t.identity_load_error ? '不可用' : '未检测');
    el.className = 'lc-env-val ' + (modelReady ? 'ok' : 'warn');
    var ed = $('envDb');
    ed.textContent = dbConnected ? '已连接 (' + (t.registered_count || 0) + ' 说话人)' : '未连接';
    ed.className = 'lc-env-val ' + (dbConnected ? 'ok' : 'warn');
    $('envRate').textContent = (t.update_rate_hz || 0) + ' Hz';
    var warn = $('envWarn');
    var msgs = [];
    if (!modelReady) msgs.push('声纹模型不可用, 仅方位模式');
    if (!dbConnected) msgs.push('数据库未连接, 无法身份比对');
    if (dbConnected && (t.registered_count || 0) === 0) msgs.push('未注册说话人, 槽位保持匿名');
    if (!t.enabled) msgs.push('跟踪器未启动');
    warn.textContent = msgs.length ? msgs.join('; ') : '当前环境正常';
    warn.className = 'lc-env-val lc-env-warn ' + (msgs.length ? 'warn' : 'ok');
  }

  // ---- WebSocket ----
  var ws = null;
  var wsRetry = 0;
  function connectWs() {
    try {
      var proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      ws = new WebSocket(proto + '//' + location.host + '/ws');
    } catch (e) { scheduleReconnect(); return; }
    ws.onopen = function () { wsRetry = 0; };
    ws.onmessage = function (ev) {
      try {
        var m = JSON.parse(ev.data);
        handleMsg(m);
      } catch (e) {}
    };
    ws.onclose = function () { scheduleReconnect(); };
    ws.onerror = function () { try { ws.close(); } catch (e) {} };
  }
  function scheduleReconnect() {
    wsRetry++;
    var delay = Math.min(2000 + wsRetry * 500, 8000);
    setTimeout(connectWs, delay);
  }
  function handleMsg(m) {
    if (m.type === 'status') {
      updateConnPill(m.state, m.msg);
    } else if (m.type === 'frame') {
      if (m.tracker_enabled && Array.isArray(m.active_speakers)) {
        speakers = m.active_speakers;
        renderSlots(speakers);
        renderLegend(speakers);
      } else if (m.tracker_enabled === false) {
        speakers = [];
        smoothAz = {};
        renderSlots([]);
        renderLegend([]);
      }
      updateConnPill(null, null, m);
    } else if (m.type === 'tracker_calib') {
      handleCalibResult(m);
    }
  }
  function updateConnPill(state, msg, frame) {
    var pill = $('connPill');
    var st = state;
    if (!st && frame) st = frame.state;
    if (!st) return;
    var label = st;
    if (st === 'streaming') label = '实时流';
    else if (st === 'connected') label = '已连接';
    else if (st === 'idle') label = '未连接';
    else if (st === 'connecting') label = '连接中';
    else if (st === 'error') label = '错误';
    else if (st === 'closed') label = '已断开';
    pill.textContent = label;
    pill.className = 'lc-conn-pill' + (st === 'streaming' || st === 'connected' ? ' on' : (st === 'error' ? ' err' : ''));
  }

  // ---- 控制 ----
  function api(path, method, body) {
    var opt = { method: method || 'GET', headers: { 'Content-Type': 'application/json' } };
    if (body) opt.body = JSON.stringify(body);
    return fetch(path, opt).then(function (r) { return r.json(); });
  }
  function toast(msg, kind) {
    var t = $('toast');
    t.textContent = msg;
    t.className = 'lc-toast show' + (kind ? ' ' + kind : '');
    setTimeout(function () { t.className = 'lc-toast'; }, 2500);
  }

  // 启停
  $('swEnable').addEventListener('change', function () {
    var on = this.checked;
    api('/api/tracker/config', 'POST', { enabled: on }).then(function (r) {
      $('enableState').textContent = on ? '开启' : '关闭';
      $('enableState').className = 'lc-ctrl-state' + (on ? ' on' : '');
      toast(on ? '增强定位已启动' : '增强定位已停止', on ? 'ok' : '');
    });
  });
  // 噪声过滤
  $('swNoise').addEventListener('change', function () {
    var on = this.checked;
    api('/api/tracker/config', 'POST', { noise_filter: on }).then(function () {
      $('noiseState').textContent = on ? '开启' : '关闭';
      $('noiseState').className = 'lc-ctrl-state' + (on ? ' on' : '');
    });
  });
  // 灵敏度
  var sensTimer = null;
  $('sensRange').addEventListener('input', function () {
    var v = parseFloat(this.value);
    $('sensVal').textContent = String(v);
    clearTimeout(sensTimer);
    sensTimer = setTimeout(function () {
      api('/api/tracker/config', 'POST', { merge_deg: v });
    }, 200);
  });
  // 身份阈值
  var thrTimer = null;
  $('thrRange').addEventListener('input', function () {
    var v = parseFloat(this.value);
    $('thrVal').textContent = v.toFixed(2);
    clearTimeout(thrTimer);
    thrTimer = setTimeout(function () {
      api('/api/tracker/config', 'POST', { identity_threshold: v });
    }, 200);
  });
  // 重置
  $('btnReset').addEventListener('click', function () {
    api('/api/tracker/reset', 'POST').then(function (r) {
      speakers = [];
      smoothAz = {};
      trail = [];
      renderSlots([]);
      renderLegend([]);
      toast('已重置', 'ok');
    });
  });

  // ---- 校准 ----
  function runCalib(type, body, card, metricsBox, btn) {
    api('/api/tracker/calibrate', 'POST', body).then(function (r) {
      if (!r.ok) { toast(r.msg || '校准启动失败', 'err'); return; }
      card.classList.add('running');
      metricsBox.classList.remove('show');
      btn.disabled = true;
      $('calibStatus').textContent = '采集中: ' + (r.test_type);
      toast('校准已开始, 请按引导说话', 'ok');
    });
  }
  function handleCalibResult(r) {
    // 移除所有 running
    var items = document.querySelectorAll('.lc-calib-item');
    for (var i = 0; i < items.length; i++) items[i].classList.remove('running');
    var btns = document.querySelectorAll('.lc-calib-item .lc-btn');
    for (var j = 0; j < btns.length; j++) btns[j].disabled = false;
    $('calibStatus').textContent = '就绪';

    var box = null;
    if (r.test_type === 'single_point') box = $('spMetrics');
    else if (r.test_type === 'multi_speaker') box = $('msMetrics');
    else if (r.test_type === 'noise_reject') box = $('nrMetrics');
    if (!box) return;
    renderCalibMetrics(box, r);
  }
  function renderCalibMetrics(box, r) {
    var html = '';
    var verdict = r.verdict || (r.ok ? 'PASS' : 'FAIL');
    var vClass = verdict === 'PASS' ? 'pass' : 'fail';
    if (r.test_type === 'single_point') {
      html += '<div><span class="k">目标</span> <span class="v">' + (r.target_az != null ? r.target_az + '°' : '—') + '</span></div>';
      html += '<div><span class="k">实测均值</span> <span class="v">' + (r.mean_az != null ? r.mean_az + '°' : '—') + '</span></div>';
      html += '<div><span class="k">平均误差</span> <span class="v">' + (r.mean_error_deg != null ? r.mean_error_deg + '°' : '—') + '</span></div>';
      html += '<div><span class="k">标准差</span> <span class="v">' + (r.std_az != null ? r.std_az + '°' : '—') + '</span></div>';
      html += '<div><span class="k">稳定性</span> <span class="v">' + (r.stability != null ? (r.stability * 100).toFixed(1) + '%' : '—') + '</span></div>';
      html += '<div><span class="k">样本数</span> <span class="v">' + r.samples_collected + '</span></div>';
    } else if (r.test_type === 'multi_speaker') {
      html += '<div><span class="k">分离槽位数</span> <span class="v">' + (r.separation_count != null ? r.separation_count : 0) + '</span></div>';
      html += '<div><span class="k">人声帧</span> <span class="v">' + r.voice_frames + '</span></div>';
      html += '<div><span class="k">人声通过率</span> <span class="v">' + (r.voice_pass_rate * 100).toFixed(1) + '%</span></div>';
    } else if (r.test_type === 'noise_reject') {
      html += '<div><span class="k">人声通过率</span> <span class="v">' + (r.voice_pass_rate * 100).toFixed(1) + '%</span></div>';
      html += '<div><span class="k">误触发率</span> <span class="v">' + (r.false_trigger_rate * 100).toFixed(1) + '%</span></div>';
      html += '<div><span class="k">抗噪评分</span> <span class="v">' + (r.noise_rejection_score != null ? (r.noise_rejection_score * 100).toFixed(0) + '/100' : '—') + '</span></div>';
      html += '<div><span class="k">样本数</span> <span class="v">' + r.samples_collected + '</span></div>';
    }
    html += '<div class="' + vClass + '">结论: ' + verdict + (r.msg ? ' · ' + r.msg : '') + '</div>';
    box.innerHTML = html;
    box.classList.add('show');
  }

  $('btnSinglePoint').addEventListener('click', function () {
    var az = parseFloat($('spAz').value);
    var dur = parseFloat($('spDur').value);
    runCalib('single_point',
      { test_type: 'single_point', target_az: az, duration: dur },
      this.closest('.lc-calib-item'), $('spMetrics'), this);
  });
  $('btnMultiSpeaker').addEventListener('click', function () {
    var dur = parseFloat($('msDur').value);
    runCalib('multi_speaker',
      { test_type: 'multi_speaker', duration: dur },
      this.closest('.lc-calib-item'), $('msMetrics'), this);
  });
  $('btnNoiseReject').addEventListener('click', function () {
    var dur = parseFloat($('nrDur').value);
    runCalib('noise_reject',
      { test_type: 'noise_reject', duration: dur },
      this.closest('.lc-calib-item'), $('nrMetrics'), this);
  });

  // ---- 工具 ----
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function round3(x) { return Math.round((x || 0) * 1000) / 1000; }

  // ---- 拉取初始状态 ----
  function fetchStatus() {
    fetch('/api/status').then(function (r) { return r.json(); }).then(function (st) {
      updateConnPill(st.state, st.msg);
      renderEnv(st);
      var t = st.tracker || {};
      $('swEnable').checked = !!t.enabled;
      $('enableState').textContent = t.enabled ? '开启' : '关闭';
      $('enableState').className = 'lc-ctrl-state' + (t.enabled ? ' on' : '');
      $('swNoise').checked = t.noise_filter !== false;
      $('noiseState').textContent = t.noise_filter !== false ? '开启' : '关闭';
      $('noiseState').className = 'lc-ctrl-state' + (t.noise_filter !== false ? ' on' : '');
      if (t.merge_deg != null) {
        $('sensRange').value = t.merge_deg;
        $('sensVal').textContent = String(t.merge_deg);
      }
      if (t.identity_threshold != null) {
        $('thrRange').value = t.identity_threshold;
        $('thrVal').textContent = t.identity_threshold.toFixed(2);
      }
      if (t.last_calib_result && t.last_calib_result.test_type) {
        handleCalibResult(t.last_calib_result);
      }
    }).catch(function () {});
  }

  // ---- 启动 ----
  init();
  connectWs();
  fetchStatus();
  // 定期刷新环境状态 (低频, 兜底 WS)
  setInterval(fetchStatus, 5000);

})();
