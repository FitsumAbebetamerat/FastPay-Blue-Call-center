/* Fast Blue CC phone in the page: SIP over WebSocket (JsSIP) to Asterisk, voice in the browser (WebRTC, encrypted).
   Added to the agent, supervisor, manager and compliance pages for staff who have a browser phone.
   Other scripts use window.ccPhone: call(target), state(), and the 'ccphone' event on window. */
(() => {
  const C = window.CC; if (!C || !window.ccFetch) return;
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const mmss = s => `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
  const store = { get: k => { try { return localStorage.getItem('ccphone.' + k); } catch (e) { return null; } },
                  set: (k, v) => { try { localStorage.setItem('ccphone.' + k, v); } catch (e) {} } };
  const css = `
:host{all:initial;color-scheme:inherit}.ccph{position:fixed;right:18px;bottom:18px;z-index:2147483000;width:340px;max-width:calc(100vw - 24px);box-sizing:border-box;font:14px/1.45 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink,#111827)}
.ccph .bar{display:flex;align-items:center;gap:10px;background:var(--panel,#fff);border:1px solid var(--line,#e2e6ec);border-radius:12px;padding:9px 12px;box-shadow:0 6px 24px rgba(0,0,0,.12);cursor:pointer;user-select:none}
.ccph .dot{width:10px;height:10px;border-radius:50%;background:#9aa2ad;flex:none}.ccph .dot.ok{background:#12b76a}.ccph .dot.warn{background:#f79009}.ccph .dot.bad{background:#d92d20}.ccph .dot.live{background:#12b76a;animation:ccpulse 1.2s infinite}
@keyframes ccpulse{0%{box-shadow:0 0 0 0 rgba(18,183,106,.6)}100%{box-shadow:0 0 0 10px rgba(18,183,106,0)}}
.ccph .bar b{font-size:14px}.ccph .bar span{color:var(--mute,#5d6573);font-size:12.5px}.ccph .bar .grow{flex:1;min-width:0}.ccph .bar .t{font-variant-numeric:tabular-nums;font-weight:600}
.ccph .pane{margin-bottom:8px;background:var(--panel,#fff);border:1px solid var(--line,#e2e6ec);border-radius:12px;padding:14px;box-shadow:0 6px 24px rgba(0,0,0,.12)}
.ccph .ring{border-color:#12b76a;box-shadow:0 0 0 3px rgba(18,183,106,.25),0 6px 24px rgba(0,0,0,.15)}
.ccph h3{margin:0 0 4px;font-size:15px}.ccph .meta{color:var(--mute,#5d6573);font-size:12.5px}.ccph .facts{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;margin:8px 0;font-size:13px}.ccph .facts dt{color:var(--mute,#5d6573)}.ccph .facts dd{margin:0}
.ccph .row{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}.ccph button{font:inherit;font-size:13px;border:1px solid var(--line,#e2e6ec);background:var(--soft,#f6f8fa);color:var(--ink,#111827);border-radius:8px;padding:7px 11px;cursor:pointer;min-height:36px}
.ccph button:hover{border-color:var(--brand,#1d4ed8)}.ccph button.go{background:#12b76a;border-color:#12b76a;color:#fff;font-weight:600}.ccph button.stop{background:#d92d20;border-color:#d92d20;color:#fff;font-weight:600}.ccph button.on{background:var(--tint,#e8effd);border-color:var(--brand,#1d4ed8);color:var(--brand,#1d4ed8)}
.ccph .keys{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:10px}.ccph .keys button{font-size:17px;font-weight:600;min-height:40px}
.ccph input,.ccph select{font:inherit;font-size:14px;width:100%;box-sizing:border-box;min-height:38px;border:1px solid var(--line,#e2e6ec);border-radius:8px;padding:6px 9px;background:var(--panel,#fff);color:var(--ink,#111827)}
.ccph label{display:block;font-size:12.5px;color:var(--mute,#5d6573);margin-top:8px}.ccph .note{font-size:12.5px;color:var(--mute,#5d6573);margin-top:8px}.ccph .err{color:var(--danger,#d92d20)}
.ccph .tag{display:inline-block;font-size:11.5px;font-weight:600;padding:1px 7px;border-radius:999px;background:var(--soft,#f6f8fa);border:1px solid var(--line,#e2e6ec)}.ccph .tag.red{color:light-dark(#d92d20,#f97066);border-color:light-dark(#fda29b,#912018)}.ccph .tag.green{color:light-dark(#067647,#47cd89);border-color:light-dark(#75e0a7,#067647)}
@media (max-width:700px){.ccph{right:8px;bottom:8px}}`;

  let cfg = null, ua = null, sess = null, regState = 'off', callInfo = null, popData = null, started = 0, timer = null, open = false, muted = false, held = false,
      ringTone = null, error = '', view = 'main', transferTo = '';
  const audio = new Audio(); audio.autoplay = true;
  // The phone lives in its own shadow DOM: page styles can't reach it and its styles can't leak into the page.
  const host = document.createElement('div'); host.id = 'ccphone';
  const shadow = host.attachShadow({mode: 'open'});
  const root = document.createElement('div'); root.className = 'ccph'; root.setAttribute('aria-live', 'polite');

  const emit = () => window.dispatchEvent(new CustomEvent('ccphone', {detail: api.state()}));
  const api = window.ccPhone = {
    state: () => ({mode: cfg && cfg.mode, registered: regState === 'ok', inCall: !!sess, call: callInfo, extension: cfg && cfg.extension}),
    call: (target, label) => dial(target, label),
    // Voice check for the current call: packets both ways, loss and delay (also used to warn the agent about one-way audio)
    stats: async () => {
      const c = sess && sess.connection; if (!c) return null;
      const out = {sent: 0, received: 0, lost: 0, jitter_ms: null, rtt_ms: null, ice: c.iceConnectionState};
      (await c.getStats()).forEach(r => {
        if (r.type === 'outbound-rtp' && r.kind === 'audio') out.sent = r.packetsSent;
        if (r.type === 'inbound-rtp' && r.kind === 'audio') { out.received = r.packetsReceived; out.lost = r.packetsLost; out.jitter_ms = Math.round((r.jitter || 0) * 1000); }
        if (r.type === 'candidate-pair' && r.nominated && r.currentRoundTripTime != null) out.rtt_ms = Math.round(r.currentRoundTripTime * 1000);
      });
      return out;
    },
  };

  // ---------------------------------------------------------------- ringing sound (no audio files needed)
  const ring = on => {
    if (!on) { if (ringTone) { clearInterval(ringTone.t); ringTone.ctx.close().catch(() => {}); ringTone = null; } return; }
    if (ringTone) return;
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const burst = () => { const o = ctx.createOscillator(), g = ctx.createGain(); o.frequency.value = 440; g.gain.value = 0.08; o.connect(g).connect(ctx.destination);
        const o2 = ctx.createOscillator(); o2.frequency.value = 480; o2.connect(g); o.start(); o2.start(); o.stop(ctx.currentTime + 1.2); o2.stop(ctx.currentTime + 1.2); };
      burst(); ringTone = {ctx, t: setInterval(burst, 3000)};
    } catch (e) { /* no sound: the banner still shows */ }
  };

  const media = () => { const mic = store.get('mic'); return {audio: mic ? {deviceId: {exact: mic}} : true, video: false}; };
  const pc = () => ({iceServers: (cfg.ice_servers || []), rtcpMuxPolicy: 'require'});
  const setSink = () => { const sp = store.get('speaker'); if (sp && audio.setSinkId) audio.setSinkId(sp).catch(() => {}); };

  // ---------------------------------------------------------------- SIP
  const start = () => {
    if (!window.JsSIP) { error = 'Phone library missing.'; return render(); }
    const wsUrl = /^wss?:/.test(cfg.ws_url) ? cfg.ws_url : (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + cfg.ws_url;
    const socket = new JsSIP.WebSocketInterface(wsUrl);
    ua = new JsSIP.UA({sockets: [socket], uri: `sip:${cfg.extension}@${cfg.sip_domain}`, password: cfg.password, authorization_user: cfg.extension,
                       display_name: cfg.name, register: true, register_expires: 120, session_timers: false, user_agent: 'Fast Blue CC web phone',
                       connection_recovery_min_interval: 2, connection_recovery_max_interval: 30});
    ua.on('connecting', () => { regState = 'connecting'; render(); });
    ua.on('connected', () => { regState = 'connecting'; render(); });
    ua.on('disconnected', () => { regState = 'bad'; error = 'Lost the connection to Fast Blue CC. Reconnecting…'; render(); });
    ua.on('registered', () => { regState = 'ok'; error = ''; render(); emit(); });
    ua.on('unregistered', () => { regState = 'bad'; render(); emit(); });
    ua.on('registrationFailed', e => { regState = 'bad'; error = 'Fast Blue CC refused the sign-in (' + (e.cause || 'error') + '). Ask IT to check your phone account.'; render(); emit(); });
    ua.on('newRTCSession', e => onSession(e.session, e.originator, e.request));
    ua.start();
    // keep the session to one call: a second incoming call is refused (the queue tries someone else)
  };

  const headerOf = (req, name) => { try { return req && req.getHeader && req.getHeader(name); } catch (e) { return null; } };

  const onSession = (s, originator, req) => {
    if (sess && s !== sess) { s.terminate({status_code: 486, reason_phrase: 'Busy Here'}); return; }
    sess = s; muted = false; held = false; view = 'main'; popData = null;
    const callId = headerOf(req, 'X-CC-Call');
    const auto = headerOf(req, 'X-CC-Auto') === '1';
    const who = originator === 'remote' ? (s.remote_identity.display_name || s.remote_identity.uri.user) : (callInfo && callInfo.label) || s.remote_identity.uri.user;
    callInfo = {dir: originator === 'remote' ? 'in' : 'out', label: who, state: originator === 'remote' ? 'ringing' : 'calling', id: callId, auto};
    if (callId) ccFetch('/api/phone/call/' + encodeURIComponent(callId)).then(d => { popData = d; render(); emit(); }).catch(() => {});
    s.on('peerconnection', ev => { ev.peerconnection.addEventListener('track', t => { audio.srcObject = t.streams[0]; setSink(); }); });
    s.on('accepted', () => { ring(false); callInfo.state = 'talking'; started = Date.now(); tick(); render(); emit(); ccFetch('/api/me').catch(() => {}); });
    s.on('confirmed', () => { const r = s.connection && s.connection.getReceivers && s.connection.getReceivers()[0];
      if (r && r.track && !audio.srcObject) { audio.srcObject = new MediaStream([r.track]); setSink(); } });
    s.on('hold', () => { held = true; render(); }); s.on('unhold', () => { held = false; render(); });
    const done = ev => { ring(false); clearInterval(timer); timer = null;
      const why = ev && ev.cause && !['Terminated', 'Canceled', 'Bye'].includes(ev.cause) && ev.originator !== 'local' ? ev.cause : '';
      callInfo = callInfo ? {...callInfo, state: 'ended', why} : null; sess = null; audio.srcObject = null; render(); emit();
      ccFetch('/api/me').catch(() => {}); setTimeout(() => { if (!sess) { callInfo = null; popData = null; render(); } }, why ? 6000 : 2500); };
    s.on('ended', done); s.on('failed', done);
    if (originator === 'remote') {
      if (auto) { answer(); }              // click-to-call and supervisor tools: the platform asked for this call
      else { ring(true); open = true; }
    }
    render(); emit();
  };

  const answer = () => { if (!sess) return; ring(false); sess.answer({mediaConstraints: media(), pcConfig: pc()}); };
  const hangup = () => { if (sess) try { sess.terminate(); } catch (e) {} };
  const decline = () => { if (sess) try { sess.terminate({status_code: 486, reason_phrase: 'Busy Here'}); } catch (e) {} };
  const MON = {'*221': 'Listening to', '*222': 'Coaching', '*223': 'In the call with'};
  const dial = (target, label) => {
    target = String(target || '').replace(/[^0-9*#+]/g, '');
    const mon = MON[target.slice(0, 4)];
    label = label || (mon ? `${mon} ext ${target.slice(4)}` : target === '600' ? 'Headset test (you should hear yourself)' : target);
    if (!target) return Promise.reject(new Error('Nothing to dial.'));
    if (!ua || regState !== 'ok') return Promise.reject(new Error('The phone isn\'t connected.'));
    if (sess) return Promise.reject(new Error('Finish the current call first.'));
    // Outside numbers go through the platform (checked, audited, customer numbers stay hidden): Fast Blue CC rings this phone first.
    if (/^\+|^\d{10,11}$/.test(target)) return ccFetch('/api/telephony/dial', {method: 'POST', body: JSON.stringify({target_type: 'number', value: target})});
    callInfo = {dir: 'out', label, state: 'calling'}; open = true;   // show the call controls (keypad, hang up) straight away
    ua.call(`sip:${target}@${cfg.sip_domain}`, {mediaConstraints: media(), pcConfig: pc()});
    return Promise.resolve({ok: true});
  };
  let quality = '';
  const tick = () => { clearInterval(timer); quality = ''; let n = 0;
    timer = setInterval(() => {
      const secs = Math.round((Date.now() - started) / 1000);
      root.querySelectorAll('.t').forEach(t => { if (started) t.textContent = mmss(secs); });
      if (++n % 3 === 0) api.stats().then(st => {          // every 3 s: is voice really flowing both ways?
        if (!st) return;
        quality = st.received === 0 && secs > 4 ? 'No sound arriving: check your network or headset.'
          : st.sent === 0 && secs > 4 ? 'Your microphone isn\'t sending sound.'
          : st.lost > 50 && st.lost / Math.max(1, st.received) > 0.05 ? 'Poor connection: some sound is being lost.' : '';
        const q = root.querySelector('.q'); if (q) { q.textContent = quality; q.hidden = !quality; }
      }).catch(() => {});
    }, 1000); };

  // ---------------------------------------------------------------- UI
  const status = () => {
    if (!cfg) return ['', 'Phone', 'loading…'];
    if (cfg.mode === 'practice') return ['warn', 'Phone: practice', 'Fast Blue CC not connected'];
    if (cfg.mode === 'desk') return ['ok', `Desk phone · ext ${cfg.extension}`, 'calls ring on your phone'];
    if (sess && callInfo && callInfo.state === 'ringing') return ['live', 'Incoming call', esc(callInfo.label)];
    if (sess) return ['live', callInfo.state === 'talking' ? (held ? 'On hold' : 'On a call') : 'Calling…', esc(callInfo.label)];
    if (regState === 'ok') return ['ok', `Phone ready · ext ${cfg.extension}`, 'you can take calls'];
    if (regState === 'connecting') return ['warn', 'Phone connecting…', `ext ${cfg.extension}`];
    return ['bad', 'Phone offline', `ext ${cfg.extension}`];
  };
  const popHtml = () => {
    const p = popData; if (!p) return callInfo && callInfo.id ? '<p class="meta">Looking up the caller…</p>' : '';
    const rows = [['Reason', p.intent], ['Language', p.language], ['Queue', p.queue], ['Customer', p.customer ? `${p.customer.name} · ${p.customer.id}` : (p.caller ? `Unknown · ${p.caller}` : 'Unknown')],
      ['Identity', p.verified ? '<span class="tag green">Verified in IVR</span>' : '<span class="tag">Not verified yet</span>'], ['Waited', p.waiting_seconds != null ? mmss(p.waiting_seconds) : null]]
      .filter(r => r[1]);
    return `<dl class="facts">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${k === 'Identity' ? v : esc(v)}</dd>`).join('')}</dl>` + (p.priority >= 10 ? '<p><span class="tag red">Fraud priority</span></p>' : '');
  };
  const keys = () => `<div class="keys">${'123456789*0#'.split('').map(k => `<button data-k="${k}">${k}</button>`).join('')}</div>`;

  const render = () => {
    const [dot, title, sub] = status();
    let pane = '';
    if (open || (sess && callInfo && callInfo.state === 'ringing')) {
      if (cfg && cfg.mode !== 'browser') {
        pane = `<div class="pane"><h3>${esc(title)}</h3><p class="meta">${esc(cfg.reason || '')}</p></div>`;
      } else if (sess && callInfo.state === 'ringing') {
        pane = `<div class="pane ring" role="alertdialog" aria-label="Incoming call"><h3>Incoming call</h3><p class="meta">${esc(callInfo.label)}</p>${popHtml()}
          <div class="row"><button class="go" data-a="answer">Answer</button><button data-a="decline">Decline</button></div></div>`;
      } else if (sess) {
        pane = `<div class="pane"><h3>${callInfo.state === 'talking' ? (held ? 'On hold' : 'On a call') : 'Calling…'} <span class="t" style="float:right">${started && callInfo.state === 'talking' ? mmss(Math.round((Date.now() - started) / 1000)) : ''}</span></h3>
          <p class="meta">${esc(callInfo.label)}</p><p class="err q" ${quality ? '' : 'hidden'}>${esc(quality)}</p>${popHtml()}
          <div class="row"><button data-a="mute" class="${muted ? 'on' : ''}">${muted ? 'Unmute' : 'Mute'}</button><button data-a="hold" class="${held ? 'on' : ''}">${held ? 'Resume' : 'Hold'}</button>
          <button data-a="keys" class="${view === 'keys' ? 'on' : ''}">Keypad</button><button data-a="xfer" class="${view === 'xfer' ? 'on' : ''}">Transfer</button><button class="stop" data-a="hangup">Hang up</button></div>
          ${view === 'keys' ? keys() : ''}
          ${view === 'xfer' ? `<label>Transfer to (extension, team line 2001-2004, conference 3000-3099)<input id="ccXfer" inputmode="tel" value="${esc(transferTo)}" placeholder="e.g. 2002"></label><div class="row"><button class="go" data-a="doxfer">Transfer now</button></div><p class="note">The caller goes straight there and your call ends. For a three-way call, transfer to a conference room and join it.</p>` : ''}</div>`;
      } else if (callInfo && callInfo.state === 'ended') {
        pane = `<div class="pane"><h3>Call ended</h3><p class="meta">${esc(callInfo.label)}${callInfo.why ? ' · ' + esc(callInfo.why) : ''}</p></div>`;
      } else {
        pane = `<div class="pane"><h3>${esc(title)}</h3>${error ? `<p class="err">${esc(error)}</p>` : ''}
          <label>Call an extension, team line or conference<input id="ccDial" inputmode="tel" placeholder="e.g. 1007, 2001, 3000"></label>
          <div class="row"><button class="go" data-a="dial">Call</button><button data-a="echo">Test my headset</button></div>
          <details style="margin-top:10px"><summary class="meta">Headset and speaker</summary><label>Microphone<select id="ccMic"></select></label><label>Speaker<select id="ccSpk"></select></label></details>
          <p class="note">Customers: use the dial pad on the agent page, or Call back after a call. Keep this page open to receive calls.</p></div>`;
      }
    }
    root.innerHTML = pane + `<div class="bar" data-a="toggle" role="button" tabindex="0" aria-expanded="${open}"><span class="dot ${dot}"></span><span class="grow"><b>${esc(title)}</b><br><span>${sub}</span></span>${sess && callInfo && callInfo.state === 'talking' ? '<span class="t"></span>' : ''}</div>`;
    if (root.querySelector('#ccMic')) fillDevices();
    if (sess && started) { const t = root.querySelector('.bar .t'); if (t) t.textContent = mmss(Math.round((Date.now() - started) / 1000)); }
  };

  const fillDevices = () => navigator.mediaDevices && navigator.mediaDevices.enumerateDevices().then(ds => {
    const opt = (kind, cur) => '<option value="">System default</option>' + ds.filter(d => d.kind === kind).map(d => `<option value="${esc(d.deviceId)}" ${d.deviceId === cur ? 'selected' : ''}>${esc(d.label || kind)}</option>`).join('');
    const m = root.querySelector('#ccMic'), s = root.querySelector('#ccSpk'); if (m) m.innerHTML = opt('audioinput', store.get('mic')); if (s) s.innerHTML = opt('audiooutput', store.get('speaker'));
  }).catch(() => {});

  root.addEventListener('click', e => {
    const b = e.target.closest('[data-a],[data-k]'); if (!b) return;
    if (b.dataset.k) { if (sess) try { sess.sendDTMF(b.dataset.k, {transportType: 'RFC2833'}); } catch (err) {} return; }
    const a = b.dataset.a;
    if (a === 'toggle') { open = !open; return render(); }
    if (a === 'answer') return answer();
    if (a === 'decline') return decline();
    if (a === 'hangup') return hangup();
    if (a === 'mute') { muted = !muted; muted ? sess.mute({audio: true}) : sess.unmute({audio: true}); return render(); }
    if (a === 'hold') { held ? sess.unhold() : sess.hold(); held = !held; return render(); }
    if (a === 'keys' || a === 'xfer') { view = view === a ? 'main' : a; return render(); }
    if (a === 'doxfer') { const t = (root.querySelector('#ccXfer').value || '').replace(/[^0-9]/g, ''); if (!t) return;
      transferTo = t; const s0 = sess; let fallback = null;
      const finish = () => { clearTimeout(fallback); if (sess === s0) try { s0.terminate(); } catch (err) {} };   // our side of the call ends
      try {
        s0.refer(`sip:${t}@${cfg.sip_domain}`, {eventHandlers: {
          requestSucceeded: () => { b.textContent = 'Transferring…'; fallback = setTimeout(finish, 4000); },
          accepted: finish,
          requestFailed: () => { b.textContent = 'Transfer now'; const q = root.querySelector('.q'); if (q) { q.hidden = false; q.textContent = 'Transfer refused: check the number.'; } },
          failed: () => { clearTimeout(fallback); const q = root.querySelector('.q'); if (q) { q.hidden = false; q.textContent = `Nobody took the transfer to ${t}. You are still on the call.`; } },
        }});
      } catch (err) { error = err.message; } return; }
    if (a === 'dial' || a === 'echo') { const v = a === 'echo' ? '600' : root.querySelector('#ccDial').value;
      dial(v).catch(err => { error = err.message; render(); }); }
  });
  root.addEventListener('change', e => {
    if (e.target.id === 'ccMic') store.set('mic', e.target.value);
    if (e.target.id === 'ccSpk') { store.set('speaker', e.target.value); setSink(); }
  });
  root.addEventListener('keydown', e => { if (e.key === 'Enter' && e.target.id === 'ccDial') root.querySelector('[data-a=dial]').click(); if (e.key === 'Enter' && e.target.classList.contains('bar')) { open = !open; render(); } });
  window.addEventListener('beforeunload', e => { if (sess) { e.preventDefault(); e.returnValue = 'You are on a call.'; } });

  const go = () => {
    const st = document.createElement('style'); st.textContent = css; shadow.append(st, root); document.body.append(host); render();
    ccFetch('/api/phone/me').then(c => { cfg = c; if (c.mode === 'none') { host.remove(); return; } render(); emit(); if (c.mode === 'browser') {
      // ask for the microphone once, up front, so the first call doesn't wait for the permission prompt
      (navigator.mediaDevices ? navigator.mediaDevices.getUserMedia({audio: true}).then(s => s.getTracks().forEach(t => t.stop())) : Promise.reject(new Error('no media')))
        .catch(() => { error = 'Allow the microphone for this site (lock icon in the address bar), then reload.'; render(); })
        .finally(start);
    } }).catch(err => { cfg = {mode: 'none', reason: err.message}; render(); });
  };
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', go) : go();
})();
