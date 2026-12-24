/* Added to every signed-in page: who is signed in, links to the pages this role may open, sign out. */
(() => {
  const C = window.CC; if (!C) return;
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const ROLE = {agent:'Agent', supervisor:'Supervisor', manager:'Manager', compliance:'Compliance officer', admin:'Administrator', office:'Office'};
  window.ccFetch = (url, opt = {}) => fetch(url, {...opt, credentials:'same-origin', headers:{'X-Requested-With':'cc-web', ...(opt.body ? {'Content-Type':'application/json'} : {}), ...(opt.headers || {})}})
    .then(async r => { if (r.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname); throw new Error('signed out'); }
      const j = await r.json().catch(() => ({})); if (!r.ok) throw Object.assign(new Error(j.error || j.message || ('Error ' + r.status)), {status:r.status}); return j; });
  const css = `.ccnav{border-bottom:1px solid var(--line,#e2e6ec);padding:0 10px 14px;margin-bottom:4px;font-size:13px}
.ccnav .who{display:flex;gap:10px;align-items:center;margin-bottom:10px}.ccnav .av{width:34px;height:34px;border-radius:50%;display:grid;place-items:center;background:var(--tint,#e8effd);color:var(--brand,#1d4ed8);font-weight:700;flex:none}
.ccnav .who b{display:block;font-size:14px;color:var(--ink,#111827)}.ccnav .who span{color:var(--mute,#5d6573)}
.ccnav a{display:block;padding:6px 8px;border-radius:6px;color:var(--ink,#111827);text-decoration:none}.ccnav a:hover{background:var(--soft,#f6f8fa)}.ccnav a.on{color:var(--brand,#1d4ed8);font-weight:600;background:var(--tint,#e8effd)}
.ccnav a.out{color:var(--mute,#5d6573)}.ccnav .mycases{margin-top:10px}.ccnav .mycases b{font-size:12px;color:var(--mute)}.ccnav .mc{display:flex;justify-content:space-between;gap:6px;padding:3px 0}.ccnav .od{color:var(--danger,#d92d20)}`;
  const go = () => {
    const st = document.createElement('style'); st.textContent = css; document.head.append(st);
    const box = document.createElement('div'); box.className = 'ccnav';
    const initials = C.user.name.split(' ').map(p => p[0]).slice(0, 2).join('');
    box.innerHTML = `<div class="who"><span class="av">${esc(initials)}</span><span><b>${esc(C.user.name)}</b><span>${esc(ROLE[C.user.role] || C.user.role)}</span></span></div>` +
      (C.links.length > 1 ? C.links.map(l => `<a href="${l.href}" class="${l.href === C.current ? 'on' : ''}">${esc(l.label)}</a>`).join('') : '') +
      `<a href="/account" class="${C.current === '/account' ? 'on' : ''}">My account</a><a href="/logout" class="out">Sign out</a>`;
    const brand = document.querySelector('aside .brandbox');
    if (brand) brand.after(box); else document.body.prepend(box);
    const who = document.getElementById('who'); if (who && !who.value) { who.value = C.user.name + ' (' + (ROLE[C.user.role] || C.user.role) + ')'; who.dispatchEvent(new Event('change')); }
    const an = document.getElementById('agentName'); if (an) an.value = C.user.name;

    if (C.current === '/agent') {
      const t = document.createElement('div'); t.className = 'mycases';
      t.innerHTML = `<details><summary><b>Create a case</b></summary><form id="tcCase"><select name="category" style="width:100%;margin-top:6px"><option>Delayed remittances</option><option>Failed transactions</option><option>Refund requests</option><option>Beneficiary disputes</option><option>Customer complaints</option><option>KYC failures</option><option>Identity mismatches</option><option>Fraud investigations</option><option>AML alerts</option></select>
        <input name="customer_id" placeholder="Customer ID (optional)" style="width:100%;margin-top:6px"><input name="transfer_ref" placeholder="Transfer reference (optional)" style="width:100%;margin-top:6px"><textarea name="description" rows="3" placeholder="What happened" required minlength="5" style="width:100%;margin-top:6px"></textarea><button style="margin-top:6px;width:100%">Create case</button><div class="tcOut"></div></form></details>
        <details style="margin-top:6px"><summary><b>Request refund or hold</b></summary><form id="tcReq"><select name="type" style="width:100%;margin-top:6px"><option value="refund">Refund</option><option value="reversal">Reversal</option><option value="cancel">Cancel</option><option value="hold">Hold (fraud)</option></select>
        <input name="transfer_ref" placeholder="Transfer reference" required style="width:100%;margin-top:6px"><input name="amount_usd" type="number" step="0.01" min="0.01" placeholder="Amount (USD)" required style="width:100%;margin-top:6px"><input name="reason" placeholder="Reason" required minlength="5" style="width:100%;margin-top:6px"><button style="margin-top:6px;width:100%">Send for approval</button><div class="tcOut"></div></form></details>
        <details style="margin-top:6px"><summary><b>Ask the knowledge base</b></summary><form id="tcKb"><textarea name="question" rows="2" placeholder="Question" required minlength="3" style="width:100%;margin-top:6px"></textarea><button style="margin-top:6px;width:100%">Ask</button><div class="tcOut"></div></form></details>`;
      box.insertBefore(t, box.querySelector('.out'));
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
      box.insertBefore(lk, box.querySelector('.out'));
    }
    if (C.current === '/agent') ccFetch('/api/agent/cases').then(cs => {
      const d = document.createElement('div'); d.className = 'mycases';
      d.innerHTML = `<b>My open cases (${cs.length})</b>` + cs.slice(0, 6).map(c => `<div class="mc"><span>${esc(c.id)} · ${esc(c.priority)}</span><span class="${c.overdue ? 'od' : ''}">${c.overdue ? 'overdue' : esc(ccTime.dt(c.due).slice(5, 10))}</span></div>`).join('');
      box.insertBefore(d, box.querySelector('.out'));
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
        try { sessionStorage.setItem('cc.cancelY', String(scrollY)); } catch (e) {}
        location.reload();
      });
      b.insertAdjacentElement('afterend', x);
    });
  };
  const watchCancel = () => { addCancel(); new MutationObserver(() => addCancel()).observe(document.body, {childList: true, subtree: true}); };
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', watchCancel) : watchCancel();
})();
