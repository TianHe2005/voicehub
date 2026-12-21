// =====================================================================
// WebSocket 实时流服务 / WS Service
// 管理 WS 生命周期 + 自动重连, 把后端消息分发到 store
// 视图层不感知 WS 细节, 只订阅 store
// =====================================================================
import { WS_URL } from '../config.js';
import { store } from '../core/store.js';
import { toast } from '../core/toast.js';

let ws = null;
let manualClose = false;
let reconnectTimer = null;

/** 后端状态字符串 -> 前端状态 key */
function mapState(s) {
  return {
    idle: 'idle', connecting: 'connecting', connected: 'connected',
    streaming: 'streaming', error: 'error', closed: 'idle',
  }[s] || 'idle';
}

function handle(msg) {
  if (msg.type === 'hello') return;
  if (msg.type === 'status') {
    const st = mapState(msg.state);
    store.setState({ connState: st, connMsg: msg.msg || '' });
    if (msg.msg) {
      const kind = st === 'error' ? 'err' : (st === 'streaming' ? 'ok' : '');
      toast(msg.msg, kind);
    }
  } else if (msg.type === 'frame') {
    store.applyFrame(msg);
  } else if (msg.type === 'recording') {
    store.applyRecording(msg);
  } else if (msg.type === 'multi_recording') {
    store.applyMultiRecording(msg);
  } else if (msg.type === 'audio_classification') {
    // 音频分类实时结果
    store.applyAudioClassification(msg);
  } else if (msg.type === 'bird_detection') {
    // 鸟叫定位门控实时结果
    store.applyBirdDetection(msg);
  } else if (msg.type === 'speaker_recognition') {
    // 说话人识别实时结果
    store.applySpeakerRecognition(msg);
  } else if (msg.type === 'asr') {
    // 语音识别实时结果
    store.applyAsr(msg);
  }
}

/** 连接 WebSocket, 断线自动重连 */
export function connectWS() {
  manualClose = false;
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;

  try {
    ws = new WebSocket(WS_URL);
  } catch (e) {
    scheduleReconnect();
    return;
  }

  ws.onmessage = (ev) => {
    let d;
    try { d = JSON.parse(ev.data); } catch { return; }
    handle(d);
  };

  ws.onclose = () => {
    if (!manualClose) scheduleReconnect();
  };

  ws.onerror = () => {
    try { ws.close(); } catch (_) {}
  };
}

/** 主动关闭 (页面卸载等) */
export function closeWS() {
  manualClose = true;
  if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  if (ws) { try { ws.close(); } catch (_) {} }
}

function scheduleReconnect() {
  if (manualClose) return;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  reconnectTimer = setTimeout(connectWS, 1500);
}
