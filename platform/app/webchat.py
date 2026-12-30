"""9.2: chat from FastPay's website and from the mobile app, answered in the same Inbox as WhatsApp and Telegram.

Website: a small script on FastPay's pages (/chat/widget.js) opens a chat box. The visitor gets a random chat key (kept in
their browser); FastCC keeps only its hash. Only pages on the allowed website addresses may use it (checked on every call,
and the browser enforces it through CORS). Replies reach the visitor's page when it asks for new messages.
App: the mobile app's own server, holding the app key, passes messages for a customer it has already signed in; the
customer is linked to their FastCC record at once.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import channels
from .models import ChannelMessage, Conversation, Customer

MAX = 2000


class Refused(Exception):
    pass


def _key(token: str) -> str:
    return "web:" + hashlib.sha256(token.encode()).hexdigest()[:40]


def origin_ok(db: Session, origin: str | None) -> bool:
    c = channels.cfg(db)["webchat"]
    return bool(c.get("enabled") and origin and origin.rstrip("/").lower() in c.get("allowed_origins", []))


def start(db: Session, name: str, contact: str, text: str) -> tuple[str, ChannelMessage]:
    c = channels.cfg(db)["webchat"]
    if not c.get("enabled"):
        raise Refused("Chat is closed at the moment")
    name = re.sub(r"[\x00-\x1f<>]", "", (name or "").strip())[:80] or "Website visitor"
    contact = (contact or "").strip()[:120]
    if contact and not (re.fullmatch(r"\+?[\d ()-]{7,20}", contact) or re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", contact, re.I)):
        raise Refused("Phone number or e-mail address, or leave it empty")
    text = (text or "").strip()
    if not 1 <= len(text) <= MAX:
        raise Refused(f"Write a message (up to {MAX} characters)")
    tok = secrets.token_urlsafe(24)
    m = channels.receive(db, "webchat", _key(tok), text, name=name, handle=contact or name)
    # a number or address typed into a web page proves nothing: the agent verifies the person before linking a customer
    return tok, m


def conv_of(db: Session, token: str) -> Conversation | None:
    if not token or len(token) > 64:
        return None
    return db.scalar(select(Conversation).where(Conversation.channel == "webchat", Conversation.contact_key == _key(token))
                     .order_by(Conversation.last_message_at.desc()).limit(1))


def say(db: Session, channel: str, key: str, text: str, name: str | None = None) -> ChannelMessage:
    text = (text or "").strip()
    if not 1 <= len(text) <= MAX:
        raise Refused(f"Write a message (up to {MAX} characters)")
    if not channels.cfg(db)[channel].get("enabled"):
        raise Refused("Chat is closed at the moment")
    m = channels.receive(db, channel, key, text, name=name)
    if m is None:
        raise Refused("Not sent")
    return m


def messages(db: Session, channel: str, key: str, after: datetime | None = None) -> list[dict]:
    convs = list(db.scalars(select(Conversation.id).where(Conversation.channel == channel, Conversation.contact_key == key)))
    if not convs:
        return []
    st = select(ChannelMessage).where(ChannelMessage.conversation_id.in_(convs), ChannelMessage.direction.in_(("in", "out")),
                                      ChannelMessage.status != "failed").order_by(ChannelMessage.created_at)
    if after:
        st = st.where(ChannelMessage.created_at > after)
    out = []
    for m in db.scalars(st.limit(200)):
        out.append({"id": m.id, "from": "you" if m.direction == "in" else ("assistant" if (m.author or "").startswith("ai") else "fastpay"),
                    "text": m.body or "", "at": m.created_at.isoformat(timespec="microseconds")})
    return out


def app_key(customer_id: str) -> str:
    return "app:" + customer_id


def app_message(db: Session, customer_id: str, text: str, name: str | None = None, phone: str | None = None) -> ChannelMessage:
    """The FastPay app's server writes for a customer it has signed in. 9.3: a customer not yet in FastCC's records is no longer
    refused: the app's word is taken for who it is, the customer system is asked by phone when the app gives one, and agents are
    told to check identity before discussing the account."""
    customer_id = (customer_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,40}", customer_id):
        raise Refused("customer_id: 1-40 letters, digits, . _ : or -")
    cust = db.get(Customer, customer_id) if len(customer_id) <= 20 else None
    found = None
    if cust is None and phone:
        from . import customer_api
        try:
            r = customer_api.lookup(db, phone)
        except Exception:  # noqa: BLE001 - the message must still get through
            r = None
        if r and r.get("id") and str(r["id"]) == customer_id:
            found = r
    clean = re.sub(r"[\x00-\x1f<>]", "", (name or "").strip())[:80]
    who = cust.full_name if cust else ((found or {}).get("full_name") or clean or "FastPay app customer")
    known = db.scalar(select(Conversation.id).where(Conversation.channel == "appchat", Conversation.contact_key == app_key(customer_id)))
    m = say(db, "appchat", app_key(customer_id), text, name=who)
    conv = db.get(Conversation, m.conversation_id)
    if cust is not None:
        conv.customer_id = customer_id                 # the app has already signed the customer in
        conv.contact_handle = f"FastPay app · {customer_id}"
        return m
    conv.contact_handle = f"FastPay app · {customer_id} · not in FastCC"[:254]
    if not known:
        why = (f"The customer system knows this number as {who}, but FastCC has no record for customer {customer_id} yet."
               if found else f"FastPay's app signed in customer {customer_id}, who is not in FastCC's customer records yet.")
        db.add(ChannelMessage(id=uuid.uuid4().hex, conversation_id=conv.id, direction="note", author="system", status="note", attempts=0,
                              body=why + " Check identity before discussing the account, and link the customer once the record exists.",
                              created_at=datetime.utcnow()))
    return m


WIDGET = r"""/* FastCC website chat. Add to a page: <script src="%BASE%/chat/widget.js" async></script> */
(function(){if(window.__fcc)return;window.__fcc=1;var B=%BASE_JSON%,C=null,K='fcc_chat_key',tok=null,last=null,timer=null;
try{tok=localStorage.getItem(K)}catch(e){}
function el(t,a,h){var e=document.createElement(t);for(var k in a||{})e.setAttribute(k,a[k]);if(h!=null)e.textContent=h;return e}
function api(p,b,cb){var x=new XMLHttpRequest();x.open(b?'POST':'GET',B+p);x.setRequestHeader('Content-Type','application/json');if(tok)x.setRequestHeader('X-Chat-Token',tok);
 x.onload=function(){var j={};try{j=JSON.parse(x.responseText)}catch(e){}cb(x.status,j)};x.onerror=function(){cb(0,{})};x.send(b?JSON.stringify(b):null)}
api('/api/public/chat/config',null,function(s,c){if(s!==200||!c.enabled)return;C=c;build()});
function build(){var st=el('style');st.textContent='.fcc-b{position:fixed;right:20px;bottom:20px;z-index:2147483000;border:0;border-radius:999px;padding:14px 18px;font:600 15px system-ui,sans-serif;color:#fff;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.2)}'+
 '.fcc-w{position:fixed;right:20px;bottom:84px;z-index:2147483000;width:340px;max-width:calc(100vw - 24px);height:480px;max-height:calc(100vh - 110px);background:#fff;border-radius:16px;box-shadow:0 10px 40px rgba(0,0,0,.25);display:none;flex-direction:column;overflow:hidden;font:14px system-ui,sans-serif;color:#14213d}'+
 '.fcc-w.on{display:flex}.fcc-h{padding:14px 16px;color:#fff;font-weight:600}.fcc-l{flex:1;overflow:auto;padding:12px;display:flex;flex-direction:column;gap:8px;background:#f6f7fb}'+
 '.fcc-m{max-width:80%;padding:8px 11px;border-radius:12px;background:#fff;white-space:pre-wrap;word-wrap:break-word;line-height:1.4}.fcc-m.you{align-self:flex-end;color:#fff}.fcc-n{font-size:11.5px;color:#667085;padding:8px 12px}'+
 '.fcc-f{display:flex;gap:6px;padding:8px;border-top:1px solid #e5e7eb}.fcc-f input,.fcc-f textarea{flex:1;border:1px solid #d0d5dd;border-radius:10px;padding:8px;font:inherit}.fcc-f button{border:0;border-radius:10px;padding:0 14px;color:#fff;font-weight:600;cursor:pointer}'+
 '.fcc-s{display:flex;flex-direction:column;gap:8px;padding:12px}.fcc-s input,.fcc-s textarea{border:1px solid #d0d5dd;border-radius:10px;padding:9px;font:inherit}.fcc-s button{border:0;border-radius:10px;padding:10px;color:#fff;font-weight:600;cursor:pointer}';
 document.head.appendChild(st);var b=el('button',{'class':'fcc-b','aria-expanded':'false'},C.title||'Chat');b.style.background=C.color;var w=el('div',{'class':'fcc-w',role:'dialog','aria-label':C.title||'Chat'});
 var h=el('div',{'class':'fcc-h'},C.title||'Chat');h.style.background=C.color;var l=el('div',{'class':'fcc-l','aria-live':'polite'});w.appendChild(h);w.appendChild(l);
 var n=el('div',{'class':'fcc-n'},C.privacy_note||'');document.body.appendChild(b);document.body.appendChild(w);
 b.onclick=function(){var on=!w.classList.contains('on');w.classList.toggle('on',on);b.setAttribute('aria-expanded',on);if(on){if(tok){chat()}else{first()}}};
 function bubble(m){var d=el('div',{'class':'fcc-m '+(m.from==='you'?'you':'')},m.text);if(m.from==='you')d.style.background=C.color;l.appendChild(d);l.scrollTop=l.scrollHeight}
 function first(){l.innerHTML='';bubble({from:'fastpay',text:C.greeting});var f=el('form',{'class':'fcc-s'});
  var nm=el('input',{placeholder:'Your name',maxlength:'80','aria-label':'Your name'});var ct=el('input',{placeholder:'Phone or e-mail (optional)',maxlength:'120','aria-label':'Phone or e-mail'});
  var tx=el('textarea',{placeholder:'How can we help?',rows:'3',maxlength:'2000',required:'','aria-label':'Message'});var sb=el('button',{type:'submit'},'Start chat');sb.style.background=C.color;
  f.appendChild(nm);if(C.ask_contact)f.appendChild(ct);f.appendChild(tx);f.appendChild(sb);f.appendChild(n);l.appendChild(f);
  f.onsubmit=function(e){e.preventDefault();sb.disabled=true;api('/api/public/chat/start',{name:nm.value,contact:ct.value,text:tx.value},function(s,j){sb.disabled=false;
   if(s!==200){alert(j.error||'Chat is not available now');return}tok=j.token;try{localStorage.setItem(K,tok)}catch(e){}chat()})}}
 function chat(){l.innerHTML='';last=null;if(!w.querySelector('.fcc-f')){var f=el('form',{'class':'fcc-f'});var tx=el('textarea',{rows:'1',maxlength:'2000',placeholder:'Write a message','aria-label':'Message'});
  var sb=el('button',{type:'submit'},'Send');sb.style.background=C.color;f.appendChild(tx);f.appendChild(sb);w.appendChild(f);
  tx.onkeydown=function(e){if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();f.dispatchEvent(new Event('submit',{cancelable:true}))}};
  f.onsubmit=function(e){e.preventDefault();var t=tx.value.trim();if(!t)return;tx.value='';api('/api/public/chat/messages',{text:t},function(s,j){if(s===401){tok=null;try{localStorage.removeItem(K)}catch(e){}first();return}poll()})}}
  poll();clearInterval(timer);timer=setInterval(function(){if(w.classList.contains('on'))poll()},4000)}
 function poll(){api('/api/public/chat/messages'+(last?'?after='+encodeURIComponent(last):''),null,function(s,j){if(s!==200)return;(j.messages||[]).forEach(function(m){bubble(m);last=m.at})})}}
})();"""
