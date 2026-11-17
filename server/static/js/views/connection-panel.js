// =====================================================================
// 视图: 左栏连接面板 / Connection Panel
// 绑定输入控件 + 按钮, 调用 api 服务; 与渲染解耦
// =====================================================================
import { DEFAULT_PORT } from '../config.js';
import { store } from '../core/store.js';
import { toast } from '../core/toast.js';
import { connect, disconnect, scan } from '../services/api.js';
import { $ } from '../utils.js';

let hostEl, portEl, winEl, btnConnect, btnDisconnect, btnScan, scanListEl;

export function init() {
  hostEl = $('host');
  portEl = $('port');
  winEl = $('win');
  btnConnect = $('btnConnect');
  btnDisconnect = $('btnDisconnect');
  btnScan = $('btnScan');
  scanListEl = $('scanList');

  btnConnect.addEventListener('click', onConnect);
  btnDisconnect.addEventListener('click', onDisconnect);
  btnScan.addEventListener('click', onScan);
  hostEl.addEventListener('keydown', (e) => { if (e.key === 'Enter') onConnect(); });
}

function onConnect() {
  const host = hostEl.value.trim();
  const port = parseInt(portEl.value) || DEFAULT_PORT;
  const win = parseInt(winEl.value) || 4;
  if (!host) { toast('请输入 ESP32 IP 地址', 'err'); return; }

  btnConnect.disabled = true;
  store.setState({ connState: 'connecting', connMsg: '连接中…' });
  connect({ host, port, winFrames: win })
    .then((r) => {
      if (!r.ok) {
        toast(r.msg || '连接失败', 'err');
        store.setState({ connState: 'idle', connMsg: '未连接' });
      }
    })
    .catch((e) => {
      toast('请求失败: ' + e, 'err');
      store.setState({ connState: 'idle', connMsg: '未连接' });
    });
}

function onDisconnect() {
  disconnect().then(() => {
    store.reset();
  });
}

function onScan() {
  btnScan.disabled = true;
  btnScan.textContent = '扫描中…';
  scanListEl.style.display = 'block';
  scanListEl.innerHTML = '<div class="scan-empty">扫描 192.168.x.1~254…</div>';

  const port = parseInt(portEl.value) || DEFAULT_PORT;
  scan(port)
    .then((r) => {
      if (!r.devices || !r.devices.length) {
        scanListEl.innerHTML = '<div class="scan-empty">未发现设备</div>';
        return;
      }
      scanListEl.innerHTML = '';
      r.devices.forEach((ip) => {
        const item = document.createElement('div');
        item.className = 'scan-item';
        item.innerHTML = `<span class="ip">${ip}</span><span class="tag">:${port}</span>`;
        item.addEventListener('click', () => { hostEl.value = ip; });
        scanListEl.appendChild(item);
      });
    })
    .catch(() => {
      scanListEl.innerHTML = '<div class="scan-empty">扫描失败</div>';
    })
    .finally(() => {
      btnScan.disabled = false;
      btnScan.textContent = '扫描局域网设备';
    });
}

/** 连接状态联动按钮可用性 */
export function render(s) {
  const connected = (s.connState === 'connected' || s.connState === 'streaming');
  btnConnect.disabled = connected;
  btnDisconnect.disabled = !connected;
}
