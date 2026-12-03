"""根路径的单文件可视化面板（纯原生 JS，无外部依赖）。

主提交入口仍是 FastAPI 自带的 /docs；这个面板只是把“提交 -> 去向/来源 ->
精检位占用”做成可直接观察的页面，便于人工实测与演示。
"""
from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>分拣线推理网关 · 岔口决策面板</title>
<style>
  :root { --bg:#0f172a; --card:#1e293b; --line:#334155; --txt:#e2e8f0; --muted:#94a3b8;
          --ok:#22c55e; --ng:#ef4444; --man:#f59e0b; --accent:#38bdf8; }
  * { box-sizing:border-box; }
  body { margin:0; font-family: -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
         background:var(--bg); color:var(--txt); }
  header { padding:18px 24px; border-bottom:1px solid var(--line); display:flex; flex-wrap:wrap;
           gap:12px; align-items:center; justify-content:space-between; }
  header h1 { font-size:18px; margin:0; }
  header a { color:var(--accent); text-decoration:none; font-size:14px; }
  main { display:grid; grid-template-columns: 380px 1fr 360px; gap:16px; padding:16px 24px; }
  @media (max-width:1100px){ main { grid-template-columns:1fr; } }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; }
  .card h2 { font-size:15px; margin:0 0 12px; color:#fff; }
  label { display:block; font-size:13px; color:var(--muted); margin:10px 0 4px; }
  input[type=number], input[type=text] { width:100%; padding:9px 10px; border-radius:8px; border:1px solid var(--line);
         background:#0b1220; color:var(--txt); font-size:14px; }
  .row { display:flex; gap:10px; align-items:center; }
  .row label { margin:0; color:var(--txt); }
  button { margin-top:14px; width:100%; padding:11px; border:0; border-radius:9px; background:var(--accent);
           color:#082f49; font-size:15px; font-weight:700; cursor:pointer; }
  button:disabled { opacity:.5; cursor:wait; }
  .badge { display:inline-block; padding:2px 10px; border-radius:999px; font-size:12px; font-weight:700; }
  .b-pass { background:rgba(34,197,94,.18); color:var(--ok); }
  .b-reject { background:rgba(239,68,68,.18); color:var(--ng); }
  .b-manual { background:rgba(245,158,11,.18); color:var(--man); }
  .b-coarse { background:rgba(56,189,248,.18); color:var(--accent); }
  .b-fine { background:rgba(168,85,247,.2); color:#c084fc; }
  .b-timeout { background:rgba(245,158,11,.22); color:var(--man); }
  .b-p0 { background:rgba(239,68,68,.2); color:#fca5a5; }
  .b-p1 { background:rgba(148,163,184,.2); color:#cbd5e1; }
  .mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px; word-break:break-all; }
  .muted { color:var(--muted); font-size:12.5px; }
  pre { background:#0b1220; border:1px solid var(--line); border-radius:8px; padding:10px; overflow:auto;
        font-size:12px; max-height:340px; }
  .slot-occ { border-left:4px solid var(--ng); padding:10px 12px; background:#0b1220; border-radius:8px; margin-bottom:10px; }
  .slot-free { border-left:4px solid var(--ok); padding:10px 12px; background:#0b1220; border-radius:8px; margin-bottom:10px; }
  .bar { height:8px; background:#1e293b; border-radius:99px; overflow:hidden; margin-top:8px; }
  .bar > div { height:100%; background:linear-gradient(90deg,#38bdf8,#a855f7); width:0%; transition:width .2s; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  td,th { text-align:left; padding:6px 4px; border-bottom:1px solid var(--line); vertical-align:top; }
  .tl { list-style:none; margin:8px 0 0; padding:0; max-height:260px; overflow:auto; }
  .tl li { padding:5px 0 5px 14px; border-left:2px solid var(--line); margin-left:6px; font-size:12.5px; position:relative; }
  .tl li::before { content:""; position:absolute; left:-5px; top:10px; width:8px; height:8px; border-radius:50%; background:var(--accent); }
  .err { color:#fca5a5; font-size:13px; margin-top:10px; white-space:pre-wrap; }
  .kv { display:grid; grid-template-columns:96px 1fr; gap:4px 10px; font-size:13px; margin-top:8px; }
</style>
</head>
<body>
<header>
  <h1>🏭 分拣线推理网关 · 岔口决策（放行 / 剔除 / 转人工）</h1>
  <div>
    <a href="/docs" target="_blank">📘 FastAPI /docs 提交表单</a>
    &nbsp;|&nbsp;
    <a href="/api/fine-slot" target="_blank">精检位 JSON</a>
    &nbsp;|&nbsp;
    <a href="/api/config" target="_blank">配置 JSON</a>
  </div>
</header>
<main>
  <section class="card">
    <h2>① 提交送检（划痕 / 亮度差 / 时限）</h2>
    <form id="submitForm">
      <label>划痕长度（mm，0–20）</label>
      <input type="number" id="scratch" step="0.01" min="0" max="20" value="0.5" required />
      <label>亮度差（0–255）</label>
      <input type="number" id="bright" step="1" min="0" max="255" value="25" required />
      <label>判定时限（毫秒，从送检起算）</label>
      <input type="number" id="deadline" step="10" min="1" max="3600000" value="3000" required />
      <div class="row" style="margin-top:12px">
        <input type="checkbox" id="early" /> <label for="early">精检提前开跑（低优先级预判，粗筛未达标则提权）</label>
      </div>
      <button type="submit" id="submitBtn">提交送检</button>
      <div id="submitErr" class="err"></div>
    </form>
    <hr style="border-color:var(--line);margin:18px 0" />
    <h2>② 按送检号查询</h2>
    <div class="row">
      <input type="text" id="queryId" placeholder="INS-..." />
      <button style="width:auto;margin:0;padding:9px 16px" id="queryBtn">查询</button>
    </div>
  </section>

  <section class="card">
    <h2>③ 送检单状态与判定来源</h2>
    <div id="recordBox"><p class="muted">提交后这里会自动跟踪最新送检单；也可以在左侧输入送检号查询。</p></div>
  </section>

  <section class="card">
    <h2>④ 唯一精检执行位占用</h2>
    <div id="slotBox"><p class="muted">加载中…</p></div>
    <h2 style="margin-top:18px">排队队列</h2>
    <div id="queueBox"></div>
    <h2 style="margin-top:18px">统计</h2>
    <div id="statsBox" class="muted"></div>
  </section>
</main>

<script>
const $ = (id) => document.getElementById(id);
let trackedId = null, pollTimer = null;

function badge(text, cls){ return `<span class="badge ${cls}">${text}</span>`; }
function destBadge(d){ if(d==='pass') return badge('放行','b-pass');
  if(d==='reject') return badge('剔除','b-reject');
  if(d==='manual') return badge('转人工','b-manual'); return '<span class="muted">—</span>'; }
function sourceBadge(s){ if(s==='coarse') return badge('粗筛','b-coarse');
  if(s==='fine') return badge('精检','b-fine');
  if(s==='timeout') return badge('超时·转人工','b-timeout'); return '<span class="muted">—</span>'; }

async function api(path, opts){
  const r = await fetch(path, opts);
  const text = await r.text();
  let data; try { data = JSON.parse(text); } catch(e){ data = {detail:text}; }
  if(!r.ok) throw new Error((data && data.detail) ? JSON.stringify(data.detail) : ('HTTP '+r.status));
  return data;
}

function renderRecord(d){
  if(!d){ $('recordBox').innerHTML = '<p class="muted">无记录</p>'; return; }
  const c = d.coarse || {}, f = d.fine || {};
  let html = `<div class="row" style="justify-content:space-between">
      <span class="mono">${d.submission_id}</span>
      <span>${destBadge(d.destination)} ${sourceBadge(d.decision_source)}</span></div>`;
  html += `<div class="kv">
    <span class="muted">状态</span><span>${d.status_cn}</span>
    <span class="muted">特征</span><span class="mono">划痕 ${d.features.scratch_length_mm} mm / 亮度差 ${d.features.brightness_diff}</span>
    <span class="muted">时限</span><span>${d.deadline_ms} ms（${d.submitted_at} → ${d.deadline_at}）</span>
    <span class="muted">原因</span><span>${d.reason || '—'}</span>
    <span class="muted">粗筛</span><span>${c.label ? (c.label==='pass'?'pass 放行':'reject 剔除')+' · 置信度 '+c.confidence+
        ' / 阈值 '+c.threshold+' · '+(c.accepted?'达标采用':'未达标')+' · '+c.inference_ms+'ms' : '未执行'}</span>
    <span class="muted">精检</span><span>${f.state}${f.label ? ' · '+(f.label==='pass'?'pass':'reject')+' · 置信度 '+f.confidence : ''}${f.awaiting_coarse ? ' · 已完成待粗筛定夺（去向未定）' : ''}${f.result_used ? ' · 结果已采用' : ''}${f.late ? ' · 迟到结果已丢弃' : ''}${f.superseded_by ? ' · 被 '+f.superseded_by+' 取代' : ''}</span>
  </div>`;
  html += `<ul class="tl">` + d.timeline.map(e =>
    `<li><span class="muted">+${e.t_ms}ms</span> <b>${e.event}</b> ${e.detail && Object.keys(e.detail).length ? '<span class="muted mono">'+JSON.stringify(e.detail)+'</span>' : ''}</li>`
  ).join('') + `</ul>`;
  $('recordBox').innerHTML = html;
}

async function pollRecord(id){
  try { renderRecord(await api('/api/inspections/'+encodeURIComponent(id))); } catch(e){ /* ignore */ }
}

$('submitForm').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  $('submitErr').textContent = ''; $('submitBtn').disabled = true;
  try {
    const body = {
      scratch_length_mm: parseFloat($('scratch').value),
      brightness_diff: parseFloat($('bright').value),
      deadline_ms: parseInt($('deadline').value, 10),
      early_start: $('early').checked
    };
    const res = await api('/api/inspections', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    trackedId = res.submission_id; $('queryId').value = trackedId;
    await pollRecord(trackedId);
    if(pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(() => pollRecord(trackedId), 400);
  } catch(e){ $('submitErr').textContent = '提交失败：' + e.message; }
  finally { $('submitBtn').disabled = false; }
});

$('queryBtn').addEventListener('click', async () => {
  const id = $('queryId').value.trim(); if(!id) return;
  trackedId = id;
  if(pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(() => pollRecord(trackedId), 600);
  await pollRecord(id);
});

function renderSlot(s){
  if(s.occupied && s.occupant){
    const o = s.occupant;
    const pct = o.started_elapsed_ms != null && o.started_at ? Math.min(100,
      100 * (o.started_elapsed_ms / Math.max(1, (o.configured_duration_ms ?? 1)))) : 0;
    $('slotBox').innerHTML = `<div class="slot-occ">
      <div class="row" style="justify-content:space-between"><b>🔴 占用中</b>
        ${badge(o.priority==='coarse_failed' ? '已知粗筛未达标' : '提前预判', o.priority==='coarse_failed'?'b-p0':'b-p1')}</div>
      <div class="kv">
        <span class="muted">占用送检号</span><span class="mono">${o.submission_id}</span>
        <span class="muted">任务号</span><span class="mono">${o.job_id}</span>
        <span class="muted">特征</span><span class="mono">${o.features.scratch_length_mm} mm / ${o.features.brightness_diff}</span>
        <span class="muted">已运行</span><span>${o.started_elapsed_ms} ms（模型耗时约 ${o.configured_duration_ms ?? '?'} ms）</span>
      </div>
      <div class="bar"><div style="width:${pct}%"></div></div></div>`;
  } else {
    $('slotBox').innerHTML = `<div class="slot-free"><b>🟢 执行位空闲</b><div class="muted">下一个粗筛未达标任务将立即上 slot</div></div>`;
  }
  if(s.queue && s.queue.length){
    $('queueBox').innerHTML = `<table><thead><tr><th>送检号</th><th>优先级</th><th>入队已等</th><th>特征</th></tr></thead><tbody>` +
      s.queue.map(q => `<tr><td class="mono">${q.submission_id}</td>
        <td>${badge(q.priority==='coarse_failed'?'粗筛未达标 P0':'提前预判 P1', q.priority==='coarse_failed'?'b-p0':'b-p1')}</td>
        <td>${q.enqueued_elapsed_ms} ms</td>
        <td class="mono">${q.features.scratch_length_mm}/${q.features.brightness_diff}</td></tr>`).join('') +
      `</tbody></table><p class="muted">共 ${s.queue_length} 个排队任务；调度按 (优先级, 入队序号)。</p>`;
  } else { $('queueBox').innerHTML = '<p class="muted">队列为空</p>'; }
}

async function refreshSlot(){ try { renderSlot(await api('/api/fine-slot')); } catch(e){} }
async function refreshStats(){ try {
  const s = await api('/api/stats');
  $('statsBox').innerHTML = `累计 ${s.total_submissions} 件 · 处理中 ${s.status_counts.processing||0} ·
    已判定 ${s.status_counts.decided||0} · 转人工 ${s.status_counts.manual||0}<br/>
    去向：放行 ${s.destination_counts.pass||0} / 剔除 ${s.destination_counts.reject||0} / 人工 ${s.destination_counts.manual||0}
    · 来源：粗筛 ${s.decision_source_counts.coarse||0} / 精检 ${s.decision_source_counts.fine||0} / 超时 ${s.decision_source_counts.timeout||0}`;
} catch(e){} }

refreshSlot(); refreshStats();
setInterval(refreshSlot, 400);
setInterval(refreshStats, 1500);
</script>
</body>
</html>
"""
