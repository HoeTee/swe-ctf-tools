const CLOSED_MESSAGE = '容器已关闭，无法继续评测。请关闭当前页面，并返回 CTF 平台重新启动容器。';
const CLOSED_STATUS_CODES = new Set([404, 502, 503, 504]);

let auditSessionId = null;
let heartbeatTimer = null;
let heartbeatSeconds = 30;

function escapeHTML(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function titleFromChallengeId(challengeId) {
  const match = String(challengeId || '').match(/Q(\d+)$/);
  if (!match) return '第 1 题';
  return `第 ${Number(match[1])} 题`;
}

function setPageTitle(title) {
  document.title = title;
  document.getElementById('challenge-title').textContent = title;
}

function setStatus(text, state) {
  const statusText = document.getElementById('status-text');
  statusText.textContent = text;
  statusText.dataset.state = state || 'idle';
}

async function loadProblemMeta() {
  const response = await fetch('/static/problem.json', { cache: 'no-store' });
  const data = await response.json();
  setPageTitle(data.display_title || titleFromChallengeId(data.challenge_id));
}

async function readResponseJson(response) {
  const text = await response.text();
  if (!text) return {};
  try {
    return JSON.parse(text);
  } catch {
    return { passed: false, error: `HTTP ${response.status}`, message: text.slice(0, 1000) };
  }
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
    cache: 'no-store',
  });
  if (!response.ok) return null;
  return readResponseJson(response);
}

async function startAuditSession() {
  const data = await postJson('/api/audit/page-opened', {
    client_time: new Date().toISOString(),
    user_agent: navigator.userAgent,
  });
  if (!data || !data.session_id) return;
  auditSessionId = data.session_id;
  heartbeatSeconds = Number(data.heartbeat_seconds || heartbeatSeconds) || 30;
  scheduleHeartbeat();
}

function scheduleHeartbeat() {
  if (!auditSessionId) return;
  if (heartbeatTimer) window.clearInterval(heartbeatTimer);
  heartbeatTimer = window.setInterval(sendHeartbeat, Math.max(5, heartbeatSeconds) * 1000);
  sendHeartbeat();
}

async function sendHeartbeat() {
  if (!auditSessionId) return;
  await postJson('/api/audit/heartbeat', {
    session_id: auditSessionId,
    client_time: new Date().toISOString(),
    page_visible: !document.hidden,
  });
}

function resetResultForRun() {
  const result = document.getElementById('result');
  result.classList.remove('pass', 'fail', 'closed');
  document.getElementById('result-summary').textContent = '当前状态：评测中';
  document.getElementById('log').textContent = '正在执行评测，请稍候...';
}

function setBusy(busy) {
  const button = document.getElementById('submit-button');
  button.disabled = busy;
  button.textContent = busy ? '评测中...' : '开始评测';
  if (busy) {
    setStatus('评测中', 'running');
  }
}

function showClosedResult() {
  const result = document.getElementById('result');
  result.classList.remove('pass');
  result.classList.add('fail', 'closed');
  setStatus('容器已关闭', 'fail');
  document.getElementById('result-summary').textContent = CLOSED_MESSAGE;
  document.getElementById('log').textContent = CLOSED_MESSAGE;
  const button = document.getElementById('submit-button');
  button.disabled = true;
  button.textContent = '容器已关闭';
}

function showResult(data) {
  const result = document.getElementById('result');
  const summary = document.getElementById('result-summary');
  const log = document.getElementById('log');
  result.classList.remove('pass', 'fail', 'closed');

  if (data.passed) {
    result.classList.add('pass');
    setStatus('通过', 'pass');
    summary.innerHTML = `评测通过，耗时 ${escapeHTML(data.elapsed_seconds ?? '-')}s。<span class="flag">${escapeHTML(data.flag || '')}</span>`;
  } else {
    result.classList.add('fail');
    setStatus('未通过', 'fail');
    const reason = data.message || data.failed_step || data.error || 'unknown';
    summary.innerHTML = `评测未通过。失败原因：${escapeHTML(reason)}；耗时 ${escapeHTML(data.elapsed_seconds ?? '-')}s。`;
  }

  if (data.log_tail) {
    log.textContent = data.log_tail;
  } else if (data.trace || data.message) {
    log.textContent = data.trace || data.message;
  } else {
    log.textContent = '暂无详情';
  }
}

const fileInput = document.getElementById('submission-file');
fileInput.addEventListener('change', (event) => {
  const fileName = event.target.files[0]?.name || '仅支持 JSON 文件';
  document.getElementById('file-name').textContent = fileName;
});

document.getElementById('clear-button').addEventListener('click', () => {
  fileInput.value = '';
  document.getElementById('file-name').textContent = '仅支持 JSON 文件';
  document.getElementById('result').classList.remove('pass', 'fail', 'closed');
  document.getElementById('result-summary').textContent = '当前状态：未提交';
  document.getElementById('log').textContent = '暂无详情';
  setStatus('未提交', 'idle');
  const button = document.getElementById('submit-button');
  if (button.textContent !== '容器已关闭') {
    button.disabled = false;
  }
});

document.getElementById('submit-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const file = fileInput.files[0];
  if (!file) return;
  const formData = new FormData();
  formData.append('file', file);
  resetResultForRun();
  setBusy(true);
  try {
    const headers = {};
    if (auditSessionId) headers['X-Audit-Session'] = auditSessionId;
    const response = await fetch('/api/submit', { method: 'POST', body: formData, headers });
    if (CLOSED_STATUS_CODES.has(response.status)) {
      showClosedResult();
      return;
    }
    const data = await readResponseJson(response);
    showResult(data);
  } catch {
    showClosedResult();
  } finally {
    const button = document.getElementById('submit-button');
    if (button.textContent !== '容器已关闭') {
      button.disabled = false;
      button.textContent = '开始评测';
    }
  }
});

document.addEventListener('visibilitychange', () => {
  sendHeartbeat();
});

window.addEventListener('pagehide', () => {
  if (!auditSessionId || !navigator.sendBeacon) return;
  const payload = JSON.stringify({
    session_id: auditSessionId,
    client_time: new Date().toISOString(),
    page_visible: false,
  });
  navigator.sendBeacon('/api/audit/heartbeat', new Blob([payload], { type: 'application/json' }));
});

loadProblemMeta().catch(() => {
  setPageTitle('第 1 题');
});

startAuditSession().catch(() => {});
