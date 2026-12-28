/* Fast Blue CC 8.6.1: problems explained, and Updates.
   1. Any API answer carrying an explained problem (app/problems.py) opens a problem card: what happened, which system,
      likely causes, what to do step by step, who acts, and a reference — on every page, whatever helper the page uses.
   2. Updates (side menu): what changed for you — connected systems, customers you're helping, changes others made. */
(() => {
  if (window.ccUpdates) return;
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const css = `
.ccpb{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);z-index:2147483000;width:min(560px,calc(100vw - 24px));background:var(--panel,#fff);color:var(--ink,#111827);
  border:1px solid var(--line,#e2e6ec);border-radius:14px;box-shadow:0 18px 50px -12px rgba(15,23,42,.35);font-size:14px;line-height:1.45;overflow:hidden}
.ccpb .hd{display:flex;gap:12px;align-items:flex-start;padding:14px 16px 10px}
.ccpb .sev{flex:none;width:30px;height:30px;border-radius:50%;display:grid;place-items:center;font-weight:800;font-size:15px;background:var(--warn-bg);color:var(--warn-ink)}
.ccpb[data-sev=critical] .sev{background:var(--bad-bg);color:var(--bad-ink)}.ccpb[data-sev=info] .sev{background:var(--tint,#e8effd);color:var(--brand,#1d4ed8)}
.ccpb h3{margin:0;font-size:15.5px;line-height:1.3}.ccpb .sys{font-size:12.5px;color:var(--mute,#5d6573);margin-top:2px}
.ccpb .x{margin-left:auto;background:none;border:0;font-size:20px;line-height:1;color:var(--mute);cursor:pointer;padding:2px 6px;min-height:0}
.ccpb .bd{padding:0 16px 14px 58px}.ccpb .bd p{margin:0 0 8px}
.ccpb h4{margin:10px 0 4px;font-size:12.5px;color:var(--mute);font-weight:600}
.ccpb ol,.ccpb ul{margin:0;padding-left:18px}.ccpb li{margin:2px 0}
.ccpb .ft{display:flex;flex-wrap:wrap;gap:6px 16px;align-items:center;font-size:12.5px;color:var(--mute);border-top:1px solid var(--line);padding:9px 16px 10px 58px;background:color-mix(in srgb,var(--line,#e2e6ec) 25%,transparent)}
.ccpb .ft b{color:var(--ink)}.ccpb .ft button{margin-left:auto;font-size:12.5px;min-height:30px;padding:4px 10px}
.ccpb details{margin-top:8px;font-size:12.5px;color:var(--mute)}.ccpb details code{display:block;white-space:pre-wrap;word-break:break-word;margin-top:4px;font-size:12px}
.ccupd{position:relative;display:inline-grid;place-items:center;width:36px;height:36px;border-radius:10px;border:1px solid var(--line,#e2e6ec);background:var(--panel,#fff);cursor:pointer;color:var(--ink);padding:0;min-height:0;flex:none}
.ccupd svg{width:18px;height:18px}.ccnav .ccupd .n,.ccupd .n{position:absolute;top:-6px;right:-7px;min-width:18px;height:18px;padding:0 5px;border-radius:9px;background:var(--danger,#d92d20);color:#fff;font-size:11px;font-weight:700;display:grid;place-items:center;box-sizing:border-box}
.ccupd .n[hidden]{display:none}
dialog.ccud{position:fixed;inset:0 0 0 auto;margin:0;max-width:100vw;height:100dvh;max-height:100dvh;flex-direction:column;width:min(460px,100vw);border:0;border-left:1px solid var(--line);padding:0;background:var(--panel,#fff);color:var(--ink);box-shadow:-20px 0 50px -20px rgba(15,23,42,.35)}
dialog.ccud[open]{display:flex}dialog.ccud::backdrop{background:rgba(15,23,42,.25)}
.ccud .top{display:flex;align-items:center;gap:10px;padding:16px 18px 8px}.ccud .top h2{margin:0;font-size:18px}.ccud .top .x{margin-left:auto}
.ccud .tabs{display:flex;gap:4px;padding:0 14px 10px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.ccud .tabs button{border:0;background:none;padding:6px 10px;border-radius:8px;font-size:13px;color:var(--mute);min-height:0;cursor:pointer}
.ccud .tabs button[aria-pressed=true]{background:var(--tint,#e8effd);color:var(--brand,#1d4ed8);font-weight:600}
.ccud .list{overflow:auto;flex:1;min-height:0;padding:6px 0}
.ccud .it{display:grid;grid-template-columns:10px 1fr;gap:10px;padding:12px 18px;border-bottom:1px solid var(--line)}
.ccud .it.unread{background:color-mix(in srgb,var(--brand,#1d4ed8) 5%,transparent)}
.ccud .it>.dot{display:block;width:9px;height:9px;min-width:0;padding:0;aspect-ratio:1;align-self:start;justify-self:start;border-radius:50%;margin-top:6px;background:var(--brand,#1d4ed8)}
.ccud .it[data-sev=warning]>.dot{background:var(--warn-ink)}.ccud .it[data-sev=critical]>.dot{background:var(--bad-ink)}.ccud .it[data-sev=good]>.dot{background:var(--ok-ink)}
.ccud .it b{display:block;font-size:14px;line-height:1.35}.ccud .it p{margin:3px 0 0;font-size:13.5px;color:var(--ink)}
.ccud .meta{font-size:12px;color:var(--mute);margin-top:5px;display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.ccud .meta a{font-weight:600}.ccud .todo{margin:6px 0 0;padding-left:18px;font-size:13px}.ccud .todo li{margin:1px 0}
.ccud .ba{display:flex;gap:8px;align-items:center;font-size:12.5px;margin-top:6px}.ccud .ba s{color:var(--mute)}
.ccud .empty{padding:40px 24px;text-align:center;color:var(--mute)}
.ccud .bot{display:flex;justify-content:space-between;align-items:center;padding:10px 18px;border-top:1px solid var(--line);font-size:12.5px;color:var(--mute)}
.cctoast2{position:fixed;right:18px;top:18px;z-index:2147483001;width:min(380px,calc(100vw - 24px));background:var(--panel,#fff);border:1px solid var(--line);border-radius:12px;box-shadow:0 14px 40px -12px rgba(15,23,42,.35);padding:12px 14px;font-size:13.5px;cursor:pointer}
.cctoast2 b{display:block;margin-bottom:2px}.cctoast2[data-sev=warning]{border-color:var(--warn-ink)}.cctoast2[data-sev=critical]{border-color:var(--bad-ink)}
@media (prefers-reduced-motion:no-preference){.ccpb,.cctoast2{animation:ccup .18s ease-out}@keyframes ccup{from{opacity:0;translate:0 8px}}}`;
  let styled = false;
  const style = () => { if (styled) return; styled = true; const s = document.createElement('style'); s.textContent = css; document.head.append(s); };

  // ------------------------------------------------------------ the problem card
  let shown = '';
  window.ccProblem = (p) => {
    if (p && p.problem) p = p.problem;
    if (!p || !p.title) return;
    const sig = p.code + '|' + (p.ref || p.what); if (sig === shown && document.querySelector('.ccpb')) return; shown = sig;
    style(); document.querySelector('.ccpb')?.remove();
    const el = document.createElement('section'); el.className = 'ccpb'; el.dataset.sev = p.severity || 'warning'; el.setAttribute('role', 'alert');
    const li = a => (a || []).map(x => `<li>${esc(x)}</li>`).join('');
    el.innerHTML = `<div class="hd"><span class="sev" aria-hidden="true">!</span><div><h3>${esc(p.title)}</h3><div class="sys">${esc(p.system_name || '')}</div></div><button type="button" class="x" aria-label="Close">×</button></div>
      <div class="bd"><p>${esc(p.what)}</p>${p.fixes?.length ? `<h4>What to do</h4><ol>${li(p.fixes)}</ol>` : ''}${p.causes?.length ? `<h4>Likely causes</h4><ul>${li(p.causes)}</ul>` : ''}
      ${p.detail ? `<details><summary>Technical details (for IT)</summary><code>${esc(p.detail)}</code></details>` : ''}</div>
      <div class="ft">${p.who ? `<span>Who fixes it: <b>${esc(p.who)}</b></span>` : ''}${p.ref ? `<span>Reference: <b>${esc(p.ref)}</b></span>` : ''}${p.fastpay_request ? `<span>FastPay request: <b>${esc(p.fastpay_request)}</b></span>` : ''}
      ${p.ref && navigator.clipboard ? '<button type="button" class="ghost cp">Copy reference</button>' : ''}</div>`;
    el.querySelector('.x').onclick = () => el.remove();
    el.querySelector('.cp')?.addEventListener('click', e => { navigator.clipboard.writeText(`${p.title} (ref ${p.ref}, ${new Date().toLocaleString()})`); e.target.textContent = 'Copied'; });
    document.addEventListener('keydown', function k(e) { if (e.key === 'Escape') { el.remove(); document.removeEventListener('keydown', k); } });
    document.body.append(el);
    if (p.severity === 'info') setTimeout(() => el.remove(), 20000);
  };
  // the short line a page shows where it shows errors
  window.ccProblemText = p => !p ? '' : /^HTTP-/.test(p.code) ? p.what : `${p.title}. ${p.what}${p.fixes?.[0] ? ' What to do: ' + p.fixes[0] : ''}${p.ref ? ` (ref ${p.ref})` : ''}`;

  // every call to the platform's API: an explained problem opens the card (pages keep their own short message too)
  const _fetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const r = await _fetch(input, init);
    try {
      const url = typeof input === 'string' ? input : input?.url || '';
      if (!r.ok && /^\/api\/|\/api\//.test(url) && (r.headers.get('content-type') || '').includes('json') && !(init?.headers?.['X-CC-Background']))
        r.clone().json().then(j => { if (j?.problem && !/^HTTP-/.test(j.problem.code) && j.problem.code !== 'FPC-NOT-FOUND') window.ccProblem(j.problem); }).catch(() => {});
    } catch (e) { /* never get in the way of the page */ }
    return r;
  };

  // ------------------------------------------------------------ Updates
  const BELL = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>';
  const TABS = [['all', 'All'], ['customer', 'Customers'], ['system', 'Systems'], ['change', 'Changes'], ['alert', 'Alerts']];
  const CAT = {customer: 'Customer', system: 'Connected system', change: 'Change', alert: 'Alert'};
  let data = {items: [], unread: 0}, tab = 'all', btn = null, dlg = null, seen = new Set(), first = true;
  const ago = iso => { const s = (Date.now() - new Date(iso)) / 1000; if (s < 60) return 'just now'; if (s < 3600) return Math.round(s / 60) + ' min ago'; if (s < 86400) return Math.round(s / 3600) + ' h ago';
    return new Date(iso).toLocaleDateString(undefined, {day: 'numeric', month: 'short'}); };
  const item = u => {
    const d = u.details || {};
    const ba = d.before !== undefined || d.after !== undefined ? `<div class="ba"><s>${esc(d.before ?? '—')}</s><span aria-hidden="true">›</span><b>${esc(d.after ?? '—')}</b></div>` : '';
    return `<article class="it ${u.read ? '' : 'unread'}" data-sev="${esc(u.severity)}"><span class="dot" aria-hidden="true"></span><div><b>${esc(u.title)}</b>${u.body ? `<p>${esc(u.body)}</p>` : ''}${ba}
      ${d.fixes?.length ? `<ol class="todo">${d.fixes.map(f => `<li>${esc(f)}</li>`).join('')}</ol>` : ''}
      <div class="meta"><span>${esc(CAT[u.category] || 'Update')}${u.personal ? ' · for you' : ''}</span><span>${esc(ago(u.at))}</span>${d.ref ? `<span>Ref ${esc(d.ref)}</span>` : ''}${u.link ? `<a href="${esc(u.link)}">Open</a>` : ''}</div></div></article>`;
  };
  const draw = () => {
    if (btn) { const n = btn.querySelector('.n'); n.hidden = !data.unread; n.textContent = data.unread > 99 ? '99+' : data.unread; btn.setAttribute('aria-label', `Updates, ${data.unread} unread`); }
    if (!dlg?.open) return;
    const rows = data.items.filter(u => tab === 'all' || u.category === tab);
    dlg.querySelector('.list').innerHTML = rows.length ? rows.map(item).join('') : `<div class="empty">${tab === 'all' ? 'Nothing new in the last 7 days.' : 'Nothing here in the last 7 days.'}</div>`;
    dlg.querySelectorAll('.tabs button').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.t === tab)));
  };
  const toast = u => {
    style(); document.querySelector('.cctoast2')?.remove();
    const t = document.createElement('div'); t.className = 'cctoast2'; t.dataset.sev = u.severity; t.setAttribute('role', 'status');
    t.innerHTML = `<b>${esc(u.title)}</b>${esc(u.body || '').slice(0, 220)}`; t.onclick = () => { t.remove(); open(); };
    document.body.append(t); setTimeout(() => t.remove(), 12000);
  };
  const load = async () => {
    if (document.hidden && !first) return;
    try {
      const r = await _fetch('/api/updates', {credentials: 'same-origin', headers: {'X-Requested-With': 'cc-web'}}); if (!r.ok) return;
      data = await r.json();
      const fresh = data.items.filter(u => !u.read && !seen.has(u.id));
      data.items.forEach(u => seen.add(u.id));
      if (!first) { const imp = fresh.find(u => u.personal || u.severity === 'critical' || u.severity === 'warning'); if (imp) toast(imp); }
      first = false; draw();
    } catch (e) { /* offline: try again later */ }
  };
  const open = () => {
    style();
    if (!dlg) {
      dlg = document.createElement('dialog'); dlg.className = 'ccud'; dlg.setAttribute('aria-label', 'Updates');
      dlg.innerHTML = `<div class="top"><h2>Updates</h2><button type="button" class="ghost x">Close</button></div>
        <div class="tabs" role="toolbar" aria-label="Show">${TABS.map(([k, l]) => `<button type="button" data-t="${k}">${l}</button>`).join('')}</div><div class="list"></div>
        <div class="bot"><span>Last 7 days</span><button type="button" class="ghost rd">Mark all as read</button></div>`;
      dlg.querySelector('.x').onclick = () => dlg.close();
      dlg.addEventListener('click', e => { if (e.target === dlg) dlg.close(); const b = e.target.closest('[data-t]'); if (b) { tab = b.dataset.t; draw(); } });
      dlg.querySelector('.rd').onclick = async () => { await _fetch('/api/updates/read', {method: 'POST', credentials: 'same-origin', headers: {'X-Requested-With': 'cc-web', 'Content-Type': 'application/json'}, body: '{}'});
        data.items.forEach(u => u.read = true); data.unread = 0; draw(); };
      document.body.append(dlg);
    }
    dlg.showModal(); draw();
    const ids = data.items.filter(u => !u.read).map(u => u.id);      // opening counts as reading what's on screen; the dots stay until next time
    if (ids.length) _fetch('/api/updates/read', {method: 'POST', credentials: 'same-origin', headers: {'X-Requested-With': 'cc-web', 'Content-Type': 'application/json'}, body: JSON.stringify({ids})})
      .then(() => { data.unread = 0; if (btn) { btn.querySelector('.n').hidden = true; } });
  };
  window.ccUpdates = {
    mount(where) {
      style(); btn = document.createElement('button'); btn.type = 'button'; btn.className = 'ccupd'; btn.title = 'Updates';
      btn.innerHTML = BELL + '<span class="n" hidden></span>'; btn.onclick = open; where.append(btn);
      load(); setInterval(load, 30000); document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
    },
    open, reload: load,
  };
})();
