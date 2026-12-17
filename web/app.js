'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const el = (tag, attrs = {}, ...kids) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null) node.append(kid);
  return node;
};
const icon = (paths, size = 18, sw = 1.75) =>
  `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${sw}" stroke-linecap="round" stroke-linejoin="round">${paths}</svg>`;
const ICON = {
  book: '<path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/>',
  moon: '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
  x: '<path d="M18 6 6 18M6 6l12 12"/>',
  trash: '<path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>',
};

/* ---------- 主题 ---------- */
const themeBtn = $('#themeBtn');
function paintTheme() {
  const dark = document.documentElement.dataset.theme === 'dark';
  themeBtn.innerHTML = icon(dark ? ICON.sun : ICON.moon);
}
themeBtn.addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  localStorage.setItem('theme', next);
  paintTheme();
});
paintTheme();

/* ---------- 提示 ---------- */
function toast(text, kind = '') {
  const t = el('div', { class: `toast ${kind ? 'toast-' + kind : ''}`, text });
  $('#toasts').append(t);
  requestAnimationFrame(() => t.classList.add('show'));
  setTimeout(() => { t.classList.remove('show'); setTimeout(() => t.remove(), 400); }, 3200);
}

/* ---------- 设置 ---------- */
const HINTS = {
  tier: {
    basic: '只用小模型，速度最快，适合版面简单的纯文字书',
    standard: '推荐。小模型加视觉大模型，版面、公式、表格、代码识别更准，在本机显卡上运行',
    advanced: '在标准档基础上做更多推理，更慢，适合版面复杂或扫描质量差的书',
  },
  proofread: {
    fast: '推荐。模型只看 OCR 文本、只输出要改的地方，和 OCR 同时进行；拿不准的页才调原图核对。一本 300 页的书约消耗 40 万 tokens',
    careful: '每一页都把扫描图发给模型对照，适合公式、表格密集或扫描质量差的书。额度消耗约为快速的 4 倍',
    off: '不调用模型，OCR 结果由程序整理后直接生成 EPUB，不消耗订阅额度',
  },
  model: {
    haiku: '最省额度，能改掉大部分明显的错字',
    sonnet: '推荐。又快又准，额度消耗适中',
    opus: '最仔细，额度消耗约为 Sonnet 的数倍，适合篇幅不大的重要书稿',
  },
  math: {
    mathml: '矢量公式，跟随阅读器的字号和深色模式。Apple Books、Calibre、Koodo Reader、Kindle 都支持',
    svg: '把每个公式存成 SVG 图片，不支持 MathML 的阅读器也能显示，但深色模式下仍是黑字',
  },
};
const options = Object.assign(
  { tier: 'standard', proofread: 'fast', model: 'sonnet', math: 'mathml', concurrency: 4, cover: true, pages: '' },
  JSON.parse(localStorage.getItem('options2') || '{}'),
);
options.pages = '';
function saveOptions() {
  const { pages, ...rest } = options;
  localStorage.setItem('options2', JSON.stringify(rest));
}
function paintOptions() {
  document.querySelectorAll('.seg[data-opt]').forEach((seg) => {
    const key = seg.dataset.opt;
    seg.querySelectorAll('button').forEach((b) => {
      const on = String(options[key]) === b.dataset.v;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on);
    });
    const hint = $('#hint-' + key);
    if (hint && HINTS[key]) hint.textContent = HINTS[key][options[key]] || '';
  });
}
document.querySelectorAll('.seg[data-opt]').forEach((seg) => {
  seg.addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    const key = seg.dataset.opt;
    let v = b.dataset.v;
    if (key === 'concurrency') v = Number(v);
    if (key === 'cover') v = v === 'true';
    options[key] = v;
    saveOptions();
    paintOptions();
  });
});
$('#pages').addEventListener('input', (e) => { options.pages = e.target.value.trim(); });
$('#moreBtn').addEventListener('click', () => {
  const more = $('#more');
  more.hidden = !more.hidden;
  $('#moreBtn').textContent = more.hidden ? '更多设置' : '收起';
  $('#moreBtn').setAttribute('aria-expanded', String(!more.hidden));
});
paintOptions();

/* ---------- 系统状态 ---------- */
async function loadStatus() {
  const host = $('#sysStatus');
  try {
    const s = await (await fetch('/api/status')).json();
    host.innerHTML = '';
    const c = s.claude || {};
    const sub = c.subscription ? c.subscription.charAt(0).toUpperCase() + c.subscription.slice(1) + ' 订阅' : '订阅';
    const claudeOk = c.ok && c.authMethod === 'claude.ai';
    host.append(el('span', { class: 'sys-item', title: claudeOk ? '校对通过本机 Claude Code 的登录状态调用，计入订阅额度' : '请在终端运行 claude，然后输入 /login 用订阅账号登录' },
      el('span', { class: 'dot ' + (claudeOk ? 'ok' : 'bad') }),
      el('span', { class: 'sys-text', text: claudeOk ? `Claude · ${sub}` : (c.ok ? 'Claude 不是订阅登录' : 'Claude 未登录') })));
    const ocrOk = s.ocr && s.ocr.standard;
    host.append(el('span', { class: 'sys-item', title: ocrOk ? 'OCR 模型已下载到 data/mineru' : '第一次转换时会自动下载约 3 GB 的 OCR 模型' },
      el('span', { class: 'dot ' + (ocrOk ? 'ok' : 'warn') }),
      el('span', { class: 'sys-text', text: ocrOk ? 'OCR 模型就绪' : 'OCR 模型待下载' })));
  } catch {
    host.textContent = '';
  }
}
loadStatus();

/* ---------- 上传 ---------- */
const drop = $('#drop');
const fileInput = $('#file');
drop.addEventListener('click', () => fileInput.click());
drop.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); } });
fileInput.addEventListener('change', () => { addFiles([...fileInput.files]); fileInput.value = ''; });

let dragDepth = 0;
const veil = $('#veil');
const hasFiles = (e) => e.dataTransfer && [...e.dataTransfer.types].includes('Files');
window.addEventListener('dragenter', (e) => { if (!hasFiles(e)) return; e.preventDefault(); dragDepth++; veil.classList.add('show'); });
window.addEventListener('dragover', (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener('dragleave', (e) => { if (!hasFiles(e)) return; dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) veil.classList.remove('show'); });
window.addEventListener('drop', (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  veil.classList.remove('show');
  addFiles([...e.dataTransfer.files]);
});

const uploads = new Map(); // 临时 id -> {name, size, percent}
let uploadSeq = 0;
function addFiles(files) {
  const pdfs = files.filter((f) => /\.pdf$/i.test(f.name));
  if (pdfs.length < files.length) toast('只支持 PDF 文件，其他文件已忽略', 'error');
  pdfs.forEach(uploadOne);
}
function uploadOne(file) {
  const id = 'up' + ++uploadSeq;
  uploads.set(id, { id, name: file.name, size: file.size, percent: 0 });
  render();
  const form = new FormData();
  form.append('file', file);
  form.append('options', JSON.stringify(options));
  const xhr = new XMLHttpRequest();
  xhr.open('POST', '/api/jobs');
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) { uploads.get(id).percent = Math.round((e.loaded / e.total) * 100); render(); }
  };
  xhr.onload = () => {
    uploads.delete(id);
    if (xhr.status >= 200 && xhr.status < 300) {
      const job = JSON.parse(xhr.responseText);
      jobs = [job, ...jobs.filter((j) => j.id !== job.id)];
      toast(`已开始转换：${file.name}`, 'success');
    } else {
      let msg = '上传失败';
      try { msg = JSON.parse(xhr.responseText).detail || msg; } catch { /* 保持默认提示 */ }
      toast(`${file.name}：${msg}`, 'error');
    }
    render();
  };
  xhr.onerror = () => { uploads.delete(id); toast(`${file.name}：上传失败，服务是否还在运行？`, 'error'); render(); };
  xhr.send(form);
}

/* ---------- 任务列表 ---------- */
let jobs = [];
const cards = new Map();
const STATE_TEXT = { queued: '排队中', running: '转换中', paused: '已暂停', done: '已完成', error: '出错', canceled: '已取消' };
const STATE_DOT = { queued: '', running: 'run', paused: 'warn', done: 'ok', error: 'bad', canceled: '' };
const STEPS = [['ocr', 'OCR 识别'], ['outline', '结构分析'], ['proofread', '校对排版'], ['build', '生成 EPUB']];

const fmtSize = (n) => (n > 1048576 ? (n / 1048576).toFixed(1) + ' MB' : Math.max(1, Math.round(n / 1024)) + ' KB');
function fmtTime(s) {
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}` : `${m}:${String(sec).padStart(2, '0')}`;
}
function fmtEta(s) {
  if (s == null) return '';
  if (s < 60) return '不到 1 分钟';
  if (s < 3600) return `约 ${Math.round(s / 60)} 分钟`;
  return `约 ${Math.floor(s / 3600)} 小时 ${Math.round((s % 3600) / 60)} 分钟`;
}
const fmtTok = (n) => (n >= 1e6 ? (n / 1e6).toFixed(2) + 'M' : n >= 1000 ? Math.round(n / 1000) + 'k' : String(n));

function makeCard(id) {
  const c = {};
  c.root = el('article', { class: 'card job' });
  c.title = el('div', { class: 'job-title' });
  c.meta = el('div', { class: 'job-meta' });
  c.dot = el('span', { class: 'dot' });
  c.stateText = el('span');
  c.state = el('div', { class: 'job-state' }, c.dot, c.stateText);
  const ico = el('div', { class: 'job-ico' });
  ico.innerHTML = icon(ICON.book, 19);
  c.fill = el('i');
  c.pct = el('div', { class: 'pct' });
  c.steps = {};
  const stepsRow = el('div', { class: 'steps' });
  for (const [key, name] of STEPS) {
    const s = { root: el('div', { class: 'step' }), val: el('div', { class: 'step-val' }) };
    s.root.append(el('div', { class: 'step-name', text: name }), s.val);
    c.steps[key] = s;
    stepsRow.append(s.root);
  }
  c.msg = el('div', { class: 'job-msg' });
  c.info = el('div', { class: 'info' });
  c.actions = el('div', { class: 'job-foot' });
  c.root.append(
    el('div', { class: 'job-top' }, ico, el('div', { class: 'job-main' }, c.title, c.meta), c.state),
    el('div', { class: 'bar-row' }, el('div', { class: 'bar' }, c.fill), c.pct),
    stepsRow, c.msg, c.actions,
  );
  c.actionsKey = '';
  cards.set(id, c);
  return c;
}

function stepValue(job, key) {
  const st = (job.stages || {})[key] || { done: 0, total: 0 };
  const off = job.options && job.options.proofread === 'off';
  if ((key === 'outline' || key === 'proofread') && off) return '已关闭';
  if (key === 'ocr') return st.total ? `${st.done} / ${st.total} 页` : '等待中';
  if (key === 'proofread') return st.total ? `${st.done} / ${st.total} 页` : '等待中';
  if (st.total && st.done >= st.total) return '完成';
  return job.stage === key && job.status === 'running' ? '进行中' : '等待中';
}

function paintJob(job) {
  const c = cards.get(job.id) || makeCard(job.id);
  c.root.className = `card job is-${job.status}`;
  c.title.textContent = job.title || job.filename.replace(/\.pdf$/i, '');
  const meta = [job.filename];
  if (job.author) meta.unshift(job.author);
  if (job.page_count) meta.push(job.total_pages && job.total_pages !== job.page_count ? `${job.page_count} / ${job.total_pages} 页` : `${job.page_count} 页`);
  if (job.size) meta.push(fmtSize(job.size));
  c.meta.textContent = meta.join(' · ');
  c.dot.className = 'dot ' + (STATE_DOT[job.status] || '');
  c.stateText.textContent = STATE_TEXT[job.status] || job.status;
  c.state.className = 'job-state s-' + job.status;
  c.fill.style.width = job.percent + '%';
  c.pct.textContent = Math.floor(job.percent) + '%';

  for (const [key] of STEPS) {
    const st = (job.stages || {})[key] || {};
    const s = c.steps[key];
    const finished = job.status === 'done' || (st.total > 0 && st.done >= st.total);
    const working = job.status === 'running' && !finished && (job.stage === key || (st.total > 0 && (key === 'ocr' || st.done > 0)));
    s.root.className = 'step' + (working ? ' active' : finished ? ' finished' : '');
    s.val.textContent = stepValue(job, key);
  }

  let msg = '';
  if (job.status === 'error') msg = job.error || '转换出错';
  else if (job.status === 'done') {
    const st = job.stats || {};
    const bits = [];
    if (st.toc_entries != null) bits.push(`${st.toc_entries} 条目录`);
    if (st.images) bits.push(`${st.images} 张图`);
    if (st.formulas) bits.push(`${st.formulas} 个公式`);
    msg = bits.join(' · ');
    const fixed = (st.fix || 0) + (st.set || 0);
    if (fixed) bits.push(`改正 ${fixed} 处`);
    msg = bits.join(' · ');
    if (st.raw_pages) msg += `${msg ? ' · ' : ''}${st.raw_pages} 页未校对`;
    if (job.warnings) msg += `${msg ? ' · ' : ''}${job.warnings} 处提醒，详见日志`;
  } else msg = job.message || '';
  c.msg.textContent = msg;
  c.msg.className = 'job-msg' + (job.status === 'error' ? ' err' : '');
  c.msg.hidden = !msg;

  const info = [];
  if (job.elapsed) info.push('用时 ' + fmtTime(job.elapsed));
  if (job.status === 'running' && job.eta != null) info.push('还需' + fmtEta(job.eta));
  const u = job.usage || {};
  if (u.calls) info.push(`模型调用 ${u.calls} 次 · 输入 ${fmtTok(u.input_tokens)} / 输出 ${fmtTok(u.output_tokens)} tokens`);
  c.info.textContent = info.join(' · ');

  const ocr = (job.stages || {}).ocr || {};
  const canFinish = ocr.total > 0 && ocr.done >= ocr.total && (job.options || {}).proofread !== 'off';
  const rawPages = (job.stats || {}).raw_pages || 0;
  const key = [job.status, Object.keys(job.outputs || {}).join(','), canFinish, rawPages > 0].join('|');
  if (key !== c.actionsKey) {
    c.actionsKey = key;
    c.actions.innerHTML = '';
    c.actions.append(c.info);
    const btn = (text, cls, fn) => el('button', { class: 'btn btn-sm ' + cls, type: 'button', text, onclick: fn });
    const id = job.id;
    if (job.status === 'done') {
      c.actions.append(...[
        btn('日志', 'btn-ghost', () => showLog(id)),
        btn('删除', 'btn-danger', () => confirmDelete(id)),
        rawPages > 0 ? btn('补做校对', '', () => post(`/api/jobs/${id}/resume`)) : null,
        btn('打开文件夹', '', () => post(`/api/jobs/${id}/open-folder`)),
        btn('预览', '', () => window.open(`/api/jobs/${id}/preview/nav.xhtml`, '_blank')),
        btn('Markdown', '', () => download(id, 'md')),
        btn('下载 EPUB', 'btn-primary', () => download(id, 'epub')),
      ].filter(Boolean));
    } else if (job.status === 'running' || job.status === 'queued') {
      c.actions.append(btn('日志', 'btn-ghost', () => showLog(id)), btn('取消', '', () => post(`/api/jobs/${id}/cancel`)));
    } else {
      c.actions.append(...[
        btn('日志', 'btn-ghost', () => showLog(id)),
        btn('删除', 'btn-danger', () => confirmDelete(id)),
        canFinish && job.status !== 'error' ? btn('直接生成', '', () => post(`/api/jobs/${id}/finish`)) : null,
        btn(job.status === 'error' ? '重试' : '继续', 'btn-primary', () => post(`/api/jobs/${id}/resume`)),
      ].filter(Boolean));
    }
  }
  return c.root;
}

function paintUpload(u) {
  let c = cards.get(u.id);
  if (!c) {
    c = makeCard(u.id);
    c.root.querySelector('.steps').remove();
    c.actions.remove();
  }
  c.root.className = 'card job is-running';
  c.title.textContent = u.name.replace(/\.pdf$/i, '');
  c.meta.textContent = `${u.name} · ${fmtSize(u.size)}`;
  c.dot.className = 'dot run';
  c.stateText.textContent = '上传中';
  c.state.className = 'job-state s-running';
  c.fill.style.width = u.percent + '%';
  c.pct.textContent = u.percent + '%';
  c.msg.hidden = true;
  return c.root;
}

function render() {
  const host = $('#jobs');
  const wanted = [...[...uploads.values()].map((u) => [u.id, paintUpload(u)]), ...jobs.map((j) => [j.id, paintJob(j)])];
  const ids = new Set(wanted.map(([id]) => id));
  for (const [id, c] of cards) if (!ids.has(id)) { c.root.remove(); cards.delete(id); }
  wanted.forEach(([, node], i) => { if (host.children[i] !== node) host.insertBefore(node, host.children[i] || null); });
  const n = wanted.length;
  $('#empty').hidden = n > 0;
  $('#jobsHead').hidden = n === 0;
  const running = jobs.filter((j) => j.status === 'running' || j.status === 'queued').length + uploads.size;
  $('#jobsCount').textContent = running ? `${running} 个进行中，共 ${n} 个` : `共 ${n} 个`;
  document.title = running ? `(${running}) PDF 转 EPUB` : 'PDF 转 EPUB';
}

/* ---------- 操作 ---------- */
async function post(url, method = 'POST') {
  try {
    const r = await fetch(url, { method });
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      toast(d.detail || '操作失败', 'error');
    }
  } catch { toast('连不上服务，请确认它还在运行', 'error'); }
  refresh();
}
function download(id, kind) {
  const a = el('a', { href: `/api/jobs/${id}/download/${kind}` });
  document.body.append(a);
  a.click();
  a.remove();
}
function modal(content) {
  const overlay = el('div', { class: 'modal-overlay' });
  const close = () => { overlay.remove(); document.removeEventListener('keydown', onKey); };
  const onKey = (e) => { if (e.key === 'Escape') close(); };
  overlay.addEventListener('mousedown', (e) => { if (e.target === overlay) close(); });
  document.addEventListener('keydown', onKey);
  overlay.append(content(close));
  document.body.append(overlay);
  return close;
}
async function showLog(id) {
  const text = await (await fetch(`/api/jobs/${id}/log`)).text();
  modal((close) => {
    const x = el('button', { class: 'modal-x', type: 'button', 'aria-label': '关闭', onclick: close });
    x.innerHTML = icon(ICON.x, 14, 2.2);
    const body = el('pre', { class: 'log-body', text: text || '（暂无日志）' });
    setTimeout(() => { body.scrollTop = body.scrollHeight; });
    return el('div', { class: 'modal' },
      el('div', { class: 'modal-header' }, el('span', { text: '转换日志' }), x),
      el('div', { class: 'modal-body' }, body),
      el('div', { class: 'modal-footer' }, el('button', { class: 'btn', type: 'button', text: '关闭', onclick: close })));
  });
}
function confirmDelete(id) {
  const job = jobs.find((j) => j.id === id);
  modal((close) => {
    const ico = el('div', { class: 'confirm-ico' });
    ico.innerHTML = icon(ICON.trash, 22);
    const ok = el('button', { class: 'btn btn-red', type: 'button', text: '删除', onclick: () => { close(); post(`/api/jobs/${id}`, 'DELETE'); } });
    setTimeout(() => ok.focus());
    return el('div', { class: 'modal confirm' }, ico,
      el('h3', { text: '删除这个任务？' }),
      el('p', { text: `《${(job && (job.title || job.filename)) || ''}》的转换结果和中间文件都会被删除，无法恢复。` }),
      el('div', { class: 'confirm-btns' }, el('button', { class: 'btn', type: 'button', text: '取消', onclick: close }), ok));
  });
}

/* ---------- 实时更新 ---------- */
async function refresh() {
  try {
    const d = await (await fetch('/api/jobs')).json();
    jobs = d.jobs;
    render();
  } catch { /* 服务暂时连不上，等下一次 */ }
}
function connect() {
  const es = new EventSource('/api/events');
  es.onmessage = (e) => { jobs = JSON.parse(e.data).jobs; render(); };
  es.onerror = () => { es.close(); setTimeout(connect, 3000); };
}
refresh().then(connect);
