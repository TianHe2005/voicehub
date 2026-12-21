// =====================================================================
// REST API 服务 / API Service
// 封装所有后端 HTTP 调用, 返回 Promise; 与视图层解耦
// =====================================================================
import { DEFAULT_PORT } from '../config.js';

async function post(path, body = null) {
  const opt = { method: 'POST', headers: { 'Content-Type': 'application/json' } };
  if (body) opt.body = JSON.stringify(body);
  const r = await fetch(path, opt);
  return r.json();
}

/** 连接 ESP32 (transport: tcp / serial / usb) */
export function connect({
  host, port = DEFAULT_PORT, winFrames = 4, vadDb = 4.0, invert = false,
  transport = 'tcp', serial_port = '', baudrate = 4000000,
}) {
  const body = { host, port, win_frames: winFrames, vad_db: vadDb, invert, transport };
  if (transport === 'serial' || transport === 'usb') {
    body.serial_port = serial_port;
    body.baudrate = baudrate;
  }
  return post('/api/connect', body);
}

/** 断开连接 */
export function disconnect() {
  return post('/api/disconnect', {});
}

/** 扫描局域网设备 (port 默认 8888) */
export function scan(port = DEFAULT_PORT) {
  return post('/api/scan', { port });
}

/** 列出本机串口 (串口模式下拉选择用) */
export async function listSerialPorts() {
  const r = await fetch('/api/serial/ports');
  return r.json();
}

/** 实时调整 VAD 阈值 */
export function setVadThreshold(db) {
  return post('/api/vad', { vad_db: db });
}

/** 开关人声 VAD (Silero) */
export function setVoiceVadEnabled(enabled) {
  return post('/api/vad/voice', { enabled: !!enabled });
}

/** 查询当前状态 */
export async function status() {
  const r = await fetch('/api/status');
  return r.json();
}

// ===================== 音频分类器 =====================
/** 查询分类器配置 + 最近状态 */
export async function classifierStatus() {
  const r = await fetch('/api/classifier/config');
  return r.json();
}

/** 修改分类器配置 (enabled / interval / labels), 字段均可省略 */
export function classifierConfig({ enabled, interval, labels } = {}) {
  const body = {};
  if (enabled !== undefined) body.enabled = !!enabled;
  if (interval !== undefined) body.interval = Number(interval);
  if (labels !== undefined) body.labels = labels;
  return post('/api/classifier/config', Object.keys(body).length ? body : null);
}

// ===================== 鸟叫定位门控 (BirdNET) =====================
/** 查询鸟叫门控配置 + 最近一次检测结果 */
export async function birdStatus() {
  const r = await fetch('/api/bird/config');
  return r.json();
}

/** 修改鸟叫门控配置 (enabled / threshold / interval / hangover) */
export function birdConfig({ enabled, threshold, interval, hangover } = {}) {
  const body = {};
  if (enabled !== undefined) body.enabled = !!enabled;
  if (threshold !== undefined) body.threshold = Number(threshold);
  if (interval !== undefined) body.interval = Number(interval);
  if (hangover !== undefined) body.hangover = Number(hangover);
  return post('/api/bird/config', Object.keys(body).length ? body : null);
}

// ===================== 说话人识别 =====================
export async function speakerStatus() {
  const r = await fetch('/api/speaker/config');
  return r.json();
}

export function speakerConfig({ enabled, interval, threshold } = {}) {
  const body = {};
  if (enabled !== undefined) body.enabled = !!enabled;
  if (interval !== undefined) body.interval = Number(interval);
  if (threshold !== undefined) body.threshold = Number(threshold);
  return post('/api/speaker/config', Object.keys(body).length ? body : null);
}

export async function speakerList() {
  const r = await fetch('/api/speaker/list');
  return r.json();
}

export function speakerDelete(id) {
  return post('/api/speaker/delete', { id: Number(id) });
}

export async function speakerRegisterWav(file, name, description = '') {
  const form = new FormData();
  form.append('file', file);
  form.append('name', name);
  if (description) form.append('description', description);
  const r = await fetch('/api/speaker/register-wav', {
    method: 'POST',
    body: form,
  });
  return r.json();
}

export function speakerRegisterPath(name, wavPath, description = '') {
  return post('/api/speaker/register', { name, wav_path: wavPath, description });
}

// ===================== 会话 / 对话记录 =====================
export function sessionStart(description = '') {
  return post('/api/session/start', { description });
}

export function sessionStop() {
  return post('/api/session/stop', {});
}

export async function sessionList() {
  const r = await fetch('/api/session/list');
  return r.json();
}

export async function conversationLogs(sessionId = null, limit = 100) {
  const params = new URLSearchParams();
  if (sessionId) params.set('session_id', sessionId);
  params.set('limit', String(limit));
  const r = await fetch('/api/conversation/logs?' + params);
  return r.json();
}

export function dbConnect() {
  return post('/api/db/connect', {});
}

// ===================== 语音识别 (ASR) =====================
export async function asrStatus() {
  const r = await fetch('/api/asr/config');
  return r.json();
}

export function asrConfig({ enabled, interval, language } = {}) {
  const body = {};
  if (enabled !== undefined) body.enabled = !!enabled;
  if (interval !== undefined) body.interval = Number(interval);
  if (language !== undefined) body.language = language;
  return post('/api/asr/config', Object.keys(body).length ? body : null);
}

/** 上传音频文件离线转写 (language: ''=自动 / 'Chinese' / 'English') */
export async function asrTranscribe(file, language = '') {
  const form = new FormData();
  form.append('file', file);
  if (language) form.append('language', language);
  const r = await fetch('/api/asr/transcribe', { method: 'POST', body: form });
  return r.json();
}

// ===================== 降噪 / 工作流 =====================
export async function denoiseStatus() {
  const r = await fetch('/api/denoise/config');
  return r.json();
}

export function denoiseConfig(mode) {
  return post('/api/denoise/config', { mode });
}

// ===================== 录制 =====================
/** 开始录制 */
export function startRecording() {
  return post('/api/recording/start', {});
}

/** 停止录制 */
export function stopRecording() {
  return post('/api/recording/stop', {});
}

/** 开始 4 麦独立录制 (4 个单声道 WAV) */
export function startMultiRecording() {
  return post('/api/recording/multi/start', {});
}

/** 停止 4 麦独立录制 */
export function stopMultiRecording() {
  return post('/api/recording/multi/stop', {});
}

/** 查询录制文件列表 */
export async function listRecordings() {
  const r = await fetch('/api/recordings');
  return r.json();
}

/** 构造录制文件下载 URL */
export function recordingDownloadUrl(name) {
  return '/api/recording/download/' + encodeURIComponent(name);
}
