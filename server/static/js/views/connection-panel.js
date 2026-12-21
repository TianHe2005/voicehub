// =====================================================================
// 视图: 左栏连接面板 / Connection Panel
// 绑定输入控件 + 按钮, 调用 api 服务; 与渲染解耦
// =====================================================================
import { DEFAULT_PORT } from '../config.js';
import { store } from '../core/store.js';
import { toast } from '../core/toast.js';
import { connect, disconnect, scan, listSerialPorts } from '../services/api.js';
import { $ } from '../utils.js';

let hostEl, portEl, winEl, btnConnect, btnDisconnect, btnScan, scanListEl;
let transportBtns, tcpFields, serialFields, serialPortEl, baudrateEl, serialRefreshBtn;
let currentTransport = 'tcp';

export function init() {
  hostEl = $('host');
  portEl = $('port');
  winEl = $('win');
  btnConnect = $('btnConnect');
  btnDisconnect = $('btnDisconnect');
  btnScan = $('btnScan');
  scanListEl = $('scanList');
  transportBtns = document.querySelectorAll('#connTransport button');
  tcpFields = $('tcpFields');
  serialFields = $('serialFields');
  serialPortEl = $('serialPort');
  baudrateEl = $('baudrate');
  serialRefreshBtn = $('serialRefresh');
  if (transportBtns) transportBtns.forEach((b) => b.addEventListener('click', () => setTransport(b.dataset.tr)));
  if (serialRefreshBtn) serialRefreshBtn.addEventListener('click', refreshSerialPorts);
  setTransport('tcp');

  btnConnect.addEventListener('click', onConnect);
  btnDisconnect.addEventListener('click', onDisconnect);
  btnScan.addEventListener('click', onScan);
  hostEl.addEventListener('keydown', (e) => { if (e.key === 'Enter') onConnect(); });
}

function setTransport(tr) {
  currentTransport = tr;
  if (transportBtns) transportBtns.forEach((b) => b.classList.toggle('active', b.dataset.tr === tr));
  if (tcpFields) tcpFields.style.display = (tr === 'tcp') ? '' : 'none';
  if (serialFields) serialFields.style.display = (tr === 'serial') ? '' : 'none';
  if (tr === 'serial') refreshSerialPorts();
}

async function refreshSerialPorts() {
  if (!serialPortEl) return;
  serialPortEl.innerHTML = '<option value="">加载中...</option>';
  try {
    const data = await listSerialPorts();
    const ports = Array.isArray(data && data.ports) ? data.ports : [];
    serialPortEl.innerHTML = '';
    if (!ports.length) {
      serialPortEl.innerHTML = '<option value="">未发现串口</option>';
      return;
    }
    let picked = '';
    ports.forEach((p) => {
      const opt = document.createElement('option');
      opt.value = p.device;
      opt.textContent = p.likely_esp32 ? `${p.device}  ★ ${p.desc || ''}` : `${p.device}  ${p.desc || ''}`;
      serialPortEl.appendChild(opt);
      if (!picked && p.likely_esp32) picked = p.device;
    });
    if (!picked) picked = ports[0].device;
    serialPortEl.value = picked;
  } catch (e) {
    serialPortEl.innerHTML = '<option value="">读取串口失败</option>';
    toast('读取串口列表失败: ' + e, 'err');
  }
}

function onConnect() {
  const win = parseInt(winEl.value) || 4;
  const params = { winFrames: win, transport: currentTransport };

  if (currentTransport === 'serial') {
    const sp = serialPortEl && serialPortEl.value ? serialPortEl.value.trim() : '';
    const baud = parseInt(baudrateEl && baudrateEl.value) || 4000000;
    if (!sp) { toast('请选择串口', 'err'); return; }
    params.serial_port = sp;
    params.baudrate = baud;
  } else {
    const host = hostEl.value.trim();
    const port = parseInt(portEl.value) || DEFAULT_PORT;
    if (!host) { toast('请输入 ESP32 IP 地址', 'err'); return; }
    params.host = host;
    params.port = port;
  }

  btnConnect.disabled = true;
  store.setState({ connState: 'connecting', connMsg: '连接中…' });
  connect(params)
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
