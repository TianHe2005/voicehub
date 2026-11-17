// =====================================================================
// 配置常量 / Config
// 阵列几何、协议、UI 参数集中声明, 与业务逻辑解耦
// =====================================================================

// 阵列几何 (与固件 sound_localizer.h 一致)
export const MIC_ANGLES = [0, 90, 180, 270];   // MIC1~4 方位角
export const MIC_LABELS = ['MIC1 · 0°', 'MIC2 · 90°', 'MIC3 · 180°', 'MIC4 · 270°'];

// 协议默认值
export const DEFAULT_PORT = 8888;

// UI / 渲染参数
export const MAX_TRAIL = 60;        // 余辉历史点上限
export const DOA_SMOOTH = 0.18;     // DOA 方位角插值系数
export const SWEEP_SPEED = 0.6;     // 雷达扫描线角速度 (度/帧)
export const FRAME_LIMIT_HZ = 20;  // 前端帧处理限频 (Hz)
export const BROADCAST_INTERVAL_MS = 50;

// WebSocket 地址 (跟随页面协议)
export const WS_URL = (location.protocol === 'https:' ? 'wss' : 'ws') +
  '://' + location.host + '/ws';

// REST API 基址
export const API_BASE = '';

// 电平表量程 (dBFS -> 百分比)
export const METER_MIN_DB = -60;
export const METER_MAX_DB = 0;

// VAD 能量曲线参数
export const VAD_HISTORY = 180;        // VAD 能量历史点数 (约 9 秒 @20Hz)
export const VAD_ENERGY_MIN_DB = -80;  // 曲线 Y 轴下限
export const VAD_ENERGY_MAX_DB = -10;  // 曲线 Y 轴上限
