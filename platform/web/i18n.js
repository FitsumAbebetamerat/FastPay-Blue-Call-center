/* FastPay Blue languages (8.4.7). Translates the page in the browser from /static/i18n/<lang>.json (keyed by the English text)
   plus the organisation's own wording (System settings > Languages), and sets lang/dir (Arabic: right to left).
   Text that has no translation stays in English. Content (customer names, messages) is never touched. */
(function(){
  var C=window.CC||{},L=C.lang||'en';
  document.documentElement.lang=L;document.documentElement.dir=C.dir||'ltr';
  if(L==='en')return;
  var T=null,ATTR=['placeholder','title','aria-label'],SKIP={SCRIPT:1,STYLE:1,TEXTAREA:1,CODE:1,PRE:1};
  function tr(s){var k=s.replace(/\s+/g,' ').trim();if(!k)return null;var v=T[k];if(!v)return null;var lead=s.match(/^\s*/)[0],tail=s.match(/\s*$/)[0];return lead+v+tail}
  function walk(root){
    if(!T||!root)return;
    if(root.nodeType===3){var p=root.parentNode;if(p&&!SKIP[p.nodeName]&&!(p.closest&&p.closest('[data-no-i18n],.msg,.bubble,input,[contenteditable]'))){var t=tr(root.nodeValue);if(t!==null&&t!==root.nodeValue)root.nodeValue=t}return}
    if(root.nodeType!==1||SKIP[root.nodeName]||root.hasAttribute('data-no-i18n'))return;
    ATTR.forEach(function(a){if(root.hasAttribute(a)){var t=tr(root.getAttribute(a));if(t!==null)root.setAttribute(a,t)}});
    if((root.tagName==='INPUT'&&/^(button|submit)$/i.test(root.type))){var t=tr(root.value);if(t!==null)root.value=t}
    for(var n=root.firstChild;n;n=n.nextSibling)walk(n);
  }
  var q=[],busy=false;
  function flush(){busy=false;var a=q;q=[];a.forEach(walk)}
  function start(){
    walk(document.body);if(T['__title']===undefined&&document.title){var parts=document.title.split(' · ');var t=tr(parts[0]);if(t)document.title=[t].concat(parts.slice(1)).join(' · ')}
    new MutationObserver(function(ms){ms.forEach(function(m){if(m.type==='characterData')q.push(m.target);else m.addedNodes.forEach(function(n){q.push(n)})});
      if(!busy){busy=true;requestAnimationFrame(flush)}}).observe(document.body,{childList:true,subtree:true,characterData:true});
  }
  var url='/static/i18n/'+encodeURIComponent(L)+'.json';
  Promise.all([fetch(url).then(function(r){return r.ok?r.json():{strings:{}}}),
               fetch('/api/i18n/overrides?lang='+encodeURIComponent(L),{credentials:'same-origin',headers:{'X-CC-Background':'1'}}).then(function(r){return r.ok?r.json():{strings:{}}}).catch(function(){return {strings:{}}})])
   .then(function(x){T=Object.assign({},x[0].strings||{},x[1].strings||{});
     document.readyState==='loading'?document.addEventListener('DOMContentLoaded',start):start()});
  window.ccT=function(s){return (T&&T[s])||s};
})();
