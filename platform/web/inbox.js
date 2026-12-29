/* The Inbox component: conversation list, thread, composer (text, files, voice), customer panel, new message.
   Used by /inbox and /workspace. The page provides the markup (ids below) and an element with data-inbox-root.
   window.ccInbox: setChannel('whatsapp'|'telegram'|'email'|''), reload(), open(id), counts() */
(() => {
const ROOT=()=>document.querySelector('[data-inbox-root]')||document.body;
const $=s=>document.querySelector(s);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const toast=m=>{const t=$('#toast');t.textContent=m;t.classList.add('on');setTimeout(()=>t.classList.remove('on'),2800)};
const CH={whatsapp:['WA','WhatsApp'],telegram:['TG','Telegram'],email:['@','Email'],sms:['SMS','Text message'],webchat:['WEB','Website chat'],appchat:['APP','App chat']};
const STATUS={open:'Open',pending:'Waiting for customer',closed:'Closed'};
let L=null,view='mine',chan='',cur=null,C=null,mode='reply',firstLoad=true,qTimer;
const when=v=>{const d=new Date(v),n=new Date();return ccTime.date(v)===ccTime.date(n)?ccTime.time(v):ccTime.short(v)};
const tick=m=>m.status==='queued'?'Sending…':m.status==='sent'?'✓ Sent':m.status==='delivered'?'✓✓ Delivered':m.status==='read'?'<span class="read">✓✓ Read</span>':m.status==='failed'?'<span class="bad">Not sent</span>':'';

async function loadList(){
  L=await ccFetch(`/api/inbox?view=${view}&channel=${chan}&q=${encodeURIComponent($('#q').value.trim())}`);
  if(firstLoad){firstLoad=false;if(view==='mine'&&!L.counts.mine&&L.counts.unassigned){view='unassigned';return loadList()}}
  const v=[['mine','Mine',L.counts.mine],['unassigned','Unassigned',L.counts.unassigned]];if(L.lead)v.push(['all','All open',L.counts.all]);v.push(['closed','Closed']);
  $('#views').innerHTML=v.map(([k,l,n])=>`<button role="tab" aria-selected="${k===view}" class="${k===view?'on':''}" data-view="${k}">${l}${n!=null?`<b>${n}</b>`:''}</button>`).join('');
  $('#chips').innerHTML=[['','All channels'],...Object.entries(CH).map(([k,v])=>[k,v[1]])].map(([k,l])=>`<button class="${k===chan?'on':''}" data-chan="${k}">${l}</button>`).join('');
  const none=!Object.values(L.channels).some(Boolean);
  $('#list').innerHTML=L.items.length?L.items.map(i=>`<button class="item ${i.id===cur?'on':''} ${i.unread?'unread':''}" data-open="${i.id}">
    <span class="ch ${i.channel}" aria-label="${CH[i.channel][1]}">${CH[i.channel][0]}</span>
    <span><div class="nm">${esc(i.name)}</div><div class="pv">${esc(i.subject&&i.channel==='email'?i.subject+' — ':'')}${esc(i.preview)}</div>
     <div class="who">${i.assigned_to?esc(i.assigned_to===L.me?'You':i.assigned_to):'Unassigned'}${i.customer_id?' · '+esc(i.customer_id):''}${i.mood==='angry'?' · <b style="color:#b42318">angry</b>':i.mood==='upset'?' · <span style="color:#8a5300">upset</span>':''}${i.intent?' · '+esc(i.intent.replace('_',' ')):''}${i.window.applies&&!i.window.open&&i.status!=='closed'?' · 24 h window closed':''}</div></span>
    <span class="tm">${esc(when(i.last_at))}${i.unread?`<br><span class="dot" aria-label="${i.unread} unread">${i.unread}</span>`:''}</span></button>`).join('')
   :`<div class="empty">${none?(CC.user.role==='admin'?'No channels connected yet. Connect WhatsApp, Telegram or email on <a href="/settings#channels">System settings › Messaging channels</a>.':'No messaging channels are connected yet. Ask your administrator.'):view==='mine'?'Nothing assigned to you. Take one from <b>Unassigned</b>.':'No conversations here.'}</div>`;
}

const fmtS=s=>`${Math.floor((s||0)/60)}:${String((s||0)%60).padStart(2,'0')}`;
function bubble(m){
  if(m.status==='call'){const missed=m.call&&!m.call.answered;return `<div class="b call ${missed?'missed':''}">📞 ${esc(m.body)}<span class="meta">${esc(ccTime.time(m.at))}</span></div>`}
  const files=(m.files||[]).map(f=>f.voice?`<div class="voice"><audio controls preload="none" src="/api/inbox/files/${m.id}/${encodeURIComponent(f.name)}"></audio><small>🎤 Voice message${f.seconds?' · '+fmtS(f.seconds):''}</small></div>`:f.skipped?`<div class="meta">📎 ${esc(f.name)} (too large)</div>`:f.type.startsWith('image/')?`<a href="/api/inbox/files/${m.id}/${encodeURIComponent(f.name)}" target="_blank" rel="noopener"><img src="/api/inbox/files/${m.id}/${encodeURIComponent(f.name)}" alt="${esc(f.name)}" loading="lazy"></a>`
   :f.type.startsWith('audio/')?`<audio controls preload="none" src="/api/inbox/files/${m.id}/${encodeURIComponent(f.name)}"></audio>`:`<a class="file" href="/api/inbox/files/${m.id}/${encodeURIComponent(f.name)}" target="_blank" rel="noopener">📎 ${esc(f.name)} <span class="who">${Math.max(1,Math.round(f.size/1024))} KB</span></a>`).join('');
  if(m.dir==='note')return `<div class="b note"><b>Internal note</b> · ${esc(m.author)}\n${esc(m.body)}<span class="meta">${esc(ccTime.time(m.at))} · customers don't see notes</span></div>`;
  const meta=m.dir==='out'?`${esc(m.author==='auto-reply'?'Automatic reply':m.author==='ai-agent'?'AI assistant':m.author)}${m.template?' · template '+esc(m.template):''}${m.asks_call?' · asked permission to call':''} · ${esc(ccTime.time(m.at))} · ${tick(m)}${m.error?` — ${esc(m.error)} <button class="sm ghost" data-retry="${m.id}">Try again</button>`:''}`:esc(ccTime.time(m.at));
  return `<div class="b ${m.dir}">${esc(m.body)}${files}<span class="meta">${meta}</span></div>`;
}

function renderThread(keepDraft){
  const c=C,box=$('#thread'),draft=keepDraft?($('#txt')?.value||''):'';
  const mine=c.assigned_to===L.me,closed=c.status==='closed',w=c.window;
  let lastDay='',msgs='';for(const m of c.messages){const d=ccTime.date(m.at);if(d!==lastDay){msgs+=`<div class="daysep">${esc(ccTime.day(d))}</div>`;lastDay=d}msgs+=bubble(m)}
  const assign=c.can_assign?`<select id="assignSel" aria-label="Assign to"><option value="">Unassigned</option></select>`:(c.assigned_to?(mine?`<button class="sm ghost" data-act="release">Hand back</button>`:''):`<button class="sm" data-act="take">Take it</button>`);
  const tplNeeded=w.applies&&!w.open;
  box.innerHTML=`<div class="thead"><button class="sm ghost back" data-act="back" aria-label="Back to list">‹</button><span class="ch ${c.channel}">${CH[c.channel][0]}</span>
   <div class="t"><b>${esc(c.name)}</b> <span class="pill ${c.status}">${STATUS[c.status]}</span><div>${esc(CH[c.channel][1])} · ${esc(c.handle)}${c.subject?' · '+esc(c.subject):''}</div></div>
   <div class="acts">${c.wa_calls?`<button class="sm callbtn" data-act="call" title="Call the customer on WhatsApp from your browser phone">📞 Call</button><button class="sm ghost" data-act="askcall" title="WhatsApp asks the customer to allow calls from you">Ask to call</button>`:''}${assign}${closed?`<button class="sm ghost" data-act="open">Reopen</button>`:`<button class="sm ghost" data-act="close">Close</button>`}<button class="sm ghost" id="custBtn" data-act="cust" style="display:none">Customer</button></div></div>
   <div class="msgs" id="msgs">${msgs}</div>
   <div class="compose">
    ${tplNeeded&&mode==='reply'?`<div class="banner">More than 24 hours since the customer's last WhatsApp message${w.closes_at?'':''}. WhatsApp only allows an <b>approved template</b> now; the customer's reply opens the window again.</div>`:''}
    ${w.applies&&w.open?`<div class="who">WhatsApp window open until ${esc(ccTime.short(w.closes_at))}</div>`:''}
    <div class="ctabs" role="tablist"><button class="${mode==='reply'?'on':''}" data-mode="reply">Reply</button><button class="${mode==='note'?'on':''}" data-mode="note">Internal note</button></div>
    ${tplNeeded&&mode==='reply'?`<div class="crow"><select id="tplSel">${c.templates.length?c.templates.map(t=>`<option value="${esc(t.name)}">${esc(t.name)} (${esc(t.language)})</option>`).join(''):'<option value="">No templates — an administrator adds them</option>'}</select></div><div id="tplPrev" class="who"></div><div id="tplPar" class="crow"></div>`
     :`<textarea id="txt" rows="3" maxlength="4000" placeholder="${mode==='note'?'Note for colleagues (the customer doesn\'t see it)':'Write a reply… (Ctrl+Enter sends)'}">${esc(draft)}</textarea>`}
    ${mode==='reply'&&!tplNeeded?`<div id="recBox"></div>${PEND?`<div><span class="chip">📎 ${esc(PEND.name)} · ${Math.max(1,Math.round(PEND.size/1024))} KB<button data-act="unpend" aria-label="Remove the file">✕</button></span> <span class="who">The text above goes with it as a caption.</span></div>`:''}`:''}
    <div class="crow">${mode==='reply'&&!tplNeeded?`<span class="tools"><button class="sm ghost" data-act="suggest" title="AI suggests an answer from approved knowledge and the customer's account; check it before sending">✦ Suggest a reply</button><button class="sm ghost" data-act="attach" title="Attach a photo or file (up to 16 MB)"><svg class="icon" viewBox="0 0 24 24"><path d="M21 12.5l-8.5 8.5a5.5 5.5 0 01-7.8-7.8l9-9a3.7 3.7 0 015.2 5.2l-9 9a1.8 1.8 0 01-2.6-2.6l8.3-8.3"/></svg> File</button><button class="sm ghost" data-act="rec" title="Record a voice message" ${c.voice_ok?'':'disabled'}><svg class="icon" viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0014 0M12 18v3"/></svg> Voice</button></span><select id="qr" aria-label="Quick replies"><option value="">Quick replies…</option>${c.quick_replies.map((q,i)=>`<option value="${i}">${esc(q.title)}</option>`).join('')}</select>`:''}<span class="sp"></span>
     <input type="file" id="fileIn" hidden>
     <button id="sendBtn" type="button">${mode==='note'?'Add note':tplNeeded?'Send template':'Send'}</button></div>
    <div class="err" id="err" role="alert"></div>
   </div>`;
  if(c.can_assign)ccFetch('/api/inbox/agents').then(a=>{const s=$('#assignSel');if(!s)return;s.innerHTML='<option value="">Unassigned</option>'+a.map(p=>`<option value="${esc(p.username)}" ${p.username===c.assigned_to?'selected':''}>${esc(p.name)} · ${p.open} open${p.status==='available'?' · available':''}</option>`).join('')}).catch(()=>{});
  if(tplNeeded&&mode==='reply')tplShow();
  drawRec();
  const ms=$('#msgs');ms.scrollTop=ms.scrollHeight;renderSide();
}
function tplShow(){const t=C.templates.find(x=>x.name===$('#tplSel')?.value);if(!t){$('#tplPrev').textContent='';$('#tplPar').innerHTML='';$('#sendBtn').disabled=true;return}
  $('#tplPrev').textContent=t.body;$('#tplPar').innerHTML=Array.from({length:t.params},(_,i)=>`<input data-p="${i}" placeholder="Value for {{${i+1}}}" style="flex:1;min-width:140px">`).join('')}

function renderSide(){
  const c=C,s=$('#side');s.hidden=false;
  const cu=c.customer;
  s.innerHTML=`<div class="card"><h2>Customer</h2>${cu?`<dl><dt>Name</dt><dd>${esc(cu.name)}</dd><dt>ID</dt><dd>${esc(cu.id)}</dd><dt>Phone</dt><dd>${esc(cu.phone)}</dd><dt>Country</dt><dd>${esc(cu.country)}</dd><dt>Language</dt><dd>${esc(cu.language)}</dd>
    <dt>KYC</dt><dd>${esc(cu.kyc)}</dd><dt>Account</dt><dd>${esc(cu.account)}</dd><dt>Risk</dt><dd><span class="pill r-${esc(cu.risk)}">${esc(cu.risk)}</span></dd></dl>
    <div id="cev" class="cev"></div>
    <div class="crow" style="margin-top:10px"><button class="sm ghost" data-act="unlink">Unlink</button></div>`
   :`<p class="who" style="margin:0 0 8px">${c.channel==='whatsapp'?'No customer has this phone number.':'Not linked to a customer yet.'} Find the customer by ID or phone number:</p>
    <div class="crow"><input id="cq" placeholder="Customer ID or phone"><button class="sm" data-act="find">Find</button></div><div class="res" id="cres"></div>`}
  </div>
  <div class="card"><h2>Case</h2>${c.case?`<p style="margin:0"><b>${esc(c.case.id)}</b> · ${esc(c.case.category)} · ${esc(c.case.priority)} · ${esc(c.case.status)}</p>`
   :CC.user.role==='admin'?'<p class="who" style="margin:0">Agents and supervisors create cases.</p>':`<form id="caseF" style="display:flex;flex-direction:column;gap:8px"><select name="category" required><option value="" disabled selected>Case type…</option>${c.case_types.map(t=>`<option>${esc(t)}</option>`).join('')}</select>
    <textarea name="description" rows="3" required minlength="5" placeholder="What the customer needs"></textarea><button class="sm" type="submit">Create case</button></form>`}</div>
  ${c.earlier.length?`<div class="card earl"><h2>Earlier conversations</h2>${c.earlier.map(e=>`<a href="#" data-open="${e.id}"><span>${CH[e.channel][1]}${e.subject?' · '+esc(e.subject):''}</span><span class="who">${esc(ccTime.date(e.at))} · ${esc(STATUS[e.status])}</span></a>`).join('')}</div>`:''}`;  if(cu&&cu.id)custChanges(cu.id);
}
// 8.6.1: what changed on the customer's account lately, and what it means for this conversation
async function custChanges(id){const box=$('#cev');if(!box)return;
  try{const ev=await ccFetch('/api/customers/'+encodeURIComponent(id)+'/events');if($('#cev')!==box||!ev.length)return;
   box.innerHTML=`<h3>Recent changes</h3>${ev.slice(0,5).map(e=>`<div class="ce${e.recent?' new':''}"><b>${esc(e.title)}</b> <span class="who">${esc(ccTime.date(e.at))}</span>
     <div class="who">${esc(e.field)}: ${esc(e.before??'—')} › ${esc(e.after??'—')}</div>${e.todo&&e.todo!=='No action needed.'?`<div>What to do: ${esc(e.todo)}</div>`:''}</div>`).join('')}`;
  }catch(e){}}

async function openConv(id,quiet){
  if(id!==cur){mode='reply';PEND=null;recReset()}
  cur=id;let n;try{n=await ccFetch('/api/inbox/'+id)}catch(e){toast(e.message);return}
  const sig=x=>JSON.stringify([x.messages.map(m=>[m.id,m.status]),x.status,x.assigned_to,x.customer_id,x.case,x.window.open]);
  if(quiet&&C&&C.id===n.id&&sig(C)===sig(n)){C=n;return}               // nothing changed: keep the composer as it is
  const foc=document.activeElement&&document.activeElement.id==='txt';
  C=n;ROOT().classList.add('thread');renderThread(quiet);if(foc&&$('#txt')){const x=$('#txt');x.focus();x.selectionStart=x.selectionEnd=x.value.length}
  if(!quiet)loadList().catch(()=>{});
}
async function act(url,body,ok){try{const r=await ccFetch(url,{method:'POST',body:JSON.stringify(body||{})});if(ok)toast(ok);await openConv(cur,true);await loadList();return r}catch(e){const er=$('#err');if(er)er.textContent=e.message;else toast(e.message)}}

async function send(){
  const b=$('#sendBtn'),er=$('#err');er.textContent='';
  try{b.disabled=true;
    if(mode==='note'){const t=$('#txt').value.trim();if(!t)return;await ccFetch(`/api/inbox/${cur}/note`,{method:'POST',body:JSON.stringify({text:t})});$('#txt').value=''}
    else if($('#tplSel')){const p=[...document.querySelectorAll('#tplPar [data-p]')].map(i=>i.value);const r=await ccFetch(`/api/inbox/${cur}/reply`,{method:'POST',body:JSON.stringify({template:$('#tplSel').value,params:p})});if(r.status==='failed')toast('Not sent: '+r.error)}
    else if(PEND){const fd=new FormData();fd.append('file',PEND,PEND.name);fd.append('caption',$('#txt').value.trim());b.textContent='Sending…';
      const r=await postForm(`/api/inbox/${cur}/media`,fd);PEND=null;$('#txt').value='';if(r.status==='failed')toast('Not sent: '+r.error);else if(r.status==='queued')toast('Couldn\'t send yet; it will be retried automatically.')}
    else{const t=$('#txt').value.trim();if(!t)return;const r=await ccFetch(`/api/inbox/${cur}/reply`,{method:'POST',body:JSON.stringify({text:t})});$('#txt').value='';if(r.status==='failed')toast('Not sent: '+r.error);else if(r.status==='queued')toast('Couldn\'t send yet; it will be retried automatically.')}
    await openConv(cur,true);loadList().catch(()=>{});
  }catch(e){er.textContent=e.message}finally{if($('#sendBtn'))$('#sendBtn').disabled=false}
}

document.addEventListener('click',async e=>{
  const t=e.target.closest('[data-view],[data-chan],[data-open],[data-act],[data-mode],[data-retry],#sendBtn,#newBtn');if(!t)return;
  if(t.dataset.view){view=t.dataset.view;loadList()}
  else if(t.dataset.chan!=null&&t.matches('[data-chan]')){chan=t.dataset.chan;loadList()}
  else if(t.dataset.open){e.preventDefault();openConv(t.dataset.open)}
  else if(t.dataset.mode){mode=t.dataset.mode;renderThread(true)}
  else if(t.dataset.retry){act(`/api/inbox/messages/${t.dataset.retry}/retry`,{})}
  else if(t.id==='sendBtn')send();
  else if(t.id==='newBtn')openNew();
  else{const a=t.dataset.act;
    if(a==='take')act(`/api/inbox/${cur}/assign`,{username:L.me},'It\'s yours.');
    if(a==='release')act(`/api/inbox/${cur}/assign`,{username:null},'Handed back to Unassigned.');
    if(a==='close')act(`/api/inbox/${cur}/status`,{status:'closed'},'Closed. A new message from the customer starts a new conversation.');
    if(a==='open')act(`/api/inbox/${cur}/status`,{status:'open'},'Reopened.');
    if(a==='unlink')act(`/api/inbox/${cur}/customer`,{customer_id:null});
    if(a==='back'){ROOT().classList.remove('thread')}
    if(a==='suggest'){const btn=t.closest('button');btn.disabled=true;btn.textContent='Thinking…';const er=$('#err');
      try{const r=await ccFetch('/api/assist/reply',{method:'POST',body:JSON.stringify({conversation_id:C.id})});const tx=$('#txt');
        if(tx&&r.suggested_reply){tx.value=r.suggested_reply;tx.focus()}
        er.className='who';er.innerHTML=`<b>${esc(r._meta.label)}.</b> ${r.sources&&r.sources.length?'From: '+r.sources.map(x=>esc(x.doc)).join(', ')+'. ':''}${(r.warnings||[]).concat(r.safety||[]).map(w=>'⚠ '+esc(w)).join(' ')}${r.recommendations&&r.recommendations.length?' Tip: '+esc(r.recommendations[0]):''}`}
      catch(err){er.className='err';er.textContent=err.message}btn.disabled=false;btn.textContent='✦ Suggest a reply'}
    if(a==='attach'){$('#fileIn').click()}
    if(a==='unpend'){PEND=null;renderThread(true)}
    if(a==='rec')recStart();
    if(a==='recstop')recStop();
    if(a==='reccancel'){recReset();drawRec()}
    if(a==='recsend')recSend();
    if(a==='call'){try{const r=await ccFetch(`/api/inbox/${cur}/call`,{method:'POST'});if(!window.ccPhone){toast('Your browser phone isn\'t loaded on this page. Open My phone.');return}
      await window.ccPhone.call(r.dial,'WhatsApp · '+r.label);toast('Calling '+r.label+' on WhatsApp from your browser phone…')}catch(err){toast(err.message)}}
    if(a==='askcall'){act(`/api/inbox/${cur}/call-permission`,{},'Asked the customer to allow WhatsApp calls.')}
    if(a==='cust'){const sd=$('#side');sd.classList.toggle('show');sd.style.right=sd.classList.contains('show')?getComputedStyle(document.body).paddingRight:''}   // beside the phone panel, not under it
    if(a==='find'){const q=$('#cq').value.trim();if(q.length<2)return;try{const r=await ccFetch('/api/customers?q='+encodeURIComponent(q));$('#cres').innerHTML=r.length?r.map(x=>`<button class="sm ghost" data-act="link" data-id="${esc(x.id)}">${esc(x.id)} · ${esc(x.name)} · ${esc(x.phone)}</button>`).join(''):'<span class="who">No match.</span>'}catch(err){$('#cres').textContent=err.message}}
    if(a==='link')act(`/api/inbox/${cur}/customer`,{customer_id:t.dataset.id},'Linked to '+t.dataset.id);
  }
});
document.addEventListener('change',e=>{
  if(e.target.id==='assignSel')act(`/api/inbox/${cur}/assign`,{username:e.target.value||null},e.target.value?'Assigned.':'Unassigned.');
  if(e.target.id==='qr'&&e.target.value!==''){const q=C.quick_replies[+e.target.value],x=$('#txt');x.value=(x.value?x.value+'\n':'')+q.text;e.target.value='';x.focus()}
  if(e.target.id==='tplSel')tplShow();
});
document.addEventListener('keydown',e=>{if(e.target.id==='txt'&&e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();send()}});
document.addEventListener('submit',async e=>{if(e.target.id!=='caseF')return;e.preventDefault();const d=Object.fromEntries(new FormData(e.target));
  const r=await act(`/api/inbox/${cur}/case`,d);if(r)toast(`Case ${r.id} created (${r.priority}, ${r.department}).`)});
$('#q').addEventListener('input',()=>{clearTimeout(qTimer);qTimer=setTimeout(()=>loadList().catch(()=>{}),300)});

/* files and voice messages */
let PEND=null,REC=null;
const postForm=(url,fd)=>fetch(url,{method:'POST',body:fd,credentials:'same-origin',headers:{'X-Requested-With':'cc-web'}}).then(async r=>{const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||('Error '+r.status));return j});
document.addEventListener('change',e=>{if(e.target.id!=='fileIn')return;const f=e.target.files[0];e.target.value='';if(!f)return;
  if(f.size>16*1024*1024){toast('Files can be up to 16 MB.');return}PEND=f;renderThread(true);$('#txt')?.focus()});
function recReset(){if(REC){clearInterval(REC.tick);REC.stream?.getTracks().forEach(t=>t.stop());if(REC.url)URL.revokeObjectURL(REC.url)}REC=null}
function drawRec(){const box=$('#recBox');if(!box)return;if(!REC){box.innerHTML='';return}
  box.innerHTML=REC.blob?`<div class="rec"><span>🎤 Voice message · ${fmtS(REC.secs)}</span><audio controls src="${REC.url}"></audio><span class="sp"></span><button class="sm ghost" data-act="reccancel">Discard</button><button class="sm" data-act="recsend">Send voice message</button></div>`
   :`<div class="rec"><span class="dotr" aria-hidden="true"></span><b id="recT">${fmtS(REC.secs)}</b><span class="who">Recording… speak now</span><span class="sp"></span><button class="sm ghost" data-act="reccancel">Cancel</button><button class="sm" data-act="recstop">Stop</button></div>`}
async function recStart(){if(REC)return;if(!navigator.mediaDevices?.getUserMedia||!window.MediaRecorder){toast('This browser can\'t record. Use Chrome, Edge or Firefox.');return}
  try{const stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true}});
    const type=['audio/ogg;codecs=opus','audio/webm;codecs=opus','audio/webm','audio/mp4'].find(t=>MediaRecorder.isTypeSupported(t))||'';
    const mr=new MediaRecorder(stream,type?{mimeType:type,audioBitsPerSecond:32000}:{}),chunks=[];
    REC={stream,mr,chunks,secs:0,type:mr.mimeType||type,started:Date.now()};
    mr.ondataavailable=e=>{if(e.data.size)chunks.push(e.data)};
    mr.onstop=()=>{if(!REC)return;stream.getTracks().forEach(t=>t.stop());REC.blob=new Blob(chunks,{type:REC.type||'audio/webm'});REC.url=URL.createObjectURL(REC.blob);clearInterval(REC.tick);drawRec()};
    mr.start(250);REC.tick=setInterval(()=>{if(!REC)return;REC.secs=Math.round((Date.now()-REC.started)/1000);const t=$('#recT');if(t)t.textContent=fmtS(REC.secs);if(REC.secs>=900)recStop()},500);drawRec();
  }catch(err){recReset();toast(err.name==='NotAllowedError'?'Allow the microphone for this site to record.':'No microphone found.')}}
function recStop(){if(REC&&REC.mr.state!=='inactive')REC.mr.stop()}
async function recSend(){if(!REC||!REC.blob)return;const ext=(REC.type||'').includes('ogg')?'ogg':(REC.type||'').includes('mp4')?'m4a':'webm';
  const fd=new FormData();fd.append('file',REC.blob,'recording.'+ext);fd.append('voice','true');
  const btn=document.querySelector('[data-act=recsend]');if(btn){btn.disabled=true;btn.textContent='Sending…'}
  try{const r=await postForm(`/api/inbox/${cur}/media`,fd);recReset();if(r.status==='failed')toast('Not sent: '+r.error);await openConv(cur,true);loadList().catch(()=>{})}
  catch(err){toast(err.message);if(btn){btn.disabled=false;btn.textContent='Send voice message'}}}

/* new conversation */
let TPL=[];
function newShow(){const f=$('#newForm'),ch=f.channel.value;document.querySelectorAll('#newForm [data-for]').forEach(el=>el.hidden=el.dataset.for!==ch);
  $('#toLbl').textContent=ch==='email'?'Email address':'WhatsApp number (international, e.g. +1 202 555 0123)';
  const t=TPL.find(x=>x.name===f.template.value);$('#newParams').innerHTML=t?`<p class="who" style="margin:0 0 6px">${esc(t.body)}</p>`+Array.from({length:t.params},(_,i)=>`<input data-np="${i}" placeholder="Value for {{${i+1}}}" style="margin-bottom:6px">`).join(''):''}
async function openNew(){const f=$('#newForm');f.reset();$('#newErr').textContent='';
  if(!L.channels.email&&!L.channels.whatsapp){toast('Email or WhatsApp must be connected to start a conversation.');return}
  f.channel.querySelector('[value=email]').disabled=!L.channels.email;f.channel.querySelector('[value=whatsapp]').disabled=!L.channels.whatsapp;if(!L.channels.email)f.channel.value='whatsapp';
  try{TPL=(await ccFetch('/api/inbox/templates')).templates}catch{TPL=[]}
  f.template.innerHTML=TPL.length?TPL.map(t=>`<option value="${esc(t.name)}">${esc(t.name)} (${esc(t.language)})</option>`).join(''):'<option value="">No templates yet</option>';newShow();$('#newDlg').showModal()}
$('#newForm').addEventListener('change',newShow);
$('#newSend').addEventListener('click',async()=>{const f=$('#newForm'),d=Object.fromEntries(new FormData(f));if(d.channel==='whatsapp'){d.params=[...document.querySelectorAll('[data-np]')].map(i=>i.value);delete d.text;delete d.subject}else delete d.template;
  if(!d.customer_id)delete d.customer_id;
  try{const r=await ccFetch('/api/inbox/new',{method:'POST',body:JSON.stringify(d)});$('#newDlg').close();view='mine';await loadList();openConv(r.id);if(r.status==='failed')toast('Not sent: '+r.error)}catch(e){$('#newErr').textContent=e.message}});

document.addEventListener('DOMContentLoaded',()=>{loadList().catch(e=>toast(e.message));
  setInterval(()=>{if(document.hidden)return;loadList().catch(()=>{});if(cur&&!(document.activeElement&&document.activeElement.id==='cq'))openConv(cur,true).catch(()=>{})},5000)});
window.ccInbox={setChannel:c=>{chan=c||'';return loadList()},reload:()=>loadList(),open:id=>openConv(id),get data(){return L},get current(){return cur}};
})();
