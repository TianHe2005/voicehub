// =====================================================================
// 状态管理 / Store (发布订阅模式)
// 单一数据源: 所有视图与服务的共享状态在此, 变更时通知订阅者
// 解耦: 服务层写入数据, 视图层订阅渲染, 互不直接依赖
// =====================================================================
import { MAX_TRAIL, DOA_SMOOTH, VAD_HISTORY } from '../config.js';
import { clamp, angleDiff } from '../utils.js';

/** 初始状态 */
function initialState() {
  return {
    // 连接状态
    connState: 'idle',      // idle|connecting|connected|streaming|error|closed
    connMsg: '未连接',
    host: '',
    port: 8888,

    // 实时定位数据 (最新一帧)
    az: 0,                  // 目标方位角 (度)
    azDisp: 0,              // 当前显示方位角 (平滑后)
    confidence: 0,
    snr: 0,
    vad: 0,
    tdoaX: 0, tdoaY: 0,
    cosEst: 0, sinEst: 0,
    levels: [-90, -90, -90, -90],
    windowReady: false,

    // VAD 详细数据
    vadEnergy: -90,         // 帧能量 dBFS
    vadNoise: -90,          // 噪底 dBFS
    vadHangover: 0,         // hangover 剩余帧数
    vadThreshold: 4.0,     // VAD 阈值 dB
    vadHistory: [],         // 能量历史 [{energy, noise, vad, threshold, t}]

    // 录制状态
    recording: false,
    recSec: 0,
    recMb: 0,
    recFilename: '',
    recList: [],            // 已录制文件列表 [{name, size, mtime}]

    // 4 麦独立录制状态
    multiRecording: false,
    multiSec: 0,
    multiMb: 0,
    multiFilenames: [],     // 当前 4 个文件名
    // 人声 VAD
    voiceProb: 0,
    isSpeech: false,
    voiceVadReady: false,
    voiceVadEnabled: true,   // 人声 VAD 开关 (从 server frame 同步)

    // 统计
    frames: 0, lost: 0, mb: 0, uptime: 0,

    // 渲染辅助
    sweep: 0,               // 雷达扫描线角度
    trail: [],              // 余辉点 [{az, conf, t, vad}]

    // 会话
    streamingStart: 0,

    // ---- 音频分类器 ----
    classifierEnabled: false,
    classifierInterval: 2,
    classifierLabels: [],
    classifierResults: [],
    classifierOk: false,
    classifierMsg: '',
    classifierInferMs: 0,
    classifierDuration: 0,
    classifierTs: 0,
    classifierModelReady: false,
    classifierLoadError: '',

    // ---- 鸟叫定位门控 (BirdNET) ----
    birdEnabled: false,              // 是否只定位鸟叫
    birdThreshold: 0.25,             // 鸟叫置信度阈值
    birdInterval: 1,                 // 检测间隔 (s)
    birdHangover: 4,                 // 命中后保持定位时长 (s)
    birdActive: false,               // 当前是否处于鸟叫定位门控内
    birdScore: 0,                    // 最近一次最高鸟叫分数
    birdSpecies: '',                 // 最近一次最高分物种 (俗名)
    birdScientific: '',              // 学名
    birdTop: [],                     // Top 物种 [{species, scientific, score}]
    birdModelReady: false,
    birdLoadError: '',
    birdRuntime: '',
    birdBufferSeconds: 0,
    birdInferMs: 0,
    birdTs: 0,

    // ---- 说话人识别 ----
    speakerEnabled: false,           // 是否启用
    speakerInterval: 2,              // 轮询间隔
    speakerThreshold: 0.31,         // 判定阈值
    speakerModelReady: false,        // 模型是否就绪
    speakerLoadError: '',            // 模型加载错误
    speakerDbConnected: false,       // MySQL 是否连接
    speakerDbError: '',               // MySQL 错误信息
    speakerSessionId: '',             // 当前会话 ID
    speakerCount: 0,                 // 已注册说话人数
    // 最近一次识别结果
    speakerName: '',                  // 当前说话人名
    speakerId: null,                  // 当前说话人 ID
    speakerScore: 0,                  // 最佳相似度
    speakerIsMatch: false,            // 是否匹配到已注册说话人
    speakerIsSilence: false,          // 是否静音
    speakerAzimuth: -1,               // 识别时方位角
    speakerVadActive: false,          // 识别时 VAD 状态
    speakerInferMs: 0,                // 推理耗时
    speakerTs: 0,                     // 时间戳
    speakerAllScores: [],             // 所有说话人得分
    // 说话人列表
    speakerList: [],                  // [{id, name, description, created_at}]
    // 对话记录
    conversationLogs: [],             // [{id, speaker_name, azimuth, start_time, ...}]
    sessionList: [],                  // 历史会话

    // ---- 降噪 / 工作流 ----
    denoiseMode: 'off',               // 'off' / 'sequential' / 'parallel'
    denoiseEnabled: false,
    denoiseModelReady: false,
    denoiseLoadError: '',
    denoiseProcessedBlocks: 0,

    // ---- 语音识别 (ASR) ----
    asrEnabled: false,                // 是否启用实时转写
    asrInterval: 3,                   // 实时转写轮询间隔 (s)
    asrLanguage: '',                  // ''=自动 / 'Chinese' / 'English'
    asrModelReady: false,             // 模型是否就绪
    asrLoadError: '',                 // 模型加载错误
    asrText: '',                      // 最近一次实时转写全文
    asrNewText: '',                   // 最近一次增量文本
    asrLanguageDetected: '',          // 识别到的语言
    asrInferMs: 0,                    // 推理耗时
    asrDuration: 0,                   // 窗口时长
    asrTs: 0,                         // 时间戳
    asrLog: [],                       // 转写记录 [{text, ts, language, infer_ms}]
  };
}

class Store {
  constructor() {
    this._state = initialState();
    this._listeners = new Set();
  }

  /** 订阅状态变更, 返回取消订阅函数 */
  subscribe(fn) {
    this._listeners.add(fn);
    return () => this._listeners.delete(fn);
  }

  /** 获取当前状态快照 (只读, 勿直接改) */
  getState() {
    return this._state;
  }

  /** 局部更新状态并广播; 多次连续调用会合并 */
  setState(patch) {
    Object.assign(this._state, patch);
    this._notify();
  }

  /** 处理一帧定位数据 (来自 WebSocket) */
  applyFrame(d) {
    const s = this._state;
    s.az = d.az;
    s.confidence = d.confidence;
    s.snr = d.snr;
    s.vad = d.vad;
    s.tdoaX = d.tdoa_x;
    s.tdoaY = d.tdoa_y;
    s.cosEst = d.cos_est;
    s.sinEst = d.sin_est;
    s.levels = d.levels;
    s.frames = d.frames;
    s.lost = d.lost;
    s.mb = d.mb;
    s.windowReady = d.window_ready;

    // VAD 详细数据
    s.vadEnergy = d.vad_energy ?? -90;
    s.vadNoise = d.vad_noise ?? -90;
    s.vadHangover = d.vad_hangover ?? 0;
    s.vadThreshold = d.vad_threshold ?? 4.0;
    s.vadHistory.push({
      energy: s.vadEnergy, noise: s.vadNoise,
      vad: s.vad, threshold: s.vadThreshold, t: d.t,
    });
    if (s.vadHistory.length > VAD_HISTORY) s.vadHistory.shift();

    // 录制状态
    if (d.recording !== undefined) {
      s.recording = d.recording;
      s.recSec = d.rec_sec ?? 0;
      s.recMb = d.rec_mb ?? 0;
      s.recFilename = d.rec_filename ?? '';
    }

    // 4 麦独立录制状态 (随 frame 推送)
    if (d.multi_recording !== undefined) {
      s.multiRecording = d.multi_recording;
      s.multiSec = d.multi_sec ?? 0;
      s.multiMb = d.multi_mb ?? 0;
      if (Array.isArray(d.multi_filenames)) s.multiFilenames = d.multi_filenames;
    }

    // 人声 VAD
    if (d.voice_prob !== undefined) {
      s.voiceProb = d.voice_prob;
      s.isSpeech = !!d.is_speech;
      s.voiceVadReady = !!d.voice_vad_ready;
    }
    // 人声 VAD 开关状态同步 (server 重启后会重置, 前端需跟随真实状态)
    if (d.voice_vad_enabled !== undefined) {
      s.voiceVadEnabled = !!d.voice_vad_enabled;
    }

    // 鸟叫定位门控状态 (随 frame 同步)
    if (d.bird_enabled !== undefined) s.birdEnabled = !!d.bird_enabled;
    if (d.bird_active !== undefined) s.birdActive = !!d.bird_active;
    if (d.bird_score !== undefined) s.birdScore = Number(d.bird_score) || 0;
    if (d.bird_species !== undefined) s.birdSpecies = d.bird_species || '';

    // 平滑插值方位角 (最短路径)
    s.azDisp = (s.azDisp + angleDiff(s.az, s.azDisp) * DOA_SMOOTH + 360) % 360;

    // 余辉
    if (d.window_ready) {
      s.trail.push({ az: d.az, conf: d.confidence, t: d.t, vad: d.vad });
      if (s.trail.length > MAX_TRAIL) s.trail.shift();
    }

    if (s.connState === 'streaming' && !s.streamingStart) {
      s.streamingStart = performance.now();
    }

    this._notify();
  }

  /** 处理录制开始/停止消息 (type=recording) */
  applyRecording(d) {
    const s = this._state;
    s.recording = !!d.recording;
    s.recFilename = d.filename || '';
    if (!s.recording) {
      s.recSec = 0;
      s.recMb = 0;
    }
    this._notify();
  }

  /** 处理 4 麦独立录制开始/停止消息 (type=multi_recording) */
  applyMultiRecording(d) {
    const s = this._state;
    s.multiRecording = !!d.recording;
    if (Array.isArray(d.filenames)) s.multiFilenames = d.filenames;
    if (!s.multiRecording) {
      s.multiSec = 0;
      s.multiMb = 0;
    }
    this._notify();
  }

  /** 处理音频分类实时结果 (type=audio_classification) */
  applyAudioClassification(d) {
    const s = this._state;
    s.classifierResults = d.results || [];
    s.classifierOk = !!d.ok;
    s.classifierMsg = d.msg || '';
    s.classifierInferMs = Number(d.infer_ms) || 0;
    s.classifierDuration = Number(d.duration) || 0;
    s.classifierTs = Number(d.ts) || 0;
    if (d.interval !== undefined) s.classifierInterval = Number(d.interval);
    if (Array.isArray(d.labels) && d.labels.length) s.classifierLabels = d.labels.slice();
    s.classifierEnabled = true;
    this._notify();
  }

  /** 处理鸟叫检测实时结果 (type=bird_detection) */
  applyBirdDetection(d) {
    const s = this._state;
    s.birdScore = Number(d.bird_score) || 0;
    s.birdSpecies = d.species || '';
    s.birdScientific = d.scientific || '';
    s.birdTop = Array.isArray(d.top) ? d.top : [];
    s.birdActive = !!d.active;
    s.birdInferMs = Number(d.infer_ms) || 0;
    s.birdTs = Number(d.ts) || 0;
    if (d.threshold !== undefined) s.birdThreshold = Number(d.threshold);
    this._notify();
  }

  /** 处理说话人识别实时结果 (type=speaker_recognition) */
  applySpeakerRecognition(d) {
    const s = this._state;
    s.speakerName = d.speaker_name || '';
    s.speakerId = d.speaker_id || null;
    s.speakerScore = Number(d.score) || 0;
    s.speakerIsMatch = !!d.is_match;
    s.speakerIsSilence = !!d.is_silence;
    s.speakerAzimuth = Number(d.azimuth) || -1;
    s.speakerVadActive = !!d.vad_active;
    s.speakerInferMs = Number(d.infer_ms) || 0;
    s.speakerTs = Number(d.ts) || 0;
    s.speakerAllScores = d.all_scores || [];
    if (d.interval !== undefined) s.speakerInterval = Number(d.interval);
    if (d.session_id) s.speakerSessionId = d.session_id;
    s.speakerEnabled = true;
    // 追加对话记录 (最新在前)
    if (d.ok && !d.is_silence && d.speaker_name) {
      const log = {
        speaker_name: d.speaker_name,
        azimuth: Number(d.azimuth) || -1,
        score: Number(d.score) || 0,
        ts: Number(d.ts) || 0,
        infer_ms: Number(d.infer_ms) || 0,
        is_match: !!d.is_match,
      };
      s.conversationLogs = [log, ...s.conversationLogs].slice(0, 200);
    }
    this._notify();
  }

  /** 从 REST 结果回填说话人配置 */
  setSpeakerConfig(cfg) {
    if (!cfg) return;
    const s = this._state;
    if (cfg.enabled !== undefined) s.speakerEnabled = !!cfg.enabled;
    if (cfg.interval !== undefined) s.speakerInterval = Number(cfg.interval);
    if (cfg.threshold !== undefined) s.speakerThreshold = Number(cfg.threshold);
    if (cfg.model_ready !== undefined) s.speakerModelReady = !!cfg.model_ready;
    if (cfg.load_error !== undefined) s.speakerLoadError = cfg.load_error || '';
    if (cfg.db_connected !== undefined) s.speakerDbConnected = !!cfg.db_connected;
    if (cfg.db_error !== undefined) s.speakerDbError = cfg.db_error || '';
    if (cfg.session_id !== undefined) s.speakerSessionId = cfg.session_id || '';
    if (cfg.speaker_count !== undefined) s.speakerCount = Number(cfg.speaker_count) || 0;
    if (cfg.last && cfg.last.ts) {
      s.speakerName = cfg.last.speaker_name || '';
      s.speakerId = cfg.last.speaker_id || null;
      s.speakerScore = Number(cfg.last.score) || 0;
      s.speakerInferMs = Number(cfg.last.infer_ms) || 0;
      s.speakerTs = Number(cfg.last.ts) || 0;
    }
    this._notify();
  }

  setSpeakerList(list) {
    this._state.speakerList = list || [];
    this._state.speakerCount = (list || []).length;
    this._notify();
  }

  setConversationLogs(logs) {
    this._state.conversationLogs = logs || [];
    this._notify();
  }

  setSessionList(list) {
    this._state.sessionList = list || [];
    this._notify();
  }

  /** 从 REST 结果回填降噪配置 */
  setDenoiseConfig(cfg) {
    if (!cfg) return;
    const s = this._state;
    if (cfg.mode !== undefined) {
      s.denoiseMode = cfg.mode;
      s.denoiseEnabled = (cfg.mode !== 'off');
    }
    if (cfg.enabled !== undefined) s.denoiseEnabled = !!cfg.enabled;
    const sp = cfg.suppressor || {};
    if (sp.model_ready !== undefined) s.denoiseModelReady = !!sp.model_ready;
    if (sp.load_error !== undefined) s.denoiseLoadError = sp.load_error || '';
    if (sp.processed_blocks !== undefined) s.denoiseProcessedBlocks = sp.processed_blocks || 0;
    this._notify();
  }

  /** 处理语音识别实时结果 (type=asr) */
  applyAsr(d) {
    const s = this._state;
    s.asrText = d.text || '';
    s.asrNewText = d.new_text || '';
    s.asrLanguageDetected = d.language || '';
    s.asrInferMs = Number(d.infer_ms) || 0;
    s.asrDuration = Number(d.duration) || 0;
    s.asrTs = Number(d.ts) || 0;
    if (d.interval !== undefined) s.asrInterval = Number(d.interval);
    if (d.language !== undefined) s.asrLanguageDetected = d.language || '';
    if (d.ok !== undefined) s.asrEnabled = !!d.ok;
    // 有增量文本才追加到转写记录 (去重)
    if (d.new_text && String(d.new_text).trim()) {
      s.asrLog = [{
        text: String(d.new_text).trim(),
        ts: Number(d.ts) || 0,
        language: d.language || '',
        infer_ms: Number(d.infer_ms) || 0,
      }, ...s.asrLog].slice(0, 200);
    }
    this._notify();
  }

  /** 从 REST 结果回填 ASR 配置 */
  setAsrConfig(cfg) {
    if (!cfg) return;
    const s = this._state;
    if (cfg.enabled !== undefined) s.asrEnabled = !!cfg.enabled;
    if (cfg.interval !== undefined) s.asrInterval = Number(cfg.interval);
    if (cfg.language !== undefined) s.asrLanguage = cfg.language || '';
    if (cfg.model_ready !== undefined) s.asrModelReady = !!cfg.model_ready;
    if (cfg.load_error !== undefined) s.asrLoadError = cfg.load_error || '';
    // 最近一次实时结果
    if (cfg.last && cfg.last.ts) {
      s.asrText = cfg.last.text || '';
      s.asrNewText = cfg.last.new_text || '';
      s.asrLanguageDetected = cfg.last.language || '';
      s.asrInferMs = Number(cfg.last.infer_ms) || 0;
      s.asrDuration = Number(cfg.last.duration) || 0;
      s.asrTs = Number(cfg.last.ts) || 0;
      if (cfg.last.new_text && String(cfg.last.new_text).trim()) {
        s.asrLog = [{
          text: String(cfg.last.new_text).trim(),
          ts: Number(cfg.last.ts) || 0,
          language: cfg.last.language || '',
          infer_ms: Number(cfg.last.infer_ms) || 0,
        }, ...s.asrLog].slice(0, 200);
      }
    }
    this._notify();
  }

  /** 从 REST 结果批量回填分类器配置 (页面加载时调用) */
  setClassifierConfig(cfg) {    if (!cfg) return;
    const s = this._state;
    if (cfg.enabled !== undefined) s.classifierEnabled = !!cfg.enabled;
    if (cfg.interval !== undefined) s.classifierInterval = Number(cfg.interval);
    if (Array.isArray(cfg.labels)) s.classifierLabels = cfg.labels.slice();
    if (cfg.model_ready !== undefined) s.classifierModelReady = !!cfg.model_ready;
    if (cfg.load_error !== undefined) s.classifierLoadError = cfg.load_error || '';
    // 最近一次结果
    if (cfg.last && cfg.last.ts) {
      s.classifierResults = cfg.last.results || [];
      s.classifierOk = !!cfg.last.ok;
      s.classifierMsg = cfg.last.msg || '';
      s.classifierInferMs = Number(cfg.last.infer_ms) || 0;
      s.classifierDuration = Number(cfg.last.duration) || 0;
      s.classifierTs = Number(cfg.last.ts) || 0;
    }
    this._notify();
  }

  /** 从 REST 结果批量回填鸟叫门控配置 (页面加载时调用) */
  setBirdConfig(cfg) {
    if (!cfg) return;
    const s = this._state;
    if (cfg.enabled !== undefined) s.birdEnabled = !!cfg.enabled;
    if (cfg.threshold !== undefined) s.birdThreshold = Number(cfg.threshold);
    if (cfg.interval !== undefined) s.birdInterval = Number(cfg.interval);
    if (cfg.hangover !== undefined) s.birdHangover = Number(cfg.hangover);
    if (cfg.active !== undefined) s.birdActive = !!cfg.active;
    if (cfg.model_ready !== undefined) s.birdModelReady = !!cfg.model_ready;
    if (cfg.load_error !== undefined) s.birdLoadError = cfg.load_error || '';
    if (cfg.runtime !== undefined) s.birdRuntime = cfg.runtime || '';
    if (cfg.buffer_seconds !== undefined) {
      s.birdBufferSeconds = Number(cfg.buffer_seconds) || 0;
    }
    if (cfg.last && cfg.last.ts) {
      s.birdScore = Number(cfg.last.bird_score) || 0;
      s.birdSpecies = cfg.last.species || '';
      s.birdScientific = cfg.last.scientific || '';
      s.birdTop = cfg.last.top || [];
      s.birdInferMs = Number(cfg.last.infer_ms) || 0;
      s.birdTs = Number(cfg.last.ts) || 0;
    }
    this._notify();
  }

  /** 设置录制文件列表 (api 查询后调用) */
  setRecList(files) {
    this._state.recList = files || [];
    this._notify();
  }

  /** 重置 (断开连接时); 保留 host/port / 磁盘录制列表 / 各模型配置 */
  reset() {
    const keep = {
      host: this._state.host,
      port: this._state.port,
      recList: this._state.recList,
      // 分类器配置保留
      classifierEnabled: this._state.classifierEnabled,
      classifierInterval: this._state.classifierInterval,
      classifierLabels: this._state.classifierLabels.slice(),
      classifierModelReady: this._state.classifierModelReady,
      classifierLoadError: this._state.classifierLoadError,
      // 鸟叫门控配置保留
      birdEnabled: this._state.birdEnabled,
      birdThreshold: this._state.birdThreshold,
      birdInterval: this._state.birdInterval,
      birdHangover: this._state.birdHangover,
      birdModelReady: this._state.birdModelReady,
      birdLoadError: this._state.birdLoadError,
      birdRuntime: this._state.birdRuntime,
      // 说话人识别配置保留
      speakerEnabled: this._state.speakerEnabled,
      speakerInterval: this._state.speakerInterval,
      speakerThreshold: this._state.speakerThreshold,
      speakerModelReady: this._state.speakerModelReady,
      speakerLoadError: this._state.speakerLoadError,
      speakerDbConnected: this._state.speakerDbConnected,
      speakerDbError: this._state.speakerDbError,
      speakerSessionId: this._state.speakerSessionId,
      speakerList: this._state.speakerList.slice(),
      conversationLogs: this._state.conversationLogs.slice(),
      sessionList: this._state.sessionList.slice(),
      // 降噪配置保留
      denoiseMode: this._state.denoiseMode,
      denoiseEnabled: this._state.denoiseEnabled,
      denoiseModelReady: this._state.denoiseModelReady,
      denoiseLoadError: this._state.denoiseLoadError,
      // ASR 配置保留
      asrEnabled: this._state.asrEnabled,
      asrInterval: this._state.asrInterval,
      asrLanguage: this._state.asrLanguage,
      asrModelReady: this._state.asrModelReady,
      asrLoadError: this._state.asrLoadError,
      asrText: this._state.asrText,
      asrNewText: this._state.asrNewText,
      asrLanguageDetected: this._state.asrLanguageDetected,
      asrInferMs: this._state.asrInferMs,
      asrDuration: this._state.asrDuration,
      asrTs: this._state.asrTs,
      asrLog: this._state.asrLog.slice(),
    };
    this._state = { ...initialState(), ...keep };
    this._notify();
  }

  _notify() {
    for (const fn of this._listeners) {
      try { fn(this._state); } catch (e) { console.error(e); }
    }
  }
}

// 单例
export const store = new Store();
