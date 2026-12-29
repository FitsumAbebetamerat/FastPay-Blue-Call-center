/* FastCC phone in the page: SIP over WebSocket (JsSIP) to Asterisk, voice in the browser (WebRTC, encrypted).
   Added to the agent, supervisor, manager and compliance pages for staff who have a browser phone.
   Other scripts use window.ccPhone: call(target), state(), and the 'ccphone' event on window. */
(() => {
  const C = window.CC; if (!C || !window.ccFetch) return;
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const mmss = s => `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
  const store = { get: k => { try { return localStorage.getItem('ccphone.' + k); } catch (e) { return null; } },
                  set: (k, v) => { try { localStorage.setItem('ccphone.' + k, v); } catch (e) {} } };
  const css = `
:host{all:initial;color-scheme:inherit}
.ccph{position:fixed;top:0;right:0;bottom:0;z-index:2147483000;box-sizing:border-box;font:14px/1.45 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink,#111827);
 background:var(--panel,#fff);border-left:1px solid var(--line,#e2e6ec);box-shadow:-4px 0 18px rgba(0,0,0,.06);display:flex;flex-direction:column}
.ccph.closed{width:60px}.ccph.open{width:340px}
.ccph .rail{display:flex;flex-direction:column;align-items:center;gap:10px;padding:12px 0}
.ccph .rail button{width:44px;height:44px;padding:0;display:grid;place-items:center;font-size:18px}
.ccph .vlabel{writing-mode:vertical-rl;transform:rotate(180deg);font-size:12.5px;color:var(--mute,#5d6573);font-weight:600;letter-spacing:.02em}
.ccph .head{display:flex;align-items:center;gap:10px;padding:12px 14px;border-bottom:1px solid var(--line,#e2e6ec)}
.ccph .head .grow{flex:1;min-width:0}.ccph .head b{font-size:14.5px}.ccph .head span{color:var(--mute,#5d6573);font-size:12.5px}
.ccph .body{flex:1;overflow:auto;padding:12px 14px 18px}
.ccph section{margin-bottom:14px}.ccph section>h4{margin:0 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--mute,#5d6573)}
.ccph .dot{width:10px;height:10px;border-radius:50%;background:#9aa2ad;flex:none}.ccph .dot.ok{background:#12b76a}.ccph .dot.warn{background:#f79009}.ccph .dot.bad{background:#d92d20}.ccph .dot.live{background:#12b76a;animation:ccpulse 1.2s infinite}
@keyframes ccpulse{0%{box-shadow:0 0 0 0 rgba(18,183,106,.6)}100%{box-shadow:0 0 0 10px rgba(18,183,106,0)}}
.ccph .card{background:var(--soft,#f6f8fa);border:1px solid var(--line,#e2e6ec);border-radius:12px;padding:12px}
.ccph .ring{border-color:#12b76a;box-shadow:0 0 0 3px rgba(18,183,106,.25)}
.ccph .held{border-color:#f79009;box-shadow:0 0 0 3px rgba(247,144,9,.22)}
.ccph h3{margin:0 0 2px;font-size:15px;display:flex;justify-content:space-between}.ccph .meta{color:var(--mute,#5d6573);font-size:12.5px}
.ccph .facts{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;margin:8px 0;font-size:13px}.ccph .facts dt{color:var(--mute,#5d6573)}.ccph .facts dd{margin:0}
.ccph .recbar{display:flex;align-items:center;gap:8px;margin-top:10px;padding:7px 10px;border-radius:8px;background:color-mix(in srgb,#d92d20 8%,transparent);font-size:12.5px;font-weight:600}
.ccph .recbar .dot{width:9px;height:9px;border-radius:50%;background:#d92d20;flex:none}.ccph .recbar button{margin-left:auto;font-size:12px;min-height:28px;padding:3px 9px}
.ccph .recbar.paused{background:color-mix(in srgb,#f79009 14%,transparent)}.ccph .recbar.paused .dot{background:#f79009;border-radius:2px}
@media (prefers-reduced-motion:no-preference){.ccph .recbar:not(.paused) .dot{animation:ccrec 1.6s ease-in-out infinite}@keyframes ccrec{50%{opacity:.35}}}
.ccph .row{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}.ccph .grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:8px}
.ccph button{font:inherit;font-size:13px;border:1px solid var(--line,#e2e6ec);background:var(--panel,#fff);color:var(--ink,#111827);border-radius:8px;padding:7px 9px;cursor:pointer;min-height:38px}
.ccph button:hover{border-color:var(--brand,#1d4ed8)}.ccph button:disabled{opacity:.5;cursor:not-allowed}
.ccph button.go{background:#12b76a;border-color:#12b76a;color:#fff;font-weight:600}.ccph button.stop{background:#d92d20;border-color:#d92d20;color:#fff;font-weight:600}
.ccph button.on{background:var(--tint,#e8effd);border-color:var(--brand,#1d4ed8);color:var(--brand,#1d4ed8);font-weight:600}.ccph button.big{font-size:15px;font-weight:700;min-height:46px}
.ccph button.resume{background:#f79009;border-color:#f79009;color:#fff;font-weight:700}
.ccph .keys{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:8px}.ccph .keys button{font-size:19px;font-weight:600;min-height:44px}
.ccph .keys button small{display:block;font-size:9px;font-weight:500;color:var(--mute,#5d6573);letter-spacing:.08em}
.ccph input,.ccph select{font:inherit;font-size:14px;width:100%;box-sizing:border-box;min-height:40px;border:1px solid var(--line,#e2e6ec);border-radius:8px;padding:6px 9px;background:var(--panel,#fff);color:var(--ink,#111827)}
.ccph .dialrow{display:flex;gap:6px}.ccph .dialrow input{flex:1;font-size:17px;letter-spacing:.03em}
.ccph label{display:block;font-size:12.5px;color:var(--mute,#5d6573);margin-top:6px}.ccph .note{font-size:12px;color:var(--mute,#5d6573);margin-top:6px}.ccph .err{color:var(--danger,#d92d20);font-size:13px}
.ccph .tag{display:inline-block;font-size:11.5px;font-weight:600;padding:1px 7px;border-radius:999px;background:var(--soft,#f6f8fa);border:1px solid var(--line,#e2e6ec)}.ccph .tag.red{color:light-dark(#d92d20,#f97066)}.ccph .tag.green{color:light-dark(#067647,#47cd89)}
.ccph .sw{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:6px;font-size:13.5px}
.ccph .sw input[type=checkbox]{width:40px;min-height:22px;height:22px;accent-color:var(--brand,#1d4ed8)}
.ccph .chk{border-radius:10px;padding:10px 12px;margin:8px 0;border:1px solid var(--line,#e2e6ec);background:var(--soft,#f6f8fa)}
.ccph .chk b{display:block;font-size:16px}.ccph .chk .st{display:block;font-size:12.5px;font-weight:600;margin-top:1px}
.ccph .chk.green{border-color:#12b76a;background:light-dark(#ecfdf3,#0c2a1c)}.ccph .chk.green .st{color:light-dark(#067647,#47cd89)}
.ccph .chk.amber{border-color:#f79009;background:light-dark(#fffaeb,#2e2108)}.ccph .chk.amber .st{color:light-dark(#b54708,#fdb022)}
.ccph .chk.red{border-color:#d92d20;background:light-dark(#fef3f2,#33100e)}.ccph .chk.red .st{color:light-dark(#b42318,#f97066)}
.ccph .chk ul{list-style:none;margin:6px 0 0;padding:0;font-size:12px}.ccph .chk li{display:flex;gap:6px;padding:1px 0}.ccph .chk li i{font-style:normal;width:12px;flex:none}
.ccph .chk .al{margin:6px 0 0;font-size:12.5px;font-weight:600;color:light-dark(#b42318,#f97066)}
.ccph .ack{display:flex;gap:6px;align-items:center;font-size:12.5px;margin-top:6px;color:var(--ink,#111827)}.ccph .ack input{width:16px;min-height:16px;height:16px}
.ccph .recent{list-style:none;margin:0;padding:0;font-size:12.5px}.ccph .recent li{display:flex;justify-content:space-between;gap:8px;padding:4px 0;border-bottom:1px solid var(--line,#e2e6ec)}
@media (max-width:900px){.ccph.open{width:min(340px,100vw)}}`;

  let cfg = null, ua = null, sess = null, regState = 'off', callInfo = null, popData = null, started = 0, timer = null, open = false, muted = false, held = false,
      ringTone = null, error = '', view = 'main', transferTo = '', mine = null, dialVal = '', parkSlot = '1';
  open = store.get('open') === null ? !matchMedia('(max-width: 900px)').matches : store.get('open') !== '0';   // 8.5: folded at first on phones
  let chat = {unread: 0, messages: []}, chatSeen = 0, chatDraft = '', ackRed = false;                                  // the phone sidebar stays as the person left it
  const audio = new Audio(); audio.autoplay = true;
  // The phone lives in its own shadow DOM: page styles can't reach it and its styles can't leak into the page.
  const host = document.createElement('div'); host.id = 'ccphone';
  const shadow = host.attachShadow({mode: 'open'});
  const root = document.createElement('div'); root.className = 'ccph'; root.setAttribute('aria-live', 'polite');

  const emit = () => window.dispatchEvent(new CustomEvent('ccphone', {detail: api.state()}));
  const api = window.ccPhone = {
    state: () => ({mode: cfg && cfg.mode, registered: regState === 'ok', inCall: !!sess, call: callInfo, extension: cfg && cfg.extension}),
    call: (target, label) => dial(target, label),
    hangup: () => { if (sess) try { sess.terminate(); } catch (e) {} },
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
                       display_name: cfg.name, register: true, register_expires: 120, session_timers: false, user_agent: 'FastCC web phone',
                       connection_recovery_min_interval: 2, connection_recovery_max_interval: 30});
    ua.on('connecting', () => { regState = 'connecting'; render(); });
    ua.on('connected', () => { regState = 'connecting'; render(); });
    ua.on('disconnected', () => { regState = 'bad'; error = 'Lost the connection to FastCC. Reconnecting…'; render(); });
    ua.on('registered', () => { regState = 'ok'; error = ''; render(); emit(); });
    ua.on('unregistered', () => { regState = 'bad'; render(); emit(); });
    ua.on('registrationFailed', e => { regState = 'bad'; error = 'FastCC refused the sign-in (' + (e.cause || 'error') + '). Ask IT to check your phone account.'; render(); emit(); });
    ua.on('newRTCSession', e => onSession(e.session, e.originator, e.request));
    ua.start();
    // keep the session to one call: a second incoming call is refused (the queue tries someone else)
  };

  const headerOf = (req, name) => { try { return req && req.getHeader && req.getHeader(name); } catch (e) { return null; } };

  const onSession = (s, originator, req) => {
    if (sess && s !== sess) { s.terminate({status_code: 486, reason_phrase: 'Busy Here'}); return; }
    sess = s; muted = false; held = false; view = 'main'; popData = null; ackRed = false;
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
      ccFetch('/api/me').catch(() => {}); setTimeout(loadMine, 3000); setTimeout(() => { if (!sess) { callInfo = null; popData = null; render(); } }, why ? 6000 : 2500); };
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
    // Outside numbers go through the platform (checked, audited, customer numbers stay hidden): FastCC rings this phone first.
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
    if (cfg.mode === 'practice') return ['warn', 'Phone: practice', 'FastCC not connected'];
    if (cfg.mode === 'desk') return ['ok', `Desk phone · ext ${cfg.extension}`, 'calls ring on your phone'];
    if (sess && callInfo && callInfo.state === 'ringing') return ['live', 'Incoming call', esc(callInfo.label)];
    if (sess) return ['live', callInfo.state === 'talking' ? (held ? 'On hold' : 'On a call') : 'Calling…', esc(callInfo.label)];
    if (regState === 'ok') return ['ok', `Phone ready · ext ${cfg.extension}`, 'you can take calls'];
    if (regState === 'connecting') return ['warn', 'Phone connecting…', `ext ${cfg.extension}`];
    return ['bad', 'Phone offline', `ext ${cfg.extension}`];
  };
  const STATUS = {green: 'Verified customer: go ahead', amber: 'Check before you help', red: 'Stop: read the warning before answering', grey: ''};
  const checkHtml = ck => {
    if (!ck || !ck.light) return '';
    const mark = x => x === true ? '✓' : x === false ? '✗' : '•';
    return `<div class="chk ${ck.light}" role="status"><b>${esc(ck.greet || ck.headline || '')}</b><span class="st">${esc(STATUS[ck.light] || ck.headline || '')}</span>`
      + (ck.reason ? `<div class="meta" style="margin-top:4px">Calling about: <b style="display:inline;font-size:12.5px">${esc(ck.reason)}</b>${ck.ref ? ' · ' + esc(ck.ref) : ''}</div>` : '')
      + (ck.summary ? `<div class="meta" style="margin-top:2px">AI: ${esc(ck.summary)}</div>` : '')
      + (ck.alerts || []).map(a => `<p class="al">${esc(a)}</p>`).join('')
      + (ck.checks && ck.checks.length ? `<ul>${ck.checks.map(c => `<li><i>${mark(c.ok)}</i><span>${esc(c.label)}${c.note ? ': ' + esc(c.note) : ''}</span></li>`).join('')}</ul>` : '')
      + (ck.note ? `<div class="meta">${esc(ck.note)}</div>` : '') + '</div>';
  };
  const mustAck = () => popData && popData.check && popData.check.light === 'red' && popData.check.require_confirm && !ackRed;
  const popHtml = () => {
    const p = popData; if (!p) return callInfo && callInfo.id ? '<p class="meta">Checking the caller…</p>' : '';
    const rows = [['Reason', p.intent], ['Language', p.language], ['Queue', p.queue], ['Customer', p.customer ? `${p.customer.name} · ${p.customer.id}` : (p.caller ? `Unknown · ${p.caller}` : 'Unknown')],
      ['Identity', p.verified ? '<span class="tag green">Verified in IVR</span>' : '<span class="tag">Not verified yet</span>'], ['Waited', p.waiting_seconds != null ? mmss(p.waiting_seconds) : null]]
      .filter(r => r[1]);
    return checkHtml(p.check) + `<dl class="facts">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${k === 'Identity' ? v : esc(v)}</dd>`).join('')}</dl>` + (p.priority >= 10 ? '<p><span class="tag red">Fraud priority</span></p>' : '');
  };
  const LET = {'2': 'ABC', '3': 'DEF', '4': 'GHI', '5': 'JKL', '6': 'MNO', '7': 'PQRS', '8': 'TUV', '9': 'WXYZ', '0': '+'};
  const keys = () => `<div class="keys">${'123456789*0#'.split('').map(k => `<button data-k="${k}" aria-label="${k}">${k}<small>${LET[k] || '&nbsp;'}</small></button>`).join('')}</div>`;
  // the page leaves room for the phone sidebar (and the floating Appearance button moves left of it)
  const pageStyle = document.createElement('style');
  const setWidth = () => { const w = !host.isConnected ? 0 : open ? 340 : 60;
    pageStyle.textContent = w ? `html{--ccphone-w:${w}px}body{padding-right:${w}px!important;box-sizing:border-box}@media (max-width:900px){body{padding-right:60px!important}}` : ''; };
  const lead = () => C.user && ['supervisor', 'manager', 'admin'].includes(C.user.role);

  const callCard = () => {
    if (sess && callInfo.state === 'ringing') return `<section><div class="card ring" role="alertdialog" aria-label="Incoming call"><h3>Incoming call</h3><p class="meta">${esc(callInfo.label)}</p>${popHtml()}
      ${popData && popData.check && popData.check.light === 'red' && popData.check.require_confirm ? `<label class="ack"><input type="checkbox" id="ccAck" ${ackRed ? 'checked' : ''}> I have read the warning</label>` : ''}
      <div class="row"><button class="go big" data-a="answer" style="flex:1" ${mustAck() ? 'disabled title="Read the warning first"' : ''}>Answer</button><button class="big" data-a="decline">Decline</button></div></div></section>`;
    if (sess) {
      const talking = callInfo.state === 'talking';
      return `<section><div class="card ${held ? 'held' : ''}"><h3><span>${talking ? (held ? 'On hold' : 'On a call') : 'Calling…'}</span><span class="t">${started && talking ? mmss(Math.round((Date.now() - started) / 1000)) : ''}</span></h3>
        <p class="meta">${esc(callInfo.label)}</p><p class="err q" ${quality ? '' : 'hidden'}>${esc(quality)}</p>${popHtml()}
        ${held ? '<button class="resume big" data-a="hold" style="width:100%;margin-top:8px">Resume call</button>' : ''}
        <div class="grid3"><button data-a="mute" class="${muted ? 'on' : ''}">${muted ? 'Unmute' : 'Mute'}</button>
          <button data-a="hold" class="${held ? 'on' : ''}" ${talking ? '' : 'disabled'}>${held ? 'Resume' : 'Hold'}</button>
          <button data-a="xfer" class="${view === 'xfer' ? 'on' : ''}" ${talking ? '' : 'disabled'}>Transfer</button>
          <button data-a="park" ${talking ? '' : 'disabled'} title="Park in slot ${esc(parkSlot)}; pick it up again with 70${esc(String(parkSlot).padStart(2, '0'))}">Park</button>
          <button data-a="conf" ${talking ? '' : 'disabled'} title="Move the caller into conference room 3000, then dial 3000 to join">Conference</button>
          <button class="stop" data-a="hangup">Hang up</button></div>
        ${talking ? `<div class="recbar ${recPaused ? 'paused' : ''}" role="status"><span class="dot" aria-hidden="true"></span><span>${recPaused ? 'Recording paused' + (recLeft ? ` · resumes by itself in ${recLeft}` : '') : 'Recording'}</span>
          <button class="sm" data-a="rec">${recPaused ? 'Resume recording' : 'Pause for card details'}</button></div>` : ''}
        ${view === 'xfer' ? `<label>Transfer to (extension, team line 2001-2004, conference 3000-3099)<input id="ccXfer" inputmode="tel" value="${esc(transferTo)}" placeholder="e.g. 2002"></label><div class="row"><button class="go" data-a="doxfer">Transfer now</button></div>` : ''}
        <label>Park slot<input id="ccPark" type="number" min="1" max="${mine ? (+(mine.codes.retrieve || '').split('-')[1] - 700) || 20 : 20}" value="${esc(parkSlot)}" style="max-width:90px"></label></div></section>`;
    }
    if (callInfo && callInfo.state === 'ended') return `<section><div class="card"><h3>Call ended</h3><p class="meta">${esc(callInfo.label)}${callInfo.why ? ' · ' + esc(callInfo.why) : ''}</p></div></section>`;
    return '';
  };

  let recPaused = false, recSince = 0, recLimit = 3, recLeft = '';
  setInterval(() => {                // the auto-resume countdown, and the real state after a pause ends by itself
    if (!recPaused) return;
    const left = Math.max(0, recLimit * 60 - Math.round((Date.now() - recSince) / 1000));
    recLeft = left ? `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}` : '';
    if (!left) ccFetch('/api/phone/recording').then(r => { recPaused = !!r.paused; render(); }).catch(() => {});
    else render();
  }, 1000);
  window.addEventListener('ccphone', e => { if (!e.detail || !e.detail.inCall) { recPaused = false; recLeft = ''; } });
  const render = () => {
    const [dot, title, sub] = status();
    setWidth();
    const ringing = sess && callInfo && callInfo.state === 'ringing';
    if (ringing && !open) { open = true; }
    root.className = 'ccph ' + (open ? 'open' : 'closed');
    if (!open) {
      root.innerHTML = `<div class="rail"><button data-a="toggle" aria-label="Open the phone" title="${esc(title)}"><span class="dot ${dot}"></span></button>
        <button data-a="toggle" aria-label="Dial pad" title="Dial pad">&#9742;</button>${sess && held ? '<button class="resume" data-a="hold" title="Resume call">&#9654;</button>' : ''}
        ${sess ? '<button class="stop" data-a="hangup" title="Hang up">&#10005;</button>' : ''}${chat.unread ? `<button data-a="toggle" class="resume" title="${chat.unread} new message(s)">${chat.unread}✉</button>` : ''}<span class="vlabel">${esc(title)}</span></div>`;
      return;
    }
    let body = '';
    if (cfg && cfg.mode !== 'browser') {
      body = `<section><div class="card"><h3>${esc(title)}</h3><p class="meta">${esc(cfg.reason || sub)}</p></div></section>`;
    } else {
      const talking = sess && callInfo && callInfo.state === 'talking';
      const codes = mine ? mine.codes : {};
      const s0 = mine ? mine.settings : null;
      const chatBox = chat.messages.length || chat.unread ? `<section><h4>Messages from your supervisor ${chat.unread ? `<span class="tag red">${chat.unread} new</span>` : ''}</h4>
          <div class="card ${chat.unread ? 'ring' : ''}" style="padding:8px 10px"><ul class="recent">${chat.messages.slice(-6).map(m => `<li style="display:block"><b>${esc(m.lead ? m.from : 'You')}</b> <span class="meta">${esc(String(m.at).slice(11, 16))}</span><br>${esc(m.body)}</li>`).join('')}</ul>
          <div class="dialrow" style="margin-top:6px"><input id="ccChatIn" maxlength="2000" placeholder="Reply…" value="${esc(chatDraft)}" aria-label="Reply to your supervisor"><button data-a="chatsend">Send</button></div>
          ${chat.unread ? '<button data-a="chatread" style="margin-top:6px;width:100%">Mark as read</button>' : ''}</div></section>` : '';
      body = callCard() + chatBox + (error ? `<p class="err">${esc(error)}</p>` : '')
        + `<section><h4>${talking ? 'Keypad (tones to the call)' : 'Dial'}</h4>
          ${talking ? '' : `<div class="dialrow"><input id="ccDial" inputmode="tel" autocomplete="off" value="${esc(dialVal)}" placeholder="Number or extension" aria-label="Number to call"><button data-a="bs" aria-label="Delete last digit">&#9003;</button></div>`}
          ${keys()}
          ${talking ? '' : `<div class="row"><button class="go big" data-a="dial" style="flex:1" ${sess ? 'disabled' : ''}>Call</button><button data-a="echo">Headset test</button></div>`}</section>`
        + `<section><h4>Features</h4><div class="grid3">
          <button data-a="code" data-code="${esc(codes.voicemail || '*97')}" data-label="Voicemail">Voicemail</button>
          <button data-a="code" data-code="${esc(codes.pickup || '*8')}" data-label="Pick up a ringing call">Pick up</button>
          <button data-a="code" data-code="${esc(String(700 + (+parkSlot || 1)))}" data-label="Parked call (slot ${esc(parkSlot)})" title="Pick up the call parked in slot ${esc(parkSlot)}">Parked call ${esc(parkSlot)}</button>
          <button data-a="code" data-code="3000" data-label="Conference room 3000">Conference</button>
          ${(mine && mine.ring_groups || []).slice(0, 2).map(g => `<button data-a="code" data-code="${esc(g.number)}" data-label="${esc(g.name)}">${esc(g.name)}</button>`).join('')}
          ${(mine && mine.speed_dials || []).slice(0, 6).map(d => `<button data-a="code" data-code="${esc(d.code)}" data-label="${esc(d.name)}">${esc(d.name)}</button>`).join('')}</div></section>`
        + (lead() ? `<section><h4>Supervise an agent</h4><div class="dialrow"><input id="ccMonExt" inputmode="tel" placeholder="Agent extension, e.g. 1001" aria-label="Agent extension"></div>
          <div class="grid3"><button data-a="mon" data-code="*221">Listen</button><button data-a="mon" data-code="*222">Whisper</button><button data-a="mon" data-code="*223">Barge in</button></div></section>` : '')
        + (s0 ? `<section><h4>My phone</h4>
          <div class="sw"><span>Do not disturb</span><button data-a="dnd" class="${s0.dnd ? 'on' : ''}" ${mine.can_edit ? '' : 'disabled'}>${s0.dnd ? 'On' : 'Off'}</button></div>
          <div class="sw"><span>Forward all calls</span>${s0.forward_always ? `<span class="tag">${esc(s0.forward_always)}</span><button data-a="fwdoff" ${mine.can_edit ? '' : 'disabled'}>Stop</button>` : ''}</div>
          ${s0.forward_always ? '' : `<div class="dialrow" style="margin-top:6px"><input id="ccFwd" inputmode="tel" placeholder="Forward to…" ${mine.can_edit ? '' : 'disabled'}><button data-a="fwd" ${mine.can_edit ? '' : 'disabled'}>Forward</button></div>`}
          ${mine.can_edit ? '' : '<p class="note">Do not disturb and forwarding are set by your manager (Phone system › Features › staff self-service).</p>'}</section>` : '')
        + (mine && mine.calls && mine.calls.length ? `<section><h4>Recent calls</h4><ul class="recent">${mine.calls.slice(0, 5).map(c => `<li><span>${c.direction === 'inbound' ? '&#8601;' : '&#8599;'} ${esc(c.queue || c.intent || c.direction)}</span><span class="meta">${esc(window.ccTime && ccTime.short ? ccTime.short(c.at + "Z") : String(c.at).slice(5, 16).replace("T", " "))} · ${mmss(c.seconds || 0)}</span></li>`).join('')}</ul></section>` : '')
        + `<section><details><summary class="meta">Headset and speaker</summary><label>Microphone<select id="ccMic"></select></label><label>Speaker<select id="ccSpk"></select></label></details>
          <p class="note">Keep this page open to receive calls. Customers: use Call a number in the Workspace or Call back after a call.</p></section>`;
    }
    root.innerHTML = `<div class="head"><span class="dot ${dot}"></span><span class="grow"><b>${esc(title)}</b><br><span>${sub}</span></span>
      <button data-a="toggle" aria-label="Hide the phone" title="Hide (the phone keeps working)">&#10095;</button></div><div class="body">${body}</div>`;
    if (root.querySelector('#ccMic')) fillDevices();
  };

  const fillDevices = () => navigator.mediaDevices && navigator.mediaDevices.enumerateDevices().then(ds => {
    const opt = (kind, cur) => '<option value="">System default</option>' + ds.filter(d => d.kind === kind).map(d => `<option value="${esc(d.deviceId)}" ${d.deviceId === cur ? 'selected' : ''}>${esc(d.label || kind)}</option>`).join('');
    const m = root.querySelector('#ccMic'), s = root.querySelector('#ccSpk'); if (m) m.innerHTML = opt('audioinput', store.get('mic')); if (s) s.innerHTML = opt('audiooutput', store.get('speaker'));
  }).catch(() => {});

  root.addEventListener('click', e => {
    const b = e.target.closest('[data-a],[data-k]'); if (!b) return;
    if (b.dataset.k) { if (sess && callInfo && callInfo.state === 'talking') { try { sess.sendDTMF(b.dataset.k, {transportType: 'RFC2833'}); } catch (err) {} }
      else { dialVal += b.dataset.k; render(); const i = root.querySelector('#ccDial'); if (i) i.focus(); } return; }
    const a = b.dataset.a;
    if (a === 'toggle') { open = !open; store.set('open', open ? '1' : '0'); return render(); }
    if (a === 'answer') { if (mustAck()) return; return answer(); }
    if (a === 'decline') return decline();
    if (a === 'hangup') return hangup();
    if (a === 'mute') { muted = !muted; muted ? sess.mute({audio: true}) : sess.unmute({audio: true}); return render(); }
    if (a === 'hold') {             // ask JsSIP whether the call is on hold: its 'hold'/'unhold' events update the button
      const on = sess.isOnHold().local; on ? sess.unhold() : sess.hold(); held = sess.isOnHold().local; return render(); }
    if (a === 'rec') {              // 8.7: card numbers and passwords must not be recorded (PCI DSS)
      ccFetch('/api/phone/recording', {method: 'POST', body: JSON.stringify({action: recPaused ? 'resume' : 'pause'})})
        .then(r => { recPaused = !!r.paused; recSince = r.since ? Date.parse(r.since) : 0; recLimit = r.auto_resume_min || 3; render(); })
        .catch(err => { error = err.message; render(); });
      return; }
        if (a === 'park') { const code = (mine && mine.codes.park || '*7001').split('-')[0].slice(0, -2) + String(parkSlot).padStart(2, '0');
      try { sess.refer(`sip:${code}@${cfg.sip_domain}`); } catch (err) {} return; }
    if (a === 'conf') { try { sess.refer(`sip:3000@${cfg.sip_domain}`); } catch (err) {} return; }
    if (a === 'code') { const c = b.dataset.code; if (sess) { error = 'Finish the current call first.'; return render(); } dial(c, b.dataset.label).catch(err => { error = err.message; render(); }); return; }
    if (a === 'mon') { const e2 = (root.querySelector('#ccMonExt').value || '').replace(/\D/g, ''); if (!e2) return; dial(b.dataset.code + e2).catch(err => { error = err.message; render(); }); return; }
    if (a === 'bs') { dialVal = dialVal.slice(0, -1); return render(); }
    if (a === 'dnd' || a === 'fwd' || a === 'fwdoff') { saveMine(a); return; }
    if (a === 'chatread') { ccFetch('/api/chat/mine/read', {method: 'POST'}).then(() => { chat.unread = 0; render(); }).catch(() => {}); return; }
    if (a === 'chatsend') { const t = (root.querySelector('#ccChatIn').value || '').trim(); if (!t) return;
      ccFetch('/api/chat/mine', {method: 'POST', body: JSON.stringify({body: t})}).then(d => { chat.messages = d.messages; chat.unread = 0; chatDraft = ''; render(); })
        .catch(err => { error = err.message; render(); }); return; }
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
    if (a === 'dial' || a === 'echo') { const v = a === 'echo' ? '600' : (root.querySelector('#ccDial') || {}).value || dialVal;
      dialVal = ''; dial(v).catch(err => { error = err.message; render(); }); }
  });
  root.addEventListener('input', e => { if (e.target.id === 'ccChatIn') chatDraft = e.target.value; if (e.target.id === 'ccDial') dialVal = e.target.value; if (e.target.id === 'ccPark') parkSlot = e.target.value; });
  const loadChat = () => ccFetch('/api/chat/mine', {headers: {'X-CC-Background': '1'}}).then(d => {
      const last = d.messages.length ? d.messages[d.messages.length - 1].id : 0;
      const fresh = d.unread && last !== chatSeen; chat = d;
      if (fresh) { chatSeen = last; if (!open && !matchMedia('(max-width: 900px)').matches) { open = true; store.set('open', '1'); } }
      if (!document.activeElement || document.activeElement !== host) render(); }).catch(() => {});
  const loadMine = () => ccFetch('/api/phone/mine', {headers: {'X-CC-Background': '1'}}).then(d => { mine = d; render(); }).catch(() => {});
  const saveMine = a => {
    if (!mine) return;
    const v = a === 'dnd' ? {dnd: !mine.settings.dnd} : a === 'fwdoff' ? {forward_always: ''} : {forward_always: (root.querySelector('#ccFwd').value || '').trim()};
    ccFetch('/api/phone/mine', {method: 'POST', body: JSON.stringify({value: v})}).then(r => { mine.settings = r.settings; error = ''; render(); })
      .catch(err => { error = err.message; render(); });
  };
  root.addEventListener('change', e => { if (e.target.id === 'ccAck') { ackRed = e.target.checked; render(); } });
  root.addEventListener('change', e => {
    if (e.target.id === 'ccMic') store.set('mic', e.target.value);
    if (e.target.id === 'ccSpk') { store.set('speaker', e.target.value); setSink(); }
  });
  root.addEventListener('keydown', e => { if (e.key === 'Enter' && e.target.id === 'ccChatIn') root.querySelector('[data-a=chatsend]').click(); if (e.key === 'Enter' && e.target.id === 'ccDial') root.querySelector('[data-a=dial]').click(); });
  window.addEventListener('beforeunload', e => { if (sess) { e.preventDefault(); e.returnValue = 'You are on a call.'; } });

  const go = () => {
    const st = document.createElement('style'); st.textContent = css; shadow.append(st, root); document.body.append(host); document.head.append(pageStyle); render();
    ccFetch('/api/phone/me').then(c => { cfg = c; if (c.mode === 'none') { host.remove(); setWidth(); return; } loadMine(); loadChat(); setInterval(() => { if (!document.hidden) loadChat(); }, 8000); render(); emit(); if (c.mode === 'browser') {
      // ask for the microphone once, up front, so the first call doesn't wait for the permission prompt
      (navigator.mediaDevices ? navigator.mediaDevices.getUserMedia({audio: true}).then(s => s.getTracks().forEach(t => t.stop())) : Promise.reject(new Error('no media')))
        .catch(() => { error = 'Allow the microphone for this site (lock icon in the address bar), then reload.'; render(); })
        .finally(start);
    } }).catch(err => { cfg = {mode: 'none', reason: err.message}; render(); });
  };
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', go) : go();
})();
