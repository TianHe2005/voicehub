/* ========================================================================
   7麦定位页前端逻辑 (6+1 圆阵)
   - 独立连接控制 (POST /api/localize7/connect|disconnect, 复用 /api/scan)
   - WebSocket /ws 接收 type=frame7 (DOA+7路电平) 与 type=status7
   - 极坐标雷达: 圆周 6 麦 (0~300°) + 圆心参考点 + DOA 光束 + 余辉
   - 7 路实时电平条 (dBFS)
   ======================================================================== */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  var MIC_ANGLES = [0, 60, 120, 180, 240, 300];  // 圆周 6 麦方位
  var METER_MIN_DB = -60, METER_MAX_DB = 0;
  var MAX_TRAIL = 60;
  var DOA_SMOOTH = 0.18;

  // ---- 状态 ----
  var az = 0, azDisp = 0, confidence = 0, snr = 0, vad = 0;
  var isSpeech = false, connState = 'idle';
  var trail = [];
  var sweep = 0;
  var currentTransport = 'tcp';
  var pendingSerial = '';

  // ---- 雷达 Canvas ----
  var radar = $('radar7');
  var ctx = radar.getContext('2d');
  var W = 0, H = 0, CX = 0, CY = 0, RR = 0, DPR = 1;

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

  function loop() {
    if (needsResize()) resize();
    if (W < 10 || H < 10) { requestAnimationFrame(loop); return; }
    ctx.clearRect(0, 0, W, H);
    drawBackground();
    drawGrid();
    drawSweep();
    drawTrail();
    drawMics();
    drawDoa();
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
      ctx.beginPath();
      ctx.arc(CX, CY, RR * i / 4, 0, Math.PI * 2);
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
    sweep = (sweep + 0.6) % 360;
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
      ctx.fillStyle = 'rgba(255,180,84,' + alpha + ')';
      ctx.fill();
      keep.push(p);
    }
    trail = keep;
  }

  function drawMics() {
    // 圆周 6 麦
    for (var i = 0; i < MIC_ANGLES.length; i++) {
      var ang = MIC_ANGLES[i] * Math.PI / 180;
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
    // 圆心参考麦
    ctx.beginPath();
    ctx.arc(CX, CY, 4, 0, Math.PI * 2);
    ctx.fillStyle = 'rgba(13,20,30,0.95)';
    ctx.fill();
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = 'rgba(96,165,250,0.9)';
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(CX, CY, 1.5, 0, Math.PI * 2);
    ctx.fillStyle = '#60a5fa';
    ctx.fill();
  }

  function drawDoa() {
    if (!(confidence > 0 || connState === 'streaming')) return;
    var rad = azDisp * Math.PI / 180;
    var conf = Math.max(0.1, Math.min(1, confidence));
    var len = RR * (0.25 + 0.7 * conf);

    // 不确定锥
    var cone = Math.max(6, 28 - conf * 24) * Math.PI / 180;
    var cg = ctx.createRadialGradient(CX, CY, 0, CX, CY, len);
    cg.addColorStop(0, 'rgba(255,180,84,' + (0.05 + 0.12 * conf) + ')');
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
    ctx.strokeStyle = 'rgba(255,208,137,' + (0.6 + 0.4 * conf) + ')';
    ctx.shadowColor = 'rgba(255,180,84,0.8)';
    ctx.shadowBlur = 14;
    ctx.stroke();
    ctx.shadowBlur = 0;

    // 端点光球
    var ex = CX + Math.cos(rad) * len;
    var ey = CY + Math.sin(rad) * len;
    var tg = ctx.createRadialGradient(ex, ey, 0, ex, ey, 12);
    tg.addColorStop(0, 'rgba(255,220,160,0.9)');
    tg.addColorStop(0.4, 'rgba(255,180,84,' + (0.5 + 0.4 * conf) + ')');
    tg.addColorStop(1, 'rgba(255,180,84,0)');
    ctx.fillStyle = tg;
    ctx.beginPath();
    ctx.arc(ex, ey, 12, 0, Math.PI * 2);
    ctx.fill();
    ctx.beginPath();
    ctx.arc(ex, ey, 3, 0, Math.PI * 2);
    ctx.fillStyle = '#ffe0b0';
    ctx.fill();

    trail.push({ x: ex, y: ey, age: 0 });
    if (trail.length > MAX_TRAIL) trail.shift();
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

  // ---- 电平渲染 ----
  function renderLevels(levels) {
    if (!Array.isArray(levels)) return;
    for (var i = 0; i < 7; i++) {
      var db = (i < levels.length) ? Number(levels[i]) : -90;
      var pct = Math.max(0, Math.min(1, (db - METER_MIN_DB) / (METER_MAX_DB - METER_MIN_DB)));
      var fill = $('mf' + i), val = $('lv' + i);
      if (val) val.textContent = db <= -89 ? '-∞' : db.toFixed(1);
      if (fill) fill.style.width = (pct * 100).toFixed(1) + '%';
    }
  }

  // ---- 连接状态 ----
  function updateConnPill(state) {
    if (!state) return;
    connState = state;
    var pill = $('connPill');
    var label = state;
    if (state === 'streaming') label = '实时流';
    else if (state === 'connected') label = '已连接';
    else if (state === 'idle') label = '未连接';
    else if (state === 'connecting') label = '连接中';
    else if (state === 'error') label = '错误';
    else if (state === 'closed') label = '已断开';
    pill.textContent = label;
    pill.className = 'lc-conn-pill' + (state === 'streaming' || state === 'connected' ? ' on' : (state === 'error' ? ' err' : ''));
    var connected = (state === 'connected' || state === 'streaming');
    $('btnConnect').disabled = connected;
    $('btnDisconnect').disabled = !connected;
  }

  // ---- WebSocket ----
  var ws = null, wsRetry = 0;
  function connectWs() {
    try {
      var proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      ws = new WebSocket(proto + '//' + location.host + '/ws');
    } catch (e) { scheduleReconnect(); return; }
    ws.onopen = function () { wsRetry = 0; };
    ws.onmessage = function (ev) {
      var m;
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      handleMsg(m);
    };
    ws.onclose = function () { scheduleReconnect(); };
    ws.onerror = function () { try { ws.close(); } catch (e) {} };
  }
  function scheduleReconnect() {
    wsRetry++;
    setTimeout(connectWs, Math.min(2000 + wsRetry * 500, 8000));
  }

  function handleMsg(m) {
    if (m.type === 'status7') {
      updateConnPill(m.state);
      if (m.msg) toast(m.msg, m.state === 'error' ? 'err' : (m.state === 'streaming' ? 'ok' : ''));
    } else if (m.type === 'frame7') {
      az = Number(m.az) || 0;
      confidence = Number(m.confidence) || 0;
      snr = Number(m.snr) || 0;
      vad = m.vad ? 1 : 0;
      isSpeech = !!m.is_speech;
      // 平滑插值 (最短路径)
      var diff = ((az - azDisp + 540) % 360) - 180;
      azDisp = (azDisp + diff * DOA_SMOOTH + 360) % 360;

      renderLevels(m.levels);
      $('azBig').textContent = vad ? az.toFixed(1) : '---';
      $('confSub').textContent = '置信度 ' + confidence.toFixed(2) +
        ' · ' + (vad ? (isSpeech ? '语音' : '有声') : '静音');
      $('radarSub').textContent = m.window_ready ? '定位中' : '窗口填充中…';
      $('stFrames').textContent = String(m.frames || 0);
      $('stLost').textContent = String(m.lost || 0);
      $('stMb').textContent = (m.mb || 0) + ' MB';
      $('stSnr').textContent = vad ? snr.toFixed(1) + ' dB' : '-- dB';
      $('stRes').textContent = (m.residual !== undefined && vad) ? Number(m.residual).toFixed(3) : '--';
    }
  }

  // ---- REST ----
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

  // ---- 连接控制 ----
  var transportBtns = document.querySelectorAll('#connTransport button');

  function setTransport(tr) {
    currentTransport = (tr === 'usb') ? 'usb' : 'tcp';
    var isTcp = (currentTransport === 'tcp');
    transportBtns.forEach(function (b) {
      var on = b.dataset.tr === currentTransport;
      b.classList.toggle('primary', on);
      b.classList.toggle('ghost', !on);
    });
    $('tcpFields').style.display = isTcp ? '' : 'none';
    $('usbFields').style.display = isTcp ? 'none' : '';
    $('btnScan').style.display = isTcp ? '' : 'none';
    if (!isTcp) {
      $('scanList').style.display = 'none';
      refreshSerialPorts();
    }
  }

  function refreshSerialPorts() {
    var sel = $('serialPort');
    if (!sel) return;
    sel.innerHTML = '<option value="">加载中...</option>';
    api('/api/serial/ports').then(function (d) {
      var ports = (d && d.ports) ? d.ports : [];
      sel.innerHTML = '';
      if (!ports.length) {
        sel.innerHTML = '<option value="">未发现串口</option>';
        return;
      }
      var picked = '';
      ports.forEach(function (p) {
        var opt = document.createElement('option');
        opt.value = p.device;
        opt.textContent = p.likely_esp32
          ? p.device + ' ★ ' + (p.description || '')
          : p.device + ' ' + (p.description || '');
        sel.appendChild(opt);
        if (!picked && p.likely_esp32) picked = p.device;
      });
      if (!picked) picked = ports[0].device;
      if (pendingSerial) {
        sel.value = pendingSerial;
        pendingSerial = '';
      } else {
        sel.value = (d && d.auto) || picked;
      }
    }).catch(function () {
      sel.innerHTML = '<option value="">读取串口失败</option>';
    });
  }

  function onConnect() {
    var win = parseInt($('win').value, 10) || 2;
    var params = {
      win_frames: win,
      vad_db: parseFloat($('vadSlider').value) || 4.0,
      transport: currentTransport,
    };
    if (currentTransport === 'usb') {
      var sp = $('serialPort') && $('serialPort').value ? $('serialPort').value.trim() : '';
      if (!sp) { toast('请选择串口', 'err'); return; }
      params.host = '';
      params.serial_port = sp;
      params.baudrate = parseInt($('baudrate').value, 10) || 115200;
    } else {
      var host = $('host').value.trim();
      if (!host) { toast('请输入 ESP32 IP 地址', 'err'); return; }
      params.host = host;
      params.port = parseInt($('port').value, 10) || 8888;
    }
    $('btnConnect').disabled = true;
    updateConnPill('connecting');
    api('/api/localize7/connect', 'POST', params).then(function (r) {
      if (!r.ok) {
        toast(r.msg || '连接失败', 'err');
        updateConnPill('idle');
      }
    }).catch(function (e) {
      toast('请求失败: ' + e, 'err');
      updateConnPill('idle');
    });
  }
  function onDisconnect() {
    api('/api/localize7/disconnect', 'POST', {}).then(function () {
      updateConnPill('idle');
      trail = [];
    });
  }
  function onScan() {
    var btn = $('btnScan');
    var list = $('scanList');
    var port = parseInt($('port').value, 10) || 8888;
    btn.disabled = true;
    btn.textContent = '扫描中…';
    list.style.display = 'block';
    list.innerHTML = '<div class="l7-scan-empty">扫描 192.168.x.1~254…</div>';
    api('/api/scan', 'POST', { port: port }).then(function (r) {
      if (!r.devices || !r.devices.length) {
        list.innerHTML = '<div class="l7-scan-empty">未发现设备</div>';
        return;
      }
      list.innerHTML = '';
      r.devices.forEach(function (ip) {
        var item = document.createElement('div');
        item.className = 'l7-scan-item';
        item.textContent = ip + ' :' + port;
        item.addEventListener('click', function () { $('host').value = ip; });
        list.appendChild(item);
      });
    }).catch(function () {
      list.innerHTML = '<div class="l7-scan-empty">扫描失败</div>';
    }).finally(function () {
      btn.disabled = false;
      btn.textContent = '扫描局域网设备';
    });
  }

  $('btnConnect').addEventListener('click', onConnect);
  $('btnDisconnect').addEventListener('click', onDisconnect);
  $('btnScan').addEventListener('click', onScan);
  $('host').addEventListener('keydown', function (e) { if (e.key === 'Enter') onConnect(); });
  transportBtns.forEach(function (b) {
    b.addEventListener('click', function () { setTransport(b.dataset.tr); });
  });
  $('serialRefresh').addEventListener('click', refreshSerialPorts);
  setTransport('tcp');

  // VAD 阈值滑块 (防抖后实时下发)
  var vadTimer = null;
  $('vadSlider').addEventListener('input', function () {
    var v = parseFloat(this.value);
    $('vadVal').textContent = v.toFixed(1) + ' dB';
    clearTimeout(vadTimer);
    vadTimer = setTimeout(function () {
      api('/api/localize7/vad', 'POST', { vad_db: v }).catch(function () {});
    }, 200);
  });

  // ---- 初始状态 ----
  function fetchStatus() {
    api('/api/localize7/status').then(function (st) {
      updateConnPill(st.state);
      if (st.host) $('host').value = st.host;
      if (st.transport === 'usb' || st.transport === 'serial') {
        if (st.serial_port) pendingSerial = st.serial_port;
        setTransport('usb');
      }
      if (st.config && st.config.vad_db != null) {
        $('vadSlider').value = st.config.vad_db;
        $('vadVal').textContent = Number(st.config.vad_db).toFixed(1) + ' dB';
      }
      if (st.config && st.config.win_frames != null) $('win').value = st.config.win_frames;
    }).catch(function () {});
  }

  // ---- 启动 ----
  resize();
  window.addEventListener('resize', resize);
  requestAnimationFrame(loop);
  connectWs();
  fetchStatus();

})();
