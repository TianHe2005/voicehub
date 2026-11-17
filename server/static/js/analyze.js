/* ========================================================================
   录音离线分析页前端逻辑
   - 拖拽/点击上传录音
   - 勾选降噪 / 说话人识别 / 音频分类
   - 调用 /api/analyze, 渲染综合结果
   ======================================================================== */
(function () {
  'use strict';

  // ---- DOM ----
  var $ = function (id) { return document.getElementById(id); };
  var dropZone = $('dropZone');
  var fileInput = $('fileInput');
  var picked = $('picked');
  var pfName = $('pfName');
  var pfSize = $('pfSize');
  var pfClear = $('pfClear');
  var optDenoise = $('optDenoise');
  var optSpeaker = $('optSpeaker');
  var optClassify = $('optClassify');
  var optAsr = $('optAsr');
  var asrLangWrap = $('asrLangWrap');
  var asrLanguage = $('asrLanguage');
  var btnAnalyze = $('btnAnalyze');
  var btnReset = $('btnReset');
  var progress = $('progress');
  var progressText = $('progressText');
  var errBox = $('errBox');
  var result = $('result');
  var meta = $('meta');
  var metaSub = $('metaSub');
  var audioRows = $('audioRows');
  var cardDenoise = $('cardDenoise');
  var denoiseBody = $('denoiseBody');
  var cardSpeaker = $('cardSpeaker');
  var speakerBody = $('speakerBody');
  var speakerSub = $('speakerSub');
  var cardClassify = $('cardClassify');
  var classifyBody = $('classifyBody');
  var classifySub = $('classifySub');
  var cardAsr = $('cardAsr');
  var asrBody = $('asrBody');
  var asrSub = $('asrSub');
  var toast = $('toast');

  var selectedFile = null;

  // ---- 工具 ----
  function showToast(msg, type) {
    toast.textContent = msg;
    toast.className = 'az-toast show' + (type ? ' ' + type : '');
    setTimeout(function () {
      toast.className = 'az-toast';
    }, 2400);
  }

  function fmtSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / 1048576).toFixed(2) + ' MB';
  }

  function setErr(msg) {
    if (msg) {
      errBox.textContent = msg;
      errBox.classList.add('show');
    } else {
      errBox.classList.remove('show');
    }
  }

  function setBusy(busy, text) {
    if (busy) {
      progress.classList.add('active');
      progressText.textContent = text || '分析中, 请稍候…';
      btnAnalyze.disabled = true;
    } else {
      progress.classList.remove('active');
      btnAnalyze.disabled = !selectedFile;
    }
  }

  function updateBtnState() {
    btnAnalyze.disabled = !selectedFile;
  }

  // ---- 文件选择 ----
  function pickFile(file) {
    if (!file) return;
    var okExt = /\.(wav|mp3|flac|m4a|ogg)$/i;
    if (!okExt.test(file.name)) {
      showToast('仅支持 WAV / MP3 / FLAC / M4A / OGG', 'err');
      return;
    }
    selectedFile = file;
    pfName.textContent = file.name;
    pfSize.textContent = fmtSize(file.size);
    picked.style.display = 'flex';
    setErr('');
    updateBtnState();
  }

  function clearFile() {
    selectedFile = null;
    fileInput.value = '';
    picked.style.display = 'none';
    updateBtnState();
  }

  // ---- 事件 ----
  dropZone.addEventListener('click', function () { fileInput.click(); });
  fileInput.addEventListener('change', function (e) {
    if (e.target.files && e.target.files[0]) pickFile(e.target.files[0]);
  });
  pfClear.addEventListener('click', clearFile);

  // 勾选"语音转写"时显示语言选择
  optAsr.addEventListener('change', function () {
    asrLangWrap.style.display = optAsr.checked ? 'block' : 'none';
  });

  ['dragenter', 'dragover'].forEach(function (ev) {
    dropZone.addEventListener(ev, function (e) {
      e.preventDefault();
      dropZone.classList.add('dragover');
    });
  });
  ['dragleave', 'drop'].forEach(function (ev) {
    dropZone.addEventListener(ev, function (e) {
      e.preventDefault();
      dropZone.classList.remove('dragover');
    });
  });
  dropZone.addEventListener('drop', function (e) {
    e.preventDefault();
    if (e.dataTransfer.files && e.dataTransfer.files[0]) {
      pickFile(e.dataTransfer.files[0]);
    }
  });

  // ---- 提交分析 ----
  btnAnalyze.addEventListener('click', function () {
    if (!selectedFile) return;
    var dn = optDenoise.checked;
    var sp = optSpeaker.checked;
    var cl = optClassify.checked;
    var asr = optAsr.checked;
    if (!dn && !sp && !cl && !asr) {
      setErr('请至少勾选一项处理 (降噪 / 说话人识别 / 音频分类 / 语音转写)');
      return;
    }
    setErr('');
    result.classList.remove('show');

    var fd = new FormData();
    fd.append('file', selectedFile);
    fd.append('denoise', dn);
    fd.append('speaker', sp);
    fd.append('classify', cl);
    fd.append('asr', asr);
    fd.append('asr_language', asrLanguage.value || '');

    setBusy(true, '上传中…');
    var xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/analyze');
    xhr.onload = function () {
      setBusy(false);
      if (xhr.status !== 200) {
        setErr('请求失败: ' + xhr.status);
        return;
      }
      var data;
      try { data = JSON.parse(xhr.responseText); }
      catch (e) { setErr('返回数据解析失败'); return; }
      render(data, { denoise: dn, speaker: sp, classify: cl, asr: asr });
    };
    xhr.onerror = function () {
      setBusy(false);
      setErr('网络错误, 请检查后端是否启动');
    };
    // 上传进度
    xhr.upload.onprogress = function (e) {
      if (e.lengthComputable) {
        var pct = Math.round(e.loaded / e.total * 100);
        setBusy(true, '上传中 ' + pct + '% …');
      }
    };
    xhr.send(fd);
    // 切到"分析中"提示 (上传完后会继续等推理)
    setTimeout(function () {
      if (xhr.readyState < 4) setBusy(true, '模型推理中, 请稍候…');
    }, 600);
  });

  btnReset.addEventListener('click', function () {
    clearFile();
    optDenoise.checked = false;
    optSpeaker.checked = false;
    optClassify.checked = false;
    optAsr.checked = false;
    asrLangWrap.style.display = 'none';
    asrLanguage.value = '';
    result.classList.remove('show');
    setErr('');
  });

  // ---- 渲染结果 ----
  function render(d, opts) {
    result.classList.add('show');
    // 元信息
    metaSub.textContent = d.original_name || '';
    var metaHtml = '';
    if (d.duration) metaHtml += '<span>时长 <b>' + d.duration + ' s</b></span>';
    if (d.sample_rate) metaHtml += '<span>采样率 <b>' + d.sample_rate + ' Hz</b></span>';
    meta.innerHTML = metaHtml || '<span>无元信息</span>';

    // 音频播放
    audioRows.innerHTML = '';
    if (d.original_url) {
      audioRows.appendChild(makeAudioRow('原始', d.original_url));
    }
    if (d.denoised_url) {
      audioRows.appendChild(makeAudioRow('降噪后', d.denoised_url));
    }

    // 降噪
    if (opts.denoise && d.denoise) {
      cardDenoise.style.display = 'block';
      if (d.denoise.ok) {
        denoiseBody.innerHTML =
          '<div class="az-empty" style="text-align:left;padding:6px 0;">' +
          '降噪完成, 生成文件: <span style="color:var(--cyan);font-family:var(--mono);">' +
          (d.denoise.name || '') + '</span><br>可在上方播放器对比原始与降噪后音频。</div>';
      } else {
        denoiseBody.innerHTML =
          '<div class="az-empty" style="color:var(--red);text-align:left;">' +
          '降噪失败: ' + escHtml(d.denoise.msg || '未知错误') + '</div>';
      }
    } else {
      cardDenoise.style.display = 'none';
    }

    // 说话人
    if (opts.speaker && d.speaker) {
      cardSpeaker.style.display = 'block';
      renderSpeaker(d.speaker);
    } else {
      cardSpeaker.style.display = 'none';
    }

    // 分类
    if (opts.classify && d.classify) {
      cardClassify.style.display = 'block';
      renderClassify(d.classify);
    } else {
      cardClassify.style.display = 'none';
    }

    // 语音转写
    if (opts.asr && d.asr) {
      cardAsr.style.display = 'block';
      renderAsr(d.asr);
    } else {
      cardAsr.style.display = 'none';
    }

    showToast('分析完成', 'ok');
  }

  function makeAudioRow(label, url) {
    var row = document.createElement('div');
    row.className = 'az-audio-row';
    var tag = document.createElement('span');
    tag.className = 'az-audio-tag';
    tag.textContent = label;
    var au = document.createElement('audio');
    au.controls = true;
    au.src = url;
    row.appendChild(tag);
    row.appendChild(au);
    return row;
  }

  function renderSpeaker(s) {
    if (!s.ok) {
      speakerSub.textContent = '';
      speakerBody.innerHTML =
        '<div class="az-empty" style="color:var(--red);text-align:left;">' +
        '识别失败: ' + escHtml(s.msg || '未知错误') + '</div>';
      return;
    }
    if (!s.scores || s.scores.length === 0) {
      speakerSub.textContent = s.embedding_dim ? ('emb ' + s.embedding_dim + 'd') : '';
      speakerBody.innerHTML =
        '<div class="az-empty">' + escHtml(s.msg || '无已注册说话人, 无法比对') +
        '<br>请先在实时页注册说话人后重试。</div>';
      return;
    }
    var best = s.best || {};
    var isMatch = best.is_match;
    speakerSub.textContent = '阈值 ' + (s.threshold || 0) +
      ' · ' + (s.embedding_dim || '') + 'd emb';
    var html = '';
    html += '<div class="spk-best">';
    html += '<span class="spk-best-name">' + escHtml(best.name || '未知') + '</span>';
    html += '<span class="spk-best-score">相似度 ' + (best.score || 0) + '</span>';
    html += '<span class="spk-best-tag ' + (isMatch ? 'match' : 'unknown') + '">' +
      (isMatch ? '已匹配' : '未达阈值') + '</span>';
    html += '</div>';
    html += '<div style="font-size:12px;color:var(--text-faint);margin-bottom:8px;">' +
      '所有候选说话人得分</div>';
    s.scores.forEach(function (sc, i) {
      var pct = Math.max(0, Math.min(100, (sc.score || 0) * 100));
      var top = i === 0;
      html += '<div class="score-row">';
      html += '<span class="score-name">' + escHtml(sc.name) + '</span>';
      html += '<div class="score-bar"><div class="score-fill ' + (top ? 'top' : '') +
        '" style="width:' + pct + '%"></div></div>';
      html += '<span class="score-val">' + sc.score + '</span>';
      html += '</div>';
    });
    speakerBody.innerHTML = html;
  }

  function renderClassify(c) {
    if (!c.ok) {
      classifySub.textContent = '';
      classifyBody.innerHTML =
        '<div class="az-empty" style="color:var(--red);text-align:left;">' +
        '分类失败: ' + escHtml(c.msg || '未知错误') + '</div>';
      return;
    }
    var results = c.results || [];
    if (results.length === 0) {
      classifySub.textContent = '';
      classifyBody.innerHTML = '<div class="az-empty">无分类结果</div>';
      return;
    }
    classifySub.textContent = (c.duration || 0) + 's · ' +
      (c.infer_ms || 0) + 'ms';
    var html = '';
    results.forEach(function (r, i) {
      var pct = Math.max(0, Math.min(100, (r.score || 0) * 100));
      var top = i === 0;
      html += '<div class="cls-row score-row">';
      html += '<span class="score-name">' + escHtml(r.label) + '</span>';
      html += '<div class="score-bar"><div class="score-fill ' + (top ? 'top' : '') +
        '" style="width:' + pct + '%"></div></div>';
      html += '<span class="score-val">' + r.score + '</span>';
      html += '</div>';
    });
    classifyBody.innerHTML = html;
  }

  function renderAsr(a) {
    if (!a.ok) {
      asrSub.textContent = '';
      asrBody.innerHTML =
        '<div class="az-empty" style="color:var(--red);text-align:left;">' +
        '转写失败: ' + escHtml(a.msg || '未知错误') + '</div>';
      return;
    }
    var text = (a.text || '').trim();
    if (!text) {
      asrSub.textContent = (a.duration || 0) + 's';
      asrBody.innerHTML =
        '<div class="az-empty">未识别到有效语音 (可能为静音或非语音)</div>';
      return;
    }
    var lang = a.language ? (' · ' + escHtml(a.language)) : '';
    asrSub.textContent = (a.duration || 0) + 's · ' +
      (a.infer_ms || 0) + 'ms' + lang;
    var html = '<div class="asr-result-box">' +
      '<div class="asr-result-label">转写文本</div>' +
      '<div class="asr-result-text">' + escHtml(text) + '</div>' +
      '</div>';
    if (a.file) {
      html += '<div class="asr-result-file">文件: <span>' +
        escHtml(a.file) + '</span></div>';
    }
    asrBody.innerHTML = html;
  }

  function escHtml(s) {
    if (s == null) return '';
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  // 启动时查一下已注册说话人数量, 用于提示
  fetch('/api/analyze/speakers').then(function (r) { return r.json(); })
    .then(function (d) {
      if (d.ok && d.speakers && d.speakers.length === 0) {
        // 没有说话人, 在说话人选项下加提示
        optSpeaker.parentElement.querySelector('.opt-desc').textContent =
          '暂无已注册说话人';
      }
    }).catch(function () {});
})();
