/* ========================================================================
   方形 4 麦页前端 (40mm 间距 / 50mm 板, 竖直贴墙)
   - 复用 4 麦 TCP 连接 (POST /api/connect|disconnect, /api/scan)
   - WebSocket /ws 接收 type=square4 (快照) 与 type=status
   - 渲染: 波束方向图 / 输入 4ch 波形 / 增强输出波形 / 频谱 / 电平 / DOA
   - 控制: 启停 / 主瓣方位俯仰 / DSB-MVDR / 高通 / 降噪 / AGC / 保存 WAV
   ======================================================================== */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  var METER_MIN_DB = -60, METER_MAX_DB = 0;
  var CH_COLORS = ['#5eead4', '#60a5fa', '#f472b6', '#fbbf24'];

  var last = null;          // 最近一次 square4 快照
  var enabled = false;
  var connState = 'idle';

  // ---------- Canvas 通用 ----------
  function prep(cv) {
    var r = cv.getBoundingClientRect();
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var w = Math.max(1, Math.round(r.width));
    var h = Math.max(1, Math.round(r.height));
    if (cv._w !== w || cv._h !== h || cv._dpr !== dpr) {
      cv.width = Math.round(w * dpr);
      cv.height = Math.round(h * dpr);
      cv._w = w; cv._h = h; cv._dpr = dpr;
      cv._ctx = cv.getContext('2d');
      cv._ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    return { c: cv._ctx, w: w, h: h };
  }

  function emptyText(c, W, H, txt) {
    c.fillStyle = 'rgba(138,153,171,0.75)';
    c.font = '12px ui-monospace, monospace';
    c.textAlign = 'center';
    c.textBaseline = 'middle';
    c.fillText(txt, W / 2, H / 2);
  }

  function clamp(v, a, b) { return v < a ? a : (v > b ? b : v); }

  // ---------- 波束方向图 ----------
  function drawPattern() {
    var s = prep($('patCanvas'));
    var c = s.c, W = s.w, H = s.h;
    c.clearRect(0, 0, W, H);

    var padL = 34, padR = 10, padT = 16, padB = 20;
    var x0 = padL, x1 = W - padR, y0 = padT, y1 = H - padB;
    if (x1 - x0 < 40 || y1 - y0 < 30) return;

    var pat = last && last.pattern;
    var ymax = 2, ymin = -20;
    if (pat && pat.curves && pat.curves.length) {
      var minG = 0;
      for (var k = 0; k < pat.curves.length; k++) {
        var arr = pat.curves[k].gain_db || [];
        for (var i = 0; i < arr.length; i++) {
          if (arr[i] < minG) minG = arr[i];
        }
      }
      ymin = Math.min(-20, Math.floor(minG / 5) * 5);
    }

    function X(az) { return x0 + (az + 90) / 180 * (x1 - x0); }
    function Y(db) { return y1 - (db - ymin) / (ymax - ymin) * (y1 - y0); }

    // 网格
    c.lineWidth = 1;
    c.font = '9px ui-monospace, monospace';
    c.fillStyle = 'rgba(90,102,113,0.9)';
    c.textAlign = 'right';
    c.textBaseline = 'middle';
    for (var db = 0; db >= ymin; db -= 5) {
      var yy = Y(db);
      c.strokeStyle = 'rgba(28,43,61,0.7)';
      c.beginPath(); c.moveTo(x0, yy); c.lineTo(x1, yy); c.stroke();
      c.fillText(db + '', x0 - 4, yy);
    }
    c.textAlign = 'center';
    c.textBaseline = 'top';
    for (var azv = -90; azv <= 90; azv += 30) {
      var xx = X(azv);
      c.strokeStyle = 'rgba(28,43,61,0.7)';
      c.beginPath(); c.moveTo(xx, y0); c.lineTo(xx, y1); c.stroke();
      c.fillText(azv + '°', xx, y1 + 4);
    }
    c.textAlign = 'left';
    c.textBaseline = 'top';
    c.fillText('dB', 4, 2);
    c.textAlign = 'right';
    c.fillText('az', x1, 2);

    if (!pat) {
      emptyText(c, W, H, enabled ? '等待音频帧…' : '未启用 · 打开右侧开关');
      return;
    }

    // 方向图曲线
    var curves = pat.curves || [];
    for (var ci = 0; ci < curves.length; ci++) {
      var cur = curves[ci];
      var col = ci === 0 ? '#ffb454' : '#5eead4';
      c.beginPath();
      for (var j = 0; j < pat.az.length; j++) {
        var px = X(pat.az[j]), py = Y(cur.gain_db[j]);
        if (j === 0) { c.moveTo(px, py); } else { c.lineTo(px, py); }
      }
      c.strokeStyle = col;
      c.lineWidth = 1.6;
      c.stroke();
      if (ci === 0) {
        c.lineTo(X(pat.az[pat.az.length - 1]), y1);
        c.lineTo(X(pat.az[0]), y1);
        c.closePath();
        c.fillStyle = 'rgba(255,180,84,0.07)';
        c.fill();
      }
    }

    // 主瓣方向
    var azSteer = (last.config && last.config.az_deg != null)
      ? Number(last.config.az_deg) : 0;
    var xs = X(azSteer);
    c.save();
    c.setLineDash([4, 3]);
    c.strokeStyle = 'rgba(255,180,84,0.8)';
    c.lineWidth = 1;
    c.beginPath(); c.moveTo(xs, y0); c.lineTo(xs, y1); c.stroke();
    c.restore();
    c.fillStyle = '#ffb454';
    c.font = '10px ui-monospace, monospace';
    c.textAlign = 'center';
    c.textBaseline = 'bottom';
    c.fillText('主瓣 ' + azSteer.toFixed(0) + '°', xs, y0 - 1);

    // DOA
    var doa = last.doa;
    if (doa && doa.valid) {
      var xd = X(clamp(Number(doa.az) || 0, -90, 90));
      c.save();
      c.setLineDash([2, 3]);
      c.strokeStyle = 'rgba(167,139,250,0.9)';
      c.beginPath(); c.moveTo(xd, y0); c.lineTo(xd, y1); c.stroke();
      c.restore();
      c.fillStyle = '#a78bfa';
      c.textAlign = 'left';
      c.textBaseline = 'bottom';
      c.fillText('DOA', Math.min(xd + 3, x1 - 24), y1 - 3);
    }
  }

  // ---------- 时域波形 ----------
  function drawWave(cv, channels, colors, emptyTxt) {
    var s = prep(cv);
    var c = s.c, W = s.w, H = s.h;
    c.clearRect(0, 0, W, H);

    var ymid = H / 2;
    c.strokeStyle = 'rgba(28,43,61,0.9)';
    c.lineWidth = 1;
    c.beginPath(); c.moveTo(0, ymid); c.lineTo(W, ymid); c.stroke();

    if (!channels || !channels.length || !channels[0] || !channels[0].length) {
      emptyText(c, W, H, emptyTxt);
      return;
    }

    var maxAbs = 0;
    for (var k = 0; k < channels.length; k++) {
      var a = channels[k];
      for (var i = 0; i < a.length; i++) {
        var v = Math.abs(a[i]);
        if (v > maxAbs) maxAbs = v;
      }
    }
    var amp = Math.max(maxAbs, 1e-4);
    var gain = (H * 0.44) / amp;

    for (var ci = 0; ci < channels.length; ci++) {
      var d = channels[ci];
      if (!d || d.length < 2) continue;
      c.beginPath();
      for (var j = 0; j < d.length; j++) {
        var x = j / (d.length - 1) * W;
        var y = clamp(ymid - d[j] * gain, 1, H - 1);
        if (j === 0) { c.moveTo(x, y); } else { c.lineTo(x, y); }
      }
      c.strokeStyle = colors[ci % colors.length];
      c.lineWidth = channels.length > 1 ? 1 : 1.4;
      c.globalAlpha = channels.length > 1 ? 0.85 : 1;
      c.stroke();
      c.globalAlpha = 1;
    }

    // 峰值标注 (远处弱信号也能看出量级)
    c.fillStyle = 'rgba(138,153,171,0.85)';
    c.font = '9px ui-monospace, monospace';
    c.textAlign = 'left';
    c.textBaseline = 'top';
    c.fillText('峰 ' + maxAbs.toFixed(maxAbs < 0.01 ? 4 : 3), 5, 4);
  }

  function drawWaveIn() {
    drawWave($('waveIn'), last && last.wave_in, CH_COLORS, '等待数据…');
  }

  function drawWaveOut() {
    var d = last && last.wave_out;
    drawWave($('waveOut'), d ? [d] : null, ['#ffd089'], '等待数据…');
  }

  // ---------- 频谱 ----------
  function drawSpec() {
    var s = prep($('specCanvas'));
    var c = s.c, W = s.w, H = s.h;
    c.clearRect(0, 0, W, H);

    var padB = 13;
    var plotH = H - padB - 4;
    if (plotH < 10) return;

    c.font = '9px ui-monospace, monospace';
    c.lineWidth = 1;
    for (var db = -90; db <= 0; db += 30) {
      var yy = 4 + (0 - db) / 90 * plotH;
      c.strokeStyle = 'rgba(28,43,61,0.7)';
      c.beginPath(); c.moveTo(0, yy); c.lineTo(W, yy); c.stroke();
      c.fillStyle = 'rgba(90,102,113,0.9)';
      c.textAlign = 'left';
      c.textBaseline = 'bottom';
      c.fillText(db + '', 3, yy - 1);
    }

    var sp = last && last.spectrum_db;
    if (!sp || !sp.length) {
      emptyText(c, W, H, '等待数据…');
      return;
    }

    var n = sp.length;
    var bw = W / n;
    for (var i = 0; i < n; i++) {
      var v = clamp((Number(sp[i]) + 90) / 90, 0, 1);
      var bh = Math.max(1, v * plotH);
      c.fillStyle = 'rgba(94,234,212,' + (0.22 + 0.62 * v) + ')';
      c.fillRect(i * bw + 0.5, 4 + plotH - bh, Math.max(1, bw - 1), bh);
    }
  }

  // ---------- 读数 ----------
  function renderReadouts() {
    if (!last) return;
    var doa = last.doa || {};
    var cfg = last.config || {};
    var geo = last.geometry || {};

    $('doaAz').textContent = doa.valid ? Number(doa.az).toFixed(1) : '--';
    $('doaSub').textContent = '俯仰 ' + (doa.valid ? Number(doa.el).toFixed(1) + '°' : '--') +
      ' · 相干度 ' + (doa.coh != null ? Number(doa.coh).toFixed(2) : '--');

    $('stFrames').textContent = String(last.frames || 0);
    $('stOut').textContent = (last.out_db != null && last.out_db > -89)
      ? Number(last.out_db).toFixed(1) + ' dB' : '--';
    $('stSnr').textContent = (last.snr_db != null && last.snr_db > 0)
      ? Number(last.snr_db).toFixed(1) + ' dB' : '--';
    $('stAgc').textContent = (last.agc_gain_db != null)
      ? (last.agc_gain_db >= 0 ? '+' : '') + Number(last.agc_gain_db).toFixed(1) + ' dB' : '--';
    $('stDoaAz').textContent = doa.valid ? Number(doa.az).toFixed(1) + '°' : '--';
    $('stDoaEl').textContent = doa.valid ? Number(doa.el).toFixed(1) + '°' : '--';
    $('stCoh').textContent = (doa.coh != null) ? Number(doa.coh).toFixed(2) : '--';
    $('stFs').textContent = last.fs ? (last.fs / 1000).toFixed(1) + 'k' : '--';

    if (geo.f_nyq_hz) {
      $('geoSub').textContent = '空间奈奎斯特 ' +
        (Number(geo.f_nyq_hz) / 1000).toFixed(2) + ' kHz';
    }
    var algo = (cfg.algo || 'dsb').toUpperCase();
    $('patSub').textContent = '主瓣 ' + Number(cfg.az_deg || 0).toFixed(0) + '° · ' +
      Number(cfg.el_deg || 0).toFixed(0) + '° · ' + algo;
    $('cfgSub').textContent = enabled ? ('运行中 · ' + algo) : '未启用';

    renderLevels(last.levels_db);
  }

  function renderLevels(levels) {
    if (!Array.isArray(levels)) return;
    for (var i = 0; i < 4; i++) {
      var db = (i < levels.length) ? Number(levels[i]) : -90;
      var pct = clamp((db - METER_MIN_DB) / (METER_MAX_DB - METER_MIN_DB), 0, 1);
      var fill = $('mf' + i), val = $('lv' + i);
      if (val) val.textContent = db <= -89 ? '-∞' : db.toFixed(1);
      if (fill) fill.style.width = (pct * 100).toFixed(1) + '%';
    }
  }

  function render() {
    drawPattern();
    drawWaveIn();
    drawWaveOut();
    drawSpec();
    renderReadouts();
  }

  // ---------- 连接状态 ----------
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
    pill.className = 'lc-conn-pill' +
      (state === 'streaming' || state === 'connected' ? ' on'
        : (state === 'error' ? ' err' : ''));
    var connected = (state === 'connected' || state === 'streaming');
    $('btnConnect').disabled = connected;
    $('btnDisconnect').disabled = !connected;
  }

  // ---------- WebSocket ----------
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
    if (m.type === 'square4') {
      last = m;
      if (m.enabled && !enabled) {
        enabled = true;
        $('swEnable').checked = true;
      }
      render();
    } else if (m.type === 'status') {
      updateConnPill(m.state);
      if (m.msg) toast(m.msg, m.state === 'error' ? 'err' : '');
    }
  }

  // ---------- REST ----------
  function api(path, method, body) {
    var opt = { method: method || 'GET', headers: { 'Content-Type': 'application/json' } };
    if (body) opt.body = JSON.stringify(body);
    return fetch(path, opt).then(function (r) { return r.json(); });
  }

  function toast(msg, kind) {
    var t = $('toast');
    t.textContent = msg;
    t.className = 'lc-toast show' + (kind ? ' ' + kind : '');
    setTimeout(function () { t.className = 'lc-toast'; }, 2600);
  }

  function syncEnableUI() {
    $('swEnable').checked = enabled;
    $('cfgSub').textContent = enabled ? '运行中' : '未启用';
  }

  function postCfg(body) {
    return api('/api/square4/config', 'POST', body).then(function (r) {
      if (r && r.ok) {
        if (r.enabled != null) {
          enabled = !!r.enabled;
          syncEnableUI();
        }
      } else if (r && r.msg) {
        toast(r.msg, 'err');
      }
      return r;
    }).catch(function (e) {
      toast('配置失败: ' + e, 'err');
    });
  }

  // ---------- 连接控制 ----------
  function onConnect() {
    var host = $('host').value.trim();
    var port = parseInt($('port').value, 10) || 8888;
    var win = parseInt($('win').value, 10) || 4;
    if (!host) { toast('请输入 ESP32 IP 地址', 'err'); return; }
    $('btnConnect').disabled = true;
    updateConnPill('connecting');
    api('/api/connect', 'POST', {
      host: host, port: port, win_frames: win,
    }).then(function (r) {
      if (!r.ok) {
        var msg = r.msg || '连接失败';
        if (msg.indexOf('已有活跃连接') >= 0) {
          // 主页面已连接同一台设备: 直接挂到现有流上处理
          postCfg({ enabled: true }).then(function () {
            toast('已复用现有 4 麦连接, 启用方形阵列处理');
          });
          return;
        }
        toast(msg, 'err');
        updateConnPill('idle');
        return;
      }
      // 连接成功 -> 自动启用本页处理
      postCfg({ enabled: true }).then(function () {
        toast('已连接并启用方形阵列处理');
      });
    }).catch(function (e) {
      toast('请求失败: ' + e, 'err');
      updateConnPill('idle');
    });
  }

  function onDisconnect() {
    api('/api/disconnect', 'POST', {}).then(function () {
      updateConnPill('idle');
      toast('已断开');
    });
  }

  function onScan() {
    var btn = $('btnScan');
    var list = $('scanList');
    var port = parseInt($('port').value, 10) || 8888;
    btn.disabled = true;
    btn.textContent = '扫描中…';
    list.style.display = 'block';
    list.innerHTML = '<div class="sq4-scan-empty">扫描 192.168.x.1~254…</div>';
    api('/api/scan', 'POST', { port: port }).then(function (r) {
      if (!r.devices || !r.devices.length) {
        list.innerHTML = '<div class="sq4-scan-empty">未发现设备</div>';
        return;
      }
      list.innerHTML = '';
      r.devices.forEach(function (ip) {
        var item = document.createElement('div');
        item.className = 'sq4-scan-item';
        item.textContent = ip + ' :' + port;
        item.addEventListener('click', function () { $('host').value = ip; });
        list.appendChild(item);
      });
    }).catch(function () {
      list.innerHTML = '<div class="sq4-scan-empty">扫描失败</div>';
    }).finally(function () {
      btn.disabled = false;
      btn.textContent = '扫描局域网设备';
    });
  }

  function onSaveWav() {
    var btn = $('btnWav');
    btn.disabled = true;
    api('/api/square4/wav', 'POST', { sec: 5 }).then(function (r) {
      if (!r || !r.ok) {
        toast((r && r.msg) || '保存失败', 'err');
        return;
      }
      toast('已保存 ' + r.filename + ' · ' + r.duration_s + 's');
      var a = $('wavAudio');
      a.style.display = 'block';
      a.src = r.url + '?t=' + Date.now();
      var box = $('wavLink');
      box.style.display = 'block';
      box.innerHTML = '';
      var link = document.createElement('a');
      link.href = r.url;
      link.textContent = r.filename + ' ↓';
      link.style.color = '#5eead4';
      box.appendChild(link);
    }).catch(function (e) {
      toast('请求失败: ' + e, 'err');
    }).finally(function () {
      btn.disabled = false;
    });
  }

  // ---------- 初始状态 ----------
  function applyStatus(st) {
    if (!st) return;
    updateConnPill(st.state || 'idle');
    if (st.host) $('host').value = st.host;
    if (st.port) $('port').value = st.port;
    if (st.enabled != null) {
      enabled = !!st.enabled;
      syncEnableUI();
    }
    var cfg = st.config || {};
    if (cfg.az_deg != null) {
      $('azSlider').value = Number(cfg.az_deg);
      $('azVal').textContent = Math.round(Number(cfg.az_deg)) + '°';
    }
    if (cfg.el_deg != null) {
      $('elSlider').value = Number(cfg.el_deg);
      $('elVal').textContent = Math.round(Number(cfg.el_deg)) + '°';
    }
    if (cfg.algo) $('algoSel').value = cfg.algo;
    if (cfg.hp_hz != null) $('hpInput').value = Math.round(Number(cfg.hp_hz));
    if (cfg.denoise != null) $('swDenoise').checked = !!cfg.denoise;
    if (cfg.agc != null) $('swAgc').checked = !!cfg.agc;
    // status 与 square4 快照字段同构, 直接作为首帧渲染
    last = st;
    render();
  }

  function fetchStatus() {
    api('/api/square4/status').then(applyStatus).catch(function () {});
  }

  // ---------- 事件绑定 ----------
  $('btnConnect').addEventListener('click', onConnect);
  $('btnDisconnect').addEventListener('click', onDisconnect);
  $('btnScan').addEventListener('click', onScan);
  $('btnWav').addEventListener('click', onSaveWav);
  $('host').addEventListener('keydown', function (e) {
    if (e.key === 'Enter') onConnect();
  });

  $('swEnable').addEventListener('change', function () {
    postCfg({ enabled: this.checked }).then(function () {
      toast(this.checked ? '已启用波束约束 + 人声增强' : '已停用处理');
    }.bind(this));
  });

  $('swDenoise').addEventListener('change', function () {
    postCfg({ denoise: this.checked });
  });
  $('swAgc').addEventListener('change', function () {
    postCfg({ agc: this.checked });
  });
  $('algoSel').addEventListener('change', function () {
    postCfg({ algo: this.value });
  });
  $('hpInput').addEventListener('change', function () {
    var v = parseFloat(this.value);
    if (v > 0) postCfg({ hp_hz: v });
  });

  // 方位/俯仰滑块: 防抖后一次下发两个角度
  var dirTimer = null;
  function onDirInput() {
    var azv = parseFloat($('azSlider').value);
    var elv = parseFloat($('elSlider').value);
    $('azVal').textContent = Math.round(azv) + '°';
    $('elVal').textContent = Math.round(elv) + '°';
    clearTimeout(dirTimer);
    dirTimer = setTimeout(function () {
      postCfg({ az_deg: azv, el_deg: elv });
    }, 150);
  }
  $('azSlider').addEventListener('input', onDirInput);
  $('elSlider').addEventListener('input', onDirInput);

  // ---------- 启动 ----------
  var resizeTimer = null;
  window.addEventListener('resize', function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(render, 120);
  });

  render();
  connectWs();
  fetchStatus();

})();
