/* Live monitor on the supervisor page (supervisors and managers): calls in progress, callers waiting, every agent's state,
   today's service level, and Listen / Coach / Join through the supervisor's own browser phone (window.ccPhone). */
(() => {
  const C = window.CC; if (!C || !window.ccFetch) return;
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const mmss = s => s == null ? '–' : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
  const STATE = {ivr: 'In IVR', waiting: 'Waiting', ai: 'With AI agent', talking: 'Talking', dialing: 'Outbound', parked: 'Parked'};
  const STATUS = {available: 'Available', on_call: 'On call', wrap_up: 'After-call work', break: 'On break', offline: 'Offline'};
  const css = `
#live .lgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:6px 0 14px}
#live .lnum{background:var(--soft);border:1px solid var(--line);border-radius:10px;padding:10px 12px}#live .lnum span{display:block;color:var(--mute);font-size:12.5px}#live .lnum b{font-size:22px;font-variant-numeric:tabular-nums}
#live .lnum.alert b{color:var(--danger)}#live table{width:100%;border-collapse:collapse;font-size:13.5px}#live th{text-align:left;color:var(--mute);font-weight:600;font-size:12.5px;padding:6px 8px;border-bottom:1px solid var(--line)}
#live td{padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:middle}#live td.n{font-variant-numeric:tabular-nums}#live .acts{display:flex;gap:4px;flex-wrap:wrap}
#live .acts button{font-size:12.5px;padding:4px 9px;min-height:30px}#live .pill{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid var(--line)}
#live .st-talking,#live .st-on_call{color:#067647;border-color:#75e0a7}#live .st-waiting{color:#b54708;border-color:#fec84b}#live .st-ai{color:#5925dc;border-color:#bdb4fe}#live .st-break,#live .st-offline{color:var(--mute)}
#live .st-available{color:var(--brand);border-color:color-mix(in srgb,var(--brand) 40%,transparent)}#live .prio{color:var(--danger);font-weight:700}#live h3{font-size:14px;margin:14px 0 6px}
#live .phoneoff{color:var(--danger);font-size:12px}#live .lmsg{min-height:20px;font-size:13px;margin-top:6px}`;
  let me = null, busy = false;

  const section = () => {
    let s = document.getElementById('live'); if (s) return s;
    s = document.createElement('section'); s.className = 'card'; s.id = 'live';
    s.innerHTML = `<h2>Live now <span class="tag" id="liveAt">connecting…</span></h2><p class="mute">Calls on FastPay Blue right now. Listen: only you hear the call. Coach: only the agent hears you. Join: everyone hears you. Every use is recorded in the audit log.</p><div id="liveBody"><p class="mute">Loading…</p></div><div class="lmsg" id="liveMsg" role="status"></div>`;
    const content = document.querySelector('.content'); content.insertBefore(s, content.firstChild);
    const nav = document.getElementById('tabs'); if (nav) { const a = document.createElement('a'); a.href = '#live'; a.textContent = 'Live now'; nav.prepend(a); }
    return s;
  };
  const msg = (t, ok) => { const m = document.getElementById('liveMsg'); if (m) { m.textContent = t; m.style.color = ok ? 'var(--mute)' : 'var(--danger)'; } };

  const render = d => {
    const t = d.today, c = d.counts, online = d.phones_online ? new Set(d.phones_online) : null;
    const nums = [['Talking', c.talking], ['Waiting', c.waiting, c.waiting > 0], ['Longest wait', mmss(d.queues[0] ? d.queues[0].longest_seconds : 0), d.queues[0] && d.queues[0].longest_seconds > (t.service_level_seconds || 30)],
      ['With AI / in IVR', `${c.with_ai} / ${c.in_ivr}`], ['Agents available', c.available, c.available === 0 && c.waiting > 0], ['Calls today', t.inbound],
      [`Answered within ${t.service_level_seconds}s`, t.service_level_pct == null ? '–' : t.service_level_pct + '%'], ['Abandoned today', t.abandoned, t.abandoned > 0], ['Average wait', mmss(t.avg_wait_seconds)]];
    const canListen = me && me.registered;
    const calls = d.calls.length ? `<table><thead><tr><th>State</th><th>Caller</th><th>Reason · language</th><th>Agent</th><th class="n">Time</th><th></th></tr></thead><tbody>${d.calls.map(r => `<tr>
      <td><span class="pill st-${r.state}">${STATE[r.state] || esc(r.state)}</span>${r.priority >= 10 ? ' <span class="prio" title="Fraud priority">!</span>' : ''}</td>
      <td>${r.customer ? esc(r.customer.name) + ` <small class="mute">${esc(r.customer.id)}</small>` : esc(r.caller || 'Unknown')}${r.direction === 'outbound' ? ' <small class="mute">outbound</small>' : ''}</td>
      <td>${esc(r.intent || '–')}<br><small class="mute">${esc(r.language || '')}${r.queue ? ' · ' + esc(r.queue) : ''}</small></td>
      <td>${r.agent ? esc(r.agent.name || 'ext ' + r.agent.ext) : '<span class="mute">–</span>'}</td>
      <td class="n">${mmss(r.state === 'waiting' ? r.waiting_seconds : r.state === 'talking' ? r.talk_seconds : r.seconds)}</td>
      <td>${(r.state === 'talking' || r.state === 'dialing') && r.agent ? `<div class="acts">${['listen', 'coach', 'join'].map(m => `<button class="ghost" data-mon="${m}" data-ext="${esc(r.agent.ext)}" data-name="${esc(r.agent.name || '')}" ${canListen ? '' : 'disabled title="Your browser phone must be ready"'}>${m[0].toUpperCase() + m.slice(1)}</button>`).join('')}</div>` : ''}</td></tr>`).join('')}</tbody></table>`
      : '<p class="mute">No calls right now.</p>';
    const queues = d.queues.length ? `<h3>Waiting by queue</h3><table><thead><tr><th>Queue</th><th class="n">Waiting</th><th class="n">Longest</th></tr></thead><tbody>${d.queues.map(q => `<tr><td>${esc(q.queue)}</td><td class="n">${q.waiting}</td><td class="n">${mmss(q.longest_seconds)}</td></tr>`).join('')}</tbody></table>` : '';
    const staff = `<h3>Staff phones</h3><table><thead><tr><th>Name</th><th>Ext.</th><th>Status</th><th>Languages</th><th class="n">On call</th><th></th></tr></thead><tbody>${d.staff.filter(s => s.role !== 'manager' || s.on_call).map(s => `<tr>
      <td>${esc(s.name)}${online && s.phone !== 'none' && !online.has(s.ext) ? ' <span class="phoneoff">phone not signed in</span>' : ''}</td><td>${esc(s.ext)}</td>
      <td><span class="pill st-${s.on_call ? 'on_call' : s.status}">${STATUS[s.on_call ? 'on_call' : s.status] || esc(s.status)}</span></td><td><small>${esc(s.languages)}</small></td><td class="n">${s.on_call ? mmss(s.talk_seconds) : ''}</td>
      <td>${s.role === 'agent' ? `<div class="acts">${s.status === 'break' ? `<button class="ghost" data-q="resume" data-id="${s.id}">Back to calls</button>` : `<button class="ghost" data-q="pause" data-id="${s.id}">Pause calls</button>`}</div>` : ''}</td></tr>`).join('')}</tbody></table>`;
    document.getElementById('liveBody').innerHTML = `<div class="lgrid">${nums.map(([l, v, a]) => `<div class="lnum ${a ? 'alert' : ''}"><span>${esc(l)}</span><b>${esc(v)}</b></div>`).join('')}</div>`
      + (d.connected ? '' : '<p class="mute">FastPay Blue isn\'t connected yet: this board fills in once calls flow through it.</p>') + calls + queues + staff;
    document.getElementById('liveAt').textContent = 'updated ' + new Date().toLocaleTimeString();
  };

  const load = () => { if (busy) return; busy = true;
    ccFetch('/api/live', {headers: {'X-CC-Background': '1'}}).then(render).catch(e => msg(e.message)).finally(() => { busy = false; }); };

  document.addEventListener('click', e => {
    const m = e.target.closest('#live button[data-mon]'), q = e.target.closest('#live button[data-q]');
    if (m) {
      if (!window.ccPhone || !window.ccPhone.state().registered) return msg('Your browser phone isn\'t ready: check the phone at the bottom right.');
      ccFetch('/api/live/monitor', {method: 'POST', body: JSON.stringify({ext: m.dataset.ext, mode: m.dataset.mon})})
        .then(r => window.ccPhone.call(r.dial, `${{listen: 'Listening to', coach: 'Coaching', join: 'In the call with'}[m.dataset.mon]} ${m.dataset.name} (${m.dataset.ext})`)).then(() => msg(`${m.dataset.mon[0].toUpperCase() + m.dataset.mon.slice(1)}ing to extension ${m.dataset.ext}. Hang up on your phone to stop.`, true))
        .catch(err => msg(err.message));
    }
    if (q) ccFetch(`/api/live/agents/${q.dataset.id}/${q.dataset.q}`, {method: 'POST'}).then(r => { msg(q.dataset.q === 'pause' ? 'Paused: no queue calls ring this agent.' : 'Back to calls.', true); load(); }).catch(err => msg(err.message));
  });
  window.addEventListener('ccphone', e => { me = e.detail; });

  const go = () => { const st = document.createElement('style'); st.textContent = css; document.head.append(st); section(); load(); setInterval(() => { if (!document.hidden) load(); }, 3000); };
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', go) : go();
})();
