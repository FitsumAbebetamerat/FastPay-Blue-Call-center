/* Added to every signed-in page: who is signed in, links to the pages this role may open, sign out. */
(() => {
  const C = window.CC; if (!C) return;
  if (C.user && C.user.read_only) {   // 8.8: auditors and management look but don't change anything
    const ro = () => { if (document.getElementById('ccRO')) return; const n = document.createElement('div'); n.id = 'ccRO'; n.setAttribute('role', 'note');
      n.textContent = `View only: as ${C.user.role_label}, you can look at everything on this page but not change it.`;
      n.style.cssText = 'background:#fff7e6;color:#7a4b00;border-bottom:1px solid #f0d59c;padding:8px 16px;font-size:13px;text-align:center';
      document.body.prepend(n); };
    document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', ro) : ro();
  }
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const ROLE = {agent:'Agent', supervisor:'Supervisor', manager:'Manager', compliance:'Compliance officer', admin:'Administrator', office:'Office'};
  window.ccFetch = (url, opt = {}) => fetch(url, {...opt, credentials:'same-origin', headers:{'X-Requested-With':'cc-web', ...(opt.body ? {'Content-Type':'application/json'} : {}), ...(opt.headers || {})}})
    .then(async r => { if (r.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname); throw new Error('signed out'); }
      const j = await r.json().catch(() => ({})); if (!r.ok) { if (opt.method && opt.method !== 'GET') document.dispatchEvent(new CustomEvent('cc-save-failed', {detail: {url, error: j.error || j.message}})); const msg = j.problem && window.ccProblemText ? window.ccProblemText(j.problem) : (j.error || j.message || ('Error ' + r.status)); throw Object.assign(new Error(typeof msg === 'string' ? msg : JSON.stringify(msg)), {status:r.status, problem:j.problem}); }
      if (opt.method && opt.method !== 'GET') document.dispatchEvent(new CustomEvent('cc-saved', {detail: {url}}));
      return j; });
  const css = `.ccnav{border-bottom:1px solid var(--line,#e2e6ec);padding:0 10px 14px;margin-bottom:4px;font-size:13px}
.ccnav .who{display:flex;gap:10px;align-items:center;margin-bottom:10px}.ccnav .av{width:34px;height:34px;border-radius:50%;display:grid;place-items:center;background:var(--tint,#e8effd);color:var(--brand,#1d4ed8);font-weight:700;flex:none}
.ccnav .who b{display:block;font-size:14px;color:var(--ink,#111827)}.ccnav .who span{color:var(--mute,#5d6573)}
.ccnav .mycases{margin-top:10px}.ccnav .mycases b{font-size:12px;color:var(--mute)}.ccnav .mc{display:flex;justify-content:space-between;gap:6px;padding:3px 0}.ccnav .od{color:var(--danger,#d92d20)}`;
  const go = () => {
    const st = document.createElement('style'); st.textContent = css; document.head.append(st);
    const box = document.createElement('div'); box.className = 'ccnav';
    const initials = C.user.name.split(' ').map(p => p[0]).slice(0, 2).join('');
    // 8.5: the pages grouped by what they are for; the sections of the page you are on open under it
    const GROUPS = [['My work', ['/workspace', '/agent', '/inbox', '/customers', '/messages', '/meetings', '/self-service', '/knowledge', '/phone']], ['Supervision and reports', ['/switchboard', '/wallboard', '/supervisor', '/analytics', '/planning', '/quality', '/campaigns', '/calls', '/activity', '/manager']],
      ['Compliance', ['/compliance', '/privacy']], ['Administration', ['/admin', '/staff', '/security', '/pbx', '/extensions', '/ivr', '/ai', '/settings']]];
    const byHref = Object.fromEntries(C.links.map(l => [l.href, l])), used = new Set();
    const grpOf = (GROUPS.find(([, hs]) => hs.includes(C.current)) || [C.current === '/account' ? 'My account' : ''])[0];
    const crumb = document.querySelector('.topbar .crumb'); if (crumb && grpOf && C.current !== '/admin') crumb.textContent = grpOf;   // the same words as the side menu
    const link = l => `<a href="${l.href}" class="${l.href === C.current ? 'on' : ''}" ${l.href === C.current ? 'aria-current="page"' : ''} data-href="${l.href}">${esc(l.label)}</a>`;
    let links = '';
    if (C.links.length > 1) {
      GROUPS.forEach(([g, hrefs]) => { const ls = hrefs.filter(h => byHref[h]); if (!ls.length) return; ls.forEach(h => used.add(h));
        links += `<div class="ccgrp" role="group" aria-label="${esc(g)}"><span>${esc(g)}</span>${ls.map(h => link(byHref[h])).join('')}</div>`; });
      const rest = C.links.filter(l => !used.has(l.href)); if (rest.length) links += `<div class="ccgrp">${rest.map(link).join('')}</div>`;
    }
    box.innerHTML = `<div class="who"><span style="display:flex;gap:10px;align-items:center"><span class="av">${esc(initials)}</span><span><b>${esc(C.user.name)}</b><span>${esc(C.user.role_label || ROLE[C.user.role] || C.user.role)}</span></span></span><button type="button" class="ghost menu" aria-expanded="false">Menu</button></div>` +
      `<div class="links">${links}<div class="ccgrp"><a href="/account" class="${C.current === '/account' ? 'on' : ''}">My account</a><a href="/logout" class="out">Sign out</a></div></div>`;
    if (window.ccUpdates) { const sp = document.createElement('span'); sp.style.cssText = 'display:flex;gap:8px;align-items:center;margin-left:auto'; box.querySelector('.who').append(sp); sp.append(box.querySelector('.menu')); window.ccUpdates.mount(sp); }
    box.querySelector('.menu').addEventListener('click', e => { const o = box.classList.toggle('open'); e.currentTarget.setAttribute('aria-expanded', String(o)); });
    const brand = document.querySelector('aside .brandbox');
    if (brand) brand.after(box); else document.body.prepend(box);
    // the page's own section menu goes under its entry (wide screens); on phones it stays a row of tabs above the page
    const tabs = document.querySelector('aside nav#tabs'), here = box.querySelector(`a[data-href="${C.current}"]`);
    if (tabs && here) {
      const home = document.createComment('tabs'); tabs.before(home);
      const place = () => { if (matchMedia('(min-width: 901px)').matches) { here.after(tabs); tabs.classList.add('ccsub'); } else { home.after(tabs); tabs.classList.remove('ccsub'); const on = tabs.querySelector('.on,[aria-current]'); if (on) tabs.scrollLeft = on.offsetLeft - tabs.clientWidth / 2 + on.clientWidth / 2; } };
      place(); matchMedia('(min-width: 901px)').addEventListener('change', place);
    }
    const addTool = el => { const l = box.querySelector('.links'); l.insertBefore(el, l.lastElementChild); };
    const who = document.getElementById('who'); if (who && !who.value) { who.value = C.user.name + ' (' + (C.user.role_label || ROLE[C.user.role] || C.user.role) + ')'; who.dispatchEvent(new Event('change')); }
    const an = document.getElementById('agentName'); if (an) an.value = C.user.name;

    if (C.current === '/agent') {
      const t = document.createElement('div'); t.className = 'mycases';
      t.innerHTML = `<details><summary><b>Create a case</b></summary><form id="tcCase"><select name="category" style="width:100%;margin-top:6px"><option>Delayed remittances</option><option>Failed transactions</option><option>Refund requests</option><option>Beneficiary disputes</option><option>Customer complaints</option><option>KYC failures</option><option>Identity mismatches</option><option>Fraud investigations</option><option>AML alerts</option></select>
        <input name="customer_id" placeholder="Customer ID (optional)" style="width:100%;margin-top:6px"><input name="transfer_ref" placeholder="Transfer reference (optional)" style="width:100%;margin-top:6px"><textarea name="description" rows="3" placeholder="What happened" required minlength="5" style="width:100%;margin-top:6px"></textarea><button style="margin-top:6px;width:100%">Create case</button><div class="tcOut"></div></form></details>
        <details style="margin-top:6px"><summary><b>Request refund or hold</b></summary><form id="tcReq"><select name="type" style="width:100%;margin-top:6px"><option value="refund">Refund</option><option value="reversal">Reversal</option><option value="cancel">Cancel</option><option value="hold">Hold (fraud)</option></select>
        <input name="transfer_ref" placeholder="Transfer reference" required style="width:100%;margin-top:6px"><input name="amount_usd" type="number" step="0.01" min="0.01" placeholder="Amount (USD)" required style="width:100%;margin-top:6px"><input name="reason" placeholder="Reason" required minlength="5" style="width:100%;margin-top:6px"><button style="margin-top:6px;width:100%">Send for approval</button><div class="tcOut"></div></form></details>
        <details style="margin-top:6px"><summary><b>Ask the knowledge base</b></summary><form id="tcKb"><textarea name="question" rows="2" placeholder="Question" required minlength="3" style="width:100%;margin-top:6px"></textarea><button style="margin-top:6px;width:100%">Ask</button><div class="tcOut"></div></form></details>`;
      addTool(t);
      const out = (f, html) => { f.querySelector('.tcOut').innerHTML = html; };
      t.addEventListener('submit', async e => { e.preventDefault(); const f = e.target, d = Object.fromEntries(new FormData(f));
        try {
          if (f.id === 'tcCase') { Object.keys(d).forEach(k => { if (!d[k]) delete d[k]; }); const r = await ccFetch('/api/cases', {method:'POST', body:JSON.stringify(d)}); out(f, `<p>Created <b>${esc(r.id)}</b> · ${esc(r.priority)} · ${esc(r.department)} · due ${esc(ccTime.dt(r.due))}</p>`); f.reset(); }
          if (f.id === 'tcReq') { const r = await ccFetch('/api/requests', {method:'POST', body:JSON.stringify({...d, amount_usd: +d.amount_usd})}); out(f, `<p><b>${esc(r.id)}</b> sent. ${esc(r.note)}</p>`); f.reset(); }
          if (f.id === 'tcKb') { const r = await ccFetch('/api/kb/ask', {method:'POST', body:JSON.stringify(d)}); out(f, r.not_found ? `<p>${esc(r.message || 'Not covered by an approved document.')}</p>` : `<p style="font-size:11.5px;color:var(--mute)">${esc(r._meta.label)}</p><p>${esc(r.answer)}</p><p style="color:var(--mute)">Source: ${r.sources.map(s => esc(s.doc)).join(', ')}</p>`); }
        } catch (err) { out(f, `<p class="od">${esc(err.message)}</p>`); } });
    }
    if (C.current === '/agent') {
      const lk = document.createElement('form'); lk.className = 'mycases'; lk.setAttribute('aria-label', 'Live transfer lookup');
      lk.innerHTML = `<b>Live transfer lookup (Fastpay Connect)</b><div style="display:flex;gap:6px;margin-top:6px"><input id="lkRef" placeholder="Transfer reference" style="flex:1;min-width:0;min-height:38px;font-size:14px" pattern="[A-Za-z0-9]{1,30}" required><button style="min-height:38px;padding:6px 10px">Check</button></div><div id="lkOut" style="margin-top:6px"></div>`;
      lk.addEventListener('submit', async e => { e.preventDefault(); const out = lk.querySelector('#lkOut'), ref = lk.querySelector('#lkRef').value.trim(); out.textContent = 'Checking…';
        try { const d = await ccFetch('/api/fastpay/v1/transactions/' + encodeURIComponent(ref));
          out.innerHTML = `<div><b>${esc(d.customerFacingStatus.replace('_', ' '))}</b>${d.isFinal ? '' : ' · not final'}</div><div>Say: “${esc(d.approvedMessage)}”</div>` + (d.receiveAmount ? `<div style="color:var(--mute)">${esc(d.receiveAmount.amount)} ${esc(d.receiveAmount.currency)} · ${esc(d.paymentMethod || '')} ${esc(d.beneficiaryAccountMasked || '')}</div>` : '');
        } catch (err) { out.innerHTML = `<span class="od">${esc(err.status === 404 ? 'No transfer with that reference.' : err.message)}</span>`; } });
      addTool(lk);
    }
    if (C.current === '/agent') ccFetch('/api/agent/cases').then(cs => {
      const d = document.createElement('div'); d.className = 'mycases';
      d.innerHTML = `<b>My open cases (${cs.length})</b>` + cs.slice(0, 6).map(c => `<div class="mc"><span>${esc(c.id)} · ${esc(c.priority)}</span><span class="${c.overdue ? 'od' : ''}">${c.overdue ? 'overdue' : esc(ccTime.dt(c.due).slice(5, 10))}</span></div>`).join('');
      addTool(d);
    }).catch(() => {});
  };
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', go) : go();

  // 8.4.8: every Save button on a settings page gets a Cancel beside it. Cancel throws away what was typed since the last
  // save. A page can handle it itself (listen for "cc-cancel" on the document and call preventDefault); otherwise the page
  // reloads its saved settings, keeping the section and the scroll position.
  const CANCEL_PAGES = ['/pbx', '/settings', '/admin', '/staff', '/account', '/phone', '/ivr', '/manager', '/switchboard'];
  try { const y = sessionStorage.getItem('cc.cancelY'); if (y) { sessionStorage.removeItem('cc.cancelY'); addEventListener('load', () => setTimeout(() => scrollTo(0, +y), 300)); } } catch (e) {}
  const addCancel = () => {
    if (!CANCEL_PAGES.includes(C.current)) return;
    document.querySelectorAll('button').forEach(b => {
      if (b.dataset.ccSave || !/^\s*Save\b/.test(b.textContent) || b.closest('[data-nocancel]') || b.classList.contains('cc-cancel')) return;
      b.dataset.ccSave = '1';
      const x = document.createElement('button'); x.type = 'button'; x.className = (b.className.includes('ghost') ? '' : 'ghost ') + 'cc-cancel ' + b.className.replace(/\bghost\b/, '');
      x.textContent = 'Cancel'; x.title = 'Discard changes since the last save';
      x.style.marginLeft = '8px';
      x.addEventListener('click', () => {
        const ev = new CustomEvent('cc-cancel', {cancelable: true, detail: {save: b}});
        if (!document.dispatchEvent(ev)) return;                 // the page restored its own copy
        dirtyBoxes.clear();
        try { sessionStorage.setItem('cc.cancelY', String(scrollY)); } catch (e) {}
        location.reload();
      });
      b.insertAdjacentElement('afterend', x);
    });
  };
  // 8.5: every settings card says when it has unsaved changes, confirms "Saved", and the browser warns before leaving
  const dirtyBoxes = new Set(); let saving = null;
  const boxOf = el => { if (!el || el.closest('[data-int],.ccph,.ccnav,[data-nocancel],[role=search]') || el.type === 'search') return null;
    let n = el.parentElement; while (n && n !== document.body) { if (n.querySelector(':scope [data-cc-save]')) return n; if (n.matches('form,section,.card')) break; n = n.parentElement; }
    return n && n !== document.body && n.querySelector('[data-cc-save]') ? n : null; };
  const mark = (box, text, cls) => { const sv = box.querySelector('[data-cc-save]'); if (!sv) return; let m = box.querySelector(':scope .cc-state');
    if (!m) { m = document.createElement('span'); m.className = 'cc-state'; m.setAttribute('role', 'status'); sv.parentElement.append(m); }
    m.textContent = text; m.className = 'cc-state ' + (cls || ''); };
  const onEdit = e => { if (!e.isTrusted || !CANCEL_PAGES.includes(C.current)) return; const t = e.target; if (!t.matches || !t.matches('input,select,textarea')) return;
    const box = boxOf(t); if (!box) return; dirtyBoxes.add(box); mark(box, 'Unsaved changes', 'dirty'); };
  document.addEventListener('input', onEdit, true); document.addEventListener('change', onEdit, true);
  document.addEventListener('click', e => { const b = e.target.closest && e.target.closest('[data-cc-save]'); if (!b) return; const box = boxOf(b) || b.closest('form,section,.card'); if (box) { saving = box; setTimeout(() => { if (saving === box) saving = null; }, 8000); } }, true);
  document.addEventListener('submit', e => { const b = e.target.querySelector('[data-cc-save]'); if (b) { saving = boxOf(b) || e.target; setTimeout(() => { saving = null; }, 8000); } }, true);
  document.addEventListener('cc-saved', () => { const box = saving; if (!box) return; saving = null; dirtyBoxes.delete(box); if (box.isConnected) { mark(box, 'Saved', 'ok'); setTimeout(() => { const m = box.querySelector('.cc-state.ok'); if (m) m.textContent = ''; }, 4000); } });
  document.addEventListener('cc-save-failed', e => { const box = saving; if (!box) return; saving = null; if (box.isConnected) mark(box, 'Not saved: ' + (e.detail.error || 'try again'), 'bad'); });
  document.addEventListener('cc-cancel', e => { const box = boxOf(e.detail.save) || e.detail.save.closest('form,section,.card'); if (box) { dirtyBoxes.delete(box); const m = box.querySelector('.cc-state'); if (m) m.textContent = ''; } });
  addEventListener('beforeunload', e => { if ([...dirtyBoxes].some(b => b.isConnected)) { e.preventDefault(); e.returnValue = ''; } });
  const watchCancel = () => { addCancel(); new MutationObserver(() => addCancel()).observe(document.body, {childList: true, subtree: true}); };
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', watchCancel) : watchCancel();
})();

/* 9.0: unread staff messages and incoming video calls, on every page */
(() => {
  const C = window.CC; if (!C || !C.user || !window.ccFetch) return;
  const badge = n => { const a = document.querySelector('.ccnav a[href="/messages"]'); if (!a) return;
    let b = a.querySelector('.ccunread'); if (!n) { if (b) b.remove(); return; }
    if (!b) { b = document.createElement('span'); b.className = 'ccunread'; b.style.cssText = 'margin-left:6px;background:#b42318;color:#fff;border-radius:999px;padding:0 7px;font-size:11px;font-weight:700'; a.append(b); }
    b.textContent = n > 99 ? '99+' : n; };
  let shown = {};
  const ring = calls => { (calls || []).forEach(c => { if (shown[c.id]) return; shown[c.id] = 1;
    const d = document.createElement('div'); d.setAttribute('role', 'alert');
    d.style.cssText = 'position:fixed;right:18px;bottom:18px;z-index:9999;background:var(--panel,#fff);color:var(--ink,#111);border:1px solid var(--line,#ddd);border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.2);padding:14px 16px;max-width:340px;font-size:14px';
    d.innerHTML = '<b></b><div style="margin:6px 0 10px;color:var(--mute,#666)">is calling you on video</div><a class="btn" style="margin-right:8px">Join</a><button class="ghost">Not now</button>';
    d.querySelector('b').textContent = c.from; d.querySelector('a').href = '/meet/' + encodeURIComponent(c.id);
    d.querySelector('button').onclick = () => { d.remove(); ccFetch('/api/meetings/' + encodeURIComponent(c.id) + '/decline', {method: 'POST'}).catch(() => {}); };
    document.body.append(d); setTimeout(() => d.remove(), 45000); }); };
  const tick = () => { if (document.hidden) return;
    ccFetch('/api/messages/unread').then(r => badge(r.unread)).catch(() => {});
    ccFetch('/api/meetings/ringing').then(r => ring(r.calls)).catch(() => {}); };
  setTimeout(tick, 1500); setInterval(tick, 15000);
})();
